"""Watchdog audit job scheduling, reconciliation, continuation, comments, and fix application."""

import datetime
import json
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from watchdog import state as _state
from watchdog import git_ops as _git_ops
from watchdog import agent as _agent
from watchdog import next_steps as _next_steps

def inspect_repo_details(repo_root: Path) -> Optional[Dict[str, Any]]:
    youngest, recent = _git_ops.get_youngest_commit(repo_root, limit=12)
    rc_b, branch, _ = _git_ops.run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_name = branch if rc_b == 0 and branch else "HEAD"
    rc_fb, fb_out, _ = _git_ops.run_git(repo_root, ["branch", "--list", "fix/watchdog-*", "--format=%(refname:short)"])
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

    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
    proposals_file = ns_dir / "proposals.json"
    proposals = []
    conversations_count = 0
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            proposals = _next_steps._normalize_proposals_list(p_data.get("proposals", []), repo_root)
            conversations_count = int((p_data.get("intelligence") or {}).get("conversationsAnalyzed", 0))
        except Exception:
            pass

    rec_res = _next_steps.reconcile_executions(repo_root)
    executions = rec_res.get("executions", {}) if isinstance(rec_res, dict) else {}
    for p in proposals:
        p_id = p.get("id")
        if p_id and p_id in executions:
            p["execution"] = executions[p_id]

    goal_data = _next_steps.load_goal(repo_root)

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
    state_snapshot = _state.load_state()
    effective_ws_paths = list(workspace_paths or [])

    # If no workspace paths were provided, discover active Antigravity workspaces
    if not effective_ws_paths and _state.PROJECTS_DIR.exists():
        try:
            for pfile in sorted(_state.PROJECTS_DIR.glob("*.json"), key=lambda f: f.stat().st_mtime, reverse=True)[:5]:
                try:
                    pdata = json.loads(pfile.read_text(encoding="utf-8"))
                    for res in pdata.get("projectResources", {}).get("resources", []):
                        raw_uri = res.get("folderUri") or (res.get("gitFolder") or {}).get("folderUri")
                        cp = _git_ops.clean_repo_path(raw_uri)
                        if (
                            cp
                            and cp.exists()
                            and cp != _state.HOME.resolve()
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
        for r in _git_ops.discover_git_roots(wp):
            requested_roots.add(str(r))
            if str(r) not in seen_roots:
                seen_roots.add(str(r))
                discovered_roots.append(r)

    for tracked_path in list(state_snapshot.get("repos", {}).keys()):
        for r in _git_ops.discover_git_roots(tracked_path):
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
                "updated_at": _state.now_iso(),
            }
        else:
            new_repos_state[rpath] = {
                "name": d["repoName"],
                "baseline_sha": "",
                "youngest_short_sha": "",
                "youngest_subject": "No commits yet",
                "youngest_committed_at": "",
                "updated_at": _state.now_iso(),
            }

    for old_rpath in list(state_snapshot.get("repos", {}).keys()):
        norm_old = str(old_rpath).replace("\\", "/").rstrip("/")
        if any(
            d["repoPath"] != old_rpath and (
                str(d["repoPath"]).replace("\\", "/").rstrip("/").startswith(norm_old + "/")
            )
            for d in repo_details
        ):
            info = _git_ops.get_commit_info(Path(old_rpath), "HEAD")
            if not info or info.get("is_empty_tree"):
                empty_wrapper_paths.add(old_rpath)

    if empty_wrapper_paths:
        repo_details = [
            d for d in repo_details
            if not any(_git_ops.is_same_repo_path(d["repoPath"], ep) for ep in empty_wrapper_paths)
        ]

    # Check fix branches outside lock so git subprocesses don't hold StateLock
    applied_fix_job_ids = set()
    delete_fix_branches: List[Tuple[Path, str]] = []
    for j in state_snapshot.get("jobs", []):
        if j.get("fixes_committed") and j.get("fix_branch") and not j.get("fixes_applied"):
            jr_path = Path(j.get("repo_path", ""))
            fb = j["fix_branch"]
            if jr_path.exists():
                rc_fb, _, _ = _git_ops.run_git(jr_path, ["rev-parse", "--verify", f"refs/heads/{fb}"])
                if rc_fb != 0:
                    applied_fix_job_ids.add(j.get("id"))
                    continue
                base_sha_for_job = str(j.get("sha") or "")
                if not base_sha_for_job and fb.startswith("fix/watchdog-"):
                    base_sha_for_job = fb[len("fix/watchdog-"):]
                if base_sha_for_job and _git_ops._is_fix_branch_applied(jr_path, base_sha_for_job, fb):
                    applied_fix_job_ids.add(j.get("id"))
                    _, cur_branch, _ = _git_ops.run_git(jr_path, ["rev-parse", "--abbrev-ref", "HEAD"])
                    if cur_branch.strip() != fb:
                        delete_fix_branches.append((jr_path, fb))
    for jr_path, fb in delete_fix_branches:
        _git_ops.run_git(jr_path, ["branch", "-D", fb])

    with _state.StateLock():
        state = _state.load_state()
        if empty_wrapper_paths:
            state["jobs"] = [
                j for j in state.get("jobs", [])
                if not any(_git_ops.is_same_repo_path(j.get("repo_path"), ep) for ep in empty_wrapper_paths)
            ]

        for j in state.get("jobs", []):
            reconcile_job(j, state)
            if j.get("id") in applied_fix_job_ids and j.get("fixes_committed") and not j.get("fixes_applied"):
                j["fixes_applied"] = True
                j["fixes_committed"] = False
                j["fix_branch"] = None

        _agent._prune_stale_active_convs(state)
        prev_repos = state.get("repos", {})
        merged_repos = dict(new_repos_state)
        if isinstance(prev_repos, dict):
            for rpath, entry in merged_repos.items():
                prev_entry = prev_repos.get(rpath) or next(
                    (v for k, v in prev_repos.items() if _git_ops.is_same_repo_path(k, rpath)),
                    None,
                )
                if isinstance(prev_entry, dict):
                    if prev_entry.get("pending_sha"):
                        entry["pending_sha"] = prev_entry["pending_sha"]
                    if prev_entry.get("pending_base_sha"):
                        entry["pending_base_sha"] = prev_entry["pending_base_sha"]
            for prev_k, prev_v in prev_repos.items():
                if any(_git_ops.is_same_repo_path(prev_k, ep) for ep in empty_wrapper_paths):
                    continue
                if any(_git_ops.is_same_repo_path(prev_k, mk) for mk in merged_repos):
                    continue
                clean_prev = _git_ops.clean_repo_path(prev_k)
                if clean_prev and clean_prev.exists():
                    merged_repos[prev_k] = prev_v
        state["repos"] = merged_repos
        _state.save_state(state)

    best_repo = repo_details[0] if repo_details else None
    return {
        "ok": True,
        "syncedAt": _state.now_iso(),
        "bestRepo": best_repo,
        "youngestCommit": best_repo["youngestCommit"] if best_repo else None,
        "recentCommits": best_repo["recentCommits"] if best_repo else [],
        "activeRepos": repo_details,
        "prunedWrapperRepos": list(empty_wrapper_paths),
    }


def build_watchdog_prompt(job: Dict[str, Any]) -> str:
    repo_path = job["repo_path"]
    sha = job["sha"]
    short_sha = job["short_sha"]
    base_sha = _git_ops.resolve_base_sha(Path(repo_path), sha, job.get("base_sha") or "")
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

    ctl_script_path = str(_state.CTL_SCRIPT_PATH)
    return f"""[WATCHDOG-SESSION]
You are the **Autonomous Code & Visual Watchdog** reviewing a newly committed change.

First, read your operating skill instructions using `read_file`:
`{_state.SKILL_PATH}`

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
    log_file = _state.LOGS_DIR / f"agent-{job['id']}.log"
    target_cwd = Path(job["worktree_path"]) if Path(job["worktree_path"]).exists() else Path(job["repo_path"])

    proc = _agent.invoke_agentapi(
        ["new-conversation", f"--title={title}", prompt],
        cwd=target_cwd,
        timeout=10,
        log_file=log_file,
    )
    if proc is not None and proc.returncode == 0:
        conv_id = None
        try:
            data = json.loads(proc.stdout)
            conv_id = _agent.extract_conversation_id(data)
        except Exception:
            pass
        if conv_id:
            job["conversation_id"] = conv_id
            with _state.StateLock():
                st = _state.load_state()
                _agent._update_active_convs_in_state(st, conv_id, True)
                for j in st.get("jobs", []):
                    if j["id"] == job["id"]:
                        j["conversation_id"] = conv_id
                        break
                _state.save_state(st)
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
        info, _ = _git_ops.get_youngest_commit(repo_root, limit=5)
    elif not _state._is_safe_git_rev(sha):
        return None
    else:
        info = _git_ops.get_commit_info(repo_root, sha)
    if not info:
        return None

    full_sha = info["sha"]
    short_sha = info["short_sha"]
    msg_full = f"{info['subject']}\n{info.get('body', '')}"
    reconcile_jobs(repo_root)

    if not force and any(tag in msg_full for tag in _state.SKIP_TAGS):
        return None

    slug = _git_ops.repo_slug(repo_root)
    job_id = f"{slug}-{short_sha}"
    repo_key = str(repo_root)

    # Phase 1: Quick state check under lock (no heavy git subprocesses)
    with _state.StateLock():
        state = _state.load_state()
        running_job = next(
            (
                j for j in state.get("jobs", [])
                if _git_ops.is_same_repo_path(j.get("repo_path"), repo_key) and j.get("status") in ("running", "queued")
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
            repo_meta["updated_at"] = _state.now_iso()
            _state.save_state(state)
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
        with _state.StateLock():
            state = _state.load_state()
            state.setdefault("repos", {})[repo_key] = {
                "name": repo_root.name,
                "baseline_sha": full_sha,
                "updated_at": _state.now_iso(),
            }
            _state.save_state(state)
        if user_comment:
            send_comment_to_job(existing_job, user_comment)
        return existing_job

    # Phase 2: Slow git checks & worktree preparation outside StateLock
    if not force and skip_docs:
        if _git_ops.is_docs_only_commit(repo_root, full_sha, base_sha or info.get("parent_sha", "")):
            with _state.StateLock():
                state = _state.load_state()
                state.setdefault("repos", {})[repo_key] = {
                    "name": repo_root.name,
                    "baseline_sha": full_sha,
                    "updated_at": _state.now_iso(),
                }
                _state.save_state(state)
            return None

    worktree_path, fix_branch, report_path = _git_ops.prepare_worktree(repo_root, full_sha)
    resolved_base = _git_ops.resolve_base_sha(repo_root, full_sha, base_sha or info.get("parent_sha", ""))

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
        "queued_at": _state.now_iso(),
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
    with _state.StateLock():
        state = _state.load_state()
        running_job = next(
            (
                j for j in state.get("jobs", [])
                if _git_ops.is_same_repo_path(j.get("repo_path"), repo_key) and j.get("status") in ("running", "queued")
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
                "updated_at": _state.now_iso(),
            }
            auto_dispatch = state.get("auto_dispatch", True)
            _state.save_state(state)

    if raced_running is not None:
        if user_comment.strip():
            send_comment_to_job(raced_running, user_comment.strip())
        raced_running["already_running"] = True
        return raced_running

    should_dispatch = dispatch_now and auto_dispatch
    if should_dispatch:
        dispatched = spawn_detached_agent(job)
        if dispatched:
            with _state.StateLock():
                state = _state.load_state()
                for j in state["jobs"]:
                    if j["id"] == job_id:
                        j["status"] = "running"
                        j["started_at"] = _state.now_iso()
                        j["summary"] = "Autonomous Watchdog review in progress…"
                        break
                _state.save_state(state)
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
    if not _state._is_safe_git_rev(sha):
        raise ValueError(f"Invalid commit revision: {sha}")
    info = _git_ops.get_commit_info(repo_root, sha)
    short_sha = info["short_sha"] if info else sha[:7]
    full_sha = info["sha"] if info else sha
    slug = _git_ops.repo_slug(repo_root)
    job_id = f"{slug}-{short_sha}"

    verdict = str(verdict or "PASS").strip().upper()
    if verdict not in ("PASS", "FIXED_ON_BRANCH", "NEEDS_ATTENTION"):
        verdict = "NEEDS_ATTENTION"

    worktree_path = _state.WORKTREES_DIR / f"{slug}-{short_sha}"
    fix_branch = f"fix/watchdog-{short_sha}"
    audits_dir = repo_root / ".antigravity" / "audits"
    audits_dir.mkdir(parents=True, exist_ok=True)
    report_md = audits_dir / f"review-{short_sha}.md"
    report_json = audits_dir / f"review-{short_sha}.json"

    actual_commits_ahead = 0
    if worktree_path.exists():
        rc_anc, _, _ = _git_ops.run_git(worktree_path, ["merge-base", "--is-ancestor", full_sha, "HEAD"])
        rc_wt, wt_ahead, _ = _git_ops.run_git(worktree_path, ["rev-list", "--count", f"{full_sha}..HEAD"])
        if rc_anc == 0 and rc_wt == 0 and wt_ahead.isdigit() and int(wt_ahead) > 0:
            actual_commits_ahead = max(actual_commits_ahead, int(wt_ahead))
            _, wt_head_sha, _ = _git_ops.run_git(worktree_path, ["rev-parse", "HEAD"])
            if wt_head_sha.strip():
                _git_ops.run_git(repo_root, ["branch", "-f", fix_branch, wt_head_sha.strip()])

    rc_b_anc, _, _ = _git_ops.run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, fix_branch])
    rc, ahead_out, _ = _git_ops.run_git(repo_root, ["rev-list", "--count", f"{full_sha}..{fix_branch}"])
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
            _git_ops.run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
            shutil.rmtree(worktree_path, ignore_errors=True)
        _git_ops.run_git(repo_root, ["branch", "-D", fix_branch])

    result_payload = {
        "id": job_id,
        "repo_path": str(repo_root),
        "repo_name": repo_root.name,
        "sha": full_sha,
        "short_sha": short_sha,
        "completed_at": _state.now_iso(),
        "status": "completed",
        "verdict": verdict,
        "summary": summary,
        "bugs_count": bugs_count,
        "fixes_committed": has_branch_commits,
        "fix_branch": fix_branch if has_branch_commits else None,
        "report_path": str(report_md),
    }
    _state.atomic_write_json(report_json, result_payload)

    next_pending_sha = ""
    next_pending_base = ""
    with _state.StateLock():
        state = _state.load_state()
        matched = False
        for j in state["jobs"]:
            if j["id"] == job_id or (j.get("short_sha") == short_sha and _git_ops.is_same_repo_path(j.get("repo_path"), repo_root)):
                j["status"] = "completed"
                j["completed_at"] = result_payload["completed_at"]
                j["verdict"] = verdict
                j["summary"] = summary
                j["bugs_count"] = bugs_count
                j["fixes_committed"] = has_branch_commits
                j["fix_branch"] = result_payload["fix_branch"]
                j["report_path"] = result_payload["report_path"]
                matched = True
                _agent._update_active_convs_in_state(state, j.get("conversation_id") or "", False)
                break
        if not matched:
            state["jobs"].insert(
                0,
                {
                    **result_payload,
                    "commit_msg": info["subject"] if info else "",
                    "queued_at": _state.now_iso(),
                    "worktree_path": str(worktree_path),
                },
            )
        repo_meta = next((v for k, v in state.get("repos", {}).items() if _git_ops.is_same_repo_path(k, repo_root)), None)
        if isinstance(repo_meta, dict) and repo_meta.get("pending_sha"):
            cand_sha = str(repo_meta.pop("pending_sha", "")).strip()
            cand_base = str(repo_meta.pop("pending_base_sha", "")).strip()
            if cand_sha and cand_sha != full_sha:
                next_pending_sha = cand_sha
                next_pending_base = cand_base or full_sha
        _state.save_state(state)

    try:
        _git_ops.prune_stale_worktrees(max_age_hours=48.0)
    except Exception:
        pass

    if next_pending_sha:
        try:
            queue_commit(repo_root, sha=next_pending_sha, base_sha=next_pending_base, dispatch_now=True)
        except Exception:
            pass

    return result_payload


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
            _agent._update_active_convs_in_state(state, cid, active_flag)
        elif active_flag:
            _agent.track_active_conversation(cid)
        else:
            _agent.remove_active_conversation(cid)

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
            j["completed_at"] = r_data.get("completed_at") or _state.now_iso()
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
                slug = _git_ops.repo_slug(repo_root)
                worktree_path = Path(j.get("worktree_path")) if j.get("worktree_path") and Path(j.get("worktree_path")).exists() else (_state.WORKTREES_DIR / f"{slug}-{short_sha}")
                has_commits = False
                if worktree_path.exists():
                    rc_wt, wt_ahead, _ = _git_ops.run_git(worktree_path, ["rev-list", "--count", f"{full_sha}..HEAD"])
                    if rc_wt == 0 and wt_ahead.isdigit() and int(wt_ahead) > 0:
                        has_commits = True
                        _, wt_head_sha, _ = _git_ops.run_git(worktree_path, ["rev-parse", "HEAD"])
                        if wt_head_sha.strip():
                            _git_ops.run_git(repo_root, ["branch", "-f", fix_branch, wt_head_sha.strip()])

                rc, ahead_out, _ = _git_ops.run_git(repo_root, ["rev-list", "--count", f"{full_sha}..{fix_branch}"])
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
                j["completed_at"] = j.get("completed_at") or _state.now_iso()
                j["report_path"] = str(report_md)
                _set_conv_active(j.get("conversation_id") or "", False)
                return True
        except Exception:
            pass

    modified = False

    # 3. Discover active conversation if missing before evaluating timeouts
    conv_id = j.get("conversation_id")
    if not conv_id:
        found_id = _agent.find_watchdog_conversation_for_job(j)
        if found_id:
            j["conversation_id"] = found_id
            conv_id = found_id
            if curr_status == "queued":
                j["status"] = "running"
                curr_status = "running"
                j["summary"] = "Autonomous Watchdog review in progress…"
            if not j.get("started_at"):
                j["started_at"] = _state.now_iso()
            _set_conv_active(found_id, True)
            modified = True
    elif curr_status == "queued" and conv_id:
        if _agent.is_conversation_active(conv_id):
            j["status"] = "running"
            curr_status = "running"
            j["summary"] = "Autonomous Watchdog review in progress…"
            if not j.get("started_at"):
                j["started_at"] = _state.now_iso()
            modified = True

    # 4. No report exists. A queued job nobody started, or an in-session agent that never
    # reported, would otherwise block every later audit of the repository.
    stale_after = None
    if curr_status == "queued" and not conv_id:
        stale_after, why = _state.QUEUED_TIMEOUT, "The audit never started. Click Continue Audit to start it."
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
            if not _agent.is_conversation_active(conv_id, max_age_seconds=900):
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
    with _state.StateLock():
        st = _state.load_state()
        modified = False
        for j in st.get("jobs", []):
            if repo_filter:
                jr_path = j.get("repo_path")
                if jr_path and not _git_ops.is_same_repo_path(jr_path, repo_filter):
                    continue
            if reconcile_job(j, st):
                modified = True
        if _agent._prune_stale_active_convs(st):
            modified = True
        if modified:
            _state.save_state(st)
        return st.get("jobs", [])


def get_running_job(repo_root: Optional[Path] = None, exclude_job_id: str = "") -> Optional[Dict[str, Any]]:
    """
    Find any in-progress (running or queued) audit job for the repository.
    Reconciles jobs first to ensure terminated/completed jobs aren't reported as running.
    """
    reconcile_jobs(repo_root)
    with _state.StateLock():
        st = _state.load_state()
        repo_str = str(repo_root.resolve()) if repo_root else ""
        for j in st.get("jobs", []):
            if exclude_job_id and j.get("id") == exclude_job_id:
                continue
            if j.get("status") in ("running", "queued"):
                if not repo_str:
                    return j
                jr = j.get("repo_path")
                if jr and _git_ops.is_same_repo_path(jr, repo_str):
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

    with _state.StateLock():
        st = _state.load_state()
        target_j = None
        for j in st.get("jobs", []):
            if (job_id and j.get("id") == job_id) or (repo_path and _git_ops.is_same_repo_path(j.get("repo_path"), repo_path) and j.get("status") in ("running", "queued")):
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

        _state.save_state(st)

    conv_id = target_j.get("conversation_id") or _agent.find_watchdog_conversation_for_job(target_j)
    notified = False
    if conv_id and conv_id != "foreground-agent":
        msg = f"""[WATCHDOG-USER-COMMENT]
The user added a comment/instruction for your in-progress audit of commit `{short_sha}`:
"{clean_comment}"

Please take this into account for your ongoing audit, checks, and testing."""
        proc = _agent.invoke_agentapi(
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
        reconcile_jobs(repo_root)
        with _state.StateLock():
            st = _state.load_state()
            for j in st.get("jobs", []):
                if j.get("id") == job_id and j.get("status") in ("running", "queued"):
                    running = j
                    break
    if not running and repo_root:
        running = get_running_job(repo_root)
    if not running and not repo_root and not job_id:
        running = get_running_job(None)

    if not running:
        return {"ok": False, "error": "No in-progress audit found to receive comment."}

    return send_comment_to_job(running, comment)


def continue_job(repo_root: Optional[Path] = None, sha: str = "", job_id: str = "") -> Dict[str, Any]:
    """
    Resume / continue an interrupted audit job or auto-complete if report is already present.
    """
    if sha and not _state._is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    reconcile_jobs(repo_root)

    with _state.StateLock():
        st = _state.load_state()
        target_job = None
        for j in st.get("jobs", []):
            if job_id and j.get("id") == job_id:
                target_job = j
                break
            if repo_root and sha:
                if _git_ops.is_same_repo_path(j.get("repo_path"), repo_root) and (j.get("sha") == sha or j.get("short_sha") == sha[:7]):
                    target_job = j
                    break

        if not target_job and repo_root and not job_id and not sha:
            for j in st.get("jobs", []):
                if _git_ops.is_same_repo_path(j.get("repo_path"), repo_root):
                    target_job = j
                    break

        if not target_job:
            if job_id:
                return {"ok": False, "error": f"No matching audit job found for job ID '{job_id}'."}
            info = _git_ops.get_commit_info(repo_root, sha) if sha and repo_root else None
            check_short = info["short_sha"] if info else (sha[:7] if sha else "")
            if not check_short and repo_root and not sha:
                y, _ = _git_ops.get_youngest_commit(repo_root, limit=1)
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
                _state.save_state(st)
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

        conv_id = target_job.get("conversation_id") or _agent.find_watchdog_conversation_for_job(target_job)
        if conv_id:
            target_job["conversation_id"] = conv_id
            _state.save_state(st)
        job_snapshot = dict(target_job)

    # Invoke AgentAPI / spawn outside StateLock so we never block state mutations
    resumed_chat = False
    ctl_script_path = str(_state.CTL_SCRIPT_PATH)
    r_path = job_snapshot.get("report_path") or f"{job_snapshot['repo_path']}/.antigravity/audits/review-{job_snapshot['short_sha']}.md"

    continue_msg = f"""[WATCHDOG-CONTINUE]
Please continue and complete the autonomous Watchdog audit for commit `{job_snapshot['short_sha']}` in worktree `{job_snapshot['worktree_path']}`.

When your checks and visual verification testing are finished:
1. Write the final audit report markdown to `{r_path}`.
2. Run the completion command:
python3 "{ctl_script_path}" complete --repo "{job_snapshot['repo_path']}" --sha "{job_snapshot['sha']}" --verdict <PASS|FIXED_ON_BRANCH|NEEDS_ATTENTION> --summary "<concise summary>" --bugs-count <count> --fixes-committed <true|false>
"""

    if conv_id and conv_id != "foreground-agent":
        proc = _agent.invoke_agentapi(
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
    with _state.StateLock():
        st = _state.load_state()
        for j in st.get("jobs", []):
            if j.get("id") == job_snapshot.get("id"):
                if spawn_error:
                    j["status"] = "interrupted"
                    j["error"] = spawn_error
                    j["summary"] = spawn_error
                else:
                    j["status"] = "running"
                    j["started_at"] = _state.now_iso()
                    j["summary"] = "Resumed Watchdog review in progress…"
                    if final_conv_id:
                        j["conversation_id"] = final_conv_id
                break
        _state.save_state(st)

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
    slug = _git_ops.repo_slug(repo_root)
    worktree_path = _state.WORKTREES_DIR / f"{slug}-{short_sha}"
    if worktree_path.exists():
        _git_ops.run_git(repo_root, ["worktree", "remove", "--force", str(worktree_path)])
        shutil.rmtree(worktree_path, ignore_errors=True)
    _git_ops.run_git(repo_root, ["worktree", "prune"])
    _git_ops.run_git(repo_root, ["branch", "-D", fix_branch])
    rc_b, _, _ = _git_ops.run_git(repo_root, ["show-ref", "--verify", f"refs/heads/{fix_branch}"])
    if rc_b == 0:
        _git_ops.run_git(repo_root, ["worktree", "prune"])
        _git_ops.run_git(repo_root, ["branch", "-D", fix_branch])

    job_id = f"{slug}-{short_sha}"
    _, new_head_sha, _ = _git_ops.run_git(repo_root, ["rev-parse", "HEAD"])
    new_head_sha = new_head_sha.strip()
    new_short_sha = new_head_sha[:7] if new_head_sha else ""

    with _state.StateLock():
        state = _state.load_state()
        for j in state["jobs"]:
            if j.get("id") == job_id or (j.get("short_sha") == short_sha and _git_ops.is_same_repo_path(j.get("repo_path"), repo_root)):
                j["fixes_applied"] = True
                j["fixes_committed"] = False
                j["fix_branch"] = None
                if new_head_sha:
                    j["applied_commit_sha"] = new_head_sha
                    j["applied_short_sha"] = new_short_sha
                break
        matched_repo_key = next((k for k in state.get("repos", {}) if _git_ops.is_same_repo_path(k, repo_root)), None)
        if matched_repo_key and new_head_sha:
            state["repos"][matched_repo_key]["baseline_sha"] = new_head_sha
            state["repos"][matched_repo_key]["youngest_short_sha"] = new_short_sha
            state["repos"][matched_repo_key]["updated_at"] = _state.now_iso()
        _state.save_state(state)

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
                _state.atomic_write_json(report_json, r_data)
        except Exception:
            pass


def apply_fix_branch(repo_root: Path, sha: str, mode: str = "cherry-pick") -> Dict[str, Any]:
    if sha.startswith("fix/watchdog-"):
        sha = sha[len("fix/watchdog-"):]
    if not _state._is_safe_git_rev(sha):
        return {"ok": False, "error": f"Invalid commit revision: {sha}"}
    info = _git_ops.get_commit_info(repo_root, sha)
    if not info:
        return {"ok": False, "error": f"Could not resolve commit '{sha}' in repository."}
    short_sha = info["short_sha"]
    full_sha = info["sha"]
    fix_branch = f"fix/watchdog-{short_sha}"

    # 0. Guard against in-progress Git operations (merge, cherry-pick, rebase, revert, bisect)
    rc_gd, git_dir_out, _ = _git_ops.run_git(repo_root, ["rev-parse", "--git-dir"])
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
    _, current_branch, _ = _git_ops.run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"])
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
    rc_st, st_out, _ = _git_ops.run_git(repo_root, ["status", "--porcelain", "--untracked-files=no"])
    if rc_st == 0 and st_out.strip():
        dirty_lines = [l for l in st_out.splitlines() if not l.strip().endswith(".antigravity/") and ".antigravity/" not in l]
        if dirty_lines:
            return {
                "ok": False,
                "error": "Working tree has uncommitted changes. Please commit or stash your changes before applying fixes.",
                "dirty_files": dirty_lines[:5],
            }

    # 3. Check if fix_branch exists and descends from full_sha
    rc_b, _, _ = _git_ops.run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{fix_branch}"])
    if rc_b != 0:
        return {"ok": False, "error": f"Branch {fix_branch} no longer exists or was already applied."}

    rc_anc, _, _ = _git_ops.run_git(repo_root, ["merge-base", "--is-ancestor", full_sha, fix_branch])
    if rc_anc != 0:
        return {"ok": False, "error": f"Branch {fix_branch} is stale or not based on commit {short_sha}."}

    # 4. Find commits on fix_branch ahead of full_sha
    rc, commits_out, err = _git_ops.run_git(repo_root, ["rev-list", "--reverse", f"{full_sha}..{fix_branch}"])
    if rc != 0 or not commits_out:
        return {"ok": False, "error": f"No fix commits found on {fix_branch} ahead of {short_sha}."}

    commits = [c.strip() for c in commits_out.splitlines() if c.strip()]

    # Verify non-.antigravity files were actually changed and check untracked file collisions
    rc_files, touched_out, _ = _git_ops.run_git(repo_root, ["diff", "--name-only", f"{full_sha}..{fix_branch}"])
    touched_files = [
        f.strip() for f in touched_out.splitlines()
        if f.strip() and not f.strip().startswith(".antigravity/")
    ] if rc_files == 0 else []
    if rc_files == 0 and not touched_files:
        return {"ok": False, "error": f"Branch {fix_branch} contains no source changes outside .antigravity/."}

    rc_untracked, untracked_out, _ = _git_ops.run_git(repo_root, ["ls-files", "--others", "--exclude-standard"])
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
    if _git_ops._is_fix_branch_applied(repo_root, full_sha, fix_branch):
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
        rc_m, out_m, err_m = _git_ops.run_git(
            repo_root, ["merge", "--no-ff", fix_branch, "-m", f"Merge {fix_branch} [auto-review]"]
        )
        if rc_m != 0:
            _git_ops.run_git(repo_root, ["merge", "--abort"])
            return {"ok": False, "error": f"Merge conflict while merging {fix_branch}: {err_m or out_m}"}
    else:
        rc_cp, out_cp, err_cp = _git_ops.run_git(repo_root, ["cherry-pick"] + commits)
        if rc_cp != 0:
            _git_ops.run_git(repo_root, ["cherry-pick", "--abort"])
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

