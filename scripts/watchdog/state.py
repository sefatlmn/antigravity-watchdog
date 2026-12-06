"""State locking, JSON persistence, paths, constants, and redaction helpers."""

import datetime
import errno
import json
import os
import re
import shutil
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore

def _resolve_app_data_dir() -> Path:
    """Resolve Antigravity app data dir from standard env vars or default."""
    for var in ("ANTIGRAVITY_APP_DATA_DIR", "ANTIGRAVITY_SIDECAR_APP_DATA_DIR"):
        raw = os.environ.get(var, "").strip()
        if raw:
            p = Path(raw).expanduser()
            if var == "ANTIGRAVITY_APP_DATA_DIR" or p.is_absolute():
                return p
    exec_data_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if exec_data_dir:
        cur = Path(exec_data_dir).expanduser()
        for parent in [cur, *cur.parents]:
            if parent.name == "sidecar_data" and parent.parent != parent:
                return parent.parent
    return HOME / ".gemini" / "antigravity"


HOME = Path.home()


APP_DATA_DIR = _resolve_app_data_dir()


WATCHDOG_DIR = APP_DATA_DIR / "watchdog"


STATE_FILE = WATCHDOG_DIR / "state.json"


LOCK_FILE = WATCHDOG_DIR / "state.lock"


STATE_LOCK_DIR = WATCHDOG_DIR / "state.json.lock"


WORKTREES_DIR = WATCHDOG_DIR / "worktrees"


LOGS_DIR = WATCHDOG_DIR / "logs"


ENV_CACHE_FILE = WATCHDOG_DIR / "ls_env.json"


CONVERSATION_SUMMARIES_DB = APP_DATA_DIR / "conversation_summaries.db"


BRAIN_DIR = APP_DATA_DIR / "brain"


PROJECTS_DIR = HOME / ".gemini" / "config" / "projects"


NEXT_STEPS_DIR_NAME = "next_steps"


PLUGIN_DIR = Path(__file__).resolve().parent.parent.parent


SKILL_PATH = PLUGIN_DIR / "skills" / "watchdog-auditor" / "SKILL.md"
CTL_SCRIPT_PATH = PLUGIN_DIR / "scripts" / "watchdog_ctl.py"


AGENTAPI_DEFAULT = APP_DATA_DIR / "bin" / ("agentapi.exe" if sys.platform == "win32" else "agentapi")


QUEUED_TIMEOUT = 600


TODO_COMMENT_RE = re.compile(r'(?:^\s*(?://|#|/\*|\*|<!--)|(?<=\s)(?://|#)).*?\b(TODO|FIXME|BUG|HACK)\b')


SENSITIVE_FILE_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\..+)?|.*(?:secret|credential|passwd|private[_-]?key).*|id_(?:rsa|ed25519|ecdsa).*|.*\.(?:pem|key|p12|pfx|keystore))$",
    re.IGNORECASE,
)


LOCK_AND_DOC_RE = re.compile(
    r"(?:^|/)(?:package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb|Cargo\.lock|poetry\.lock|uv\.lock|composer\.lock|Gemfile\.lock|LICENSE(?:[.-].*)?|README(?:\..*)?)$|\.(?:md|markdown|txt|rst|adoc)$",
    re.IGNORECASE,
)


FLAT_CONV_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


QUALIFIED_CONV_ID_RE = re.compile(
    r"^v1/[A-Za-z0-9_-]{1,64}/[A-Za-z0-9][A-Za-z0-9_.@-]{0,63}/[A-Za-z0-9][A-Za-z0-9_-]{0,127}$"
)


def _is_safe_git_rev(rev: Any) -> bool:
    """Reject empty, option-like, or control-character Git revision inputs."""
    if not isinstance(rev, str):
        return False
    s = rev.strip()
    if not s or s.startswith("-") or ".." in s or "@{/" in s:
        return False
    if any(ch in s for ch in ("\x00", "\n", "\r", "\t", " ")):
        return False
    return True


def redact_sensitive_text(text: str) -> str:
    """Redact common API tokens, bearer headers, and inline secrets from text."""
    if not text:
        return ""
    out = re.sub(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})\b",
        "[REDACTED]",
        str(text),
    )
    out = re.sub(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}", r"\1[REDACTED]", out, flags=re.IGNORECASE)
    out = re.sub(
        r"((?:api[_-]?key|secret|password|passwd|access[_-]?token|auth[_-]?token|csrf[_-]?token)\s*[:=]\s*['\"]?)[^\s'\",;]{8,}",
        r"\1[REDACTED]",
        out,
        flags=re.IGNORECASE,
    )
    return out


def _resolve_brain_conv_dir(conv_id: str) -> Optional[Path]:
    """Validate and confine a conversation ID strictly under BRAIN_DIR."""
    if not conv_id or not isinstance(conv_id, str):
        return None
    cid = conv_id.strip()
    if not cid or "\\" in cid or ".." in cid or "\x00" in cid or cid.startswith("/"):
        return None
    if not (FLAT_CONV_ID_RE.match(cid) or QUALIFIED_CONV_ID_RE.match(cid)):
        return None
    try:
        brain_root = BRAIN_DIR.resolve()
        cand = (BRAIN_DIR / cid).resolve()
        cand.relative_to(brain_root)
        if cand == brain_root:
            return None
        return cand
    except Exception:
        return None


SKIP_TAGS = ("[auto-review]", "[skip-watchdog]", "[watchdog]")


EMPTY_TREE_HASH = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


SKIP_SCAN_DIRS = {
    ".git",
    "node_modules",
    ".antigravity",
    ".venv",
    "venv",
    "dist",
    "build",
    "__pycache__",
    ".next",
    ".nuxt",
    "target",
    "coverage",
    ".turbo",
    ".cache",
    "tmp",
    "temp",
    "vendor",
    "Pods",
    "DerivedData",
    ".output",
    ".svelte-kit",
}


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def ensure_dirs() -> None:
    for d in (WATCHDOG_DIR, WORKTREES_DIR, LOGS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def default_state() -> Dict[str, Any]:
    return {
        "auto_dispatch": True,
        "skip_docs_only": True,
        "repos": {},
        "jobs": [],
        "active_watchdog_conversations": [],
    }


def is_pid_alive(pid: int) -> bool:
    """Check if a process with the given PID is alive across platforms."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        try:
            import ctypes
            SYNCHRONIZE = 0x00100000
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid
            )
            if not handle:
                return ctypes.GetLastError() == 5  # ERROR_ACCESS_DENIED means process exists
            alive = (ctypes.windll.kernel32.WaitForSingleObject(handle, 0) == 0x00000102)
            ctypes.windll.kernel32.CloseHandle(handle)
            return bool(alive)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, OSError) as e:
        return getattr(e, "errno", None) == errno.EPERM


class StateLock:
    MAX_RETRIES: int = 120
    _depth: int = 0
    _fp: Optional[Any] = None
    _thread_lock = threading.RLock()
    _dir_acquired: bool = False

    @staticmethod
    def _unlock_fp(fp: Any) -> None:
        if fp is None:
            return
        try:
            if fcntl is not None:
                fcntl.flock(fp.fileno(), fcntl.LOCK_UN)
            else:
                try:
                    import msvcrt
                    fp.seek(0)
                    msvcrt.locking(fp.fileno(), msvcrt.LK_UNLCK, 1)
                except Exception:
                    pass
        finally:
            fp.close()

    def __enter__(self) -> "StateLock":
        StateLock._thread_lock.acquire()
        try:
            if StateLock._depth == 0:
                ensure_dirs()
                fp = open(LOCK_FILE, "a+")
                try:
                    file_acquired = False
                    for _ in range(StateLock.MAX_RETRIES):
                        try:
                            if fcntl is not None:
                                fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                                file_acquired = True
                                break
                            else:
                                import msvcrt
                                if fp.tell() == 0:
                                    fp.write("0")
                                    fp.flush()
                                fp.seek(0)
                                msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
                                file_acquired = True
                                break
                        except (BlockingIOError, OSError):
                            time.sleep(0.025)
                    if not file_acquired:
                        raise TimeoutError(f"Timed out acquiring file state lock: {LOCK_FILE}")
                    StateLock._fp = fp
                except Exception:
                    fp.close()
                    raise
                # Coordinate with sidecar panel's directory lock
                StateLock._dir_acquired = False
                for _ in range(StateLock.MAX_RETRIES):
                    try:
                        STATE_LOCK_DIR.mkdir(parents=True, exist_ok=False)
                        StateLock._dir_acquired = True
                        try:
                            (STATE_LOCK_DIR / "pid").write_text(str(os.getpid()), encoding="utf-8")
                        except Exception:
                            pass
                        break
                    except FileExistsError:
                        try:
                            mtime = STATE_LOCK_DIR.stat().st_mtime
                            age = time.time() - mtime
                            pid_file = STATE_LOCK_DIR / "pid"
                            pid_exists = pid_file.exists()
                            stale_limit = 1.5 if pid_exists else 5.0
                            if age > stale_limit:
                                is_alive = False
                                if pid_exists:
                                    try:
                                        pid_str = pid_file.read_text(encoding="utf-8").strip()
                                        if pid_str.isdigit():
                                            pid = int(pid_str)
                                            if pid > 0:
                                                is_alive = is_pid_alive(pid)
                                    except Exception:
                                        pass
                                if not is_alive:
                                    stale_dir = STATE_LOCK_DIR.with_name(
                                        f"state.json.lock.stale.{os.getpid()}.{time.time_ns()}"
                                    )
                                    try:
                                        STATE_LOCK_DIR.rename(stale_dir)
                                        shutil.rmtree(stale_dir, ignore_errors=True)
                                    except OSError:
                                        pass
                                    continue
                        except Exception:
                            pass
                        time.sleep(0.025)
                    except Exception:
                        break
                if not StateLock._dir_acquired:
                    try:
                        StateLock._unlock_fp(StateLock._fp)
                    finally:
                        StateLock._fp = None
                    raise TimeoutError(f"Timed out acquiring directory state lock: {STATE_LOCK_DIR}")
            StateLock._depth += 1
            return self
        except Exception:
            StateLock._thread_lock.release()
            raise

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        try:
            StateLock._depth = max(0, StateLock._depth - 1)
            if StateLock._depth == 0:
                if StateLock._dir_acquired:
                    try:
                        shutil.rmtree(STATE_LOCK_DIR, ignore_errors=True)
                    except Exception:
                        pass
                    StateLock._dir_acquired = False
                if StateLock._fp is not None:
                    try:
                        StateLock._unlock_fp(StateLock._fp)
                    finally:
                        StateLock._fp = None
        finally:
            StateLock._thread_lock.release()


def atomic_write_json(path: Path, data: Any, mode: Optional[int] = None) -> None:
    """Atomically write JSON data to `path` via a unique sibling temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}.tmp")
    payload = json.dumps(data, indent=2)
    try:
        if mode is not None:
            fd = os.open(str(tmp_file), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                fp.write(payload)
        else:
            tmp_file.write_text(payload, encoding="utf-8")
        tmp_file.replace(path)
    except Exception:
        try:
            tmp_file.unlink(missing_ok=True)
        except Exception:
            pass
        raise


def _sanitize_state(data: Dict[str, Any]) -> Dict[str, Any]:
    base = default_state()
    base.update(data)
    base["auto_dispatch"] = bool(base.get("auto_dispatch", True))
    base["skip_docs_only"] = bool(base.get("skip_docs_only", True))
    if not isinstance(base.get("repos"), dict):
        base["repos"] = {}
    if not isinstance(base.get("jobs"), list):
        base["jobs"] = []
    else:
        base["jobs"] = [j for j in base["jobs"] if isinstance(j, dict)]
    if not isinstance(base.get("active_watchdog_conversations"), list):
        base["active_watchdog_conversations"] = []
    else:
        base["active_watchdog_conversations"] = [str(c) for c in base["active_watchdog_conversations"] if c]
    return base


def load_state() -> Dict[str, Any]:
    ensure_dirs()
    if not STATE_FILE.exists():
        return default_state()
    last_err: Optional[Exception] = None
    for attempt in range(3):
        try:
            raw = STATE_FILE.read_text(encoding="utf-8")
            if not raw.strip():
                raise ValueError("Empty state.json")
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("state.json root is not a JSON object")
            return _sanitize_state(data)
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(0.015)
    try:
        corrupt_bak = WATCHDOG_DIR / f"state.json.corrupt.{int(time.time())}"
        shutil.copy2(STATE_FILE, corrupt_bak)
    except Exception:
        pass
    if last_err is not None:
        print(f"Warning: recovered from corrupted state.json ({last_err})", file=sys.stderr)
    return default_state()


def save_state(state: Dict[str, Any]) -> None:
    ensure_dirs()
    if len(state.get("jobs", [])) > 100:
        state["jobs"] = state["jobs"][:100]
    atomic_write_json(STATE_FILE, state)


def cache_ls_env() -> None:
    """Persist Language Server connection variables when available so background workers can use them."""
    ensure_dirs()
    keys = [
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
        "ANTIGRAVITY_AGENTAPI_EXE",
        "ANTIGRAVITY_APP_DATA_DIR",
        "ANTIGRAVITY_SIDECAR_APP_DATA_DIR",
    ]
    found = {k: os.environ[k] for k in keys if os.environ.get(k)}
    if found.get("ANTIGRAVITY_LS_ADDRESS") and found.get("ANTIGRAVITY_CSRF_TOKEN"):
        try:
            atomic_write_json(ENV_CACHE_FILE, found, mode=0o600)
        except Exception:
            pass


def get_cached_ls_env() -> Dict[str, str]:
    env = dict(os.environ)
    if ENV_CACHE_FILE.exists():
        try:
            cached = json.loads(ENV_CACHE_FILE.read_text(encoding="utf-8"))
            for k, v in cached.items():
                if v and not env.get(k):
                    env[k] = str(v)
        except Exception:
            pass
    return env

