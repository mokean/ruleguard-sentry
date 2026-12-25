"""Unit tests for RuleGuard repository inspection tools."""

from pathlib import Path
import pytest

from ruleguard import tools

SAMPLE_REPO = str(Path(__file__).resolve().parents[1] / "fixtures" / "sample_repo")


def test_discover_rule_files():
    res = tools.discover_rule_files(SAMPLE_REPO)
    assert set(res["rule_files"]) == {"AGENTS.md", "CLAUDE.md", ".cursorrules"}
    assert "package.json" in res["manifests"]
    assert res["total_files"] >= 8


def test_read_repo_file_missing_strict_vs_safe():
    with pytest.raises(FileNotFoundError):
        tools.read_repo_file(SAMPLE_REPO, "src/legacy/auth.py", strict_raise=True)

    safe = tools.read_repo_file(SAMPLE_REPO, "src/legacy/auth.py", strict_raise=False)
    assert safe["exists"] is False
    assert safe["nearest_match"] == "src/auth.py"


def test_verify_referenced_paths_finds_stale_and_valid():
    res = tools.verify_referenced_paths(SAMPLE_REPO, ["AGENTS.md", "CLAUDE.md", ".cursorrules"])
    missing_paths = {item["path"] for item in res["missing_paths"]}
    assert "src/legacy/auth.py" in missing_paths
    assert "docs/architecture_v1.md" in missing_paths
    assert "scripts/deploy_v1.sh" in missing_paths
    assert "tests/legacy/" in missing_paths

    valid_paths = {item["path"] for item in res["valid_paths"]}
    assert "src/server.py" in valid_paths


def test_verify_package_scripts():
    res = tools.verify_package_scripts(SAMPLE_REPO, ["AGENTS.md", "CLAUDE.md", ".cursorrules"])
    assert res["has_package_json"] is True
    missing = {item["script"] for item in res["missing_scripts"]}
    assert "lint:strict" in missing
    assert "typecheck:ci" in missing
    valid = {item["script"] for item in res["valid_scripts"]}
    assert "test" in valid


def test_detect_rule_conflicts():
    res = tools.detect_rule_conflicts(SAMPLE_REPO, ["AGENTS.md", "CLAUDE.md", ".cursorrules"])
    categories = {c["category"] for c in res["conflicts"]}
    assert "package_manager" in categories
    assert "indentation" in categories
    assert res["conflict_count"] == 2
