"""Next Steps synthesis, project intelligence pillars, goal resolution, and plan execution."""

import datetime
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from watchdog import state as _state
from watchdog import git_ops as _git_ops
from watchdog import agent as _agent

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
        reqs = _agent.get_conversation_user_requests(cid, limit=6)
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
        brain_path = _state._resolve_brain_conv_dir(cid)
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
                if d not in _state.SKIP_SCAN_DIRS and not d.startswith(".") and d != "worktrees"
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
                if any(part in _state.SKIP_SCAN_DIRS or part.startswith(".") for part in parts[:-1]):
                    continue
                if ".antigravity" in parts or "worktrees" in parts:
                    continue
                if _state.SENSITIVE_FILE_RE.search(rel_str):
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
                                if _state.TODO_COMMENT_RE.search(stripped) and len(stripped) < 140:
                                    codebase["todos"].append({
                                        "file": rel_str,
                                        "line": i,
                                        "text": _state.redact_sensitive_text(stripped),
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
    rc_log, log_out, _ = _git_ops.run_git(repo_root, ["log", "-n", "15", "--format=%H%x09%h%x09%s%x09%cd%x09%an"])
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
    rc_diff, diff_out, _ = _git_ops.run_git(repo_root, ["diff-tree", "--no-commit-id", "--name-status", "-r", head_sha])
    if rc_diff != 0 or not diff_out.strip():
        rc_diff, diff_out, _ = _git_ops.run_git(repo_root, ["diff", "--name-status", "HEAD~1..HEAD"])
    if rc_diff == 0 and diff_out:
        for line in diff_out.splitlines():
            parts = line.strip().split("\t")
            if len(parts) >= 2:
                status_code = parts[0].strip()
                file_rel = parts[-1].strip()
                if status_code != "D" and not _state.SENSITIVE_FILE_RE.search(file_rel) and (repo_root / file_rel).is_file():
                    codebase["changed_files_head"].append({"status": status_code, "path": file_rel})

    # 4. Dirty working tree files
    rc_st, st_out, _ = _git_ops.run_git(repo_root, ["status", "--porcelain"])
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
                if "D" not in status_code and not _state.SENSITIVE_FILE_RE.search(file_rel) and (repo_root / file_rel).is_file():
                    codebase["dirty_files"].append({"status": status_code, "path": file_rel})

    return codebase


def _sync_goal_to_proposals(ns_dir: Path, goal_data: Dict[str, Any]) -> None:
    state_file = ns_dir / "synthesis_state.json"
    if state_file.exists():
        try:
            state_data = json.loads(state_file.read_text(encoding="utf-8"))
            if state_data.get("status") == "synthesizing":
                return
        except Exception:
            pass

    proposals_file = ns_dir / "proposals.json"
    if proposals_file.exists():
        try:
            p_data = json.loads(proposals_file.read_text(encoding="utf-8"))
            p_data["goal"] = goal_data
            _state.atomic_write_json(proposals_file, p_data)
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
    goal_file = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME / "goal.json"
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
                "updatedAt": _state.now_iso(),
            }
        elif uncompleted:
            clean_unc = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", uncompleted[0]).strip()
            return {
                "goal": f"{title} - Next: {clean_unc}",
                "source": source_label,
                "updatedAt": _state.now_iso(),
            }
        elif title:
            return {
                "goal": title,
                "source": source_label,
                "updatedAt": _state.now_iso(),
            }

    # 3. Package manifest
    manifest = discover_project_manifests(repo_root)
    if manifest.get("description"):
        return {
            "goal": f"{manifest.get('name', repo_root.name)}: {manifest['description']}",
            "source": f"{manifest.get('manifest_type') or 'package'}.json",
            "updatedAt": _state.now_iso(),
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
                "updatedAt": _state.now_iso(),
            }

    # 5. Conversation intent (earliest prompt from earliest conversation)
    convs = _agent.get_project_conversations(repo_root)
    if convs:
        sorted_convs = sorted(convs, key=lambda c: c.get("lastModifiedTime") or "")
        for c in sorted_convs:
            reqs = _agent.get_conversation_user_requests(c["conversationId"], limit=50)
            if reqs:
                first_req = reqs[0].split("\n")[0].strip()
                first_req = re.sub(r"^/([a-zA-Z0-9_\-]+)\s*", "", first_req).strip()
                if len(first_req) > 12:
                    return {
                        "goal": first_req,
                        "source": f"Conversation ({c.get('title') or 'Earliest Prompt'})",
                        "updatedAt": _state.now_iso(),
                    }

    # 6. Initial commit
    rc, init_sha, _ = _git_ops.run_git(repo_root, ["rev-list", "--max-parents=0", "HEAD"])
    if rc == 0 and init_sha.strip():
        first_sha = init_sha.strip().splitlines()[0]
        first_info = _git_ops.get_commit_info(repo_root, first_sha)
        if first_info and first_info.get("subject") and not first_info["subject"].lower().startswith("initial commit"):
            return {
                "goal": first_info["subject"],
                "source": "Initial Commit",
                "updatedAt": _state.now_iso(),
            }

    return {
        "goal": f"Develop and maintain {repo_root.name}",
        "source": "Repository Name",
        "updatedAt": _state.now_iso(),
    }


def save_goal_override(repo_root: Path, goal_text: str) -> Dict[str, Any]:
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    goal_file = ns_dir / "goal.json"
    data = {
        "goal": goal_text.strip(),
        "source": "User Override",
        "updatedAt": _state.now_iso(),
    }
    _state.atomic_write_json(goal_file, data)
    _sync_goal_to_proposals(ns_dir, data)
    return data


def clear_goal_override(repo_root: Path) -> Dict[str, Any]:
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
    _, recent_commits = _git_ops.get_youngest_commit(repo_root, limit=10)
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
        "updatedAt": _state.now_iso(),
    }

    # Save to goal.json and synchronize proposals.json
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    _state.atomic_write_json(ns_dir / "goal.json", goal_data)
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
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    proposals_file = ns_dir / "proposals.json"

    youngest, _ = _git_ops.get_youngest_commit(repo_root, limit=5)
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
                    "conversationsCount": len(_agent.get_project_conversations(repo_root)),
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
    convs = _agent.get_project_conversations(repo_root)
    chat_intel = deep_analyze_conversations(repo_root, convs)
    goal_data = load_goal(repo_root)
    goal_text = goal_data.get("goal") or f"Develop and maintain {repo_root.name}"

    def sanitize_target_files(files: List[str]) -> List[str]:
        existing = [
            f for f in files
            if not _state.SENSITIVE_FILE_RE.search(f) and not _state.LOCK_AND_DOC_RE.search(f) and (repo_root / f).is_file()
        ]
        if existing:
            return existing
        for pool in (codebase["entry_points"], codebase["logic_files"], codebase["ui_files"], codebase["all_source_files"]):
            pool_existing = [
                f for f in pool
                if not _state.SENSITIVE_FILE_RE.search(f) and not _state.LOCK_AND_DOC_RE.search(f) and (repo_root / f).is_file()
            ]
            if pool_existing:
                return pool_existing[:3]
        fallback_existing = [f for f in files if not _state.SENSITIVE_FILE_RE.search(f) and (repo_root / f).is_file()]
        return fallback_existing[:3]

    # Determine core affected files from recent changes or key entry points (skip lockfiles/docs/secrets)
    recent_changed_paths = [
        f["path"] for f in codebase["changed_files_head"]
        if not _state.SENSITIVE_FILE_RE.search(f["path"]) and not _state.LOCK_AND_DOC_RE.search(f["path"]) and (repo_root / f["path"]).is_file()
    ]
    if not recent_changed_paths:
        recent_changed_paths = [
            f["path"] for f in codebase["dirty_files"]
            if not _state.SENSITIVE_FILE_RE.search(f["path"]) and not _state.LOCK_AND_DOC_RE.search(f["path"]) and (repo_root / f["path"]).is_file()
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
            "planFile": f".antigravity/{_state.NEXT_STEPS_DIR_NAME}/{plan_filename}",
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
        "generatedAt": _state.now_iso(),
        "proposals": proposals,
        "intelligence": {
            "handoff": handoff.get("rel_path") or None,
            "manifest": manifest.get("manifest_type") or None,
            "techStack": manifest.get("tech_stack", []),
            "conversationsAnalyzed": len(convs),
            "todosCount": len(codebase["todos"]),
        },
    }
    _state.atomic_write_json(proposals_file, cache_data)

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


def complete_synthesis(repo_root: Path) -> Dict[str, Any]:
    """
    Mark on-demand agent next-steps synthesis complete.
    """
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
    state_data["completedAt"] = _state.now_iso()
    _state.atomic_write_json(state_file, state_data)
    _sync_goal_to_proposals(ns_dir, load_goal(repo_root))

    if conv_id:
        _agent.remove_active_conversation(conv_id)

    return {"ok": True, "status": "ready"}


def cancel_synthesis(repo_root: Path) -> Dict[str, Any]:
    """
    Cancel / stop on-demand next-steps synthesis and synchronize with the respective chat.
    """
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
    s_data["cancelledAt"] = _state.now_iso()
    s_data["reason"] = "user_cancelled"
    _state.atomic_write_json(state_file, s_data)

    notified_chat = False
    if conv_id:
        _agent.remove_active_conversation(conv_id)
        if conv_id != "foreground-agent":
            msg = "[CANCEL-SYNTHESIS] Next steps refresh was cancelled by user. Stop synthesis immediately."
            proc = _agent.invoke_agentapi(["send-message", conv_id, msg], cwd=repo_root, timeout=8)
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
        entry["affectedFiles"] = [str(f).strip() for f in raw_files if str(f).strip() and not _state.SENSITIVE_FILE_RE.search(str(f))]
        normalized.append(entry)
        if len(normalized) >= 4:
            break
    return normalized


def check_synthesis_status(repo_root: Path) -> Dict[str, Any]:
    """
    Check if a background synthesizer agent is currently running or completed.
    """
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
                            generated_at = p_data.get("generatedAt")
                            generated_ts = 0.0
                            if generated_at:
                                try:
                                    generated_ts = datetime.datetime.fromisoformat(generated_at).timestamp()
                                except (TypeError, ValueError, OverflowError):
                                    pass
                            p_list = _normalize_proposals_list(p_data.get("proposals", []), repo_root)
                            if generated_ts > started_ts and len(p_list) > 0:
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
                        _state.atomic_write_json(state_file, s_data)
                        status_val = "failed"
                        is_synthesizing = False
                    elif conv_id:
                        if _agent.is_conversation_active(conv_id, max_age_seconds=900):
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
                                _state.atomic_write_json(state_file, s_data)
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
                                _state.atomic_write_json(state_file, s_data)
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
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
    ns_dir.mkdir(parents=True, exist_ok=True)
    state_file = ns_dir / "synthesis_state.json"

    with _state.StateLock():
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

    youngest, recent = _git_ops.get_youngest_commit(repo_root, limit=15)
    if not youngest:
        return {"ok": False, "error": "No commits found in repository."}

    head_sha = youngest["sha"]
    short_sha = youngest["short_sha"]
    subject = youngest["subject"]

    handoff = discover_project_handoff_and_specs(repo_root)
    manifest = discover_project_manifests(repo_root)
    codebase = deep_analyze_codebase(repo_root, head_sha=head_sha)
    convs = _agent.get_project_conversations(repo_root)
    chat_intel = deep_analyze_conversations(repo_root, convs)
    goal_data = load_goal(repo_root)
    goal_text = goal_data.get("goal") or f"Develop and maintain {repo_root.name}"

    # Mark state as synthesizing under lock so concurrent callers serialize cleanly
    with _state.StateLock():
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
            "startedAt": _state.now_iso(),
            "baselineProposalsMtime": baseline_mtime,
            "commitSha": head_sha,
            "shortSha": short_sha,
        }
        _state.atomic_write_json(state_file, state_data)

    # Format completed commits (anti-repetition mandate!)
    commits_lines = []
    for c in recent[:15]:
        c_date = c.get("relative_time") or c.get("committed_at") or c.get("date", "")
        commits_lines.append(f"- Commit {c['short_sha']} ({c_date}): {c['subject']}")
    formatted_commits = "\n".join(commits_lines) if commits_lines else f"- {short_sha}: {subject}"

    # Format recent user requests (bounded & redacted)
    requests_lines = []
    for r in chat_intel.get("all_requests", [])[:8]:
        requests_lines.append(f"- User request: {_state.redact_sensitive_text(r)[:280]}")
    formatted_requests = "\n".join(requests_lines) if requests_lines else "None recorded."

    test_cmd = manifest.get("test_command") or ("pytest" if "Python" in codebase["languages"] else ("npm test" if manifest.get("manifest_type") == "npm" else "python3 -m py_compile scripts/watchdog_ctl.py"))
    ctl_script_path = str(_state.CTL_SCRIPT_PATH)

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
  "generatedAt": "{_state.now_iso()}",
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

    title = f"Next Steps Synthesizer: {repo_root.name} @ {short_sha}"

    dispatched = False
    conv_id = None
    proc = _agent.invoke_agentapi(["new-conversation", f"--title={title}", prompt], cwd=repo_root, timeout=12)
    if proc is not None and proc.returncode == 0:
        dispatched = True
        try:
            data = json.loads(proc.stdout)
            conv_id = _agent.extract_conversation_id(data)
        except Exception:
            pass

    if dispatched and conv_id:
        state_data["conversationId"] = conv_id
        _state.atomic_write_json(state_file, state_data)
        _agent.track_active_conversation(conv_id)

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
    proc = _agent.invoke_agentapi(["new-conversation", f"--title={title}", prompt], cwd=repo_root, timeout=10)
    if proc is not None and proc.returncode == 0:
        try:
            data = json.loads(proc.stdout)
            conv_id = _agent.extract_conversation_id(data)
            if conv_id:
                return conv_id
        except Exception:
            pass
    return None


def get_execution_state_file(repo_root: Path) -> Path:
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
    _state.atomic_write_json(get_execution_state_file(repo_root), state)


def mark_execution_running(
    repo_root: Path,
    plan_id: str,
    conversation_id: Optional[str] = None,
    title: str = "",
) -> Dict[str, Any]:
    clean_id = str(plan_id).strip().lstrip("#")
    info, _ = _git_ops.get_youngest_commit(repo_root, limit=1)
    head_sha = info["sha"] if info else ""
    discovered_conv = _agent.find_conversation_for_plan(clean_id, title) if not conversation_id else None

    with _state.StateLock():
        state = load_execution_state(repo_root)
        executions = state.setdefault("executions", {})
        existing = executions.get(clean_id, {})
        conv_id = conversation_id or existing.get("conversationId") or discovered_conv

        exec_record = {
            "planId": clean_id,
            "title": title or existing.get("title") or "Next Step Plan",
            "status": "running",
            "startedAt": _state.now_iso(),
            "completedAt": None,
            "conversationId": conv_id,
            "summary": "Executing implementation plan in agent…",
            "initialHeadSha": head_sha,
        }
        executions[clean_id] = exec_record
        save_execution_state(repo_root, state)

    if conv_id:
        _agent.track_active_conversation(conv_id)

    return exec_record


def cancel_execution(repo_root: Path, plan_id: str) -> Dict[str, Any]:
    clean_id = str(plan_id).strip().lstrip("#")
    conv_id = None
    found = False
    with _state.StateLock():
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
            found = True
            matched["status"] = "interrupted"
            matched["completedAt"] = _state.now_iso()
            matched["summary"] = "Execution was stopped by user. Click Continue Execution to resume."
            conv_id = matched.get("conversationId")
            save_execution_state(repo_root, state)

    if found:
        if conv_id:
            _agent.remove_active_conversation(conv_id)
        return {"ok": True, "planId": clean_id, "status": "interrupted"}
    return {"ok": False, "error": f"Execution for '{plan_id}' not found."}


def reconcile_executions(repo_root: Path) -> Dict[str, Any]:
    state = load_execution_state(repo_root)
    executions = state.setdefault("executions", {})

    rc, head_out, _ = _git_ops.run_git(repo_root, ["rev-parse", "HEAD"])
    current_head = head_out.strip() if rc == 0 else ""

    pending_updates: Dict[str, Tuple[Any, Dict[str, Any], Optional[str]]] = {}

    for plan_id, item in list(executions.items()):
        if not isinstance(item, dict) or item.get("status") != "running":
            continue

        expected_started_at = item.get("startedAt")
        conv_id = item.get("conversationId")
        init_sha = item.get("initialHeadSha", "")

        # 1. Check if git commits were created since execution started
        if current_head and init_sha and current_head != init_sha:
            rc_anc, _, _ = _git_ops.run_git(repo_root, ["merge-base", "--is-ancestor", init_sha, current_head])
            if rc_anc == 0:
                pending_updates[plan_id] = (
                    expected_started_at,
                    {
                        "status": "completed",
                        "completedAt": _state.now_iso(),
                        "summary": "Plan execution completed (changes committed to repository).",
                        "completedSha": current_head[:7],
                    },
                    conv_id,
                )
                continue

        # 2. Check conversation activity if conversationId exists
        discovered_conv = None
        if not conv_id:
            discovered_conv = _agent.find_conversation_for_plan(plan_id, item.get("title", ""))
            conv_id = discovered_conv

        if conv_id and conv_id != "foreground-agent":
            if not _agent.is_conversation_active(conv_id, max_age_seconds=900):
                conv_dir = _state._resolve_brain_conv_dir(conv_id)
                t_file = (conv_dir / ".system_generated" / "logs" / "transcript.jsonl") if conv_dir else None
                parsed = _agent.read_last_transcript_step(t_file) if (t_file and t_file.exists()) else None
                fields: Dict[str, Any] = {"completedAt": _state.now_iso()}
                if discovered_conv:
                    fields["conversationId"] = discovered_conv
                if parsed is not None:
                    step_status = parsed.get("status")
                    step_type = parsed.get("type")
                    if step_status in ("ERROR", "CANCELLED", "CANCELED"):
                        fields["status"] = "interrupted"
                        fields["summary"] = "Agent execution was interrupted or cancelled before completion. Click Continue Execution to resume."
                    elif step_type == "PLANNER_RESPONSE" and not parsed.get("tool_calls"):
                        fields["status"] = "completed"
                        fields["summary"] = "Plan execution completed by agent."
                    else:
                        fields["status"] = "interrupted"
                        fields["summary"] = "Execution was interrupted before completion. Click Continue Execution to resume."
                else:
                    fields["status"] = "interrupted"
                    fields["summary"] = (
                        "Execution was interrupted before completion. Click Continue Execution to resume."
                        if (t_file and t_file.exists())
                        else "Agent process exited before committing changes. Click Continue Execution to resume."
                    )
                pending_updates[plan_id] = (expected_started_at, fields, conv_id)
            elif discovered_conv:
                pending_updates[plan_id] = (expected_started_at, {"conversationId": discovered_conv}, None)
        else:
            started = item.get("startedAt")
            if started:
                try:
                    s_dt = datetime.datetime.fromisoformat(started)
                    elapsed = (datetime.datetime.now(datetime.timezone.utc) - s_dt).total_seconds()
                    if elapsed > 900:
                        pending_updates[plan_id] = (
                            expected_started_at,
                            {
                                "status": "interrupted",
                                "completedAt": _state.now_iso(),
                                "summary": "Execution timed out. Click Continue Execution to resume.",
                            },
                            None,
                        )
                except Exception:
                    pass

    if pending_updates:
        convs_to_remove: List[str] = []
        with _state.StateLock():
            latest_state = load_execution_state(repo_root)
            latest_execs = latest_state.setdefault("executions", {})
            modified = False
            for plan_id, (expected_started_at, fields, conv_rm) in pending_updates.items():
                cur = latest_execs.get(plan_id)
                if (
                    isinstance(cur, dict)
                    and cur.get("status") == "running"
                    and cur.get("startedAt") == expected_started_at
                ):
                    cur.update(fields)
                    modified = True
                    if conv_rm:
                        convs_to_remove.append(conv_rm)
            if modified:
                save_execution_state(repo_root, latest_state)
            executions = latest_execs
        for cid in convs_to_remove:
            _agent.remove_active_conversation(cid)

    return {"ok": True, "executions": executions}


def execute_plan_in_agent(repo_root: Path, plan_id: str, spawn_agent: bool = True) -> Dict[str, Any]:
    """
    Prepare prompt or launch detached agent conversation for an approved next step plan.
    Tracks execution status and progress in execution_state.json.
    """
    repo_root = Path(repo_root).resolve()
    ns_dir = repo_root / ".antigravity" / _state.NEXT_STEPS_DIR_NAME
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
        info, _ = _git_ops.get_youngest_commit(repo_root, limit=1)
        head_sha = info["sha"] if info else ""

        # Active execution mutex check & slot reservation under StateLock
        prev_existing: Optional[Dict[str, Any]] = None
        with _state.StateLock():
            exec_state = load_execution_state(repo_root)
            executions = exec_state.setdefault("executions", {})
            existing = executions.get(clean_id)
            if not existing:
                for k, v in executions.items():
                    if k == clean_id or is_plan_id_match(k, clean_id):
                        existing = v
                        break
            if isinstance(existing, dict) and existing.get("status") == "running":
                existing_conv = existing.get("conversationId") or _agent.find_conversation_for_plan(clean_id, title)
                just_reserved = False
                if not existing_conv and existing.get("startedAt"):
                    try:
                        s_dt = datetime.datetime.fromisoformat(str(existing["startedAt"]).replace("Z", "+00:00"))
                        if s_dt.tzinfo is None:
                            s_dt = s_dt.replace(tzinfo=datetime.timezone.utc)
                        if (datetime.datetime.now(datetime.timezone.utc) - s_dt).total_seconds() < 30:
                            just_reserved = True
                    except Exception:
                        pass
                if just_reserved or (existing_conv and _agent.is_conversation_active(existing_conv)):
                    return {
                        "ok": False,
                        "alreadyRunning": True,
                        "conversationId": existing_conv,
                        "error": "Plan is already executing in an active agent conversation.",
                    }
            if spawn_agent:
                prev_existing = dict(existing) if isinstance(existing, dict) else None
                executions[clean_id] = {
                    "planId": clean_id,
                    "title": title,
                    "status": "running",
                    "startedAt": _state.now_iso(),
                    "completedAt": None,
                    "conversationId": None,
                    "summary": "Launching agent conversation…",
                    "initialHeadSha": head_sha,
                }
                save_execution_state(repo_root, exec_state)

        conv_id = spawn_plan_agent(repo_root, title, plan_content) if spawn_agent else "foreground-agent"
        prompt_text = f"[NEXT-STEPS-SESSION]\nImplement the approved plan '{title}':\n\n{plan_content}"

        exec_record: Optional[Dict[str, Any]] = None
        if spawn_agent:
            if conv_id:
                with _state.StateLock():
                    exec_state = load_execution_state(repo_root)
                    executions = exec_state.setdefault("executions", {})
                    rec = executions.get(clean_id)
                    if not isinstance(rec, dict):
                        rec = {
                            "planId": clean_id,
                            "title": title,
                            "status": "running",
                            "startedAt": _state.now_iso(),
                            "completedAt": None,
                            "initialHeadSha": head_sha,
                        }
                        executions[clean_id] = rec
                    rec["conversationId"] = conv_id
                    rec["summary"] = "Executing implementation plan in agent…"
                    save_execution_state(repo_root, exec_state)
                    exec_record = dict(rec)
                _agent.track_active_conversation(conv_id)
            else:
                with _state.StateLock():
                    exec_state = load_execution_state(repo_root)
                    executions = exec_state.setdefault("executions", {})
                    if prev_existing is not None:
                        executions[clean_id] = prev_existing
                    else:
                        executions.pop(clean_id, None)
                    save_execution_state(repo_root, exec_state)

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

