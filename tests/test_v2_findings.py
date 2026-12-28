"""Tests for gitignored/generated path classification and the harness verified-findings block."""
import shutil
import subprocess
from pathlib import Path

import pytest

from ruleguard import tools
from ruleguard.agent import FINDINGS_HEADER, RunMetrics, _compact_tool_result_for_llm, build_verified_findings


def _git_repo(tmp_path: Path) -> Path:
    if shutil.which("git") is None:
        pytest.skip("git not installed")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".gitignore").write_text("docs/generated.md\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('ok')\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "AGENTS.md").write_text(
        "Read `src/app.py`. The page `docs/generated.md` is generated at build time. "
        "Old helper: `src/missing_helper.py`.\n"
    )
    return tmp_path


def test_gitignored_absent_path_is_not_reported_as_stale(tmp_path):
    repo = _git_repo(tmp_path)
    res = tools.verify_referenced_paths(str(repo), ["AGENTS.md"])
    generated = {g["path"] for g in res["generated_or_gitignored_paths"]}
    missing = {m["path"] for m in res["missing_paths"]}
    assert "docs/generated.md" in generated
    assert "docs/generated.md" not in missing
    assert "src/missing_helper.py" in missing
    assert res["total_checked_paths"] == (
        len(res["valid_paths"])
        + len(res["build_artifact_paths"])
        + len(res["generated_or_gitignored_paths"])
        + len(res["missing_paths"])
    )


def test_compact_summary_reports_valid_of_total_checked(tmp_path):
    repo = _git_repo(tmp_path)
    res = tools.verify_referenced_paths(str(repo), ["AGENTS.md"])
    compact = _compact_tool_result_for_llm("verify_referenced_paths", res)
    assert compact["path_count_summary"].startswith(
        f"{compact['valid_path_count']} of {compact['total_checked_paths']} checked paths exist on disk"
    )
    assert compact["generated_or_gitignored_count"] == 1
    assert compact["missing_path_count"] == 1


def test_verified_findings_block_is_consistent(tmp_path):
    repo = _git_repo(tmp_path)
    results = {
        "discover_rule_files": {"rule_files": ["AGENTS.md"], "symlinks": []},
        "verify_referenced_paths": tools.verify_referenced_paths(str(repo), ["AGENTS.md"]),
    }
    metrics = RunMetrics(mode="fixed", provider="test", model="test", conversation_id="t")
    block = build_verified_findings(results, metrics)
    assert block.startswith(FINDINGS_HEADER)
    assert "1 of 3 checked paths exist on disk; 1 absent generated/gitignored outputs (not stale); 1 stale (missing)." in block
    assert "generated/gitignored, not stale: docs/generated.md" in block
    assert "stale: src/missing_helper.py" in block
    assert "Not every check ran" in block
