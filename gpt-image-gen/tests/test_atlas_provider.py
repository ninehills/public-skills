import importlib.util
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).parents[1] / "scripts" / "gen.py"
SPEC = importlib.util.spec_from_file_location("gpt_image_gen", SCRIPT)
assert SPEC and SPEC.loader
gen = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gen)


MODEL = gen.ATLAS_API_MODEL
SCHEMA_URL = "https://static.example.test/model-schema.json"


def catalog():
    return {
        "code": 200,
        "data": {
            "groups": [
                {
                    "models": [
                        {
                            "model": MODEL,
                            "display_console": True,
                            "schema": SCHEMA_URL,
                            "price": {"actual": {"base_price": "0.009"}},
                        }
                    ]
                }
            ]
        },
    }


def schema():
    return {
        "components": {
            "schemas": {
                "Input": {
                    "required": ["model", "prompt"],
                    "properties": {
                        "prompt": {"type": "string"},
                        "size": {"enum": ["1024x1024"]},
                        "quality": {"enum": ["medium", "high"]},
                        "output_format": {"enum": ["jpeg", "png"]},
                        "moderation": {"type": "string"},
                    },
                }
            }
        }
    }


class AtlasProviderTests(unittest.TestCase):
    def test_finds_exact_visible_model_and_price_in_nested_catalog(self):
        entry = gen._find_atlas_model(catalog(), MODEL)

        self.assertEqual(entry["model"], MODEL)
        self.assertEqual(gen._atlas_unit_price(entry), "0.009")

    def test_schema_rejects_unsupported_enum_value(self):
        payload = {
            "model": MODEL,
            "prompt": "test",
            "size": "2048x2048",
            "quality": "medium",
            "output_format": "png",
            "moderation": "low",
        }

        with self.assertRaisesRegex(ValueError, "Atlas size must be one of"):
            gen._validate_atlas_payload(schema(), payload)

    def test_unconfirmed_preflight_never_posts(self):
        post_calls = []

        def get_json(url):
            return schema() if url == SCHEMA_URL else catalog()

        def post_json(url, payload):
            post_calls.append((url, payload))
            raise AssertionError("unconfirmed preflight must not POST")

        with self.assertRaises(gen.AtlasConfirmationRequired):
            gen._generate_via_atlas(
                "test-key",
                prompt="test",
                model=MODEL,
                size="1024x1024",
                quality="medium",
                fmt="png",
                moderation="low",
                output=None,
                confirmed=False,
                get_json=get_json,
                post_json=post_json,
                sleep_fn=lambda _: None,
            )

        self.assertEqual(post_calls, [])

    def test_confirmed_generation_posts_once_then_polls_get(self):
        post_calls = []
        prediction_reads = iter(
            [
                {"code": 200, "data": {"status": "processing"}},
                {
                    "code": 200,
                    "data": {
                        "status": "completed",
                        "outputs": ["https://cdn.example.test/result.png"],
                    },
                },
            ]
        )

        def get_json(url):
            if url == gen.ATLAS_CATALOG_URL:
                return catalog()
            if url == SCHEMA_URL:
                return schema()
            return next(prediction_reads)

        def post_json(url, payload):
            post_calls.append((url, payload))
            return {"code": 200, "data": {"id": "prediction-1"}}

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "result.png"
            saved = gen._generate_via_atlas(
                "test-key",
                prompt="test",
                model=MODEL,
                size="1024x1024",
                quality="medium",
                fmt="png",
                moderation="low",
                output=str(output),
                confirmed=True,
                get_json=get_json,
                post_json=post_json,
                get_bytes=lambda _: b"image-bytes",
                sleep_fn=lambda _: None,
            )

            resolved_output = output.resolve()
            self.assertEqual(saved, [resolved_output])
            self.assertEqual(resolved_output.read_bytes(), b"image-bytes")
            self.assertIn(
                "provider: atlas",
                resolved_output.with_suffix(".prompt.txt").read_text(),
            )

        self.assertEqual(len(post_calls), 1)
        self.assertEqual(post_calls[0][1]["model"], MODEL)


if __name__ == "__main__":
    unittest.main()
