from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
from typing import Any, Dict, List, Optional

from .models import ConflictError, GitCommandError, ValidationError

_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_INVALID_BRANCH_CHARS_RE = re.compile(r"[\x00-\x1f\x7f\s~^:?*\[\\]")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_UNTRACKED_BYTES = 512 * 1024


def _run_git(args: List[str], cwd: str, timeout: int = 30) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        return subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except OSError as exc:
        raise GitCommandError(f"Failed to execute git: {exc}") from exc
    except subprocess.TimeoutExpired as exc:
        raise GitCommandError("Git command timed out") from exc


def _require_ok(proc: subprocess.CompletedProcess, fallback: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or fallback).strip()
        raise GitCommandError(detail or fallback)
    return proc.stdout


def validate_branch_name(branch: str) -> str:
    cleaned = branch.strip()
    if not cleaned:
        raise ValidationError("Branch name is required")
    if cleaned.startswith("-") or cleaned.startswith("/") or cleaned.endswith("/"):
        raise ValidationError(f"Invalid branch name: {branch}")
    if cleaned.startswith(".") or cleaned.endswith(".") or cleaned.endswith(".lock"):
        raise ValidationError(f"Invalid branch name: {branch}")
    if ".." in cleaned or "@{" in cleaned or "//" in cleaned or "/." in cleaned:
        raise ValidationError(f"Invalid branch name: {branch}")
    if _INVALID_BRANCH_CHARS_RE.search(cleaned):
        raise ValidationError(f"Invalid branch name: {branch}")
    return cleaned


def _validate_ref(ref: str) -> str:
    cleaned = ref.strip() or "HEAD"
    if cleaned.startswith("-") or ".." in cleaned or _INVALID_BRANCH_CHARS_RE.search(cleaned):
        raise ValidationError(f"Invalid git ref: {ref}")
    return cleaned


def safe_branch_slug(branch: str) -> str:
    slug = _SAFE_SLUG_RE.sub("-", branch.replace("/", "-")).strip("-.")
    if not slug or ".." in slug:
        raise ValidationError(f"Cannot derive safe directory name from branch: {branch}")
    return slug


def validate_worktree_path(wt_path: str, rel_path: str) -> str:
    if not rel_path or "\x00" in rel_path:
        raise ValidationError("Invalid file path")
    if rel_path.startswith("/") or rel_path.startswith("\\"):
        raise ValidationError("File path must be relative to the worktree")
    root = Path(wt_path).resolve()
    candidate = (root / rel_path).resolve()
    if candidate != root and root not in candidate.parents:
        raise ValidationError("File path escapes worktree boundary")
    if candidate == root:
        raise ValidationError("File path must point to a file inside the worktree")
    return candidate.relative_to(root).as_posix()


def init_repo(path: str, default_branch: str = "main") -> str:
    clean_path = (path or "").strip() if isinstance(path, str) else ""
    if not clean_path or "\x00" in clean_path:
        raise ValidationError("Repository path is required")
    clean_branch = validate_branch_name(default_branch or "main")
    resolved = Path(clean_path).expanduser().resolve()
    if resolved.parent == resolved:
        raise ValidationError("Cannot initialize a git repository at filesystem root")
    try:
        if resolved == Path.home().resolve():
            raise ValidationError("Cannot initialize a git repository directly in the home directory")
    except RuntimeError:
        pass
    if resolved.exists() and not resolved.is_dir():
        raise ValidationError(f"Path exists and is not a directory: {clean_path}")
    try:
        resolved.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ValidationError(f"Failed to create repository directory '{resolved}': {exc}") from exc
    if not (resolved / ".git").exists():
        proc = _run_git(["init", "-b", clean_branch], cwd=str(resolved))
        if proc.returncode != 0:
            _require_ok(_run_git(["init"], cwd=str(resolved)), "Failed to initialize git repository")
            _require_ok(
                _run_git(["symbolic-ref", "HEAD", f"refs/heads/{clean_branch}"], cwd=str(resolved)),
                "Failed to set initial branch",
            )
    return str(resolved)


def inspect_repo(path: str) -> Dict[str, Any]:
    if not path or "\x00" in path:
        raise ValidationError("Repository path is required")
    resolved = Path(path).expanduser().resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValidationError(f"Directory does not exist: {path}")
    toplevel = _require_ok(
        _run_git(["rev-parse", "--show-toplevel"], cwd=str(resolved)),
        "Not a git repository",
    ).strip()
    root_path = str(Path(toplevel).resolve())
    worktrees = list_worktrees(root_path)
    main_wt = next((w for w in worktrees if w["is_main"]), None)
    if main_wt is not None:
        root_path = main_wt["path"]

    default_branch = ""
    origin_head = _run_git(["symbolic-ref", "refs/remotes/origin/HEAD", "--short"], cwd=root_path)
    if origin_head.returncode == 0 and origin_head.stdout.strip():
        ref = origin_head.stdout.strip()
        default_branch = ref.split("/", 1)[1] if "/" in ref else ref
    else:
        head_ref = _run_git(["symbolic-ref", "--short", "HEAD"], cwd=root_path)
        if head_ref.returncode == 0 and head_ref.stdout.strip():
            default_branch = head_ref.stdout.strip()
        else:
            default_branch = "main"

    return {
        "name": Path(root_path).name,
        "path": root_path,
        "default_branch": default_branch,
    }


def list_worktrees(repo_path: str) -> List[Dict[str, Any]]:
    output = _require_ok(
        _run_git(["worktree", "list", "--porcelain"], cwd=repo_path),
        "Failed to list git worktrees",
    )
    entries: List[Dict[str, Any]] = []
    current: Dict[str, Any] = {}
    for line in output.splitlines():
        if not line.strip():
            if current.get("path"):
                entries.append(current)
            current = {}
            continue
        if line.startswith("worktree "):
            wt_real = str(Path(line[len("worktree "):].strip()).resolve())
            current["path"] = wt_real
            current["name"] = Path(wt_real).name
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            prefix = "refs/heads/"
            current["branch"] = ref[len(prefix):] if ref.startswith(prefix) else ref
        elif line == "detached":
            current["branch"] = "HEAD (detached)"
        elif line == "bare":
            current["bare"] = True
    if current.get("path"):
        entries.append(current)

    result: List[Dict[str, Any]] = []
    main_assigned = False
    for entry in entries:
        if entry.get("bare"):
            continue
        is_main = not main_assigned
        main_assigned = True
        result.append(
            {
                "name": entry["name"],
                "path": entry["path"],
                "branch": entry.get("branch", "HEAD"),
                "is_main": is_main,
            }
        )
    return result


def create_worktree(
    repo_path: str,
    branch: str,
    base_ref: str = "HEAD",
    name: Optional[str] = None,
) -> Dict[str, Any]:
    clean_branch = validate_branch_name(branch)
    clean_base = _validate_ref(base_ref)
    if name is not None and "\x00" in name:
        raise ValidationError(f"Invalid worktree name: {name}")
    if name is not None and name.strip():
        slug = name.strip()
        if "/" in slug or "\\" in slug or ".." in slug or slug.startswith(".") or slug.startswith("-"):
            raise ValidationError(f"Invalid worktree name: {name}")
        display_name = slug
    else:
        slug = safe_branch_slug(clean_branch)
        display_name = slug

    repo_root = Path(repo_path).resolve()
    if not repo_root.parent.exists():
        raise ValidationError("Repository parent directory does not exist")
    base_dir = (repo_root.parent / ".orca-worktrees" / repo_root.name).resolve()
    target = (base_dir / slug).resolve()
    if base_dir not in target.parents:
        raise ValidationError("Worktree path escapes allowed directory")
    if target.exists():
        raise ConflictError(f"Worktree directory already exists: {target}")

    base_dir.mkdir(parents=True, exist_ok=True)
    branch_exists = (
        _run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{clean_branch}"], cwd=str(repo_root)).returncode
        == 0
    )
    if branch_exists:
        args = ["worktree", "add", "--", str(target), clean_branch]
    else:
        args = ["worktree", "add", "-b", clean_branch, "--", str(target), clean_base]
    _require_ok(_run_git(args, cwd=str(repo_root)), "Failed to create worktree")
    return {
        "name": display_name,
        "path": str(target),
        "branch": clean_branch,
        "is_main": False,
    }


def remove_worktree(repo_path: str, worktree_path: str, force: bool = False) -> None:
    repo_root = Path(repo_path).resolve()
    target = Path(worktree_path).resolve()
    if target == repo_root:
        raise ValidationError("Cannot remove the main repository worktree")
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.extend(["--", str(target)])
    _require_ok(_run_git(args, cwd=str(repo_root)), "Failed to remove worktree")


def _parse_porcelain_z(raw: str) -> List[Dict[str, Any]]:
    tokens = raw.split("\x00")
    files: List[Dict[str, Any]] = []
    idx = 0
    while idx < len(tokens):
        entry = tokens[idx]
        idx += 1
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            idx += 1
        index_status = xy[0]
        worktree_status = xy[1]
        untracked = xy == "??"
        staged = (not untracked) and index_status != " "
        unstaged = (not untracked) and worktree_status != " "
        files.append(
            {
                "path": path,
                "index_status": index_status,
                "worktree_status": worktree_status,
                "staged": staged,
                "unstaged": unstaged,
                "untracked": untracked,
            }
        )
    return files


def get_dirty_count(wt_path: str) -> int:
    if not Path(wt_path).is_dir():
        return 0
    proc = _run_git(["status", "--porcelain=v1", "-uall", "-z"], cwd=wt_path)
    if proc.returncode != 0:
        return 0
    return len(_parse_porcelain_z(proc.stdout))


def get_log(wt_path: str, limit: int = 10) -> List[Dict[str, str]]:
    proc = _run_git(
        ["log", "-n", str(max(1, min(limit, 50))), "--format=%H%x1f%s%x1f%an%x1f%aI"],
        cwd=wt_path,
    )
    if proc.returncode != 0:
        return []
    commits: List[Dict[str, str]] = []
    for line in proc.stdout.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4:
            commits.append(
                {
                    "hash": parts[0],
                    "subject": parts[1],
                    "author": parts[2],
                    "date": parts[3],
                }
            )
    return commits


def get_status(wt_path: str) -> Dict[str, Any]:
    branch_proc = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=wt_path)
    if branch_proc.returncode == 0 and branch_proc.stdout.strip():
        branch = branch_proc.stdout.strip()
    else:
        sym = _run_git(["symbolic-ref", "--short", "HEAD"], cwd=wt_path)
        branch = sym.stdout.strip() if sym.returncode == 0 and sym.stdout.strip() else "HEAD"

    status_out = _require_ok(
        _run_git(["status", "--porcelain=v1", "-uall", "-z"], cwd=wt_path),
        "Failed to read git status",
    )
    return {
        "branch": branch,
        "files": _parse_porcelain_z(status_out),
        "recent_commits": get_log(wt_path, limit=10),
    }


def _parse_diff_git_header(line: str) -> str:
    rest = line[len("diff --git ") :]
    if rest.startswith("a/") and " b/" in rest:
        if len(rest) >= 5 and (len(rest) - 5) % 2 == 0:
            half = (len(rest) - 5) // 2
            if rest[2 : 2 + half] == rest[5 + half :] and rest[2 + half : 5 + half] == " b/":
                return rest[5 + half :]
        split_idx = rest.rfind(" b/")
        if split_idx != -1:
            return rest[split_idx + 3 :]
    parts = line.split(" ")
    return parts[-1][2:] if len(parts) >= 4 and parts[-1].startswith("b/") else ""


def _parse_unified_diff(diff_text: str) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    current_file: Optional[Dict[str, Any]] = None
    current_hunk: Optional[Dict[str, Any]] = None
    old_line = 0
    new_line = 0

    raw_lines = diff_text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()

    for raw_line in raw_lines:
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if line.startswith("diff --git "):
            current_hunk = None
            b_path = _parse_diff_git_header(line)
            current_file = {
                "path": b_path,
                "status": "modified",
                "additions": 0,
                "deletions": 0,
                "hunks": [],
            }
            files.append(current_file)
            continue

        if current_file is None:
            continue

        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            old_line = int(hunk_match.group(1))
            new_line = int(hunk_match.group(3))
            current_hunk = {"header": line, "lines": []}
            current_file["hunks"].append(current_hunk)
            continue

        if current_hunk is None:
            if line.startswith("new file mode "):
                current_file["status"] = "added"
            elif line.startswith("deleted file mode "):
                current_file["status"] = "deleted"
            elif line.startswith("rename to "):
                current_file["status"] = "renamed"
                current_file["path"] = line[len("rename to "):]
            elif line.startswith("+++ b/"):
                current_file["path"] = line[len("+++ b/"):]
            elif line.startswith("--- a/") and current_file["status"] == "deleted":
                current_file["path"] = line[len("--- a/"):]
            elif line.startswith("Binary files ") and line.endswith(" differ"):
                if " and b/" in line:
                    current_file["path"] = line.rsplit(" and b/", 1)[1][: -len(" differ")]
                elif line.startswith("Binary files a/") and line.endswith(" and /dev/null differ"):
                    current_file["path"] = line[len("Binary files a/") : -len(" and /dev/null differ")]
            continue

        if line.startswith("\\ No newline at end of file"):
            continue

        if line.startswith("+"):
            current_hunk["lines"].append(
                {"type": "add", "old_line": None, "new_line": new_line, "content": line[1:]}
            )
            new_line += 1
            current_file["additions"] += 1
        elif line.startswith("-"):
            current_hunk["lines"].append(
                {"type": "del", "old_line": old_line, "new_line": None, "content": line[1:]}
            )
            old_line += 1
            current_file["deletions"] += 1
        elif line.startswith(" "):
            current_hunk["lines"].append(
                {"type": "context", "old_line": old_line, "new_line": new_line, "content": line[1:]}
            )
            old_line += 1
            new_line += 1

    return files


def _build_untracked_diff_entry(wt_path: str, rel_path: str) -> Optional[Dict[str, Any]]:
    full_path = Path(wt_path) / rel_path
    if not full_path.is_file() or full_path.is_symlink():
        return None
    try:
        with full_path.open("rb") as fh:
            raw = fh.read(_MAX_UNTRACKED_BYTES + 1)
    except OSError:
        return None
    if b"\x00" in raw[:8192]:
        return {
            "path": rel_path,
            "status": "untracked",
            "additions": 0,
            "deletions": 0,
            "hunks": [],
        }
    truncated = len(raw) > _MAX_UNTRACKED_BYTES
    text = raw[:_MAX_UNTRACKED_BYTES].decode("utf-8", errors="replace")
    lines = text.splitlines()
    if truncated:
        lines.append("... (truncated)")
    if not lines:
        return {
            "path": rel_path,
            "status": "untracked",
            "additions": 0,
            "deletions": 0,
            "hunks": [],
        }
    hunk_lines = [
        {"type": "add", "old_line": None, "new_line": idx, "content": content}
        for idx, content in enumerate(lines, start=1)
    ]
    return {
        "path": rel_path,
        "status": "untracked",
        "additions": len(lines),
        "deletions": 0,
        "hunks": [
            {
                "header": f"@@ -0,0 +1,{len(lines)} @@",
                "lines": hunk_lines,
            }
        ],
    }


def get_diff(wt_path: str, path: Optional[str] = None, staged: bool = False) -> Dict[str, Any]:
    rel_path = validate_worktree_path(wt_path, path) if path else None
    args = ["-c", "diff.noprefix=false", "diff"]
    if staged:
        args.append("--cached")
    args.extend(["--no-ext-diff", "--no-color", "--unified=3"])
    if rel_path is not None:
        args.extend(["--", rel_path])
    diff_out = _require_ok(_run_git(args, cwd=wt_path), "Failed to generate git diff")
    files = _parse_unified_diff(diff_out)

    if not staged:
        seen = {f["path"] for f in files}
        ls_args = ["ls-files", "--others", "--exclude-standard", "-z"]
        if rel_path is not None:
            ls_args.extend(["--", rel_path])
        untracked_proc = _run_git(ls_args, cwd=wt_path)
        if untracked_proc.returncode == 0:
            for item in untracked_proc.stdout.split("\x00"):
                if not item or item in seen:
                    continue
                entry = _build_untracked_diff_entry(wt_path, item)
                if entry is not None:
                    files.append(entry)
                    seen.add(item)

    return {"files": files}


def stage_file(wt_path: str, path: str) -> None:
    rel_path = validate_worktree_path(wt_path, path)
    _require_ok(_run_git(["add", "--", rel_path], cwd=wt_path), f"Failed to stage {rel_path}")


def stage_all(wt_path: str) -> None:
    _require_ok(_run_git(["add", "-A"], cwd=wt_path), "Failed to stage all changes")


def unstage_file(wt_path: str, path: str) -> None:
    rel_path = validate_worktree_path(wt_path, path)
    has_head = _run_git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=wt_path).returncode == 0
    if has_head:
        args = ["reset", "HEAD", "--", rel_path]
    else:
        args = ["rm", "--cached", "--", rel_path]
    _require_ok(_run_git(args, cwd=wt_path), f"Failed to unstage {rel_path}")


def commit(wt_path: str, message: str) -> str:
    cleaned = message.strip()
    if not cleaned:
        raise ValidationError("Commit message is required")
    _require_ok(_run_git(["commit", "-m", cleaned], cwd=wt_path), "Failed to commit changes")
    return _require_ok(_run_git(["rev-parse", "HEAD"], cwd=wt_path), "Failed to read commit hash").strip()
