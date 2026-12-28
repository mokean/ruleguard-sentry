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


def test_strict_validation_rejects_typo_repo_and_hallucinated_file():
    with pytest.raises(FileNotFoundError):
        tools.verify_referenced_paths("/nonexistent/target_reps/repo", ["AGENTS.md"])
    with pytest.raises(FileNotFoundError):
        tools.verify_package_scripts(SAMPLE_REPO, ["AGENTS.md", ".does-not-exist"])
    with pytest.raises(FileNotFoundError):
        tools.detect_rule_conflicts(SAMPLE_REPO, ["NONEXISTENT.md"])


def test_symlink_deduplication_and_nested_discovery(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Root rules\nCheck `src/app.ts`\n")
    (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")
    pkg = tmp_path / "packages" / "cli"
    (pkg / "src").mkdir(parents=True)
    (pkg / "src" / "bin.ts").write_text("export {};\n")
    (pkg / "AGENTS.md").write_text("# CLI rules\nCheck `src/bin.ts`\n")

    disc = tools.discover_rule_files(str(tmp_path))
    assert disc["rule_files"] == ["AGENTS.md", "packages/cli/AGENTS.md"]
    assert disc["symlinks"] == [{"path": "CLAUDE.md", "target": "AGENTS.md"}]

    vp = tools.verify_referenced_paths(str(tmp_path), ["AGENTS.md", "CLAUDE.md", "packages/cli/AGENTS.md"])
    assert vp["checked_rule_files"] == ["AGENTS.md", "packages/cli/AGENTS.md"]
    assert len(vp["symlinks_deduped"]) == 1
    assert any(v["path"] == "src/bin.ts" for v in vp["valid_paths"])
