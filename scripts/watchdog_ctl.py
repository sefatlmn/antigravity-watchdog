#!/usr/bin/env python3
"""
Watchdog Controller (watchdog_ctl.py)

Manages state, isolated Git worktrees, git history sync (automatic youngest-commit
resolution across branches and nested repos), job queueing, background agent dispatch,
fix-branch application, and cleanup for the global Antigravity Watchdog plugin.
"""

import argparse
import datetime
import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SKILL_PATH = PLUGIN_DIR / "skills" / "watchdog-auditor" / "SKILL.md"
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


def resolve_host(preferred_host: str = "") -> str:
    """Always resolves to 'antigravity' for this Antigravity-optimized plugin."""
    return "antigravity"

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


def run_git(repo_path: Path, args: List[str], timeout: int = 15) -> Tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path)] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def get_commit_info(repo_root: Path, rev: str = "HEAD") -> Optional[Dict[str, Any]]:
    if not _is_safe_git_rev(rev):
        return None
    rc_v, verified_rev, _ = run_git(repo_root, ["rev-parse", "--verify", f"{rev}^{{commit}}"])
    target_rev = verified_rev.strip() if rc_v == 0 and verified_rev.strip() else rev
    fmt = "%H%n%h%n%ct%n%cr%n%an%n%T%n%s%n%B"
    rc, out, _ = run_git(repo_root, ["log", "-1", f"--format={fmt}", target_rev, "--"])
    if rc != 0 or not out:
        return None
    lines = out.split("\n")
    if len(lines) < 7:
        return None
    full_sha = lines[0].strip()
    short_sha = lines[1].strip()
    try:
        ts = int(lines[2].strip())
    except ValueError:
        ts = int(datetime.datetime.now().timestamp())
    relative_time = lines[3].strip()
    author = lines[4].strip()
    tree_hash = lines[5].strip()
    subject = lines[6].strip()
    body = "\n".join(lines[7:]).strip()

    rc_p, parent_out, _ = run_git(repo_root, ["rev-parse", f"{full_sha}~1"])
    parent_sha = parent_out.strip() if rc_p == 0 else ""

    return {
        "sha": full_sha,
        "short_sha": short_sha,
        "timestamp": ts,
        "committed_at": datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat(),
        "relative_time": relative_time,
        "author": author,
        "tree_hash": tree_hash,
        "is_empty_tree": tree_hash == EMPTY_TREE_HASH,
        "subject": subject,
        "body": body,
        "parent_sha": parent_sha,
        "is_auto_review": any(tag in (f"{subject}\n{body}") for tag in SKIP_TAGS),
        "is_docs_only": is_docs_only_commit(repo_root, full_sha),
    }


def get_youngest_commit(
    repo_root: Path, limit: int = 12
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Scan git commit history across HEAD and all local branches/tags (excluding fix/watchdog-* branches)
    and return (youngest_commit, recent_commits) sorted by (is_non_empty_tree, timestamp) DESC.
    """
    fmt = "%H%x1f%h%x1f%ct%x1f%cr%x1f%an%x1f%T%x1f%s"
    rc, out, _ = run_git(
        repo_root,
        [
            "log",
            "--exclude=fix/watchdog-*",
            "--branches",
            "--tags",
            "HEAD",
            "--date-order",
            f"-n{limit * 2}",
            f"--format={fmt}",
        ],
    )
    if rc != 0 or not out:
        info = get_commit_info(repo_root, "HEAD")
        return (info, [info] if info else [])

    commits: List[Dict[str, Any]] = []
    seen_shas = set()
    for raw_line in out.splitlines():
        parts = raw_line.strip().split("\x1f")
        if len(parts) < 7:
            continue
        full_sha, short_sha, ts_str, rel_time, author, tree_hash, subject = parts[:7]
        if full_sha in seen_shas:
            continue
        seen_shas.add(full_sha)
        try:
            ts = int(ts_str)
        except ValueError:
            ts = 0
        commits.append(
            {
                "sha": full_sha,
                "short_sha": short_sha,
                "timestamp": ts,
                "committed_at": datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).isoformat(),
                "relative_time": rel_time,
                "author": author,
                "tree_hash": tree_hash,
                "is_empty_tree": tree_hash == EMPTY_TREE_HASH,
                "subject": subject,
                "is_auto_review": any(tag in subject for tag in SKIP_TAGS),
            }
        )

    if not commits:
        info = get_commit_info(repo_root, "HEAD")
        return (info, [info] if info else [])

    # Sort strictly by (non-empty tree first, newest commit timestamp first)
    commits.sort(key=lambda c: (0 if c["is_empty_tree"] else 1, c["timestamp"]), reverse=True)
    recent = commits[:limit]

    # Enrich the youngest commit with full body & parent_sha
    youngest_full = get_commit_info(repo_root, recent[0]["sha"])
    if youngest_full:
        recent[0] = youngest_full

    return recent[0], recent


def _repo_head_score(repo: Path) -> Tuple[int, int]:
    """Return (is_non_empty_tree, youngest_commit_timestamp) for sorting candidate git roots."""
    rc, out, _ = run_git(
        repo,
        ["log", "-1", "--exclude=fix/watchdog-*", "--branches", "--tags", "HEAD", "--date-order", "--format=%T\x1f%ct"],
    )
    if rc != 0 or not out:
        rc, out, _ = run_git(repo, ["log", "-1", "--format=%T\x1f%ct", "HEAD"])
    if rc != 0 or not out:
        return (0, 0)
    parts = out.splitlines()[0].strip().split("\x1f")
    tree_hash = parts[0].strip() if parts else ""
    try:
        ts = int(parts[1].strip()) if len(parts) > 1 else 0
    except ValueError:
        ts = 0
    non_empty = 0 if (not tree_hash or tree_hash == EMPTY_TREE_HASH) else 1
    return (non_empty, ts)


def _normalize_path_str(path_val: Any) -> str:
    """Normalize a filesystem path or file:// URI into a clean slash-normalized string."""
    if not path_val:
        return ""
    s = str(path_val).strip()
    if s.lower().startswith("file://"):
        s = re.sub(r"^file://(localhost)?", "", s, flags=re.I)
        try:
            s = urllib.parse.unquote(s)
        except Exception:
            pass
    elif "%" in s:
        try:
            s = urllib.parse.unquote(s)
        except Exception:
            pass
    if re.match(r"^/[a-zA-Z]:([\\/]|$)", s):
        s = s[1:]
    s = s.replace("\\", "/")
    if re.match(r"^[a-zA-Z]:/*$", s):
        return s[:2] + "/"
    return s.rstrip("/")


def clean_repo_path(path_str: Any) -> Optional[Path]:
    """Clean and resolve a repository or workspace path, handling file:// URIs, percent-encoding, and Windows drive letters."""
    s = _normalize_path_str(path_str)
    if not s:
        return None
    if re.match(r"^[a-zA-Z]:/$", s):
        s = s[:2] + "\\"
    try:
        return Path(s).expanduser().resolve()
    except Exception:
        return None


def discover_git_roots(path_str: str) -> List[Path]:
    """
    Discover git repository roots at path_str and up to 3 directory levels below it,
    sorted by (is_non_empty_tree, youngest_commit_timestamp) descending.
    Automatically filters out empty-tree wrapper repositories when nested real repositories exist.
    """
    p = clean_repo_path(path_str)
    if not p or not p.exists():
        return []
    if p.is_file():
        p = p.parent
    try:
        home_resolved = HOME.resolve()
        if p == home_resolved or p == Path(p.anchor):
            return []
    except Exception:
        pass
    if "watchdog/worktrees" in str(p) or ".antigravity/worktrees" in str(p):
        return []

    candidates: List[Path] = []
    seen = set()

    rc, out, _ = run_git(p, ["rev-parse", "--show-toplevel"])
    if rc == 0 and out:
        root = Path(out).resolve()
        try:
            home_resolved = HOME.resolve()
            is_home_or_root = (root == home_resolved or root == Path(root.anchor))
        except Exception:
            is_home_or_root = False
        if not is_home_or_root and "watchdog/worktrees" not in str(root) and ".antigravity/worktrees" not in str(root):
            if root == p and _repo_head_score(root)[0] == 1:
                return [root]
            candidates.append(root)
            seen.add(str(root))

    def _scan_dir(d: Path, depth: int) -> None:
        if depth > 3:
            return
        try:
            for child in d.iterdir():
                if not child.is_dir() or child.name.startswith(".") or child.name in SKIP_SCAN_DIRS:
                    continue
                if (child / ".git").exists():
                    r = child.resolve()
                    if str(r) not in seen and "watchdog/worktrees" not in str(r):
                        seen.add(str(r))
                        candidates.append(r)
                else:
                    _scan_dir(child, depth + 1)
        except Exception:
            pass

    _scan_dir(p, 1)

    scored = [(repo, _repo_head_score(repo)) for repo in candidates]
    scored.sort(key=lambda item: item[1], reverse=True)

    # If there is at least one non-empty repo, drop any outer wrapper repo whose score has non_empty == 0
    has_non_empty = any(score[0] == 1 for _, score in scored)
    if has_non_empty:
        scored = [(repo, score) for repo, score in scored if score[0] == 1]

    return [repo for repo, _ in scored]


def resolve_git_root(path_str: str) -> Optional[Path]:
    p = clean_repo_path(path_str)
    if not p:
        return None
    roots = discover_git_roots(str(p))
    return roots[0] if roots else None


def is_same_repo_path(p1: Any, p2: Any) -> bool:
    if not p1 or not p2:
        return False
    n1 = _normalize_path_str(p1)
    n2 = _normalize_path_str(p2)
    if not n1 or not n2:
        return False
    is_win_drive = bool(re.match(r"^[a-zA-Z]:", n1) or re.match(r"^[a-zA-Z]:", n2))
    case_insensitive = is_win_drive or sys.platform in ("win32", "darwin")
    if n1 == n2 or (case_insensitive and n1.lower() == n2.lower()):
        return True
    if is_win_drive and sys.platform != "win32":
        return False
    c1 = clean_repo_path(p1)
    c2 = clean_repo_path(p2)
    if c1 and c2:
        if c1 == c2:
            return True
        rn1 = str(c1).replace("\\", "/").rstrip("/")
        rn2 = str(c2).replace("\\", "/").rstrip("/")
        return rn1 == rn2 or (case_insensitive and rn1.lower() == rn2.lower())
    return False


def _resolve_agentapi_bin(env: Dict[str, str]) -> Optional[str]:
    """Resolve the Antigravity agentapi binary across platforms and runtime contexts."""
    exe_name = "agentapi.exe" if sys.platform == "win32" else "agentapi"
    candidates = [
        env.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip(),
        str(APP_DATA_DIR / "bin" / exe_name),
        str(APP_DATA_DIR / "bin" / "agentapi"),
        shutil.which("agentapi", path=env.get("PATH")) or "",
        str(AGENTAPI_DEFAULT),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    return None


def invoke_agentapi(
    subcmd_args: List[str],
    cwd: Optional[Path] = None,
    timeout: int = 10,
    log_file: Optional[Path] = None,
) -> Optional[subprocess.CompletedProcess]:
    """Invoke Antigravity's agentapi CLI uniformly with diagnostics logging."""
    if os.environ.get("WATCHDOG_DISABLE_AGENTAPI", "").strip().lower() in ("1", "true", "yes"):
        return None
    env = get_cached_ls_env()
    agentapi_bin = _resolve_agentapi_bin(env)
    if not agentapi_bin:
        return None
    sanitized_args = [
        re.sub(r"[\r\n\x00]+", " ", arg).strip() if arg.startswith("--title=") else arg
        for arg in subcmd_args
    ]
    if "language_server" in Path(agentapi_bin).name.lower():
        cmd = [agentapi_bin, "agentapi"] + sanitized_args
    else:
        cmd = [agentapi_bin] + sanitized_args
    target_log = log_file or (LOGS_DIR / "agentapi.log")
    effective_cwd = str(cwd) if cwd and Path(cwd).exists() else str(Path.cwd())
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=effective_cwd,
            env=env,
            timeout=timeout,
        )
        if log_file is not None or proc.returncode != 0:
            try:
                ensure_dirs()
                with open(target_log, "a", encoding="utf-8") as lf:
                    lf.write(f"\n[{now_iso()}] agentapi {' '.join(subcmd_args[:2])} rc={proc.returncode}\n")
                    if log_file is not None and proc.stdout:
                        lf.write(f"STDOUT:\n{proc.stdout}\n")
                    if proc.stderr:
                        lf.write(f"STDERR:\n{proc.stderr}\n")
            except Exception:
                pass
        return proc
    except Exception as exc:
        try:
            ensure_dirs()
            with open(target_log, "a", encoding="utf-8") as lf:
                lf.write(f"[{now_iso()}] Failed to invoke agentapi ({' '.join(subcmd_args[:2])}): {exc}\n")
        except Exception:
            pass
        return None


def read_last_transcript_step(t_file: Path) -> Optional[Dict[str, Any]]:
    """Read the latest valid JSON step from the tail of a transcript.jsonl file."""
    if not t_file.exists():
        return None
    try:
        with open(t_file, "rb") as fp:
            fp.seek(0, 2)
            size = fp.tell()
            for tail_bytes in (65536, 524288):
                fp.seek(max(0, size - tail_bytes), 0)
                chunk = fp.read().decode("utf-8", errors="ignore")
                for line in reversed(chunk.splitlines()):
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            parsed = json.loads(line)
                            if isinstance(parsed, dict) and "type" in parsed:
                                return parsed
                        except Exception:
                            pass
                if size <= tail_bytes:
                    break
    except Exception:
        pass
    return None


def _parse_workspace_uris(w_uris: Any) -> List[str]:
    if not w_uris:
        return []
    raw_list: List[str] = []
    if isinstance(w_uris, list):
        raw_list = [str(x) for x in w_uris if x]
    elif isinstance(w_uris, str):
        s = w_uris.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    raw_list = [str(x) for x in parsed if x]
            except Exception:
                raw_list = [s]
        else:
            raw_list = [part.strip() for part in s.split(",") if part.strip()]
    return [_normalize_path_str(u) for u in raw_list if _normalize_path_str(u)]


def _workspace_uri_matches_repo(uri_norm: str, repo_norm: str, parent_norm: str) -> bool:
    if not uri_norm or not repo_norm:
        return False
    u = uri_norm.lower() if sys.platform in ("win32", "darwin") else uri_norm
    r = repo_norm.lower() if sys.platform in ("win32", "darwin") else repo_norm
    p = parent_norm.lower() if (parent_norm and sys.platform in ("win32", "darwin")) else parent_norm
    if u == r or u.startswith(r + "/"):
        return True
    if p and u == p:
        return True
    return False


# -----------------------------------------------------------------------------
# 4-Pillar Project Intelligence & Next Steps Synthesizer
# -----------------------------------------------------------------------------

def get_project_conversations(repo_root: Path) -> List[Dict[str, Any]]:
    """
    Find all Antigravity conversations associated with this repository.
    Matches via:
    1. Exact repo or immediate parent workspace matching in `conversation_summaries.db`
    2. Project resource mapping in ~/.gemini/config/projects/*.json
    3. Bounded fallback on blank-URI rows only
    """
    repo_resolved = repo_root.resolve()
    repo_str = str(repo_resolved)
    repo_norm = _normalize_path_str(repo_resolved)
    repo_name = repo_root.name

    parent_dir = repo_resolved.parent
    parent_norm = ""
    if (
        parent_dir
        and parent_dir != repo_resolved
        and parent_dir != HOME
        and parent_dir != Path("/")
        and (parent_dir / repo_root.name).resolve() == repo_resolved
    ):
        parent_norm = _normalize_path_str(parent_dir)

    conversations: List[Dict[str, Any]] = []
    seen_ids = set()

    if not CONVERSATION_SUMMARIES_DB.exists():
        return conversations

    # Find project IDs from ~/.gemini/config/projects
    matched_project_ids = set()
    if PROJECTS_DIR.exists():
        try:
            for pfile in PROJECTS_DIR.glob("*.json"):
                try:
                    pdata = json.loads(pfile.read_text(encoding="utf-8"))
                    pid = pdata.get("id") or pfile.stem
                    resources = pdata.get("projectResources", {}).get("resources", [])
                    for res in resources:
                        f_uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri") or ""
                        uri_norm = _normalize_path_str(f_uri)
                        if _workspace_uri_matches_repo(uri_norm, repo_norm, parent_norm):
                            matched_project_ids.add(pid)
                            break
                except Exception:
                    pass
        except Exception:
            pass

    name_re = (
        re.compile(r"(?:^|[/\\\s\"'_-])" + re.escape(repo_name.lower()) + r"(?:$|[/\\\s\"'_-])")
        if repo_name and len(repo_name) > 3
        else None
    )

    repo_escape_candidates = [re.escape(s.replace("\\", "/")) for s in dict.fromkeys([repo_str, repo_norm]) if s]
    fallback4_re = (
        re.compile(
            r"(?:^|[^A-Za-z0-9_.-])(?:" + "|".join(repo_escape_candidates) + r")(?:[/\"'\s,}\]]|$)",
            re.IGNORECASE,
        )
        if repo_escape_candidates
        else None
    )

    try:
        db_uri = f"{CONVERSATION_SUMMARIES_DB.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(db_uri, uri=True, timeout=3.0)
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT conversation_id, title, preview, step_count, last_modified_time, project_id, workspace_uris
                FROM conversation_summaries
                ORDER BY last_modified_time DESC
                """
            )
            rows = cur.fetchall()
        finally:
            conn.close()

        transcript_scans = 0
        for row in rows:
            cid, title, preview, step_count, mtime, pid, w_uris = row
            if not cid or cid in seen_ids:
                continue

            matches = False
            # 1. Project ID match
            if pid and pid in matched_project_ids:
                matches = True

            # 2. Exact / immediate-parent workspace URI match
            parsed_uris = _parse_workspace_uris(w_uris)
            if not matches and parsed_uris:
                for uri_norm in parsed_uris:
                    if _workspace_uri_matches_repo(uri_norm, repo_norm, parent_norm):
                        matches = True
                        break

            # 3. Fallback (only when workspace_uris is blank): check repo_name boundary match in title/preview
            if not matches and not parsed_uris and name_re is not None:
                combined_text = f"{title or ''} {preview or ''}".lower()
                if name_re.search(combined_text):
                    matches = True

            # 4. Deep fallback (bounded, blank workspace_uris only): inspect transcript header/cwd
            if not matches and not parsed_uris and transcript_scans < 25 and fallback4_re is not None:
                conv_dir = _resolve_brain_conv_dir(cid)
                t_file = (conv_dir / ".system_generated" / "logs" / "transcript.jsonl") if conv_dir else None
                if t_file and t_file.exists():
                    transcript_scans += 1
                    try:
                        with open(t_file, "r", encoding="utf-8", errors="ignore") as tf:
                            for lines_checked, line in enumerate(tf):
                                if fallback4_re.search(line.replace("\\", "/")):
                                    matches = True
                                    break
                                if lines_checked >= 60:
                                    break
                    except Exception:
                        pass

            if matches:
                seen_ids.add(cid)
                conversations.append(
                    {
                        "conversationId": cid,
                        "title": title or "Untitled Conversation",
                        "preview": preview or "",
                        "stepCount": step_count or 0,
                        "lastModifiedTime": mtime or "",
                        "projectId": pid or "",
                        "host": "antigravity",
                    }
                )
    except Exception:
        pass

    return conversations


def get_conversation_user_requests(
    conv_id: str, limit: int = 5, transcript_path: Optional[Path] = None
) -> List[str]:
    """
    Extract chronological user requests from an Antigravity conversation transcript.
    """
    t_file: Optional[Path] = None
    if transcript_path and Path(transcript_path).exists():
        t_file = Path(transcript_path)
    elif conv_id:
        conv_dir = _resolve_brain_conv_dir(conv_id)
        if conv_dir:
            cand = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.exists():
                t_file = cand

    if not t_file or not t_file.exists():
        return []
    requests: List[str] = []
    try:
        file_size = t_file.stat().st_size
        if file_size > 2_000_000:
            with open(t_file, "rb") as fp:
                head_chunk = fp.read(131072)
                fp.seek(max(0, file_size - 1_048_576), 0)
                tail_chunk = fp.read()
            lines_iter = (head_chunk.decode("utf-8", errors="ignore") + "\n" + tail_chunk.decode("utf-8", errors="ignore")).splitlines()
        else:
            lines_iter = t_file.read_text(encoding="utf-8", errors="ignore").splitlines()
        for line in lines_iter:
            if not line.strip():
                continue
            try:
                step = json.loads(line)
                step_type = str(step.get("type", "")).upper()
                if step_type in ("PLANNER_RESPONSE", "MODEL", "GENERIC", "TOOL_RESPONSE"):
                    continue
                req_text = ""
                content = str(step.get("content", ""))
                if step_type in ("USER_INPUT", "USER"):
                    m = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", content, re.DOTALL)
                    if m:
                        req_text = m.group(1).strip()
                    else:
                        cleaned = re.sub(
                            r"<(ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?</\1>",
                            "",
                            content,
                            flags=re.DOTALL,
                        )
                        req_text = cleaned.strip()
                elif step_type == "SYSTEM_MESSAGE" and ("<original_task>" in content or "content=Task:" in content):
                    m = re.search(r"<original_task>(.*?)</original_task>", content, re.DOTALL)
                    if not m:
                        m = re.search(
                            r"content=(?:<original_task>\s*)?(Task:\s*.*?)(?:\n\n|</original_task>|$)",
                            content,
                            re.DOTALL,
                        )
                    if m:
                        req_text = m.group(1).strip()
                        req_text = re.sub(r"</?[A-Za-z0-9_]+>.*$", "", req_text, flags=re.DOTALL).strip()
                if req_text:
                    req_text = redact_sensitive_text(req_text)[:600].strip()
                if (
                    req_text
                    and not req_text.startswith("Comments on artifact URI:")
                    and not req_text.startswith("[WATCHDOG")
                    and not req_text.startswith("[NEXT-STEPS")
                    and not req_text.startswith("[Notice]")
                    and req_text not in requests
                ):
                    requests.append(req_text)
            except Exception:
                pass
    except Exception:
        pass
    return requests[-limit:]


def deep_analyze_conversations(repo_root: Path, convs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    Pillar 4: Deeply analyze user requests, instructions, and past plan artifacts
    across all linked project conversations.
    """
    intel: Dict[str, Any] = {
        "all_requests": [],
        "latest_directive": "",
        "pending_tasks": [],
        "completed_tasks": [],
        "recent_complaints": [],
        "total_chats_analyzed": len(convs),
    }

    recent_requests: List[str] = []
    seen_reqs = set()

    for c in convs[:10]:
        cid = c.get("conversationId")
        if not cid:
            continue

        # 1. Collect requests from transcript (newest first within each newest-first conversation)
        reqs = get_conversation_user_requests(cid, limit=6)
        for r in reversed(reqs):
            cleaned = re.sub(r"\s+", " ", r).strip()
            # Strip slash command prefixes like /impeccable, /plan, /audit
            cleaned = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", cleaned).strip()
            if cleaned and cleaned not in seen_reqs and len(cleaned) > 5:
                seen_reqs.add(cleaned)
                recent_requests.append(cleaned)
                # Check for user complaints or bug indicators
                lower_r = cleaned.lower()
                if any(k in lower_r for k in ("broken", "doesn't work", "does not work", "fix", "error", "fails", "stuck", "overhaul", "glitch", "crash")):
                    intel["recent_complaints"].append(cleaned[:120])

        # 2. Inspect brain directory artifacts for pending / completed tasks
        brain_path = _resolve_brain_conv_dir(cid)
        if brain_path and brain_path.exists():
            for art_name in ("implementation_plan.md", "walkthrough.md", "task.md"):
                art_file = brain_path / art_name
                if art_file.exists():
                    try:
                        content = art_file.read_text(encoding="utf-8", errors="ignore")
                        for line in content.splitlines():
                            line_s = line.strip()
                            if line_s.startswith("- [ ]") or line_s.startswith("* [ ]"):
                                item_text = line_s[5:].strip()
                                item_text = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", item_text).strip()
                                if item_text and item_text not in intel["pending_tasks"] and len(item_text) < 140:
                                    intel["pending_tasks"].append(item_text)
                            elif line_s.startswith("- [x]") or line_s.startswith("* [x]"):
                                item_text = line_s[5:].strip()
                                item_text = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", item_text).strip()
                                if item_text and item_text not in intel["completed_tasks"] and len(item_text) < 140:
                                    intel["completed_tasks"].append(item_text)
                    except Exception:
                        pass

    intel["all_requests"] = recent_requests
    if recent_requests:
        intel["latest_directive"] = recent_requests[0]

    return intel


def discover_project_handoff_and_specs(repo_root: Path) -> Dict[str, Any]:
    """
    Pillar 1: Specifically scan for handoff documents, product specifications,
    walkthroughs, and roadmap files to serve as primary source of truth.
    """
    result: Dict[str, Any] = {
        "found": False,
        "file": "",
        "rel_path": "",
        "doc_type": "",
        "title": "",
        "summary": "",
        "next_steps_items": [],
        "uncompleted_tasks": [],
        "completed_tasks": [],
        "sections": {},
    }

    # Priority candidate paths
    candidates = [
        # Handoff documents
        ("HANDOFF.md", "handoff"),
        ("handoff.md", "handoff"),
        ("project_handoff.md", "handoff"),
        ("PROJECT_HANDOFF.md", "handoff"),
        (".antigravity/handoff.md", "handoff"),
        (".antigravity/HANDOFF.md", "handoff"),
        ("docs/HANDOFF.md", "handoff"),
        ("docs/handoff.md", "handoff"),
        # Walkthrough documents
        ("WALKTHROUGH.md", "walkthrough"),
        ("walkthrough.md", "walkthrough"),
        ("docs/WALKTHROUGH.md", "walkthrough"),
        ("docs/walkthrough.md", "walkthrough"),
        # Product & Specification documents
        ("PRODUCT.md", "product"),
        ("product.md", "product"),
        ("docs/PRODUCT.md", "product"),
        ("ROADMAP.md", "roadmap"),
        ("roadmap.md", "roadmap"),
        ("TODO.md", "todo"),
        ("todo.md", "todo"),
        ("ARCHITECTURE.md", "architecture"),
        ("architecture.md", "architecture"),
        ("SPECIFICATION.md", "spec"),
        ("specification.md", "spec"),
        ("SPEC.md", "spec"),
        ("spec.md", "spec"),
        # Design document (lower priority per user directive)
        ("DESIGN.md", "design"),
        ("design.md", "design"),
    ]

    for rel_cand, doc_type in candidates:
        cand_path = repo_root / rel_cand
        if cand_path.exists() and cand_path.is_file():
            try:
                with open(cand_path, "r", encoding="utf-8", errors="ignore") as fp:
                    content = fp.read(262144).strip()
                if not content or len(content) < 40:
                    continue

                result["found"] = True
                result["file"] = str(cand_path)
                result["rel_path"] = rel_cand
                result["doc_type"] = doc_type

                lines = content.splitlines()

                # Extract title
                for line in lines:
                    if line.strip().startswith("# "):
                        result["title"] = line.strip().lstrip("#").strip()
                        break
                if not result["title"]:
                    result["title"] = cand_path.stem.replace("_", " ").title()

                current_section = ""
                section_lines: Dict[str, List[str]] = {}

                for line in lines:
                    line_s = line.strip()
                    if line_s.startswith("## ") or line_s.startswith("### "):
                        current_section = line_s.lstrip("#").strip().lower()
                        section_lines.setdefault(current_section, [])
                    elif current_section:
                        section_lines[current_section].append(line_s)

                    # Extract checklist tasks
                    if line_s.startswith("- [ ]") or line_s.startswith("* [ ]"):
                        task_text = line_s[5:].strip()
                        if task_text and task_text not in result["uncompleted_tasks"]:
                            result["uncompleted_tasks"].append(task_text)
                    elif line_s.startswith("- [x]") or line_s.startswith("* [x]"):
                        task_text = line_s[5:].strip()
                        if task_text and task_text not in result["completed_tasks"]:
                            result["completed_tasks"].append(task_text)

                for sec_name, s_lines in section_lines.items():
                    text_blob = "\n".join([l for l in s_lines if l and not l.strip().startswith("<!--")])
                    result["sections"][sec_name] = text_blob
                    # If this section is explicitly Next Steps / Remaining Work
                    if any(k in sec_name for k in ("next step", "remaining", "roadmap", "priority", "upcoming", "deliverable")):
                        for l in s_lines:
                            clean_l = l.lstrip("-*123456789. ").strip()
                            clean_l = re.sub(r"<!--.*?-->", "", clean_l).strip()
                            if clean_l and len(clean_l) > 10 and clean_l not in result["next_steps_items"]:
                                result["next_steps_items"].append(clean_l)

                # Prioritize explicit purpose/overview/description sections for summary
                found_purpose = ""
                for sec_k, sec_v in result["sections"].items():
                    if any(pk in sec_k for pk in ("product purpose", "purpose", "overview", "description", "mission", "goal", "about")):
                        clean_lines = [l.strip() for l in sec_v.splitlines() if l.strip() and not l.strip().startswith("<!--") and not l.strip().startswith("#")]
                        if clean_lines:
                            found_purpose = " ".join(clean_lines[:2])
                            break

                if found_purpose:
                    result["summary"] = re.sub(r"<!--.*?-->", "", found_purpose).strip()
                else:
                    summary_lines = []
                    for line in lines:
                        line_s = line.strip()
                        if line_s and not line_s.startswith("#") and not line_s.startswith("[") and not line_s.startswith("!") and not line_s.startswith("```") and not line_s.startswith("<!--"):
                            clean_s = re.sub(r"<!--.*?-->", "", line_s).strip()
                            if clean_s:
                                summary_lines.append(clean_s)
                                if len(summary_lines) >= 3:
                                    break
                    result["summary"] = " ".join(summary_lines[:2])

                # Enrich generic document titles (e.g. # Product -> Watchdog Product Specification)
                if result["title"].lower() in ("product", "handoff", "walkthrough", "roadmap", "specification", "spec", "todo"):
                    clean_repo_title = repo_root.name.replace("_", " ").replace("-", " ").title()
                    result["title"] = f"{clean_repo_title} {result['title']}"

                break
            except Exception:
                continue

    return result


def discover_project_manifests(repo_root: Path) -> Dict[str, Any]:
    """
    Pillar 2: Inspect package manifests (package.json, pyproject.toml, Cargo.toml, go.mod)
    to determine the project's purpose, dependencies, scripts, and test commands.
    """
    manifest: Dict[str, Any] = {
        "manifest_type": "",
        "name": "",
        "description": "",
        "version": "",
        "tech_stack": set(),
        "scripts": {},
        "test_command": "",
        "build_command": "",
    }

    # 1. package.json
    pkg_file = repo_root / "package.json"
    if pkg_file.exists():
        try:
            pdata = json.loads(pkg_file.read_text(encoding="utf-8"))
            manifest["manifest_type"] = "npm"
            manifest["name"] = pdata.get("name", "")
            manifest["description"] = pdata.get("description", "")
            manifest["version"] = pdata.get("version", "")
            manifest["scripts"] = pdata.get("scripts", {})

            deps = {**pdata.get("dependencies", {}), **pdata.get("devDependencies", {})}
            if "react" in deps:
                manifest["tech_stack"].add("React")
            if "vue" in deps:
                manifest["tech_stack"].add("Vue")
            if "svelte" in deps:
                manifest["tech_stack"].add("Svelte")
            if "vite" in deps:
                manifest["tech_stack"].add("Vite")
            if "next" in deps:
                manifest["tech_stack"].add("Next.js")
            if "electron" in deps:
                manifest["tech_stack"].add("Electron")
            if "playwright" in deps or "@playwright/test" in deps:
                manifest["tech_stack"].add("Playwright")
            if "jest" in deps:
                manifest["tech_stack"].add("Jest")
            if "vitest" in deps:
                manifest["tech_stack"].add("Vitest")
            if "tailwindcss" in deps:
                manifest["tech_stack"].add("TailwindCSS")
            if "typescript" in deps:
                manifest["tech_stack"].add("TypeScript")
            else:
                manifest["tech_stack"].add("JavaScript")

            if "test" in manifest["scripts"]:
                manifest["test_command"] = "npm test"
            if "build" in manifest["scripts"]:
                manifest["build_command"] = "npm run build"
        except Exception:
            pass

    # 2. Python (pyproject.toml, setup.py, requirements.txt)
    pyproject = repo_root / "pyproject.toml"
    if pyproject.exists():
        try:
            content = pyproject.read_text(encoding="utf-8", errors="ignore")
            manifest["manifest_type"] = manifest["manifest_type"] or "python"
            manifest["tech_stack"].add("Python")
            m_desc = re.search(r'description\s*=\s*["\']([^"\']+)["\']', content)
            if m_desc and not manifest["description"]:
                manifest["description"] = m_desc.group(1)
            if "pytest" in content:
                manifest["test_command"] = "pytest"
            if "fastapi" in content.lower():
                manifest["tech_stack"].add("FastAPI")
            if "django" in content.lower():
                manifest["tech_stack"].add("Django")
        except Exception:
            pass

    req_file = repo_root / "requirements.txt"
    if req_file.exists():
        manifest["tech_stack"].add("Python")
        try:
            req_content = req_file.read_text(encoding="utf-8", errors="ignore")
            if "pytest" in req_content and not manifest["test_command"]:
                manifest["test_command"] = "pytest"
        except Exception:
            pass

    # 3. Cargo.toml
    cargo_file = repo_root / "Cargo.toml"
    if cargo_file.exists():
        manifest["manifest_type"] = manifest["manifest_type"] or "cargo"
        manifest["tech_stack"].add("Rust")
        manifest["test_command"] = manifest["test_command"] or "cargo test"
        manifest["build_command"] = manifest["build_command"] or "cargo build"

    # 4. go.mod
    go_mod = repo_root / "go.mod"
    if go_mod.exists():
        manifest["manifest_type"] = manifest["manifest_type"] or "go"
        manifest["tech_stack"].add("Go")
        manifest["test_command"] = manifest["test_command"] or "go test ./..."

    manifest["tech_stack"] = sorted(list(manifest["tech_stack"]))
    return manifest


def parse_full_readme(repo_root: Path) -> Dict[str, Any]:
    """
    Pillar 2: Read the entire README.md to synthesize the project mission,
    features, architecture, and current development status.
    """
    result: Dict[str, Any] = {
        "found": False,
        "title": "",
        "tagline": "",
        "features": [],
        "overview": "",
        "roadmap_items": [],
    }

    readme_path = None
    for cand in ("README.md", "readme.md", "README", "Readme.md"):
        p = repo_root / cand
        if p.exists() and p.is_file():
            readme_path = p
            break

    if not readme_path:
        return result

    try:
        with open(readme_path, "r", encoding="utf-8", errors="ignore") as fp:
            content = fp.read(262144).strip()
        result["found"] = True
        lines = content.splitlines()

        for line in lines:
            if line.strip().startswith("# "):
                result["title"] = line.strip().lstrip("#").strip()
                break

        # Extract tagline / overview
        overview_lines = []
        for line in lines:
            line_s = line.strip()
            if line_s.startswith("#"):
                continue
            if line_s and not line_s.startswith("[") and not line_s.startswith("!") and not line_s.startswith("```"):
                overview_lines.append(line_s)
                if len(overview_lines) >= 3:
                    break
        result["overview"] = " ".join(overview_lines)
        if overview_lines:
            result["tagline"] = overview_lines[0]

        # Extract features and roadmap
        current_section = ""
        for line in lines:
            line_s = line.strip()
            if line_s.startswith("## "):
                current_section = line_s.lstrip("#").strip().lower()
            elif current_section:
                if any(k in current_section for k in ("feature", "capabilities", "highlight", "what is")):
                    if line_s.startswith("- ") or line_s.startswith("* "):
                        feat = line_s.lstrip("-* ").strip()
                        if feat and len(feat) > 5 and feat not in result["features"]:
                            result["features"].append(feat)
                elif any(k in current_section for k in ("roadmap", "upcoming", "todo", "next step")):
                    if line_s.startswith("- ") or line_s.startswith("* ") or line_s.startswith("- [ ]"):
                        item = line_s.lstrip("-* [ ]").strip()
                        if item and len(item) > 5 and item not in result["roadmap_items"]:
                            result["roadmap_items"].append(item)
    except Exception:
        pass

    return result


def deep_analyze_codebase(repo_root: Path, head_sha: str = "HEAD") -> Dict[str, Any]:
    """
    Pillar 3: Traverse the whole repository tree, categorize source files into
    architectural layers, detect entry points, scan active TODOs/FIXMEs,
    and trace recent git commit velocity.
    """
    codebase: Dict[str, Any] = {
        "entry_points": [],
        "ui_files": [],
        "logic_files": [],
        "test_files": [],
        "config_files": [],
        "all_source_files": [],
        "todos": [],
        "recent_commits": [],
        "dirty_files": [],
        "changed_files_head": [],
        "languages": set(),
        "has_tests": False,
    }

    # 1. Traverse directory tree
    try:
        for root, dirs, files in os.walk(str(repo_root)):
            # In-place directory pruning to avoid traversing ignored subtrees like node_modules
            dirs[:] = [
                d for d in dirs
                if d not in SKIP_SCAN_DIRS and not d.startswith(".") and d != "worktrees"
            ]
            root_path = Path(root)
            for file_name in files:
                p = root_path / file_name
                try:
                    rel_p = p.relative_to(repo_root)
                except ValueError:
                    continue
                rel_str = rel_p.as_posix()
                parts = rel_p.parts

                # Skip ignored or sensitive files
                if any(part in SKIP_SCAN_DIRS or part.startswith(".") for part in parts[:-1]):
                    continue
                if ".antigravity" in parts or "worktrees" in parts:
                    continue
                if SENSITIVE_FILE_RE.search(rel_str):
                    continue

                ext = p.suffix.lower()
                fname = file_name.lower()

                if ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".py", ".rs", ".go", ".cpp", ".c", ".h", ".html", ".css", ".scss", ".vue", ".svelte"):
                    codebase["all_source_files"].append(rel_str)

                    # Classify into architectural layers
                    if fname in ("index.html", "main.mjs", "app.js", "main.py", "app.py", "server.js", "server.py", "cli.py", "index.ts", "main.ts", "main.tsx", "watchdog_ctl.py"):
                        codebase["entry_points"].append(rel_str)
                    elif ext in (".tsx", ".jsx", ".vue", ".svelte", ".html", ".css", ".scss") or "sidecars/panel" in rel_str or "ui" in parts:
                        codebase["ui_files"].append(rel_str)
                    elif "test" in fname or "spec" in fname or "tests" in parts or "test" in parts:
                        codebase["test_files"].append(rel_str)
                        codebase["has_tests"] = True
                    else:
                        codebase["logic_files"].append(rel_str)

                    if ext in (".ts", ".tsx"):
                        codebase["languages"].add("TypeScript")
                    elif ext in (".js", ".jsx", ".mjs"):
                        codebase["languages"].add("JavaScript")
                    elif ext == ".py":
                        codebase["languages"].add("Python")
                    elif ext in (".html", ".css", ".scss"):
                        codebase["languages"].add("Web UI")
                    elif ext == ".rs":
                        codebase["languages"].add("Rust")
                    elif ext == ".go":
                        codebase["languages"].add("Go")

                    # Scan for debt markers in source comments
                    if p.stat().st_size < 250000 and len(codebase["todos"]) < 30:
                        try:
                            for i, line in enumerate(p.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
                                stripped = line.strip()
                                if TODO_COMMENT_RE.search(stripped) and len(stripped) < 140:
                                    codebase["todos"].append({
                                        "file": rel_str,
                                        "line": i,
                                        "text": redact_sensitive_text(stripped),
                                    })
                                    if len(codebase["todos"]) >= 30:
                                        break
                        except Exception:
                            pass
                elif fname in ("package.json", "tsconfig.json", "pyproject.toml", "cargo.toml", "vite.config.ts", "vite.config.js", "docker-compose.yml"):
                    codebase["config_files"].append(rel_str)
    except Exception:
        pass

    codebase["languages"] = sorted(list(codebase["languages"]))

    # 2. Git velocity: last 15 commits
    rc_log, log_out, _ = run_git(repo_root, ["log", "-n", "15", "--format=%H%x09%h%x09%s%x09%cd%x09%an"])
    if rc_log == 0 and log_out:
        for line in log_out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                codebase["recent_commits"].append({
                    "sha": parts[0],
                    "short_sha": parts[1],
                    "subject": parts[2],
                    "date": parts[3] if len(parts) > 3 else "",
                    "author": parts[4] if len(parts) > 4 else "",
                })

    # 3. Head commit delta
    rc_diff, diff_out, _ = run_git(repo_root, ["diff-tree", "--no-commit-id", "--name-status", "-r", head_sha])
    if rc_diff != 0 or not diff_out.strip():
        rc_diff, diff_out, _ = run_git(repo_root, ["diff", "--name-status", "HEAD~1..HEAD"])
    if rc_diff == 0 and diff_out:
        for line in diff_out.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2:
                status_code = parts[0].strip()
                file_rel = parts[-1].strip()
                if status_code != "D" and not SENSITIVE_FILE_RE.search(file_rel) and (repo_root / file_rel).is_file():
                    codebase["changed_files_head"].append({"status": status_code, "path": file_rel})

    # 4. Dirty working tree files
    rc_st, st_out, _ = run_git(repo_root, ["status", "--porcelain"])
    if rc_st == 0 and st_out:
        for line in st_out.splitlines():
            line_s = line.strip()
            if not line_s:
                continue
            parts = line_s.split(maxsplit=1)
            if len(parts) == 2:
                status_code = parts[0].strip()
                file_rel = parts[1].strip()
                if " -> " in file_rel:
                    file_rel = file_rel.split(" -> ")[-1].strip()
                file_rel = file_rel.strip('"')
                if "D" not in status_code and not SENSITIVE_FILE_RE.search(file_rel) and (repo_root / file_rel).is_file():
                    codebase["dirty_files"].append({"status": status_code, "path": file_rel})

    return codebase


def _sync_goal_to_proposals(ns_dir: Path, goal_data: Dict[str, Any]) -> None:
    proposals_file = ns_dir / "proposals.json"
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            p_data["goal"] = goal_data
            atomic_write_json(proposals_file, p_data)
        except Exception:
            pass


def load_goal(repo_root: Path) -> Dict[str, Any]:
    """
    Multi-source hierarchical goal discovery:
    1. User override in .antigravity/next_steps/goal.json
    2. Discovered Handoff / Product document (highest automated authority)
    3. Package Manifest description (package.json / pyproject.toml)
    4. Full README.md overview / tagline
    5. Earliest / latest user conversation intent
    6. Initial git commit subject
    7. Repository name fallback
    """
    # 1. Custom override
    goal_file = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME / "goal.json"
    if goal_file.exists():
        try:
            data = json.loads(goal_file.read_text(encoding="utf-8"))
            if data.get("goal"):
                return data
        except Exception:
            pass

    # 2. Handoff / Product document
    handoff = discover_project_handoff_and_specs(repo_root)
    if handoff.get("found"):
        title = handoff.get("title", "")
        summary = handoff.get("summary", "")
        uncompleted = handoff.get("uncompleted_tasks", [])
        doc_type_label = "Product Spec" if handoff.get("doc_type") == "product" else ("Walkthrough" if handoff.get("doc_type") == "walkthrough" else "Handoff")
        source_label = f"{doc_type_label} ({handoff['rel_path']})"
        clean_sum = re.sub(r"<!--.*?-->", "", summary).strip()
        if clean_sum and len(clean_sum) > 15:
            # Full summary without arbitrary character limit
            if title.lower() in clean_sum.lower()[:len(title) + 10]:
                full_goal = clean_sum
            else:
                full_goal = f"{title}: {clean_sum}"
            return {
                "goal": full_goal,
                "source": source_label,
                "updatedAt": now_iso(),
            }
        elif uncompleted:
            clean_unc = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", uncompleted[0]).strip()
            return {
                "goal": f"{title} - Next: {clean_unc}",
                "source": source_label,
                "updatedAt": now_iso(),
            }
        elif title:
            return {
                "goal": title,
                "source": source_label,
                "updatedAt": now_iso(),
            }

    # 3. Package manifest
    manifest = discover_project_manifests(repo_root)
    if manifest.get("description"):
        return {
            "goal": f"{manifest.get('name', repo_root.name)}: {manifest['description']}",
            "source": f"{manifest.get('manifest_type') or 'package'}.json",
            "updatedAt": now_iso(),
        }

    # 4. Full README
    readme = parse_full_readme(repo_root)
    if readme.get("found"):
        tagline = readme.get("tagline") or readme.get("overview")
        if tagline:
            title_str = readme.get("title") or repo_root.name
            if title_str.lower() in tagline.lower()[:len(title_str) + 10]:
                full_goal = tagline
            else:
                full_goal = f"{title_str} - {tagline}"
            return {
                "goal": full_goal,
                "source": "README.md",
                "updatedAt": now_iso(),
            }

    # 5. Conversation intent (earliest prompt from earliest conversation)
    convs = get_project_conversations(repo_root)
    if convs:
        sorted_convs = sorted(convs, key=lambda c: c.get("lastModifiedTime") or "")
        for c in sorted_convs:
            reqs = get_conversation_user_requests(c["conversationId"], limit=50)
            if reqs:
                first_req = reqs[0].split("\n")[0].strip()
                first_req = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", first_req).strip()
                if len(first_req) > 12:
                    return {
                        "goal": first_req,
                        "source": f"Conversation ({c.get('title') or 'Earliest Prompt'})",
                        "updatedAt": now_iso(),
                    }

    # 6. Initial commit
    rc, init_sha, _ = run_git(repo_root, ["rev-list", "--max-parents=0", "HEAD"])
    if rc == 0 and init_sha.strip():
        first_sha = init_sha.strip().splitlines()[0]
        first_info = get_commit_info(repo_root, first_sha)
        if first_info and first_info.get("subject") and not first_info["subject"].lower().startswith("initial commit"):
            return {
                "goal": first_info["subject"],
                "source": "Initial Commit",
                "updatedAt": now_iso(),
            }

    return {
        "goal": f"Develop and maintain {repo_root.name}",
        "source": "Repository Name",
        "updatedAt": now_iso(),
    }


def save_goal_override(repo_root: Path, goal_text: str) -> Dict[str, Any]:
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    goal_file = ns_dir / "goal.json"
    data = {
        "goal": goal_text.strip(),
        "source": "User Override",
        "updatedAt": now_iso(),
    }
    atomic_write_json(goal_file, data)
    _sync_goal_to_proposals(ns_dir, data)
    return data


def clear_goal_override(repo_root: Path) -> Dict[str, Any]:
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    goal_file = ns_dir / "goal.json"
    if goal_file.exists():
        goal_file.unlink()
    data = load_goal(repo_root)
    _sync_goal_to_proposals(ns_dir, data)
    return data


def refresh_project_goal(repo_root: Path) -> Dict[str, Any]:
    """
    Review codebase, especially .md and text files (README, handoff, specs, roadmap, todo),
    package manifests, and the latest commits to formulate and update the project goal.
    Saves the updated goal to .antigravity/next_steps/goal.json and synchronizes proposals.json.
    DOES NOT trigger next-steps proposals synthesis.
    """
    repo_root = Path(repo_root).resolve()

    # 1. Inspect handoff, walkthrough, specs, roadmap, and other markdown documentation
    handoff = discover_project_handoff_and_specs(repo_root)

    # 2. Inspect README.md and text overviews
    readme = parse_full_readme(repo_root)

    # 3. Inspect package manifests & tech stack
    manifest = discover_project_manifests(repo_root)

    # 4. Inspect latest commits for active direction
    _, recent_commits = get_youngest_commit(repo_root, limit=10)
    skip_tags = ["[skip-watchdog]", "[watchdog]", "[auto-review]"]
    recent_subjects = []
    for c in (recent_commits or []):
        subj = c.get("subject", "").strip()
        if not subj:
            continue
        for tag in skip_tags:
            subj = subj.replace(tag, "").strip()
        if subj and len(subj) > 5 and subj not in recent_subjects:
            recent_subjects.append(subj)
        if len(recent_subjects) >= 3:
            break

    recent_focus = recent_subjects[0] if recent_subjects else ""

    # 5. Additional scan for any .md or .txt files in root or docs/ with explicit goals/objectives
    extra_docs_goal = ""
    extra_docs_source = ""
    candidate_doc_dirs = [repo_root, repo_root / "docs", repo_root / ".antigravity"]
    for cdir in candidate_doc_dirs:
        if not cdir.exists() or not cdir.is_dir():
            continue
        try:
            for p in cdir.iterdir():
                if not p.is_file() or p.suffix.lower() not in (".md", ".txt", ".markdown"):
                    continue
                if p.name.lower() in ("readme.md", "handoff.md", "product.md", "walkthrough.md"):
                    continue
                content = p.read_text(encoding="utf-8", errors="ignore").strip()
                if not content or len(content) < 40:
                    continue
                lines = content.splitlines()
                for i, l in enumerate(lines):
                    ls = l.strip().lower()
                    if any(
                        ls.startswith(pref)
                        for pref in (
                            "# goal",
                            "# purpose",
                            "# mission",
                            "# project goal",
                            "## goal",
                            "## purpose",
                            "## mission",
                            "## project goal",
                        )
                    ):
                        subsequent = [
                            lines[j].strip()
                            for j in range(i + 1, min(i + 4, len(lines)))
                            if lines[j].strip() and not lines[j].strip().startswith("#")
                        ]
                        if subsequent:
                            extra_docs_goal = " ".join(subsequent[:2])
                            extra_docs_source = p.relative_to(repo_root).as_posix()
                            break
                if extra_docs_goal:
                    break
        except Exception:
            pass
        if extra_docs_goal:
            break

    # Synthesize project goal and source
    final_goal = ""
    source_label = ""

    # Priority 1: Handoff / Product document
    if handoff.get("found"):
        title = handoff.get("title", "")
        summary = handoff.get("summary", "")
        uncompleted = handoff.get("uncompleted_tasks", [])
        next_items = handoff.get("next_steps_items", [])
        doc_type_label = (
            "Product Spec"
            if handoff.get("doc_type") == "product"
            else ("Walkthrough" if handoff.get("doc_type") == "walkthrough" else "Handoff")
        )
        source_label = f"{doc_type_label} ({handoff['rel_path']})"

        clean_sum = re.sub(r"<!--.*?-->", "", summary).strip()
        active_task = uncompleted[0] if uncompleted else (next_items[0] if next_items else "")
        if active_task:
            active_task = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", active_task).strip()

        if clean_sum and len(clean_sum) > 15:
            if active_task:
                final_goal = f"{clean_sum} - Active milestone: {active_task}"
            elif recent_focus:
                final_goal = f"{clean_sum} (Recent focus: {recent_focus})"
            else:
                final_goal = clean_sum
        elif active_task:
            final_goal = f"{title} - Next: {active_task}"
        elif title:
            final_goal = title

    # Priority 2: Extra documents with explicit goal section
    if not final_goal and extra_docs_goal:
        clean_extra = re.sub(r"<!--.*?-->", "", extra_docs_goal).strip()
        if len(clean_extra) > 15:
            final_goal = clean_extra
            source_label = extra_docs_source

    # Priority 3: README.md
    if not final_goal and readme.get("found"):
        tagline = readme.get("tagline") or readme.get("overview")
        title_str = readme.get("title") or repo_root.name
        roadmap_items = readme.get("roadmap_items", [])
        roadmap_item = roadmap_items[0] if roadmap_items else None
        if tagline:
            if title_str.lower() in tagline.lower()[: len(title_str) + 10]:
                base_desc = tagline
            else:
                base_desc = f"{title_str} - {tagline}"

            if roadmap_item:
                final_goal = f"{base_desc} (Active roadmap: {roadmap_item})"
            elif recent_focus:
                final_goal = f"{base_desc} (Recent focus: {recent_focus})"
            else:
                final_goal = base_desc
            source_label = "README.md"
            if recent_focus:
                source_label += " + Git History"

    # Priority 4: Package manifest
    if not final_goal and manifest.get("description"):
        manifest_name = manifest.get("name") or repo_root.name
        manifest_desc = manifest["description"]
        if recent_focus:
            final_goal = f"{manifest_name}: {manifest_desc} (Recent focus: {recent_focus})"
            source_label = f"{manifest.get('manifest_type') or 'package'}.json + Git History"
        else:
            final_goal = f"{manifest_name}: {manifest_desc}"
            source_label = f"{manifest.get('manifest_type') or 'package'}.json"

    # Priority 5: Recent commits
    if not final_goal and recent_focus:
        final_goal = f"Develop {repo_root.name} - Recent focus: {recent_focus}"
        source_label = "Git Commit History"

    # Fallback
    if not final_goal:
        final_goal = f"Develop and maintain {repo_root.name}"
        source_label = "Repository Structure"

    # Ensure single line, clean spacing, no emojis
    final_goal = " ".join(final_goal.split())
    final_goal = re.sub(r"[\U00010000-\U0010ffff]", "", final_goal).strip()

    goal_data = {
        "goal": final_goal,
        "source": source_label,
        "updatedAt": now_iso(),
    }

    # Save to goal.json and synchronize proposals.json
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(ns_dir / "goal.json", goal_data)
    _sync_goal_to_proposals(ns_dir, goal_data)

    return goal_data


def synthesize_next_steps(repo_root: Path, force: bool = False) -> Dict[str, Any]:
    """
    Synthesize up to 4 structured next-step implementation plans adhering to
    the official Antigravity /plan standard.

    Uses the 4-Pillar Project Intelligence Pipeline:
    1. Handoff & Specification Ingestion (Primary Ground Truth)
    2. Manifests & Full Readme Analysis
    3. Deep Codebase Tree, AST/Symbol, and Git Velocity Traversal
    4. All-Chats & Transcript Synthesizer

    Dynamically scores and selects the top 4 most impactful categories from:
    feature, architecture, robustness, performance, testing, security, ux, api.
    """
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    proposals_file = ns_dir / "proposals.json"

    youngest, _ = get_youngest_commit(repo_root, limit=5)
    if not youngest:
        return {"ok": False, "error": "No commits found in repository."}

    head_sha = youngest["sha"]
    short_sha = youngest["short_sha"]
    subject = youngest["subject"]

    # Check cache if not forcing refresh
    if not force and proposals_file.exists():
        try:
            cached = json.loads(proposals_file.read_text(encoding="utf-8"))
            if cached.get("commitSha") == head_sha and cached.get("proposals"):
                return {
                    "ok": True,
                    "repo": str(repo_root),
                    "commitSha": head_sha,
                    "shortSha": short_sha,
                    "goal": load_goal(repo_root),
                    "proposals": cached["proposals"],
                    "conversationsCount": len(get_project_conversations(repo_root)),
                    "cached": True,
                }
        except Exception:
            pass

    # -------------------------------------------------------------------------
    # Ingest 4 Pillars of Intelligence
    # -------------------------------------------------------------------------
    handoff = discover_project_handoff_and_specs(repo_root)
    manifest = discover_project_manifests(repo_root)
    readme = parse_full_readme(repo_root)
    codebase = deep_analyze_codebase(repo_root, head_sha=head_sha)
    convs = get_project_conversations(repo_root)
    chat_intel = deep_analyze_conversations(repo_root, convs)
    goal_data = load_goal(repo_root)
    goal_text = goal_data.get("goal") or f"Develop and maintain {repo_root.name}"

    def sanitize_target_files(files: List[str]) -> List[str]:
        existing = [
            f for f in files
            if not SENSITIVE_FILE_RE.search(f) and not LOCK_AND_DOC_RE.search(f) and (repo_root / f).is_file()
        ]
        if existing:
            return existing
        for pool in (codebase["entry_points"], codebase["logic_files"], codebase["ui_files"], codebase["all_source_files"]):
            pool_existing = [
                f for f in pool
                if not SENSITIVE_FILE_RE.search(f) and not LOCK_AND_DOC_RE.search(f) and (repo_root / f).is_file()
            ]
            if pool_existing:
                return pool_existing[:3]
        fallback_existing = [f for f in files if not SENSITIVE_FILE_RE.search(f) and (repo_root / f).is_file()]
        return fallback_existing[:3]

    # Determine core affected files from recent changes or key entry points (skip lockfiles/docs/secrets)
    recent_changed_paths = [
        f["path"] for f in codebase["changed_files_head"]
        if not SENSITIVE_FILE_RE.search(f["path"]) and not LOCK_AND_DOC_RE.search(f["path"]) and (repo_root / f["path"]).is_file()
    ]
    if not recent_changed_paths:
        recent_changed_paths = [
            f["path"] for f in codebase["dirty_files"]
            if not SENSITIVE_FILE_RE.search(f["path"]) and not LOCK_AND_DOC_RE.search(f["path"]) and (repo_root / f["path"]).is_file()
        ]
    if not recent_changed_paths:
        recent_changed_paths = sanitize_target_files(
            codebase["entry_points"][:3] or codebase["logic_files"][:3] or codebase["ui_files"][:3] or codebase["all_source_files"][:3]
        )

    latest_user_directive = chat_intel.get("latest_directive", "")
    pending_tasks = handoff.get("uncompleted_tasks", []) or handoff.get("next_steps_items", []) or chat_intel.get("pending_tasks", []) or readme.get("roadmap_items", [])

    # Compute intelligent test verification command
    if codebase["has_tests"] and manifest.get("test_command"):
        test_cmd = manifest["test_command"]
    elif codebase["has_tests"] and "Python" in codebase["languages"]:
        test_cmd = "pytest"
    elif codebase["has_tests"]:
        test_cmd = manifest.get("test_command") or "npm test"
    elif manifest.get("test_command"):
        test_cmd = manifest["test_command"]
    elif manifest.get("build_command"):
        test_cmd = manifest["build_command"]
    elif "Python" in codebase["languages"] and ("JavaScript" in codebase["languages"] or "TypeScript" in codebase["languages"]):
        if (repo_root / "scripts" / "watchdog_ctl.py").exists() and (repo_root / "sidecars" / "panel" / "main.mjs").exists():
            test_cmd = "python3 -m py_compile scripts/watchdog_ctl.py && node -c sidecars/panel/main.mjs && node --check sidecars/panel/app.js"
        else:
            py_entry = codebase["entry_points"][0] if codebase["entry_points"] else (codebase["logic_files"][0] if codebase["logic_files"] else "")
            js_entry = codebase["entry_points"][1] if len(codebase["entry_points"]) > 1 else (codebase["all_source_files"][0] if codebase["all_source_files"] else "")
            parts = []
            if py_entry:
                parts.append(f"python3 -m py_compile {py_entry}")
            if js_entry:
                parts.append(f"node --check {js_entry}")
            test_cmd = " && ".join(parts) if parts else "git status"
    elif "Python" in codebase["languages"]:
        main_py = codebase["entry_points"][0] if codebase["entry_points"] else (codebase["logic_files"][0] if codebase["logic_files"] else "")
        test_cmd = f"python3 -m py_compile {main_py}" if main_py else "pytest"
    elif "JavaScript" in codebase["languages"] or "TypeScript" in codebase["languages"]:
        main_js = codebase["entry_points"][0] if codebase["entry_points"] else (codebase["all_source_files"][0] if codebase["all_source_files"] else "")
        test_cmd = f"node --check {main_js}" if main_js else (manifest.get("test_command") or "git status")
    else:
        test_cmd = manifest.get("test_command") or "git status"

    def infer_badge_and_category(text: str) -> Tuple[str, str]:
        t = text.lower()
        if any(k in t for k in ("ui", "button", "modal", "view", "dialog", "layout", "visual", "style", "css", "theme")):
            return "UI", "ui"
        if any(k in t for k in ("cli", "command", "flag", "terminal", "arg")):
            return "CLI", "cli"
        if any(k in t for k in ("api", "endpoint", "route", "handler", "payload")):
            return "API", "api"
        if any(k in t for k in ("test", "coverage", "assert", "mock", "fixture", "e2e")):
            return "Testing", "testing"
        if any(k in t for k in ("perf", "fast", "cache", "memory", "speed", "latency", "paginate")):
            return "Performance", "performance"
        if any(k in t for k in ("prune", "clean", "purge", "storage", "disk", "worktree", "stale")):
            return "Tooling", "tooling"
        if any(k in t for k in ("refactor", "decouple", "module", "extract", "modular")):
            return "Refactor", "refactor"
        if any(k in t for k in ("security", "auth", "permission", "sanitize", "token")):
            return "Security", "security"
        if any(k in t for k in ("export", "copy", "clipboard", "share", "history", "workflow", "sync")):
            return "Workflow", "workflow"
        if any(k in t for k in ("fix", "boundary", "guard", "error", "safe", "null")):
            return "Robustness", "robustness"
        return "Feature", "feature"

    # -------------------------------------------------------------------------
    # Content-Driven Proposal Formulation (No Rigid 4-Archetype Straightjacket)
    # -------------------------------------------------------------------------
    proposals_meta: List[Dict[str, Any]] = []
    used_slugs = set()

    # 1. First populate from real uncompleted tasks, spec items, or directives
    task_candidates: List[str] = []
    for item in pending_tasks:
        cleaned = item.strip().strip("-*# ")
        if cleaned and len(cleaned) > 5 and cleaned not in task_candidates:
            task_candidates.append(cleaned)

    for task_text in task_candidates:
        if len(proposals_meta) >= 4:
            break
        badge, category = infer_badge_and_category(task_text)
        slug_raw = re.sub(r"[^a-z0-9]+", "-", task_text.lower()).strip("-")[:25] or category
        if slug_raw in used_slugs:
            slug_raw = f"{slug_raw}-{len(proposals_meta)+1}"
        used_slugs.add(slug_raw)

        clean_title = task_text
        if len(clean_title) > 80:
            clean_title = clean_title[:80].rsplit(" ", 1)[0]

        target_files = sanitize_target_files(recent_changed_paths[:3] or codebase["logic_files"][:3])

        proposals_meta.append({
            "category": category,
            "badge": badge,
            "difficulty": "Medium" if len(task_text) > 40 else "Low",
            "estimatedTime": "25m" if len(task_text) > 40 else "15m",
            "title": clean_title,
            "subtitle": f"Derived from {handoff.get('rel_path') or 'project roadmap'}: {clean_title}",
            "summary": f"Advance project deliverable: '{clean_title}'. Builds upon recent commit {short_sha} ({subject}) to expand {repo_root.name} capabilities.",
            "goals": [
                f"Implement core logic for '{clean_title}'",
                f"Integrate changes with existing modules in {', '.join(target_files[:2])}",
                f"Verify behavior using '{test_cmd}'",
            ],
            "affectedFiles": target_files,
            "slug": slug_raw,
        })

    # 2. If fewer than 4, dynamically select high-impact technical increments
    additional_candidates = []

    # UI enhancement
    if codebase["ui_files"] and not any(p["category"] == "ui" for p in proposals_meta):
        target_files = sanitize_target_files(codebase["ui_files"][:3] or recent_changed_paths[:3])
        additional_candidates.append({
            "category": "ui",
            "badge": "UI",
            "difficulty": "Medium",
            "estimatedTime": "20m",
            "title": "Refine Interface Polish, Loading States & Micro-Interactions",
            "subtitle": "Enhance visual hierarchy, button states, and layout responsiveness",
            "summary": f"Polish user-facing components in {', '.join(target_files[:2])}, adding smooth feedback states, loading spinners, and strict design token alignment.",
            "goals": [
                "Implement responsive loading indicators, toasts, and clear empty states",
                "Unify button heights, spacing, and icon alignment across card components",
                "Ensure accessible typography, keyboard navigation, and theme consistency",
            ],
            "affectedFiles": target_files,
            "slug": "ui-polish-interactions",
        })

    # Workflow / Tooling
    if not any(p["category"] == "workflow" for p in proposals_meta):
        target_files = sanitize_target_files(recent_changed_paths[:3] or codebase["logic_files"][:3])
        additional_candidates.append({
            "category": "workflow",
            "badge": "Workflow",
            "difficulty": "Low",
            "estimatedTime": "15m",
            "title": "One-Click Clipboard Export & Navigation Shortcuts",
            "subtitle": "Add instant report export, clipboard shortcuts, and deep file navigation",
            "summary": f"Enhance developer productivity in {repo_root.name} by providing instant clipboard export for audit reports and direct file link navigation.",
            "goals": [
                "Add 1-click clipboard export with toast confirmation",
                "Enable keyboard escape dismissal and focus management",
                "Provide direct file linking to disk artifacts",
            ],
            "affectedFiles": target_files,
            "slug": "workflow-export-shortcuts",
        })

    # CLI / API ergonomics
    if codebase["entry_points"] and not any(p["category"] in ("cli", "api") for p in proposals_meta):
        target_files = sanitize_target_files(codebase["entry_points"][:2] or recent_changed_paths[:2])
        is_cli = "Python" in codebase["languages"] or "scripts" in manifest
        additional_candidates.append({
            "category": "cli" if is_cli else "api",
            "badge": "CLI" if is_cli else "API",
            "difficulty": "Low",
            "estimatedTime": "15m",
            "title": "Enhance CLI Diagnostics, Telemetry & Verbose Output" if is_cli else "Enhance API Ergonomics, Schema Contracts & Documentation",
            "subtitle": "Streamline developer interfaces, help messages, and JSON payloads",
            "summary": f"Refine the developer-facing interface in {', '.join(target_files[:2])}, adding comprehensive flag validation, self-documenting help, and structured JSON output.",
            "goals": [
                "Provide clear CLI help text and option flags for all subcommands",
                "Standardize JSON response payloads with consistent error reporting",
                "Update documentation and inline docstrings to match current signatures",
            ],
            "affectedFiles": target_files,
            "slug": "cli-diagnostics-ergonomics" if is_cli else "api-schema-ergonomics",
        })

    # Performance / Latency
    if not any(p["category"] == "performance" for p in proposals_meta):
        target_files = sanitize_target_files(recent_changed_paths[:3] or codebase["logic_files"][:3])
        additional_candidates.append({
            "category": "performance",
            "badge": "Performance",
            "difficulty": "Medium",
            "estimatedTime": "25m",
            "title": "Optimize Execution Latency, Memory & Caching",
            "subtitle": "Streamline I/O throughput, pagination, and data structures",
            "summary": f"Enhance runtime efficiency and responsiveness in {', '.join(target_files[:2])} through lazy evaluation, optimized caching, and reduced disk/network round-trips.",
            "goals": [
                "Implement localized in-memory caching for repetitive file/command reads",
                "Paginate heavy query datasets and eliminate redundant synchronous calls",
                "Profile and minimize CPU/memory overhead during background operations",
            ],
            "affectedFiles": target_files,
            "slug": "performance-latency-caching",
        })

    # Code hardening / TODOs
    if codebase["todos"] and not any(p["category"] in ("refactor", "robustness") for p in proposals_meta):
        todo_file = codebase["todos"][0]["file"]
        todo_line = codebase["todos"][0]["line"]
        target_files = sanitize_target_files([t["file"] for t in codebase["todos"][:2]])
        additional_candidates.append({
            "category": "refactor",
            "badge": "Refactor",
            "difficulty": "Low",
            "estimatedTime": "20m",
            "title": f"Resolve Pending Code Marker ({todo_file}:{todo_line})",
            "subtitle": f"Clean up active TODO/FIXME markers in {todo_file} and add defensive null safety",
            "summary": f"Strengthen newly updated code paths in {', '.join(target_files[:2])} with explicit parameter guards, try/catch recovery, and boundary validation.",
            "goals": [
                f"Address active TODO marker in {todo_file}:{todo_line}",
                "Add defensive validation for empty/malformed inputs and subprocess execution",
                "Ensure graceful fallback states instead of unhandled exceptions or crashes",
            ],
            "affectedFiles": target_files,
            "slug": "resolve-code-markers",
        })

    # Testing / DX
    if not any(p["category"] == "testing" for p in proposals_meta):
        target_files = sanitize_target_files(codebase["test_files"][:2] or recent_changed_paths[:2])
        additional_candidates.append({
            "category": "testing",
            "badge": "Testing",
            "difficulty": "Medium",
            "estimatedTime": "20m",
            "title": f"Automated Regression Test Suite ({manifest.get('manifest_type') or 'CLI'})",
            "subtitle": f"Implement comprehensive unit & integration tests using '{test_cmd}'",
            "summary": f"Establish automated test fixtures and regression checks covering recent changes ({short_sha}) to ensure stability on future commits.",
            "goals": [
                f"Write regression test cases verifying core behaviors introduced in {short_sha}",
                "Establish deterministic mock fixtures for external subprocesses and file I/O",
                f"Provide single-command verification via '{test_cmd}'",
            ],
            "affectedFiles": target_files,
            "slug": "automated-testing-suite",
        })

    # Security / Input Validation
    if not any(p["category"] == "security" for p in proposals_meta):
        target_files = sanitize_target_files(recent_changed_paths[:3] or codebase["logic_files"][:3])
        additional_candidates.append({
            "category": "security",
            "badge": "Security",
            "difficulty": "Low",
            "estimatedTime": "20m",
            "title": "Strengthen Input Validation & Boundary Guards",
            "subtitle": "Harden path, parameter, and subprocess boundary checks",
            "summary": f"Audit external entry points and I/O helpers in {', '.join(target_files[:2]) or repo_root.name} to enforce explicit type, path, and error-handling guards.",
            "goals": [
                "Validate external inputs and reject malformed or out-of-bounds paths early",
                "Ensure subprocess calls avoid shell interpolation and propagate structured errors",
                f"Verify boundary cases with '{test_cmd}'",
            ],
            "affectedFiles": target_files,
            "slug": "input-validation-guards",
        })

    # Architecture / Error Boundaries
    if not any(p["category"] == "robustness" for p in proposals_meta):
        target_files = sanitize_target_files(codebase["logic_files"][:3] or recent_changed_paths[:3])
        additional_candidates.append({
            "category": "robustness",
            "badge": "Architecture",
            "difficulty": "Medium",
            "estimatedTime": "25m",
            "title": "Decouple Core Modules & Error Recovery Paths",
            "subtitle": "Isolate side-effect boundaries and improve failure resilience",
            "summary": f"Refactor shared helpers in {', '.join(target_files[:2]) or repo_root.name} for cleaner separation of concerns, predictable state recovery, and concise unit testability.",
            "goals": [
                "Extract pure state-transition helpers from I/O and subprocess orchestration",
                "Add graceful fallback handling for transient file or network errors",
                f"Validate stability with '{test_cmd}'",
            ],
            "affectedFiles": target_files,
            "slug": "modular-error-recovery",
        })

    def _mermaid_safe(val: str) -> str:
        return re.sub(r"[\[\]\n\r]+", " ", str(val or "")).replace('"', "'").strip()

    # Fill remaining proposals up to 4
    for candidate in additional_candidates:
        if len(proposals_meta) >= 4:
            break
        if candidate["slug"] not in used_slugs:
            proposals_meta.append(candidate)
            used_slugs.add(candidate["slug"])

    proposals_meta = proposals_meta[:4]

    proposals: List[Dict[str, Any]] = []

    for i, meta in enumerate(proposals_meta, 1):
        plan_id = f"prop-{i}-{meta['slug']}"
        plan_filename = f"plan-{i}-{meta['slug']}.md"
        plan_file = ns_dir / plan_filename

        file_links_md = "\n".join([f"- [{f}](file://{str((repo_root / f).resolve())}): Core modifications" for f in meta["affectedFiles"]])
        goals_md = "\n".join([f"- [ ] {g}" for g in meta["goals"]])
        m_title = _mermaid_safe(meta["title"])
        m_files = _mermaid_safe(", ".join(meta["affectedFiles"][:2]) or "Target Files")
        m_cmd = _mermaid_safe(test_cmd)

        plan_content = f"""# Implementation Plan: {meta['title']}

{meta['summary']}

---

## User Review Required

> [!IMPORTANT]
> **Context & Evidence**:
> - **Project Goal:** {goal_text}
> - **Goal Source:** {goal_data.get('source', 'Discovered')}
> - **Current State:** Commit [`{short_sha}`](file://{str(repo_root)}) - {subject}
> - **Category:** {meta['badge']} ({meta['difficulty']} Difficulty, ~{meta['estimatedTime']})
> - **Directive / Handoff Context:** {handoff.get('title') or latest_user_directive or 'Sequential project roadmap'}

```mermaid
flowchart TD
    Current["Current State: {_mermaid_safe(short_sha)}"] --> Plan["{m_title}"]
    Plan --> Changes["Implement Changes in {m_files}"]
    Changes --> Verify["Automated Verification ({m_cmd})"]
    Verify --> Complete["Verified & Completed"]
```

---

## Proposed Changes

### Key Deliverables
{goals_md}

### Affected Files
{file_links_md}

```markdown
<!-- Proposed Implementation Guidelines -->
- Adhere strictly to existing architectural conventions and design tokens.
- Maintain documentation integrity and preserve untouched comments.
- Test edge cases thoroughly before committing.
```

---

## Verification Plan

### Automated Tests
- Run test command: `{test_cmd}`
- Ensure zero linting or type errors across modified files.

### Manual Verification
- Verify functionality directly in the application or CLI.
- Confirm graceful handling when inputs are invalid or missing.
"""
        plan_file.write_text(plan_content, encoding="utf-8")

        proposal_entry = {
            "id": plan_id,
            "category": meta["category"],
            "badge": meta["badge"],
            "difficulty": meta["difficulty"],
            "estimatedTime": meta["estimatedTime"],
            "title": meta["title"],
            "subtitle": meta["subtitle"],
            "summary": meta["summary"],
            "goals": meta["goals"],
            "affectedFiles": meta["affectedFiles"],
            "planFile": f".antigravity/{NEXT_STEPS_DIR_NAME}/{plan_filename}",
            "planPath": str(plan_file),
            "commitContext": {
                "sha": head_sha,
                "shortSha": short_sha,
                "subject": subject,
            },
        }
        proposals.append(proposal_entry)

    cache_data = {
        "repo": str(repo_root),
        "commitSha": head_sha,
        "shortSha": short_sha,
        "goal": goal_data,
        "generatedAt": now_iso(),
        "proposals": proposals,
        "intelligence": {
            "handoff": handoff.get("rel_path") or None,
            "manifest": manifest.get("manifest_type") or None,
            "techStack": manifest.get("tech_stack", []),
            "conversationsAnalyzed": len(convs),
            "todosCount": len(codebase["todos"]),
        },
    }
    atomic_write_json(proposals_file, cache_data)

    exec_data = load_execution_state(repo_root)
    executions = exec_data.get("executions", {})

    return {
        "ok": True,
        "repo": str(repo_root),
        "commitSha": head_sha,
        "shortSha": short_sha,
        "goal": goal_data,
        "proposals": proposals,
        "executions": executions,
        "conversationsCount": len(convs),
        "intelligence": cache_data["intelligence"],
    }

def extract_conversation_id(data: Any) -> Optional[str]:
    """
    Robustly extract conversationId from various response structures returned by agentapi or sidecar:
    - {"conversationId": "..."}
    - {"response": {"conversationId": "..."}}
    - {"response": {"newConversation": {"conversationId": "..."}}}
    Safe against null values (e.g. {"response": None}).
    """
    if not isinstance(data, dict):
        return None
    if data.get("conversationId"):
        return str(data["conversationId"])
    resp = data.get("response")
    if isinstance(resp, dict):
        if resp.get("conversationId"):
            return str(resp["conversationId"])
        new_conv = resp.get("newConversation")
        if isinstance(new_conv, dict) and new_conv.get("conversationId"):
            return str(new_conv["conversationId"])
    return None


def is_plan_id_match(id_a: str, id_b: str) -> bool:
    """Check if two plan identifiers match, accounting for '#' prefix, 'prop-' prefix, or numeric index."""
    a = str(id_a or "").strip().lstrip("#")
    b = str(id_b or "").strip().lstrip("#")
    if not a or not b:
        return False
    if a == b:
        return True
    if a == f"prop-{b}" or b == f"prop-{a}":
        return True
    if a.startswith(f"prop-{b}-") or b.startswith(f"prop-{a}-"):
        return True
    if a.startswith(f"{b}-") or b.startswith(f"{a}-"):
        return True
    return False


def is_conversation_active(conv_id: str, max_age_seconds: int = 900) -> bool:
    """
    Check if an Antigravity subagent conversation is actively running.
    Inspects transcript log in ~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
    """
    if not conv_id:
        return False
    if conv_id == "foreground-agent":
        return True

    conv_dir = _resolve_brain_conv_dir(conv_id)
    if conv_dir is None:
        return False
    t_file = conv_dir / ".system_generated" / "logs" / "transcript.jsonl"
    if not t_file.exists():
        if conv_dir.exists():
            try:
                if (datetime.datetime.now().timestamp() - conv_dir.stat().st_mtime) < 60:
                    return True
            except Exception:
                return False
        return False

    try:
        mtime = t_file.stat().st_mtime
        age = datetime.datetime.now().timestamp() - mtime
        if age > max_age_seconds:
            return False

        last_step = read_last_transcript_step(t_file)

        if not last_step:
            return True

        status = last_step.get("status")
        step_type = last_step.get("type")

        # Explicit cancellation
        if status in ("CANCELLED", "CANCELED"):
            return False

        # Tool execution steps (GENERIC) and user input:
        # If a tool (e.g. bash test command, lint, curl) exited with an error, Antigravity sets
        # status="ERROR" on the GENERIC step. The agent receives this output and continues its
        # review in the next turn. This is NOT a conversation failure or agent crash!
        if step_type in ("USER_INPUT", "GENERIC"):
            return True

        # System error or crash in planner
        if status == "ERROR":
            return False

        if step_type == "PLANNER_RESPONSE":
            tool_calls = last_step.get("tool_calls")
            if tool_calls and isinstance(tool_calls, list) and len(tool_calls) > 0:
                return True
            # No tool calls: if recent, the agent may be thinking, communicating, or between steps.
            # Only consider it inactive if it has settled with no tool calls and no activity for > 600s.
            if age > min(max_age_seconds, 600):
                return False
            return True

        return True
    except OSError:
        return False
    except Exception:
        return False


def complete_synthesis(repo_root: Path) -> Dict[str, Any]:
    """
    Mark on-demand agent next-steps synthesis complete.
    """
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    state_file = ns_dir / "synthesis_state.json"
    state_data: Dict[str, Any] = {}
    if state_file.exists():
        try:
            state_data = json.loads(state_file.read_text(encoding="utf-8"))
        except Exception:
            state_data = {}
    conv_id = state_data.get("conversationId")
    state_data["status"] = "ready"
    state_data["completedAt"] = now_iso()
    atomic_write_json(state_file, state_data)

    if conv_id:
        remove_active_conversation(conv_id)

    return {"ok": True, "status": "ready"}


def cancel_synthesis(repo_root: Path) -> Dict[str, Any]:
    """
    Cancel / stop on-demand next-steps synthesis and synchronize with the respective chat.
    """
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    state_file = ns_dir / "synthesis_state.json"
    proposals_file = ns_dir / "proposals.json"

    conv_id = None
    s_data: Dict[str, Any] = {}
    if state_file.exists():
        try:
            s_data = json.loads(state_file.read_text(encoding="utf-8"))
            conv_id = s_data.get("conversationId")
        except Exception:
            s_data = {}

    s_data["status"] = "cancelled"
    s_data["cancelledAt"] = now_iso()
    s_data["reason"] = "user_cancelled"
    atomic_write_json(state_file, s_data)

    notified_chat = False
    if conv_id:
        remove_active_conversation(conv_id)
        if conv_id != "foreground-agent":
            msg = "[CANCEL-SYNTHESIS] Next steps refresh was cancelled by user. Stop synthesis immediately."
            proc = invoke_agentapi(["send-message", conv_id, msg], cwd=repo_root, timeout=8)
            if proc is not None and proc.returncode == 0:
                notified_chat = True

    proposals = []
    goal_data = load_goal(repo_root)
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            proposals = p_data.get("proposals", [])
            if p_data.get("goal"):
                goal_data = p_data["goal"]
        except Exception:
            pass

    return {
        "ok": True,
        "status": "cancelled",
        "synthesizing": False,
        "conversationId": conv_id,
        "notifiedChat": notified_chat,
        "proposals": proposals,
        "goal": goal_data,
    }


def _normalize_proposals_list(raw_proposals: Any, repo_root: Path) -> List[Dict[str, Any]]:
    """Validate and normalize Next Steps proposal objects loaded from disk."""
    if not isinstance(raw_proposals, list):
        return []
    normalized: List[Dict[str, Any]] = []
    for idx, item in enumerate(raw_proposals, 1):
        if not isinstance(item, dict):
            continue
        title = re.sub(r"[\U00010000-\U0010ffff]", "", str(item.get("title") or "")).strip()
        if not title:
            continue
        pid = str(item.get("id") or f"prop-{idx}").strip()
        entry = dict(item)
        entry["id"] = pid
        entry["title"] = title
        entry["badge"] = re.sub(r"[\U00010000-\U0010ffff]", "", str(item.get("badge") or item.get("category") or "Feature")).strip() or "Feature"
        entry["difficulty"] = str(item.get("difficulty") or "Medium").strip() or "Medium"
        raw_goals = item.get("goals") if isinstance(item.get("goals"), list) else []
        entry["goals"] = [re.sub(r"[\U00010000-\U0010ffff]", "", str(g)).strip() for g in raw_goals if str(g).strip()]
        raw_files = item.get("affectedFiles") if isinstance(item.get("affectedFiles"), list) else []
        entry["affectedFiles"] = [str(f).strip() for f in raw_files if str(f).strip() and not SENSITIVE_FILE_RE.search(str(f))]
        normalized.append(entry)
        if len(normalized) >= 4:
            break
    return normalized


def check_synthesis_status(repo_root: Path) -> Dict[str, Any]:
    """
    Check if a background synthesizer agent is currently running or completed.
    """
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    state_file = ns_dir / "synthesis_state.json"
    proposals_file = ns_dir / "proposals.json"

    is_synthesizing = False
    status_val = "ready"
    s_data: Dict[str, Any] = {}
    proposals_parse_error = ""
    if state_file.exists():
        try:
            s_data = json.loads(state_file.read_text(encoding="utf-8"))
            status_val = s_data.get("status", "ready")
            conv_id = s_data.get("conversationId")

            if status_val == "synthesizing":
                started_str = s_data.get("startedAt", "")
                started_ts = 0.0
                if started_str:
                    try:
                        started_ts = datetime.datetime.fromisoformat(started_str).timestamp()
                    except Exception:
                        pass

                # 1. Check if proposals.json has been written with fresh valid proposals
                proposals_fresh = False
                if proposals_file.exists():
                    try:
                        p_mtime = proposals_file.stat().st_mtime
                        baseline_mtime = s_data.get("baselineProposalsMtime")
                        is_newer = (
                            p_mtime > float(baseline_mtime)
                            if isinstance(baseline_mtime, (int, float))
                            else (started_ts == 0.0 or p_mtime >= started_ts)
                        )
                        if is_newer:
                            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
                            p_list = _normalize_proposals_list(p_data.get("proposals", []), repo_root)
                            if len(p_list) > 0:
                                proposals_fresh = True
                    except Exception as p_exc:
                        proposals_parse_error = str(p_exc)

                if proposals_fresh:
                    complete_synthesis(repo_root)
                    status_val = "ready"
                    is_synthesizing = False
                else:
                    now_ts = datetime.datetime.now(datetime.timezone.utc).timestamp()
                    elapsed = (now_ts - started_ts) if started_ts > 0 else 0

                    if elapsed > 900:  # 15-minute safety timeout
                        s_data["status"] = "failed"
                        s_data["error"] = "Synthesis timed out after 15 minutes."
                        atomic_write_json(state_file, s_data)
                        status_val = "failed"
                        is_synthesizing = False
                    elif conv_id:
                        if is_conversation_active(conv_id, max_age_seconds=900):
                            is_synthesizing = True
                            status_val = "synthesizing"
                        else:
                            if elapsed < 15:
                                is_synthesizing = True
                                status_val = "synthesizing"
                            else:
                                s_data["status"] = "failed"
                                s_data["error"] = (
                                    "Synthesizer produced malformed proposals.json."
                                    if proposals_parse_error
                                    else "Synthesis agent terminated without generating proposals."
                                )
                                atomic_write_json(state_file, s_data)
                                status_val = "failed"
                                is_synthesizing = False
                    else:
                        if elapsed > 60:
                            s_data["status"] = "failed"
                            s_data["error"] = (
                                "Synthesizer produced malformed proposals.json."
                                if proposals_parse_error
                                else "Synthesis process did not record a conversation ID."
                            )
                            try:
                                atomic_write_json(state_file, s_data)
                            except Exception:
                                pass
                            status_val = "failed"
                            is_synthesizing = False
                        else:
                            is_synthesizing = True
            elif status_val in ("cancelled", "failed", "idle"):
                is_synthesizing = False
        except Exception as exc:
            is_synthesizing = False
            status_val = "failed"
            s_data["status"] = "failed"
            s_data["error"] = str(exc)

    proposals = []
    conversations_count = 0
    goal_data = load_goal(repo_root)
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            proposals = _normalize_proposals_list(p_data.get("proposals", []), repo_root)
            if p_data.get("goal"):
                goal_data = p_data["goal"]
            conversations_count = int((p_data.get("intelligence") or {}).get("conversationsAnalyzed", 0))
        except Exception:
            pass

    return {
        "ok": True,
        "synthesizing": is_synthesizing,
        "status": status_val,
        "conversationId": s_data.get("conversationId"),
        "error": s_data.get("error"),
        "proposals": proposals,
        "goal": goal_data,
        "conversationsCount": conversations_count,
    }


def dispatch_synthesis_agent(repo_root: Path) -> Dict[str, Any]:
    """
    Dispatch an on-demand Antigravity background agent via AgentAPI to synthesize
    4 small, focused, useful feature additions and improvements conforming to the /plan standard.
    """
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    state_file = ns_dir / "synthesis_state.json"

    with StateLock():
        current_synth = check_synthesis_status(repo_root)
        if current_synth.get("synthesizing"):
            existing_state: Dict[str, Any] = {}
            try:
                if state_file.exists():
                    existing_state = json.loads(state_file.read_text(encoding="utf-8"))
            except Exception:
                pass
            return {
                "ok": True,
                "status": "synthesizing",
                "alreadyRunning": True,
                "dispatched": True,
                "conversationId": current_synth.get("conversationId"),
                "startedAt": existing_state.get("startedAt", ""),
            }

    youngest, recent = get_youngest_commit(repo_root, limit=15)
    if not youngest:
        return {"ok": False, "error": "No commits found in repository."}

    head_sha = youngest["sha"]
    short_sha = youngest["short_sha"]
    subject = youngest["subject"]

    handoff = discover_project_handoff_and_specs(repo_root)
    manifest = discover_project_manifests(repo_root)
    codebase = deep_analyze_codebase(repo_root, head_sha=head_sha)
    convs = get_project_conversations(repo_root)
    chat_intel = deep_analyze_conversations(repo_root, convs)
    goal_data = load_goal(repo_root)
    goal_text = goal_data.get("goal") or f"Develop and maintain {repo_root.name}"

    # Mark state as synthesizing under lock so concurrent callers serialize cleanly
    with StateLock():
        recheck = check_synthesis_status(repo_root)
        if recheck.get("synthesizing"):
            return {
                "ok": True,
                "status": "synthesizing",
                "alreadyRunning": True,
                "dispatched": True,
                "conversationId": recheck.get("conversationId"),
            }
        proposals_file = ns_dir / "proposals.json"
        baseline_mtime = proposals_file.stat().st_mtime if proposals_file.exists() else 0.0
        state_data = {
            "status": "synthesizing",
            "startedAt": now_iso(),
            "baselineProposalsMtime": baseline_mtime,
            "commitSha": head_sha,
            "shortSha": short_sha,
        }
        atomic_write_json(state_file, state_data)

    # Format completed commits (anti-repetition mandate!)
    commits_lines = []
    for c in recent[:15]:
        c_date = c.get("relative_time") or c.get("committed_at") or c.get("date", "")
        commits_lines.append(f"- Commit {c['short_sha']} ({c_date}): {c['subject']}")
    formatted_commits = "\n".join(commits_lines) if commits_lines else f"- {short_sha}: {subject}"

    # Format recent user requests (bounded & redacted)
    requests_lines = []
    for r in chat_intel.get("all_requests", [])[:8]:
        requests_lines.append(f"- User request: {redact_sensitive_text(r)[:280]}")
    formatted_requests = "\n".join(requests_lines) if requests_lines else "None recorded."

    test_cmd = manifest.get("test_command") or ("pytest" if "Python" in codebase["languages"] else ("npm test" if manifest.get("manifest_type") == "npm" else "python3 -m py_compile scripts/watchdog_ctl.py"))
    ctl_script_path = str(Path(__file__).resolve())

    prompt = f"""[NEXT-STEPS-SYNTHESIZER-SESSION]
You are the autonomous Next Steps Architect for this repository: {str(repo_root)}

Your mission is to perform a deep analysis of what was ALREADY BUILT versus what is logically needed next, and formulate exactly 4 small, focused, useful feature additions or improvements.

### CRITICAL RULE: DO NOT RE-PROPOSE COMPLETED WORK
The following commits were ALREADY IMPLEMENTED AND MERGED into this project. Under no circumstances should you propose doing any of these again:
{formatted_commits}

The following requests were already addressed in recent conversations:
{formatted_requests}

### Project Purpose & Vision
- Primary Goal: {goal_text}
- Goal Source: {goal_data.get('source')}
- Specs / Handoff: {handoff['rel_path'] if handoff.get('found') else 'None'}
- Tech Stack: {', '.join(manifest.get('tech_stack', [])) or 'Detected from code'}
- Automated Verification Command: `{test_cmd}`

### Current Codebase Structure
- Key Entry Points: {', '.join(codebase['entry_points'])}
- UI Files: {', '.join(codebase['ui_files'][:6]) or 'None'}
- Core Logic Files: {', '.join(codebase['logic_files'][:6])}
- Active Code Markers: {len(codebase['todos'])} TODO/FIXME markers

### Proposal Quality Guidelines
1. Focus & Practicality: Propose small, focused, useful feature additions or changes that make the product immediately better. Avoid giant vague epics or canned placeholders.
2. NO CANNED OR RIGID CATEGORIES: Absolutely DO NOT force proposals into the cliché "1 milestone, 1 robustness, 1 dx, 1 ux" pattern. Look at the codebase and decide what the product actually needs right now. If it needs 3 new features and 1 performance enhancement, propose that! If it needs 2 workflow tools, 1 API route, and 1 UI addition, propose that! Choose categories freely based entirely on real project requirements.
3. Accurate & Varied Badges: Assign each proposal a clean, natural badge that accurately describes what it is (e.g., Feature, UI, Workflow, Performance, API, Integration, Tooling, Security, Optimization, Refactor, CLI, Analytics). Do NOT default to repeating generic labels like "Milestone" or "Robustness".
4. Specific Titles: Give each proposal a clear, specific, self-explanatory title naming the exact feature, component, or capability being introduced.

### Mandatory Deliverables to Write
Use your file writing tool to create the following files in `{str(repo_root)}`:

1. `{str(repo_root)}/.antigravity/next_steps/proposals.json`:
```json
{{
  "repo": "{str(repo_root)}",
  "commitSha": "{head_sha}",
  "shortSha": "{short_sha}",
  "goal": {json.dumps(goal_data)},
  "generatedAt": "{now_iso()}",
  "proposals": [
    {{
      "id": "prop-1-<slug>",
      "category": "<category>",
      "badge": "<Descriptive Badge>",
      "difficulty": "Low" | "Medium" | "High",
      "estimatedTime": "15m" | "25m" | "35m",
      "title": "<Specific, actionable title>",
      "subtitle": "<Clean 1-sentence subtitle>",
      "summary": "<2-3 sentence grounded summary of why this is valuable now>",
      "goals": ["<checkbox task 1>", "<checkbox task 2>", "<checkbox task 3>"],
      "affectedFiles": ["<real file 1>", "<real file 2>"],
      "planFile": ".antigravity/next_steps/plan-1-<slug>.md",
      "planPath": "{str(repo_root)}/.antigravity/next_steps/plan-1-<slug>.md",
      "commitContext": {{ "sha": "{head_sha}", "shortSha": "{short_sha}", "subject": "{subject}" }}
    }}
  ]
}}
```

2. Exactly 4 implementation plan files:
- `{str(repo_root)}/.antigravity/next_steps/plan-1-<slug>.md`
- `{str(repo_root)}/.antigravity/next_steps/plan-2-<slug>.md`
- `{str(repo_root)}/.antigravity/next_steps/plan-3-<slug>.md`
- `{str(repo_root)}/.antigravity/next_steps/plan-4-<slug>.md`

Each plan file MUST strictly comply with the /plan standard:
- Document Title: `# Implementation Plan: <Title>`
- Context & Evidence summary with commit [`{short_sha}`](file://{str(repo_root)})
- User Review Required alert (`> [!IMPORTANT]`)
- Mermaid flowchart (`flowchart TD`)
- Proposed Changes with clickable `file:///` links and realistic code snippet skeletons
- Verification Plan with exact automated test command (`{test_cmd}`) and manual verification steps
- ZERO EMOJIS in all markdown files!

3. When all 5 files are written, run this completion command:
```bash
python3 "{ctl_script_path}" complete-synthesis --repo "{str(repo_root)}"
```
"""

    host_mode = resolve_host()
    title = f"Next Steps Synthesizer: {repo_root.name} @ {short_sha}"

    dispatched = False
    conv_id = None
    if host_mode in ("antigravity", "auto"):
        proc = invoke_agentapi(["new-conversation", f"--title={title}", prompt], cwd=repo_root, timeout=12)
        if proc is not None and proc.returncode == 0:
            dispatched = True
            try:
                data = json.loads(proc.stdout)
                conv_id = extract_conversation_id(data)
            except Exception:
                pass

    if dispatched and conv_id:
        state_data["conversationId"] = conv_id
        atomic_write_json(state_file, state_data)
        track_active_conversation(conv_id)

    if not dispatched:
        # Fallback to local deterministic synthesis if AgentAPI is not available
        res = synthesize_next_steps(repo_root, force=True)
        complete_synthesis(repo_root)
        return {
            "ok": True,
            "status": "ready",
            "dispatched": False,
            "proposals": res.get("proposals", []),
            "goal": goal_data,
        }

    return {
        "ok": True,
        "status": "synthesizing",
        "dispatched": True,
        "conversationId": conv_id,
        "startedAt": state_data["startedAt"],
    }


def spawn_plan_agent(repo_root: Path, plan_title: str, plan_markdown: str) -> Optional[str]:
    """
    Launch a background Antigravity agent conversation to execute a Next Steps plan.
    """
    prompt = f"""[NEXT-STEPS-SESSION]
You are tasked with executing the following approved implementation plan:

{plan_markdown}

Execute this plan step by step, adhering to the plan specifications, writing necessary tests, and verifying results.
"""
    title = f"Next Step: {plan_title}"
    proc = invoke_agentapi(["new-conversation", f"--title={title}", prompt], cwd=repo_root, timeout=10)
    if proc is not None and proc.returncode == 0:
        try:
            data = json.loads(proc.stdout)
            conv_id = extract_conversation_id(data)
            if conv_id:
                return conv_id
        except Exception:
            pass
    return None


def get_execution_state_file(repo_root: Path) -> Path:
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    return ns_dir / "execution_state.json"


def load_execution_state(repo_root: Path) -> Dict[str, Any]:
    f = get_execution_state_file(repo_root)
    if not f.exists():
        return {"executions": {}}
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            if "executions" not in data:
                return {"executions": data}
            return data
        return {"executions": {}}
    except Exception:
        return {"executions": {}}


def save_execution_state(repo_root: Path, state: Dict[str, Any]) -> None:
    atomic_write_json(get_execution_state_file(repo_root), state)


def find_conversation_for_plan(plan_id: str, plan_title: str) -> Optional[str]:
    if not BRAIN_DIR.exists():
        return None
    clean_id = str(plan_id or "").strip().lstrip("#")
    id_patterns = [f"prop-{clean_id}", f"plan-{clean_id}", f"plan {clean_id}", f"Plan {clean_id}"]
    if len(clean_id) >= 4:
        id_patterns.append(clean_id)
    try:
        dirs = sorted([d for d in BRAIN_DIR.iterdir() if d.is_dir()], key=lambda d: d.stat().st_mtime, reverse=True)
        for d in dirs[:30]:
            t_file = d / ".system_generated" / "logs" / "transcript.jsonl"
            if not t_file.exists():
                continue
            try:
                with open(t_file, "r", encoding="utf-8", errors="ignore") as fp:
                    for _ in range(10):
                        line = fp.readline()
                        if not line:
                            break
                        if "[NEXT-STEPS-SESSION]" in line:
                            title_match = bool(plan_title and len(plan_title) >= 3 and plan_title.lower() in line.lower())
                            id_match = any(pat.lower() in line.lower() for pat in id_patterns)
                            if title_match or id_match or (plan_id and plan_id in line):
                                return d.name
            except Exception:
                pass
    except Exception:
        pass
    return None


def mark_execution_running(
    repo_root: Path,
    plan_id: str,
    conversation_id: Optional[str] = None,
    title: str = "",
) -> Dict[str, Any]:
    clean_id = str(plan_id).strip().lstrip("#")
    state = load_execution_state(repo_root)
    executions = state.setdefault("executions", {})

    info, _ = get_youngest_commit(repo_root, limit=1)
    head_sha = info["sha"] if info else ""

    existing = executions.get(clean_id, {})
    conv_id = conversation_id or existing.get("conversationId")
    if not conv_id:
        conv_id = find_conversation_for_plan(clean_id, title)

    exec_record = {
        "planId": clean_id,
        "title": title or existing.get("title") or "Next Step Plan",
        "status": "running",
        "startedAt": now_iso(),
        "completedAt": None,
        "conversationId": conv_id,
        "summary": "Executing implementation plan in agent…",
        "initialHeadSha": head_sha,
    }
    executions[clean_id] = exec_record
    save_execution_state(repo_root, state)

    if conv_id:
        track_active_conversation(conv_id)

    return exec_record


def cancel_execution(repo_root: Path, plan_id: str) -> Dict[str, Any]:
    clean_id = str(plan_id).strip().lstrip("#")
    state = load_execution_state(repo_root)
    executions = state.setdefault("executions", {})

    matched = executions.get(clean_id)
    if not matched:
        for k, v in executions.items():
            if k == clean_id or is_plan_id_match(k, clean_id):
                matched = v
                clean_id = k
                break

    if matched:
        matched["status"] = "interrupted"
        matched["completedAt"] = now_iso()
        matched["summary"] = "Execution was stopped by user. Click Continue Execution to resume."
        conv_id = matched.get("conversationId")
        if conv_id:
            remove_active_conversation(conv_id)
        save_execution_state(repo_root, state)
        return {"ok": True, "planId": clean_id, "status": "interrupted"}
    return {"ok": False, "error": f"Execution for '{plan_id}' not found."}


def reconcile_executions(repo_root: Path) -> Dict[str, Any]:
    state = load_execution_state(repo_root)
    executions = state.setdefault("executions", {})
    modified = False

    rc, head_out, _ = run_git(repo_root, ["rev-parse", "HEAD"])
    current_head = head_out.strip() if rc == 0 else ""

    for plan_id, item in executions.items():
        if not isinstance(item, dict):
            continue
        if item.get("status") != "running":
            continue

        conv_id = item.get("conversationId")
        init_sha = item.get("initialHeadSha", "")

        # 1. Check if git commits were created since execution started
        if current_head and init_sha and current_head != init_sha:
            rc_anc, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", init_sha, current_head])
            if rc_anc == 0:
                item["status"] = "completed"
                item["completedAt"] = now_iso()
                item["summary"] = "Plan execution completed (changes committed to repository)."
                item["completedSha"] = current_head[:7]
                modified = True
                if conv_id:
                    remove_active_conversation(conv_id)
                continue

        # 2. Check conversation activity if conversationId exists
        if not conv_id:
            conv_id = find_conversation_for_plan(plan_id, item.get("title", ""))
            if conv_id:
                item["conversationId"] = conv_id
                modified = True

        if conv_id and conv_id != "foreground-agent":
            if not is_conversation_active(conv_id, max_age_seconds=900):
                conv_dir = _resolve_brain_conv_dir(conv_id)
                t_file = (conv_dir / ".system_generated" / "logs" / "transcript.jsonl") if conv_dir else None
                parsed = read_last_transcript_step(t_file) if (t_file and t_file.exists()) else None
                if parsed is not None:
                    step_status = parsed.get("status")
                    step_type = parsed.get("type")
                    if step_status in ("ERROR", "CANCELLED", "CANCELED"):
                        item["status"] = "interrupted"
                        item["completedAt"] = now_iso()
                        item["summary"] = "Agent execution was interrupted or cancelled before completion. Click Continue Execution to resume."
                        modified = True
                    elif step_type == "PLANNER_RESPONSE" and not parsed.get("tool_calls"):
                        item["status"] = "completed"
                        item["completedAt"] = now_iso()
                        item["summary"] = "Plan execution completed by agent."
                        modified = True
                    else:
                        item["status"] = "interrupted"
                        item["completedAt"] = now_iso()
                        item["summary"] = "Execution was interrupted before completion. Click Continue Execution to resume."
                        modified = True
                else:
                    item["status"] = "interrupted"
                    item["completedAt"] = now_iso()
                    item["summary"] = (
                        "Execution was interrupted before completion. Click Continue Execution to resume."
                        if (t_file and t_file.exists())
                        else "Agent process exited before committing changes. Click Continue Execution to resume."
                    )
                    modified = True
                remove_active_conversation(conv_id)
        else:
            started = item.get("startedAt")
            if started:
                try:
                    s_dt = datetime.datetime.fromisoformat(started)
                    elapsed = (datetime.datetime.now(datetime.timezone.utc) - s_dt).total_seconds()
                    if elapsed > 900:
                        item["status"] = "interrupted"
                        item["completedAt"] = now_iso()
                        item["summary"] = "Execution timed out. Click Continue Execution to resume."
                        modified = True
                except Exception:
                    pass

    if modified:
        save_execution_state(repo_root, state)

    return {"ok": True, "executions": executions}


def execute_plan_in_agent(repo_root: Path, plan_id: str, spawn_agent: bool = True) -> Dict[str, Any]:
    """
    Prepare prompt or launch detached agent conversation for an approved next step plan.
    Tracks execution status and progress in execution_state.json.
    """
    repo_root = Path(repo_root).resolve()
    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    proposals_file = ns_dir / "proposals.json"
    if not proposals_file.exists():
        return {"ok": False, "error": "No proposals found for repository. Run 'next-steps' first."}

    try:
        data = json.loads(proposals_file.read_text(encoding="utf-8"))
        proposals = data.get("proposals", [])
        matched = None
        clean_id = str(plan_id).strip().lstrip("#")
        for idx, p in enumerate(proposals):
            p_id = str(p.get("id", ""))
            if (
                p_id == clean_id
                or p_id == f"prop-{clean_id}"
                or p_id.startswith(f"prop-{clean_id}-")
                or str(idx + 1) == clean_id
            ):
                matched = p
                clean_id = p_id
                break
        if not matched:
            return {"ok": False, "error": f"Proposal '{plan_id}' not found."}

        raw_plan_path = matched.get("planPath") or ""
        plan_path = Path(raw_plan_path) if raw_plan_path else (repo_root / (matched.get("planFile") or ""))
        if not plan_path.exists() or not str(raw_plan_path).strip():
            plan_path = repo_root / (matched.get("planFile") or "")
        if not plan_path.exists():
            return {"ok": False, "error": f"Plan file not found: {matched.get('planFile') or matched.get('planPath')}"}

        plan_content = plan_path.read_text(encoding="utf-8")
        title = matched["title"]

        # Active execution mutex check under StateLock (no subprocess calls inside lock)
        with StateLock():
            exec_state = load_execution_state(repo_root)
            executions = exec_state.get("executions", {})
            existing = executions.get(clean_id)
            if not existing:
                for k, v in executions.items():
                    if k == clean_id or is_plan_id_match(k, clean_id):
                        existing = v
                        break
            if isinstance(existing, dict) and existing.get("status") == "running":
                existing_conv = existing.get("conversationId") or find_conversation_for_plan(clean_id, title)
                if existing_conv and is_conversation_active(existing_conv):
                    return {
                        "ok": False,
                        "alreadyRunning": True,
                        "conversationId": existing_conv,
                        "error": "Plan is already executing in an active agent conversation.",
                    }

        conv_id = spawn_plan_agent(repo_root, title, plan_content) if spawn_agent else "foreground-agent"
        prompt_text = f"[NEXT-STEPS-SESSION]\nImplement the approved plan '{title}':\n\n{plan_content}"

        exec_record = mark_execution_running(repo_root, clean_id, conv_id, title) if (spawn_agent and conv_id) else None
        if exec_record and exec_record.get("conversationId") and not conv_id:
            conv_id = exec_record["conversationId"]

        return {
            "ok": True,
            "planId": clean_id,
            "title": title,
            "dispatched": bool(conv_id and conv_id != "foreground-agent"),
            "conversationId": conv_id,
            "prompt": prompt_text,
            "execution": exec_record,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def inspect_repo_details(repo_root: Path) -> Optional[Dict[str, Any]]:
    youngest, recent = get_youngest_commit(repo_root, limit=12)
    rc_b, branch, _ = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_name = branch if rc_b == 0 and branch else "HEAD"
    rc_fb, fb_out, _ = run_git(repo_root, ["branch", "--list", "fix/watchdog-*", "--format=%(refname:short)"])
    fix_branches = [b.strip() for b in fb_out.splitlines() if b.strip()] if rc_fb == 0 and fb_out else []

    audits_dir = repo_root / ".antigravity" / "audits"
    reports = []
    if audits_dir.exists():
        try:
            for f in sorted(audits_dir.glob("review-*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:15]:
                st = f.stat()
                reports.append(
                    {
                        "name": f.name,
                        "shortSha": f.stem.replace("review-", ""),
                        "path": str(f),
                        "updatedAt": datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat(),
                        "mtimeMs": int(st.st_mtime * 1000),
                    }
                )
        except Exception:
            pass

    ns_dir = repo_root / ".antigravity" / NEXT_STEPS_DIR_NAME
    proposals_file = ns_dir / "proposals.json"
    proposals = []
    conversations_count = 0
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            proposals = _normalize_proposals_list(p_data.get("proposals", []), repo_root)
            conversations_count = int((p_data.get("intelligence") or {}).get("conversationsAnalyzed", 0))
        except Exception:
            pass

    rec_res = reconcile_executions(repo_root)
    executions = rec_res.get("executions", {}) if isinstance(rec_res, dict) else {}
    for p in proposals:
        p_id = p.get("id")
        if p_id and p_id in executions:
            p["execution"] = executions[p_id]

    goal_data = load_goal(repo_root)

    if not youngest:
        return {
            "repoPath": str(repo_root),
            "repoName": repo_root.name,
            "branch": branch_name,
            "head": None,
            "youngestCommit": None,
            "recentCommits": [],
            "fixBranches": fix_branches,
            "reports": reports,
            "goal": goal_data,
            "proposals": proposals,
            "executions": executions,
            "conversationsCount": conversations_count,
        }

    return {
        "repoPath": str(repo_root),
        "repoName": repo_root.name,
        "branch": branch_name,
        "head": {
            "sha": youngest["sha"],
            "shortSha": youngest["short_sha"],
            "subject": youngest["subject"],
            "relativeTime": youngest.get("relative_time", ""),
            "committedAt": youngest.get("committed_at", ""),
            "timestamp": youngest.get("timestamp", 0),
            "author": youngest.get("author", ""),
        },
        "youngestCommit": youngest,
        "recentCommits": recent,
        "fixBranches": fix_branches,
        "reports": reports,
        "goal": goal_data,
        "proposals": proposals,
        "executions": executions,
        "conversationsCount": conversations_count,
    }


def sync_git_history(workspace_paths: List[str]) -> Dict[str, Any]:
    """
    Scan workspace_paths (and tracked repos in state.json), discover all Git repositories
    (including nested ones), find the youngest commit in each, prune stale empty-tree
    wrapper repos, update baseline SHAs in state.json, and return the synced summary.
    """
    state_snapshot = load_state()
    effective_ws_paths = list(workspace_paths or [])

    # If no workspace paths were provided, discover active Antigravity workspaces
    if not effective_ws_paths and PROJECTS_DIR.exists():
        try:
            for pfile in sorted(PROJECTS_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:5]:
                try:
                    pdata = json.loads(pfile.read_text(encoding="utf-8"))
                    for res in pdata.get("projectResources", {}).get("resources", []):
                        raw_uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
                        cp = clean_repo_path(raw_uri)
                        if (
                            cp
                            and cp.exists()
                            and cp != HOME.resolve()
                            and cp != Path(cp.anchor)
                            and str(cp) not in effective_ws_paths
                        ):
                            effective_ws_paths.append(str(cp))
                except Exception:
                    pass
        except Exception:
            pass

    requested_roots = set()
    discovered_roots: List[Path] = []
    seen_roots = set()

    for wp in effective_ws_paths:
        if not wp:
            continue
        for r in discover_git_roots(wp):
            requested_roots.add(str(r))
            if str(r) not in seen_roots:
                seen_roots.add(str(r))
                discovered_roots.append(r)

    for tracked_path in list(state_snapshot.get("repos", {}).keys()):
        for r in discover_git_roots(tracked_path):
            if str(r) not in seen_roots:
                seen_roots.add(str(r))
                discovered_roots.append(r)

    repo_details: List[Dict[str, Any]] = []
    for r in discovered_roots:
        details = inspect_repo_details(r)
        if details:
            details["inRequestedWorkspace"] = (
                (str(r) in requested_roots) if requested_roots else True
            )
            repo_details.append(details)

    # Sort by: (inRequestedWorkspace, not is_empty_tree, youngestCommit.timestamp) DESC
    def _sort_key(d: Dict[str, Any]):
        in_req = 1 if d.get("inRequestedWorkspace", True) else 0
        yc = d.get("youngestCommit")
        if not yc:
            return (in_req, 0, 0)
        non_empty = 0 if yc.get("is_empty_tree") else 1
        ts = int(yc.get("timestamp", 0))
        return (in_req, non_empty, ts)

    repo_details.sort(key=_sort_key, reverse=True)

    # Prune any tracked outer wrapper repo in state["repos"] that has an empty-tree commit
    # or contains a nested active repository inside it
    new_repos_state: Dict[str, Any] = {}
    empty_wrapper_paths = set()
    for d in repo_details:
        rpath = d["repoPath"]
        norm_rpath = str(rpath).replace("\\", "/").rstrip("/")
        yc = d.get("youngestCommit")
        has_nested_child = any(
            other["repoPath"] != rpath and (
                str(other["repoPath"]).replace("\\", "/").rstrip("/").startswith(norm_rpath + "/")
            )
            for other in repo_details
        )
        if yc and yc.get("is_empty_tree") and has_nested_child:
            empty_wrapper_paths.add(rpath)
            continue
        if yc:
            new_repos_state[rpath] = {
                "name": d["repoName"],
                "baseline_sha": yc["sha"],
                "youngest_short_sha": yc["short_sha"],
                "youngest_subject": yc["subject"],
                "youngest_committed_at": yc.get("committed_at", ""),
                "updated_at": now_iso(),
            }
        else:
            new_repos_state[rpath] = {
                "name": d["repoName"],
                "baseline_sha": "",
                "youngest_short_sha": "",
                "youngest_subject": "No commits yet",
                "youngest_committed_at": "",
                "updated_at": now_iso(),
            }

    for old_rpath in list(state_snapshot.get("repos", {}).keys()):
        norm_old = str(old_rpath).replace("\\", "/").rstrip("/")
        if any(
            d["repoPath"] != old_rpath and (
                str(d["repoPath"]).replace("\\", "/").rstrip("/").startswith(norm_old + "/")
            )
            for d in repo_details
        ):
            info = get_commit_info(Path(old_rpath), "HEAD")
            if not info or info.get("is_empty_tree"):
                empty_wrapper_paths.add(old_rpath)

    if empty_wrapper_paths:
        repo_details = [
            d for d in repo_details
            if not any(is_same_repo_path(d["repoPath"], ep) for ep in empty_wrapper_paths)
        ]

    # Check fix branches outside lock so git subprocesses don't hold StateLock
    applied_fix_job_ids = set()
    delete_fix_branches: List[Tuple[Path, str]] = []
    for j in state_snapshot.get("jobs", []):
        if j.get("fixes_committed") and j.get("fix_branch") and not j.get("fixes_applied"):
            jr_path = Path(j.get("repo_path", ""))
            fb = j["fix_branch"]
            if jr_path.exists():
                rc_fb, _, _ = run_git(jr_path, ["rev-parse", "--verify", f"refs/heads/{fb}"])
                if rc_fb != 0:
                    applied_fix_job_ids.add(j.get("id"))
                    continue
                base_sha_for_job = str(j.get("sha") or "")
                if not base_sha_for_job and fb.startswith("fix/watchdog-"):
                    base_sha_for_job = fb[len("fix/watchdog-"):]
                if base_sha_for_job and _is_fix_branch_applied(jr_path, base_sha_for_job, fb):
                    applied_fix_job_ids.add(j.get("id"))
                    _, cur_branch, _ = run_git(jr_path, ["rev-parse", "--abbrev-ref", "HEAD"])
                    if cur_branch.strip() != fb:
                        delete_fix_branches.append((jr_path, fb))
    for jr_path, fb in delete_fix_branches:
        run_git(jr_path, ["branch", "-D", fb])

    with StateLock():
        state = load_state()
        if empty_wrapper_paths:
            state["jobs"] = [
                j for j in state.get("jobs", [])
                if not any(is_same_repo_path(j.get("repo_path"), ep) for ep in empty_wrapper_paths)
            ]

        for j in state.get("jobs", []):
            reconcile_job(j, state)
            if j.get("id") in applied_fix_job_ids and j.get("fixes_committed") and not j.get("fixes_applied"):
                j["fixes_applied"] = True
                j["fixes_committed"] = False
                j["fix_branch"] = None

        _prune_stale_active_convs(state)
        prev_repos = state.get("repos", {})
        if isinstance(prev_repos, dict):
            for rpath, entry in new_repos_state.items():
                prev_entry = prev_repos.get(rpath) or next(
                    (v for k, v in prev_repos.items() if is_same_repo_path(k, rpath)),
                    None,
                )
                if isinstance(prev_entry, dict):
                    if prev_entry.get("pending_sha"):
                        entry["pending_sha"] = prev_entry["pending_sha"]
                    if prev_entry.get("pending_base_sha"):
                        entry["pending_base_sha"] = prev_entry["pending_base_sha"]
        state["repos"] = new_repos_state
        save_state(state)

    best_repo = repo_details[0] if repo_details else None
    return {
        "ok": True,
        "syncedAt": now_iso(),
        "bestRepo": best_repo,
        "youngestCommit": best_repo["youngestCommit"] if best_repo else None,
        "recentCommits": best_repo["recentCommits"] if best_repo else [],
        "activeRepos": repo_details,
        "prunedWrapperRepos": list(empty_wrapper_paths),
    }


DOC_EXTS = {
    ".md", ".markdown", ".mdown", ".mkdn", ".txt", ".rst", ".adoc", ".asciidoc", ".pdf",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".ico", ".bmp"
}
DOC_FILENAMES = {
    "readme", "license", "licence", "copying", "changelog", "changes", "history",
    "contributing", "code_of_conduct", "security", "authors", "contributors",
    ".gitignore", ".gitattributes", ".gitmodules", ".editorconfig",
    ".prettierignore", ".eslintignore", ".npmignore", ".dockerignore", ".mailmap"
}


def resolve_base_sha(repo_root: Path, sha: str, base_sha: str = "") -> str:
    if base_sha and _is_safe_git_rev(base_sha):
        rc, out, _ = run_git(repo_root, ["rev-parse", "--verify", f"{base_sha}^{{commit}}"])
        if rc == 0 and out:
            return out.strip()
    if _is_safe_git_rev(sha):
        rc_p, parent_out, _ = run_git(repo_root, ["rev-parse", "--verify", f"{sha}~1"])
        if rc_p == 0 and parent_out:
            return parent_out.strip()
    return EMPTY_TREE_HASH


def is_docs_only_commit(repo_root: Path, sha: str, base_sha: str = "") -> bool:
    if not _is_safe_git_rev(sha) or (base_sha and not _is_safe_git_rev(base_sha)):
        return False
    rc_log, subject, _ = run_git(repo_root, ["log", "-1", "--format=%s", sha, "--"])
    subject = subject.lower().strip()
    is_docs_conventional = bool(re.match(r"^docs?(\([^)]+\))?:", subject))

    if base_sha:
        rc, out, _ = run_git(repo_root, ["diff", "--name-only", base_sha, sha, "--"])
    else:
        rc, out, _ = run_git(repo_root, ["show", "--pretty=", "--name-only", sha, "--"])
    if rc != 0 or not out:
        return False
    files = [f.strip() for f in out.splitlines() if f.strip()]
    if not files:
        return True

    parent = resolve_base_sha(repo_root, sha, base_sha)
    for f in files:
        if f.startswith(".antigravity/"):
            continue
        p = Path(f)
        base = p.name.lower()
        stem = p.stem.lower()
        ext = p.suffix.lower()
        if base in DOC_FILENAMES or stem in DOC_FILENAMES:
            continue
        if ext in DOC_EXTS:
            continue
        if base == "package.json" and is_docs_conventional:
            rc_d, diff_u0, _ = run_git(repo_root, ["diff", "-U0", f"{parent}..{sha}", "--", f])
            if rc_d == 0 and diff_u0:
                added_removed = "\n".join(
                    line for line in diff_u0.splitlines()
                    if (line.startswith("+") or line.startswith("-"))
                    and not line.startswith("+++") and not line.startswith("---")
                )
                code_pattern = re.compile(r'"(dependencies|devDependencies|peerDependencies|scripts|main|module|exports)"', re.IGNORECASE)
                if not code_pattern.search(added_removed):
                    continue
        return False
    return True


def repo_slug(repo_root: Path) -> str:
    safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", repo_root.name).strip("-") or "repo"
    short_hash = hashlib.sha1(str(repo_root).encode("utf-8")).hexdigest()[:6]
    return f"{safe_name}-{short_hash}"


def _is_fix_branch_applied(repo_root: Path, full_sha: str, fix_branch: str) -> bool:
    """
    Determine whether all fix commits on `fix_branch` (ahead of `full_sha`)
    are already present in current `HEAD`.
    """
    if not _is_safe_git_rev(full_sha) or not _is_safe_git_rev(fix_branch):
        return False
    rc_fb, _, _ = run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{fix_branch}"])
    if rc_fb != 0:
        return False
    rc_anc, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, fix_branch])
    if rc_anc != 0:
        return False
    rc_cnt, cnt_out, _ = run_git(repo_root, ["rev-list", "--count", f"{full_sha}..{fix_branch}"])
    if rc_cnt != 0 or not cnt_out.isdigit() or int(cnt_out) <= 0:
        return False

    _, current_branch, _ = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    if current_branch.strip() == fix_branch:
        return False

    # Merged directly into HEAD
    rc_merged, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", fix_branch, "HEAD"])
    if rc_merged == 0:
        return True

    # Cherry-picked into HEAD (even if later unrelated commits moved HEAD forward)
    rc_ch, ch_out, _ = run_git(repo_root, ["cherry", "HEAD", fix_branch, full_sha])
    if rc_ch == 0 and ch_out.strip():
        lines = [line.strip() for line in ch_out.splitlines() if line.strip()]
        if lines and all(not line.startswith("+") for line in lines):
            return True

    # Tree equivalence fallback when full_sha is already an ancestor of HEAD
    rc_base_in_head, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, "HEAD"])
    if rc_base_in_head == 0:
        rc_d, diff_out, _ = run_git(repo_root, ["diff", f"HEAD..{fix_branch}"])
        if rc_d == 0 and not diff_out.strip():
            return True

    return False


def prune_stale_worktrees(max_age_hours: float = 48.0) -> Dict[str, Any]:
    """
    Remove abandoned worktrees in WORKTREES_DIR that are older than max_age_hours
    and not tied to an actively running job or an unapplied fix branch.
    """
    if not isinstance(max_age_hours, (int, float)) or max_age_hours != max_age_hours or max_age_hours < 0:
        max_age_hours = 48.0
    ensure_dirs()
    state = load_state()
    protected_paths = set()
    now_ts = datetime.datetime.now().timestamp()
    for j in state.get("jobs", []):
        wt = j.get("worktree_path")
        if not wt:
            continue
        status = j.get("status")
        if status in ("running", "queued"):
            protected_paths.add(str(Path(wt).resolve()))
        elif j.get("fixes_committed") and not j.get("fixes_applied"):
            # Keep unapplied fix worktrees up to max_age_hours
            pass

    removed: List[str] = []
    if WORKTREES_DIR.exists():
        wt_root = WORKTREES_DIR.resolve()
        for entry in WORKTREES_DIR.iterdir():
            if entry.is_symlink():
                try:
                    entry.unlink()
                    removed.append(entry.name)
                except Exception:
                    pass
                continue
            if not entry.is_dir():
                continue
            try:
                resolved_entry = entry.resolve()
                resolved_entry.relative_to(wt_root)
            except Exception:
                continue
            resolved_str = str(resolved_entry)
            if resolved_str in protected_paths:
                continue
            try:
                age_hours = (now_ts - entry.stat().st_mtime) / 3600.0
            except Exception:
                age_hours = max_age_hours + 1.0
            if age_hours >= max_age_hours:
                shutil.rmtree(entry, ignore_errors=True)
                removed.append(entry.name)

    for repo_path_str in state.get("repos", {}).keys():
        rp = Path(repo_path_str)
        if rp.exists():
            run_git(rp, ["worktree", "prune"])

    return {"ok": True, "removed": removed, "count": len(removed)}


def ensure_git_exclude(repo_root: Path) -> None:
    """Add .antigravity/ to .git/info/exclude so audit reports don't dirty git status."""
    rc, git_common_dir, _ = run_git(repo_root, ["rev-parse", "--git-common-dir"])
    if rc != 0 or not git_common_dir:
        return
    gdir = (repo_root / git_common_dir).resolve()
    exclude_file = gdir / "info" / "exclude"
    try:
        exclude_file.parent.mkdir(parents=True, exist_ok=True)
        existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
        if ".antigravity/" not in existing:
            with open(exclude_file, "a", encoding="utf-8") as fp:
                if existing and not existing.endswith("\n"):
                    fp.write("\n")
                fp.write("# Antigravity Watchdog local audit artifacts\n.antigravity/\n")
    except Exception:
        pass


def prepare_worktree(repo_root: Path, sha: str, reset: bool = True) -> Tuple[Path, str, Path]:
    """
    Create or reset an isolated Git worktree for `sha` on branch `fix/watchdog-<short_sha>`.
    When `reset=False` and an existing worktree already descends from `sha`, preserves
    in-progress fix commits on `fix_branch`.
    Returns (worktree_path, fix_branch, report_path).
    """
    ensure_dirs()
    ensure_git_exclude(repo_root)
    if sha not in ("HEAD", "YOUNGEST", "") and not _is_safe_git_rev(sha):
        raise RuntimeError(f"Invalid commit revision: {sha}")
    if sha in ("HEAD", "YOUNGEST", ""):
        info, _ = get_youngest_commit(repo_root, limit=3)
    else:
        info = get_commit_info(repo_root, sha)
    if not info:
        raise RuntimeError(f"Could not resolve commit {sha} in {repo_root}")

    full_sha = info["sha"]
    short_sha = info["short_sha"]
    slug = repo_slug(repo_root)
    worktree_path = WORKTREES_DIR / f"{slug}-{short_sha}"
    fix_branch = f"fix/watchdog-{short_sha}"

    audits_dir = repo_root / ".antigravity" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    report_path = audits_dir / f"review-{short_sha}.md"

    run_git(repo_root, ["worktree", "prune"])

    if worktree_path.exists():
        rc, _, _ = run_git(worktree_path, ["rev-parse", "--is-inside-work-tree"])
        if rc != 0:
            shutil.rmtree(worktree_path, ignore_errors=True)
            run_git(repo_root, ["worktree", "prune"])
        elif reset:
            # Reset existing worktree to clean full_sha on fix_branch
            run_git(worktree_path, ["checkout", "-B", fix_branch, full_sha])
            run_git(worktree_path, ["reset", "--hard", full_sha])
            run_git(worktree_path, ["clean", "-fd"])
        else:
            rc_anc, _, _ = run_git(worktree_path, ["merge-base", "--is-ancestor", full_sha, "HEAD"])
            if rc_anc == 0:
                run_git(worktree_path, ["checkout", "-B", fix_branch, "HEAD"])
            else:
                run_git(worktree_path, ["checkout", "-B", fix_branch, full_sha])
                run_git(worktree_path, ["reset", "--hard", full_sha])
                run_git(worktree_path, ["clean", "-fd"])

    if not worktree_path.exists():
        rc, _, err = run_git(
            repo_root,
            ["worktree", "add", "-B", fix_branch, str(worktree_path), full_sha],
            timeout=30,
        )
        if rc != 0:
            # If fix_branch is locked by a stale worktree, prune and retry once before falling back
            run_git(repo_root, ["worktree", "prune"])
            rc_retry, _, _ = run_git(
                repo_root,
                ["worktree", "add", "--force", "-B", fix_branch, str(worktree_path), full_sha],
                timeout=30,
            )
            if rc_retry != 0:
                rc2, _, err2 = run_git(
                    repo_root,
                    ["worktree", "add", "--detach", str(worktree_path), full_sha],
                    timeout=30,
                )
                if rc2 != 0:
                    raise RuntimeError(f"Failed to create git worktree: {err} / {err2}")

    def _symlink_if_git_ignored(name: str) -> None:
        primary_dep = repo_root / name
        wt_dep = worktree_path / name
        if not primary_dep.is_dir():
            return
        if wt_dep.is_symlink():
            try:
                if not wt_dep.exists() or wt_dep.resolve() != primary_dep.resolve():
                    wt_dep.unlink()
            except Exception:
                pass
        if not wt_dep.exists() and not wt_dep.is_symlink():
            rc_ign_dir, _, _ = run_git(worktree_path, ["check-ignore", "-q", f"{name}/"])
            rc_ign_file, _, _ = run_git(worktree_path, ["check-ignore", "-q", name])
            if rc_ign_dir != 0 and rc_ign_file != 0:
                return
            try:
                os.symlink(str(primary_dep), str(wt_dep), target_is_directory=True)
            except Exception:
                pass

    for dep_dir in ("node_modules", ".venv", "venv"):
        _symlink_if_git_ignored(dep_dir)

    return worktree_path, fix_branch, report_path


def build_watchdog_prompt(job: Dict[str, Any]) -> str:
    repo_path = job["repo_path"]
    sha = job["sha"]
    short_sha = job["short_sha"]
    base_sha = resolve_base_sha(Path(repo_path), sha, job.get("base_sha") or "")
    commit_msg = job.get("commit_msg", "")
    worktree_path = job["worktree_path"]
    fix_branch = job["fix_branch"]
    report_path = job.get("report_path") or str(
        Path(repo_path) / ".antigravity" / "audits" / f"review-{short_sha}.md"
    )
    user_comment = (job.get("user_comment") or "").strip()
    comment_block = ""
    if user_comment:
        comment_block = f"""
### User Focus Note & Instructions
> **User Note/Comment**: {user_comment}
*Please pay special attention to the user's specific request/note above while auditing and testing.*
"""

    ctl_script_path = str(Path(__file__).resolve())
    return f"""[WATCHDOG-SESSION]
You are the **Autonomous Code & Visual Watchdog** reviewing a newly committed change.

First, read your operating skill instructions using `read_file`:
`{SKILL_PATH}`

### Target Audit Context
- **Primary Repository (DO NOT MODIFY SOURCE FILES HERE)**: `{repo_path}`
- **Isolated Worktree (RUN ALL CHECKS & FIXES HERE)**: `{worktree_path}`
- **Isolated Fix Branch**: `{fix_branch}`
- **Reviewed Commit**: `{sha}` (`{short_sha}`) — "{commit_msg}"
- **Base Commit for Diff**: `{base_sha}`
- **Target Audit Report Path**: `{report_path}`{comment_block}

### Required Execution Steps
1. **Code & Diff Audit (in `{worktree_path}`)**:
   - Inspect `git show --stat {sha}` and `git diff {base_sha}..{sha}` inside `{worktree_path}`.
   - Run applicable static checks (typecheck, linter, unit tests) inside `{worktree_path}`.
   - Do NOT run package installation commands (`npm install`, `pnpm install`, `yarn`, `pip install`) inside `{worktree_path}`, as `node_modules` and `.venv` are symlinked to the primary repository.
   - Evaluate correctness, edge cases, security, architecture, performance, functionality, and scalability.

2. **Live Visual & Functional Verification (Playwright MCP)**:
   - If this project has a web UI / frontend or HTTP server, start an isolated instance from `{worktree_path}` on a free port (so you do not collide with any running dev server).
   - Use the `playwright` MCP tools (`browser_navigate`, `browser_snapshot`, `browser_take_screenshot`, `browser_click`, `browser_type`, `browser_resize`, `browser_console_messages`, `browser_network_requests`) to test affected routes and user flows like a real user at both Desktop (`1440x900`) and Mobile (`390x844`) viewports.
   - Stop any server process you started once browser testing is complete.

3. **Immediate Bug Fixes on Isolated Branch (`{fix_branch}`)**:
   - If you find confirmed, reproducible bugs (broken logic, crashes, build/type errors, broken UI layouts), fix them directly inside `{worktree_path}` on branch `{fix_branch}`, re-run tests/checks, inspect `git status --short` and `git diff` to stage only intended files (never `.antigravity/`, symlinked dependencies, or temp logs), and commit with:
     `git commit -m "fix: resolve issues in {short_sha} [auto-review]"`
   - Do NOT auto-commit speculative refactors or architectural rewrites; document those in the report.

4. **Write Report & Mark Job Complete**:
   - Write the full structured Markdown audit report to `{report_path}`.
   - Run the completion command:
     ```bash
     python3 "{ctl_script_path}" complete \\
       --repo "{repo_path}" \\
       --sha "{sha}" \\
       --verdict "<PASS|FIXED_ON_BRANCH|NEEDS_ATTENTION>" \\
       --summary "<concise 1-2 sentence summary of findings>" \\
       --bugs-count <number_of_bugs_found> \\
       --fixes-committed <true_or_false>
     ```
"""


def spawn_detached_agent(job: Dict[str, Any]) -> bool:
    """
    Launch a background review conversation via `agentapi new-conversation`.
    """
    prompt = build_watchdog_prompt(job)
    title = f"Watchdog: {job['repo_name']} @ {job['short_sha']}"
    log_file = LOGS_DIR / f"agent-{job['id']}.log"
    target_cwd = Path(job["worktree_path"]) if Path(job["worktree_path"]).exists() else Path(job["repo_path"])

    host_mode = resolve_host()
    if host_mode in ("antigravity", "auto"):
        proc = invoke_agentapi(
            ["new-conversation", f"--title={title}", prompt],
            cwd=target_cwd,
            timeout=10,
            log_file=log_file,
        )
        if proc is not None and proc.returncode == 0:
            conv_id = None
            try:
                data = json.loads(proc.stdout)
                conv_id = extract_conversation_id(data)
            except Exception:
                pass
            if conv_id:
                job["conversation_id"] = conv_id
                with StateLock():
                    st = load_state()
                    _update_active_convs_in_state(st, conv_id, True)
                    for j in st.get("jobs", []):
                        if j["id"] == job["id"]:
                            j["conversation_id"] = conv_id
                            break
                    save_state(st)
            return True

    return False


def queue_commit(
    repo_root: Path,
    sha: str = "YOUNGEST",
    base_sha: str = "",
    dispatch_now: bool = True,
    force: bool = False,
    user_comment: str = "",
) -> Optional[Dict[str, Any]]:
    # Always resolve "HEAD", "YOUNGEST", or "" to the youngest commit in the repository's history
    if sha in ("HEAD", "YOUNGEST", ""):
        info, _ = get_youngest_commit(repo_root, limit=5)
    elif not _is_safe_git_rev(sha):
        return None
    else:
        info = get_commit_info(repo_root, sha)
    if not info:
        return None

    full_sha = info["sha"]
    short_sha = info["short_sha"]
    msg_full = f"{info['subject']}\n{info.get('body', '')}"
    if sha and not _is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    reconcile_jobs(repo_root)

    if not force and any(tag in msg_full for tag in SKIP_TAGS):
        return None

    slug = repo_slug(repo_root)
    job_id = f"{slug}-{short_sha}"
    repo_key = str(repo_root)

    # Phase 1: Quick state check under lock (no heavy git subprocesses)
    with StateLock():
        state = load_state()
        running_job = next(
            (
                j for j in state.get("jobs", [])
                if is_same_repo_path(j.get("repo_path"), repo_key) and j.get("status") in ("running", "queued")
            ),
            None,
        )
        if running_job:
            repo_meta = state.setdefault("repos", {}).setdefault(
                repo_key,
                {"name": repo_root.name, "baseline_sha": running_job.get("sha") or full_sha},
            )
            if running_job.get("sha") and running_job.get("sha") != full_sha:
                repo_meta["pending_sha"] = full_sha
                repo_meta["pending_base_sha"] = running_job.get("sha")
            repo_meta["updated_at"] = now_iso()
            save_state(state)
            running_copy = dict(running_job)
        else:
            running_copy = None

        skip_docs = state.get("skip_docs_only", True)
        auto_dispatch = state.get("auto_dispatch", True)
        existing_job = next((dict(j) for j in state.get("jobs", []) if j["id"] == job_id), None)

    if running_copy:
        comment_to_send = user_comment.strip()
        if not comment_to_send and running_copy.get("id") != job_id:
            comment_to_send = f"Commit {short_sha} ('{info['subject']}') was made while this audit is in progress."
        if comment_to_send:
            send_comment_to_job(running_copy, comment_to_send)
        running_copy["already_running"] = True
        return running_copy

    if existing_job is not None and not force:
        with StateLock():
            state = load_state()
            state.setdefault("repos", {})[repo_key] = {
                "name": repo_root.name,
                "baseline_sha": full_sha,
                "updated_at": now_iso(),
            }
            save_state(state)
        if user_comment:
            send_comment_to_job(existing_job, user_comment)
        return existing_job

    # Phase 2: Slow git checks & worktree preparation outside StateLock
    if not force and skip_docs:
        if is_docs_only_commit(repo_root, full_sha, base_sha or info.get("parent_sha", "")):
            with StateLock():
                state = load_state()
                state.setdefault("repos", {})[repo_key] = {
                    "name": repo_root.name,
                    "baseline_sha": full_sha,
                    "updated_at": now_iso(),
                }
                save_state(state)
            return None

    worktree_path, fix_branch, report_path = prepare_worktree(repo_root, full_sha)
    resolved_base = resolve_base_sha(repo_root, full_sha, base_sha or info.get("parent_sha", ""))

    job: Dict[str, Any] = {
        "id": job_id,
        "repo_path": repo_key,
        "repo_name": repo_root.name,
        "sha": full_sha,
        "short_sha": short_sha,
        "base_sha": resolved_base,
        "commit_msg": info["subject"],
        "user_comment": user_comment.strip() if user_comment else None,
        "author": info["author"],
        "committed_at": info["committed_at"],
        "queued_at": now_iso(),
        "started_at": None,
        "completed_at": None,
        "status": "queued",
        "queued_by": "antigravity",
        "verdict": "PENDING",
        "summary": "Queued for code & visual Watchdog review.",
        "bugs_count": 0,
        "fixes_committed": False,
        "fix_branch": fix_branch,
        "worktree_path": str(worktree_path),
        "report_path": str(report_path) if report_path.exists() else None,
    }

    # Phase 3: Re-check running mutex and commit job under StateLock
    raced_running: Optional[Dict[str, Any]] = None
    with StateLock():
        state = load_state()
        running_job = next(
            (
                j for j in state.get("jobs", [])
                if is_same_repo_path(j.get("repo_path"), repo_key) and j.get("status") in ("running", "queued")
            ),
            None,
        )
        if running_job:
            raced_running = dict(running_job)
        else:
            existing_idx = next((i for i, j in enumerate(state["jobs"]) if j["id"] == job_id), None)
            if existing_idx is not None:
                state["jobs"].pop(existing_idx)
            state["jobs"].insert(0, job)
            state.setdefault("repos", {})[repo_key] = {
                "name": repo_root.name,
                "baseline_sha": full_sha,
                "updated_at": now_iso(),
            }
            auto_dispatch = state.get("auto_dispatch", True)
            save_state(state)

    if raced_running is not None:
        if user_comment.strip():
            send_comment_to_job(raced_running, user_comment.strip())
        raced_running["already_running"] = True
        return raced_running

    should_dispatch = dispatch_now and auto_dispatch
    if should_dispatch:
        dispatched = spawn_detached_agent(job)
        if dispatched:
            with StateLock():
                state = load_state()
                for j in state["jobs"]:
                    if j["id"] == job_id:
                        j["status"] = "running"
                        j["started_at"] = now_iso()
                        j["summary"] = "Autonomous Watchdog review in progress…"
                        break
                save_state(state)
                job["status"] = "running"

    return job


def complete_job(
    repo_root: Path,
    sha: str,
    verdict: str,
    summary: str,
    bugs_count: int = 0,
    fixes_committed: bool = False,
) -> Dict[str, Any]:
    if not _is_safe_git_rev(sha):
        raise ValueError(f"Invalid commit revision: {sha}")
    info = get_commit_info(repo_root, sha)
    short_sha = info["short_sha"] if info else sha[:7]
    full_sha = info["sha"] if info else sha
    slug = repo_slug(repo_root)
    job_id = f"{slug}-{short_sha}"

    verdict = str(verdict or "PASS").strip().upper()
    if verdict not in ("PASS", "FIXED_ON_BRANCH", "NEEDS_ATTENTION"):
        verdict = "NEEDS_ATTENTION"

    worktree_path = WORKTREES_DIR / f"{slug}-{short_sha}"
    fix_branch = f"fix/watchdog-{short_sha}"
    audits_dir = repo_root / ".antigravity" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    report_md = audits_dir / f"review-{short_sha}.md"
    report_json = audits_dir / f"review-{short_sha}.json"

    actual_commits_ahead = 0
    if worktree_path.exists():
        rc_anc, _, _ = run_git(worktree_path, ["merge-base", "--is-ancestor", full_sha, "HEAD"])
        rc_wt, wt_ahead, _ = run_git(worktree_path, ["rev-list", "--count", f"{full_sha}..HEAD"])
        if rc_anc == 0 and rc_wt == 0 and wt_ahead.isdigit() and int(wt_ahead) > 0:
            actual_commits_ahead = max(actual_commits_ahead, int(wt_ahead))
            _, wt_head_sha, _ = run_git(worktree_path, ["rev-parse", "HEAD"])
            if wt_head_sha.strip():
                run_git(repo_root, ["branch", "-f", fix_branch, wt_head_sha.strip()])

    rc_b_anc, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, fix_branch])
    rc, ahead_out, _ = run_git(repo_root, ["rev-list", "--count", f"{full_sha}..{fix_branch}"])
    if rc_b_anc == 0 and rc == 0 and ahead_out.isdigit() and int(ahead_out) > 0:
        actual_commits_ahead = max(actual_commits_ahead, int(ahead_out))

    has_branch_commits = actual_commits_ahead > 0

    if not has_branch_commits and verdict == "FIXED_ON_BRANCH":
        verdict = "NEEDS_ATTENTION"
    elif has_branch_commits and verdict == "PASS":
        verdict = "FIXED_ON_BRANCH"

    # If reports were written inside the isolated worktree, preserve them in repo audits dir before cleanup
    if worktree_path.exists():
        if not report_json.exists():
            for cj in [worktree_path / ".antigravity" / "audits" / f"review-{short_sha}.json", worktree_path / f"review-{short_sha}.json"]:
                if cj.exists():
                    try:
                        shutil.copy2(cj, report_json)
                        break
                    except Exception:
                        pass
        if not report_md.exists():
            for cmd in [worktree_path / ".antigravity" / "audits" / f"review-{short_sha}.md", worktree_path / f"review-{short_sha}.md"]:
                if cmd.exists():
                    try:
                        shutil.copy2(cmd, report_md)
                        break
                    except Exception:
                        pass

    if not report_md.exists():
        try:
            report_md.write_text(
                f"# Watchdog Audit Report — `{short_sha}`\n\n"
                f"- **Commit**: `{full_sha}`\n"
                f"- **Verdict**: `{verdict}`\n"
                f"- **Fix Branch**: `{fix_branch if has_branch_commits else 'None'}`\n\n"
                f"## 1. Executive Summary\n{summary}\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    if not has_branch_commits:
        if worktree_path.exists():
            run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
            shutil.rmtree(worktree_path, ignore_errors=True)
        run_git(repo_root, ["branch", "-D", fix_branch])

    result_payload = {
        "id": job_id,
        "repo_path": str(repo_root),
        "repo_name": repo_root.name,
        "sha": full_sha,
        "short_sha": short_sha,
        "completed_at": now_iso(),
        "status": "completed",
        "verdict": verdict,
        "summary": summary,
        "bugs_count": bugs_count,
        "fixes_committed": has_branch_commits,
        "fix_branch": fix_branch if has_branch_commits else None,
        "report_path": str(report_md),
    }
    atomic_write_json(report_json, result_payload)

    next_pending_sha = ""
    next_pending_base = ""
    with StateLock():
        state = load_state()
        matched = False
        for j in state["jobs"]:
            if j["id"] == job_id or (j.get("short_sha") == short_sha and is_same_repo_path(j.get("repo_path"), repo_root)):
                j["status"] = "completed"
                j["completed_at"] = result_payload["completed_at"]
                j["verdict"] = verdict
                j["summary"] = summary
                j["bugs_count"] = bugs_count
                j["fixes_committed"] = has_branch_commits
                j["fix_branch"] = result_payload["fix_branch"]
                j["report_path"] = result_payload["report_path"]
                matched = True
                _update_active_convs_in_state(state, j.get("conversation_id") or "", False)
                break
        if not matched:
            state["jobs"].insert(
                0,
                {
                    **result_payload,
                    "commit_msg": info["subject"] if info else "",
                    "queued_at": now_iso(),
                    "worktree_path": str(worktree_path),
                },
            )
        repo_meta = next((v for k, v in state.get("repos", {}).items() if is_same_repo_path(k, repo_root)), None)
        if isinstance(repo_meta, dict) and repo_meta.get("pending_sha"):
            cand_sha = str(repo_meta.pop("pending_sha", "")).strip()
            cand_base = str(repo_meta.pop("pending_base_sha", "")).strip()
            if cand_sha and cand_sha != full_sha:
                next_pending_sha = cand_sha
                next_pending_base = cand_base or full_sha
        save_state(state)

    try:
        prune_stale_worktrees(max_age_hours=48.0)
    except Exception:
        pass

    if next_pending_sha:
        try:
            queue_commit(repo_root, sha=next_pending_sha, base_sha=next_pending_base, dispatch_now=True)
        except Exception:
            pass

    return result_payload


def _update_active_convs_in_state(state: Dict[str, Any], conv_id: str, add: bool) -> bool:
    if not conv_id:
        return False
    active = state.setdefault("active_watchdog_conversations", [])
    if add:
        if conv_id not in active:
            active.append(conv_id)
            return True
    elif conv_id in active:
        state["active_watchdog_conversations"] = [c for c in active if c != conv_id]
        return True
    return False


def _prune_stale_active_convs(state: Dict[str, Any]) -> bool:
    active = state.get("active_watchdog_conversations")
    if not active:
        return False
    running_ids = {
        j.get("conversation_id")
        for j in state.get("jobs", [])
        if j.get("status") in ("running", "queued") and j.get("conversation_id")
    }
    kept = [
        c for c in active
        if c in running_ids or (c != "foreground-agent" and is_conversation_active(c, max_age_seconds=900))
    ]
    if len(kept) != len(active):
        state["active_watchdog_conversations"] = kept
        return True
    return False


def track_active_conversation(conv_id: str) -> None:
    if not conv_id:
        return
    with StateLock():
        st = load_state()
        if _update_active_convs_in_state(st, conv_id, True):
            save_state(st)


def remove_active_conversation(conv_id: str) -> None:
    if not conv_id:
        return
    with StateLock():
        st = load_state()
        if _update_active_convs_in_state(st, conv_id, False):
            save_state(st)


def find_watchdog_conversation_for_job(job: Dict[str, Any]) -> Optional[str]:
    """
    Search recent conversations in BRAIN_DIR for a Watchdog session for this job's commit.
    """
    short_sha = job.get("short_sha") or (job.get("sha") or "")[:7]
    if not short_sha or not BRAIN_DIR.exists():
        return None

    try:
        dirs = sorted([d for d in BRAIN_DIR.iterdir() if d.is_dir() and d.name != "tempmediaStorage"], key=lambda d: d.stat().st_mtime, reverse=True)
        for d in dirs[:60]:
            t_file = d / ".system_generated" / "logs" / "transcript.jsonl"
            if not t_file.exists():
                continue
            try:
                with open(t_file, "r", encoding="utf-8", errors="ignore") as fp:
                    header = fp.read(32768)
                    if "[WATCHDOG-SESSION]" in header and short_sha in header:
                        return d.name
            except Exception:
                pass
    except Exception:
        pass
    return None


def reconcile_job(j: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> bool:
    """
    Reconcile a job's status by checking if audit reports were produced on disk,
    or if the subagent conversation has terminated / been interrupted.
    Returns True if the job was modified.
    """
    curr_status = j.get("status", "queued")
    is_unfinished = curr_status in ("running", "queued", "interrupted", "failed")
    is_stale_completed = (
        curr_status == "completed"
        and not j.get("fixes_applied")
        and (
            (not j.get("fixes_committed") and (j.get("verdict") == "FIXED_ON_BRANCH" or j.get("fix_branch")))
            or "in progress" in j.get("summary", "").lower()
        )
    )
    if not (is_unfinished or is_stale_completed):
        return False

    repo_path_str = j.get("repo_path")
    if not repo_path_str:
        return False
    repo_root = Path(repo_path_str)
    short_sha = j.get("short_sha") or (j.get("sha") or "")[:7]
    full_sha = j.get("sha") or short_sha
    if not repo_root.exists() or not short_sha:
        return False

    def _set_conv_active(cid: str, active_flag: bool) -> None:
        if not cid:
            return
        if state is not None:
            _update_active_convs_in_state(state, cid, active_flag)
        elif active_flag:
            track_active_conversation(cid)
        else:
            remove_active_conversation(cid)

    audits_dir = repo_root / ".antigravity" / "audits"
    report_json = audits_dir / f"review-{short_sha}.json"
    report_md = audits_dir / f"review-{short_sha}.md"

    # Also detect reports written inside the isolated worktree and copy to repo audits dir
    wt_path_str = j.get("worktree_path")
    if wt_path_str and Path(wt_path_str).exists():
        wt_dir = Path(wt_path_str)
        if not report_json.exists():
            for cj in [wt_dir / ".antigravity" / "audits" / f"review-{short_sha}.json", wt_dir / f"review-{short_sha}.json"]:
                if cj.exists():
                    try:
                        audits_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(cj, report_json)
                        break
                    except Exception:
                        pass
        if not report_md.exists():
            for cmd in [wt_dir / ".antigravity" / "audits" / f"review-{short_sha}.md", wt_dir / f"review-{short_sha}.md"]:
                if cmd.exists():
                    try:
                        audits_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(cmd, report_md)
                        break
                    except Exception:
                        pass

    # 1. Report JSON exists -> mark completed immediately
    if report_json.exists():
        try:
            r_data = json.loads(report_json.read_text(encoding="utf-8"))
            j["status"] = "completed"
            j["verdict"] = r_data.get("verdict") or "PASS"
            j["summary"] = r_data.get("summary") or j.get("summary") or "Audit completed."
            j["bugs_count"] = r_data.get("bugs_count", 0)
            is_applied = bool(j.get("fixes_applied") or r_data.get("fixes_applied"))
            has_fixes = (not is_applied) and (bool(r_data.get("fixes_committed", False)) or j["verdict"] == "FIXED_ON_BRANCH")
            j["fixes_applied"] = is_applied
            j["fixes_committed"] = has_fixes
            j["fix_branch"] = (r_data.get("fix_branch") or f"fix/watchdog-{short_sha}") if has_fixes else None
            j["completed_at"] = r_data.get("completed_at") or now_iso()
            j["report_path"] = str(report_md) if report_md.exists() else str(report_json)
            _set_conv_active(j.get("conversation_id") or "", False)
            return True
        except Exception:
            pass

    # 2. Report Markdown exists and has substance -> parse and complete
    if report_md.exists():
        try:
            content = report_md.read_text(encoding="utf-8")
            if len(content.strip()) > 80:
                verdict = "PASS"
                v_match = re.search(r"\*\*Verdict\*\*:\s*`?([A-Za-z0-9_]+)`?", content, re.IGNORECASE)
                if v_match and v_match.group(1):
                    verdict = v_match.group(1).upper()

                summary = j.get("summary") or "Audit completed."
                s_match = re.search(r"##\s*1\.\s*Executive Summary\s*\n+([^\n#]+)", content, re.IGNORECASE)
                if s_match and s_match.group(1).strip():
                    summary = s_match.group(1).strip()

                fix_branch = f"fix/watchdog-{short_sha}"
                slug = repo_slug(repo_root)
                worktree_path = Path(j.get("worktree_path")) if j.get("worktree_path") and Path(j.get("worktree_path")).exists() else (WORKTREES_DIR / f"{slug}-{short_sha}")
                has_commits = False
                if worktree_path.exists():
                    rc_wt, wt_ahead, _ = run_git(worktree_path, ["rev-list", "--count", f"{full_sha}..HEAD"])
                    if rc_wt == 0 and wt_ahead.isdigit() and int(wt_ahead) > 0:
                        has_commits = True
                        _, wt_head_sha, _ = run_git(worktree_path, ["rev-parse", "HEAD"])
                        if wt_head_sha.strip():
                            run_git(repo_root, ["branch", "-f", fix_branch, wt_head_sha.strip()])

                rc, ahead_out, _ = run_git(repo_root, ["rev-list", "--count", f"{full_sha}..{fix_branch}"])
                if rc == 0 and ahead_out.isdigit() and int(ahead_out) > 0:
                    has_commits = True
                if has_commits and verdict == "PASS":
                    verdict = "FIXED_ON_BRANCH"

                is_applied = bool(j.get("fixes_applied"))
                has_fixes = (not is_applied) and has_commits
                j["status"] = "completed"
                j["verdict"] = verdict
                j["summary"] = summary
                j["fixes_applied"] = is_applied
                j["fixes_committed"] = has_fixes
                j["fix_branch"] = fix_branch if has_fixes else None
                j["completed_at"] = j.get("completed_at") or now_iso()
                j["report_path"] = str(report_md)
                _set_conv_active(j.get("conversation_id") or "", False)
                return True
        except Exception:
            pass

    modified = False

    # 3. Discover active conversation if missing before evaluating timeouts
    conv_id = j.get("conversation_id")
    if not conv_id:
        found_id = find_watchdog_conversation_for_job(j)
        if found_id:
            j["conversation_id"] = found_id
            conv_id = found_id
            if curr_status == "queued":
                j["status"] = "running"
                curr_status = "running"
                j["summary"] = "Autonomous Watchdog review in progress…"
            if not j.get("started_at"):
                j["started_at"] = now_iso()
            _set_conv_active(found_id, True)
            modified = True
    elif curr_status == "queued" and conv_id:
        if is_conversation_active(conv_id):
            j["status"] = "running"
            curr_status = "running"
            j["summary"] = "Autonomous Watchdog review in progress…"
            if not j.get("started_at"):
                j["started_at"] = now_iso()
            modified = True

    # 4. No report exists. A queued job nobody started, or an in-session agent that never
    # reported, would otherwise block every later audit of the repository.
    stale_after = None
    if curr_status == "queued" and not conv_id:
        stale_after, why = QUEUED_TIMEOUT, "The audit never started. Click Continue Audit to start it."
    if stale_after is not None:
        since = j.get("started_at") if curr_status == "running" else j.get("queued_at")
        try:
            since_str = str(since).replace("Z", "+00:00")
            s_dt = datetime.datetime.fromisoformat(since_str)
            if s_dt.tzinfo is None:
                s_dt = s_dt.replace(tzinfo=datetime.timezone.utc)
            age = (datetime.datetime.now(datetime.timezone.utc) - s_dt).total_seconds()
        except Exception:
            age = 0
        if age > stale_after:
            j["status"] = "interrupted"
            j["summary"] = why
            return True
        return modified

    # 5. Check if running conversation has stopped or been interrupted
    if curr_status == "running":
        if conv_id:
            if not is_conversation_active(conv_id, max_age_seconds=900):
                j["status"] = "interrupted"
                j["summary"] = "Audit subagent was interrupted before completion. Click Continue Audit to resume."
                _set_conv_active(conv_id, False)
                return True
        else:
            started = j.get("started_at") or j.get("queued_at")
            if started:
                try:
                    s_str = str(started).replace("Z", "+00:00")
                    s_dt = datetime.datetime.fromisoformat(s_str)
                    if s_dt.tzinfo is None:
                        s_dt = s_dt.replace(tzinfo=datetime.timezone.utc)
                    elapsed = (datetime.datetime.now(datetime.timezone.utc) - s_dt).total_seconds()
                    if elapsed > 1800:
                        j["status"] = "interrupted"
                        j["summary"] = "Audit process stopped before completion. Click Continue Audit to resume."
                        return True
                except Exception:
                    pass

    return modified


def reconcile_jobs(repo_filter: Optional[Path] = None) -> List[Dict[str, Any]]:
    """
    Reconcile all running or interrupted jobs in state.
    """
    with StateLock():
        st = load_state()
        modified = False
        for j in st.get("jobs", []):
            if repo_filter:
                jr_path = j.get("repo_path")
                if jr_path and not is_same_repo_path(jr_path, repo_filter):
                    continue
            if reconcile_job(j, st):
                modified = True
        if _prune_stale_active_convs(st):
            modified = True
        if modified:
            save_state(st)
        return st.get("jobs", [])


def get_running_job(repo_root: Optional[Path] = None, exclude_job_id: str = "") -> Optional[Dict[str, Any]]:
    """
    Find any in-progress (running or queued) audit job for the repository.
    Reconciles jobs first to ensure terminated/completed jobs aren't reported as running.
    """
    if sha and not _is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    reconcile_jobs(repo_root)
    with StateLock():
        st = load_state()
        repo_str = str(repo_root.resolve()) if repo_root else ""
        for j in st.get("jobs", []):
            if exclude_job_id and j.get("id") == exclude_job_id:
                continue
            if j.get("status") in ("running", "queued"):
                if not repo_str:
                    return j
                jr = j.get("repo_path")
                if jr and is_same_repo_path(jr, repo_str):
                    return j
    return None


def send_comment_to_job(job: Dict[str, Any], comment: str) -> Dict[str, Any]:
    """
    Send a comment, instruction, or user message to an in-progress audit job.
    Updates job metadata in state.json and notifies the subagent conversation via AgentAPI send-message.
    """
    clean_comment = comment.strip()
    if not clean_comment:
        return {"ok": False, "error": "Empty comment."}

    job_id = job.get("id")
    repo_path = job.get("repo_path")
    short_sha = job.get("short_sha") or (job.get("sha") or "")[:7]

    with StateLock():
        st = load_state()
        target_j = None
        for j in st.get("jobs", []):
            if (job_id and j.get("id") == job_id) or (repo_path and is_same_repo_path(j.get("repo_path"), repo_path) and j.get("status") in ("running", "queued")):
                target_j = j
                break

        if not target_j:
            target_j = job

        comments_history = target_j.setdefault("comments_history", [])
        if clean_comment in comments_history:
            return {"ok": True, "already_sent": True, "job_id": target_j.get("id"), "short_sha": short_sha}
        comments_history.append(clean_comment)

        curr_comment = target_j.get("user_comment") or ""
        if curr_comment:
            target_j["user_comment"] = f"{curr_comment} | {clean_comment}"
        else:
            target_j["user_comment"] = clean_comment

        save_state(st)

    conv_id = target_j.get("conversation_id") or find_watchdog_conversation_for_job(target_j)
    notified = False
    if conv_id and conv_id != "foreground-agent":
        msg = f"""[WATCHDOG-USER-COMMENT]
The user added a comment/instruction for your in-progress audit of commit `{short_sha}`:
"{clean_comment}"

Please take this into account for your ongoing audit, checks, and testing."""
        proc = invoke_agentapi(
            ["send-message", conv_id, msg],
            cwd=Path(repo_path) if repo_path else None,
            timeout=8,
        )
        if proc is not None and proc.returncode == 0:
            notified = True

    return {
        "ok": True,
        "job_id": target_j.get("id"),
        "short_sha": short_sha,
        "notified_chat": notified,
        "user_comment": target_j.get("user_comment"),
    }


def send_comment_to_running_audit(repo_root: Optional[Path] = None, comment: str = "", job_id: str = "") -> Dict[str, Any]:
    """
    Find in-progress audit for repository (or job ID) and forward comment to it.
    """
    running = None
    if job_id:
        with StateLock():
            st = load_state()
            for j in st.get("jobs", []):
                if j.get("id") == job_id:
                    running = j
                    break
    if not running and repo_root:
        running = get_running_job(repo_root)
    if not running:
        running = get_running_job(None)

    if not running:
        return {"ok": False, "error": "No in-progress audit found to receive comment."}

    return send_comment_to_job(running, comment)


def continue_job(repo_root: Optional[Path] = None, sha: str = "", job_id: str = "") -> Dict[str, Any]:
    """
    Resume / continue an interrupted audit job or auto-complete if report is already present.
    """
    if sha and not _is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    reconcile_jobs(repo_root)

    with StateLock():
        st = load_state()
        target_job = None
        for j in st.get("jobs", []):
            if job_id and j.get("id") == job_id:
                target_job = j
                break
            if repo_root and sha:
                if is_same_repo_path(j.get("repo_path"), repo_root) and (j.get("sha") == sha or j.get("short_sha") == sha[:7]):
                    target_job = j
                    break

        if not target_job and repo_root:
            for j in st.get("jobs", []):
                if is_same_repo_path(j.get("repo_path"), repo_root):
                    target_job = j
                    break

        if not target_job:
            info = get_commit_info(repo_root, sha) if sha and repo_root else None
            check_short = info["short_sha"] if info else (sha[:7] if sha else "")
            if not check_short and repo_root:
                y, _ = get_youngest_commit(repo_root, limit=1)
                if y:
                    check_short = y["short_sha"]
            if check_short and repo_root:
                report_file = repo_root / ".antigravity" / "audits" / f"review-{check_short}.md"
                if report_file.exists():
                    return {
                        "ok": True,
                        "completed": True,
                        "shortSha": check_short,
                        "verdict": "PASS",
                        "summary": "Audit completed.",
                    }
            return {"ok": False, "error": "No matching audit job found to continue."}

        # Check for existing report before re-spawning
        target_root = Path(target_job.get("repo_path") or repo_root) if (target_job.get("repo_path") or repo_root) else None
        target_short = target_job.get("short_sha") or (sha[:7] if sha else "")
        if target_root and target_short:
            report_file = target_root / ".antigravity" / "audits" / f"review-{target_short}.md"
            if report_file.exists():
                reconcile_job(target_job, st)
                save_state(st)
                return {
                    "ok": True,
                    "completed": True,
                    "shortSha": target_job.get("short_sha") or target_short,
                    "verdict": target_job.get("verdict") or "PASS",
                    "summary": target_job.get("summary") or "Audit completed.",
                }

        # If already completed during reconciliation
        if target_job.get("status") == "completed":
            return {
                "ok": True,
                "completed": True,
                "shortSha": target_job.get("short_sha"),
                "verdict": target_job.get("verdict"),
                "summary": target_job.get("summary"),
            }

        conv_id = target_job.get("conversation_id") or find_watchdog_conversation_for_job(target_job)
        if conv_id:
            target_job["conversation_id"] = conv_id
            save_state(st)
        job_snapshot = dict(target_job)

    # Invoke AgentAPI / spawn outside StateLock so we never block state mutations
    resumed_chat = False
    ctl_script_path = str(Path(__file__).resolve())
    r_path = job_snapshot.get("report_path") or f"{job_snapshot['repo_path']}/.antigravity/audits/review-{job_snapshot['short_sha']}.md"

    continue_msg = f"""[WATCHDOG-CONTINUE]
Please continue and complete the autonomous Watchdog audit for commit `{job_snapshot['short_sha']}` in worktree `{job_snapshot['worktree_path']}`.

When your checks and visual verification testing are finished:
1. Write the final audit report markdown to `{r_path}`.
2. Run the completion command:
python3 "{ctl_script_path}" complete --repo "{job_snapshot['repo_path']}" --sha "{job_snapshot['sha']}" --verdict <PASS|FIXED_ON_BRANCH|NEEDS_ATTENTION> --summary "<concise summary>" --bugs-count <count> --fixes-committed <true|false>
"""

    if conv_id and conv_id != "foreground-agent":
        proc = invoke_agentapi(
            ["send-message", conv_id, continue_msg],
            cwd=Path(job_snapshot["repo_path"]),
            timeout=8,
        )
        if proc is not None and proc.returncode == 0:
            resumed_chat = True

    spawn_error = ""
    if not resumed_chat:
        try:
            spawn_success = spawn_detached_agent(job_snapshot)
            if not spawn_success:
                spawn_error = "Failed to launch background auditor process."
        except OSError as err:
            spawn_error = f"Failed to spawn background agent: {err}"

    final_conv_id = job_snapshot.get("conversation_id") or conv_id
    with StateLock():
        st = load_state()
        for j in st.get("jobs", []):
            if j.get("id") == job_snapshot.get("id"):
                if spawn_error:
                    j["status"] = "interrupted"
                    j["error"] = spawn_error
                    j["summary"] = spawn_error
                else:
                    j["status"] = "running"
                    j["started_at"] = now_iso()
                    j["summary"] = "Resumed Watchdog review in progress…"
                    if final_conv_id:
                        j["conversation_id"] = final_conv_id
                break
        save_state(st)

    if spawn_error:
        return {"ok": False, "error": spawn_error}

    return {
        "ok": True,
        "resumed": True,
        "notifiedChat": resumed_chat,
        "conversationId": final_conv_id,
        "shortSha": job_snapshot.get("short_sha"),
    }


def _finalize_applied_fix(repo_root: Path, short_sha: str, fix_branch: str) -> None:
    """Clean up temporary worktree/branch and mark fix applied in state.json."""
    slug = repo_slug(repo_root)
    worktree_path = WORKTREES_DIR / f"{slug}-{short_sha}"
    if worktree_path.exists():
        run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
        shutil.rmtree(worktree_path, ignore_errors=True)
    run_git(repo_root, ["worktree", "prune"])
    run_git(repo_root, ["branch", "-D", fix_branch])
    rc_b, _, _ = run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{fix_branch}"])
    if rc_b == 0:
        run_git(repo_root, ["worktree", "prune"])
        run_git(repo_root, ["branch", "-D", fix_branch])

    job_id = f"{slug}-{short_sha}"
    _, new_head_sha, _ = run_git(repo_root, ["rev-parse", "HEAD"])
    new_head_sha = new_head_sha.strip()
    new_short_sha = new_head_sha[:7] if new_head_sha else ""

    with StateLock():
        state = load_state()
        for j in state["jobs"]:
            if j.get("id") == job_id or (j.get("short_sha") == short_sha and is_same_repo_path(j.get("repo_path"), repo_root)):
                j["fixes_applied"] = True
                j["fixes_committed"] = False
                j["fix_branch"] = None
                if new_head_sha:
                    j["applied_commit_sha"] = new_head_sha
                    j["applied_short_sha"] = new_short_sha
                break
        matched_repo_key = next((k for k in state.get("repos", {}) if is_same_repo_path(k, repo_root)), None)
        if matched_repo_key and new_head_sha:
            state["repos"][matched_repo_key]["baseline_sha"] = new_head_sha
            state["repos"][matched_repo_key]["youngest_short_sha"] = new_short_sha
            state["repos"][matched_repo_key]["updated_at"] = now_iso()
        save_state(state)

    report_json = repo_root / ".antigravity" / "audits" / f"review-{short_sha}.json"
    if report_json.exists():
        try:
            r_data = json.loads(report_json.read_text(encoding="utf-8"))
            if isinstance(r_data, dict):
                r_data["fixes_applied"] = True
                r_data["fixes_committed"] = False
                r_data["fix_branch"] = None
                if new_head_sha:
                    r_data["applied_commit_sha"] = new_head_sha
                    r_data["applied_short_sha"] = new_short_sha
                atomic_write_json(report_json, r_data)
        except Exception:
            pass


def apply_fix_branch(repo_root: Path, sha: str, mode: str = "cherry-pick") -> Dict[str, Any]:
    if sha.startswith("fix/watchdog-"):
        sha = sha[len("fix/watchdog-"):]
    if not _is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    info = get_commit_info(repo_root, sha)
    if not info:
        return {"ok": False, "error": f"Could not resolve commit '{sha}' in repository."}
    short_sha = info["short_sha"]
    full_sha = info["sha"]
    fix_branch = f"fix/watchdog-{short_sha}"

    # 0. Guard against in-progress Git operations (merge, cherry-pick, rebase, revert, bisect)
    rc_gd, git_dir_out, _ = run_git(repo_root, ["rev-parse", "--git-dir"])
    if rc_gd == 0 and git_dir_out:
        git_dir = Path(git_dir_out)
        if not git_dir.is_absolute():
            git_dir = (repo_root / git_dir).resolve()
        for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "BISECT_LOG", "rebase-merge", "rebase-apply"):
            if (git_dir / marker).exists():
                return {
                    "ok": False,
                    "error": "Repository has an in-progress Git operation (merge/rebase/cherry-pick). Complete or abort it before applying fixes.",
                }

    # 1. Get active branch name and guard against detached HEAD / self-apply
    _, current_branch, _ = run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    current_branch = current_branch.strip() or "HEAD"
    if current_branch == "HEAD":
        return {
            "ok": False,
            "error": "Repository is in detached HEAD state. Please checkout a branch before applying fixes.",
        }
    if current_branch == fix_branch:
        return {
            "ok": False,
            "error": f"Cannot apply {fix_branch} onto itself. Checkout your target branch first.",
        }

    # 2. Check if the active working tree has uncommitted tracked modifications
    rc_st, st_out, _ = run_git(repo_root, ["status", "--porcelain", "--untracked-files=no"])
    if rc_st == 0 and st_out.strip():
        dirty_lines = [l for l in st_out.splitlines() if not l.strip().endswith(".antigravity/") and ".antigravity/" not in l]
        if dirty_lines:
            return {
                "ok": False,
                "error": "Working tree has uncommitted changes. Please commit or stash your changes before applying fixes.",
                "dirty_files": dirty_lines[:5],
            }

    # 3. Check if fix_branch exists and descends from full_sha
    rc_b, _, _ = run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{fix_branch}"])
    if rc_b != 0:
        return {"ok": False, "error": f"Branch {fix_branch} no longer exists or was already applied."}

    rc_anc, _, _ = run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, fix_branch])
    if rc_anc != 0:
        return {"ok": False, "error": f"Branch {fix_branch} is stale or not based on commit {short_sha}."}

    # 4. Find commits on fix_branch ahead of full_sha
    rc, commits_out, err = run_git(repo_root, ["rev-list", "--reverse", f"{full_sha}..{fix_branch}"])
    if rc != 0 or not commits_out:
        return {"ok": False, "error": f"No fix commits found on {fix_branch} ahead of {short_sha}."}

    commits = [c.strip() for c in commits_out.splitlines() if c.strip()]

    # Verify non-.antigravity files were actually changed and check untracked file collisions
    rc_files, touched_out, _ = run_git(repo_root, ["diff", "--name-only", f"{full_sha}..{fix_branch}"])
    touched_files = [
        f.strip() for f in touched_out.splitlines()
        if f.strip() and not f.strip().startswith(".antigravity/")
    ] if rc_files == 0 else []
    if rc_files == 0 and not touched_files:
        return {"ok": False, "error": f"Branch {fix_branch} contains no source changes outside .antigravity/."}

    rc_untracked, untracked_out, _ = run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
    if rc_untracked == 0 and untracked_out.strip() and touched_files:
        untracked_set = {u.strip() for u in untracked_out.splitlines() if u.strip()}
        collisions = sorted(set(touched_files) & untracked_set)
        if collisions:
            return {
                "ok": False,
                "error": "Untracked working tree files would be overwritten by applying fixes.",
                "conflicting_files": collisions[:5],
            }

    # Check if changes on fix_branch are already present in current_branch
    if _is_fix_branch_applied(repo_root, full_sha, fix_branch):
        _finalize_applied_fix(repo_root, short_sha, fix_branch)
        return {
            "ok": True,
            "branch": current_branch,
            "fix_branch": fix_branch,
            "commits": [],
            "applied_count": 0,
            "message": f"Fix commit(s) from '{fix_branch}' are already fully present in '{current_branch}'.",
        }

    # 5. Apply the commits
    if mode == "merge":
        rc_m, out_m, err_m = run_git(
            repo_root, ["merge", "--no-ff", fix_branch, "-m", f"Merge {fix_branch} [auto-review]"]
        )
        if rc_m != 0:
            run_git(repo_root, ["merge", "--abort"])
            return {"ok": False, "error": f"Merge conflict while merging {fix_branch}: {err_m or out_m}"}
    else:
        rc_cp, out_cp, err_cp = run_git(repo_root, ["cherry-pick"] + commits)
        if rc_cp != 0:
            run_git(repo_root, ["cherry-pick", "--abort"])
            return {
                "ok": False,
                "error": f"Conflict while applying fix commit(s) onto {current_branch}. The operation was safely aborted.",
                "details": err_cp or out_cp,
            }

    # 6. Cleanup worktree/branch and update state.json
    _finalize_applied_fix(repo_root, short_sha, fix_branch)

    return {
        "ok": True,
        "branch": current_branch,
        "fix_branch": fix_branch,
        "commits": commits,
        "applied_count": len(commits),
        "message": f"Successfully applied {len(commits)} fix commit(s) to branch '{current_branch}'.",
    }


def main() -> int:
    cache_ls_env()
    p_common = argparse.ArgumentParser(add_help=False)
    p_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")
    p_common.add_argument("--host", default=argparse.SUPPRESS, choices=["", "auto", "antigravity"], help="Host environment")

    parser = argparse.ArgumentParser(description="Antigravity Watchdog Controller", parents=[p_common])
    parser.set_defaults(json=False, host="antigravity")
    sub = parser.add_subparsers(dest="cmd")

    p_status = sub.add_parser("status", help="Show Watchdog status and jobs", parents=[p_common])
    p_status.add_argument("--repo", default="", help="Optional repository path filter")

    p_mark = sub.add_parser("mark-running", help="Record the agent running an audit", parents=[p_common])
    p_mark.add_argument("--job-id", required=True)
    p_mark.add_argument("--conversation-id", default="")
    p_mark.add_argument("--failed", default="", help="Why the agent could not start; marks the audit interrupted")

    p_sync = sub.add_parser(
        "sync",
        aliases=["git-state", "git_state"],
        help="Scan git history across workspace & nested repos and resolve the youngest commit",
        parents=[p_common],
    )
    p_sync.add_argument("--repo", action="append", default=[], help="Workspace or repository path(s) to sync")

    p_prep = sub.add_parser("prepare", help="Prepare isolated Git worktree for a commit", parents=[p_common])
    p_prep.add_argument("--repo", required=True)
    p_prep.add_argument("--sha", default="YOUNGEST")
    p_prep.add_argument("--reset", action="store_true", help="Reset existing worktree to target commit")

    p_queue = sub.add_parser(
        "queue",
        aliases=["queue-commit"],
        help="Queue a commit for Watchdog review",
        parents=[p_common],
    )
    p_queue.add_argument("--repo", required=True)
    p_queue.add_argument("--sha", default="YOUNGEST")
    p_queue.add_argument("--base-sha", default="")
    p_queue.add_argument("--comment", default="", help="Optional user comment or focus note for the audit")
    p_queue.add_argument("--notes", dest="comment", default="", help="Optional user comment or focus note (alias for --comment)")
    p_queue.add_argument("--no-dispatch", action="store_true")
    p_queue.add_argument("--force", action="store_true")

    p_comp = sub.add_parser("complete", help="Mark a Watchdog review job complete", parents=[p_common])
    p_comp.add_argument("--repo", required=True)
    p_comp.add_argument("--sha", default="")
    p_comp.add_argument("--verdict", default="PASS")
    p_comp.add_argument("--summary", default="Audit completed.")
    p_comp.add_argument("--bugs-count", type=int, default=0)
    p_comp.add_argument("--fixes-committed", default="false")

    p_apply = sub.add_parser("apply-fix", help="Cherry-pick or merge a fix branch into current branch", parents=[p_common])
    p_apply.add_argument("--repo", required=True)
    p_apply.add_argument("--sha", required=True)
    p_apply.add_argument("--mode", choices=["cherry-pick", "merge"], default="cherry-pick")

    p_disp = sub.add_parser("dispatch", help="Dispatch a queued Watchdog review job", parents=[p_common])
    p_disp.add_argument("--job-id", default="", help="Specific job ID to dispatch")

    p_base = sub.add_parser("init-baseline", help="Initialize baseline commit SHA for a repository", parents=[p_common])
    p_base.add_argument("--repo", required=True)

    # Next Steps commands
    p_ns = sub.add_parser(
        "next-steps",
        aliases=["synthesize"],
        help="Synthesize up to 4 structured /plan proposals for repository",
        parents=[p_common],
    )
    p_ns.add_argument("--repo", required=True)
    p_ns.add_argument("--force", action="store_true")

    p_disp_ns = sub.add_parser("dispatch-synthesis", help="Dispatch an on-demand agent to synthesize next steps", parents=[p_common])
    p_disp_ns.add_argument("--repo", required=True)

    p_chk_ns = sub.add_parser("check-synthesis", help="Check status of next steps synthesis and return proposals", parents=[p_common])
    p_chk_ns.add_argument("--repo", required=True)

    p_cmp_ns = sub.add_parser("complete-synthesis", help="Mark next steps synthesis as completed", parents=[p_common])
    p_cmp_ns.add_argument("--repo", required=True)

    p_cancel_ns = sub.add_parser("cancel-synthesis", help="Cancel / stop ongoing next steps synthesis", parents=[p_common])
    p_cancel_ns.add_argument("--repo", required=True)

    p_goal = sub.add_parser(
        "goal",
        aliases=["get-goal", "set-goal"],
        help="Get or set project goal",
        parents=[p_common],
    )
    p_goal.add_argument("repo_pos", nargs="?", default="", help="Optional repository path positional")
    p_goal.add_argument("--repo", default="")
    p_goal.add_argument("--set", dest="set_goal", default="")
    p_goal.add_argument("--goal", dest="set_goal", default="", help="Set project goal (alias for --set)")
    p_goal.add_argument("--clear", action="store_true")
    p_goal.add_argument("--refresh", action="store_true", help="Review codebase & update project goal")

    p_conv = sub.add_parser("conversations", help="List Antigravity conversations associated with repository", parents=[p_common])
    p_conv.add_argument("--repo", required=True)

    p_trans = sub.add_parser("transcript", help="Get recent user requests from a conversation transcript", parents=[p_common])
    p_trans.add_argument("--conversation-id", required=True)
    p_trans.add_argument("--limit", type=int, default=5)

    p_exec = sub.add_parser("execute-plan", help="Launch or prepare agent prompt for an approved next step plan", parents=[p_common])
    p_exec.add_argument("--repo", required=True)
    p_exec.add_argument("--plan-id", required=True)
    p_exec.add_argument("--no-spawn", action="store_true", help="Do not spawn a background worker when called from an active foreground chat")

    p_prune = sub.add_parser("prune", help="Prune abandoned Git worktrees older than max-age-hours", parents=[p_common])
    p_prune.add_argument("--max-age-hours", type=float, default=48.0)

    p_cancel_exec = sub.add_parser("cancel-execution", help="Cancel / stop an ongoing next step plan execution", parents=[p_common])
    p_cancel_exec.add_argument("--repo", required=True)
    p_cancel_exec.add_argument("--plan-id", required=True)

    p_mark_exec = sub.add_parser("mark-execution-running", help="Mark a next step plan execution as running", parents=[p_common])
    p_mark_exec.add_argument("--repo", required=True)
    p_mark_exec.add_argument("--plan-id", required=True)
    p_mark_exec.add_argument("--conversation-id", default="")

    p_rec_exec = sub.add_parser("reconcile-executions", help="Reconcile plan executions against active conversations and commits", parents=[p_common])
    p_rec_exec.add_argument("--repo", required=True)

    p_continue = sub.add_parser("continue-job", help="Resume an interrupted audit job or complete if report exists", parents=[p_common])
    p_continue.add_argument("--job-id", default="")
    p_continue.add_argument("--repo", default="")
    p_continue.add_argument("--sha", default="")

    p_reconcile = sub.add_parser("reconcile-jobs", help="Reconcile running/interrupted jobs against disk audit reports", parents=[p_common])
    p_reconcile.add_argument("--repo", default="")

    p_sc = sub.add_parser("send-comment", help="Send comment/note to an in-progress audit job", parents=[p_common])
    p_sc.add_argument("--repo", default="")
    p_sc.add_argument("--comment", required=True)
    p_sc.add_argument("--job-id", default="")

    args, _ = parser.parse_known_args()
    if getattr(args, "host", "") in ("antigravity", "auto"):
        os.environ["WATCHDOG_HOST"] = args.host

    def _require_git_root(repo_arg: str) -> Optional[Path]:
        resolved_root = resolve_git_root(repo_arg)
        if not resolved_root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {repo_arg}"}, indent=2))
            return None
        return resolved_root

    if args.cmd == "send-comment":
        root = resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        res = send_comment_to_running_audit(repo_root=root, comment=args.comment, job_id=getattr(args, "job_id", ""))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "continue-job":
        root = resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        res = continue_job(repo_root=root, sha=getattr(args, "sha", ""), job_id=getattr(args, "job_id", ""))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "reconcile-jobs":
        root = resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        jobs = reconcile_jobs(root)
        print(json.dumps({"ok": True, "count": len(jobs), "jobs": jobs}, indent=2))
        return 0

    if args.cmd in ("sync", "git-state", "git_state"):
        res = sync_git_history(args.repo or [])
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "mark-running":
        with StateLock():
            state = load_state()
            job = next((j for j in state.get("jobs", []) if j.get("id") == args.job_id), None)
            if job:
                if args.failed:
                    job["status"] = "interrupted"
                    job["summary"] = f"The audit agent could not start: {args.failed}"
                else:
                    job["status"] = "running"
                    if not job.get("started_at"):
                        job["started_at"] = now_iso()
                    job["conversation_id"] = args.conversation_id
                    job["summary"] = "Autonomous Watchdog review in progress…"
                save_state(state)
        print(json.dumps({"ok": bool(job)}, indent=2))
        return 0 if job else 1

    if args.cmd == "status" or not args.cmd:
        root = resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        reconcile_jobs(root)
        state = load_state()
        if root:
            state["jobs"] = [j for j in state["jobs"] if is_same_repo_path(j.get("repo_path"), root)]
        if getattr(args, "json", False):
            print(json.dumps(state, indent=2))
        else:
            print("Watchdog Status: ACTIVE")
            print(f"Auto-Dispatch:      {state.get('auto_dispatch', True)}")
            print(f"Tracked Repos:      {len(state.get('repos', {}))}")
            print(f"Jobs ({len(state.get('jobs', []))}):")
            for j in state.get("jobs", [])[:10]:
                st_label = str(j.get("status") or "queued").upper()
                r_name = j.get("repo_name") or Path(str(j.get("repo_path") or "")).name or "repo"
                s_sha = j.get("short_sha") or (str(j.get("sha") or "")[:7]) or "?"
                v_label = j.get("verdict") or "PENDING"
                c_msg = j.get("commit_msg") or ""
                print(f"  - [{st_label}] {r_name} @ {s_sha} ({v_label}): {c_msg}")
        return 0

    if args.cmd == "prepare":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        try:
            wt_path, fix_branch, report_path = prepare_worktree(root, args.sha, reset=bool(getattr(args, "reset", False)))
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(
            json.dumps(
                {
                    "ok": True,
                    "repo_path": str(root),
                    "worktree_path": str(wt_path),
                    "fix_branch": fix_branch,
                    "report_path": str(report_path),
                },
                indent=2,
            )
        )
        return 0

    if args.cmd in ("queue", "queue-commit"):
        root = resolve_git_root(args.repo)
        if not root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {args.repo}"}))
            return 1
        job = queue_commit(
            root,
            sha=args.sha,
            base_sha=args.base_sha,
            dispatch_now=not args.no_dispatch,
            force=args.force,
            user_comment=getattr(args, "comment", ""),
        )
        if not job:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "skipped": True,
                        "reason": "Commit skipped (tag, docs-only, or already queued).",
                    }
                )
            )
            return 0
        if job.get("already_running"):
            print(
                json.dumps(
                    {
                        "ok": True,
                        "already_running": True,
                        "job": job,
                        "shortSha": job.get("short_sha"),
                        "message": f"An audit for commit {job.get('short_sha')} is already running. Double auditing prevented.",
                    },
                    indent=2,
                )
            )
            return 0
        job["prompt"] = build_watchdog_prompt(job)
        print(json.dumps({"ok": True, "job": job}, indent=2))
        return 0

    if args.cmd == "complete":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        target_sha = args.sha
        if not target_sha:
            with StateLock():
                state = load_state()
                for j in state.get("jobs", []):
                    if is_same_repo_path(j.get("repo", "") or j.get("repo_path", ""), str(root)) and j.get("status") in ("running", "dispatched", "queued"):
                        target_sha = j.get("sha") or j.get("commit_sha") or j.get("short_sha") or ""
                        if target_sha:
                            break
            if not target_sha:
                _, head_sha, _ = run_git(root, ["rev-parse", "HEAD"])
                target_sha = head_sha.strip()
        fixes_bool = str(args.fixes_committed).lower() in ("true", "1", "yes")
        try:
            res = complete_job(
                root,
                sha=target_sha,
                verdict=args.verdict,
                summary=args.summary,
                bugs_count=args.bugs_count,
                fixes_committed=fixes_bool,
            )
        except Exception as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
            return 1
        print(json.dumps({"ok": True, "result": res}, indent=2))
        return 0

    if args.cmd == "apply-fix":
        root = resolve_git_root(args.repo)
        if not root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {args.repo}"}))
            return 1
        res = apply_fix_branch(root, args.sha, mode=args.mode)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dispatch":
        with StateLock():
            state = load_state()
            job = None
            if args.job_id:
                for j in state.get("jobs", []):
                    if j.get("id") == args.job_id:
                        job = j
                        break
            elif state.get("jobs"):
                for j in state.get("jobs", []):
                    if j.get("status") == "queued":
                        job = j
                        break
            if not job:
                print(json.dumps({"ok": False, "error": "No matching job found to dispatch."}))
                return 1

        dispatched = spawn_detached_agent(job)
        if dispatched:
            with StateLock():
                state = load_state()
                for j in state.get("jobs", []):
                    if j.get("id") == job["id"]:
                        j["status"] = "running"
                        j["started_at"] = now_iso()
                        j["summary"] = "Autonomous Watchdog review in progress…"
                        break
                save_state(state)
            print(json.dumps({"ok": True, "job_id": job["id"], "dispatched": True}))
            return 0
        else:
            with StateLock():
                state = load_state()
                for j in state.get("jobs", []):
                    if j.get("id") == job["id"]:
                        j["status"] = "interrupted"
                        j["error"] = "Failed to launch background auditor process."
                        j["summary"] = "Background auditor failed to start."
                        break
                save_state(state)
            print(json.dumps({"ok": False, "error": "Failed to spawn agent conversation."}))
            return 1

    if args.cmd == "init-baseline":
        root = resolve_git_root(args.repo)
        if not root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {args.repo}"}))
            return 1
        youngest, _ = get_youngest_commit(root, limit=3)
        if not youngest:
            print(json.dumps({"ok": False, "error": "Repository has no commits yet."}))
            return 1
        with StateLock():
            state = load_state()
            state.setdefault("repos", {})[str(root)] = {
                "name": root.name,
                "baseline_sha": youngest["sha"],
                "updated_at": now_iso(),
            }
            save_state(state)
        print(json.dumps({"ok": True, "repo": str(root), "baseline_sha": youngest["sha"]}))
        return 0

    if args.cmd in ("next-steps", "synthesize"):
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = synthesize_next_steps(root, force=args.force)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dispatch-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = dispatch_synthesis_agent(root)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "check-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = check_synthesis_status(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "complete-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = complete_synthesis(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cancel-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = cancel_synthesis(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd in ("goal", "get-goal", "set-goal"):
        repo_arg = args.repo or args.repo_pos or "."
        root = resolve_git_root(repo_arg) or Path(repo_arg).resolve()
        if not root.exists() or not root.is_dir():
            print(json.dumps({"ok": False, "error": f"Repository directory not found: {repo_arg}"}, indent=2))
            return 1
        if args.cmd == "set-goal" and not (args.set_goal or args.clear or args.refresh):
            print(json.dumps({"ok": False, "error": "set-goal requires --goal <text> (or --clear / --refresh)."}, indent=2))
            return 1
        if args.refresh:
            res = refresh_project_goal(root)
        elif args.clear:
            res = clear_goal_override(root)
        elif args.set_goal:
            res = save_goal_override(root, args.set_goal)
        else:
            res = load_goal(root)
        print(json.dumps({"ok": True, "goal": res}, indent=2))
        return 0

    if args.cmd == "conversations":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        convs = get_project_conversations(root)
        print(json.dumps({"ok": True, "repo": str(root), "count": len(convs), "conversations": convs}, indent=2))
        return 0

    if args.cmd == "transcript":
        reqs = get_conversation_user_requests(args.conversation_id, limit=args.limit)
        print(json.dumps({"ok": True, "conversationId": args.conversation_id, "requests": reqs}, indent=2))
        return 0

    if args.cmd == "execute-plan":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = execute_plan_in_agent(root, args.plan_id, spawn_agent=not getattr(args, "no_spawn", False))
        print(json.dumps(res, indent=2))
        return 0 if (res.get("ok") or res.get("alreadyRunning")) else 1

    if args.cmd == "prune":
        res = prune_stale_worktrees(max_age_hours=float(getattr(args, "max_age_hours", 48.0)))
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cancel-execution":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = cancel_execution(root, args.plan_id)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "mark-execution-running":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        conv_id = getattr(args, "conversation_id", "") or None
        res = mark_execution_running(root, args.plan_id, conv_id)
        print(json.dumps({"ok": True, "execution": res}, indent=2))
        return 0

    if args.cmd == "reconcile-executions":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = reconcile_executions(root)
        print(json.dumps(res, indent=2))
        return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
