"""AgentAPI process invocation, transcript inspection, and conversation tracking."""

import datetime
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from watchdog import state as _state
from watchdog import git_ops as _git_ops

def _resolve_agentapi_bin(env: Dict[str, str]) -> Optional[str]:
    """Resolve the Antigravity agentapi binary across platforms and runtime contexts."""
    exe_name = "agentapi.exe" if sys.platform == "win32" else "agentapi"
    candidates = [
        env.get("ANTIGRAVITY_AGENTAPI_EXE", "").strip(),
        str(_state.APP_DATA_DIR / "bin" / exe_name),
        str(_state.APP_DATA_DIR / "bin" / "agentapi"),
        shutil.which("agentapi", path=env.get("PATH")) or "",
        str(_state.AGENTAPI_DEFAULT),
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
    env = _state.get_cached_ls_env()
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
    target_log = log_file or (_state.LOGS_DIR / "agentapi.log")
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
                _state.ensure_dirs()
                with open(target_log, "a", encoding="utf-8") as lf:
                    lf.write(f"\n[{_state.now_iso()}] agentapi {' '.join(subcmd_args[:2])} rc={proc.returncode}\n")
                    if log_file is not None and proc.stdout:
                        lf.write(f"STDOUT:\n{proc.stdout}\n")
                    if proc.stderr:
                        lf.write(f"STDERR:\n{proc.stderr}\n")
            except Exception:
                pass
        return proc
    except Exception as exc:
        try:
            _state.ensure_dirs()
            with open(target_log, "a", encoding="utf-8") as lf:
                lf.write(f"[{_state.now_iso()}] Failed to invoke agentapi ({' '.join(subcmd_args[:2])}): {exc}\n")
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
    return [_git_ops._normalize_path_str(u) for u in raw_list if _git_ops._normalize_path_str(u)]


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
    repo_norm = _git_ops._normalize_path_str(repo_resolved)
    repo_name = repo_root.name

    parent_dir = repo_resolved.parent
    parent_norm = ""
    if (
        parent_dir
        and parent_dir != repo_resolved
        and parent_dir != _state.HOME
        and parent_dir != Path("/")
        and (parent_dir / repo_root.name).resolve() == repo_resolved
    ):
        parent_norm = _git_ops._normalize_path_str(parent_dir)

    conversations: List[Dict[str, Any]] = []
    seen_ids = set()

    if not _state.CONVERSATION_SUMMARIES_DB.exists():
        return conversations

    # Find project IDs from ~/.gemini/config/projects
    matched_project_ids = set()
    if _state.PROJECTS_DIR.exists():
        try:
            for pfile in _state.PROJECTS_DIR.glob("*.json"):
                try:
                    pdata = json.loads(pfile.read_text(encoding="utf-8"))
                    pid = pdata.get("id") or pfile.stem
                    resources = pdata.get("projectResources", {}).get("resources", [])
                    for res in resources:
                        f_uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri") or ""
                        uri_norm = _git_ops._normalize_path_str(f_uri)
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
        db_uri = f"{_state.CONVERSATION_SUMMARIES_DB.resolve().as_uri()}?mode=ro"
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
                conv_dir = _state._resolve_brain_conv_dir(cid)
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
        conv_dir = _state._resolve_brain_conv_dir(conv_id)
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
                    req_text = _state.redact_sensitive_text(req_text)[:600].strip()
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


def is_conversation_active(conv_id: str, max_age_seconds: int = 900) -> bool:
    """
    Check if an Antigravity subagent conversation is actively running.
    Inspects transcript log in ~/.gemini/antigravity/brain/<conv_id>/.system_generated/logs/transcript.jsonl
    """
    if not conv_id:
        return False
    if conv_id == "foreground-agent":
        return True

    conv_dir = _state._resolve_brain_conv_dir(conv_id)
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
    with _state.StateLock():
        st = _state.load_state()
        if _update_active_convs_in_state(st, conv_id, True):
            _state.save_state(st)


def remove_active_conversation(conv_id: str) -> None:
    if not conv_id:
        return
    with _state.StateLock():
        st = _state.load_state()
        if _update_active_convs_in_state(st, conv_id, False):
            _state.save_state(st)


def find_watchdog_conversation_for_job(job: Dict[str, Any]) -> Optional[str]:
    """
    Search recent conversations in BRAIN_DIR for a Watchdog session for this job's commit.
    """
    short_sha = job.get("short_sha") or (job.get("sha") or "")[:7]
    if not short_sha or not _state.BRAIN_DIR.exists():
        return None

    try:
        dirs = sorted([d for d in _state.BRAIN_DIR.iterdir() if d.is_dir() and d.name != "tempmediaStorage"], key=lambda d: d.stat().st_mtime, reverse=True)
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


def find_conversation_for_plan(plan_id: str, plan_title: str) -> Optional[str]:
    if not _state.BRAIN_DIR.exists():
        return None
    clean_id = str(plan_id or "").strip().lstrip("#")
    id_patterns = [f"prop-{clean_id}", f"plan-{clean_id}", f"plan {clean_id}", f"Plan {clean_id}"]
    if len(clean_id) >= 4:
        id_patterns.append(clean_id)
    try:
        dirs = sorted([d for d in _state.BRAIN_DIR.iterdir() if d.is_dir()], key=lambda d: d.stat().st_mtime, reverse=True)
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

