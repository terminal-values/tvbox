"""box/tvbox-bigfiles: the list of big files this box has opted to sync."""
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit
from importlib import machinery, util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PROGRAM = ROOT / "box" / "tvbox-bigfiles"


sys.dont_write_bytecode = True  # loading the program must not leave box/__pycache__ behind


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


APIKEY = "test-api-key"
TVHOME_ID = "TVHOMEA-BCDEFGH-IJKLMNO-PQRSTUV-WXYZ234-5672345-ABCDEFG-HIJKLMN"


class FakeSyncthing:
    """Answers Syncthing's REST API from plain data the test sets."""

    def __init__(self):
        self.tree = {}          # path -> size, as db/browse reports it
        self.files = {}         # path -> the db/file answer; a missing path is a 404
        self.need = []          # [(path, size)]
        self.remote_need = set()
        self.my_id = "MYBOXAA-BCDEFGH-IJKLMNO-PQRSTUV-WXYZ234-5672345-ABCDEFG-HIJKLMN"
        self.page_size = None   # if set, pages hold this many entries whatever perpage says
        self.stuck = False      # if set, every page is the first page
        self.posts = []         # path and query of each POST
        self.server = None

    def browse(self, prefix):
        root = {}
        for path, size in self.tree.items():
            parts = path.split("/")
            if parts[:len(prefix)] != prefix:
                continue
            node = root
            for part in parts[len(prefix):-1]:
                node = node.setdefault(part, {})
            node[parts[-1]] = size

        def build(node):
            out = []
            for name, v in node.items():
                if isinstance(v, dict):
                    out.append({"name": name, "type": "FILE_INFO_TYPE_DIRECTORY", "children": build(v)})
                else:
                    out.append({"name": name, "type": "FILE_INFO_TYPE_FILE", "size": v})
            return out
        return build(root)

    def answer(self, method, path, query):
        folder = query.get("folder", [""])[0]
        if path.startswith("/rest/db/") and folder != "terminalvalues":
            return 404, {}
        if method == "POST" and path == "/rest/db/scan":
            return 200, {}
        if method != "GET":
            return 405, {}
        if path == "/rest/system/status":
            return 200, {"myID": self.my_id}
        if path == "/rest/db/browse":
            return 200, self.browse(query.get("prefix", [""])[0].strip("/").split("/"))
        if path == "/rest/db/file":
            f = self.files.get(query.get("file", [""])[0])
            return (200, f) if f is not None else (404, {})
        if path in ("/rest/db/need", "/rest/db/remoteneed"):
            if path == "/rest/db/remoteneed":
                if query.get("device", [""])[0] != TVHOME_ID:
                    return 404, {}
                items = [{"name": n, "size": 1} for n in sorted(self.remote_need)]
            else:
                items = [{"name": n, "size": z} for n, z in self.need]
            page, per = int(query.get("page", ["1"])[0]), int(query.get("perpage", ["1000"])[0])
            per = self.page_size or per
            page = 1 if self.stuck else page
            items = items[(page - 1) * per:page * per]
            if path == "/rest/db/remoteneed":
                return 200, {"files": items}
            return 200, {"progress": items[:1], "queued": items[1:2], "rest": items[2:]}
        return 404, {}

    def down(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def st(tmp_path, monkeypatch):
    fake = FakeSyncthing()

    class Handler(BaseHTTPRequestHandler):
        def respond(self, method):
            url = urlsplit(self.path)
            if self.headers.get("X-API-Key") != APIKEY:
                code, body = 403, {}
            else:
                code, body = fake.answer(method, url.path, parse_qs(url.query))
                if method == "POST":
                    fake.posts.append(self.path)
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.respond("GET")

        def do_POST(self):
            self.respond("POST")

        def log_message(self, *args):
            pass

    fake.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=fake.server.serve_forever, daemon=True).start()
    stdir = tmp_path / "syncthing"
    stdir.mkdir()
    (stdir / "config.xml").write_text("<configuration><gui><apikey>%s</apikey></gui></configuration>\n" % APIKEY)
    env = tmp_path / "tvhome.env"
    env.write_text("TVHOME_SYNCTHING_ID='%s'\n" % TVHOME_ID)
    monkeypatch.setenv("TVBOX_API", "http://127.0.0.1:%d" % fake.server.server_address[1])
    monkeypatch.setenv("TVBOX_ST", str(stdir))
    monkeypatch.setenv("TVBOX_ENV", str(env))
    yield fake
    try:
        fake.down()
    except Exception:
        pass


def sparse(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    open(path, "wb").truncate(size)


def set_up_listing(folder, st):
    st.tree = {"bigfiles/site/tv-talk-3.mp4": 2_900_000_000, "bigfiles/broll/sf-skyline.mov": 1_200_000_000,
               "bigfiles/review/cut.mp4": 800_000_000, "bigfiles/new/d.mov": 5}
    sparse(folder / "bigfiles/site/tv-talk-3.mp4", 2_900_000_000)
    sparse(folder / "bigfiles/broll/.syncthing.sf-skyline.mov.tmp", 480_000_000)
    (folder / "bigfiles/new").mkdir(parents=True)
    (folder / "bigfiles/new/d.mov").write_text("12345")
    (folder / ".stignore-bigfiles").write_text(
        "!/bigfiles/site\n!/bigfiles/broll/sf-skyline.mov\n!/bigfiles/new/d.mov\n")
    st.remote_need = {"bigfiles/new/d.mov"}


def test_list_shows_size_and_whether_each_file_is_here(folder, state, st, run, capsys):
    set_up_listing(folder, st)
    assert run("list", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert [(f["path"], f["state"], f["percent"]) for f in got["files"]] == [
        ("bigfiles/broll/sf-skyline.mov", "fetching", 40), ("bigfiles/new/d.mov", "sending", 100),
        ("bigfiles/review/cut.mp4", "absent", 0), ("bigfiles/site/tv-talk-3.mp4", "here", 100)]
    assert got["followed"] == ["bigfiles/site"]


def test_list_in_words(folder, state, st, run, capsys):
    set_up_listing(folder, st)
    assert run("list") == 0
    assert capsys.readouterr().out == (
        "bigfiles/                size     here\n"
        "  broll/sf-skyline.mov   1.2 GB   40%\n"
        "  new/d.mov              5 B      sending\n"
        "  review/cut.mp4         800 MB   -\n"
        "  site/tv-talk-3.mp4     2.9 GB   yes\n")


def test_nothing_there_yet(st, run, capsys):
    assert run("list") == 0 and "TVhome has no big files yet." in capsys.readouterr().out


def test_syncthing_down_is_exit_3(st, run, capsys):
    st.down()
    assert run("list") == 3
    assert "isn't answering" in capsys.readouterr().err


def test_the_client_answers_what_the_api_answers(st):
    st.tree = {"bigfiles/a/b.mov": 7}
    st.files = {"bigfiles/a/b.mov": {"global": {"size": 7}}}
    st.need = [("bigfiles/n%d" % i, i) for i in range(2500)]
    st.remote_need = {"bigfiles/r"}
    c = bf.Syncthing()
    assert c.browse() == {"bigfiles/a/b.mov": 7}
    assert c.file("bigfiles/a/b.mov") == {"global": {"size": 7}} and c.file("bigfiles/zz") is None
    assert c.need() == [("bigfiles/n%d" % i, i) for i in range(2500)]
    assert c.remote_need() == {"bigfiles/r"}
    assert c.my_short_id() == st.my_id[:7]
    c.scan()
    assert st.posts == ["/rest/db/scan?folder=terminalvalues"]


def test_the_client_ignores_proxy_settings(st, monkeypatch):
    monkeypatch.setenv("all_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    st.tree = {"bigfiles/a.mov": 1}
    assert bf.Syncthing().browse() == {"bigfiles/a.mov": 1}


def test_a_wrong_api_key_is_not_answering(st, tmp_path, monkeypatch):
    (tmp_path / "syncthing" / "config.xml").write_text("<apikey>wrong</apikey>")
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().browse()


def test_need_keeps_going_past_a_short_page(st):
    st.need = [("bigfiles/n%d" % i, i) for i in range(25)]
    st.page_size = 7            # every page is shorter than the perpage asked for
    assert bf.Syncthing().need() == [("bigfiles/n%d" % i, i) for i in range(25)]
    st.remote_need = {"bigfiles/r%d" % i for i in range(25)}
    assert bf.Syncthing().remote_need() == st.remote_need


def test_need_returns_a_name_seen_on_two_pages_once(st):
    st.need = [("bigfiles/a", 1), ("bigfiles/b", 2), ("bigfiles/a", 1), ("bigfiles/c", 3)]
    st.page_size = 2
    assert bf.Syncthing().need() == [("bigfiles/a", 1), ("bigfiles/b", 2), ("bigfiles/c", 3)]


def test_a_server_that_ignores_page_is_unreachable(st, monkeypatch):
    monkeypatch.setattr(bf, "MAX_PAGES", 5)
    st.need = [("bigfiles/a", 1), ("bigfiles/b", 2)]
    st.stuck = True
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().need()
    st.remote_need = {"bigfiles/a"}
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().remote_need()


def test_sync_a_file_adds_its_line_and_scans(folder, st, run, capsys):
    st.tree = {"bigfiles/broll/a.mov": 1_200_000_000, "bigfiles/broll/b.mov": 900_000_000}
    assert run("sync", "bigfiles/broll/a.mov") == 0
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/broll/a.mov\n"
    assert st.posts == ["/rest/db/scan?folder=terminalvalues"]
    assert capsys.readouterr().out == "Fetching 1 file, 1.2 GB. tv sync shows progress.\n"


@pytest.mark.parametrize("arg", ["bigfiles/broll/", "bigfiles/broll"])
def test_sync_a_directory_adds_one_line(folder, st, run, capsys, arg):
    st.tree = {"bigfiles/broll/a.mov": 1_200_000_000, "bigfiles/broll/b.mov": 900_000_000,
               "bigfiles/other/c.mov": 5}
    assert run("sync", arg) == 0
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/broll\n"
    assert capsys.readouterr().out == "Fetching 2 files, 2.1 GB. tv sync shows progress.\n"


def test_sync_through_a_symlink(folder, st, run, capsys):
    st.tree = {"bigfiles/doc/talks/x.mp4": 3_000_000_000}
    (folder / "doc/talks").mkdir(parents=True)
    os.symlink("../../bigfiles/doc/talks/x.mp4", folder / "doc/talks/x.mp4")
    assert run("sync", "doc/talks/x.mp4") == 0
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/doc/talks/x.mp4\n"
    assert capsys.readouterr().out == "Fetching 1 file, 3.0 GB. tv sync shows progress.\n"


def test_sync_twice_changes_nothing(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}
    assert run("sync", "bigfiles/a.mov") == 0
    capsys.readouterr()
    (folder / "bigfiles").mkdir()
    (folder / "bigfiles/a.mov").write_text("12345")
    before = (folder / ".stignore-bigfiles").read_text()
    assert run("sync", "bigfiles/a.mov") == 0
    assert (folder / ".stignore-bigfiles").read_text() == before
    assert len(st.posts) == 1
    assert capsys.readouterr().out == "Already here.\n"


def test_sync_refuses_what_isnt_a_big_file(folder, st, run, capsys):
    (folder / "doc").mkdir()
    (folder / "doc/notes.md").write_text("x")
    os.symlink("notes.md", folder / "doc/alias.md")
    for arg in ["doc/notes.md", "doc/alias.md", "bigfiles/nope.mov", "bigfiles/../doc/notes.md"]:
        assert run("sync", arg) == 2
        assert arg in capsys.readouterr().err
    assert not (folder / ".stignore-bigfiles").exists()
    assert st.posts == []


def test_sync_refuses_an_absolute_symlink(folder, st, run):
    st.tree = {"bigfiles/a.mov": 5}
    os.symlink("/etc/hostname", folder / "link")
    assert run("sync", "link") == 2 and st.posts == []


def test_sync_checks_every_argument_before_changing_anything(folder, st, run):
    st.tree = {"bigfiles/a.mov": 5}
    assert run("sync", "bigfiles/a.mov", "bigfiles/nope.mov") == 2
    assert not (folder / ".stignore-bigfiles").exists() and st.posts == []


def test_sync_with_syncthing_down_changes_nothing(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}
    (folder / ".stignore-bigfiles").write_text("!/bigfiles/old.mov\n")
    st.down()
    assert run("sync", "bigfiles/a.mov") == 3
    assert "isn't answering" in capsys.readouterr().err
    assert (folder / ".stignore-bigfiles").read_text() == "!/bigfiles/old.mov\n"


def test_sync_wait_returns_when_the_file_is_whole(folder, st, run, capsys, monkeypatch):
    monkeypatch.setattr(bf, "POLL", 0.1)
    st.tree = {"bigfiles/a.mov": 5}
    (folder / "bigfiles").mkdir()

    def arrive():
        time.sleep(1)
        (folder / "bigfiles/a.mov").write_text("12345")
    threading.Thread(target=arrive).start()
    start = time.time()
    assert run("sync", "--wait", "bigfiles/a.mov") == 0
    assert time.time() - start >= 1
    assert capsys.readouterr().out == (
        "Fetching 1 file, 5 B. tv sync shows progress.\nFetched.\n")
