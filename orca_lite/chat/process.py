from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from .. import __version__
from ..models import ORCA_CTL_ENV_KEYS, Attachment, ValidationError

_STRIPPED_ENV_KEYS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "TMUX", "TMUX_PANE", *ORCA_CTL_ENV_KEYS)


def _build_agent_env(env_overrides: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = os.environ.copy()
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)
    if env_overrides:
        env.update(env_overrides)
    return env


def _kill_process_group(proc: subprocess.Popen[Any], timeout: float = 1.5) -> Optional[int]:
    if proc.poll() is not None:
        return proc.returncode
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except OSError:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        return proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        return proc.poll()


def _wait_or_kill_process(proc: subprocess.Popen[Any], timeout: float = 1.5) -> Optional[int]:
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return _kill_process_group(proc, timeout=0.5)


def _close_proc_pipes(proc: subprocess.Popen[Any]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _write_json_line(
    write_lock: threading.Lock,
    proc: Optional[subprocess.Popen[str]],
    payload: Dict[str, Any],
    err_cls: type,
    closed_msg: str,
    fail_prefix: str,
    timeout: Optional[float] = None,
) -> None:
    raw = json.dumps(payload, separators=(",", ":")) + "\n"
    acquired = write_lock.acquire() if timeout is None else write_lock.acquire(timeout=timeout)
    if not acquired:
        raise err_cls(f"{fail_prefix}: stdin write lock busy")
    try:
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise err_cls(closed_msg)
        try:
            proc.stdin.write(raw)
            proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise err_cls(f"{fail_prefix}: {exc}") from exc
    finally:
        write_lock.release()


def _spawn_pipe_process(
    argv: List[str],
    cwd: str,
    env_overrides: Optional[Dict[str, str]] = None,
) -> subprocess.Popen[str]:
    return subprocess.Popen(
        argv,
        cwd=cwd,
        env=_build_agent_env(env_overrides),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=1,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )


def _drain_stderr_stream(
    stream: Any,
    tail: List[str],
    lock: threading.Lock,
    max_lines: int = 20,
    max_line_len: Optional[int] = None,
) -> None:
    if stream is None:
        return
    try:
        for line in stream:
            stripped = line.rstrip("\r\n")
            if stripped:
                item = stripped[-max_line_len:] if max_line_len else stripped
                with lock:
                    tail.append(item)
                    if len(tail) > max_lines:
                        del tail[:-max_lines]
    except (OSError, ValueError):
        pass


def _iter_json_stream(stream: Any, stop_event: threading.Event) -> Iterator[Dict[str, Any]]:
    if stream is None:
        return
    try:
        for line in stream:
            if stop_event.is_set():
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj
    except (OSError, ValueError):
        pass


def _stop_pipe_process(
    proc: subprocess.Popen[str],
    write_lock: threading.Lock,
    reader_thread: Optional[threading.Thread],
    stderr_thread: Optional[threading.Thread],
) -> Optional[int]:
    if write_lock.acquire(blocking=False):
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
        finally:
            write_lock.release()
    code = _kill_process_group(proc, timeout=1.0)
    cur = threading.current_thread()
    if reader_thread is not None and cur is not reader_thread:
        reader_thread.join(timeout=2.0)
    if stderr_thread is not None and cur is not stderr_thread:
        stderr_thread.join(timeout=1.0)
    if write_lock.acquire(timeout=1.0):
        try:
            _close_proc_pipes(proc)
        finally:
            write_lock.release()
    return code


def _finalize_pipe_process(
    proc: subprocess.Popen[str],
    write_lock: threading.Lock,
    stop_event: threading.Event,
    stderr_thread: Optional[threading.Thread],
    state_lock: threading.Lock,
    stderr_tail: List[str],
    should_notify: bool = True,
) -> Tuple[Optional[int], str]:
    exit_code = (
        _kill_process_group(proc, timeout=0.5)
        if stop_event.is_set()
        else _wait_or_kill_process(proc, timeout=1.5)
    )
    if should_notify and not stop_event.is_set():
        if stderr_thread is not None and threading.current_thread() is not stderr_thread:
            stderr_thread.join(timeout=1.0)
        with write_lock:
            _close_proc_pipes(proc)
        with state_lock:
            err_text = "\n".join(stderr_tail[-5:])
        return exit_code, err_text
    return exit_code, ""


def _read_matching_json(
    stream: Any,
    deadline: float,
    matcher: Callable[[Dict[str, Any]], bool],
    buf: Optional[bytearray] = None,
) -> Optional[Dict[str, Any]]:
    if buf is None:
        buf = bytearray()
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    while True:
        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                break
            raw_line = bytes(buf[:nl])
            del buf[: nl + 1]
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(obj, dict) and matcher(obj):
                return obj
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([fd], [], [], min(remaining, 0.25))
        except (OSError, ValueError):
            return None
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            return None
        if not chunk:
            stripped = bytes(buf).strip()
            buf.clear()
            if stripped:
                try:
                    obj = json.loads(stripped.decode("utf-8", errors="replace"))
                except ValueError:
                    return None
                if isinstance(obj, dict) and matcher(obj):
                    return obj
            return None
        buf.extend(chunk)


class _AppServerUnavailableError(Exception):
    pass


class _AppServerRpcError(_AppServerUnavailableError):
    pass


def _run_codex_app_server_rpc(
    codex_bin: str,
    method: str,
    params: Dict[str, Any],
    *,
    cwd: Optional[str] = None,
    env_overrides: Optional[Dict[str, str]] = None,
    timeout: float = 3.0,
) -> Dict[str, Any]:
    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        try:
            proc = subprocess.Popen(
                [codex_bin, "app-server"],
                cwd=cwd,
                env=_build_agent_env(env_overrides),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=False,
                bufsize=0,
                start_new_session=True,
            )
        except OSError as exc:
            raise _AppServerUnavailableError(f"Failed launching codex app-server: {exc}") from exc
        assert proc.stdin is not None and proc.stdout is not None
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "orca_lite", "title": "Orca Lite", "version": __version__},
                "capabilities": {"experimentalApi": True},
            },
        }
        proc.stdin.write((json.dumps(init_req) + "\n").encode("utf-8"))
        proc.stdin.flush()
        deadline = time.monotonic() + timeout
        stdout_buf = bytearray()
        init_resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 1,
            buf=stdout_buf,
        )
        if init_resp is None or "result" not in init_resp:
            raise _AppServerUnavailableError("Codex app-server initialize failed")
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "method": "initialized", "params": {}}) + "\n").encode("utf-8")
        )
        proc.stdin.write(
            (json.dumps({"jsonrpc": "2.0", "id": 2, "method": method, "params": params}) + "\n").encode("utf-8")
        )
        proc.stdin.flush()
        resp = _read_matching_json(
            proc.stdout,
            deadline,
            lambda o: o.get("id") == 2,
            buf=stdout_buf,
        )
        if resp is None:
            raise _AppServerUnavailableError(f"Codex app-server timed out during {method}")
        if "error" in resp:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise _AppServerRpcError(str(msg))
        res = resp.get("result")
        return res if isinstance(res, dict) else {}
    except (_AppServerUnavailableError, _AppServerRpcError):
        raise
    except (OSError, ValueError) as exc:
        raise _AppServerUnavailableError(str(exc)) from exc
    finally:
        if proc is not None:
            _kill_process_group(proc, timeout=0.5)
            _close_proc_pipes(proc)


class _BaseChatAdapter:
    def is_alive(self) -> bool:
        return False

    def start(self) -> None:
        raise NotImplementedError

    def send_user_message(
        self,
        text: str,
        user_msg_id: Optional[str] = None,
        attachments: Optional[List[Attachment]] = None,
    ) -> None:
        raise NotImplementedError

    def validate_steer(self) -> None:
        raise ValidationError("Mid-turn steer is not supported by this adapter")

    def steer(self, text: str, attachments: Optional[List[Attachment]] = None) -> None:
        raise ValidationError("Mid-turn steer is not supported by this adapter")

    def rewind(self, anchor: Optional[str] = None) -> bool:
        return False

    def resolve_approval(
        self,
        request_id: str,
        decision: str,
        message: str = "",
        answers: Optional[Dict[str, Any]] = None,
    ) -> None:
        raise ValidationError("No active approval handler for this adapter")

    def interrupt(self) -> None:
        pass

    def stop(self) -> Optional[int]:
        return None
