import io
import zipfile
from pathlib import PurePosixPath

ALLOWED_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".md", ".txt", ".zip", ".png", ".jpg", ".jpeg"}


class FileValidationError(ValueError):
    """Raised when an uploaded file fails security or size checks."""


def validate_upload_metadata(filename: str, file_size: int, max_bytes: int) -> str:
    ext = PurePosixPath(filename.lower()).suffix
    if ext not in ALLOWED_EXTENSIONS:
        raise FileValidationError(f"Unsupported file extension: {ext or 'none'}")
    if file_size > max_bytes:
        raise FileValidationError(f"File exceeds {max_bytes // (1024 * 1024)} MB limit")
    return ext


def validate_zip_bytes(data: bytes, max_uncompressed_bytes: int) -> list[str]:
    """Inspect a ZIP archive for Zip Slip (path traversal) and Zip Bomb risks."""
    total_size = 0
    names: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
            for info in zf.infolist():
                norm = PurePosixPath(info.filename)
                if norm.is_absolute() or ".." in norm.parts:
                    raise FileValidationError(f"Unsafe ZIP entry path: {info.filename}")
                total_size += info.file_size
                if total_size > max_uncompressed_bytes:
                    raise FileValidationError("ZIP archive exceeds uncompressed size limit")
                names.append(info.filename)
    except zipfile.BadZipFile as exc:
        raise FileValidationError("Invalid or corrupted ZIP archive") from exc
    return names
