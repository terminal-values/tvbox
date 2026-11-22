"""box/stignore: what Syncthing carries. Only TV's data, and never a file an
agent would take as instructions, or that runs code when its folder is
opened: those travel only by git, where tv catch-up shows them first (the
final review, 2026-10-29)."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINES = (ROOT / "box" / "stignore").read_text().splitlines()
AGENT_FILES = ["CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "AGENT.md", "GEMINI.md", ".claude",
               ".agents", ".codex", ".cursor", ".cursorrules", ".windsurfrules", ".mcp.json",
               ".envrc", ".vscode"]


def test_agent_files_are_ignored_everywhere_before_the_data_dirs_are_let_in():
    first_include = next(n for n, line in enumerate(LINES) if line.startswith("!"))
    for name in AGENT_FILES:
        # Unanchored (any directory) and (?i): a Mac's disk ignores case.
        assert f"(?i){name}" in LINES[:first_include], name


def test_only_tvs_data_dirs_are_let_in():
    assert [line for line in LINES if line.startswith("!")] == \
        ["!/doc", "!/www", "!/ledger", "!/entity", "!/site", "!/users"]
    assert LINES[-1] == "*"


def test_the_documents_rules_are_mains():
    assert "#include .stignore-bigfiles" not in LINES
    assert [line for line in LINES if line.startswith("!")] == \
        ["!/doc", "!/www", "!/ledger", "!/entity", "!/site", "!/users"]


def test_big_files_have_the_same_names_that_never_sync_then_the_list_then_nothing():
    big = (ROOT / "box" / "stignore-bigfiles").read_text().splitlines()
    never = lambda rules: [x for x in rules if x and not x.startswith(("//", "!", "/", "#")) and x != "*"]
    assert never(big) == never(LINES)
    assert big[-2:] == ["#include .stignore-bigfiles", "*"]
    assert not [x for x in big if x.startswith("!")]
