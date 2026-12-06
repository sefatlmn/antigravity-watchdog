"""Git inspection, repository discovery, worktree isolation, and fix-branch helpers."""

import datetime
import hashlib
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from watchdog import state as _state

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
    if not _state._is_safe_git_rev(rev):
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
        "is_empty_tree": tree_hash == _state.EMPTY_TREE_HASH,
        "subject": subject,
        "body": body,
        "parent_sha": parent_sha,
        "is_auto_review": any(tag in (f"{subject}\n{body}") for tag in _state.SKIP_TAGS),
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
                "is_empty_tree": tree_hash == _state.EMPTY_TREE_HASH,
                "subject": subject,
                "is_auto_review": any(tag in subject for tag in _state.SKIP_TAGS),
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
    non_empty = 0 if (not tree_hash or tree_hash == _state.EMPTY_TREE_HASH) else 1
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


def _is_watchdog_worktree_path(p: Any) -> bool:
    """Return True if path resides inside a Watchdog/Antigravity temporary worktree directory."""
    norm = str(p).replace("\\", "/").lower()
    return "watchdog/worktrees" in norm or ".antigravity/worktrees" in norm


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
        home_resolved = _state.HOME.resolve()
        if p == home_resolved or p == Path(p.anchor):
            return []
    except Exception:
        pass
    if _is_watchdog_worktree_path(p):
        return []

    candidates: List[Path] = []
    seen = set()

    rc, out, _ = run_git(p, ["rev-parse", "--show-toplevel"])
    if rc == 0 and out:
        root = Path(out).resolve()
        try:
            home_resolved = _state.HOME.resolve()
            is_home_or_root = (root == home_resolved or root == Path(root.anchor))
        except Exception:
            is_home_or_root = False
        if not is_home_or_root and not _is_watchdog_worktree_path(root):
            if root == p and _repo_head_score(root)[0] == 1:
                return [root]
            candidates.append(root)
            seen.add(str(root))

    def _scan_dir(d: Path, depth: int) -> None:
        if depth > 3:
            return
        try:
            for child in d.iterdir():
                if not child.is_dir() or child.name.startswith(".") or child.name in _state.SKIP_SCAN_DIRS:
                    continue
                if (child / ".git").exists():
                    r = child.resolve()
                    if str(r) not in seen and not _is_watchdog_worktree_path(r):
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
    if base_sha and _state._is_safe_git_rev(base_sha):
        rc, out, _ = run_git(repo_root, ["rev-parse", "--verify", f"{base_sha}^{{commit}}"])
        if rc == 0 and out:
            return out.strip()
    if _state._is_safe_git_rev(sha):
        rc_p, parent_out, _ = run_git(repo_root, ["rev-parse", "--verify", f"{sha}~1"])
        if rc_p == 0 and parent_out:
            return parent_out.strip()
    return _state.EMPTY_TREE_HASH


def is_docs_only_commit(repo_root: Path, sha: str, base_sha: str = "") -> bool:
    if not _state._is_safe_git_rev(sha) or (base_sha and not _state._is_safe_git_rev(base_sha)):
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
    if not _state._is_safe_git_rev(full_sha) or not _state._is_safe_git_rev(fix_branch):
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
    _state.ensure_dirs()
    state = _state.load_state()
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
    if _state.WORKTREES_DIR.exists():
        wt_root = _state.WORKTREES_DIR.resolve()
        for entry in _state.WORKTREES_DIR.iterdir():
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
    _state.ensure_dirs()
    ensure_git_exclude(repo_root)
    if sha not in ("HEAD", "YOUNGEST", "") and not _state._is_safe_git_rev(sha):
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
    worktree_path = _state.WORKTREES_DIR / f"{slug}-{short_sha}"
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

