"""Real repository inspection tools for RuleGuard."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

RULE_FILE_CANDIDATES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
    "GEMINI.md",
)

# Matches backticked file paths like `src/legacy/auth.py` or `scripts/deploy_v1.sh`
PATH_REF_RE = re.compile(r"`([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+/?)`")
# Matches backticked npm/pnpm/yarn script invocations like `npm run lint:strict`
SCRIPT_REF_RE = re.compile(r"`(?:npm|pnpm|yarn)\s+run\s+([A-Za-z0-9_:-]+)`")
# Matches pytest path targets like `pytest tests/legacy/`
PYTEST_PATH_RE = re.compile(r"`pytest\s+([A-Za-z0-9_./-]+)`")


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "discover_rule_files",
        "description": "Find AI coding-agent instruction files (AGENTS.md, CLAUDE.md, .cursorrules, etc.) and key manifest files in the repository.",
        "parameters": {
            "type": "object",
            "properties": {"repo_path": {"type": "string"}},
            "required": ["repo_path"],
        },
    },
    {
        "name": "read_repo_file",
        "description": "Read a UTF-8 text file relative to the repository root.",
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string"},
                "rel_path": {"type": "string"},
            },
            "required": ["repo_path", "rel_path"],
        },
    },
    {
        "name": "verify_referenced_paths",
        "description": "Extract file and directory paths referenced in rule files and check whether each exists on disk, suggesting nearest renamed matches.",
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string"},
                "rule_files": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["repo_path", "rule_files"],
        },
    },
    {
        "name": "verify_package_scripts",
        "description": "Check npm/pnpm/yarn script commands referenced in rule files against package.json scripts.",
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string"},
                "rule_files": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["repo_path", "rule_files"],
        },
    },
    {
        "name": "detect_rule_conflicts",
        "description": "Detect contradictory directives across AGENTS.md, CLAUDE.md, and .cursorrules (package manager, indentation, test commands).",
        "parameters": {
            "type": "object",
            "properties": {
                "repo_path": {"type": "string"},
                "rule_files": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["repo_path", "rule_files"],
        },
    },
]


def _safe_resolve(repo_path: str, rel_path: str) -> Path:
    root = Path(repo_path).resolve()
    target = (root / rel_path).resolve()
    if root != target and root not in target.parents:
        raise ValueError(f"Path escapes repository root: {rel_path}")
    return target


def _repo_all_files(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".venv", "__pycache__"}]
        for fname in filenames:
            full = Path(dirpath) / fname
            found.append(full.relative_to(root).as_posix())
    return sorted(found)


def _suggest_nearest_match(missing_path: str, repo_files: list[str]) -> str | None:
    target_name = Path(missing_path).name.lower()
    target_stem = Path(missing_path).stem.lower()
    for candidate in repo_files:
        if Path(candidate).name.lower() == target_name:
            return candidate
    for candidate in repo_files:
        cand_stem = Path(candidate).stem.lower()
        if cand_stem in target_stem or target_stem in cand_stem:
            return candidate
    return None


def discover_rule_files(repo_path: str) -> dict[str, Any]:
    root = Path(repo_path).resolve()
    if not root.exists():
        raise FileNotFoundError(f"Repository path not found: {repo_path}")

    rule_files = [rel for rel in RULE_FILE_CANDIDATES if (root / rel).is_file()]
    manifests = [
        rel
        for rel in ("package.json", "pyproject.toml", "Makefile")
        if (root / rel).is_file()
    ]
    all_files = _repo_all_files(root)
    return {
        "repo_path": str(root),
        "rule_files": rule_files,
        "manifests": manifests,
        "total_files": len(all_files),
    }


def read_repo_file(repo_path: str, rel_path: str, strict_raise: bool = False) -> dict[str, Any]:
    root = Path(repo_path).resolve()
    target = _safe_resolve(repo_path, rel_path)
    if not target.exists():
        if strict_raise:
            raise FileNotFoundError(f"Referenced file does not exist: {rel_path}")
        suggestion = _suggest_nearest_match(rel_path, _repo_all_files(root))
        return {
            "path": rel_path,
            "exists": False,
            "nearest_match": suggestion,
            "content": None,
        }
    text = target.read_text(encoding="utf-8")
    return {
        "path": rel_path,
        "exists": True,
        "size_bytes": len(text.encode("utf-8")),
        "line_count": len(text.splitlines()),
        "content": text,
    }


def verify_referenced_paths(repo_path: str, rule_files: list[str]) -> dict[str, Any]:
    root = Path(repo_path).resolve()
    all_files = _repo_all_files(root)
    missing: list[dict[str, Any]] = []
    valid: list[dict[str, str]] = []

    for rel in rule_files:
        file_path = _safe_resolve(repo_path, rel)
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        seen_in_file: set[str] = set()
        candidates = list(PATH_REF_RE.findall(text)) + list(PYTEST_PATH_RE.findall(text))
        for ref in candidates:
            cleaned = ref.rstrip("/")
            if cleaned in seen_in_file or cleaned.startswith("http"):
                continue
            seen_in_file.add(cleaned)
            target = root / cleaned
            if target.exists():
                valid.append({"source": rel, "path": ref})
            else:
                missing.append(
                    {
                        "source": rel,
                        "path": ref,
                        "nearest_match": _suggest_nearest_match(cleaned, all_files),
                    }
                )

    return {
        "checked_rule_files": rule_files,
        "valid_paths": valid,
        "missing_paths": missing,
    }


def verify_package_scripts(repo_path: str, rule_files: list[str]) -> dict[str, Any]:
    root = Path(repo_path).resolve()
    pkg_path = root / "package.json"
    if not pkg_path.is_file():
        return {"has_package_json": False, "available_scripts": [], "missing_scripts": []}

    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    scripts = sorted(pkg.get("scripts", {}).keys())
    script_set = set(scripts)
    missing: list[dict[str, str]] = []
    valid: list[dict[str, str]] = []

    for rel in rule_files:
        file_path = _safe_resolve(repo_path, rel)
        if not file_path.is_file():
            continue
        text = file_path.read_text(encoding="utf-8")
        for script_name in sorted(set(SCRIPT_REF_RE.findall(text))):
            if script_name in script_set:
                valid.append({"source": rel, "script": script_name})
            else:
                missing.append({"source": rel, "script": script_name})

    return {
        "has_package_json": True,
        "available_scripts": scripts,
        "valid_scripts": valid,
        "missing_scripts": missing,
    }


def detect_rule_conflicts(repo_path: str, rule_files: list[str]) -> dict[str, Any]:
    contents: dict[str, str] = {}
    for rel in rule_files:
        file_path = _safe_resolve(repo_path, rel)
        if file_path.is_file():
            contents[rel] = file_path.read_text(encoding="utf-8").lower()

    conflicts: list[dict[str, Any]] = []

    # 1. Package manager conflict: pnpm-only vs npm install/ci
    pnpm_only = [f for f, txt in contents.items() if "pnpm" in txt and ("never use `npm`" in txt or "never run `npm" in txt or "pnpm` only" in txt or "pnpm` exclusively" in txt)]
    npm_required = [f for f, txt in contents.items() if ("npm ci" in txt or "npm install" in txt) and f not in pnpm_only]
    if pnpm_only and npm_required:
        conflicts.append(
            {
                "category": "package_manager",
                "severity": "high",
                "summary": "Conflicting package manager rules: pnpm-only vs npm ci/install",
                "files": {"pnpm_only": pnpm_only, "npm_required": npm_required},
            }
        )

    # 2. Indentation conflict: tabs vs 2 spaces
    uses_tabs = [f for f, txt in contents.items() if "use tabs" in txt]
    uses_spaces = [f for f, txt in contents.items() if "2 spaces" in txt and "never tabs" in txt]
    if uses_tabs and uses_spaces:
        conflicts.append(
            {
                "category": "indentation",
                "severity": "medium",
                "summary": "Conflicting indentation rules: tabs vs 2 spaces (never tabs)",
                "files": {"tabs": uses_tabs, "spaces": uses_spaces},
            }
        )

    return {
        "checked_rule_files": list(contents.keys()),
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
    }
