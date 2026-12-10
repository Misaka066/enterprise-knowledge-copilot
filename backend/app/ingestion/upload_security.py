"""Fail-closed upload identification and archive safety checks."""

from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath

from app.config import settings


class UnsafeUpload(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class UploadScanResult:
    mime_type: str
    scanner: str = "builtin-v1"


_MIME_BY_EXTENSION = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".csv": "text/csv",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_MIME_ALIASES = {
    "application/octet-stream",
    "application/zip",
    "image/jpg",
    "text/x-markdown",
    # Windows reports CSV files as Excel documents; content is checked below.
    "application/vnd.ms-excel",
    "text/comma-separated-values",
    "",
}
_EICAR_MARKER = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"


def _suffix(filename: str) -> str:
    name = filename.casefold()
    for extension in sorted(_MIME_BY_EXTENSION, key=len, reverse=True):
        if name.endswith(extension):
            return extension
    return ""


_OOXML_REQUIRED = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml"}


def _check_docx(data: bytes, extension: str = ".docx") -> None:
    label = "Excel 工作簿" if extension == ".xlsx" else "Word 文档"
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            if len(entries) > settings.max_archive_entries:
                raise UnsafeUpload("archive_entry_limit", "Archive contains too many entries")
            total_compressed = 0
            total_uncompressed = 0
            names: set[str] = set()
            for entry in entries:
                normalized = PurePosixPath(entry.filename.replace("\\", "/"))
                if normalized.is_absolute() or ".." in normalized.parts:
                    raise UnsafeUpload("archive_path_traversal", "Archive path is unsafe")
                if entry.flag_bits & 0x1:
                    raise UnsafeUpload("archive_encrypted", "Encrypted archives are not supported")
                if normalized.suffix.casefold() in {".zip", ".7z", ".rar", ".tar", ".gz"}:
                    raise UnsafeUpload("nested_archive", "Nested archives are not supported")
                names.add(normalized.as_posix())
                total_compressed += max(1, entry.compress_size)
                total_uncompressed += entry.file_size
            if total_uncompressed > settings.max_archive_uncompressed_bytes:
                raise UnsafeUpload("archive_uncompressed_limit", "Archive expands beyond the limit")
            if total_uncompressed > total_compressed * settings.max_archive_compression_ratio:
                raise UnsafeUpload("archive_compression_ratio", "Archive compression ratio is unsafe")
            if "[Content_Types].xml" not in names or _OOXML_REQUIRED[extension] not in names:
                raise UnsafeUpload(
                    f"{extension.lstrip('.')}_structure_invalid",
                    f"{label}结构无效，请重新导出为有效的 {extension} 文件后再上传。",
                )
    except zipfile.BadZipFile as exc:
        raise UnsafeUpload(
            f"{extension.lstrip('.')}_structure_invalid",
            f"{label}无法读取，请重新导出为有效的 {extension} 文件后再上传。",
        ) from exc


def _detected_mime(extension: str, data: bytes) -> str:
    expected = _MIME_BY_EXTENSION.get(extension)
    if expected is None:
        raise UnsafeUpload("unsupported_file_type", "Unsupported file type")
    if extension == ".pdf" and not data.startswith(b"%PDF-"):
        raise UnsafeUpload("mime_mismatch", "PDF signature does not match the filename")
    if extension == ".png" and not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise UnsafeUpload("mime_mismatch", "PNG signature does not match the filename")
    if extension in {".jpg", ".jpeg"} and not data.startswith(b"\xff\xd8\xff"):
        raise UnsafeUpload("mime_mismatch", "JPEG signature does not match the filename")
    if extension == ".webp" and not (
        len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
    ):
        raise UnsafeUpload("mime_mismatch", "WebP signature does not match the filename")
    if extension in {".docx", ".xlsx"}:
        if not data.startswith(b"PK\x03\x04"):
            raise UnsafeUpload(
                "mime_mismatch", f"{extension.lstrip('.').upper()} signature does not match the filename"
            )
        _check_docx(data, extension)
    if extension == ".csv":
        from app.ingestion.parsers.csv import decode_csv

        try:
            decode_csv(data)
        except ValueError as exc:
            raise UnsafeUpload("text_encoding_invalid", "CSV 文件需要 UTF-8 或 GB18030 编码") from exc
    if extension in {".txt", ".md", ".markdown"}:
        try:
            data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise UnsafeUpload("text_encoding_invalid", "Text uploads must be UTF-8") from exc
    if extension in {".png", ".jpg", ".jpeg", ".webp"}:
        try:
            import fitz

            image = fitz.Pixmap(data)
            if image.width <= 0 or image.height <= 0:
                raise ValueError("invalid image dimensions")
        except Exception as exc:
            raise UnsafeUpload("image_structure_invalid", "图片文件无法读取，请重新导出为有效图片后再上传。") from exc
    return expected


def scan_upload(filename: str, declared_mime: str, data: bytes) -> UploadScanResult:
    if not data:
        raise UnsafeUpload("empty_file", "File is empty")
    if _EICAR_MARKER in data:
        raise UnsafeUpload("malware_detected", "Upload matched a blocked malware signature")
    extension = _suffix(filename)
    detected = _detected_mime(extension, data)
    declared = declared_mime.split(";", 1)[0].strip().casefold()
    if declared not in _MIME_ALIASES and declared != detected:
        raise UnsafeUpload("mime_mismatch", "Declared MIME type does not match file content")
    return UploadScanResult(mime_type=detected)
