import io
import unittest
import zipfile
from unittest.mock import patch

from app.ingestion.upload_security import UnsafeUpload, scan_upload


def _docx(entries: dict[str, bytes]) -> bytes:
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return output.getvalue()


class UploadSecurityTest(unittest.TestCase):
    def test_pdf_magic_must_match_extension_and_declared_mime(self) -> None:
        result = scan_upload("policy.pdf", "application/pdf", b"%PDF-1.7\n%%EOF")
        self.assertEqual("application/pdf", result.mime_type)

        with self.assertRaises(UnsafeUpload) as raised:
            scan_upload("policy.pdf", "application/pdf", b"not a pdf")
        self.assertEqual("mime_mismatch", raised.exception.code)

    def test_eicar_signature_is_rejected_before_persistence(self) -> None:
        marker = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
        with self.assertRaises(UnsafeUpload) as raised:
            scan_upload("blocked.txt", "text/plain", marker)
        self.assertEqual("malware_detected", raised.exception.code)

    def test_truncated_image_is_rejected_after_magic_byte_check(self) -> None:
        with self.assertRaises(UnsafeUpload) as raised:
            scan_upload("broken.png", "image/png", b"\x89PNG\r\n\x1a\nbroken")
        self.assertEqual("image_structure_invalid", raised.exception.code)
        self.assertIn("图片文件无法读取", str(raised.exception))

    def test_docx_requires_safe_paths_and_bounded_expansion(self) -> None:
        valid = _docx(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<document/>",
            }
        )
        self.assertEqual(
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            scan_upload(
                "policy.docx",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                valid,
            ).mime_type,
        )

        traversal = _docx(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"<document/>",
                "../escape": b"bad",
            }
        )
        with self.assertRaises(UnsafeUpload) as raised:
            scan_upload("policy.docx", "application/zip", traversal)
        self.assertEqual("archive_path_traversal", raised.exception.code)

        bomb = _docx(
            {
                "[Content_Types].xml": b"<Types/>",
                "word/document.xml": b"0" * 4096,
            }
        )
        with patch(
            "app.ingestion.upload_security.settings.max_archive_uncompressed_bytes",
            128,
        ):
            with self.assertRaises(UnsafeUpload) as raised:
                scan_upload("policy.docx", "application/zip", bomb)
        self.assertEqual("archive_uncompressed_limit", raised.exception.code)

    def test_bad_docx_uses_user_readable_chinese_message(self) -> None:
        with self.assertRaises(UnsafeUpload) as raised:
            scan_upload("policy.docx", "application/zip", b"PK\x03\x04broken")
        self.assertEqual("docx_structure_invalid", raised.exception.code)
        self.assertIn("Word 文档无法读取", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
