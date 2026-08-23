#!/usr/bin/env python3
"""GPT Image CLI — unified interface for OpenAI gpt-image-2.

Endpoints (auto-routed):
  - Prompt only          → POST /v1/images/generations  (text-to-image)
  - Prompt + -i          → POST /v1/images/edits         (reference edit)
  - Prompt + -i + -m     → POST /v1/images/edits         (inpainting)

Auth resolution (first hit wins):
  1. OPENAI_API_KEY env var
  2. .env file (./.env, then ~/.env)
  3. Pi agent auth (~/.pi/agent/auth.json → openai-codex)
  4. Codex/ChatGPT OAuth token (via Hermes auth store)
  5. config.yaml → image_gen.openai.api_key

Usage:
  gpt-image -p "a cat astronaut"                                      # basic gen
  gpt-image -p "cyberpunk version" -i photo.jpg                       # img2img
  gpt-image -p "replace sky" -i photo.jpg -m sky_mask.png             # inpainting
  gpt-image -p "collab poster" -i cat.png -i logo.png -f out.png      # multi-ref
  gpt-image -p "..." --quality high --size 2k --format webp           # hi-res
"""

from __future__ import annotations

import argparse
import base64
import datetime
import json
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib import error as url_error
from urllib import request as url_request
from urllib.parse import urlparse

# ──────────────────────────────────────────────
# Logging — quiet by default unless --verbose
# ──────────────────────────────────────────────
logger = logging.getLogger("gpt-image")


# ──────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────
API_MODEL = "gpt-image-2"
ATLAS_API_MODEL = "openai/gpt-image-2/text-to-image"
ATLAS_API_BASE_URL = "https://api.atlascloud.ai/api/v1"
ATLAS_CATALOG_URL = f"{ATLAS_API_BASE_URL}/models"
ATLAS_SUCCESS_STATUSES = {"completed", "succeeded", "success"}
ATLAS_FAILURE_STATUSES = {"failed", "canceled", "cancelled", "error"}

QUALITIES = {"auto", "low", "medium", "high"}
DEFAULT_QUALITY = "high"

MODERATION_LEVELS = {"auto", "low"}
FORMATS = {"png", "jpeg", "webp"}

SIZE_SHORTCUTS: Dict[str, str] = {
    "1k": "1024x1024",
    "square": "1024x1024",
    "2k": "2048x2048",
    "4k": "3840x2160",
    "landscape": "1536x1024",
    "portrait": "1024x1536",
    "wide": "2048x1152",
    "tall": "2160x3840",
}
DEFAULT_SIZE = "1024x1024"

MAX_SINGLE_EDGE = 3840
MIN_TOTAL_PX = 655_360
MAX_TOTAL_PX = 8_294_400
MAX_RATIO = 3.0

HERMES_HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
CACHE_DIR = HERMES_HOME / "cache" / "images"


class AtlasConfirmationRequired(RuntimeError):
    """Raised after a live preflight when a billable Atlas submit is unconfirmed."""


def _walk_json(value: Any) -> List[Dict[str, Any]]:
    """Return every object nested in a JSON-compatible value."""
    found: List[Dict[str, Any]] = []
    if isinstance(value, dict):
        found.append(value)
        for child in value.values():
            found.extend(_walk_json(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_walk_json(child))
    return found


def _find_atlas_model(catalog: Dict[str, Any], model: str) -> Dict[str, Any]:
    """Find one exact, console-visible Atlas model in the live catalog."""
    matches = []
    for entry in _walk_json(catalog):
        model_id = entry.get("model") or entry.get("model_id") or entry.get("id")
        if model_id == model and entry.get("display_console") is True:
            matches.append(entry)
    if len(matches) != 1:
        raise ValueError(f"Atlas model is unavailable or ambiguous: {model}")
    return matches[0]


def _atlas_unit_price(model_entry: Dict[str, Any]) -> str:
    """Read the current base unit price without assuming one catalog shape."""
    price = model_entry.get("price") or model_entry.get("pricing")
    if isinstance(price, dict):
        actual = price.get("actual")
        if isinstance(actual, dict) and actual.get("base_price") is not None:
            return str(actual["base_price"])
        for key in ("base_price", "unit_price", "price"):
            if price.get(key) is not None:
                return str(price[key])
    return "unknown"


def _atlas_response_ok(payload: Dict[str, Any]) -> bool:
    """Accept Atlas' numeric and string success codes."""
    return str(payload.get("code")) == "200"


def _atlas_get_json(
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    attempts: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Dict[str, Any]:
    """GET JSON with bounded exponential retry; generation POSTs never use this."""
    request_headers = {
        "Accept": "application/json",
        "User-Agent": "gpt-image-gen/atlas-provider",
        **(headers or {}),
    }
    last_error: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            req = url_request.Request(url, headers=request_headers, method="GET")
            with url_request.urlopen(req, timeout=60) as response:
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Expected a JSON object")
            return payload
        except (OSError, ValueError, url_error.URLError) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            sleep_fn(float(2**attempt))
    raise RuntimeError(f"Atlas GET failed after {attempts} attempts: {last_error}")


def _atlas_get_bytes(
    url: str,
    *,
    attempts: int = 4,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bytes:
    """Download one HTTPS output with bounded GET retries."""
    if urlparse(url).scheme != "https":
        raise ValueError("Atlas output URL must use HTTPS")
    last_error: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            req = url_request.Request(
                url,
                headers={"User-Agent": "gpt-image-gen/atlas-provider"},
                method="GET",
            )
            with url_request.urlopen(req, timeout=300) as response:
                return response.read()
        except (OSError, url_error.URLError) as exc:
            last_error = exc
            if attempt + 1 >= attempts:
                break
            sleep_fn(float(2**attempt))
    raise RuntimeError(f"Atlas output download failed after {attempts} attempts: {last_error}")


def _atlas_post_json_once(
    url: str,
    *,
    api_key: str,
    payload: Dict[str, Any],
) -> Dict[str, Any]:
    """Submit exactly one Atlas generation POST with no automatic retry."""
    req = url_request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "gpt-image-gen/atlas-provider",
        },
        method="POST",
    )
    try:
        with url_request.urlopen(req, timeout=60) as response:
            result = json.loads(response.read().decode("utf-8"))
    except url_error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"Atlas submit failed ({exc.code}): {detail}") from exc
    if not isinstance(result, dict):
        raise ValueError("Atlas submit returned a non-object response")
    return result


def _validate_atlas_payload(schema: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """Validate request fields and enums against the freshly fetched model schema."""
    input_schema = schema.get("components", {}).get("schemas", {}).get("Input", {})
    properties = input_schema.get("properties", {})
    required = set(input_schema.get("required", []))
    if not isinstance(properties, dict):
        raise ValueError("Atlas model schema is missing Input.properties")

    missing = sorted(required.difference(payload))
    if missing:
        raise ValueError(f"Atlas request is missing required fields: {', '.join(missing)}")

    allowed = set(properties).union({"model"})
    unknown = sorted(set(payload).difference(allowed))
    if unknown:
        raise ValueError(f"Atlas request contains unsupported fields: {', '.join(unknown)}")

    for key, value in payload.items():
        spec = properties.get(key)
        if not isinstance(spec, dict):
            continue
        choices = spec.get("enum")
        if isinstance(choices, list) and choices and value not in choices:
            rendered = ", ".join(str(choice) for choice in choices)
            raise ValueError(f"Atlas {key} must be one of: {rendered}")


def _atlas_prediction_id(payload: Dict[str, Any]) -> str:
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("Atlas submit response is missing data")
    prediction_id = data.get("id") or data.get("prediction_id")
    if not isinstance(prediction_id, str) or not prediction_id.strip():
        raise ValueError("Atlas submit response is missing a prediction id")
    return prediction_id.strip()


def _atlas_output_urls(payload: Dict[str, Any]) -> List[str]:
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    raw = data.get("outputs") or data.get("output") or data.get("urls")
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, str) and item]
    return []


def _generate_via_atlas(
    api_key: str,
    *,
    prompt: str,
    model: str,
    size: str,
    quality: str,
    fmt: str,
    moderation: str,
    output: Optional[str],
    confirmed: bool,
    poll_attempts: int = 20,
    get_json: Optional[Callable[[str], Dict[str, Any]]] = None,
    post_json: Optional[Callable[[str, Dict[str, Any]], Dict[str, Any]]] = None,
    get_bytes: Optional[Callable[[str], bytes]] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> List[Path]:
    """Generate once through Atlas, then poll the prediction with bounded GETs."""
    auth_headers = {"Authorization": f"Bearer {api_key}"}
    if get_json is None:
        atlas_api_host = urlparse(ATLAS_API_BASE_URL).netloc

        def get_json(url: str) -> Dict[str, Any]:
            headers = auth_headers if urlparse(url).netloc == atlas_api_host else None
            return _atlas_get_json(url, headers=headers)
    if post_json is None:
        post_json = lambda url, body: _atlas_post_json_once(
            url, api_key=api_key, payload=body
        )
    if get_bytes is None:
        get_bytes = _atlas_get_bytes

    catalog = get_json(ATLAS_CATALOG_URL)
    if not _atlas_response_ok(catalog):
        raise RuntimeError(f"Atlas catalog returned code {catalog.get('code')}")
    model_entry = _find_atlas_model(catalog, model)
    schema_url = model_entry.get("schema") or model_entry.get("schema_url")
    if not isinstance(schema_url, str) or urlparse(schema_url).scheme != "https":
        raise ValueError("Atlas model catalog is missing an HTTPS schema URL")
    schema = get_json(schema_url)

    payload: Dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "quality": quality,
        "output_format": fmt,
        "moderation": moderation,
    }
    _validate_atlas_payload(schema, payload)

    unit_price = _atlas_unit_price(model_entry)
    logger.warning(
        "Atlas plan: model=%s size=%s quality=%s format=%s unit_price=%s",
        model,
        size,
        quality,
        fmt,
        unit_price,
    )
    if not confirmed:
        raise AtlasConfirmationRequired(
            "Atlas generation is billable. Review the live plan above and rerun with --yes."
        )

    submitted = post_json(f"{ATLAS_API_BASE_URL}/model/generateImage", payload)
    if not _atlas_response_ok(submitted):
        raise RuntimeError(f"Atlas submit returned code {submitted.get('code')}")
    prediction_id = _atlas_prediction_id(submitted)

    completed: Optional[Dict[str, Any]] = None
    for attempt in range(poll_attempts):
        prediction = get_json(f"{ATLAS_API_BASE_URL}/model/prediction/{prediction_id}")
        if not _atlas_response_ok(prediction):
            raise RuntimeError(f"Atlas prediction returned code {prediction.get('code')}")
        data = prediction.get("data")
        status = str(data.get("status", "")).lower() if isinstance(data, dict) else ""
        if status in ATLAS_SUCCESS_STATUSES:
            completed = prediction
            break
        if status in ATLAS_FAILURE_STATUSES:
            detail = data.get("error") if isinstance(data, dict) else None
            raise RuntimeError(f"Atlas prediction {status}: {detail or 'no detail'}")
        if attempt + 1 < poll_attempts:
            sleep_fn(float(min(2**attempt, 8)))
    if completed is None:
        raise TimeoutError(f"Atlas prediction did not finish after {poll_attempts} polls")

    urls = _atlas_output_urls(completed)
    if not urls:
        raise ValueError("Atlas prediction completed without output URLs")
    raw = get_bytes(urls[0])
    out = make_output_path(prompt, output=output, fmt=fmt)
    _save_response_image(raw, out)
    _save_prompt_sidecar(
        out,
        provider="atlas",
        prompt=prompt,
        model=model,
        size=size,
        quality=quality,
        n=1,
        fmt=fmt,
        moderation=moderation,
    )
    return [out]

# ──────────────────────────────────────────────
# Codex backend (ChatGPT/Codex OAuth → Responses API)
# ──────────────────────────────────────────────

_CODEX_CHAT_MODEL = "gpt-5.4"
_CODEX_BASE_URL = "https://chatgpt.com/backend-api/codex"
_CODEX_INSTRUCTIONS = (
    "You are an assistant that must fulfill image generation requests by "
    "using the image_generation tool when provided."
)


def _is_codex_token(key: str) -> bool:
    """Detect if an auth string is a Codex JWT (starts with eyJ)."""
    return key.startswith("eyJ")


def _codex_cloudflare_headers(access_token: str) -> Dict[str, str]:
    """Headers required to avoid Cloudflare 403s on Codex endpoint."""
    try:
        import json as _json
    except ImportError:
        return {
            "User-Agent": "codex_cli_rs/0.0.0 (Hermes Agent)",
            "originator": "codex_cli_rs",
        }
    headers = {
        "User-Agent": "codex_cli_rs/0.0.0 (Hermes Agent)",
        "originator": "codex_cli_rs",
    }
    if not access_token or not access_token.strip():
        return headers
    try:
        parts = access_token.split(".")
        if len(parts) < 2:
            return headers
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = _json.loads(base64.b64decode(payload_b64))
        account_id = payload.get("chatgpt_account_id")
        if account_id:
            headers["ChatGPT-Account-ID"] = str(account_id)
    except Exception:
        pass
    return headers


def _generate_via_codex(
    api_key: str,
    *,
    prompt: str,
    size: str,
    quality: str,
    images: Optional[List[str]] = None,
    n: int = 1,
) -> List[Path]:
    """Generate images via Codex Responses API (chatgpt.com/backend-api/codex).

    Supports txt2img and reference-image edits by passing reference images
    as ``input_image`` content items alongside the text prompt.
    """
    try:
        import openai as _openai
    except ImportError:
        raise RuntimeError("openai package not installed (pip install openai)")

    if n != 1:
        logger.warning("Codex backend only supports n=1; ignoring n=%d", n)

    client = _openai.OpenAI(
        api_key=api_key,
        base_url=_CODEX_BASE_URL,
        default_headers=_codex_cloudflare_headers(api_key),
    )

    # Build input content: text + optional reference images
    content: List[Dict[str, Any]] = [
        {"type": "input_text", "text": prompt},
    ]
    if images:
        for img_path in images:
            img_bytes = _read_image_bytes(img_path)
            ext = Path(img_path).suffix.lower()
            mime_map = {
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".png": "image/png", ".webp": "image/webp",
                ".gif": "image/gif",
            }
            mime = mime_map.get(ext, "image/png")
            content.append({
                "type": "input_image",
                "image_url": (
                    f"data:{mime};base64,"
                    f"{base64.b64encode(img_bytes).decode()}"
                ),
            })

    image_b64: Optional[str] = None
    ref_count = len(images) if images else 0
    logger.info(
        "codex (%d refs) | model=%s size=%s quality=%s prompt=%.80s...",
        ref_count, API_MODEL, size, quality, prompt,
    )

    with client.responses.stream(
        model=_CODEX_CHAT_MODEL,
        store=False,
        instructions=_CODEX_INSTRUCTIONS,
        input=[{
            "type": "message",
            "role": "user",
            "content": content,
        }],
        tools=[{
            "type": "image_generation",
            "model": API_MODEL,
            "size": size,
            "quality": quality,
            "output_format": "png",
            "background": "opaque",
            "partial_images": 1,
        }],
        tool_choice={
            "type": "allowed_tools",
            "mode": "required",
            "tools": [{"type": "image_generation"}],
        },
    ) as stream:
        try:
            for event in stream:
                event_type = getattr(event, "type", "")
                if event_type == "response.output_item.done":
                    item = getattr(event, "item", None)
                    if getattr(item, "type", None) == "image_generation_call":
                        result = getattr(item, "result", None)
                        if isinstance(result, str) and result:
                            image_b64 = result
                elif event_type == "response.image_generation_call.partial_image":
                    partial = getattr(event, "partial_image_b64", None)
                    if isinstance(partial, str) and partial:
                        image_b64 = partial
        except TypeError as e:
            # OpenAI SDK may fail parsing trailing output items
            # (e.g., text message after image_generation_call has None output).
            # The image was already captured from earlier events.
            if "not iterable" not in str(e) and "NoneType" not in str(e):
                raise
            logger.debug("suppressed stream parse error: %s", e)

    # Final-response sweep (best-effort; may fail due to SDK parse issues)
    if not image_b64:
        try:
            final = stream.get_final_response()
            for item in getattr(final, "output", None) or []:
                if getattr(item, "type", None) == "image_generation_call":
                    result = getattr(item, "result", None)
                    if isinstance(result, str) and result:
                        image_b64 = result
        except Exception as e:
            logger.debug("get_final_response sweep skipped: %s", e)

    if not image_b64:
        raise ValueError(
            "Codex response contained no image_generation_call result"
        )

    raw = base64.b64decode(image_b64)
    out = make_output_path(prompt, fmt="png")
    _save_response_image(raw, out)
    _save_prompt_sidecar(
        out,
        prompt=prompt,
        model=API_MODEL,
        size=size,
        quality=quality,
        images=images,
        n=1,
        fmt="png",
        moderation="low",
    )
    return [out]


# ──────────────────────────────────────────────
# .env loading
# ──────────────────────────────────────────────


def _load_dotenv() -> None:
    """Load .env files if python-dotenv is available."""
    try:
        from dotenv import load_dotenv

        for env_path in (Path.cwd() / ".env", Path.home() / ".env"):
            if env_path.exists():
                load_dotenv(env_path, override=False)
    except ImportError:
        pass


# ──────────────────────────────────────────────
# Auth resolution
# ──────────────────────────────────────────────


def _read_pi_codex_token() -> Optional[str]:
    """Try to read Codex OAuth token from pi agent auth.json."""
    auth_file = Path.home() / ".pi" / "agent" / "auth.json"
    if not auth_file.exists():
        return None
    try:
        data = json.loads(auth_file.read_text())
        codex = data.get("openai-codex", {})
        token = codex.get("access", "")
        if isinstance(token, str) and token.strip():
            return token.strip()
    except Exception:
        pass
    return None


def _read_codex_token() -> Optional[str]:
    """Try to read Codex OAuth token from Hermes auth store."""
    try:
        sys.path.insert(0, str(HERMES_HOME / "hermes-agent"))
        from agent.auxiliary_client import _read_codex_access_token

        token = _read_codex_access_token()
        if isinstance(token, str) and token.strip():
            return token.strip()
    except Exception:
        pass
    return None


def _read_config_api_key() -> Optional[str]:
    """Try config.yaml → image_gen.openai.api_key."""
    try:
        from hermes_cli.config import load_config

        cfg = load_config()
        section = cfg.get("image_gen") if isinstance(cfg, dict) else None
        if isinstance(section, dict):
            openai_cfg = section.get("openai")
            if isinstance(openai_cfg, dict):
                key = openai_cfg.get("api_key")
                if isinstance(key, str) and key.strip():
                    return key.strip()
    except Exception:
        pass
    return None


def resolve_api_key() -> Optional[str]:
    """Resolve API key: env → .env files → pi auth → Codex token → config."""
    _load_dotenv()
    env_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if env_key:
        return env_key
    pi_token = _read_pi_codex_token()
    if pi_token:
        return pi_token
    codex_token = _read_codex_token()
    if codex_token:
        return codex_token
    return _read_config_api_key()


# ──────────────────────────────────────────────
# Size parsing & validation
# ──────────────────────────────────────────────


def parse_size(raw: str) -> str:
    """Normalize a size string to WxH.

    Accepts shortcuts (1k, square, 2k, 4k, landscape, portrait, wide, tall)
    or literal WxH strings.
    """
    raw = raw.strip().lower()
    if raw in SIZE_SHORTCUTS:
        return SIZE_SHORTCUTS[raw]
    if "x" in raw:
        parts = raw.split("x")
        if len(parts) == 2:
            try:
                w, h = int(parts[0]), int(parts[1])
                _validate_dimensions(w, h)
                return f"{w}x{h}"
            except ValueError:
                pass
    logger.warning("Invalid size '%s', falling back to %s", raw, DEFAULT_SIZE)
    return DEFAULT_SIZE


def _validate_dimensions(w: int, h: int) -> None:
    """Validate against gpt-image-2 constraints."""
    total = w * h
    if total < MIN_TOTAL_PX:
        raise ValueError(f"Total pixels {total:,} below minimum {MIN_TOTAL_PX:,}")
    if total > MAX_TOTAL_PX:
        raise ValueError(f"Total pixels {total:,} exceeds maximum {MAX_TOTAL_PX:,}")
    if w > MAX_SINGLE_EDGE or h > MAX_SINGLE_EDGE:
        raise ValueError(f"Single edge exceeds max {MAX_SINGLE_EDGE}px")
    if w % 16 != 0 or h % 16 != 0:
        raise ValueError("Dimensions must be multiples of 16")
    if max(w, h) / min(w, h) > MAX_RATIO:
        raise ValueError(f"Aspect ratio exceeds {MAX_RATIO}:1")


# ──────────────────────────────────────────────
# Smart output naming
# ──────────────────────────────────────────────


def _slugify(text: str, max_len: int = 60) -> str:
    """Turn prompt text into a filename-safe slug."""
    slug = re.sub(r"[^\w\s-]", "", text.lower())
    slug = re.sub(r"[-\s]+", "-", slug).strip("-")
    return slug[:max_len]


def make_output_path(
    prompt: str,
    output: Optional[str] = None,
    fmt: str = "png",
) -> Path:
    """Determine output file path.

    Priority: explicit --output → prompt-slug + timestamp → UUID fallback.
    """
    if output:
        p = Path(output).expanduser().resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    slug = _slugify(prompt) or "image"
    short = uuid.uuid4().hex[:6]
    return CACHE_DIR / f"{ts}_{slug}_{short}.{fmt}"


# ──────────────────────────────────────────────
# Image encode / decode
# ──────────────────────────────────────────────


def _read_image_bytes(path: str) -> bytes:
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(f"Image not found: {p}")
    return p.read_bytes()


def _save_response_image(raw: bytes, output_path: Path) -> Path:
    output_path.write_bytes(raw)
    return output_path


def _save_prompt_sidecar(
    image_path: Path,
    *,
    provider: str = "openai",
    prompt: str,
    model: str,
    size: str,
    quality: str,
    images: Optional[List[str]] = None,
    mask: Optional[str] = None,
    n: int = 1,
    fmt: str = "png",
    moderation: str = "low",
    background: Optional[str] = None,
    compression: Optional[int] = None,
    input_fidelity: Optional[str] = None,
    revised_prompt: Optional[str] = None,
) -> Path:
    """Save a .prompt.txt sidecar alongside the generated image."""
    sidecar_path = image_path.with_suffix(".prompt.txt")
    lines = [
        f"# GPT Image 2 — Prompt Sidecar",
        f"# Generated: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"",
        f"provider: {provider}",
        f"prompt: {prompt}",
        f"model: {model}",
        f"size: {size}",
        f"quality: {quality}",
        f"format: {fmt}",
        f"n: {n}",
        f"moderation: {moderation}",
    ]
    if background:
        lines.append(f"background: {background}")
    if compression is not None:
        lines.append(f"compression: {compression}")
    if input_fidelity:
        lines.append(f"input_fidelity: {input_fidelity}")
    if images:
        lines.append(f"reference_images: {', '.join(images)}")
    if mask:
        lines.append(f"mask: {mask}")
    if revised_prompt:
        lines.append(f"revised_prompt: {revised_prompt}")

    sidecar_path.write_text("\n".join(lines) + "\n")
    return sidecar_path


# ──────────────────────────────────────────────
# Model-specific safety
# ──────────────────────────────────────────────


def _model_rejects_input_fidelity(model: str) -> bool:
    """gpt-image-2 rejects ``input_fidelity`` — strip it."""
    return model.strip().lower().startswith("gpt-image-2")


# ──────────────────────────────────────────────
# Generation
# ──────────────────────────────────────────────


def generate(
    client: Any,
    *,
    prompt: str,
    model: str = API_MODEL,
    size: str,
    quality: str,
    images: Optional[List[str]] = None,
    mask: Optional[str] = None,
    n: int = 1,
    fmt: str = "png",
    moderation: str = "low",
    background: Optional[str] = None,
    compression: Optional[int] = None,
    input_fidelity: Optional[str] = None,
) -> List[Path]:
    """Run generation or edit, return list of saved file paths."""

    # Shared base payload
    payload: Dict[str, Any] = {
        "model": model,
        "prompt": prompt,
        "size": size,
        "n": n,
        "quality": quality,
        "moderation": moderation,
    }

    # Output format
    payload["response_format"] = fmt

    # Background (opaque vs auto)
    if background:
        payload["background"] = background

    # Compression (jpeg/webp only)
    if compression is not None and fmt in ("jpeg", "webp"):
        payload["compression"] = compression

    # Input fidelity — strip for gpt-image-2
    if input_fidelity and not _model_rejects_input_fidelity(model):
        payload["input_fidelity"] = input_fidelity

    # --- Endpoint routing ---
    has_images = bool(images)

    # images.edit does not accept 'moderation'
    if has_images:
        payload.pop("moderation", None)

    if not has_images:
        # Text-to-image
        logger.info(
            "generate | model=%s size=%s quality=%s n=%d prompt=%.80s...",
            model, size, quality, n, prompt,
        )
        response = client.images.generate(**payload)

    elif mask:
        # Inpainting: image + mask → images.edit
        if len(images) > 1:
            raise ValueError("Inpainting supports exactly one reference image (got %d)" % len(images))
        logger.info(
            "edit (inpaint) | ref=%s mask=%s prompt=%.80s...",
            images[0], mask, prompt,
        )
        image_data = _read_image_bytes(images[0])
        mask_data = _read_image_bytes(mask)
        response = client.images.edit(
            image=image_data,
            mask=mask_data,
            **payload,
        )

    else:
        # Reference edit (single or multi)
        logger.info(
            "edit (%d refs) | prompt=%.80s...",
            len(images), prompt,
        )
        if len(images) == 1:
            response = client.images.edit(
                image=_read_image_bytes(images[0]),
                **payload,
            )
        else:
            # Multi-reference: pack as tuple of bytes
            refs = tuple(_read_image_bytes(p) for p in images)
            response = client.images.edit(
                image=refs,
                **payload,
            )

    # --- Parse response ---
    data = getattr(response, "data", None) or []
    if not data:
        raise ValueError("API returned no image data")

    saved: List[Path] = []
    for i, item in enumerate(data):
        b64 = getattr(item, "b64_json", None)
        url = getattr(item, "url", None)
        revised_prompt = getattr(item, "revised_prompt", None)

        raw: Optional[bytes] = None
        if b64:
            raw = base64.b64decode(b64)
        elif url:
            with url_request.urlopen(url, timeout=300) as r:
                raw = r.read()
        else:
            raise ValueError("Response item has neither b64_json nor url")

        suffix = f"_{i + 1}" if n > 1 else ""
        out = make_output_path(prompt + suffix, fmt=fmt)
        _save_response_image(raw, out)
        _save_prompt_sidecar(
            out,
            prompt=prompt,
            model=model,
            size=size,
            quality=quality,
            images=images,
            mask=mask,
            n=n,
            fmt=fmt,
            moderation=moderation,
            background=background,
            compression=compression if compression and fmt in ("jpeg", "webp") else None,
            input_fidelity=input_fidelity,
            revised_prompt=revised_prompt,
        )
        saved.append(out)

    return saved


# ──────────────────────────────────────────────
# CLI
# ──────────────────────────────────────────────


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="gpt-image",
        description="GPT Image 2 — image generation via OpenAI or optional Atlas provider.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""\
Exit codes: 0=success, 1=API error, 2=bad arguments

Examples:
  %(prog)s -p "a cat astronaut on the moon"
  %(prog)s -p "cyberpunk style" -i photo.jpg --quality high
  %(prog)s -p "replace sky with aurora" -i photo.jpg -m sky_mask.png
  %(prog)s -p "collab poster" -i cat.png -i logo.png -f out.png
  %(prog)s -p "..." --size 2k --quality high --format jpeg --compression 85
  %(prog)s --provider atlas -p "a cat astronaut" --quality medium --yes
""",
    )

    # ── Required ──
    p.add_argument("-p", "--prompt", required=True, help="Text prompt or edit instruction")

    # ── Images ──
    p.add_argument("-i", "--image", action="append", dest="images",
                   help="Reference image(s). Repeat for multi-ref. Triggers images.edit endpoint.")
    p.add_argument("-m", "--mask", help="Alpha-channel PNG mask for inpainting (requires -i)")

    # ── Output ──
    p.add_argument("-f", "--output", help="Output file path (default: auto-named under cache dir)")
    p.add_argument("-n", "--n", type=int, default=1, help="Number of images to generate (default: 1)")

    # ── Quality & size ──
    p.add_argument("--provider", choices=["openai", "atlas"], default="openai",
                   help="Generation provider (default: openai)")
    p.add_argument("--model",
                   help="Model ID (default depends on provider)")
    p.add_argument("--quality", "-q", choices=sorted(QUALITIES), default=DEFAULT_QUALITY,
                   help=f"Output quality (default: {DEFAULT_QUALITY})")
    p.add_argument("--size", "-s", default=DEFAULT_SIZE,
                   help=f"Size: shortcut ({', '.join(SIZE_SHORTCUTS)}) or WxH. Default: {DEFAULT_SIZE}")

    # ── Format ──
    p.add_argument("--format", choices=sorted(FORMATS), default="png",
                   help="Output format (default: png)")
    p.add_argument("--compression", type=int, metavar="0-100",
                   help="Compression level for jpeg/webp output")

    # ── Moderation & background ──
    p.add_argument("--moderation", choices=sorted(MODERATION_LEVELS), default="low",
                   help="Content moderation level (default: low)")
    p.add_argument("--background", choices=["opaque", "auto"],
                   help="Background handling (opaque disables transparency)")

    # ── Advanced ──
    p.add_argument("--input-fidelity", choices=["low", "high"],
                   help="Input fidelity for edits (auto-stripped for gpt-image-2)")
    p.add_argument("--api-key", help="Override the selected provider's API key")
    p.add_argument("--yes", action="store_true",
                   help="Confirm the live Atlas price plan and submit one billable request")

    # ── Output control ──
    p.add_argument("--json", action="store_true", help="Output results as JSON")
    p.add_argument("--verbose", "-v", action="store_true", help="Verbose logging")

    return p


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()

    if args.verbose:
        logging.basicConfig(level=logging.DEBUG, format="%(levelname)s %(message)s")
    else:
        logging.basicConfig(level=logging.WARNING, format="%(message)s")

    # ── Validate args ──
    if args.mask and not args.images:
        logger.error("--mask requires at least one --image (-i)")
        sys.exit(2)

    if args.n < 1:
        logger.error("--n must be >= 1")
        sys.exit(2)

    model = args.model or (
        os.environ.get("ATLASCLOUD_IMAGE_MODEL", ATLAS_API_MODEL)
        if args.provider == "atlas"
        else API_MODEL
    )

    # ── Resolve auth ──
    if args.provider == "atlas":
        _load_dotenv()
        api_key = args.api_key or os.environ.get("ATLASCLOUD_API_KEY", "").strip()
    else:
        api_key = args.api_key or resolve_api_key()
    if not api_key:
        if args.provider == "atlas":
            logger.error("No Atlas API key found. Set ATLASCLOUD_API_KEY or pass --api-key")
        else:
            logger.error(
                "No API key found. Options:\n"
                "  • export OPENAI_API_KEY=...\n"
                "  • Create ~/.env with OPENAI_API_KEY=...\n"
                "  • Run `hermes auth codex` or set up ~/.pi/agent/auth.json\n"
                "  • Pass --api-key"
            )
        sys.exit(2)

    # ── Parse size ──
    try:
        size = parse_size(args.size)
    except ValueError as e:
        logger.error("Invalid size: %s", e)
        sys.exit(2)

    # ── Generate ──
    if args.provider == "atlas":
        if args.images or args.mask:
            logger.error("Atlas provider currently supports text-to-image only")
            sys.exit(2)
        if args.n != 1:
            logger.error("Atlas provider currently supports exactly one image per request")
            sys.exit(2)
        if args.format not in ("png", "jpeg"):
            logger.error("Atlas provider supports png or jpeg output")
            sys.exit(2)

    use_codex = args.provider == "openai" and _is_codex_token(api_key)
    # Codex backend does not support mask inpainting
    if use_codex and args.mask:
        logger.error("Codex backend does not support --mask inpainting")
        sys.exit(2)

    # Format handling (non-Codex path only)
    if args.compression is not None and args.format not in ("jpeg", "webp"):
        logger.warning("--compression is only meaningful for jpeg/webp; ignoring")

    # Strip input_fidelity for gpt-image-2 (non-Codex path only)
    input_fidelity = args.input_fidelity
    if input_fidelity and _model_rejects_input_fidelity(model):
        logger.debug("input_fidelity stripped (gpt-image-2 rejects it)")
        input_fidelity = None

    try:
        if args.provider == "atlas":
            saved = _generate_via_atlas(
                api_key,
                prompt=args.prompt,
                model=model,
                size=size,
                quality=args.quality,
                fmt=args.format,
                moderation=args.moderation,
                output=args.output,
                confirmed=args.yes,
            )
        elif use_codex:
            saved = _generate_via_codex(
                api_key,
                prompt=args.prompt,
                size=size,
                quality=args.quality,
                images=args.images,
                n=args.n,
            )
        else:
            import openai as _openai_check  # noqa: F401
            client = _openai_check.OpenAI(api_key=api_key)
            saved = generate(
                client,
                prompt=args.prompt,
                model=model,
                size=size,
                quality=args.quality,
                images=args.images,
                mask=args.mask,
                n=args.n,
                fmt=args.format,
                moderation=args.moderation,
                background=args.background,
                compression=args.compression,
                input_fidelity=input_fidelity,
            )
    except AtlasConfirmationRequired as e:
        logger.error("%s", e)
        sys.exit(2)
    except Exception as e:
        logger.error("Generation failed: %s", e)
        sys.exit(1)

    # ── Output ──
    if args.json:
        result = {
            "success": True,
            "provider": args.provider,
            "model": model,
            "prompt": args.prompt,
            "size": size,
            "quality": args.quality,
            "format": args.format,
            "images": [str(p) for p in saved],
        }
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        # Always output prompt + image path together
        print("── PROMPT ──")
        print(args.prompt)
        print("── IMAGE ──")
        for p in saved:
            print(p)
        print("── PARAMS ──")
        print(
            f"provider={args.provider} model={model} size={size} "
            f"quality={args.quality} format={args.format}"
        )

    sys.exit(0)


if __name__ == "__main__":
    main()
