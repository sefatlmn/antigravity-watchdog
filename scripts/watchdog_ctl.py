#!/usr/bin/env python3
"""
Watchdog Controller CLI Entrypoint & Public Facade (watchdog_ctl.py).

Delegates implementation to modular submodules under scripts/watchdog/:
- watchdog.state: locking, JSON persistence, paths, constants, redaction
- watchdog.git_ops: git inspection, repo discovery, worktrees, fix branches
- watchdog.agent: AgentAPI CLI bridge and conversation tracking
- watchdog.next_steps: project intelligence, goal resolution, Next Steps & plan execution
- watchdog.jobs: audit job queueing, reconciliation, comments, fix application
"""

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any, Dict, Optional

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from watchdog import state as _state
from watchdog import git_ops as _git_ops
from watchdog import agent as _agent
from watchdog import next_steps as _next_steps
from watchdog import jobs as _jobs

_EXPORT_GROUPS = {'state': ['fcntl', '_resolve_app_data_dir', 'HOME', 'APP_DATA_DIR', 'WATCHDOG_DIR', 'STATE_FILE', 'LOCK_FILE', 'STATE_LOCK_DIR', 'WORKTREES_DIR', 'LOGS_DIR', 'ENV_CACHE_FILE', 'CONVERSATION_SUMMARIES_DB', 'BRAIN_DIR', 'PROJECTS_DIR', 'NEXT_STEPS_DIR_NAME', 'PLUGIN_DIR', 'SKILL_PATH', 'AGENTAPI_DEFAULT', 'QUEUED_TIMEOUT', 'TODO_COMMENT_RE', 'SENSITIVE_FILE_RE', 'LOCK_AND_DOC_RE', 'FLAT_CONV_ID_RE', 'QUALIFIED_CONV_ID_RE', '_is_safe_git_rev', 'redact_sensitive_text', '_resolve_brain_conv_dir', 'SKIP_TAGS', 'EMPTY_TREE_HASH', 'SKIP_SCAN_DIRS', 'now_iso', 'ensure_dirs', 'default_state', 'is_pid_alive', 'StateLock', 'atomic_write_json', '_sanitize_state', 'load_state', 'save_state', 'cache_ls_env', 'get_cached_ls_env', 'CTL_SCRIPT_PATH'], 'git_ops': ['run_git', 'get_commit_info', 'get_youngest_commit', '_repo_head_score', '_normalize_path_str', 'clean_repo_path', '_is_watchdog_worktree_path', 'discover_git_roots', 'resolve_git_root', 'is_same_repo_path', 'DOC_EXTS', 'DOC_FILENAMES', 'resolve_base_sha', 'is_docs_only_commit', 'repo_slug', '_is_fix_branch_applied', 'prune_stale_worktrees', 'ensure_git_exclude', 'prepare_worktree'], 'agent': ['_resolve_agentapi_bin', 'invoke_agentapi', 'read_last_transcript_step', '_parse_workspace_uris', '_workspace_uri_matches_repo', 'get_project_conversations', 'get_conversation_user_requests', 'extract_conversation_id', 'is_conversation_active', '_update_active_convs_in_state', '_prune_stale_active_convs', 'track_active_conversation', 'remove_active_conversation', 'find_watchdog_conversation_for_job', 'find_conversation_for_plan'], 'next_steps': ['deep_analyze_conversations', 'discover_project_handoff_and_specs', 'discover_project_manifests', 'parse_full_readme', 'deep_analyze_codebase', '_sync_goal_to_proposals', 'load_goal', 'save_goal_override', 'clear_goal_override', 'refresh_project_goal', 'synthesize_next_steps', 'is_plan_id_match', 'complete_synthesis', 'cancel_synthesis', '_normalize_proposals_list', 'check_synthesis_status', 'dispatch_synthesis_agent', 'spawn_plan_agent', 'get_execution_state_file', 'load_execution_state', 'save_execution_state', 'mark_execution_running', 'cancel_execution', 'reconcile_executions', 'execute_plan_in_agent'], 'jobs': ['inspect_repo_details', 'sync_git_history', 'build_watchdog_prompt', 'spawn_detached_agent', 'queue_commit', 'complete_job', 'reconcile_job', 'reconcile_jobs', 'get_running_job', 'send_comment_to_job', 'send_comment_to_running_audit', 'continue_job', '_finalize_applied_fix', 'apply_fix_branch']}
_MOD_BY_NAME = {
    "state": _state,
    "git_ops": _git_ops,
    "agent": _agent,
    "next_steps": _next_steps,
    "jobs": _jobs,
}
_ATTR_OWNERS: Dict[str, Any] = {}
for _mod_key, _sym_names in _EXPORT_GROUPS.items():
    _mod_obj = _MOD_BY_NAME[_mod_key]
    for _sym in _sym_names:
        globals()[_sym] = getattr(_mod_obj, _sym)
        _ATTR_OWNERS[_sym] = _mod_obj


class _WatchdogCtlModule(types.ModuleType):
    """Propagates attribute assignments on watchdog_ctl to owning submodules for tests/mocks."""

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        owner = _ATTR_OWNERS.get(name)
        if owner is not None:
            setattr(owner, name, value)


if __name__ in sys.modules:
    sys.modules[__name__].__class__ = _WatchdogCtlModule


def main() -> int:
    _state.cache_ls_env()
    p_common = argparse.ArgumentParser(add_help=False)
    p_common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")

    parser = argparse.ArgumentParser(description="Antigravity Watchdog Controller", parents=[p_common])
    parser.set_defaults(json=False)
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

    def _require_git_root(repo_arg: str) -> Optional[Path]:
        resolved_root = _git_ops.resolve_git_root(repo_arg)
        if not resolved_root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {repo_arg}"}, indent=2))
            return None
        return resolved_root

    if args.cmd == "send-comment":
        root = _git_ops.resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        res = _jobs.send_comment_to_running_audit(repo_root=root, comment=args.comment, job_id=getattr(args, "job_id", ""))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "continue-job":
        root = _git_ops.resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        res = _jobs.continue_job(repo_root=root, sha=getattr(args, "sha", ""), job_id=getattr(args, "job_id", ""))
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "reconcile-jobs":
        root = _git_ops.resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        jobs = _jobs.reconcile_jobs(root)
        print(json.dumps({"ok": True, "count": len(jobs), "jobs": jobs}, indent=2))
        return 0

    if args.cmd in ("sync", "git-state", "git_state"):
        res = _jobs.sync_git_history(args.repo or [])
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "mark-running":
        with _state.StateLock():
            state = _state.load_state()
            job = next((j for j in state.get("jobs", []) if j.get("id") == args.job_id), None)
            if job:
                if args.failed:
                    job["status"] = "interrupted"
                    job["summary"] = f"The audit agent could not start: {args.failed}"
                else:
                    job["status"] = "running"
                    if not job.get("started_at"):
                        job["started_at"] = _state.now_iso()
                    job["conversation_id"] = args.conversation_id
                    job["summary"] = "Autonomous Watchdog review in progress…"
                _state.save_state(state)
        print(json.dumps({"ok": bool(job)}, indent=2))
        return 0 if job else 1

    if args.cmd == "status" or not args.cmd:
        root = _git_ops.resolve_git_root(args.repo) or Path(args.repo).resolve() if getattr(args, "repo", "") else None
        _jobs.reconcile_jobs(root)
        state = _state.load_state()
        if root:
            state["jobs"] = [j for j in state["jobs"] if _git_ops.is_same_repo_path(j.get("repo_path"), root)]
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
            wt_path, fix_branch, report_path = _git_ops.prepare_worktree(root, args.sha, reset=bool(getattr(args, "reset", False)))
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
        root = _git_ops.resolve_git_root(args.repo)
        if not root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {args.repo}"}))
            return 1
        job = _jobs.queue_commit(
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
        job["prompt"] = _jobs.build_watchdog_prompt(job)
        print(json.dumps({"ok": True, "job": job}, indent=2))
        return 0

    if args.cmd == "complete":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        target_sha = args.sha
        if not target_sha:
            with _state.StateLock():
                state = _state.load_state()
                for j in state.get("jobs", []):
                    if _git_ops.is_same_repo_path(j.get("repo", "") or j.get("repo_path", ""), str(root)) and j.get("status") in ("running", "dispatched", "queued"):
                        target_sha = j.get("sha") or j.get("commit_sha") or j.get("short_sha") or ""
                        if target_sha:
                            break
            if not target_sha:
                _, head_sha, _ = _git_ops.run_git(root, ["rev-parse", "HEAD"])
                target_sha = head_sha.strip()
        fixes_bool = str(args.fixes_committed).lower() in ("true", "1", "yes")
        try:
            res = _jobs.complete_job(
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
        root = _git_ops.resolve_git_root(args.repo)
        if not root:
            print(json.dumps({"ok": False, "error": f"Not a git repository: {args.repo}"}))
            return 1
        res = _jobs.apply_fix_branch(root, args.sha, mode=args.mode)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dispatch":
        with _state.StateLock():
            state = _state.load_state()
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

        dispatched = _jobs.spawn_detached_agent(job)
        if dispatched:
            with _state.StateLock():
                state = _state.load_state()
                for j in state.get("jobs", []):
                    if j.get("id") == job["id"]:
                        j["status"] = "running"
                        j["started_at"] = _state.now_iso()
                        j["summary"] = "Autonomous Watchdog review in progress…"
                        break
                _state.save_state(state)
            print(json.dumps({"ok": True, "job_id": job["id"], "dispatched": True}))
            return 0
        else:
            with _state.StateLock():
                state = _state.load_state()
                for j in state.get("jobs", []):
                    if j.get("id") == job["id"]:
                        j["status"] = "interrupted"
                        j["error"] = "Failed to launch background auditor process."
                        j["summary"] = "Background auditor failed to start."
                        break
                _state.save_state(state)
            print(json.dumps({"ok": False, "error": "Failed to spawn agent conversation."}))
            return 1

    if args.cmd in ("next-steps", "synthesize"):
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.synthesize_next_steps(root, force=args.force)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "dispatch-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.dispatch_synthesis_agent(root)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "check-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.check_synthesis_status(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "complete-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.complete_synthesis(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cancel-synthesis":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.cancel_synthesis(root)
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd in ("goal", "get-goal", "set-goal"):
        repo_arg = args.repo or args.repo_pos or "."
        root = _git_ops.resolve_git_root(repo_arg) or Path(repo_arg).resolve()
        if not root.exists() or not root.is_dir():
            print(json.dumps({"ok": False, "error": f"Repository directory not found: {repo_arg}"}, indent=2))
            return 1
        if args.cmd == "set-goal" and not (args.set_goal or args.clear or args.refresh):
            print(json.dumps({"ok": False, "error": "set-goal requires --goal <text> (or --clear / --refresh)."}, indent=2))
            return 1
        if args.refresh:
            res = _next_steps.refresh_project_goal(root)
        elif args.clear:
            res = _next_steps.clear_goal_override(root)
        elif args.set_goal:
            res = _next_steps.save_goal_override(root, args.set_goal)
        else:
            res = _next_steps.load_goal(root)
        print(json.dumps({"ok": True, "goal": res}, indent=2))
        return 0

    if args.cmd == "conversations":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        convs = _agent.get_project_conversations(root)
        print(json.dumps({"ok": True, "repo": str(root), "count": len(convs), "conversations": convs}, indent=2))
        return 0

    if args.cmd == "transcript":
        reqs = _agent.get_conversation_user_requests(args.conversation_id, limit=args.limit)
        print(json.dumps({"ok": True, "conversationId": args.conversation_id, "requests": reqs}, indent=2))
        return 0

    if args.cmd == "execute-plan":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.execute_plan_in_agent(root, args.plan_id, spawn_agent=not getattr(args, "no_spawn", False))
        print(json.dumps(res, indent=2))
        return 0 if (res.get("ok") or res.get("alreadyRunning")) else 1

    if args.cmd == "prune":
        res = _git_ops.prune_stale_worktrees(max_age_hours=float(getattr(args, "max_age_hours", 48.0)))
        print(json.dumps(res, indent=2))
        return 0

    if args.cmd == "cancel-execution":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.cancel_execution(root, args.plan_id)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if args.cmd == "mark-execution-running":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        conv_id = getattr(args, "conversation_id", "") or None
        res = _next_steps.mark_execution_running(root, args.plan_id, conv_id)
        print(json.dumps({"ok": True, "execution": res}, indent=2))
        return 0

    if args.cmd == "reconcile-executions":
        root = _require_git_root(args.repo)
        if not root:
            return 1
        res = _next_steps.reconcile_executions(root)
        print(json.dumps(res, indent=2))
        return 0

    return 0



if __name__ == "__main__":
    sys.exit(main())
