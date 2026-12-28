"""Real repository inspection tools for RuleGuard."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

RULE_FILE_CANDIDATES = (
    "AGENTS.md",
    "CLAUDE.md",
    ".cursorrules",
    ".github/copilot-instructions.md",
    "GEMINI.md",
)

RULE_BASENAMES = frozenset({"AGENTS.md", "CLAUDE.md", ".cursorrules", "GEMINI.md"})
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", "dist", "build", ".next"})
BUILD_ARTIFACT_PREFIXES = ("dist/", "build/", "src/generated/", ".next/")

# Matches backticked file paths like `src/legacy/auth.py` or `scripts/deploy_v1.sh`
PATH_REF_RE = re.compile(r"`([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+/?)`")
# Matches backticked npm/pnpm/yarn script invocations like `npm run lint:strict`
SCRIPT_REF_RE = re.compile(r"`(?:npm|pnpm|yarn)\s+run\s+([A-Za-z0-9_:-]+)`")
# Matches pytest path targets like `pytest tests/legacy/`
PYTEST_PATH_RE = re.compile(r"`pytest\s+([A-Za-z0-9_./-]+)`")


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "discover_rule_files",
        "description": "Find AI coding-agent instruction files (AGENTS.md, CLAUDE.md, .cursorrules, etc.) across the repo root and nested packages, deduplicating symlinks.",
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
        "description": "Extract file and directory paths referenced in rule files and check whether each exists on disk (root- or package-relative), suggesting nearest renamed matches.",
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
        "description": "Check npm/pnpm/yarn script commands referenced in rule files against root and package-local package.json scripts.",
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
        "description": "Detect contradictory directives across discovered rule files (package manager, indentation, test commands).",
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

# Bound-repo tool definitions for v2 real-LLM runs: repo_path is injected by the harness
# so small models cannot hallucinate typos in long filesystem paths.
BOUND_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "discover_rule_files",
        "description": "Find AI coding-agent instruction files (AGENTS.md, CLAUDE.md, .cursorrules, etc.) across the repo root and nested packages, deduplicating symlinks. Call this first.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
    {
        "name": "read_repo_file",
        "description": "Read a UTF-8 text file relative to the repository root.",
        "parameters": {
            "type": "object",
            "properties": {"rel_path": {"type": "string"}},
            "required": ["rel_path"],
        },
    },
    {
        "name": "verify_referenced_paths",
        "description": "Check whether file/directory paths referenced in the discovered rule_files exist on disk. Pass ONLY exact paths from discover_rule_files.",
        "parameters": {
            "type": "object",
            "properties": {"rule_files": {"type": "array", "items": {"type": "string"}}},
            "required": ["rule_files"],
        },
    },
    {
        "name": "verify_package_scripts",
        "description": "Check npm/pnpm/yarn scripts referenced in the discovered rule_files against root and package-local package.json. Pass ONLY exact paths from discover_rule_files.",
        "parameters": {
            "type": "object",
            "properties": {"rule_files": {"type": "array", "items": {"type": "string"}}},
            "required": ["rule_files"],
        },
    },
    {
        "name": "detect_rule_conflicts",
        "description": "Detect contradictory directives across the discovered rule_files. Pass ONLY exact paths from discover_rule_files.",
        "parameters": {
            "type": "object",
            "properties": {"rule_files": {"type": "array", "items": {"type": "string"}}},
            "required": ["rule_files"],
        },
    },
]


def _git_ignored_paths(root: Path, rel_paths: list[str]) -> set[str]:
    """Return the subset of repo-relative paths that git reports as ignored (e.g. generated docs).

    Uses `git check-ignore --no-index` so the check works on paths that do not exist on disk.
    Returns an empty set when the directory is not a git checkout or git is unavailable.
    """
    candidates = sorted({p for p in rel_paths if p})
    if not candidates or not (root / ".git").exists():
        return set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "check-ignore", "--no-index", "-z", "--stdin"],
            input="\0".join(candidates) + "\0",
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode not in (0, 1):  # 0 = some ignored, 1 = none ignored, others = error
        return set()
    return {p for p in proc.stdout.split("\0") if p}


def _require_repo_root(repo_path: str) -> Path:
    root = Path(repo_path).resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Repository path not found: {repo_path}")
    return root


def _safe_resolve(repo_path: str, rel_path: str) -> Path:
    root = _require_repo_root(repo_path)
    target = (root / rel_path).resolve()
    if root != target and root not in target.parents:
        raise ValueError(f"Path escapes repository root: {rel_path}")
    return target


def _validate_and_dedupe_rule_files(root: Path, rule_files: list[str]) -> tuple[list[str], list[dict[str, str]]]:
    """Validate that every requested rule file exists and deduplicate symlinks."""
    if not rule_files:
        raise ValueError("rule_files must be a non-empty list returned by discover_rule_files")

    canonical: list[str] = []
    seen_targets: dict[Path, str] = {}
    symlinks_skipped: list[dict[str, str]] = []

    for rel in rule_files:
        raw_path = root / rel
        if not raw_path.exists():
            raise FileNotFoundError(f"Requested rule file does not exist in repository: {rel}")
        resolved = raw_path.resolve()
        if root != resolved and root not in resolved.parents:
            raise ValueError(f"Path escapes repository root: {rel}")
        if not resolved.is_file():
            raise FileNotFoundError(f"Requested rule file is not a regular file: {rel}")
        if resolved in seen_targets:
            symlinks_skipped.append({"path": rel, "target": seen_targets[resolved]})
            continue
        seen_targets[resolved] = rel
        canonical.append(rel)

    return canonical, symlinks_skipped


def _repo_all_files(root: Path) -> list[str]:
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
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


def _looks_like_filesystem_path(ref: str) -> bool:
    """Filter out non-filesystem backticked tokens such as lint rule IDs (e.g. sentry-cli/no-foo)."""
    cleaned = ref.rstrip("/")
    if cleaned.startswith(("http://", "https://")):
        return False
    name = Path(cleaned).name
    if "." in name:
        return True
    if ref.endswith("/"):
        return True
    known_prefixes = (
        "src/",
        "test/",
        "tests/",
        "scripts/",
        "script/",
        "packages/",
        "apps/",
        "docs/",
        "lib/",
        "commands/",
        ".cursor/",
        ".agents/",
        ".github/",
    )
    return cleaned.startswith(known_prefixes)


def discover_rule_files(repo_path: str) -> dict[str, Any]:
    root = _require_repo_root(repo_path)

    discovered_raw: list[str] = []
    for rel in RULE_FILE_CANDIDATES:
        if (root / rel).is_file():
            discovered_raw.append(rel)

    # Also discover nested monorepo package rule files up to depth 2 (e.g. packages/cli/AGENTS.md)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = Path(dirpath).relative_to(root)
        depth = 0 if str(rel_dir) == "." else len(rel_dir.parts)
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        if depth == 0:
            continue
        if depth > 2:
            dirnames[:] = []
            continue
        for fname in sorted(filenames):
            if fname in RULE_BASENAMES:
                rel_posix = (rel_dir / fname).as_posix()
                if rel_posix not in discovered_raw:
                    discovered_raw.append(rel_posix)

    canonical: list[str] = []
    symlinks: list[dict[str, str]] = []
    seen_resolved: dict[Path, str] = {}

    # Prefer real files before symlinks so canonical list points to the real target
    ordered = sorted(discovered_raw, key=lambda r: ((root / r).is_symlink(), r))
    for rel in ordered:
        raw_p = root / rel
        resolved = raw_p.resolve()
        if resolved in seen_resolved:
            symlinks.append({"path": rel, "target": seen_resolved[resolved]})
            continue
        seen_resolved[resolved] = rel
        canonical.append(rel)

    manifests = [
        rel
        for rel in ("package.json", "pyproject.toml", "Makefile")
        if (root / rel).is_file()
    ]
    all_files = _repo_all_files(root)
    return {
        "repo_path": str(root),
        "rule_files": canonical,
        "symlinks": symlinks,
        "manifests": manifests,
        "total_files": len(all_files),
    }


def read_repo_file(repo_path: str, rel_path: str, strict_raise: bool = False) -> dict[str, Any]:
    root = _require_repo_root(repo_path)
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
    root = _require_repo_root(repo_path)
    canonical_files, symlinks_deduped = _validate_and_dedupe_rule_files(root, rule_files)
    all_files = _repo_all_files(root)
    missing: list[dict[str, Any]] = []
    build_artifacts: list[dict[str, str]] = []
    valid: list[dict[str, str]] = []
    absent: list[dict[str, Any]] = []  # referenced but not on disk; classified after the scan

    for rel in canonical_files:
        file_path = root / rel
        parent = file_path.parent
        text = file_path.read_text(encoding="utf-8")
        seen_in_file: set[str] = set()
        candidates = list(PATH_REF_RE.findall(text)) + list(PYTEST_PATH_RE.findall(text))
        for ref in candidates:
            cleaned = ref.rstrip("/")
            if cleaned in seen_in_file or not _looks_like_filesystem_path(ref):
                continue
            seen_in_file.add(cleaned)

            if cleaned.startswith("../"):
                continue
            # Check repo root, rule file's package dir, and package's src/ (+ TS ESM .js -> .ts)
            cand_paths = [cleaned]
            if cleaned.endswith(".js"):
                cand_paths.append(cleaned[:-3] + ".ts")
            exists = any(
                (root / c).exists()
                or (parent / c).exists()
                or (parent / "src" / c).exists()
                or (parent / "src" / "commands" / c).exists()
                or (parent / "src" / "lib" / c).exists()
                for c in cand_paths
            )
            if exists:
                valid.append({"source": rel, "path": ref})
            else:
                # Record every location the existence check looked at, so gitignore rules can be
                # evaluated against the same repo-relative candidates.
                lookup: list[str] = []
                for c in cand_paths:
                    for base in (root, parent, parent / "src", parent / "src" / "commands", parent / "src" / "lib"):
                        try:
                            lookup.append((base / c).resolve().relative_to(root).as_posix())
                        except ValueError:
                            continue
                absent.append(
                    {
                        "source": rel,
                        "path": ref,
                        "cleaned": cleaned,
                        "lookup": lookup,
                        "nearest_match": _suggest_nearest_match(cleaned, all_files),
                    }
                )

    ignored = _git_ignored_paths(root, [c for a in absent for c in a["lookup"]])
    generated: list[dict[str, Any]] = []
    for a in absent:
        entry = {"source": a["source"], "path": a["path"], "nearest_match": a["nearest_match"]}
        ignored_hit = next((c for c in a["lookup"] if c in ignored), None)
        if ignored_hit is not None:
            generated.append({**entry, "reason": "gitignored", "matched_ignore_path": ignored_hit})
        elif a["cleaned"].startswith(BUILD_ARTIFACT_PREFIXES):
            build_artifacts.append({"source": a["source"], "path": a["path"]})
        else:
            missing.append(entry)

    return {
        "checked_rule_files": canonical_files,
        "symlinks_deduped": symlinks_deduped,
        "valid_path_count": len(valid),
        "valid_paths": valid,
        "build_artifact_paths": build_artifacts,
        "generated_or_gitignored_paths": generated,
        "missing_paths": missing,
        "total_checked_paths": len(valid) + len(build_artifacts) + len(generated) + len(missing),
    }


def verify_package_scripts(repo_path: str, rule_files: list[str]) -> dict[str, Any]:
    root = _require_repo_root(repo_path)
    canonical_files, symlinks_deduped = _validate_and_dedupe_rule_files(root, rule_files)

    root_pkg = root / "package.json"
    root_scripts: set[str] = set()
    if root_pkg.is_file():
        root_scripts = set(json.loads(root_pkg.read_text(encoding="utf-8")).get("scripts", {}).keys())

    has_any_pkg = root_pkg.is_file()
    all_available: set[str] = set(root_scripts)
    missing: list[dict[str, str]] = []
    valid: list[dict[str, str]] = []

    for rel in canonical_files:
        file_path = root / rel
        local_scripts = set(root_scripts)
        local_pkg = file_path.parent / "package.json"
        if local_pkg.is_file():
            has_any_pkg = True
            pkg_scripts = set(json.loads(local_pkg.read_text(encoding="utf-8")).get("scripts", {}).keys())
            local_scripts |= pkg_scripts
            all_available |= pkg_scripts

        text = file_path.read_text(encoding="utf-8")
        for script_name in sorted(set(SCRIPT_REF_RE.findall(text))):
            if script_name in local_scripts:
                valid.append({"source": rel, "script": script_name})
            else:
                missing.append({"source": rel, "script": script_name})

    if not has_any_pkg:
        return {
            "checked_rule_files": canonical_files,
            "symlinks_deduped": symlinks_deduped,
            "has_package_json": False,
            "available_scripts": [],
            "valid_scripts": [],
            "missing_scripts": [],
        }

    return {
        "checked_rule_files": canonical_files,
        "symlinks_deduped": symlinks_deduped,
        "has_package_json": True,
        "available_scripts": sorted(all_available),
        "valid_scripts": valid,
        "missing_scripts": missing,
    }


def detect_rule_conflicts(repo_path: str, rule_files: list[str]) -> dict[str, Any]:
    root = _require_repo_root(repo_path)
    canonical_files, symlinks_deduped = _validate_and_dedupe_rule_files(root, rule_files)

    contents: dict[str, str] = {}
    for rel in canonical_files:
        contents[rel] = (root / rel).read_text(encoding="utf-8").lower()

    conflicts: list[dict[str, Any]] = []

    # 1. Package manager conflict: pnpm-only vs npm install/ci
    pnpm_only = [
        f
        for f, txt in contents.items()
        if "pnpm" in txt
        and (
            "never use `npm`" in txt
            or "never run `npm" in txt
            or "pnpm` only" in txt
            or "pnpm` exclusively" in txt
        )
    ]
    npm_required = [
        f
        for f, txt in contents.items()
        if ("npm ci" in txt or "npm install" in txt) and f not in pnpm_only
    ]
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
        "checked_rule_files": canonical_files,
        "symlinks_deduped": symlinks_deduped,
        "conflict_count": len(conflicts),
        "conflicts": conflicts,
    }
