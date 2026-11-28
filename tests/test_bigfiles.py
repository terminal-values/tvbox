"""box/tvbox-bigfiles: the list of big files this box has opted to sync."""
import fcntl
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
    assert bf.to_line("bigfiles/broll/a.mov") == "!/broll/a.mov"
    assert bf.to_line(ODD) == "!/broll/b-roll \\[take 2\\] \\*final\\*\\?\\{a\\}\\\\.mov"
    assert bf.from_line(bf.to_line(ODD)) == ODD


def test_a_line_names_a_path_from_bigfiles():
    assert bf.from_line("!/broll/a.mov") == "bigfiles/broll/a.mov"
    # A directory really named bigfiles, inside bigfiles/:
    assert bf.from_line("!/bigfiles/broll/a.mov") == "bigfiles/bigfiles/broll/a.mov"
    assert bf.to_line("bigfiles/bigfiles/broll/a.mov") == "!/bigfiles/broll/a.mov"


def test_pattern_characters_round_trip_one_by_one():
    for c in "\\*?[]{}":
        rel = "bigfiles/x%sy" % c
        assert bf.to_line(rel) == "!/x\\%sy" % c
        assert bf.from_line(bf.to_line(rel)) == rel


def test_inner_spaces_stay_allowed():
    rel = "bigfiles/b roll/ take 2.mov"
    assert bf.from_line(bf.to_line(rel)) == rel


UNREADABLE = ["bigfiles/a\rb.mov", "bigfiles/a\u2028b", "bigfiles/a\u2029b", "bigfiles/a\x0cb",
              "bigfiles/\x85x", "bigfiles/a\x7fb", "bigfiles/a\tb", "bigfiles/a ", "bigfiles/a/b ",
              "bigfiles/a\udcffb", "bigfiles/\ud800", "bigfiles/x/\udfff.mov"]  # surrogates: a name not in UTF-8


@pytest.mark.parametrize("bad", UNREADABLE)
def test_names_syncthing_would_misread_are_refused(bad):
    with pytest.raises(ValueError):
        bf.to_line(bad)
    assert bf.from_line("!/" + bad[len("bigfiles/"):]) is None


def test_rules_split_only_on_newline(folder, state):
    rules(folder, "!/a\rb.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.paths == [] and r.dropped == ["!/a\rb.mov"]


@pytest.mark.parametrize("bad", ["doc/x.md", "bigfiles", "bigfiles/", "bigfiles/../doc/x",
                                 "bigfiles/a//b", "bigfiles/a\nb", "/bigfiles/a"])
def test_to_line_refuses(bad):
    with pytest.raises(ValueError):
        bf.to_line(bad)


@pytest.mark.parametrize("line", ["!/", "!/../CLAUDE.md", "*", "/a", "#include other", "(?i)!/a",
                                  "!a", "", "!/a//b", "!/a/./b"])
def test_from_line_refuses(line):
    assert bf.from_line(line) is None


def test_rules_cover_files_below_a_directory_line(folder, state):
    rules(folder, "!/review\n!/broll/a.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.covers("bigfiles/review/sub/c.mp4") and r.covers("bigfiles/broll/a.mov")
        assert not r.covers("bigfiles/reviewer/x.mp4") and not r.covers("bigfiles/broll/b.mov")
        assert r.add("bigfiles/review/x.mp4") is False and r.add("bigfiles/new/d.mov") is True
        assert r.save() is True and r.save() is False


def test_rules_dropped(folder, state):
    rules(folder, "!/a.mov\n!/../src\n!/b.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.paths == ["bigfiles/a.mov", "bigfiles/b.mov"]
        assert r.dropped == ["!/../src"]
        assert r.save() is True
    assert (folder / LIST).read_text() == "!/a.mov\n!/b.mov\n"


def test_rules_keep_the_list_in_bigfiles(folder, state):
    with bf.Rules(folder, state) as r:
        assert r.paths == []
        r.add("bigfiles/a.mov")
        assert r.save() is True
    assert os.listdir(folder) == ["bigfiles"]
    assert (folder / LIST).read_text() == "!/a.mov\n"


def test_tidy_creates_the_file_and_drops_other_lines(folder, state, run):
    assert run("tidy") == 0 and (folder / LIST).read_text() == ""
    assert os.listdir(folder) == ["bigfiles"]       # nothing in the TVhome Folder's root
    rules(folder, "!/a.mov\n/src\n!/../x\n")
    assert run("tidy") == 0
    assert (folder / LIST).read_text() == "!/a.mov\n"


def test_a_directory_line_replaces_the_lines_it_covers(folder, state):
    rules(folder, "!/site/a.mp4\n!/other.mov\n!/site/sub/b.mp4\n!/sitemap.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.add("bigfiles/site") is True
        assert r.paths == ["bigfiles/other.mov", "bigfiles/sitemap.mov", "bigfiles/site"]
        assert r.add("bigfiles/site/c.mp4") is False
        r.save()
    assert (folder / LIST).read_text() == "!/other.mov\n!/sitemap.mov\n!/site\n"


def test_sync_of_a_directory_replaces_the_lines_below_it(folder, st, run):
    st.tree = {"bigfiles/site/a.mp4": 5, "bigfiles/site/b.mp4": 5}
    rules(folder, "!/site/a.mp4\n")
    assert run("sync", "bigfiles/site") == 0
    assert (folder / LIST).read_text() == "!/site\n"


def test_tidy_drops_the_lines_a_directory_line_covers(folder, state, run):
    rules(folder, "!/site/a.mp4\n!/other.mov\n!/site\n!/site/b.mp4\n")
    assert run("tidy") == 0
    assert (folder / LIST).read_text() == "!/other.mov\n!/site\n"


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


DOCS, BIG = "terminalvalues", "terminalvalues-bigfiles"


class FakeSyncthing:
    """Answers Syncthing's REST API from plain data the test sets. The data
    names files from the TVhome Folder (bigfiles/broll/a.mov); the fake
    answers as Syncthing would, folder by folder: a big file is asked of the
    big files' folder by its path from bigfiles/ (broll/a.mov), a document of
    the documents' folder. Anything else is a 404."""

    def __init__(self):
        self.tree = {}          # path -> size, as db/browse reports it
        self.files = {}         # path -> the db/file answer; a missing path is a 404
        self.remote_need = set()
        self.remote_state = "valid"  # db/completion's remoteState for TVhome
        self.busy = False       # if set, the big files' folder is transferring
        self.state = None       # db/status's state, if set; else syncing when busy, idle when not
        self.status_fails = False  # if set, db/status is an error
        self.error = ""         # db/status's error: why the folder stopped, when its state is error
        self.errors = []        # [(path, error)]: folder/errors, the files Syncthing couldn't fetch
        self._silent = False
        self._monkeypatch = None
        self.release = threading.Event()  # ends a silent scan's wait
        self.my_id = "MYBOXAA-BCDEFGH-IJKLMNO-PQRSTUV-WXYZ234-5672345-ABCDEFG-HIJKLMN"
        self.page_size = None   # if set, pages hold this many entries whatever perpage says
        self.stuck = False      # if set, every page is the first page
        self.posts = []         # path and query of each POST
        self.requests = []      # (method, path and query) of every request, in order
        self.scans = 0          # scans posted so far
        self.ignored_after = {}  # path -> self.scans when set: local.ignored turns true after a later scan
        self.server = None

    def held(self, rel, tvhome=True, same=True, ignored_after_scan=True):
        """A file this box has: on TVhome too, unless tvhome is false; at the same
        version there, unless same is false; ignored once a scan comes after this."""
        mine = self.my_id[:7]
        self.files[rel] = {
            "availability": [{"id": TVHOME_ID}] if tvhome else [],
            "global": {"size": 5, "version": ["%s:2" % mine], "modifiedBy": mine},
            "local": {"ignored": False, "version": ["%s:%d" % (mine, 2 if same else 3)], "modifiedBy": mine},
        }
        if ignored_after_scan:
            self.ignored_after[rel] = self.scans
        else:
            self.ignored_after.pop(rel, None)

    @property
    def silent_scans(self):
        """If set, a scan gets no answer until release is set, as when the folder
        is transferring; and the client's limit for a scan of the whole folder
        is shortened, so a test stays fast."""
        return self._silent

    @silent_scans.setter
    def silent_scans(self, on):
        self._silent = on
        if on:
            self._monkeypatch.setattr(bf, "SCAN_LIMIT", 0.3)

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

    def _file(self, rel):
        f = self.files.get(rel)
        if f is not None and self.scans > self.ignored_after.get(rel, self.scans):
            f = dict(f, local=dict(f["local"], ignored=True))
        return (200, f) if f is not None else (404, {})

    def answer(self, method, path, query):
        folder = query.get("folder", [""])[0]
        if method == "GET" and path == "/rest/system/status":
            return 200, {"myID": self.my_id}
        if method == "GET" and path == "/rest/db/file" and folder == DOCS:
            rel = query.get("file", [""])[0]
            if rel.split("/")[0] in ("", "bigfiles"):
                return 404, {}  # not a document
            return self._file(rel)
        if method == "GET" and path == "/rest/folder/errors" and folder == BIG:
            errors = [{"path": p[len("bigfiles/"):], "error": e} for p, e in self.errors]
            return 200, {"folder": BIG, "errors": errors or None, "page": 1, "perpage": 65536}
        if not path.startswith("/rest/db/") or folder != BIG:
            return 404, {}
        if method == "POST" and path == "/rest/db/scan":
            # A scan of named files (sub) leaves every file's ignored state as it
            # was here: unsync asks for one before it changes any line.
            if "sub" not in query:
                self.scans += 1
            if self.silent_scans:
                self.release.wait(10)
            return 200, {}
        if method != "GET":
            return 405, {}
        if path == "/rest/db/status":
            if self.status_fails:
                return 500, {}
            return 200, {"state": self.state or ("syncing" if self.busy else "idle"), "error": self.error}
        if path == "/rest/db/browse":
            if "prefix" in query:
                return 404, {}
            return 200, self.browse(["bigfiles"])
        if path == "/rest/db/file":
            return self._file("bigfiles/" + query.get("file", [""])[0])
        if path == "/rest/db/completion":
            if query.get("device", [""])[0] != TVHOME_ID:
                return 404, {}
            if self.remote_state is None:
                return 200, {"completion": 100}     # Syncthing says nothing of TVhome's state
            return 200, {"completion": 100, "remoteState": self.remote_state}
        if path == "/rest/db/remoteneed":
            if query.get("device", [""])[0] != TVHOME_ID:
                return 404, {}
            items = [{"name": n[len("bigfiles/"):], "size": 1} for n in sorted(self.remote_need)
                     if n.startswith("bigfiles/")]
            page, per = int(query.get("page", ["1"])[0]), int(query.get("perpage", ["1000"])[0])
            per = self.page_size or per
            page = 1 if self.stuck else page
            return 200, {"files": items[(page - 1) * per:page * per]}
        return 404, {}

    def down(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def st(tmp_path, monkeypatch):
    fake = FakeSyncthing()
    fake._monkeypatch = monkeypatch

    class Handler(BaseHTTPRequestHandler):
        def respond(self, method):
            url = urlsplit(self.path)
            if self.headers.get("X-API-Key") != APIKEY:
                code, body = 403, {}
            else:
                fake.requests.append((method, self.path))
                code, body = fake.answer(method, url.path, parse_qs(url.query))
                if method == "POST":
                    fake.posts.append(self.path)
            data = json.dumps(body).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except OSError:
                pass  # the client gave up waiting (a silent scan)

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
    fake.release.set()
    try:
        fake.down()
    except Exception:
        pass


def sparse(path, size):
    path.parent.mkdir(parents=True, exist_ok=True)
    open(path, "wb").truncate(size)


def arrived(path, size, written):
    """A partial file as Syncthing makes one: size long, its first written bytes
    there. Skips the test where the filesystem doesn't keep the rest sparse."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
        f.write(os.urandom(written))     # random, so no filesystem compresses it
        f.flush()
        os.fsync(f.fileno())
    st = os.stat(path)
    if not st.st_blocks * 512 < st.st_size:
        pytest.skip("this filesystem doesn't keep a partial file sparse")
    return path


def set_up_listing(folder, st):
    st.tree = {"bigfiles/site/tv-talk-3.mp4": 2_900_000_000, "bigfiles/broll/sf-skyline.mov": 12_000_000,
               "bigfiles/review/cut.mp4": 800_000_000, "bigfiles/new/d.mov": 5}
    sparse(folder / "bigfiles/site/tv-talk-3.mp4", 2_900_000_000)
    put(folder, "bigfiles/broll/.syncthing.sf-skyline.mov.tmp", size=4_800_000)   # 40% of it, here
    (folder / "bigfiles/new").mkdir(parents=True)
    (folder / "bigfiles/new/d.mov").write_text("12345")
    rules(folder, "!/site\n!/broll/sf-skyline.mov\n!/new/d.mov\n")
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
        "  broll/sf-skyline.mov   12 MB    40%\n"
        "  new/d.mov              5 B      sending\n"
        "  review/cut.mp4         800 MB   -\n"
        "  site/tv-talk-3.mp4     2.9 GB   yes\n")


def test_list_when_tvhome_shares_no_big_files(folder, state, st, run, capsys):
    set_up_listing(folder, st); st.remote_state = "notSharing"
    assert run("list") == 0
    assert capsys.readouterr().out == "TVhome hasn't shared big files with this box yet.\n"
    assert run("list", "--json") == 0
    assert json.loads(capsys.readouterr().out) == {"shared": False, "connected": True, "files": [],
                                                   "followed": []}
    assert not [r for r in st.requests if r[1].startswith("/rest/db/browse")]


def test_list_json_says_it_is_shared(folder, state, st, run, capsys):
    set_up_listing(folder, st)
    assert run("list", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["shared"] is True and got["connected"] is True


NOT_CONNECTED = "Not connected to TVhome just now; this is what it had when last connected.\n"


@pytest.mark.parametrize("remote", ["unknown", "paused", None])
def test_list_when_not_connected_shows_what_tvhome_had(folder, state, st, run, capsys, remote):
    set_up_listing(folder, st); st.remote_state = remote
    assert run("list") == 0
    assert capsys.readouterr().out == NOT_CONNECTED + (
        "bigfiles/                size     here\n"
        "  broll/sf-skyline.mov   12 MB    40%\n"
        "  new/d.mov              5 B      sending\n"
        "  review/cut.mp4         800 MB   -\n"
        "  site/tv-talk-3.mp4     2.9 GB   yes\n")
    assert run("list", "--json") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["shared"] is True and got["connected"] is False
    assert [f["path"] for f in got["files"]] == sorted(st.tree) and got["followed"] == ["bigfiles/site"]


def test_list_when_not_connected_and_tvhome_had_nothing(st, run, capsys):
    st.remote_state = "unknown"
    assert run("list") == 0
    assert capsys.readouterr().out == NOT_CONNECTED + "TVhome has no big files yet.\n"


def test_nothing_there_yet(st, run, capsys):
    assert run("list") == 0 and "TVhome has no big files yet." in capsys.readouterr().out


def test_syncthing_down_is_exit_3(st, run, capsys):
    st.down()
    assert run("list") == 3
    assert "isn't answering" in capsys.readouterr().err


def test_the_client_answers_what_the_api_answers(st):
    st.tree = {"bigfiles/a/b.mov": 7}
    st.files = {"bigfiles/a/b.mov": {"global": {"size": 7}}}
    st.remote_need = {"bigfiles/r%d" % i for i in range(2500)}
    c = bf.Syncthing()
    assert c.browse() == {"bigfiles/a/b.mov": 7}
    assert c.file("bigfiles/a/b.mov") == {"global": {"size": 7}} and c.file("bigfiles/zz") is None
    assert c.remote_need() == st.remote_need
    assert c.my_short_id() == st.my_id[:7]
    assert c.scan() is True
    c.scan(["bigfiles/a b.mov", "bigfiles/c"])
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles",
                        "/rest/db/scan?folder=terminalvalues-bigfiles&sub=a+b.mov&sub=c"]


def test_the_fake_answers_each_folder_only_of_its_own_files(st):
    st.files = {"bigfiles/broll/a.mov": {"global": {"size": 7}}, "doc/x.mp4": {"global": {"size": 9}}}
    c = bf.Syncthing()
    assert c._call("db/file", missing=True, folder=bf.BIG, file="broll/a.mov") == {"global": {"size": 7}}
    assert c._call("db/file", missing=True, folder=bf.DOCS, file="doc/x.mp4") == {"global": {"size": 9}}
    for folder, rel in [(bf.DOCS, "broll/a.mov"), (bf.DOCS, "bigfiles/broll/a.mov"),
                        (bf.BIG, "bigfiles/broll/a.mov"), (bf.BIG, "doc/x.mp4")]:
        assert c._call("db/file", missing=True, folder=folder, file=rel) is None, (folder, rel)


def test_a_document_is_asked_of_the_documents_folder(st):
    st.files = {"doc/x.mp4": {"local": {"modifiedBy": "OTHERID"}}}
    c = bf.Syncthing()
    assert c.document("doc/x.mp4") == {"local": {"modifiedBy": "OTHERID"}}
    assert c.document("doc/y.mp4") is None
    assert st.requests[0] == ("GET", "/rest/db/file?folder=terminalvalues&file=doc%2Fx.mp4")


@pytest.mark.parametrize("remote, sharing", [("valid", "yes"), ("notSharing", "no"), ("paused", "unknown"),
                                             ("unknown", "unknown"), (None, "unknown"), (["valid"], "unknown")])
def test_sharing_says_whether_tvhome_shares_the_big_files_folder(st, remote, sharing):
    st.remote_state = remote
    assert bf.Syncthing().sharing() == sharing
    assert st.requests[-1] == ("GET", "/rest/db/completion?folder=terminalvalues-bigfiles&device=" + TVHOME_ID)


def test_a_scan_syncthing_doesnt_answer_in_time_is_not_an_error(st):
    st.silent_scans = True
    start = time.monotonic()
    assert bf.Syncthing().scan() is False
    assert time.monotonic() - start < 3
    assert st.requests[-1] == ("POST", "/rest/db/scan?folder=terminalvalues-bigfiles")


def test_a_scan_of_named_files_waits_for_its_answer(st):
    st.silent_scans = True
    threading.Timer(2.5, st.release.set).start()     # Syncthing answers when it's done
    start = time.monotonic()
    assert bf.Syncthing().scan(["bigfiles/a.mov"]) is True
    assert time.monotonic() - start >= 2.5
    st.release.clear()
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().scan(["bigfiles/a.mov"], timeout=1)


def test_a_scan_with_syncthing_down_is_unreachable(st):
    st.down()
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().scan()


def test_the_client_ignores_proxy_settings(st, monkeypatch):
    monkeypatch.setenv("all_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    st.tree = {"bigfiles/a.mov": 1}
    assert bf.Syncthing().browse() == {"bigfiles/a.mov": 1}


def test_a_wrong_api_key_is_not_answering(st, tmp_path, monkeypatch):
    (tmp_path / "syncthing" / "config.xml").write_text("<apikey>wrong</apikey>")
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().browse()


def test_remote_need_keeps_going_past_a_short_page(st):
    st.page_size = 7            # every page is shorter than the perpage asked for
    st.remote_need = {"bigfiles/r%d" % i for i in range(25)}
    assert bf.Syncthing().remote_need() == st.remote_need


def test_a_server_that_ignores_page_is_unreachable(st, monkeypatch):
    monkeypatch.setattr(bf, "MAX_PAGES", 5)
    st.stuck = True
    st.remote_need = {"bigfiles/a"}
    with pytest.raises(bf.Unreachable):
        bf.Syncthing().remote_need()


def test_sync_a_file_adds_its_line_and_scans(folder, st, run, capsys):
    st.tree = {"bigfiles/broll/a.mov": 1_200_000_000, "bigfiles/broll/b.mov": 900_000_000}
    assert run("sync", "bigfiles/broll/a.mov") == 0
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles"]
    assert capsys.readouterr().out == "Fetching 1 file, 1.2 GB. tv sync shows progress.\n"


@pytest.mark.parametrize("arg", ["bigfiles/broll/", "bigfiles/broll"])
def test_sync_a_directory_adds_one_line(folder, st, run, capsys, arg):
    st.tree = {"bigfiles/broll/a.mov": 1_200_000_000, "bigfiles/broll/b.mov": 900_000_000,
               "bigfiles/other/c.mov": 5}
    assert run("sync", arg) == 0
    assert (folder / LIST).read_text() == "!/broll\n"
    assert capsys.readouterr().out == "Fetching 2 files, 2.1 GB. tv sync shows progress.\n"


def test_sync_through_a_symlink(folder, st, run, capsys):
    st.tree = {"bigfiles/doc/talks/x.mp4": 3_000_000_000}
    (folder / "doc/talks").mkdir(parents=True)
    os.symlink("../../bigfiles/doc/talks/x.mp4", folder / "doc/talks/x.mp4")
    assert run("sync", "doc/talks/x.mp4") == 0
    assert (folder / LIST).read_text() == "!/doc/talks/x.mp4\n"
    assert capsys.readouterr().out == "Fetching 1 file, 3.0 GB. tv sync shows progress.\n"


def test_sync_twice_changes_nothing(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}
    assert run("sync", "bigfiles/a.mov") == 0
    capsys.readouterr()
    (folder / "bigfiles/a.mov").write_text("12345")
    before = (folder / LIST).read_text()
    assert run("sync", "bigfiles/a.mov") == 0
    assert (folder / LIST).read_text() == before
    assert len(st.posts) == 1
    assert capsys.readouterr().out == "Already here.\n"


def test_sync_refuses_what_isnt_a_big_file(folder, st, run, capsys):
    (folder / "doc").mkdir()
    (folder / "doc/notes.md").write_text("x")
    os.symlink("notes.md", folder / "doc/alias.md")
    for arg in ["doc/notes.md", "doc/alias.md", "bigfiles/nope.mov", "bigfiles/../doc/notes.md"]:
        assert run("sync", arg) == 2
        assert arg in capsys.readouterr().err
    assert not (folder / LIST).exists()
    assert st.posts == []


def test_sync_refuses_an_absolute_symlink(folder, st, run):
    st.tree = {"bigfiles/a.mov": 5}
    os.symlink("/etc/hostname", folder / "link")
    assert run("sync", "link") == 2 and st.posts == []


def test_sync_checks_every_argument_before_changing_anything(folder, st, run):
    st.tree = {"bigfiles/a.mov": 5}
    assert run("sync", "bigfiles/a.mov", "bigfiles/nope.mov") == 2
    assert not (folder / LIST).exists() and st.posts == []


def test_sync_with_syncthing_down_changes_nothing(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}
    rules(folder, "!/old.mov\n")
    st.down()
    assert run("sync", "bigfiles/a.mov") == 3
    assert "isn't answering" in capsys.readouterr().err
    assert (folder / LIST).read_text() == "!/old.mov\n"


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


def put(folder, rel, data="12345", size=None):
    """A file at rel holding data, or size bytes of it repeated. Its path."""
    path = folder / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if size is None else (data * size)[:size])
    return path


LIST = "bigfiles/.stignore-bigfiles"  # the list of this box's big files


def rules(folder, text):
    """The list holding text, as written."""
    (folder / "bigfiles").mkdir(exist_ok=True)
    (folder / LIST).write_text(text, newline="")


def folder_scans(st):
    """The scans of the whole folder posted, leaving out scans of named files."""
    return [p for p in st.posts if "sub=" not in p]


def scanned(st, within=10):
    """Whether a scan of the whole folder is posted within so many seconds."""
    end = time.monotonic() + within
    while not folder_scans(st) and time.monotonic() < end:
        time.sleep(0.05)
    return bool(folder_scans(st))


def test_unsync_removes_the_line_then_the_file(folder, st, run, capsys):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n"); st.held("bigfiles/broll/a.mov")
    assert run("unsync", "bigfiles/broll/a.mov") == 0
    assert not (folder / "bigfiles/broll").exists()
    assert (folder / "bigfiles").is_dir()
    assert (folder / LIST).read_text() == ""
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles&sub=broll%2Fa.mov",
                        "/rest/db/scan?folder=terminalvalues-bigfiles"]
    assert "TVhome still has it" in capsys.readouterr().out


def test_unsync_scans_each_file_before_asking_about_it(folder, st, run):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n")
    st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4")
    assert run("unsync", "bigfiles/review") == 0
    method, first = [r for r in st.requests if urlsplit(r[1]).path != "/rest/db/status"][0]
    assert method == "POST" and urlsplit(first).path == "/rest/db/scan"
    assert parse_qs(urlsplit(first).query)["sub"] == ["review/b.mp4", "review/c.mp4"]
    assert any(urlsplit(p).path == "/rest/db/file" for _, p in st.requests[1:])


def test_unsync_refuses_a_file_syncthing_is_ignoring_and_lists_it_again(folder, st, run, capsys):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/other.mov\n"); st.held("bigfiles/a.mov")
    st.files["bigfiles/a.mov"]["local"]["ignored"] = True
    assert run("unsync", "bigfiles/a.mov") == 1
    assert (folder / "bigfiles/a.mov").exists()
    assert (folder / LIST).read_text() == "!/other.mov\n!/a.mov\n"
    assert folder_scans(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles"]
    assert capsys.readouterr().err == (
        "bigfiles/a.mov isn't being synced right now, so TVhome may not have what's on this computer."
        " It will be shortly: try again in a minute.\n")


@pytest.mark.parametrize("why", [dict(tvhome=False), dict(same=False)])
def test_unsync_refuses_until_tvhome_has_it(folder, st, run, capsys, why):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n")
    st.held("bigfiles/broll/a.mov", **why)
    assert run("unsync", "bigfiles/broll/a.mov") == 1
    assert (folder / "bigfiles/broll/a.mov").exists()
    assert (folder / LIST).read_text() == "!/broll/a.mov\n" and folder_scans(st) == []
    assert capsys.readouterr().err == (
        "TVhome doesn't have all of bigfiles/broll/a.mov yet (it's still uploading,"
        " or this computer is offline). Nothing was removed.\n")


@pytest.mark.parametrize("answer", [
    None,                                                                   # a 404
    {"availability": [{"id": TVHOME_ID}], "global": {"version": ["MYBOXAA:2"]}},      # no local
    {"availability": [{"id": TVHOME_ID}], "local": {"version": ["MYBOXAA:2"]}},       # no global
    {"availability": [{"id": TVHOME_ID}], "global": {}, "local": {}}])      # no version at all
def test_unsync_refuses_what_syncthing_cant_vouch_for(folder, st, run, answer):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n")
    if answer is not None:
        st.files["bigfiles/a.mov"] = answer
    assert run("unsync", "bigfiles/a.mov") == 1
    assert (folder / "bigfiles/a.mov").exists() and folder_scans(st) == []
    assert (folder / LIST).read_text() == "!/a.mov\n"


def test_unsync_checks_every_file_before_changing_anything(folder, st, run):
    put(folder, "bigfiles/a.mov"); put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/a.mov\n!/review\n")
    st.held("bigfiles/a.mov"); st.held("bigfiles/review/b.mp4")
    st.held("bigfiles/review/c.mp4", tvhome=False)
    assert run("unsync", "bigfiles/a.mov", "bigfiles/review") == 1
    assert all((folder / f).exists() for f in ["bigfiles/a.mov", "bigfiles/review/b.mp4", "bigfiles/review/c.mp4"])
    assert (folder / LIST).read_text() == "!/a.mov\n!/review\n"
    assert folder_scans(st) == []


def test_unsync_deletes_nothing_until_syncthing_ignores_it(folder, st, run, capsys, monkeypatch):
    monkeypatch.setenv("TVBOX_WAIT", "1")
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n")
    st.held("bigfiles/broll/a.mov", ignored_after_scan=False)
    assert run("unsync", "bigfiles/broll/a.mov") == 1 and (folder / "bigfiles/broll/a.mov").exists()
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"
    assert folder_scans(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles"] * 2
    assert capsys.readouterr().err == (
        "Syncthing hasn't let go of bigfiles/broll/a.mov, so it wasn't removed. Try again in a minute.\n")


def test_unsync_with_syncthing_down_changes_nothing(folder, st, run, capsys):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n")
    st.held("bigfiles/broll/a.mov")
    st.down()
    assert run("unsync", "bigfiles/broll/a.mov") == 3
    assert "isn't answering" in capsys.readouterr().err
    assert (folder / "bigfiles/broll/a.mov").exists()
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"


def test_unsync_deletes_nothing_if_syncthing_stops_answering_while_it_waits(folder, st, run, capsys, monkeypatch):
    monkeypatch.setattr(bf, "POLL", 0.1)
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n")
    st.held("bigfiles/a.mov", ignored_after_scan=False)

    def stop():
        if scanned(st):
            st.down()
    threading.Thread(target=stop, daemon=True).start()
    assert run("unsync", "bigfiles/a.mov") == 3
    assert (folder / "bigfiles/a.mov").exists()
    assert (folder / LIST).read_text() == "!/a.mov\n"      # its line back, so it goes on syncing
    assert capsys.readouterr().err == "The box's Syncthing isn't answering yet. Try again in a minute.\n"


def test_unsync_one_file_from_a_followed_directory(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review/b.mp4") == 0
    assert (folder / LIST).read_text() == "!/review/c.mp4\n"
    assert not (folder / "bigfiles/review/b.mp4").exists() and (folder / "bigfiles/review/c.mp4").exists()
    out = capsys.readouterr().out
    assert "bigfiles/review is no longer followed: new files there won't arrive by themselves." in out
    assert "TVhome still has it" in out


def test_unsync_refuses_to_unfollow_a_directory_holding_a_name_it_cant_list(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4 ")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review/b.mp4") == 1
    assert "bigfiles/review has to stay followed" in capsys.readouterr().err
    assert (folder / "bigfiles/review/b.mp4").exists() and folder_scans(st) == []
    assert (folder / LIST).read_text() == "!/review\n"


def test_unsync_keeps_fetching_what_a_directory_it_stops_following_has_on_tvhome(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    st.tree = {"bigfiles/review/b.mp4": 5, "bigfiles/review/c.mp4": 5, "bigfiles/review/d.mp4": 5,
               "bigfiles/other/e.mov": 5}
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review/b.mp4") == 0
    assert (folder / LIST).read_text() == "!/review/c.mp4\n!/review/d.mp4\n"
    assert not (folder / "bigfiles/review/b.mp4").exists()
    assert "bigfiles/review is no longer followed" in capsys.readouterr().out


def test_unsync_refuses_to_unfollow_a_directory_whose_tvhome_names_it_cant_list(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4")
    st.tree = {"bigfiles/review/b.mp4": 5, "bigfiles/review/d.mp4 ": 5}
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review/b.mp4") == 1
    assert "bigfiles/review has to stay followed" in capsys.readouterr().err
    assert (folder / "bigfiles/review/b.mp4").exists() and folder_scans(st) == []
    assert (folder / LIST).read_text() == "!/review\n"


def edit_after_the_scan(monkeypatch, edit):
    """Run edit() once, just after unsync's first scan of the whole folder:
    after the check, before the delete."""
    scan = bf.Syncthing.scan
    done = []

    def scan_then_edit(self, subs=None, **kw):
        scan(self, subs, **kw)
        if not subs and not done:
            done.append(True)
            edit()
    monkeypatch.setattr(bf.Syncthing, "scan", scan_then_edit)


def test_unsync_keeps_a_file_that_grew_while_it_was_being_removed(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov")
    edit_after_the_scan(monkeypatch, lambda: put(folder, "bigfiles/a.mov", "1234567"))
    assert run("unsync", "bigfiles/a.mov") == 1
    assert (folder / "bigfiles/a.mov").read_text() == "1234567"
    assert (folder / LIST).read_text() == "!/a.mov\n"
    assert capsys.readouterr().err == "bigfiles/a.mov changed while it was being removed, so it was kept.\n"


def test_unsync_twice_after_an_edit_never_deletes_the_edit(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov")
    edit_after_the_scan(monkeypatch, lambda: put(folder, "bigfiles/a.mov", "edited"))
    assert run("unsync", "bigfiles/a.mov") == 1
    assert "changed while it was being removed" in capsys.readouterr().err
    # Syncthing still reports the file ignored, at the version TVhome has: it
    # doesn't hash an ignored file, so its record says nothing about the edit.
    st.files["bigfiles/a.mov"]["local"]["ignored"] = True
    assert run("unsync", "bigfiles/a.mov") == 1
    assert (folder / "bigfiles/a.mov").read_text() == "edited"
    assert (folder / LIST).read_text() == "!/a.mov\n"
    assert "isn't being synced right now" in capsys.readouterr().err


def test_unsync_keeps_a_file_rewritten_to_the_same_size(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov")
    path = folder / "bigfiles/a.mov"
    then = path.stat().st_mtime_ns

    def rewrite():
        put(folder, "bigfiles/a.mov", "54321")
        os.utime(path, ns=(then + 1_000_000_000, then + 1_000_000_000))
    edit_after_the_scan(monkeypatch, rewrite)
    assert run("unsync", "bigfiles/a.mov") == 1
    assert path.read_text() == "54321"
    assert (folder / LIST).read_text() == "!/a.mov\n"
    assert "changed while it was being removed" in capsys.readouterr().err


def test_unsync_of_a_directory_keeps_only_the_file_that_changed(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4")
    edit_after_the_scan(monkeypatch, lambda: put(folder, "bigfiles/review/c.mp4", "edited"))
    assert run("unsync", "bigfiles/review") == 1
    assert not (folder / "bigfiles/review/b.mp4").exists()
    assert (folder / "bigfiles/review/c.mp4").read_text() == "edited"
    assert (folder / LIST).read_text() == "!/review/c.mp4\n"
    err = capsys.readouterr().err
    assert err == "bigfiles/review/c.mp4 changed while it was being removed, so it was kept.\n"


def test_unsync_a_directory(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/sub/c.mp4"); put(folder, "bigfiles/keep.mov")
    put(folder, "bigfiles/review/sub/.syncthing.d.mp4.tmp")    # a fetch the line's removal stops
    rules(folder, "!/review\n!/review/sub/c.mp4\n!/keep.mov\n")
    st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/sub/c.mp4")
    assert run("unsync", "bigfiles/review/") == 0
    assert not (folder / "bigfiles/review").exists()
    assert (folder / "bigfiles/keep.mov").exists()
    assert (folder / LIST).read_text() == "!/keep.mov\n"
    assert "TVhome still has it" in capsys.readouterr().out


def test_unsync_keeps_a_fetch_still_under_way(folder, st, run):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/.syncthing.c.mp4.tmp")
    rules(folder, "!/review/b.mp4\n!/review/c.mp4\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review/b.mp4") == 0
    assert (folder / "bigfiles/review/.syncthing.c.mp4.tmp").exists()
    assert (folder / LIST).read_text() == "!/review/c.mp4\n"


def test_unsync_through_a_symlink_leaves_the_symlink(folder, st, run):
    put(folder, "bigfiles/doc/talks/x.mp4")
    (folder / "doc/talks").mkdir(parents=True)
    os.symlink("../../bigfiles/doc/talks/x.mp4", folder / "doc/talks/x.mp4")
    rules(folder, "!/doc/talks/x.mp4\n"); st.held("bigfiles/doc/talks/x.mp4")
    assert run("unsync", "doc/talks/x.mp4") == 0
    assert not (folder / "bigfiles/doc").exists()
    assert os.path.islink(folder / "doc/talks/x.mp4")
    assert (folder / LIST).read_text() == ""


def test_unsync_refuses_a_path_through_a_linked_directory(folder, st, run, capsys):
    (folder / "bigfiles").mkdir()
    os.symlink("../doc", folder / "bigfiles/link")
    put(folder, "doc/sub/.syncthing.notes.md.tmp")
    rules(folder, "!/link/sub\n")
    assert run("unsync", "bigfiles/link/sub") == 2
    assert capsys.readouterr().err == (
        "bigfiles/link/sub goes through a link, so there is nothing of bigfiles/ to remove there.\n")
    assert (folder / "doc/sub/.syncthing.notes.md.tmp").exists()
    assert (folder / LIST).read_text() == "!/link/sub\n" and st.posts == []


def test_unsync_leaves_a_linked_directory_inside_alone(folder, st, run):
    put(folder, "bigfiles/review/b.mp4")
    put(folder, "doc/stuff/.syncthing.x.md.tmp"); put(folder, "doc/stuff/y.md")
    put(folder, "doc/stuff/deeper/.syncthing.z.md.tmp")
    os.symlink("../../doc/stuff", folder / "bigfiles/review/link")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", "bigfiles/review") == 0
    assert not (folder / "bigfiles/review/b.mp4").exists()
    assert os.path.islink(folder / "bigfiles/review/link")
    assert (folder / "doc/stuff/.syncthing.x.md.tmp").exists() and (folder / "doc/stuff/y.md").exists()
    assert (folder / "doc/stuff/deeper/.syncthing.z.md.tmp").exists()


def test_unsync_what_isnt_here(folder, st, run, capsys):
    rules(folder, "!/other.mov\n"); st.tree = {"bigfiles/broll/a.mov": 5}
    assert run("unsync", "bigfiles/broll/a.mov") == 0
    assert capsys.readouterr().out == "bigfiles/broll/a.mov isn't on this computer.\n"
    assert (folder / LIST).read_text() == "!/other.mov\n" and st.posts == []


def test_unsync_stops_a_fetch_that_hasnt_arrived(folder, st, run, capsys):
    rules(folder, "!/broll/a.mov\n!/other.mov\n")
    assert run("unsync", "bigfiles/broll/a.mov") == 0
    assert capsys.readouterr().out == "Stopped fetching bigfiles/broll/a.mov.\n"
    assert (folder / LIST).read_text() == "!/other.mov\n"
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


def test_unsync_of_a_fetch_that_didnt_finish_removes_its_partial_file(folder, st, run, capsys):
    rules(folder, "!/broll/a.mov\n!/broll/b.mov\n")
    put(folder, "bigfiles/broll/.syncthing.a.mov.tmp", size=2000)   # Syncthing clears it only after a day
    others = [put(folder, rel) for rel in ("bigfiles/broll/.syncthing.b.mov.tmp",   # another file's
                                           "bigfiles/broll/~syncthing~a.mov.tmp",
                                           "bigfiles/.syncthing.a.mov.tmp", "bigfiles/broll/sub/.syncthing.a.mov.tmp")]
    assert run("unsync", "bigfiles/broll/a.mov") == 0
    assert capsys.readouterr().out == "Stopped fetching bigfiles/broll/a.mov.\n"
    assert not (folder / "bigfiles/broll/.syncthing.a.mov.tmp").exists()
    assert all(p.exists() for p in others)
    assert (folder / LIST).read_text() == "!/broll/b.mov\n"


def test_unsync_leaves_the_partial_file_of_a_fetch_a_line_still_asks_for(folder, st, run, monkeypatch):
    rules(folder, "!/broll/a.mov\n")
    partial = put(folder, "bigfiles/broll/.syncthing.a.mov.tmp")
    save = bf.Rules.save

    def save_and_list_it_again(self):
        if "bigfiles/broll/a.mov" not in self.paths:
            self.paths.append("bigfiles/broll")    # as if a line still covered it
        return save(self)
    monkeypatch.setattr(bf.Rules, "save", save_and_list_it_again)
    assert run("unsync", "bigfiles/broll/a.mov") == 0
    assert partial.exists()


def test_unsync_leaves_a_partial_file_named_after_a_file_that_is_here(folder, st, run):
    put(folder, "bigfiles/a.mov"); put(folder, "bigfiles/keep.mov")
    partial = put(folder, "bigfiles/.syncthing.a.mov.tmp")
    rules(folder, "!/a.mov\n!/keep.mov\n"); st.held("bigfiles/a.mov")
    assert run("unsync", "bigfiles/a.mov") == 0
    assert not (folder / "bigfiles/a.mov").exists() and partial.exists()


def test_unsync_refuses_what_isnt_a_big_file(folder, st, run, capsys):
    put(folder, "doc/notes.md")
    for arg in ["doc/notes.md", "bigfiles/../doc/notes.md", "bigfiles"]:
        assert run("unsync", arg) == 2
        assert arg in capsys.readouterr().err
    assert (folder / "doc/notes.md").exists() and st.posts == []
    assert run("unsync") == 2


def test_a_pass_cannot_run_during_an_unsync(folder, state, st, run, monkeypatch):
    monkeypatch.setattr(bf, "POLL", 0.1)
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n")
    st.held("bigfiles/a.mov", ignored_after_scan=False)
    got = {}
    unsync = threading.Thread(target=lambda: got.setdefault("exit", run("unsync", "bigfiles/a.mov")), daemon=True)
    unsync.start()
    assert scanned(st)                          # unsync has removed the line and is waiting
    entered = threading.Event()

    def a_pass():
        with bf.Rules(folder, state):
            got["file then"] = (folder / "bigfiles/a.mov").exists()
            entered.set()
    threading.Thread(target=a_pass, daemon=True).start()
    assert not entered.wait(0.5)                # the pass waits for the lock
    st.files["bigfiles/a.mov"]["local"]["ignored"] = True
    unsync.join(10)
    assert entered.wait(10)
    assert got == {"exit": 0, "file then": False}


@pytest.fixture(autouse=True)
def real_rules(monkeypatch):
    """The box's own sync rules, so what never syncs here is what never syncs in the box."""
    monkeypatch.setenv("TVBOX_STIGNORE", str(ROOT / "box" / "stignore"))


@pytest.mark.parametrize("rel", [".DS_Store", "bigfiles/a/.DS_Store", "bigfiles/x/claude.md",
                                 "bigfiles/secrets/key.mov", "bigfiles/.venv/x"])
def test_never_syncs(rel):
    assert bf.never_syncs(rel)


@pytest.mark.parametrize("rel", ["bigfiles/broll/a.mov", "bigfiles/doc/x.mp4", "bigfiles/mysecrets/a.mov"])
def test_syncs(rel):
    assert not bf.never_syncs(rel)


def test_never_syncs_nothing_without_the_rules(tmp_path, monkeypatch):
    for path in (tmp_path / "missing", tmp_path):
        monkeypatch.setenv("TVBOX_STIGNORE", str(path))
        assert not bf.never_syncs("bigfiles/a/.DS_Store")


def test_pass_adds_lines_for_files_no_line_covers(folder, st, run):
    put(folder, "bigfiles/review/cut.mp4"); put(folder, "bigfiles/broll/a.mov"); put(folder, "bigfiles/broll/b.mov")
    put(folder, "bigfiles/broll/.syncthing.c.mov.tmp"); put(folder, "bigfiles/review/cut.sync-conflict-20261119-145210-7IAZPGC.mp4")
    rules(folder, "!/broll\n")
    assert run("pass") == 0
    assert (folder / LIST).read_text().splitlines() == [
        "!/broll", "!/review/cut.mp4",
        "!/review/cut.sync-conflict-20261119-145210-7IAZPGC.mp4"]
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


def test_pass_returns_the_number_of_lines_added(folder, st, run):
    put(folder, "bigfiles/review/cut.mp4"); put(folder, "bigfiles/broll/a.mov"); rules(folder, "")
    assert bf.one_pass() == 2
    assert bf.one_pass() == 0


def test_pass_with_nothing_new_does_not_scan(folder, st, run):
    put(folder, "bigfiles/review/cut.mp4"); put(folder, "bigfiles/broll/a.mov")
    put(folder, "bigfiles/broll/~syncthing~b.mov.tmp")
    rules(folder, "!/broll\n!/review/cut.mp4\n")
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/broll\n!/review/cut.mp4\n"
    assert st.posts == []


def test_pass_does_nothing_while_syncthing_is_down(folder, st, run):
    put(folder, "bigfiles/review/cut.mp4"); rules(folder, ""); st.down()
    assert run("pass") == 0 and (folder / LIST).read_text() == ""


def test_pass_follows_no_link_and_skips_syncthings_own_files(folder, st, run, tmp_path):
    put(folder, "bigfiles/broll/a.mov")
    put(tmp_path / "outside", "far.mov"); put(folder, "doc/notes.md")
    os.symlink(str(tmp_path / "outside"), folder / "bigfiles/linked-dir")
    os.symlink("../../doc/notes.md", folder / "bigfiles/broll/notes.md")
    put(folder, "bigfiles/broll/~syncthing~b.mov.tmp")
    put(folder, "bigfiles/.stversions/old.mov"); put(folder, "bigfiles/x/.stfolder/y.mov")
    rules(folder, "")
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"


def test_pass_gives_no_line_to_the_big_files_folders_own_files(folder, st, run):
    put(folder, "bigfiles/a.mov"); put(folder, "bigfiles/broll/b.mov")
    put(folder, "bigfiles/.stfolder/syncthing-folder-1a2b3c.txt"); put(folder, "bigfiles/.stversions/c.mov")
    put(folder, "bigfiles/.stignore", "#include .stignore-bigfiles\n*\n"); rules(folder, "")
    before = sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/a.mov\n!/broll/b.mov\n"
    assert sorted(str(p.relative_to(folder)) for p in folder.rglob("*")) == before


def test_no_line_names_the_big_files_folders_own_files():
    for rel in ["bigfiles/.stfolder", "bigfiles/.stversions/a.mov", "bigfiles/.stignore",
                "bigfiles/.stignore-bigfiles"]:
        with pytest.raises(ValueError):
            bf.to_line(rel)
        assert bf.from_line("!/" + rel[len("bigfiles/"):]) is None
    assert bf.to_line("bigfiles/x/.stignore") == "!/x/.stignore"


def test_pass_gives_no_line_to_what_never_syncs(folder, st, run):
    put(folder, "bigfiles/broll/a.mov"); put(folder, "bigfiles/broll/.DS_Store"); put(folder, "bigfiles/review/CLAUDE.md")
    rules(folder, "")
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"


def test_watch_survives_a_failing_pass(monkeypatch, capsys):
    calls = []

    def one_pass():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the first pass broke")
        return 0
    monkeypatch.setattr(bf, "one_pass", one_pass)
    monkeypatch.setattr(bf, "INTERVAL", 0)
    bf.watch(passes=2)
    assert len(calls) == 2
    assert "the first pass broke" in capsys.readouterr().err


def test_watch_waits_the_interval_between_passes(monkeypatch):
    slept = []
    monkeypatch.setattr(bf, "one_pass", lambda: 0)
    monkeypatch.setattr(bf.time, "sleep", slept.append)
    bf.watch(passes=3)
    assert slept == [60, 60]


def test_unsync_removes_a_ds_store_with_the_directory(folder, st, run):
    put(folder, "bigfiles/broll/a.mov"); put(folder, "bigfiles/broll/.DS_Store")
    rules(folder, "!/broll\n"); st.held("bigfiles/broll/a.mov")
    assert run("unsync", "bigfiles/broll") == 0
    assert not (folder / "bigfiles/broll").exists()
    assert (folder / LIST).read_text() == ""


def test_unsync_leaves_other_files_that_never_sync(folder, st, run, capsys):
    put(folder, "bigfiles/review/cut.mp4"); put(folder, "bigfiles/review/CLAUDE.md")
    rules(folder, "!/review\n"); st.held("bigfiles/review/cut.mp4")
    assert run("unsync", "bigfiles/review") == 0
    assert not (folder / "bigfiles/review/cut.mp4").exists()
    assert (folder / "bigfiles/review/CLAUDE.md").exists()
    assert ("bigfiles/review still holds files TV never syncs (CLAUDE.md); they were left.\n"
            in capsys.readouterr().out)


@pytest.fixture(autouse=True)
def big_is_over_1000_bytes(monkeypatch):
    """A file is big here over 1000 bytes, and settles in the usual minute."""
    monkeypatch.setenv("TVBOX_BIG_BYTES", "1000")
    monkeypatch.delenv("TVBOX_SETTLE", raising=False)


def old(path):
    """Set path's modification time two minutes back: long settled."""
    then = time.time() - 120
    os.utime(path, (then, then))


def test_sweep_moves_a_big_file_and_leaves_a_relative_symlink(folder, state, st, run):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"
    assert (folder / "bigfiles/doc/talks/x.mp4").stat().st_size == 2000
    assert "!/doc/talks/x.mp4" in (folder / LIST).read_text()
    assert json.loads((state / "bigfiles-swept.log").read_text())["from"] == "doc/talks/x.mp4"


def test_sweep_leaves(folder, st, run):
    small = put(folder, "doc/a.md", size=10); fresh = put(folder, "doc/new.mp4", size=2000)   # mtime now
    theirs = put(folder, "doc/theirs.mp4", size=2000); old(theirs)
    st.files["doc/theirs.mp4"] = {"local": {"modifiedBy": "OTHERID"}, "global": {}}
    site = put(folder, "site/v.mp4", size=2000); old(site); www = put(folder, "www/v.mp4", size=2000); old(www)
    link = folder / "doc/link.mp4"; os.symlink("../bigfiles/y.mp4", link)
    assert run("pass") == 0
    for p in (small, fresh, theirs, site, www): assert p.is_file() and not p.is_symlink()


def test_sweep_leaves_a_file_of_exactly_the_threshold(folder, st, run):
    f = put(folder, "doc/edge.mp4", size=1000); old(f)
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink() and os.listdir(folder / "bigfiles") == [".stignore-bigfiles"]


@pytest.mark.parametrize("answer", [{"global": {}}, {"local": {}, "global": {}},
                                    {"local": {"modifiedBy": None}, "global": {}}])
def test_sweep_leaves_a_file_syncthing_cant_say_this_box_made(folder, st, run, answer):
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    st.files["doc/x.mp4"] = answer
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink()


def test_sweep_leaves_temporary_names_what_never_syncs_and_unlistable_names(folder, state, st, run):
    files = [put(folder, rel, size=2000) for rel in (
        "doc/.syncthing.x.mp4.tmp", "doc/~syncthing~y.mp4.tmp", "doc/.syncthing.z.mp4.tvsweep.tmp",
        "doc/talks/.DS_Store", "doc/.claude/big.bin", "doc/trailing.mp4 ")]
    for f in files:
        old(f)
    assert run("pass") == 0
    for f in files:
        assert f.is_file() and not f.is_symlink()
    assert os.listdir(folder / "bigfiles") == [".stignore-bigfiles"]
    assert not (state / "bigfiles-swept.log").exists()
    assert json.loads((state / "bigfiles-stuck.json").read_text()) == []


@pytest.mark.parametrize("top", ["doc", "users", "entity", "ledger"])
def test_sweep_takes_files_from_each_document_directory(folder, st, run, top):
    f = put(folder, top + "/sub/big.bin", size=2000); old(f)
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/%s/sub/big.bin" % top


def test_sweep_takes_a_file_this_box_last_changed(folder, st, run):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    st.files["doc/talks/x.mp4"] = {"local": {"modifiedBy": st.my_id[:7]}, "global": {}}
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"


def test_sweep_when_the_target_is_already_the_same_file(folder, state, st, run):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    target = put(folder, "bigfiles/doc/talks/x.mp4", size=2000)
    assert target.stat().st_ino != f.stat().st_ino
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"
    assert target.is_file() and not target.is_symlink() and target.stat().st_nlink == 1
    assert target.read_text() == "12345" * 400
    assert (folder / LIST).read_text() == "!/doc/talks/x.mp4\n"
    assert json.loads((state / "bigfiles-swept.log").read_text())["to"] == "bigfiles/doc/talks/x.mp4"


def test_sweep_finishes_a_sweep_cut_short_after_the_hard_link(folder, st, run):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    (folder / "bigfiles/doc/talks").mkdir(parents=True)
    os.link(f, folder / "bigfiles/doc/talks/x.mp4")
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"
    assert (folder / "bigfiles/doc/talks/x.mp4").stat().st_nlink == 1


def test_sweep_when_the_target_differs_moves_nothing(folder, state, st, run):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    target = put(folder, "bigfiles/doc/talks/x.mp4", "other", size=2000)
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink() and f.read_text() == "12345" * 400
    assert target.read_text() == "other" * 400
    assert json.loads((state / "bigfiles-stuck.json").read_text()) == ["doc/talks/x.mp4"]
    assert not (state / "bigfiles-swept.log").exists()
    target.unlink()
    assert run("pass") == 0
    assert f.is_symlink()
    assert json.loads((state / "bigfiles-stuck.json").read_text()) == []


def test_sweep_a_name_with_spaces_and_brackets(folder, state, st, run):
    f = put(folder, "doc/b roll/take [2] {final}.mov", size=2000); old(f)
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/b roll/take [2] {final}.mov"
    assert (folder / "bigfiles/doc/b roll/take [2] {final}.mov").stat().st_size == 2000
    assert (folder / LIST).read_text() == "!/doc/b roll/take \\[2\\] \\{final\\}.mov\n"


def test_sweep_with_no_settle_time_takes_a_file_written_a_moment_ago(folder, st, run, monkeypatch):
    monkeypatch.setenv("TVBOX_SETTLE", "0")
    f = put(folder, "doc/new.mp4", size=2000)
    assert run("pass") == 0
    assert os.readlink(f) == "../bigfiles/doc/new.mp4"


def test_sweep_renames_when_it_cant_hard_link(folder, st, run, monkeypatch):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)

    def no_link(*args, **kw):
        raise OSError("no hard links here")
    monkeypatch.setattr(bf.os, "link", no_link)
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"
    assert (folder / "bigfiles/doc/talks/x.mp4").read_text() == "12345" * 400
    assert not list((folder / "doc/talks").glob(".syncthing.*"))


def test_sweep_lists_the_target_before_it_moves_anything(folder, st, run, monkeypatch):
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    events = []
    add, link = bf.Rules.add, bf.os.link

    def logged_add(self, rel):
        events.append(("add", rel))
        return add(self, rel)

    def logged_link(src, dst, **kw):
        events.append(("link", os.path.relpath(dst, folder)))
        return link(src, dst, **kw)
    monkeypatch.setattr(bf.Rules, "add", logged_add)
    monkeypatch.setattr(bf.os, "link", logged_link)
    assert run("pass") == 0
    assert events == [("add", "bigfiles/doc/x.mp4"), ("link", "bigfiles/doc/x.mp4")]


def test_sweep_goes_on_past_a_file_it_cant_move(folder, st, run, capsys):
    stuck = put(folder, "doc/a/x.mp4", size=2000); old(stuck)
    put(folder, "bigfiles/doc/a", "a file where the directory would go")
    fine = put(folder, "doc/b/y.mp4", size=2000); old(fine)
    assert run("pass") == 0
    assert stuck.is_file() and not stuck.is_symlink()
    assert os.readlink(fine) == "../../bigfiles/doc/b/y.mp4"
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "doc/a/x.mp4" in err


def test_sweep_never_moves_a_file_through_a_linked_directory(folder, st, run, capsys):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    (folder / "bigfiles").mkdir()
    os.symlink("../doc", folder / "bigfiles/doc")   # bigfiles/doc/talks/x.mp4 is doc/talks/x.mp4 itself
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink() and f.read_text() == "12345" * 400
    assert "doc/talks/x.mp4" in capsys.readouterr().err


def test_sweep_doesnt_walk_a_linked_document_directory(folder, st, run, tmp_path):
    f = put(tmp_path / "elsewhere", "x.mp4", size=2000); old(f)
    os.symlink(str(tmp_path / "elsewhere"), folder / "doc")
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink()


def test_sweep_logs_each_move_on_its_own_line(folder, state, st, run):
    a = put(folder, "doc/a.mp4", size=2000); old(a)
    b = put(folder, "users/me/b.mp4", size=2000); old(b)
    start = int(time.time())
    assert run("pass") == 0
    got = [json.loads(line) for line in (state / "bigfiles-swept.log").read_text().splitlines()]
    assert [(g["from"], g["to"]) for g in got] == [("doc/a.mp4", "bigfiles/doc/a.mp4"),
                                                   ("users/me/b.mp4", "bigfiles/users/me/b.mp4")]
    assert all(isinstance(g["at"], int) and g["at"] >= start for g in got)
    assert bf.one_pass() == 0
    assert len((state / "bigfiles-swept.log").read_text().splitlines()) == 2


def test_sweep_scans_after_it_moves_a_file_even_with_no_new_line(folder, st, run):
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    put(folder, "bigfiles/doc/x.mp4", size=2000)
    rules(folder, "!/doc/x.mp4\n")
    assert run("pass") == 0
    assert f.is_symlink()
    assert st.posts == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


def test_sweep_keeps_a_file_that_changes_while_it_is_being_moved(folder, st, run, monkeypatch, capsys):
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    target = put(folder, "bigfiles/doc/x.mp4", size=2000)
    cmp = bf.filecmp.cmp

    def cmp_then_edit(a, b, shallow=True):
        same = cmp(a, b, shallow=shallow)
        with open(f, "a") as out:
            out.write("an edit")
        return same
    monkeypatch.setattr(bf.filecmp, "cmp", cmp_then_edit)
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink() and f.read_text().endswith("an edit")
    assert target.read_text() == "12345" * 400
    assert not list((folder / "doc").glob(".syncthing.*"))
    assert "changed while it was being moved" in capsys.readouterr().err


def put_bytes_name(directory, name, size):
    """A file whose name is the bytes name, which needn't be UTF-8. Skips the
    test where the filesystem refuses such a name, as macOS's does."""
    directory.mkdir(parents=True, exist_ok=True)
    path = os.path.join(os.fsencode(directory), name)
    try:
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
    except OSError as e:
        pytest.skip("this filesystem refuses a name that isn't UTF-8: %s" % e)
    os.write(fd, b"x" * size)
    os.close(fd)
    return path


def test_sweep_skips_a_name_that_isnt_utf8_and_saves_the_rest(folder, st, run):
    f = put(folder, "doc/a.mp4", size=2000); old(f)
    bad = put_bytes_name(folder / "doc", b"b\xff.mp4", 2000)
    os.utime(bad, (time.time() - 120, time.time() - 120))
    assert run("pass") == 0
    assert os.readlink(f) == "../bigfiles/doc/a.mp4"
    assert (folder / LIST).read_text() == "!/doc/a.mp4\n"
    assert os.path.isfile(bad) and not os.path.islink(bad)


def test_pass_gives_no_line_to_a_name_that_isnt_utf8(folder, st, run):
    put(folder, "bigfiles/ok.mov")
    put_bytes_name(folder / "bigfiles", b"b\xff.mov", 5)
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/ok.mov\n"


def test_sweep_goes_on_past_any_failure_of_one_file(folder, st, run, monkeypatch, capsys):
    a = put(folder, "doc/a.mp4", size=2000); old(a)
    b = put(folder, "doc/b.mp4", size=2000); old(b)
    move_out = bf._move_out

    def fails_for_a(folder, rules, rel, target, st):
        if rel == "doc/a.mp4":
            raise RuntimeError("something nobody foresaw")
        return move_out(folder, rules, rel, target, st)
    monkeypatch.setattr(bf, "_move_out", fails_for_a)
    assert run("pass") == 0
    assert a.is_file() and not a.is_symlink()
    assert os.readlink(b) == "../bigfiles/doc/b.mp4"
    assert (folder / LIST).read_text() == "!/doc/b.mp4\n"
    err = capsys.readouterr().err
    assert len(err.splitlines()) == 1 and "doc/a.mp4" in err and "something nobody foresaw" in err


@pytest.mark.parametrize("error", [FileExistsError(17, "File exists"),     # it arrived first
                                   PermissionError(1, "Operation not permitted")])  # no hard links, and it arrived
def test_sweep_never_overwrites_a_target_that_arrives_during_the_move(folder, state, st, run, monkeypatch, error):
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    target = folder / "bigfiles/doc/talks/x.mp4"
    link, calls = bf.os.link, []

    def arrives_first(src, dst, **kw):
        calls.append(dst)
        if len(calls) > 1:
            return link(src, dst, **kw)
        with open(dst, "w") as out:       # Syncthing finishes a fetch of TVhome's file
            out.write("other" * 400)
        raise error
    monkeypatch.setattr(bf.os, "link", arrives_first)
    symlink, made = bf.os.symlink, []
    monkeypatch.setattr(bf.os, "symlink", lambda *a, **kw: (made.append(a), symlink(*a, **kw)))
    assert run("pass") == 0
    assert target.read_text() == "other" * 400
    assert f.is_file() and not f.is_symlink() and f.read_text() == "12345" * 400
    assert not list((folder / "doc/talks").glob(".syncthing.*"))
    if isinstance(error, FileExistsError):
        assert made == []                   # no fallback was even begun
    assert run("pass") == 0                 # the next pass finds the two differ
    assert len(calls) == 1 and target.read_text() == "other" * 400 and not f.is_symlink()
    assert json.loads((state / "bigfiles-stuck.json").read_text()) == ["doc/talks/x.mp4"]


def test_sweep_starts_each_pass_with_no_remembered_comparisons(folder, st, run, monkeypatch):
    cleared = []
    clear = bf.filecmp.clear_cache
    monkeypatch.setattr(bf.filecmp, "clear_cache", lambda: (cleared.append(1), clear()))
    assert run("pass") == 0 and run("pass") == 0
    assert len(cleared) == 2


@pytest.mark.parametrize("remote", ["notSharing", "unknown", "paused", None])
def test_pass_sweeps_nothing_unless_tvhome_shares_big_files(folder, state, st, run, remote):
    # Moved while TVhome doesn't take big files, a document TVhome already has
    # would become a link there to a file it holds nowhere.
    f = put(folder, "doc/talks/x.mp4", size=2000); old(f)
    put(folder, "bigfiles/broll/a.mov")
    rules(folder, ""); st.remote_state = remote
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink() and not (folder / "bigfiles/doc").exists()
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"     # the first half runs regardless
    assert not (state / "bigfiles-swept.log").exists()
    st.remote_state = "valid"
    assert run("pass") == 0
    assert os.readlink(f) == "../../bigfiles/doc/talks/x.mp4"


def test_pass_sweeps_nothing_when_syncthing_cant_say_whether_tvhome_shares(folder, st, run, monkeypatch):
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    put(folder, "bigfiles/a.mov"); rules(folder, "")

    def silent(self):
        raise bf.Unreachable("db/completion: timed out")
    monkeypatch.setattr(bf.Syncthing, "sharing", silent)
    assert run("pass") == 0
    assert f.is_file() and not f.is_symlink()
    assert (folder / LIST).read_text() == "!/a.mov\n"


# --- doctor: the check-up's big files check ---------------------------------

@pytest.fixture
def checkup(folder, state, st, run, capsys, monkeypatch):
    monkeypatch.setenv("TVBOX_STIGNORE", str(ROOT / "box" / "stignore"))
    monkeypatch.setenv("TVBOX_BIG_BYTES", "1000")
    # The rules in the folder are the box's own, unless a test says otherwise.
    ours = folder.parent / "stignore-bigfiles"
    ours.write_text("*\n")
    monkeypatch.setenv("TVBOX_STIGNORE_BIG", str(ours))
    (folder / "bigfiles").mkdir(exist_ok=True)
    (folder / "bigfiles/.stignore").write_text("*\n")

    def go():
        assert run("doctor") == 0
        lines = capsys.readouterr().out.splitlines()
        assert len(lines) == 1
        res = json.loads(lines[0])
        assert res["id"] == "bigfiles" and res["fix"] is None
        return res
    return go


def test_checkup_with_no_bigfiles_at_all_is_ok(checkup):
    res = checkup()
    assert res["status"] == "ok" and res["message"] == "Big files: 0 here, 0 on TVhome."


def test_checkup_counts_what_is_here_and_what_tvhome_has(folder, st, checkup):
    set_up_listing(folder, st)
    res = checkup()
    # tv-talk-3 and d.mov are whole on this disk; the other two aren't
    assert res["status"] == "ok" and res["message"] == "Big files: 2 here, 4 on TVhome."


def test_checkup_names_a_big_file_in_a_document_directory(folder, checkup):
    sparse(folder / "doc/b.mov", 2000)
    sparse(folder / "users/sam/a.mov", 2000)
    sparse(folder / "doc/small.txt", 10)
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == ("2 files over 10 MB sync to every member; the first is doc/b.mov. "
                              "Move them into bigfiles/.")


def test_checkup_over_size_in_the_singular(folder, checkup):
    sparse(folder / "doc/b.mov", 2000)
    assert checkup()["message"] == ("1 file over 10 MB syncs to every member: doc/b.mov. "
                                    "Move it into bigfiles/.")


def test_checkup_does_not_count_a_symlink_or_follow_one(folder, checkup, tmp_path):
    sparse(folder / "bigfiles/a.mov", 2000)
    (folder / "doc").mkdir()
    os.symlink("../bigfiles/a.mov", folder / "doc/a.mov")
    sparse(tmp_path / "elsewhere/x.mov", 2000)
    os.symlink(tmp_path / "elsewhere", folder / "users")
    res = checkup()
    assert "over 10 MB" not in res["message"]


def test_checkup_says_what_could_not_be_moved(folder, state, checkup):
    (state / "bigfiles-stuck.json").write_text(json.dumps(["doc/b.mov"]))
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == "doc/b.mov couldn't be moved into bigfiles/: a different file is already there."


def test_checkup_stuck_paths_are_one_sentence(folder, state, checkup):
    (state / "bigfiles-stuck.json").write_text(json.dumps(["doc/z.mov", "doc/c.mov", "doc/m.mov"]))
    assert checkup()["message"] == ("doc/c.mov (and 2 more) couldn't be moved into bigfiles/: "
                                    "a different file is already there.")


def test_checkup_with_an_empty_stuck_list_is_ok(state, checkup):
    (state / "bigfiles-stuck.json").write_text("[]")
    assert checkup()["status"] == "ok"


def test_checkup_names_a_link_to_a_file_tvhome_doesnt_have(folder, st, checkup):
    st.tree = {"bigfiles/a.mov": 5}
    (folder / "doc").mkdir()
    os.symlink("../bigfiles/a.mov", folder / "doc/ok.mov")
    os.symlink("../bigfiles/lost.mov", folder / "doc/lost.mov")
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == "doc/lost.mov links to a big file TVhome doesn't have."


def test_checkup_dangling_links_are_one_sentence(folder, st, checkup):
    (folder / "doc").mkdir()
    for n in "zcm":
        os.symlink("../bigfiles/%s.mov" % n, folder / ("doc/%s.mov" % n))
    assert checkup()["message"] == "doc/c.mov (and 2 more) link to a big file TVhome doesn't have."


def test_checkup_counts_conflict_copies(folder, st, checkup):
    sparse(folder / "bigfiles/b.sync-conflict-20260101-000000-ABC.mov", 5)
    sparse(folder / "bigfiles/a/x.sync-conflict-20260102-000000-ABC.mov", 5)
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == ("2 conflict copies in bigfiles/; the first is "
                              "bigfiles/a/x.sync-conflict-20260102-000000-ABC.mov. "
                              "Delete the ones that aren't wanted.")


def test_checkup_counts_a_conflict_copy_only_tvhome_has(folder, st, checkup):
    # Syncthing keeps the older file as the copy on the machine that had it:
    # when that's TVhome, this box knows of the copy only from Syncthing.
    st.tree = {"bigfiles/b.mov": 5, "bigfiles/b.sync-conflict-20260101-000000-ABC.mov": 5}
    sparse(folder / "bigfiles/b.mov", 5)
    sparse(folder / "bigfiles/a.sync-conflict-20260102-000000-ABC.mov", 5)
    assert checkup()["message"] == ("2 conflict copies in bigfiles/; the first is "
                                    "bigfiles/a.sync-conflict-20260102-000000-ABC.mov. "
                                    "Delete the ones that aren't wanted. "
                                    "Fetch one that isn't on this computer with tv sync before deleting it.")


def test_checkup_one_conflict_copy_only_tvhome_has(st, checkup):
    st.tree = {"bigfiles/b.sync-conflict-1.mov": 5}
    assert checkup()["message"] == ("1 conflict copy in bigfiles/: bigfiles/b.sync-conflict-1.mov. "
                                    "Delete it, or the file it copies, whichever isn't wanted. "
                                    "Fetch one that isn't on this computer with tv sync before deleting it.")


def test_checkup_counts_a_conflict_copy_here_and_on_tvhome_once(folder, st, checkup):
    st.tree = {"bigfiles/b.sync-conflict-1.mov": 5}
    sparse(folder / "bigfiles/b.sync-conflict-1.mov", 5)
    assert checkup()["message"] == ("1 conflict copy in bigfiles/: bigfiles/b.sync-conflict-1.mov. "
                                    "Delete it, or the file it copies, whichever isn't wanted.")


def test_checkup_one_conflict_copy(folder, checkup):
    sparse(folder / "bigfiles/b.sync-conflict-1.mov", 5)
    assert checkup()["message"] == ("1 conflict copy in bigfiles/: bigfiles/b.sync-conflict-1.mov. "
                                    "Delete it, or the file it copies, whichever isn't wanted.")


def test_checkup_warns_of_a_file_that_will_never_sync_but_not_a_ds_store(folder, checkup):
    sparse(folder / "bigfiles/.DS_Store", 5)
    sparse(folder / "bigfiles/a/.ds_store", 5)
    assert checkup()["status"] == "ok"
    sparse(folder / "bigfiles/notes/CLAUDE.md", 5)
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == ("bigfiles/notes/CLAUDE.md will never sync: "
                              "TV keeps names like that out of Syncthing.")


def test_checkup_looks_past_the_big_files_folders_own_files(folder, checkup):
    sparse(folder / "bigfiles/.stversions/notes/CLAUDE.md", 5)
    sparse(folder / "bigfiles/.stversions/b.sync-conflict-1.mov", 5)
    sparse(folder / "bigfiles/.stfolder/syncthing-folder-1a2b3c.txt", 0)
    assert checkup()["status"] == "ok"


def test_checkup_one_line_that_isnt_tvs(folder, checkup):
    rules(folder, "!/a.mov\n!/../src\n")
    assert checkup()["message"] == ("The list of this box's big files had 1 line that isn't TV's; "
                                    "it's ignored.")


def test_checkup_never_sync_paths_are_one_sentence(folder, checkup):
    for n in "zcm":
        sparse(folder / ("bigfiles/%s/CLAUDE.md" % n), 5)
    assert checkup()["message"] == ("bigfiles/c/CLAUDE.md (and 2 more) will never sync: "
                                    "TV keeps names like that out of Syncthing.")


def test_checkup_prints_names_as_written_and_valid_json(folder, state, run, st, capsys, monkeypatch):
    monkeypatch.setenv("TVBOX_STIGNORE", str(ROOT / "box" / "stignore"))
    name = 'doc/caf\u00e9 "x" \\y.mov'
    (state / "bigfiles-stuck.json").write_text(json.dumps([name]))
    assert run("doctor") == 0
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1 and "\u00e9" in out and "\\u00e9" not in out
    assert json.loads(out)["message"].startswith(name + " couldn't")


def test_checkup_counts_lines_that_arent_tvs(folder, checkup):
    rules(folder, "!/a.mov\n!/../src\n*\n")
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == "The list of this box's big files had 2 lines that aren't TV's; they're ignored."


def test_checkup_joins_its_sentences_in_order(folder, state, st, checkup):
    st.tree = {}
    sparse(folder / "doc/b.mov", 2000)
    (state / "bigfiles-stuck.json").write_text(json.dumps(["doc/c.mov"]))
    (folder / "doc").mkdir(exist_ok=True)
    os.symlink("../bigfiles/lost.mov", folder / "doc/lost.mov")
    sparse(folder / "bigfiles/a.sync-conflict-1.mov", 5)
    sparse(folder / "bigfiles/AGENTS.md", 5)
    rules(folder, "!/../src\n")
    msg = checkup()["message"]
    marks = ["over 10 MB", "couldn't be moved", "links to a big file", "conflict cop",
             "will never sync", "isn't TV's"]
    assert [msg.index(m) for m in marks] == sorted(msg.index(m) for m in marks)


def test_checkup_says_when_tvhome_shares_no_big_files(folder, st, run, capsys, checkup):
    sparse(folder / "doc/b.mov", 2000)          # the other checks would have something to say
    (folder / "bigfiles/.stignore").write_text("changed\n")
    st.remote_state = "notSharing"
    assert run("doctor") == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "bigfiles", "status": "warning", "fix": None,
        "message": "TVhome hasn't shared big files with this box yet. If you have only just updated, ask Danny."}
    assert not [r for r in st.requests if r[1].startswith("/rest/db/browse")]


@pytest.mark.parametrize("remote", ["unknown", "paused", None])
def test_checkup_when_not_connected_says_nothing_of_sharing(folder, st, checkup, remote):
    set_up_listing(folder, st); st.remote_state = remote
    res = checkup()
    assert res["status"] == "ok" and res["message"] == "Big files: 2 here, 4 on TVhome."
    sparse(folder / "doc/b.mov", 2000)
    assert checkup()["message"] == "1 file over 10 MB syncs to every member: doc/b.mov. Move it into bigfiles/."


RULES_CHANGED = ("The big files' sync rules have been changed; the box puts TV's back when it starts"
                 " (tv stop, then tv start).")


@pytest.mark.parametrize("mine", ["*\n#include x\n", "*", "", None])
def test_checkup_says_when_the_rules_in_the_folder_have_changed(folder, run, capsys, checkup, mine):
    if mine is None:
        (folder / "bigfiles/.stignore").unlink()
    else:
        (folder / "bigfiles/.stignore").write_text(mine)
    assert run("doctor") == 0
    assert json.loads(capsys.readouterr().out) == {
        "id": "bigfiles", "status": "warning", "message": RULES_CHANGED, "fix": "start-box"}


def test_checkup_rules_warning_comes_before_the_others(folder, run, capsys, checkup):
    sparse(folder / "doc/b.mov", 2000)
    (folder / "bigfiles/.stignore").write_text("changed\n")
    assert run("doctor") == 0
    res = json.loads(capsys.readouterr().out)
    assert res["message"].startswith(RULES_CHANGED + " 1 file over 10 MB") and res["fix"] == "start-box"


def test_checkup_with_syncthing_down_is_a_warning_and_exit_0(folder, st, run, capsys, monkeypatch):
    st.down()
    assert run("doctor") == 0
    res = json.loads(capsys.readouterr().out)
    assert res == {"id": "bigfiles", "status": "warning",
                   "message": "Not checked: the box's Syncthing isn't answering.", "fix": None}


# --- status, for tvbox-status ------------------------------------------------

def test_status_counts_what_has_not_arrived_and_recent_sweeps(folder, state, st, run, capsys):
    set_up_listing(folder, st)
    now = int(time.time())
    (state / "bigfiles-swept.log").write_text(
        json.dumps({"at": now - 2 * 3600, "from": "doc/talks/x.mp4", "to": "bigfiles/doc/talks/x.mp4"}) + "\n"
        "not json at all\n"
        + json.dumps({"at": now - 2 * 86400, "from": "doc/old.mp4", "to": "bigfiles/doc/old.mp4"}) + "\n")
    assert run("status") == 0
    # Only the 12 MB file is being fetched; 40% of it (4.8 MB) is here. The 800 MB file has no line.
    got = json.loads(capsys.readouterr().out)
    assert got["shared"] is True and got["total"] == 4 and got["need_files"] == 1
    assert 7_100_000 <= got["need_bytes"] <= 7_200_000 and got["need_human"] == "7 MB"   # to the filesystem's block
    assert got["sending"] == 1
    assert got["swept"] == [{"from": "doc/talks/x.mp4", "to": "bigfiles/doc/talks/x.mp4"}]


def test_status_bytes_to_go_fall_as_the_partial_file_fills(folder, state, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 4_000_000}
    rules(folder, "!/a.mov\n")
    left = []
    for written in (0, 1_000_000, 3_000_000):
        if written:
            arrived(folder / "bigfiles/.syncthing.a.mov.tmp", 4_000_000, written)
        assert run("status") == 0
        left.append(json.loads(capsys.readouterr().out)["need_bytes"])
    assert left[0] == 4_000_000 and left[0] > left[1] > left[2] > 0


def test_status_counts_a_covered_file_not_here_as_all_to_go(folder, state, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 700, "bigfiles/b.mov": 5}
    rules(folder, "!/a.mov\n")
    assert run("status") == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["need_files"], got["need_bytes"]) == (1, 700)


def test_status_when_tvhome_shares_nothing(folder, state, st, run, capsys):
    set_up_listing(folder, st); st.remote_state = "notSharing"
    st.remote_need = {"bigfiles/new/d.mov"}
    assert run("status") == 0
    got = json.loads(capsys.readouterr().out)
    assert got == {"shared": False, "total": 0, "need_files": 0, "need_bytes": 0, "need_human": "0 B",
                   "sending": 0, "swept": []}
    assert not [r for r in st.requests if r[1].startswith("/rest/db/browse")]


@pytest.mark.parametrize("remote", ["unknown", "paused", None])
def test_status_when_not_connected_counts_from_what_tvhome_had(folder, state, st, run, capsys, remote):
    set_up_listing(folder, st); st.remote_state = remote
    assert run("status") == 0
    got = json.loads(capsys.readouterr().out)
    assert got["shared"] is True and got["total"] == 4 and got["need_files"] == 1


def test_status_takes_no_lock(folder, state, st, run, capsys):
    set_up_listing(folder, st)
    fd = os.open(state / "bigfiles.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        t0 = time.monotonic()
        assert run("status") == 0 and time.monotonic() - t0 < 2
    finally:
        os.close(fd)


def test_status_without_a_log_or_big_files(state, st, run, capsys):
    assert run("status") == 0
    assert json.loads(capsys.readouterr().out) == {
        "shared": True, "total": 0, "need_files": 0, "need_bytes": 0, "need_human": "0 B", "sending": 0,
        "swept": []}


def test_status_with_syncthing_down_prints_nothing_and_exits_3(st, run, capsys):
    st.down()
    assert run("status") == 3
    assert capsys.readouterr().out == ""


# --- while a big file transfers -----------------------------------------------

def asked_to_scan(st):
    """The scans posted, answered or not (posts has only those answered)."""
    return [p for m, p in st.requests if m == "POST" and urlsplit(p).path == "/rest/db/scan"]


def test_sync_during_a_transfer_succeeds_and_says_it_waits(folder, st, run, capsys):
    st.tree = {"bigfiles/broll/a.mov": 5}; st.busy = True; st.silent_scans = True
    assert run("sync", "bigfiles/broll/a.mov") == 0
    assert capsys.readouterr().out == ("Fetching 1 file, 5 B. tv sync shows progress.\n"
                                       "It starts after the transfer that's running now.\n")
    assert (folder / "bigfiles/.stignore-bigfiles").read_text() == "!/broll/a.mov\n"


@pytest.mark.parametrize("busy, silent", [(True, False), (False, True)])
def test_sync_says_it_waits_when_busy_or_unanswered(folder, st, run, capsys, busy, silent):
    st.tree = {"bigfiles/a.mov": 5}; st.busy = busy; st.silent_scans = silent
    assert run("sync", "bigfiles/a.mov") == 0
    assert capsys.readouterr().out.endswith("\nIt starts after the transfer that's running now.\n")
    assert asked_to_scan(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


def test_unsync_during_a_transfer_refuses_at_once(folder, st, run, capsys):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n"); st.held("bigfiles/broll/a.mov"); st.busy = True
    t0 = time.monotonic(); assert run("unsync", "bigfiles/broll/a.mov") == 1; assert time.monotonic() - t0 < 2
    assert "is being transferred" in capsys.readouterr().err
    assert (folder / "bigfiles/broll/a.mov").exists() and st.posts == []


def test_unsync_during_a_transfer_says_why_and_changes_nothing(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    st.state = "sync-preparing"
    assert run("unsync", "bigfiles/review/b.mp4") == 1
    assert capsys.readouterr().err == ("A big file is being transferred, so nothing can be removed just now."
                                       " tv sync shows when it's done.\n")
    assert (folder / LIST).read_text() == "!/review\n" and st.posts == []


def test_pass_during_a_transfer_is_no_failure(folder, st, run):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, ""); st.busy = True; st.silent_scans = True
    assert run("pass") == 0
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"
    assert asked_to_scan(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


# --- sync --wait --------------------------------------------------------------

def polls(monkeypatch, at=None, then=None):
    """Count sync --wait's polls, without waiting between them; at the at'th,
    run then(). The list of sleeps."""
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        if len(slept) == at:
            then()
        if len(slept) > 1000:
            raise AssertionError("still waiting after 1000 polls")
    monkeypatch.setattr(bf.time, "sleep", sleep)
    return slept


def browses(st):
    return [p for _, p in st.requests if urlsplit(p).path == "/rest/db/browse"]


def test_sync_wait_reads_tvhome_every_fifth_poll(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5}
    (folder / "bigfiles").mkdir()
    slept = polls(monkeypatch, at=12, then=lambda: put(folder, "bigfiles/a.mov"))
    assert run("sync", "--wait", "bigfiles/a.mov") == 0
    assert len(slept) == 12
    assert len(browses(st)) == 1 + 2          # sync's own, then the 5th and 10th polls
    assert capsys.readouterr().out.endswith("Fetched.\n")


def test_sync_wait_ends_when_a_file_is_no_longer_listed(folder, state, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/review/b.mp4": 5, "bigfiles/review/c.mp4": 5}

    def unlist():
        with bf.Rules(folder, state) as r:
            r.paths = ["bigfiles/review/b.mp4"]; r.save()
    slept = polls(monkeypatch, at=2, then=unlist)
    assert run("sync", "--wait", "bigfiles/review") == 1
    assert len(slept) == 2                     # the next poll read the list
    out = capsys.readouterr()
    assert out.err == "bigfiles/review/c.mp4 is no longer being fetched.\n"
    assert "Fetched." not in out.out


def test_sync_wait_ends_when_tvhome_no_longer_has_a_file(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5, "bigfiles/b.mov": 5}
    polls(monkeypatch, at=1, then=lambda: st.tree.pop("bigfiles/b.mov"))
    assert run("sync", "--wait", "bigfiles/a.mov", "bigfiles/b.mov") == 1
    assert capsys.readouterr().err == "TVhome no longer has bigfiles/b.mov.\n"
    assert len(browses(st)) == 2


def test_sync_wait_counts_a_file_here_though_tvhome_lost_it(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5}
    (folder / "bigfiles").mkdir()

    def arrive_and_leave():
        put(folder, "bigfiles/a.mov"); st.tree.clear()
    polls(monkeypatch, at=4, then=arrive_and_leave)
    assert run("sync", "--wait", "bigfiles/a.mov") == 0
    assert capsys.readouterr().out.endswith("Fetched.\n")


def test_sync_wait_with_syncthing_gone_is_exit_3(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5}
    polls(monkeypatch, at=1, then=st.down)
    assert run("sync", "--wait", "bigfiles/a.mov") == 3
    assert capsys.readouterr().err == "The box's Syncthing isn't answering yet. Try again in a minute.\n"


# --- unsync: what it checks, and what it gives back ---------------------------

def test_unsync_of_a_path_that_names_nothing_leaves_the_directory_followed(folder, st, run):
    put(folder, "bigfiles/review/b.mp4"); rules(folder, "!/review\n"); st.tree = {"bigfiles/review/b.mp4": 1}
    assert run("unsync", "bigfiles/review/typo.mp4") == 2
    assert (folder / "bigfiles/.stignore-bigfiles").read_text() == "!/review\n"


def test_unsync_of_a_path_that_names_nothing_says_so_and_changes_nothing(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/a.mov")
    rules(folder, "!/review\n!/a.mov\n"); st.held("bigfiles/a.mov"); st.tree = {"bigfiles/review/b.mp4": 1}
    assert run("unsync", "bigfiles/a.mov", "bigfiles/review/typo.mp4") == 2
    assert capsys.readouterr().err == "bigfiles/review/typo.mp4 isn't a big file here or on TVhome.\n"
    assert (folder / "bigfiles/a.mov").exists() and st.posts == []
    assert (folder / LIST).read_text() == "!/review\n!/a.mov\n"


def test_unsync_takes_a_path_only_tvhome_or_a_line_names(folder, st, run, capsys):
    rules(folder, "!/review/c.mp4\n"); st.tree = {"bigfiles/broll/a.mov": 5}
    assert run("unsync", "bigfiles/broll/a.mov", "bigfiles/review") == 0
    assert capsys.readouterr().out == ("bigfiles/broll/a.mov isn't on this computer.\n"
                                       "Stopped fetching bigfiles/review.\n")
    assert (folder / LIST).read_text() == ""


def test_a_partial_copy_on_tvhome_doesnt_count(folder, st, run, capsys):
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/broll/a.mov\n"); st.held("bigfiles/broll/a.mov")
    st.files["bigfiles/broll/a.mov"]["availability"] = [{"id": TVHOME_ID, "fromTemporary": True}]
    assert run("unsync", "bigfiles/broll/a.mov") == 1
    assert (folder / "bigfiles/broll/a.mov").exists()
    assert (folder / LIST).read_text() == "!/broll/a.mov\n"
    assert "TVhome doesn't have all of bigfiles/broll/a.mov yet" in capsys.readouterr().err


def test_a_whole_copy_on_tvhome_counts():
    answer = {"global": {"version": ["A:2"]}, "local": {"version": ["A:2"]}}
    for entry, has in [({"id": TVHOME_ID}, True), ({"id": TVHOME_ID, "fromTemporary": False}, True),
                       ({"id": TVHOME_ID, "fromTemporary": None}, True),
                       ({"id": TVHOME_ID, "fromTemporary": True}, False), ({"id": "OTHER"}, False)]:
        assert bf.tvhome_has(dict(answer, availability=[entry]), TVHOME_ID) is has, entry


def test_unsync_gives_lines_back_when_something_breaks_partway(folder, st, run, monkeypatch):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4")
    seen, looks = bf._seen, []

    def breaks_at_the_second_look_at_c(path):
        looks.append(path)
        if path.endswith("c.mp4") and looks.count(path) == 2:
            raise RuntimeError("something nobody foresaw")
        return seen(path)
    monkeypatch.setattr(bf, "_seen", breaks_at_the_second_look_at_c)
    with pytest.raises(RuntimeError, match="something nobody foresaw"):
        run("unsync", "bigfiles/review")
    assert not (folder / "bigfiles/review/b.mp4").exists()    # deleted before it broke
    assert (folder / "bigfiles/review/c.mp4").exists()
    assert (folder / LIST).read_text() == "!/review/c.mp4\n"  # and never a line for b


@pytest.mark.parametrize("error", [RuntimeError, KeyboardInterrupt])
def test_unsync_interrupted_while_it_waits_keeps_the_file_listed(folder, st, run, monkeypatch, error):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov")
    let_go = bf._let_go
    calls = []

    def breaks_in_the_wait(answer):
        calls.append(answer)
        if len(calls) > 1:       # the first is the check, before any line changes
            raise error("stop")
        return let_go(answer)
    monkeypatch.setattr(bf, "_let_go", breaks_in_the_wait)
    with pytest.raises(error, match="stop"):
        run("unsync", "bigfiles/a.mov")
    assert (folder / "bigfiles/a.mov").exists()
    assert (folder / LIST).read_text() == "!/a.mov\n"


# --- percentages, the list, names -------------------------------------------

def test_percent_is_what_has_arrived(folder, st, run, capsys):
    # the partial file is created at full length (truncate) with 40% of it written
    # (50 MB: macOS's filesystem keeps a smaller file whole once anything is written to it.)
    st.tree = {"bigfiles/a.mov": 50_000_000}; rules(folder, "!/a.mov\n")
    arrived(folder / "bigfiles/.syncthing.a.mov.tmp", 50_000_000, 20_000_000)
    assert run("list", "--json") == 0
    got = json.loads(capsys.readouterr().out)["files"]
    assert [(f["state"], f["percent"]) for f in got] == [("fetching", 40)]


def test_percent_of_a_partial_file_with_nothing_in_it_yet_is_0(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 50_000_000}; rules(folder, "!/a.mov\n")
    arrived(folder / "bigfiles/.syncthing.a.mov.tmp", 50_000_000, 0)
    assert run("list", "--json") == 0
    assert json.loads(capsys.readouterr().out)["files"][0]["percent"] == 0


def test_percent_of_a_file_still_coming_is_never_100(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 10}; rules(folder, "!/a.mov\n")
    put(folder, "bigfiles/.syncthing.a.mov.tmp", size=9)    # a whole block on disk
    assert run("list", "--json") == 0
    assert json.loads(capsys.readouterr().out)["files"][0]["percent"] == 99


def test_a_line_that_isnt_utf8_is_dropped(folder, state, run):
    (folder / "bigfiles").mkdir()
    (folder / LIST).write_bytes(b"!/a.mov\n!/b\xff.mov\n!/c.mov\n")
    with bf.Rules(folder, state) as r:
        assert r.paths == ["bigfiles/a.mov", "bigfiles/c.mov"] and len(r.dropped) == 1
    assert run("tidy") == 0
    assert (folder / LIST).read_text() == "!/a.mov\n!/c.mov\n"


@pytest.mark.parametrize("command", ["sync", "unsync"])
@pytest.mark.parametrize("rel", ["bigfiles/.stignore-bigfiles", "bigfiles/.stfolder"])
def test_the_big_files_folders_own_files_are_refused(folder, st, run, capsys, command, rel):
    (folder / "bigfiles/.stfolder").mkdir(parents=True); rules(folder, "!/a.mov\n")
    st.tree = {rel: 5}
    assert run(command, rel) == 2
    assert capsys.readouterr().err == "%s is one of the big files' folder's own files.\n" % rel
    assert (folder / LIST).read_text() == "!/a.mov\n" and st.posts == []


def test_browse_leaves_out_the_big_files_folders_own_files(st):
    st.tree = {"bigfiles/.stignore": 3, "bigfiles/.stignore-bigfiles": 2, "bigfiles/.stfolder/x": 1,
               "bigfiles/.stversions/a.mov": 5, "bigfiles/a.mov": 7, "bigfiles/x/.stignore": 1}
    assert bf.Syncthing().browse() == {"bigfiles/a.mov": 7, "bigfiles/x/.stignore": 1}


def test_sync_says_why_a_name_cant_be_fetched_by_itself(folder, st, run, capsys):
    st.tree = {"bigfiles/review/c.mp4 ": 5}
    assert run("sync", "bigfiles/review/c.mp4 ") == 2
    assert capsys.readouterr().err == (
        "\"bigfiles/review/c.mp4 \" has a character Syncthing's rules can't name, so it can't be fetched"
        " by itself. Fetch the directory it is in.\n")
    assert st.posts == []


def test_unsync_says_why_it_cant_list_an_ignored_file_again(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4 ")
    rules(folder, "!/review/b.mp4\n"); st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4 ")
    st.files["bigfiles/review/c.mp4 "]["local"]["ignored"] = True
    assert run("unsync", "bigfiles/review") == 1
    err = capsys.readouterr().err
    assert err == ("\"bigfiles/review/c.mp4 \" isn't being synced right now, so TVhome may not have what's"
                   " on this computer. It has a character Syncthing's rules can't name, so it can't be"
                   " synced by itself: sync the directory it is in, then try again.\n")
    assert all((folder / f).exists() for f in ["bigfiles/review/b.mp4", "bigfiles/review/c.mp4 "])
    assert (folder / LIST).read_text() == "!/review/b.mp4\n"


# --- one place for Syncthing not answering, one threshold ---------------------

@pytest.mark.parametrize("argv", [["list"], ["list", "--json"], ["sync", "bigfiles/a.mov"],
                                  ["unsync", "bigfiles/a.mov"]])
def test_each_command_says_syncthing_isnt_answering_the_same_way(folder, st, run, capsys, argv):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.down()
    assert run(*argv) == 3
    out = capsys.readouterr()
    assert out.out == "" and out.err == "The box's Syncthing isn't answering yet. Try again in a minute.\n"


def test_status_with_syncthing_down_says_nothing_at_all(st, run, capsys):
    st.down()
    assert run("status") == 3
    assert capsys.readouterr() == ("", "")


def test_pass_that_loses_syncthing_partway_is_exit_3(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/a.mov"); rules(folder, "")

    def gone(self, subs=None, **kw):
        raise bf.Unreachable("db/scan: connection refused")
    monkeypatch.setattr(bf.Syncthing, "scan", gone)
    assert run("pass") == 3
    assert capsys.readouterr().err == "The box's Syncthing isn't answering yet. Try again in a minute.\n"


def test_the_threshold_is_one_constant(folder, st, run, capsys, monkeypatch):
    assert bf.BIG_BYTES == 10485760
    monkeypatch.delenv("TVBOX_BIG_BYTES")
    monkeypatch.setattr(bf, "BIG_BYTES", 1000)
    f = put(folder, "doc/x.mp4", size=2000); old(f)
    put(folder, "site/y.mp4", size=2000)
    assert run("pass") == 0 and f.is_symlink()
    assert run("doctor") == 0
    assert "site/y.mp4" in json.loads(capsys.readouterr().out.splitlines()[-1])["message"]


def test_the_usage_lists_every_command():
    for command in ["tidy", "list", "sync", "unsync", "pass", "watch", "doctor", "status"]:
        assert "tvbox-bigfiles %s" % command in bf.__doc__


# --- review round 1 -----------------------------------------------------------

def unlistable(directory):
    """A file in directory whose name no line can hold, of whichever such name
    the filesystem allows. Its path; skips the test where none can be made."""
    directory.mkdir(parents=True, exist_ok=True)
    for name in ["c.mp4 ", "c\tx.mp4", "c\x01x.mp4"]:
        try:
            (directory / name).write_text("12345")
            return directory / name
        except OSError:
            continue
    pytest.skip("this filesystem allows no name the list can't hold")


CANT_HOLD = ("%s has a name the list of big files can't hold, so it can't be removed from this"
             " computer. Rename it on a computer that has it, then try again.\n")


def test_unsync_refuses_a_directory_holding_a_name_the_list_cant_hold(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); odd = unlistable(folder / "bigfiles/review")
    rel = str(odd.relative_to(folder))
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held(rel)
    before = (folder / LIST).read_bytes()
    assert run("unsync", "bigfiles/review") == 1
    assert capsys.readouterr().err == CANT_HOLD % json.dumps(rel, ensure_ascii=False)
    assert (folder / "bigfiles/review/b.mp4").exists() and odd.exists()
    assert (folder / LIST).read_bytes() == before and folder_scans(st) == []


def test_unsync_refuses_a_name_the_list_cant_hold_named_directly(folder, st, run, capsys):
    put(folder, "bigfiles/review/b.mp4"); odd = unlistable(folder / "bigfiles/review")
    rel = str(odd.relative_to(folder))
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held(rel)
    before = (folder / LIST).read_bytes()
    assert run("unsync", rel) == 1
    assert capsys.readouterr().err == CANT_HOLD % json.dumps(rel, ensure_ascii=False)
    assert (folder / "bigfiles/review/b.mp4").exists() and odd.exists()
    assert (folder / LIST).read_bytes() == before and st.posts == []


def test_unsync_interrupted_just_after_saving_the_list_gives_the_line_back(folder, st, run, monkeypatch):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov")
    save, saves = bf.Rules.save, []

    def save_then_interrupt(self):
        saves.append(1)
        done = save(self)
        if len(saves) == 1:
            raise KeyboardInterrupt("just after the save")
        return done
    monkeypatch.setattr(bf.Rules, "save", save_then_interrupt)
    with pytest.raises(KeyboardInterrupt):
        run("unsync", "bigfiles/a.mov")
    assert (folder / "bigfiles/a.mov").exists()
    assert (folder / LIST).read_text() == "!/a.mov\n"


def test_unsync_outcome_stands_when_the_give_backs_scan_fails(folder, st, run, capsys, monkeypatch):
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4")
    scan, whole = bf.Syncthing.scan, []

    def second_whole_scan_fails(self, subs=None, **kw):
        if not subs:
            whole.append(1)
            if len(whole) == 1:
                done = scan(self, subs, **kw)
                put(folder, "bigfiles/review/c.mp4", "edited")
                return done
            raise bf.Unreachable("db/scan: connection refused")
        return scan(self, subs, **kw)
    monkeypatch.setattr(bf.Syncthing, "scan", second_whole_scan_fails)
    assert run("unsync", "bigfiles/review") == 1
    out = capsys.readouterr()
    assert "Removed your copy. TVhome still has it." in out.out
    assert out.err == "bigfiles/review/c.mp4 changed while it was being removed, so it was kept.\n"
    assert (folder / LIST).read_text() == "!/review/c.mp4\n" and len(whole) == 2


def test_unsync_refuses_while_busy_without_waiting_for_the_lock(folder, state, st, run, capsys):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov"); st.busy = True
    holding, done = threading.Event(), threading.Event()

    def hold():
        with bf.Rules(folder, state):
            holding.set()
            done.wait(10)
    threading.Thread(target=hold, daemon=True).start()
    assert holding.wait(5)
    try:
        t0 = time.monotonic()
        assert run("unsync", "bigfiles/a.mov") == 1
        assert time.monotonic() - t0 < 2
    finally:
        done.set()
    assert "is being transferred" in capsys.readouterr().err


def test_sync_asks_whether_busy_before_it_saves(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}; st.status_fails = True
    assert run("sync", "bigfiles/a.mov") == 3
    assert not (folder / LIST).exists() and st.posts == []
    assert run("sync", "bigfiles/a.mov") == 3       # and a retry still finds the work to do
    st.status_fails = False
    assert run("sync", "bigfiles/a.mov") == 0
    assert (folder / LIST).read_text() == "!/a.mov\n"
    assert folder_scans(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles"]


@pytest.mark.parametrize("doing, said", [
    ("error", "The big files' folder has stopped with an error, so nothing can be removed."
              " tv doctor says what is wrong.\n"),
    ("scanning", "The box is reading the big files just now, so nothing can be removed for a moment."
                 " Try again shortly.\n"),
    ("scan-waiting", "The box is reading the big files just now, so nothing can be removed for a moment."
                     " Try again shortly.\n"),
    ("syncing", "A big file is being transferred, so nothing can be removed just now."
                " tv sync shows when it's done.\n"),
    ("cleaning", "A big file is being transferred, so nothing can be removed just now."
                 " tv sync shows when it's done.\n")])
def test_unsync_says_what_the_folder_is_doing(folder, st, run, capsys, doing, said):
    put(folder, "bigfiles/a.mov"); rules(folder, "!/a.mov\n"); st.held("bigfiles/a.mov"); st.state = doing
    assert run("unsync", "bigfiles/a.mov") == 1
    assert capsys.readouterr().err == said
    assert (folder / "bigfiles/a.mov").exists() and st.posts == []


@pytest.mark.parametrize("doing, silent, second", [
    ("scanning", False, "It starts once the box has finished reading the big files.\n"),
    ("scan-waiting", True, "It starts once the box has finished reading the big files.\n"),
    ("sync-waiting", False, "It starts after the transfer that's running now.\n"),
    ("idle", True, "It starts after the transfer that's running now.\n"),
    ("idle", False, "")])
def test_sync_says_what_the_fetch_waits_for(folder, st, run, capsys, doing, silent, second):
    st.tree = {"bigfiles/a.mov": 5}; st.state = doing; st.silent_scans = silent
    assert run("sync", "bigfiles/a.mov") == 0
    assert capsys.readouterr().out == "Fetching 1 file, 5 B. tv sync shows progress.\n" + second
    assert (folder / LIST).read_text() == "!/a.mov\n"


@pytest.mark.parametrize("state", ["idle", "error", "scanning"])
def test_the_client_gives_the_folders_state(st, state):
    st.state = state
    assert bf.Syncthing().state() == state
    assert st.requests[-1] == ("GET", "/rest/db/status?folder=terminalvalues-bigfiles")


def test_unsync_gives_no_line_to_a_file_it_deleted(folder, st, run, monkeypatch):
    # b is deleted, then a new b appears before c's trouble: this run deleted
    # the file b was, so it lists no b (the next pass will list the new one).
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4"); st.held("bigfiles/review/c.mp4")
    seen, looks = bf._seen, []

    def b_returns_then_c_breaks(path):
        looks.append(path)
        if path.endswith("c.mp4") and looks.count(path) == 2:
            put(folder, "bigfiles/review/b.mp4", "new")
            raise RuntimeError("something nobody foresaw")
        return seen(path)
    monkeypatch.setattr(bf, "_seen", b_returns_then_c_breaks)
    with pytest.raises(RuntimeError):
        run("unsync", "bigfiles/review")
    assert (folder / LIST).read_text() == "!/review/c.mp4\n"


def test_unsync_gives_no_line_to_a_file_gone_from_disk(folder, st, run, monkeypatch):
    monkeypatch.setenv("TVBOX_WAIT", "1"); monkeypatch.setattr(bf, "POLL", 0.1)
    put(folder, "bigfiles/review/b.mp4"); put(folder, "bigfiles/review/c.mp4")
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4", ignored_after_scan=False)
    st.held("bigfiles/review/c.mp4", ignored_after_scan=False)
    edit_after_the_scan(monkeypatch, lambda: os.remove(folder / "bigfiles/review/c.mp4"))
    assert run("unsync", "bigfiles/review") == 1      # Syncthing never let go
    assert (folder / "bigfiles/review/b.mp4").exists()
    assert (folder / LIST).read_text() == "!/review/b.mp4\n"


# --- a stopped folder, a file that can't be fetched ---------------------------

STOPPED_WHY = "error while loading ignores: open .stignore-bigfiles: no such file or directory"


def test_the_client_gives_the_folders_error_and_what_it_couldnt_fetch(st):
    c = bf.Syncthing()
    assert c.status() == ("idle", "") and c.errors() == []
    st.state, st.error = "error", STOPPED_WHY
    st.errors = [("bigfiles/b/x.mov", "insufficient space"), ("bigfiles/a.mov", "no peers")]
    assert c.status() == ("error", STOPPED_WHY)
    assert c.errors() == [("bigfiles/a.mov", "no peers"), ("bigfiles/b/x.mov", "insufficient space")]
    assert st.requests[-1] == ("GET", "/rest/folder/errors?folder=terminalvalues-bigfiles")


def test_checkup_says_first_that_the_folder_has_stopped(folder, st, run, capsys, checkup):
    sparse(folder / "doc/b.mov", 2000)
    (folder / "bigfiles/.stignore").write_text("changed\n")
    st.state, st.error = "error", STOPPED_WHY
    assert run("doctor") == 0
    res = json.loads(capsys.readouterr().out)
    assert res["status"] == "warning" and res["fix"] == "start-box"
    assert res["message"] == ("The big files' folder has stopped: " + STOPPED_WHY + ". " + RULES_CHANGED
                              + " 1 file over 10 MB syncs to every member: doc/b.mov. Move it into bigfiles/.")


def test_checkup_says_the_folder_has_stopped_with_no_reason_given(folder, st, run, capsys, checkup):
    st.state = "error"
    assert run("doctor") == 0
    res = json.loads(capsys.readouterr().out)
    assert res["message"] == "The big files' folder has stopped." and res["fix"] == "start-box"


def test_checkup_not_shared_comes_before_a_stopped_folder(folder, st, run, capsys, checkup):
    st.state, st.error, st.remote_state = "error", STOPPED_WHY, "notSharing"
    assert run("doctor") == 0
    assert json.loads(capsys.readouterr().out)["message"].startswith("TVhome hasn't shared big files")


def test_checkup_names_a_file_syncthing_couldnt_fetch(st, checkup):
    st.errors = [("bigfiles/broll/a.mov", "insufficient space in folder")]
    res = checkup()
    assert res["status"] == "warning"
    assert res["message"] == "Syncthing couldn't fetch 1 big file: bigfiles/broll/a.mov: insufficient space in folder."


def test_checkup_names_the_first_of_the_files_syncthing_couldnt_fetch(st, checkup):
    st.errors = [("bigfiles/z.mov", "no peers"), ("bigfiles/broll/a.mov", "insufficient space"),
                 ("bigfiles/m.mov", "no peers")]
    assert checkup()["message"] == ("Syncthing couldn't fetch 3 big files. The first: bigfiles/broll/a.mov:"
                                    " insufficient space.")


def test_checkup_stopped_comes_before_what_couldnt_be_fetched(folder, st, run, capsys, checkup):
    st.state, st.error = "error", STOPPED_WHY
    st.errors = [("bigfiles/a.mov", "no peers")]
    sparse(folder / "doc/b.mov", 2000)
    assert run("doctor") == 0
    msg = json.loads(capsys.readouterr().out)["message"]
    assert msg.index("has stopped") < msg.index("couldn't fetch") < msg.index("over 10 MB")


SYNC_STOPPED = ("The big files' folder has stopped with an error, so nothing can be fetched."
                " tv doctor says what is wrong.\n")


@pytest.mark.parametrize("silent", [False, True])
def test_sync_refuses_while_the_folder_has_stopped(folder, st, run, capsys, silent):
    st.tree = {"bigfiles/a.mov": 5}; st.state, st.error = "error", STOPPED_WHY; st.silent_scans = silent
    rules(folder, "!/old.mov\n")
    assert run("sync", "bigfiles/a.mov") == 1
    out = capsys.readouterr()
    assert out.err == SYNC_STOPPED and out.out == ""
    assert (folder / LIST).read_text() == "!/old.mov\n" and st.posts == []


def test_sync_of_a_file_already_listed_refuses_while_the_folder_has_stopped(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}; st.state = "error"
    rules(folder, "!/a.mov\n")
    assert run("sync", "bigfiles/a.mov") == 1
    assert capsys.readouterr().err == SYNC_STOPPED


def test_sync_of_a_file_already_here_is_here_while_the_folder_has_stopped(folder, st, run, capsys):
    st.tree = {"bigfiles/a.mov": 5}; st.state = "error"
    rules(folder, "!/a.mov\n"); put(folder, "bigfiles/a.mov")
    assert run("sync", "bigfiles/a.mov") == 0
    assert capsys.readouterr().out == "Already here.\n"


def test_sync_wait_stops_when_the_folder_stops(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5}

    def stop():
        st.state, st.error = "error", STOPPED_WHY
    slept = polls(monkeypatch, at=2, then=stop)
    assert run("sync", "--wait", "bigfiles/a.mov") == 1
    assert len(slept) == 2
    out = capsys.readouterr()
    assert out.err == "The big files' folder has stopped with an error. tv doctor says what is wrong.\n"
    assert "Fetched." not in out.out


def test_sync_wait_stops_when_syncthing_cant_fetch_the_file(folder, st, run, capsys, monkeypatch):
    st.tree = {"bigfiles/a.mov": 5, "bigfiles/b.mov": 5}
    steps = {1: lambda: st.errors.append(("bigfiles/other.mov", "no peers")),     # not one waited for
             3: lambda: st.errors.append(("bigfiles/b.mov", "insufficient space in folder"))}
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        steps.get(len(slept), lambda: None)()
        if len(slept) > 1000:
            raise AssertionError("still waiting after 1000 polls")
    monkeypatch.setattr(bf.time, "sleep", sleep)
    assert run("sync", "--wait", "bigfiles/a.mov", "bigfiles/b.mov") == 1
    assert len(slept) == 3
    assert capsys.readouterr().err == "Syncthing couldn't fetch bigfiles/b.mov: insufficient space in folder.\n"


# --- names the list can't hold, in the check-up --------------------------------

def test_checkup_names_a_file_whose_name_the_list_cant_hold(folder, checkup):
    put(folder, "bigfiles/review/b.mp4"); odd = unlistable(folder / "bigfiles/review")
    rules(folder, "!/review/b.mp4\n")
    rel = str(odd.relative_to(folder))
    assert checkup()["message"] == ("%s has a name the list of big files can't hold, so it isn't being sent"
                                    " to TVhome. Rename it." % json.dumps(rel, ensure_ascii=False))


def test_checkup_names_the_first_of_the_files_whose_names_the_list_cant_hold(folder, checkup):
    first = unlistable(folder / "bigfiles/a"); unlistable(folder / "bigfiles/b")
    rel = str(first.relative_to(folder))
    assert checkup()["message"] == ("%s (and 1 more) have names the list of big files can't hold, so they"
                                    " aren't being sent to TVhome. Rename them."
                                    % json.dumps(rel, ensure_ascii=False))


def test_checkup_says_nothing_of_such_a_name_a_directory_line_covers(folder, checkup):
    unlistable(folder / "bigfiles/review")
    rules(folder, "!/review\n")
    assert checkup()["status"] == "ok"


# --- unsync: a scan that takes too long, a name TV never syncs ------------------

@pytest.mark.parametrize("first", [[], ["bigfiles/gone.mov"]])
def test_unsync_while_the_box_is_still_reading_the_file_changes_nothing(folder, st, run, capsys, monkeypatch, first):
    monkeypatch.setattr(bf, "TIMEOUT", 0.3); monkeypatch.setenv("TVBOX_WAIT", "0.3")
    put(folder, "bigfiles/broll/a.mov"); rules(folder, "!/gone.mov\n!/broll/a.mov\n"); st.held("bigfiles/broll/a.mov")
    st.silent_scans = True              # a scan of a big file can take longer than the wait
    assert run("unsync", *first, "bigfiles/broll/a.mov") == 1
    # the first target with something here to read
    assert capsys.readouterr().err == "The box is still reading bigfiles/broll/a.mov. Try again shortly.\n"
    assert (folder / "bigfiles/broll/a.mov").exists()
    assert (folder / LIST).read_text() == "!/gone.mov\n!/broll/a.mov\n"
    assert asked_to_scan(st) == ["/rest/db/scan?folder=terminalvalues-bigfiles&sub=broll%2Fa.mov"]


@pytest.mark.parametrize("rel", ["bigfiles/review/.DS_Store", "bigfiles/review/CLAUDE.md",
                                 "bigfiles/review/.claude/notes.mov"])
def test_unsync_refuses_a_file_tv_never_syncs(folder, st, run, capsys, rel):
    put(folder, "bigfiles/review/b.mp4"); put(folder, rel)
    rules(folder, "!/review\n"); st.held("bigfiles/review/b.mp4")
    assert run("unsync", rel) == 2
    assert capsys.readouterr().err == "%s is a file TV never syncs, so there is nothing of it on TVhome to keep.\n" % rel
    assert (folder / LIST).read_text() == "!/review\n"
    assert (folder / rel).exists() and st.requests == []


@pytest.mark.parametrize("argv", [["list"], ["list", "--json"], ["doctor"]])
def test_list_and_doctor_take_no_lock(folder, state, st, run, capsys, argv):
    # An unsync holds it for as long as Syncthing takes to let go.
    set_up_listing(folder, st)
    fd = os.open(state / "bigfiles.lock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        got = {}
        t = threading.Thread(target=lambda: got.setdefault("exit", run(*argv)), daemon=True)
        t.start(); t.join(3)
        assert got.get("exit") == 0
    finally:
        os.close(fd)


# --- unsync's arithmetic of lines ---------------------------------------------

def test_relist_drops_each_targets_line_and_those_below_it():
    lines = ["bigfiles/a.mov", "bigfiles/review", "bigfiles/review/x.mp4", "bigfiles/reviewer/y.mp4"]
    assert bf.relist(lines, ["bigfiles/review"], set(), {}) == (
        ["bigfiles/a.mov", "bigfiles/reviewer/y.mp4"], [])


def test_relist_unfollows_a_directory_above_and_lists_what_else_is_under_it():
    on_disk = {"bigfiles/review/b.mp4", "bigfiles/review/c.mp4", "bigfiles/other/z.mov"}
    tree = {"bigfiles/review/b.mp4": 5, "bigfiles/review/d.mp4": 5, "bigfiles/other/e.mov": 5}
    assert bf.relist(["bigfiles/other/z.mov", "bigfiles/review"], ["bigfiles/review/b.mp4"], on_disk, tree) == (
        ["bigfiles/other/z.mov", "bigfiles/review/c.mp4", "bigfiles/review/d.mp4"], ["bigfiles/review"])


def test_relist_of_nested_directories_lists_each_file_once():
    on_disk = {"bigfiles/r/a.mov", "bigfiles/r/s/b.mov", "bigfiles/r/s/t/gone.mov", "bigfiles/r/s/t/c.mov"}
    lines = ["bigfiles/r", "bigfiles/r/s", "bigfiles/keep.mov"]
    assert bf.relist(lines, ["bigfiles/r/s/t/gone.mov"], on_disk, {"bigfiles/r/d.mov": 5}) == (
        ["bigfiles/keep.mov", "bigfiles/r/a.mov", "bigfiles/r/d.mov", "bigfiles/r/s/b.mov", "bigfiles/r/s/t/c.mov"],
        ["bigfiles/r", "bigfiles/r/s"])


def test_relist_keeps_out_what_another_target_covers_and_what_a_line_already_covers():
    on_disk = {"bigfiles/r/a.mov", "bigfiles/r/b/x.mov", "bigfiles/r/c/y.mov"}
    lines = ["bigfiles/r", "bigfiles/r/c"]
    assert bf.relist(lines, ["bigfiles/r/a.mov", "bigfiles/r/b"], on_disk, {}) == (
        ["bigfiles/r/c"], ["bigfiles/r"])


def test_relist_refuses_a_file_no_line_can_name():
    with pytest.raises(bf.Unlistable) as e:
        bf.relist(["bigfiles/review"], ["bigfiles/review/b.mp4"], {"bigfiles/review/b.mp4"},
                  {"bigfiles/review/c.mp4 ": 5})
    assert (e.value.rel, e.value.directory) == ("bigfiles/review/c.mp4 ", "bigfiles/review")


def test_relist_changes_none_of_what_it_is_given():
    lines, gone, on_disk, tree = ["bigfiles/review"], ["bigfiles/review/b.mp4"], {"bigfiles/review/c.mp4"}, {}
    bf.relist(lines, gone, on_disk, tree)
    assert (lines, gone, on_disk, tree) == (["bigfiles/review"], ["bigfiles/review/b.mp4"],
                                            {"bigfiles/review/c.mp4"}, {})
