"""box/tvbox-bigfiles: the list of big files this box has opted to sync."""
import subprocess
import sys
import time
from importlib import machinery, util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROGRAM = ROOT / "box" / "tvbox-bigfiles"


def load():
    loader = machinery.SourceFileLoader("bigfiles", str(PROGRAM))
    spec = util.spec_from_loader("bigfiles", loader)
    mod = util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


bf = load()

ODD = "bigfiles/broll/b-roll [take 2] *final*?{a}\\.mov"


@pytest.fixture
def folder(tmp_path):
    d = tmp_path / "inside"
    d.mkdir()
    return d


@pytest.fixture
def state(tmp_path):
    d = tmp_path / "state"
    d.mkdir()
    return d


@pytest.fixture
def run(folder, state, monkeypatch):
    monkeypatch.setenv("TVBOX_INSIDE", str(folder))
    monkeypatch.setenv("TVBOX_STATE", str(state))
    return lambda *argv: bf.main(list(argv))


def test_line_round_trips_pattern_characters():
    assert bf.to_line("bigfiles/broll/a.mov") == "!/bigfiles/broll/a.mov"
    assert bf.to_line(ODD) == "!/bigfiles/broll/b-roll \\[take 2\\] \\*final\\*\\?\\{a\\}\\\\.mov"
    assert bf.from_line(bf.to_line(ODD)) == ODD


def test_pattern_characters_round_trip_one_by_one():
    for c in "\\*?[]{}":
        rel = "bigfiles/x%sy" % c
        assert bf.to_line(rel) == "!/bigfiles/x\\%sy" % c
        assert bf.from_line(bf.to_line(rel)) == rel


def test_inner_spaces_stay_allowed():
    rel = "bigfiles/b roll/ take 2.mov"
    assert bf.from_line(bf.to_line(rel)) == rel


UNREADABLE = ["bigfiles/a\rb.mov", "bigfiles/a\u2028b", "bigfiles/a\u2029b", "bigfiles/a\x0cb",
              "bigfiles/\x85x", "bigfiles/a\x7fb", "bigfiles/a\tb", "bigfiles/a ", "bigfiles/a/b "]


@pytest.mark.parametrize("bad", UNREADABLE)
def test_names_syncthing_would_misread_are_refused(bad):
    with pytest.raises(ValueError):
        bf.to_line(bad)
    assert bf.from_line("!/" + bad) is None


def test_rules_split_only_on_newline(folder, state):
    (folder / ".stignore-bigfiles").write_text("!/bigfiles/a\rb.mov\n", newline="")
    with bf.Rules(folder, state) as r:
        assert r.paths == [] and r.dropped == ["!/bigfiles/a\rb.mov"]


@pytest.mark.parametrize("bad", ["doc/x.md", "bigfiles", "bigfiles/", "bigfiles/../doc/x",
                                 "bigfiles/a//b", "bigfiles/a\nb", "/bigfiles/a"])
def test_to_line_refuses(bad):
    with pytest.raises(ValueError):
        bf.to_line(bad)


@pytest.mark.parametrize("line", ["!/doc", "!/bigfiles/../CLAUDE.md", "*", "/bigfiles/a",
                                  "#include other", "(?i)!/bigfiles/a", "!bigfiles/a", ""])
def test_from_line_refuses(line):
    assert bf.from_line(line) is None


def test_rules_cover_files_below_a_directory_line(folder, state):
    (folder / ".stignore-bigfiles").write_text("!/bigfiles/review\n!/bigfiles/broll/a.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.covers("bigfiles/review/sub/c.mp4") and r.covers("bigfiles/broll/a.mov")
        assert not r.covers("bigfiles/reviewer/x.mp4") and not r.covers("bigfiles/broll/b.mov")
        assert r.add("bigfiles/review/x.mp4") is False and r.add("bigfiles/new/d.mov") is True
        assert r.save() is True and r.save() is False


def test_rules_remove_and_dropped(folder, state):
    (folder / ".stignore-bigfiles").write_text("!/bigfiles/a.mov\n!/src\n!/bigfiles/b.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.paths == ["bigfiles/a.mov", "bigfiles/b.mov"]
        assert r.dropped == ["!/src"]
        r.remove("bigfiles/a.mov")
        assert r.save() is True
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/b.mov\n"


def test_tidy_creates_the_file_and_drops_other_lines(folder, state, run):
    assert run("tidy") == 0 and (folder / ".stignore-bigfiles").read_text() == ""
    (folder / ".stignore-bigfiles").write_text("!/bigfiles/a.mov\n!/src\n!/bigfiles/../x\n")
    assert run("tidy") == 0
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/a.mov\n"


def test_bad_usage_exits_2(run):
    assert run() == 2
    assert run("nonsense") == 2


HOLDER = """
import sys, time
from importlib import machinery, util
loader = machinery.SourceFileLoader("bigfiles", sys.argv[1])
spec = util.spec_from_loader("bigfiles", loader)
mod = util.module_from_spec(spec)
loader.exec_module(mod)
with mod.Rules(sys.argv[2], sys.argv[3]) as r:
    print("in", flush=True)
    r.add("bigfiles/from-child.mov")
    r.save()
    time.sleep(0.5)
    print("out", flush=True)
"""


def test_two_holders_of_the_lock_take_turns(folder, state):
    child = subprocess.Popen([sys.executable, "-c", HOLDER, str(PROGRAM), str(folder), str(state)],
                             stdout=subprocess.PIPE, text=True)
    try:
        assert child.stdout.readline().strip() == "in"      # the child holds the lock
        start = time.monotonic()
        with bf.Rules(folder, state) as r:                  # blocks until the child leaves
            waited = time.monotonic() - start
            assert child.stdout.readline().strip() == "out"  # the child had already finished
            assert r.paths == ["bigfiles/from-child.mov"]    # and we see what it saved
        assert waited >= 0.2
    finally:
        child.wait(timeout=10)
