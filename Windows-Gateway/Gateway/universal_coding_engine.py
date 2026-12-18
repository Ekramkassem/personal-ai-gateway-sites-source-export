"""Universal, model-neutral coding workflow primitives for Personal AI Gateway.

This module orchestrates project discovery, task classification, bounded planning,
and durable checkpoints. It does not call or select an AI model and does not run
commands by itself; execution is delegated to the existing Windows/GNE layer.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
STATE_DIR = ROOT.parent / "Memory" / "UniversalCoding"
DB = STATE_DIR / "sessions.sqlite3"
MAX_FILES = 2500
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PLAN_STEPS = 32
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "vendor", ".venv", "venv",
    "__pycache__", "bin", "obj", "dist", "build", ".next", ".turbo",
    ".idea", ".vs", "coverage", "target"
}
MANIFESTS = {
    "package.json": "javascript",
    "pyproject.toml": "python",
    "requirements.txt": "python",
    "Pipfile": "python",
    "Cargo.toml": "rust",
    "go.mod": "go",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "kotlin",
    "*.sln": "dotnet",
    "*.csproj": "dotnet",
    "composer.json": "php",
    "Gemfile": "ruby",
}
SOURCE_EXTS = {
    ".py", ".pyi", ".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx",
    ".cs", ".fs", ".vb", ".java", ".kt", ".go", ".rs", ".php",
    ".rb", ".swift", ".c", ".cc", ".cpp", ".h", ".hpp", ".sql",
    ".html", ".css", ".scss", ".vue", ".svelte", ".sh", ".ps1",
    ".yml", ".yaml", ".json", ".toml", ".xml"
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_root(root: str | os.PathLike[str]) -> Path:
    p = Path(root).expanduser().resolve(strict=True)
    if not p.is_dir():
        raise ValueError("Project root must be an existing directory")
    return p


def _inside(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def discover_project(root: str | os.PathLike[str], *, max_files: int = MAX_FILES) -> dict[str, Any]:
    """Bounded, read-only project inventory; skips generated/dependency trees."""
    base = _canonical_root(root)
    if type(max_files) is not int or not 1 <= max_files <= MAX_FILES:
        raise ValueError("max_files must be between 1 and MAX_FILES")

    manifests: list[str] = []
    files: list[dict[str, Any]] = []
    languages: dict[str, int] = {}
    tests: list[str] = []
    truncated = False

    for current, dirs, names in os.walk(base, followlinks=False):
        here = Path(current)
        dirs[:] = sorted(
            d for d in dirs
            if d not in SKIP_DIRS and not (here / d).is_symlink()
        )
        for name in sorted(names):
            p = here / name
            if p.is_symlink() or not _inside(base, p):
                continue
            rel = p.relative_to(base).as_posix()
            if name in MANIFESTS or any(
                key.startswith("*.") and p.match(key) for key in MANIFESTS
            ):
                manifests.append(rel)
            ext = p.suffix.lower()
            if ext in SOURCE_EXTS:
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if size > MAX_FILE_BYTES or ext in {".json", ".toml", ".xml", ".yml", ".yaml"}:
                    continue
                files.append({"path": rel, "bytes": size, "extension": ext})
                languages[ext] = languages.get(ext, 0) + 1
                if re.search(r"(^|/)(test|tests|__tests__)(/|$)|(^|/)[^/]*(test|spec)\\.", rel, re.I):
                    tests.append(rel)
                if len(files) >= max_files:
                    truncated = True
                    break
        if truncated:
            break

    files.sort(key=lambda x: x["path"])
    return {
        "root": str(base),
        "project_name": base.name,
        "manifests": sorted(set(manifests)),
        "source_file_count": len(files),
        "files": files,
        "language_extensions": dict(sorted(languages.items(), key=lambda x: (-x[1], x[0]))),
        "test_candidates": sorted(tests)[:300],
        "truncated": truncated,
        "generated_at": utc_now(),
    }


def classify_task(description: str) -> dict[str, Any]:
    if not isinstance(description, str) or not description.strip() or len(description) > 12000:
        raise ValueError("Task description must contain 1..12000 characters")
    s = description.lower()
    complex_terms = ("architecture", "refactor", "migration", "redesign", "performance",
                     "concurrency", "security", "multiple projects", "cross-platform")
    medium_terms = ("feature", "endpoint", "integration", "component", "workflow",
                    "database", "api", "test suite")
    if any(x in s for x in complex_terms):
        tier = "deep"
        budget = {"max_steps": 24, "max_parallel_groups": 6, "verification": "full_regression"}
    elif any(x in s for x in medium_terms):
        tier = "standard"
        budget = {"max_steps": 12, "max_parallel_groups": 3, "verification": "targeted_plus_regression"}
    else:
        tier = "fast"
        budget = {"max_steps": 7, "max_parallel_groups": 1, "verification": "focused"}
    return {"tier": tier, "budget": budget, "description_sha256": hashlib.sha256(description.encode()).hexdigest()}


def build_plan(description: str, project: dict[str, Any]) -> dict[str, Any]:
    """Create a deterministic task skeleton; GPT/owner supplies task-specific decisions."""
    classification = classify_task(description)
    tier = classification["tier"]
    steps = [
        {"id": "inspect", "kind": "read", "depends_on": [], "parallel_group": 0,
         "goal": "Inspect the relevant project files, manifests, and current working-tree state."},
        {"id": "context", "kind": "read", "depends_on": ["inspect"], "parallel_group": 0,
         "goal": "Build a minimal relevant context set and identify existing tests."},
        {"id": "plan", "kind": "plan", "depends_on": ["context"], "parallel_group": 0,
         "goal": "Define changes, dependencies, risks, and measurable acceptance criteria."},
        {"id": "implement", "kind": "write", "depends_on": ["plan"], "parallel_group": 1,
         "goal": "Implement only the approved changes in an isolated project workspace."},
        {"id": "verify", "kind": "test", "depends_on": ["implement"], "parallel_group": 2,
         "goal": "Run focused tests, static checks, and required regression tests."},
        {"id": "review", "kind": "review", "depends_on": ["verify"], "parallel_group": 3,
         "goal": "Review the diff, acceptance criteria, regressions, and test evidence."},
        {"id": "checkpoint", "kind": "persist", "depends_on": ["review"], "parallel_group": 4,
         "goal": "Persist receipts, changed-file hashes, test outcomes, and remaining work."},
    ]
    if tier == "deep":
        steps.insert(3, {"id": "decompose", "kind": "plan", "depends_on": ["plan"],
                         "parallel_group": 1, "goal": "Split independent workstreams and declare file ownership."})
        steps[4]["depends_on"] = ["decompose"]
    steps = steps[:classification["budget"]["max_steps"]]
    payload = {"version": 1, "project": project.get("project_name"),
               "classification": classification, "steps": steps,
               "model_dispatch": False, "execution_backend": "existing_gateway_gne"}
    payload["plan_sha256"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return payload


def _db():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    c.execute("""CREATE TABLE IF NOT EXISTS coding_sessions (
        id TEXT PRIMARY KEY, created TEXT NOT NULL, updated TEXT NOT NULL,
        project_root TEXT NOT NULL, task_sha256 TEXT NOT NULL,
        plan_sha256 TEXT NOT NULL, state TEXT NOT NULL,
        current_step TEXT NOT NULL, receipts_json TEXT NOT NULL
    )""")
    c.commit()
    return c


def create_session(project_root: str, description: str, plan: dict[str, Any]) -> dict[str, Any]:
    root = str(_canonical_root(project_root))
    if not isinstance(plan, dict) or plan.get("model_dispatch") is not False:
        raise ValueError("Invalid or model-dispatching plan")
    session_id = uuid.uuid4().hex
    now = utc_now()
    task_hash = hashlib.sha256(description.encode()).hexdigest()
    with closing(_db()) as c:
        c.execute("""INSERT INTO coding_sessions
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (session_id, now, now, root, task_hash, plan["plan_sha256"],
             "planned", plan["steps"][0]["id"], json.dumps({"plan": plan}, sort_keys=True)))
        c.commit()
    return get_session(session_id)


def get_session(session_id: str) -> dict[str, Any]:
    if not isinstance(session_id, str) or not re.fullmatch(r"[0-9a-f]{32}", session_id):
        raise ValueError("Invalid session ID")
    with closing(_db()) as c:
        row = c.execute("SELECT * FROM coding_sessions WHERE id=?", (session_id,)).fetchone()
    if not row:
        raise KeyError("Unknown coding session")
    out = dict(row)
    out["receipts"] = json.loads(out.pop("receipts_json"))
    return out


def record_step(session_id: str, step_id: str, state: str, receipt: dict[str, Any]) -> dict[str, Any]:
    if state not in {"completed", "failed", "blocked"}:
        raise ValueError("Invalid step state")
    if not isinstance(receipt, dict) or len(json.dumps(receipt)) > 65536:
        raise ValueError("Receipt must be a bounded object")
    session = get_session(session_id)
    if session["state"] in {"completed", "failed", "blocked"}:
        raise ValueError("Session is terminal and cannot accept more steps")
    plan = session["receipts"]["plan"]
    step_ids = [s["id"] for s in plan["steps"]]
    if step_id not in step_ids:
        raise ValueError("Unknown plan step")
    receipts = session["receipts"]
    prior = receipts.setdefault("steps", [])
    if any(x.get("step_id") == step_id for x in prior):
        raise ValueError("Step already has a receipt")
    completed = {x["step_id"] for x in prior if x.get("state") == "completed"}
    spec = next(x for x in plan["steps"] if x["id"] == step_id)
    if step_id != step_ids[len(prior)]:
        raise ValueError("Steps must be recorded in planned order")
    if not set(spec.get("depends_on", [])).issubset(completed):
        raise ValueError("Step dependencies are not complete")
    prior.append({"step_id": step_id, "state": state, "receipt": receipt, "recorded_at": utc_now()})
    index = len(prior)
    next_step = step_ids[index] if index < len(step_ids) else "done"
    overall = "failed" if state == "failed" else ("blocked" if state == "blocked" else ("completed" if next_step == "done" else "running"))
    with closing(_db()) as c:
        c.execute("""UPDATE coding_sessions SET updated=?, state=?, current_step=?, receipts_json=?
                     WHERE id=?""",
                  (utc_now(), overall, next_step, json.dumps(receipts, sort_keys=True), session_id))
        c.commit()
    return get_session(session_id)
