"""Tests validating Agent Skills structure, Claude commands, and MCP config."""

from __future__ import annotations

import json
import re
from pathlib import Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_agent_skills_frontmatter_and_cli_references() -> None:
    skills_dir = _repo_root() / "skills"
    skill_files = sorted(skills_dir.glob("*/SKILL.md"))
    assert len(skill_files) == 4

    for sf in skill_files:
        text = sf.read_text(encoding="utf-8")
        fm = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
        assert fm is not None, f"Missing YAML frontmatter in {sf}"
        header = fm.group(1)
        assert re.search(r"^name:\s*\S+", header, re.MULTILINE), f"Missing name in {sf}"
        assert re.search(r"^description:\s*.+", header, re.MULTILINE), (
            f"Missing description in {sf}"
        )
        assert "lh-doctor" in text, f"Skill {sf} should reference lh-doctor verification"


def test_claude_commands_and_mcp_config() -> None:
    cmd_dir = _repo_root() / ".claude" / "commands"
    cmd_files = sorted(cmd_dir.glob("*.md"))
    assert {p.name for p in cmd_files} == {"lh-audit.md", "lh-profile.md", "lh-impact.md"}
    for cf in cmd_files:
        assert "lh-doctor" in cf.read_text(encoding="utf-8")

    cfg = json.loads((_repo_root() / "examples" / "mcp_config.json").read_text(encoding="utf-8"))
    assert cfg["mcpServers"]["lakehouse-doctor"]["args"] == ["mcp"]

    svg_text = (_repo_root() / "assets" / "demo-overview.svg").read_text(encoding="utf-8")
    assert "<svg" in svg_text and "lh-doctor" in svg_text
