from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any, Callable, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
import urllib.request

_DEFAULT_TIMEOUT = 30.0
_DEFAULT_STATUS_TAIL = 16
_MAX_STATUS_MESSAGE_CHARS = 4000
_READABLE_STATUS_KINDS = frozenset({"text", "error", "dispatch"})
_READABLE_STATUS_ROLES = frozenset({"user", "assistant", "system"})
_SAFETY_NOTE = (
    "Safety: Only dispatch, send, or create worktrees when aligned with the user's request."
)
_DISPATCH_EXAMPLES = (
    "  orca-ctl dispatch --new-worktree fix-auth --agent codex \\\n"
    "    --prompt \"Fix token refresh race condition and add regression tests\"\n"
    "  orca-ctl dispatch --repo web-ui --worktree main --agent claude \\\n"
    "    --prompt \"Update login error banner to match backend-api 401 payload\"\n"
)
_ROOT_EPILOG = f"Examples:\n  orca-ctl repos\n{_DISPATCH_EXAMPLES}\n{_SAFETY_NOTE}"
_DISPATCH_EPILOG = f"Examples:\n{_DISPATCH_EXAMPLES}\n{_SAFETY_NOTE}"


class CtlError(Exception):
    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class OrcaCtlClient:
    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        timeout: float = _DEFAULT_TIMEOUT,
    ) -> None:
        clean_url = base_url.strip().rstrip("/")
        if not clean_url:
            raise CtlError("ORCA_LITE_URL is not set; pass --url or set ORCA_LITE_URL")
        parsed_url = urlsplit(clean_url)
        if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
            raise CtlError(f"Invalid ORCA_LITE_URL: '{clean_url}' (must start with http:// or https://)")
        self.base_url = clean_url
        self.token = (token or "").strip() or None
        self.timeout = timeout
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request_json(
        self,
        method: str,
        path: str,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        headers: Dict[str, str] = {"Accept": "application/json"}
        if self.token:
            headers["X-Orca-Token"] = self.token
        data: Optional[bytes] = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            err_raw = ""
            try:
                err_raw = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            message = f"HTTP {exc.code}"
            if err_raw:
                try:
                    parsed_err = json.loads(err_raw)
                    if isinstance(parsed_err, dict) and parsed_err.get("error"):
                        message = str(parsed_err["error"])
                    else:
                        message = err_raw.strip()
                except ValueError:
                    message = err_raw.strip()
            raise CtlError(message, status_code=exc.code) from exc
        except URLError as exc:
            raise CtlError(f"Failed to connect to Orca Lite at {self.base_url}: {exc.reason}") from exc
        except OSError as exc:
            raise CtlError(f"Request to {url} failed: {exc}") from exc

        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise CtlError(f"Invalid JSON response from Orca Lite: {raw[:200]}") from exc
        if not isinstance(parsed, dict):
            return {"data": parsed}
        return parsed


def _read_prompt(prompt: Optional[str], prompt_file: Optional[str]) -> str:
    if prompt is not None and prompt_file is not None:
        raise CtlError("Specify either --prompt or --prompt-file, not both")
    if prompt_file is not None:
        if prompt_file == "-":
            text = sys.stdin.read()
        else:
            try:
                text = Path(prompt_file).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                raise CtlError(f"Failed to read prompt file '{prompt_file}': {exc}") from exc
    elif prompt is not None:
        text = prompt
    else:
        raise CtlError("--prompt or --prompt-file is required")
    if not text.strip():
        raise CtlError("Prompt cannot be empty")
    return text


def _resolve_repo_from_list(repos: List[Dict[str, Any]], repo_ref: str) -> Dict[str, Any]:
    avail = ", ".join(str(r.get("name") or "") for r in repos) if repos else "(none)"
    lower = repo_ref.lower()
    for predicate in (
        lambda r: r.get("id") == repo_ref,
        lambda r: r.get("name") == repo_ref,
        lambda r: str(r.get("name") or "").lower() == lower,
    ):
        matches = [r for r in repos if predicate(r)]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            ids = ", ".join(f"{r.get('name')} ({r.get('id')})" for r in matches)
            raise CtlError(f"Ambiguous repository '{repo_ref}': {ids}. Available repos: {avail}")
    raise CtlError(f"Repository not found: '{repo_ref}'. Available repos: {avail}")


def _cmd_repos(client: OrcaCtlClient, _args: argparse.Namespace) -> Dict[str, Any]:
    raw = client.request_json("GET", "/api/repos?include_git_status=false")
    repos_out: List[Dict[str, Any]] = []
    for repo in raw.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        wts_out: List[Dict[str, Any]] = []
        for wt in repo.get("worktrees") or []:
            if not isinstance(wt, dict):
                continue
            wts_out.append(
                {
                    "id": wt.get("id", ""),
                    "name": wt.get("name", ""),
                    "branch": wt.get("branch", ""),
                    "path": wt.get("path", ""),
                    "is_primary": bool(wt.get("is_main")),
                }
            )
        repos_out.append(
            {
                "id": repo.get("id", ""),
                "name": repo.get("name", ""),
                "path": repo.get("path", ""),
                "worktrees": wts_out,
            }
        )
    return {"repos": repos_out}


def _cmd_dispatch(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    prompt = _read_prompt(args.prompt, args.prompt_file)
    payload: Dict[str, Any] = {"prompt": prompt}
    if args.repo:
        payload["repo"] = args.repo
    source_wt_id = os.environ.get("ORCA_LITE_WORKTREE_ID", "").strip()
    if source_wt_id:
        payload["source_worktree_id"] = source_wt_id
    if args.worktree:
        payload["worktree"] = args.worktree
    if args.new_worktree:
        payload["new_worktree"] = args.new_worktree
    if args.branch:
        payload["branch"] = args.branch
    if args.base:
        payload["base_branch"] = args.base
    if args.agent:
        payload["agent_type"] = args.agent
    if args.model:
        payload["model"] = args.model
    if args.effort:
        payload["reasoning_effort"] = args.effort
    if args.permission:
        payload["permission_mode"] = args.permission
    if args.title:
        payload["title"] = args.title
    if not args.no_parent:
        parent_sid = os.environ.get("ORCA_LITE_SESSION_ID", "").strip()
        if parent_sid:
            payload["parent_session_id"] = parent_sid
    return client.request_json("POST", "/api/dispatch", body=payload)


def _cmd_sessions(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    raw = client.request_json("GET", "/api/repos?include_git_status=false")
    repo_filter = (args.repo or "").strip().lower()
    wt_filter = (args.worktree or "").strip().lower()
    sessions_out: List[Dict[str, Any]] = []
    for repo in raw.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        rid = str(repo.get("id") or "")
        rname = str(repo.get("name") or "")
        if repo_filter and repo_filter not in (rid.lower(), rname.lower()):
            continue
        for wt in repo.get("worktrees") or []:
            if not isinstance(wt, dict):
                continue
            wid = str(wt.get("id") or "")
            wname = str(wt.get("name") or "")
            wbranch = str(wt.get("branch") or "")
            if wt_filter and wt_filter not in (wid.lower(), wname.lower(), wbranch.lower()):
                continue
            for sess in wt.get("sessions") or []:
                if not isinstance(sess, dict):
                    continue
                mode = str(sess.get("mode") or "")
                if not args.all_modes and mode != "chat":
                    continue
                archived = bool(sess.get("archived", False))
                if archived and not args.include_archived:
                    continue
                sessions_out.append(
                    {
                        "id": sess.get("id", ""),
                        "title": sess.get("title", ""),
                        "mode": mode,
                        "agent_type": sess.get("agent_type", ""),
                        "status": sess.get("status", ""),
                        "repo_id": rid,
                        "repo_name": rname,
                        "worktree_id": wid,
                        "worktree_name": wname,
                        "branch": wbranch,
                        "parent_session_id": sess.get("parent_session_id", ""),
                        "archived": archived,
                    }
                )
    return {"sessions": sessions_out}


def _truncate_status_message(msg: Dict[str, Any], limit: int = _MAX_STATUS_MESSAGE_CHARS) -> Dict[str, Any]:
    copied = dict(msg)
    content = copied.get("content")
    if isinstance(content, str) and len(content) > limit:
        copied["content"] = content[:limit] + "\n... [truncated]"
        copied["truncated"] = True
        copied["original_chars"] = len(content)
    return copied


def _cmd_status(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    if args.tail < 0:
        raise CtlError("--tail must be a non-negative integer")
    sid = quote(args.session_id, safe="")
    raw = client.request_json("GET", f"/api/sessions/{sid}/messages")
    messages = [m for m in (raw.get("messages") or []) if isinstance(m, dict)]
    if args.include_tools:
        filtered_all = messages
    else:
        filtered_all = [
            m
            for m in messages
            if m.get("kind") in _READABLE_STATUS_KINDS and m.get("role") in _READABLE_STATUS_ROLES
        ]
    recent_slice = filtered_all[-args.tail :] if args.tail > 0 else []
    recent = [_truncate_status_message(m) for m in recent_slice]
    return {
        "session": raw.get("session"),
        "pending_approvals": raw.get("pending_approvals", []),
        "activity": raw.get("activity", ""),
        "total_conversation_messages": len(filtered_all),
        "returned_messages": len(recent),
        "recent_messages": recent,
    }


def _cmd_send(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    prompt = _read_prompt(args.prompt, args.prompt_file)
    sid = quote(args.session_id, safe="")
    endpoint = f"/api/sessions/{sid}/steer" if args.steer else f"/api/sessions/{sid}/messages"
    body: Dict[str, Any] = {"text": prompt}
    if args.queue:
        body["queue_if_busy"] = True
    from_sid = os.environ.get("ORCA_LITE_SESSION_ID", "").strip()
    if from_sid:
        body["from_session_id"] = from_sid
    return client.request_json("POST", endpoint, body=body)


def _cmd_repo_add(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    raw_path = (args.path or "").strip()
    if not raw_path:
        raise CtlError("path is required")
    resolved_path = os.path.abspath(os.path.expanduser(raw_path))
    payload: Dict[str, Any] = {"path": resolved_path}
    if args.init:
        payload["init"] = True
    if args.branch:
        payload["default_branch"] = args.branch
    return client.request_json("POST", "/api/repos", body=payload)


def _resolve_repo_for_worktree_id(repos: List[Dict[str, Any]], worktree_id: str) -> Optional[Dict[str, Any]]:
    for repo in repos:
        for wt in repo.get("worktrees") or []:
            if isinstance(wt, dict) and str(wt.get("id") or "") == worktree_id:
                return repo
    return None


def _cmd_worktree_create(client: OrcaCtlClient, args: argparse.Namespace) -> Dict[str, Any]:
    raw_repos = client.request_json("GET", "/api/repos?include_git_status=false")
    repos = [r for r in (raw_repos.get("repos") or []) if isinstance(r, dict)]
    repo_arg = (args.repo or "").strip()
    if repo_arg:
        repo = _resolve_repo_from_list(repos, repo_arg)
    else:
        wt_id = os.environ.get("ORCA_LITE_WORKTREE_ID", "").strip()
        if not wt_id:
            raise CtlError("--repo is required when ORCA_LITE_WORKTREE_ID is not set")
        found = _resolve_repo_for_worktree_id(repos, wt_id)
        if found is None:
            raise CtlError(f"Could not resolve repository for worktree '{wt_id}'; pass --repo explicitly")
        repo = found
    branch = (args.branch or args.name or "").strip()
    if not branch:
        raise CtlError("--branch or --name is required")
    payload: Dict[str, Any] = {"branch": branch}
    if args.name:
        payload["name"] = args.name
    if args.base:
        payload["base_ref"] = args.base
    rid = quote(str(repo.get("id") or ""), safe="")
    return client.request_json("POST", f"/api/repos/{rid}/worktrees", body=payload)


def _register_repos_command(subparsers: Any) -> None:
    p = subparsers.add_parser("repos", help="List registered repositories and worktrees")
    p.set_defaults(handler=_cmd_repos)


def _register_dispatch_command(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "dispatch",
        help="Atomically create a session (and optional worktree) in a repo and send a prompt",
        epilog=_DISPATCH_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--repo", required=False, default=None, help="Target repository ID or name (default: current repo)")
    wt_group = p.add_mutually_exclusive_group()
    wt_group.add_argument("--worktree", default=None, help="Existing worktree ID, name, or branch")
    wt_group.add_argument("--new-worktree", default=None, help="Create a new worktree with this name/branch")
    p.add_argument("--branch", default=None, help="Git branch name for --new-worktree")
    p.add_argument("--base", default=None, help="Base branch or git ref for --new-worktree")
    p.add_argument("--agent", choices=("claude", "codex"), default=None, help="Agent type (default: inherit or codex)")
    p.add_argument("--model", default=None, help="Model override")
    p.add_argument("--effort", default=None, help="Reasoning effort override")
    p.add_argument(
        "--permission",
        choices=("full", "read_only"),
        default=None,
        help="Permission mode (default: full)",
    )
    p.add_argument("--title", default=None, help="Explicit session title")
    p.add_argument("--prompt", default=None, help="Initial prompt text")
    p.add_argument("--prompt-file", default=None, help="Read initial prompt from file (use '-' for stdin)")
    p.add_argument("--no-parent", action="store_true", help="Do not link to ORCA_LITE_SESSION_ID parent")
    p.set_defaults(handler=_cmd_dispatch)


def _register_sessions_command(subparsers: Any) -> None:
    p = subparsers.add_parser("sessions", help="List sessions across registered repositories")
    p.add_argument("--repo", default=None, help="Filter by repository ID or name")
    p.add_argument("--worktree", default=None, help="Filter by worktree ID, name, or branch")
    p.add_argument("--include-archived", action="store_true", help="Include archived sessions")
    p.add_argument("--all-modes", action="store_true", help="Include non-chat (terminal) sessions")
    p.set_defaults(handler=_cmd_sessions)


def _register_status_command(subparsers: Any) -> None:
    p = subparsers.add_parser("status", help="Inspect session status, approvals, and recent messages")
    p.add_argument("session_id", help="Target session ID")
    p.add_argument(
        "--tail",
        type=int,
        default=_DEFAULT_STATUS_TAIL,
        help=f"Number of recent messages to include (default: {_DEFAULT_STATUS_TAIL})",
    )
    p.add_argument(
        "--include-tools",
        action="store_true",
        help="Include thinking, tool_use, and tool_result entries",
    )
    p.set_defaults(handler=_cmd_status)


def _register_send_command(subparsers: Any) -> None:
    p = subparsers.add_parser("send", help="Send a follow-up, queued, or steer message to an existing session")
    p.add_argument("session_id", help="Target session ID")
    p.add_argument("--prompt", default=None, help="Prompt text to send")
    p.add_argument("--prompt-file", default=None, help="Read prompt from file (use '-' for stdin)")
    mode_group = p.add_mutually_exclusive_group()
    mode_group.add_argument("--steer", action="store_true", help="Send as a mid-turn steer message")
    mode_group.add_argument("--queue", action="store_true", help="Queue behind the active turn if the session is busy")
    p.set_defaults(handler=_cmd_send)


def _register_repo_command(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "repo",
        help="Register or initialize git repositories in the workspace server",
        epilog=_SAFETY_NOTE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.set_defaults(_help_parser=p)
    repo_sub = p.add_subparsers(dest="repo_command")
    p_add = repo_sub.add_parser("add", help="Register a local git repository (or initialize a new one with --init)")
    p_add.add_argument("path", help="Local directory path for the repository")
    p_add.add_argument("--init", action="store_true", help="Create directory if needed and run git init before registering")
    p_add.add_argument("--branch", default=None, help="Initial branch name when using --init (default: main)")
    p_add.set_defaults(handler=_cmd_repo_add)


def _register_worktree_command(subparsers: Any) -> None:
    p = subparsers.add_parser(
        "worktree",
        help="Create git worktrees in registered repositories",
        epilog=_SAFETY_NOTE,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.set_defaults(_help_parser=p)
    wt_sub = p.add_subparsers(dest="worktree_command")
    p_create = wt_sub.add_parser("create", help="Create a new worktree")
    p_create.add_argument(
        "--repo",
        required=False,
        default=None,
        help="Target repository ID or name (default: current worktree's repo)",
    )
    p_create.add_argument("--name", default=None, help="Worktree directory name")
    p_create.add_argument("--branch", default=None, help="Branch name (defaults to --name)")
    p_create.add_argument("--base", default=None, help="Base branch or git ref (default: HEAD)")
    p_create.set_defaults(handler=_cmd_worktree_create)


_COMMAND_REGISTRARS: List[Callable[[Any], None]] = [
    _register_repos_command,
    _register_repo_command,
    _register_dispatch_command,
    _register_sessions_command,
    _register_status_command,
    _register_send_command,
    _register_worktree_command,
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="orca-ctl",
        description="Control plane CLI for a running Orca Lite server.",
        epilog=_ROOT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--url",
        default=None,
        help="Orca Lite server URL (default: ORCA_LITE_URL env)",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="Orca Lite auth token (default: ORCA_LITE_TOKEN env)",
    )
    subparsers = parser.add_subparsers(dest="command")
    for registrar in _COMMAND_REGISTRARS:
        registrar(subparsers)
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    handler = getattr(args, "handler", None)
    if handler is None:
        help_parser = getattr(args, "_help_parser", parser)
        help_parser.print_help(sys.stderr)
        return 2
    base_url = args.url if args.url is not None else os.environ.get("ORCA_LITE_URL", "")
    token = args.token if args.token is not None else os.environ.get("ORCA_LITE_TOKEN", "")
    try:
        client = OrcaCtlClient(base_url=base_url, token=token)
        result = handler(client, args)
    except CtlError as exc:
        err_payload: Dict[str, Any] = {"error": exc.message}
        if exc.status_code is not None:
            err_payload["status_code"] = exc.status_code
        sys.stderr.write(json.dumps(err_payload) + "\n")
        return 1
    sys.stdout.write(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
