from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Set, Tuple

from .models import NotFoundError, ValidationError

_MAX_READ_BYTES = 512 * 1024
_MAX_WRITE_BYTES = 2 * 1024 * 1024
_BINARY_PROBE_BYTES = 8192
_ALWAYS_SKIP_DIRS = frozenset({".git"})

_LANGUAGE_BY_EXT: Dict[str, str] = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".go": "go",
    ".rs": "rust",
    ".json": "json",
    ".html": "html",
    ".htm": "html",
    ".xml": "html",
    ".svg": "html",
    ".css": "css",
    ".scss": "css",
    ".less": "css",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".md": "markdown",
    ".markdown": "markdown",
    ".sql": "sql",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".java": "java",
    ".rb": "ruby",
    ".php": "php",
    ".toml": "toml",
    ".ini": "ini",
    ".cfg": "ini",
}

_LANGUAGE_BY_NAME: Dict[str, str] = {
    "makefile": "bash",
    "dockerfile": "bash",
    ".bashrc": "bash",
    ".zshrc": "bash",
}


def infer_language(filename: str) -> str:
    lower_name = filename.lower()
    if lower_name in _LANGUAGE_BY_NAME:
        return _LANGUAGE_BY_NAME[lower_name]
    ext = Path(lower_name).suffix
    return _LANGUAGE_BY_EXT.get(ext, "text")


def _is_inside_git_dir(root: Path, resolved: Path) -> bool:
    try:
        rel = resolved.relative_to(root)
    except ValueError:
        return False
    return any(part.lower() == ".git" for part in rel.parts)


def _resolve_inside(
    worktree_path: str,
    rel_path: str,
    allow_root: bool = False,
) -> Tuple[Path, Path, str]:
    root = Path(worktree_path).resolve()
    if not root.is_dir():
        raise NotFoundError(f"Worktree directory not found: {worktree_path}")

    if not isinstance(rel_path, str):
        raise ValidationError("Path must be a string")
    if "\x00" in rel_path:
        raise ValidationError("Invalid null byte in path", status_code=403)

    normalized = rel_path.replace("\\", "/")
    if normalized.startswith("/") or Path(rel_path).is_absolute():
        raise ValidationError("Absolute paths are forbidden", status_code=403)

    trimmed = normalized.strip("/")
    if not trimmed or trimmed == ".":
        if not allow_root:
            raise ValidationError("File path is required")
        return root, root, ""

    parts = [part for part in trimmed.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise ValidationError("Path traversal is forbidden", status_code=403)
    if not parts:
        if not allow_root:
            raise ValidationError("File path is required")
        return root, root, ""
    if any(part.lower() == ".git" for part in parts):
        raise ValidationError("Access to .git directory is forbidden", status_code=403)

    rel_posix = PurePosixPath(*parts).as_posix()
    raw_target = root / rel_posix
    resolved_target = raw_target.resolve()

    if resolved_target != root and root not in resolved_target.parents:
        raise ValidationError("Path escapes worktree root", status_code=403)
    if resolved_target == root and not allow_root:
        raise ValidationError("File path cannot reference worktree root")
    if _is_inside_git_dir(root, resolved_target):
        raise ValidationError("Access to .git directory is forbidden", status_code=403)

    resolved_parent = raw_target.parent.resolve()
    if resolved_parent != root and root not in resolved_parent.parents:
        raise ValidationError("Parent directory escapes worktree root", status_code=403)
    if _is_inside_git_dir(root, resolved_parent):
        raise ValidationError("Access to .git directory is forbidden", status_code=403)

    return root, resolved_target, rel_posix


def _git_ignored_paths(root: Path, rel_paths: List[str]) -> Set[str]:
    if not rel_paths or not (root / ".git").exists():
        return set()
    try:
        payload = ("\x00".join(rel_paths) + "\x00").encode("utf-8")
        proc = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],
            cwd=str(root),
            input=payload,
            capture_output=True,
            check=False,
            timeout=2.0,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode not in (0, 1):
        return set()
    raw_out = proc.stdout.decode("utf-8", errors="replace")
    return {item.rstrip("/") for item in raw_out.split("\x00") if item}


def list_directory(worktree_path: str, rel_dir: str = "") -> Dict[str, Any]:
    root, target, canonical_rel = _resolve_inside(worktree_path, rel_dir, allow_root=True)
    if not target.exists():
        raise NotFoundError(f"Directory not found: {rel_dir}")
    if not target.is_dir():
        raise ValidationError(f"Path is not a directory: {rel_dir}")

    candidates: List[Tuple[os.DirEntry[str], Path, str, bool]] = []
    dir_rel_paths: List[str] = []
    try:
        with os.scandir(target) as it:
            for entry in it:
                name = entry.name
                if name.lower() in _ALWAYS_SKIP_DIRS:
                    continue
                entry_path = Path(entry.path)
                try:
                    resolved_entry = entry_path.resolve()
                except OSError:
                    continue
                if resolved_entry != root and root not in resolved_entry.parents:
                    continue
                if _is_inside_git_dir(root, resolved_entry):
                    continue
                entry_rel = f"{canonical_rel}/{name}" if canonical_rel else name
                try:
                    is_dir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    continue
                candidates.append((entry, resolved_entry, entry_rel, is_dir))
                if is_dir:
                    dir_rel_paths.append(entry_rel)
    except OSError as exc:
        raise ValidationError(f"Unable to read directory: {exc}") from exc

    ignored_dirs = _git_ignored_paths(root, dir_rel_paths)
    entries: List[Dict[str, Any]] = []
    for entry, resolved_entry, entry_rel, is_dir in candidates:
        if is_dir and entry_rel in ignored_dirs:
            continue
        size: Optional[int] = None
        if not is_dir:
            try:
                size = resolved_entry.stat().st_size
            except OSError:
                size = 0
        entries.append(
            {
                "name": entry.name,
                "path": entry_rel,
                "type": "dir" if is_dir else "file",
                "size": size,
            }
        )

    entries.sort(key=lambda item: (0 if item["type"] == "dir" else 1, item["name"].lower()))
    return {"dir": canonical_rel, "query": "", "entries": entries}


def _match_score(path_str: str, query_lower: str) -> Optional[Tuple[int, int, str]]:
    if not query_lower:
        return (0, len(path_str), path_str)
    lower_path = path_str.lower()
    base = Path(lower_path).name
    if base == query_lower:
        return (0, len(path_str), path_str)
    if base.startswith(query_lower):
        return (1, len(path_str), path_str)
    if query_lower in base:
        return (2, len(path_str), path_str)
    if query_lower in lower_path:
        return (3, len(path_str), path_str)
    pos = 0
    for ch in query_lower:
        found = lower_path.find(ch, pos)
        if found < 0:
            return None
        pos = found + 1
    return (4, len(path_str), path_str)


def _walk_fallback_files(root: Path, max_files: int = 4000) -> List[str]:
    results: List[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d.lower() not in _ALWAYS_SKIP_DIRS]
        rel_dir = Path(dirpath).resolve().relative_to(root)
        for fname in filenames:
            rel_path = (rel_dir / fname).as_posix() if str(rel_dir) != "." else fname
            results.append(rel_path)
            if len(results) >= max_files:
                return results
    return results


def search_files(worktree_path: str, query: str = "", limit: int = 60) -> Dict[str, Any]:
    root = Path(worktree_path).resolve()
    if not root.is_dir():
        raise NotFoundError(f"Worktree directory not found: {worktree_path}")

    clamped_limit = max(1, min(int(limit), 200))
    raw_paths: List[str] = []
    used_git = False
    if (root / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
                cwd=str(root),
                capture_output=True,
                check=False,
                timeout=5.0,
            )
            if proc.returncode == 0:
                used_git = True
                raw_out = proc.stdout.decode("utf-8", errors="replace")
                raw_paths = [p for p in raw_out.split("\x00") if p]
        except (OSError, subprocess.SubprocessError):
            used_git = False

    if not used_git:
        raw_paths = _walk_fallback_files(root)

    query_lower = query.strip().lower()
    scored: List[Tuple[Tuple[int, int, str], str]] = []
    for rel_path in raw_paths:
        if any(part.lower() == ".git" for part in rel_path.replace("\\", "/").split("/")):
            continue
        score = _match_score(rel_path, query_lower)
        if score is not None:
            scored.append((score, rel_path))

    scored.sort(key=lambda item: item[0])
    entries: List[Dict[str, Any]] = []
    for _, rel_path in scored:
        if len(entries) >= clamped_limit:
            break
        candidate = root / rel_path
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved != root and root not in resolved.parents:
            continue
        if _is_inside_git_dir(root, resolved) or not resolved.is_file():
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            continue
        entries.append(
            {
                "name": Path(rel_path).name,
                "path": rel_path,
                "type": "file",
                "size": size,
            }
        )
    return {"dir": "", "query": query, "entries": entries}


def read_file(worktree_path: str, rel_path: str) -> Dict[str, Any]:
    _, candidate, canonical_rel = _resolve_inside(worktree_path, rel_path, allow_root=False)
    if not candidate.exists():
        raise NotFoundError(f"File not found: {rel_path}")
    if not candidate.is_file():
        raise ValidationError(f"Path is not a regular file: {rel_path}")

    try:
        size = candidate.stat().st_size
        with open(candidate, "rb") as fh:
            raw = fh.read(_MAX_READ_BYTES + 1)
    except OSError as exc:
        raise ValidationError(f"Unable to read file: {exc}") from exc

    if b"\x00" in raw[:_BINARY_PROBE_BYTES]:
        return {
            "path": canonical_rel,
            "size": size,
            "line_count": 0,
            "is_binary": True,
            "truncated": False,
            "language": "binary",
            "content": "",
        }

    truncated = len(raw) > _MAX_READ_BYTES
    data = raw[:_MAX_READ_BYTES]
    content = data.decode("utf-8", errors="replace")
    return {
        "path": canonical_rel,
        "size": size,
        "line_count": len(content.splitlines()),
        "is_binary": False,
        "truncated": truncated,
        "language": infer_language(candidate.name),
        "content": content,
    }


def write_file(worktree_path: str, rel_path: str, content: str) -> Dict[str, Any]:
    if not isinstance(content, str):
        raise ValidationError("content must be a string")
    encoded = content.encode("utf-8")
    if len(encoded) > _MAX_WRITE_BYTES:
        raise ValidationError("File content exceeds maximum size of 2MB")

    root, candidate, canonical_rel = _resolve_inside(worktree_path, rel_path, allow_root=False)
    if candidate.exists() and candidate.is_dir():
        raise ValidationError(f"Cannot overwrite directory: {rel_path}")

    parent = candidate.parent
    if not parent.exists():
        try:
            parent.mkdir(parents=True, exist_ok=True)
            resolved_parent = parent.resolve()
        except OSError as exc:
            raise ValidationError(f"Unable to create parent directory: {exc}") from exc
        if resolved_parent != root and root not in resolved_parent.parents:
            raise ValidationError("Parent directory escapes worktree root", status_code=403)

    existing_mode: Optional[int] = None
    if candidate.exists():
        try:
            existing_mode = os.stat(candidate).st_mode & 0o777
        except OSError:
            existing_mode = None

    tmp_path: Optional[str] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(parent),
            prefix=".orca-tmp-",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        if existing_mode is not None:
            try:
                os.chmod(tmp_path, existing_mode)
            except OSError:
                pass
        os.replace(tmp_path, candidate)
        tmp_path = None
    except OSError as exc:
        raise ValidationError(f"Unable to write file: {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {
        "ok": True,
        "path": canonical_rel,
        "size": len(encoded),
        "line_count": len(content.splitlines()),
    }
