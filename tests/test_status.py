"""box/tvbox-status, run on the host against a fake tailscale and a fake
Syncthing API (curl), since what it says depends only on their answers."""
import json
import os
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
TVHOME = "GGGGGGG-GGGGGGG-GGGGGGG-GGGGGGG-GGGGGGG-GGGGGGG-GGGGGGG-GGGGGGG"

FAKE_CURL = """#!/bin/sh
# Answers Syncthing's REST API from $FAKE_API/<path with / and ? turned to _>.
for a; do url=$a; done
p=${url#*/rest/}; p=${p%%\\?*}
[ -f "$FAKE_API/$(printf %s "$p" | tr / _)" ] || exit 22
cat "$FAKE_API/$(printf %s "$p" | tr / _)"
"""
FAKE_TAILSCALE = """#!/bin/sh
[ -n "$FAKE_TS" ] || exit 1
printf '{"BackendState": "%s", "Self": {"Online": %s}}\\n' "$FAKE_TS" "${FAKE_ONLINE:-true}"
"""
FAKE_BIGFILES = """#!/bin/sh
# tvbox-bigfiles status: prints what the test set in $FAKE_BIG, or fails as it does when Syncthing is silent.
[ "$1" = status ] && [ -f "$FAKE_BIG" ] || exit 3
cat "$FAKE_BIG"
"""


@pytest.fixture
def status(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, text in [("curl", FAKE_CURL), ("tailscale", FAKE_TAILSCALE), ("tvbox-bigfiles", FAKE_BIGFILES)]:
        (bin_ / name).write_text(text)
        (bin_ / name).chmod(0o755)
    st = tmp_path / "syncthing"
    st.mkdir()
    (st / "config.xml").write_text("<configuration><gui><apikey>k</apikey></gui></configuration>\n")
    env_file = tmp_path / "tvhome.env"
    env_file.write_text(f"TVHOME_SYNCTHING_ID={TVHOME}\n")
    api = tmp_path / "api"
    api.mkdir()

    def run(ts="Running", connected=True, local=None, remote=None, online="true", args=(), big=None):
        (api / "system_connections").write_text(json.dumps(
            {"connections": {TVHOME: {"connected": connected}}}))
        if local is not None:
            (api / "db_status").write_text(json.dumps(local))
        if remote is not None:
            (api / "db_completion").write_text(json.dumps(remote))
        if big is not None:
            (tmp_path / "big").write_text(big)
        env = {**os.environ, "FAKE_BIG": str(tmp_path / "big"), "TV_EXTRA_PATH": "", "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_API": str(api),
               "FAKE_TS": ts or "", "FAKE_ONLINE": online,
               "TVBOX_ENV": str(env_file), "TVBOX_ST": str(st)}
        return subprocess.run(["sh", str(ROOT / "box" / "tvbox-status"), *args], env=env,
                              capture_output=True, text=True)
    return run


DONE_LOCAL = {"state": "idle", "globalFiles": 11, "needFiles": 0, "needDeletes": 0, "needBytes": 0}
DONE_REMOTE = {"completion": 100, "needItems": 0, "needDeletes": 0, "remoteState": "valid"}


def test_up_to_date_says_so_with_the_count(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE)
    assert r.returncode == 0
    assert r.stdout == "On TV's tailnet.\nUp to date with TVhome (11 files).\n"


def test_while_starting_says_to_wait(status):
    r = status(ts="Starting", connected=False)
    assert "has just started" in r.stdout and "minute" in r.stdout
    assert "tv join" not in r.stdout
    r = status(ts=None, connected=False)
    assert "has just started" in r.stdout


def test_needs_login_points_to_join(status):
    r = status(ts="NeedsLogin", connected=False)
    assert r.returncode == 1 and "tv join" in r.stdout


def test_getting_documents_counts_what_is_left(status):
    r = status(local={**DONE_LOCAL, "state": "syncing", "needFiles": 3, "needBytes": 2202010},
               remote=DONE_REMOTE)
    assert r.returncode == 0
    assert "Getting TV's documents from TVhome: 3 of 11 files to go (2.1 MB)." in r.stdout


def test_sending_changes_counts_what_is_left(status):
    r = status(local=DONE_LOCAL, remote={**DONE_REMOTE, "completion": 80, "needItems": 2})
    assert "Sending your changes to TVhome: 2 files to go." in r.stdout
    assert "Up to date" not in r.stdout


def test_connected_but_folder_not_shared_yet(status):
    r = status(local={**DONE_LOCAL, "globalFiles": 0}, remote={**DONE_REMOTE, "remoteState": "notSharing"})
    assert "Up to date" not in r.stdout
    assert "hasn't shared the TVhome Folder" in r.stdout


def test_not_connected_on_the_tailnet_mentions_stage_3(status):
    r = status(connected=False)
    assert r.returncode == 1
    assert "Not connected to TVhome's Syncthing" in r.stdout and "stage 3" in r.stdout


def test_before_tvhome_has_sent_its_list_it_doesnt_claim_up_to_date(status):
    # Found in the Linux run: a new machine said "Up to date with tvhome
    # (0 files)" before it had heard what tvhome has.
    r = status(local={**DONE_LOCAL, "globalFiles": 0}, remote=DONE_REMOTE)
    assert "Up to date" not in r.stdout
    assert "Waiting for TVhome's list of TV's documents" in r.stdout


def test_a_box_off_the_tailnet_doesnt_trust_a_stale_connection(status):
    # Found removing tvlinux: its box still said "On TV's tailnet. Up to date"
    # minutes later. Tailscale knew it was offline; Syncthing hadn't noticed.
    r = status(online="false", local=DONE_LOCAL, remote=DONE_REMOTE)
    assert r.returncode == 1
    assert "On TV's tailnet" not in r.stdout and "Up to date" not in r.stdout
    assert "removed" in r.stdout and "offline" in r.stdout


# --- --json, for the Mac app ------------------------------------------------

def sync(**kw):
    base = {"connected": True, "shared": True, "waiting_for_list": False, "files": 11,
            "need_files": 0, "need_bytes": 0, "sending": 0, "big": None, "swept": []}
    return {**base, **kw}


def test_json_up_to_date(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, args=["--json"])
    assert r.returncode == 0
    assert json.loads(r.stdout) == {"tailnet": "on", "sync": sync()}


def test_json_getting_documents(status):
    r = status(local={**DONE_LOCAL, "needFiles": 3, "needBytes": 2202010},
               remote={**DONE_REMOTE, "needItems": 2}, args=["--json"])
    assert json.loads(r.stdout) == {"tailnet": "on",
                                    "sync": sync(need_files=3, need_bytes=2202010, sending=2)}


def test_json_offline(status):
    r = status(online="false", local=DONE_LOCAL, remote=DONE_REMOTE, args=["--json"])
    assert r.returncode == 0
    out = json.loads(r.stdout)
    assert out["tailnet"] == "offline" and out["sync"]["connected"] is False


def test_json_waiting_for_list(status):
    r = status(local={**DONE_LOCAL, "globalFiles": 0}, remote=DONE_REMOTE, args=["--json"])
    assert json.loads(r.stdout)["sync"] == sync(files=0, waiting_for_list=True)


def test_json_not_connected_and_not_shared(status):
    r = status(ts="Starting", connected=False, args=["--json"])
    out = json.loads(r.stdout)
    assert out["tailnet"] == "connecting" and out["sync"]["connected"] is False
    r = status(local=DONE_LOCAL, remote={**DONE_REMOTE, "remoteState": "notSharing"}, args=["--json"])
    assert json.loads(r.stdout)["sync"]["shared"] is False
    r = status(ts="NeedsLogin", connected=False, args=["--json"])
    assert json.loads(r.stdout)["tailnet"] == "not-joined"


# --- big files ----------------------------------------------------------------

def big_json(**kw):
    return json.dumps({"shared": True, "total": 2000, "need_files": 0, "need_bytes": 0, "need_human": "0 B",
                       "sending": 0, "swept": [], **kw})


def test_documents_are_up_to_date_while_big_files_come(status):
    # The documents' lines are Syncthing's figures for the documents' folder, whatever the big files do.
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE,
               big=big_json(need_files=2, need_bytes=1_200_000_000, need_human="1.2 GB"))
    assert r.stdout == "On TV's tailnet.\nUp to date with TVhome (11 files).\nFetching 2 big files (1.2 GB to go).\n"


def test_one_big_file_is_singular(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE,
               big=big_json(need_files=1, need_bytes=800_000_000, need_human="800 MB", sending=1))
    assert r.stdout == ("On TV's tailnet.\nUp to date with TVhome (11 files).\n"
                        "Fetching 1 big file (800 MB to go).\nSending 1 big file to TVhome.\n")


def test_big_files_being_sent(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, big=big_json(sending=2))
    assert r.stdout == ("On TV's tailnet.\nUp to date with TVhome (11 files).\n"
                        "Sending 2 big files to TVhome.\n")


def test_documents_and_big_files_both_still_to_fetch(status):
    r = status(local={**DONE_LOCAL, "needFiles": 3, "needBytes": 2202010},
               remote={**DONE_REMOTE, "needItems": 3},
               big=big_json(need_files=2, need_bytes=1_200_000_000, need_human="1.2 GB", sending=1))
    assert r.stdout == (
        "On TV's tailnet.\n"
        "Getting TV's documents from TVhome: 3 of 11 files to go (2.1 MB).\n"
        "Sending your changes to TVhome: 3 files to go.\n"
        "Fetching 2 big files (1.2 GB to go).\nSending 1 big file to TVhome.\n")


def test_a_sweep_is_reported(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE,
               big=big_json(total=0, swept=[{"from": "doc/talks/x.mp4", "to": "bigfiles/doc/talks/x.mp4"}]))
    assert r.stdout == ("On TV's tailnet.\nUp to date with TVhome (11 files).\n"
                        "Moved doc/talks/x.mp4 into bigfiles/ and left a link in its place.\n")


def test_big_files_not_shared_yet(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE,
               big=big_json(shared=False, total=0))
    assert r.stdout == ("On TV's tailnet.\nUp to date with TVhome (11 files).\n"
                        "TVhome hasn't shared big files with this box yet.\n")


def test_without_tvbox_bigfiles_nothing_changes(status):
    # The fake exits 3 and prints nothing when no big answer is set.
    r = status(local={**DONE_LOCAL, "needFiles": 3, "needBytes": 2202010}, remote=DONE_REMOTE)
    assert r.stdout == "On TV's tailnet.\nGetting TV's documents from TVhome: 3 of 11 files to go (2.1 MB).\n"
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, big="")
    assert r.stdout == "On TV's tailnet.\nUp to date with TVhome (11 files).\n"
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, big='{"shared": true, "total": "x"}')
    assert r.stdout == "On TV's tailnet.\nUp to date with TVhome (11 files).\n"


def test_json_with_big_files(status):
    swept = [{"from": "doc/a.mp4", "to": "bigfiles/doc/a.mp4"}]
    r = status(local={**DONE_LOCAL, "needFiles": 3, "needBytes": 2202010},
               remote={**DONE_REMOTE, "needItems": 1}, args=["--json"],
               big=big_json(need_files=2, need_bytes=1_200_000_000, need_human="1.2 GB", sending=1, swept=swept))
    out = json.loads(r.stdout)
    assert r.returncode == 0
    assert out["sync"] == sync(need_files=3, need_bytes=2202010, sending=1, swept=swept,
                               big={"shared": True, "total": 2000, "need_files": 2,
                                    "need_bytes": 1_200_000_000, "sending": 1})


def test_json_with_big_files_not_shared(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, args=["--json"], big=big_json(shared=False, total=0))
    assert json.loads(r.stdout)["sync"]["big"] == {"shared": False, "total": 0, "need_files": 0,
                                                   "need_bytes": 0, "sending": 0}


def test_json_without_big_files(status):
    r = status(local=DONE_LOCAL, remote=DONE_REMOTE, args=["--json"])
    out = json.loads(r.stdout)["sync"]
    assert out["big"] is None and out["swept"] == []


def test_the_big_files_are_asked_for_with_a_time_limit(status, tmp_path):
    # A fake timeout records its first argument and runs the rest.
    fake = tmp_path / "bin" / "timeout"
    fake.write_text('#!/bin/sh\necho "$*" >> "$TIMEOUT_LOG"; shift; exec "$@"\n')
    fake.chmod(0o755)
    os.environ["TIMEOUT_LOG"] = str(tmp_path / "timeouts")
    try:
        r = status(local=DONE_LOCAL, remote=DONE_REMOTE, big=big_json())
    finally:
        del os.environ["TIMEOUT_LOG"]
    assert r.returncode == 0
    assert "10 tvbox-bigfiles status" in (tmp_path / "timeouts").read_text().splitlines()
