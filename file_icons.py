"""Classify directory entries for Dpane's own file icons."""

from pathlib import Path

from gi.repository import Gio, GLib


CODE_SUFFIXES = {".py", ".pyw", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".rs",
                 ".html", ".htm", ".css", ".sh", ".bash", ".zsh", ".c", ".h", ".cpp",
                 ".hpp", ".go", ".java", ".rb", ".php", ".pl", ".lua", ".sql"}
TEXT_SUFFIXES = {".txt", ".md", ".markdown", ".log", ".csv"}
DOCUMENT_SUFFIXES = {".pdf", ".doc", ".docx", ".odt", ".xls", ".xlsx", ".ods", ".ppt", ".pptx", ".odp"}
ARCHIVE_SUFFIXES = {".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar", ".zst", ".tgz"}


def classify(name: str, content_type: str | None) -> str:
    """Return one of the fixed icon names; never infer executability from mode bits."""
    suffix = Path(name).suffix.lower()
    mime = content_type or ""
    if mime in {"application/x-executable", "application/x-pie-executable", "application/x-sharedlib",
                "application/vnd.appimage"}:
        return "executable"
    if suffix in CODE_SUFFIXES or mime in {"application/x-shellscript", "application/javascript",
                                          "application/x-python", "application/x-perl", "application/x-php"}:
        return "code"
    if suffix in TEXT_SUFFIXES:
        return "text"
    if suffix in DOCUMENT_SUFFIXES or mime == "application/pdf" or mime.startswith((
        "application/vnd.oasis.opendocument.", "application/vnd.openxmlformats-officedocument.",
        "application/msword", "application/vnd.ms-")):
        return "document"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("audio/"):
        return "audio"
    if mime.startswith("video/"):
        return "video"
    if suffix in ARCHIVE_SUFFIXES or mime in {"application/zip", "application/x-tar", "application/gzip",
                                              "application/x-7z-compressed", "application/vnd.rar"}:
        return "archive"
    if mime.startswith("text/"):
        return "code" if mime in {"text/html", "text/css", "text/javascript", "text/x-python", "text/rust"} else "text"
    return "unknown"


def icon_for_entry(parent: Path, info: Gio.FileInfo) -> tuple[str, bool]:
    is_link = info.get_is_symlink()
    name = info.get_name()
    file_type = info.get_file_type()
    content_type = info.get_content_type()
    if is_link:
        try:
            target = (parent / name).resolve(strict=True)
            if file_type == Gio.FileType.DIRECTORY:
                return "folder", True
            # GIO may infer MIME from the link's name; use the target's name instead.
            target_info = Gio.File.new_for_path(str(target)).query_info(
                "standard::type,standard::content-type", Gio.FileQueryInfoFlags.NONE, None)
            file_type, content_type, name = target_info.get_file_type(), target_info.get_content_type(), target.name
        except FileNotFoundError:
            return "broken-link", True
        except (OSError, RuntimeError, GLib.Error):
            return "unknown", True
    if file_type == Gio.FileType.DIRECTORY:
        return "folder", is_link
    if file_type != Gio.FileType.REGULAR:
        return "unknown", is_link
    return classify(name, content_type), is_link
