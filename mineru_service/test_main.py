"""Regression tests for MinerU 3.x output normalization."""

from __future__ import annotations

import base64
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


_SPEC = importlib.util.spec_from_file_location(
    "mineru_service_main", Path(__file__).with_name("main.py")
)
assert _SPEC and _SPEC.loader
_MAIN = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _MAIN
_SPEC.loader.exec_module(_MAIN)


class ContentListNormalizationTest(unittest.TestCase):
    def test_v2_page_wrappers_and_nested_content_are_normalized(self) -> None:
        payload = [
            [
                {
                    "type": "paragraph",
                    "content": {
                        "paragraph_content": [
                            {"type": "text", "content": "P1 事件响应目标"}
                        ]
                    },
                    "bbox": [1, 2, 3, 4],
                },
                {
                    "type": "table",
                    "content": {
                        "html": "<table><tr><td>15 分钟</td></tr></table>",
                        "image_source": {"path": "images/table.jpg"},
                    },
                    "bbox": [5, 6, 7, 8],
                },
            ]
        ]

        result = _MAIN._normalize_content_list(
            payload, engine="mineru_pipeline", request_id="req-1"
        )

        self.assertEqual(1, result["page_count"])
        self.assertEqual(["text", "table"], [item["type"] for item in result["blocks"]])
        self.assertIn("P1 事件响应目标", result["blocks"][0]["text"])
        self.assertIn("15 分钟", result["blocks"][1]["text"])
        self.assertEqual("images/table.jpg", result["assets"][0]["file_ref"])

    def test_nested_asset_reference_is_resolved_before_temp_directory_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output_dir = Path(tmp)
            image = output_dir / "document" / "auto" / "images" / "table.jpg"
            image.parent.mkdir(parents=True)
            image.write_bytes(b"image-bytes")
            result = {
                "assets": [{"file_ref": "images/table.jpg"}],
                "artifacts": [],
            }

            _MAIN._attach_artifact_payloads(result, output_dir)

            asset = result["assets"][0]
            self.assertEqual("document/auto/images/table.jpg", asset["file_ref"])
            self.assertEqual("image-bytes", base64.b64decode(asset["content_base64"]).decode())


if __name__ == "__main__":
    unittest.main()
