"""Path-jailed Files & Docs skill: search, read (text + PDF), write, move, Recycle Bin trash, and Downloads organizer."""

import fnmatch
import os
import re
import shutil
from pathlib import Path

import pypdf
import send2trash

import cancellation
import guard
import skills

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent

ALLOWED_ROOTS: list[Path] = [
    Path.home() / "Desktop",
    Path.home() / "Documents",
    Path.home() / "Downloads",
    WORKSPACE_ROOT,
]

_SENSITIVE_NAMES = {".env", ".master.key", "vault.json"}
_SENSITIVE_SUFFIXES = (".pem", ".key", ".keystore", ".jks")
_SYSTEM_DIR_NAMES = {"program files", "program files (x86)"}

_DOWNLOAD_CATEGORIES: dict[str, tuple[str, ...]] = {
    "Documents": (".pdf", ".doc", ".docx", ".txt", ".md", ".rtf", ".odt", ".csv", ".xlsx", ".xls", ".pptx", ".ppt"),
    "Images": (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico", ".heic"),
    "Videos": (".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv", ".flv"),
    "Audio": (".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".wma"),
    "Archives": (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"),
    "Installers": (".exe", ".msi", ".msix", ".dmg", ".deb", ".rpm", ".apk"),
    "Code": (".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css", ".json", ".yaml", ".yml", ".sql", ".cpp", ".c", ".h", ".java"),
}


def _check_cancelled() -> None:
    tok = cancellation.current_token()
    if tok is not None:
        tok.throw_if_cancelled()


def _norm_slash(p: Path | str) -> str:
    norm = str(p).replace("\\", "/").lower()
    if norm.startswith("//?/unc/"):
        norm = "//" + norm[8:]
    elif norm.startswith("//?/"):
        norm = norm[4:]
    return norm


def _is_blocked_system_path(p: Path) -> bool:
    norm = _norm_slash(p)
    if re.match(r"^[a-z]:/windows(/|$)", norm) or norm == "/windows" or norm.startswith("/windows/"):
        return True
    for part in norm.split("/"):
        low = part.rstrip("\\/").lower()
        if low in _SYSTEM_DIR_NAMES:
            return True
    return False


def _is_sensitive_path(p: Path) -> bool:
    norm = _norm_slash(p)
    for part in norm.split("/"):
        low = part.rstrip("\\/").lower()
        if not low:
            continue
        if low == ".git" or low in _SENSITIVE_NAMES or low.startswith(".env."):
            return True
    name = p.name.lower()
    if any(name.endswith(sfx) for sfx in _SENSITIVE_SUFFIXES):
        return True
    return False


def _resolved_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()
    for r in ALLOWED_ROOTS:
        try:
            rr = Path(r).expanduser().resolve(strict=False)
        except Exception:
            continue
        key = str(rr).lower()
        if key not in seen:
            seen.add(key)
            roots.append(rr)
    return roots


def _validate_path(raw_path: str) -> tuple[Path | None, str | None]:
    """Validate `raw_path` against system/secret blocklists and ALLOWED_ROOTS path jail."""
    raw = str(raw_path or "").strip()
    if not raw or "\x00" in raw:
        return None, "Refused: invalid or empty path."

    raw_p = Path(raw).expanduser()
    try:
        resolved = raw_p.resolve(strict=False)
    except Exception as exc:
        return None, f"Refused: could not resolve path ({exc})."

    for candidate in (raw_p, resolved):
        if _is_blocked_system_path(candidate):
            return None, f"Refused: system path '{raw}' is blocked."
        if _is_sensitive_path(candidate):
            return None, f"Refused: sensitive file or directory '{raw}' is blocked."

    roots = _resolved_roots()
    if not any(resolved.is_relative_to(root) for root in roots):
        return None, f"Refused: path '{resolved}' is outside allowed directories."

    return resolved, None


def _categorize_extension(suffix: str) -> str:
    low = suffix.lower()
    for category, exts in _DOWNLOAD_CATEGORIES.items():
        if low in exts:
            return category
    return "Other"


def _search(query: str = "", root: str = "", glob_pattern: str = "*", max_results: int = 30) -> str:
    """Search for non-sensitive files inside allowed roots (Desktop, Documents, Downloads, workspace)."""
    _check_cancelled()
    limit = max(1, min(int(max_results or 30), 100))
    q_low = (query or "").strip().lower()
    pat = (glob_pattern or "*").strip() or "*"

    search_roots: list[Path] = []
    if (root or "").strip():
        resolved_root, err = _validate_path(root)
        if err:
            return err
        if not resolved_root.exists():
            return f"Directory not found: {resolved_root}"
        if not resolved_root.is_dir():
            return f"Not a directory: {resolved_root}"
        search_roots.append(resolved_root)
    else:
        for r in _resolved_roots():
            if r.is_dir():
                search_roots.append(r)

    if not search_roots:
        return "No accessible allowed directories found."

    matches: list[str] = []
    seen: set[str] = set()
    for base in search_roots:
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            _check_cancelled()
            # Prune blocked/sensitive/escaping subdirectories in-place
            kept_dirs: list[str] = []
            for d in dirnames:
                sub = Path(dirpath) / d
                if sub.is_symlink():
                    continue
                sub_res, sub_err = _validate_path(str(sub))
                if sub_err is None and sub_res is not None:
                    kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in filenames:
                _check_cancelled()
                fpath = Path(dirpath) / fname
                if fpath.is_symlink():
                    continue
                f_res, f_err = _validate_path(str(fpath))
                if f_err is not None or f_res is None:
                    continue
                if not fnmatch.fnmatch(fname.lower(), pat.lower()):
                    continue
                rel = str(f_res)
                if q_low and q_low not in rel.lower():
                    continue
                key = rel.lower()
                if key not in seen:
                    seen.add(key)
                    matches.append(rel)
                    if len(matches) >= limit:
                        return "\n".join(matches)

    if not matches:
        return f"No matching files found for query '{query}'." if q_low else "No files found."
    return "\n".join(matches)


def _read_pdf_text(resolved: Path, page_start: int = 1, page_end: int = 0) -> str:
    reader = pypdf.PdfReader(str(resolved))
    total = len(reader.pages)
    if total == 0:
        return "[PDF has 0 pages]"
    start_idx = max(0, int(page_start or 1) - 1)
    end_idx = total if not page_end or int(page_end) <= 0 else min(total, int(page_end))
    if start_idx >= total:
        return f"[PDF has {total} page(s); requested start page {page_start} is out of range]"
    chunks: list[str] = []
    for idx in range(start_idx, end_idx):
        _check_cancelled()
        page_txt = (reader.pages[idx].extract_text() or "").strip()
        if page_txt:
            chunks.append(f"--- Page {idx + 1}/{total} ---\n{page_txt}")
    if not chunks:
        return f"[PDF has {total} page(s) with no extractable text]"
    return "\n\n".join(chunks)


def _read(path: str, max_chars: int = 8000, page_start: int = 1, page_end: int = 0) -> str:
    """Read a text or PDF file inside allowed roots with secret redaction."""
    _check_cancelled()
    resolved, err = _validate_path(path)
    if err:
        return err
    if not resolved.exists():
        return f"File not found: {resolved}"
    if resolved.is_dir():
        return f"Path is a directory: {resolved}"

    limit = max(200, min(int(max_chars or 8000), 50000))
    try:
        if resolved.suffix.lower() == ".pdf":
            raw_text = _read_pdf_text(resolved, page_start=page_start, page_end=page_end)
        else:
            with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
                raw_text = fh.read(limit + 1)
    except cancellation.CancelledError:
        raise
    except Exception as exc:
        return guard.redact(f"Could not read '{resolved}': {type(exc).__name__}: {exc}")

    truncated = len(raw_text) > limit
    if truncated:
        raw_text = raw_text[:limit]
    redacted = guard.redact(raw_text)
    if truncated:
        redacted += f"\n\n[Truncated to {limit} chars]"
    return redacted or "(empty file)"


def _write(path: str, content: str, append: bool = False) -> str:
    """Write or append UTF-8 text to a file inside allowed roots."""
    _check_cancelled()
    resolved, err = _validate_path(path)
    if err:
        return err
    if resolved.exists() and resolved.is_dir():
        return f"Refused: target '{resolved}' is a directory."

    text = "" if content is None else str(content)
    resolved.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with open(resolved, mode, encoding="utf-8") as fh:
        fh.write(text)
    verb = "Appended" if append else "Wrote"
    return f"{verb} {len(text)} chars to {resolved}"


def _move(src: str, dst: str) -> str:
    """Move or rename a file/folder within allowed roots."""
    _check_cancelled()
    src_res, src_err = _validate_path(src)
    if src_err:
        return src_err
    dst_res, dst_err = _validate_path(dst)
    if dst_err:
        return dst_err
    if not src_res.exists():
        return f"Source not found: {src_res}"
    if src_res in _resolved_roots():
        return f"Refused: cannot move allowed root directory '{src_res}'."

    final_dst = dst_res / src_res.name if dst_res.is_dir() else dst_res
    final_res, final_err = _validate_path(str(final_dst))
    if final_err:
        return final_err
    final_res.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src_res), str(final_res))
    return f"Moved {src_res} -> {final_res}"


def _trash(path: str) -> str:
    """Move a file or folder inside allowed roots to the OS Recycle Bin (never permanent delete)."""
    _check_cancelled()
    resolved, err = _validate_path(path)
    if err:
        return err
    if resolved in _resolved_roots():
        return f"Refused: cannot trash allowed root directory '{resolved}'."
    if not resolved.exists():
        return f"Path not found: {resolved}"

    send2trash.send2trash(str(resolved))
    return f"Moved to Recycle Bin: {resolved}"


def _unique_dest(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem = dest.stem
    suffix = dest.suffix
    parent = dest.parent
    for idx in range(1, 1000):
        cand = parent / f"{stem}_{idx}{suffix}"
        if not cand.exists():
            return cand
    raise FileExistsError(f"Could not find unique filename for {dest}")


def _organize_downloads(directory: str = "", dry_run: bool = True) -> str:
    """Categorize top-level files in Downloads (or an allowed folder) by file type."""
    _check_cancelled()
    target = (directory or "").strip() or str(Path.home() / "Downloads")
    resolved_dir, err = _validate_path(target)
    if err:
        return err
    if not resolved_dir.exists():
        return f"Directory not found: {resolved_dir}"
    if not resolved_dir.is_dir():
        return f"Not a directory: {resolved_dir}"

    planned: list[tuple[Path, Path, str]] = []
    for entry in sorted(resolved_dir.iterdir(), key=lambda p: p.name.lower()):
        _check_cancelled()
        if entry.is_dir() or entry.is_symlink():
            continue
        item_res, item_err = _validate_path(str(entry))
        if item_err is not None or item_res is None:
            continue
        category = _categorize_extension(item_res.suffix)
        dest_path = resolved_dir / category / item_res.name
        planned.append((item_res, dest_path, category))

    if not planned:
        return f"No files to organize in {resolved_dir}."

    if dry_run:
        lines = [f"Dry run for {resolved_dir} ({len(planned)} file(s)):"]
        for src_p, dst_p, cat in planned[:40]:
            lines.append(f"  {src_p.name} -> {cat}/{dst_p.name}")
        if len(planned) > 40:
            lines.append(f"  ... and {len(planned) - 40} more")
        return "\n".join(lines)

    moved: list[str] = []
    for src_p, dst_p, cat in planned:
        _check_cancelled()
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        final_dst = _unique_dest(dst_p)
        final_res, final_err = _validate_path(str(final_dst))
        if final_err is not None or final_res is None:
            continue
        shutil.move(str(src_p), str(final_res))
        moved.append(f"{src_p.name} -> {cat}/{final_res.name}")

    return f"Organized {len(moved)} file(s) in {resolved_dir}:\n" + "\n".join(f"  {m}" for m in moved[:40])


skills.register(
    "files_search",
    "Search for files by name/query/glob inside Desktop, Documents, Downloads, or workspace.",
    {
        "query": {"type": "string", "required": False},
        "root": {"type": "string", "required": False},
        "glob_pattern": {"type": "string", "required": False},
        "max_results": {"type": "integer", "required": False},
    },
    _search,
    risk="read",
)

skills.register(
    "files_read",
    "Read a text or PDF document inside Desktop, Documents, Downloads, or workspace (redacts secrets).",
    {
        "path": {"type": "string", "required": True},
        "max_chars": {"type": "integer", "required": False},
        "page_start": {"type": "integer", "required": False},
        "page_end": {"type": "integer", "required": False},
    },
    _read,
    risk="read",
)

skills.register(
    "files_write",
    "Write or append text content to a file inside Desktop, Documents, Downloads, or workspace.",
    {
        "path": {"type": "string", "required": True},
        "content": {"type": "string", "required": True},
        "append": {"type": "boolean", "required": False},
    },
    _write,
    risk="medium",
)

skills.register(
    "files_move",
    "Move or rename a file or folder inside Desktop, Documents, Downloads, or workspace.",
    {
        "src": {"type": "string", "required": True},
        "dst": {"type": "string", "required": True},
    },
    _move,
    risk="medium",
)

skills.register(
    "files_trash",
    "Move a file or folder to the Windows Recycle Bin (safe, high risk; never permanently deletes).",
    {"path": {"type": "string", "required": True}},
    _trash,
    risk="high",
)

skills.register(
    "files_organize_downloads",
    "Organize files in Downloads into Documents/Images/Videos/Audio/Archives/Installers/Code folders (dry_run=true by default).",
    {
        "directory": {"type": "string", "required": False},
        "dry_run": {"type": "boolean", "required": False},
    },
    _organize_downloads,
    risk="medium",
)

skills.register_manifest(
    "files",
    {
        "triggers": [
            "file",
            "files",
            "folder",
            "directory",
            "pdf",
            "document",
            "downloads",
            "organize",
            "trash",
            "recycle",
        ],
        "tools": [
            "files_search",
            "files_read",
            "files_write",
            "files_move",
            "files_trash",
            "files_organize_downloads",
        ],
        "risk_defaults": {
            "files_search": "read",
            "files_read": "read",
            "files_write": "medium",
            "files_move": "medium",
            "files_trash": "high",
            "files_organize_downloads": "medium",
        },
    },
)
