"""Tests for tv, the host-side command, against a fake container runtime.

tv runs with a PATH holding only the fake runtimes it's given and the
ordinary tools it needs, so what's installed on the test machine doesn't
leak in."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
STID = "MVOEDBP-QTCGNI7-Q6ZZW22-HCGLNE5-5EQZ4NS-5USUULU-D7EIS4I-J2Q3EQX"
# An invitation for the login sam, which tv join then uses.
INVITE = f"tvjoin:example-tailnet.ts.net:{STID}:sam:tskey-auth-x-y\n"
TV = ROOT / "tv"
FAKE = Path(__file__).resolve().parent / "fakeruntime"
# dash, Debian's sh and the strictest about POSIX, when this machine has it.
SH = shutil.which("dash") or "sh"
TOOLS = ["sh", "env", "python3", "id", "mkdir", "cat", "sed", "grep", "ls",
         "uname", "mv", "rm", "rmdir", "tr", "dirname", "head", "chmod", "basename", "awk", "df", "cut", "readlink", "od", "sleep", "pwd"]


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


def box_env(box):
    # TV_PORT_PAUSE=0: no half-second waits for a busy port.
    # TV_EXTRA_PATH empty: the runtimes installed on this machine stay out.
    return {"PATH": str(box.bin), "HOME": str(box.home), "TV_CONFIG": str(box.config),
            "FAKE_LOG": str(box.log), "SHELL": "/bin/zsh", "TV_PORT_PAUSE": "0",
            "TV_EXTRA_PATH": ""}


class Box:
    def __init__(self, tmp):
        self.tmp = tmp
        self.home = tmp / "home"
        self.home.mkdir()
        self.bin = tmp / "bin"
        self.bin.mkdir()
        for tool in TOOLS:
            real = shutil.which(tool)
            if real:
                (self.bin / tool).symlink_to(real)
        # Linux unless a test says otherwise, whatever this machine is.
        (self.bin / "uname").unlink(missing_ok=True)
        (self.bin / "uname").write_text('#!/bin/sh\necho "${FAKE_UNAME:-Linux}"\n')
        (self.bin / "uname").chmod(0o755)
        self.log = tmp / "log"
        self.log.touch()
        self.config = tmp / "config"

    def runtimes(self, *names):
        for n in names:
            (self.bin / n).symlink_to(FAKE)

    def configure(self, **kw):
        kw.setdefault("FOLDER", str(self.home / "terminalvalues"))
        kw.setdefault("IMAGE", "ghcr.io/terminal-values/tvbox@sha256:abc")
        kw.setdefault("LOGIN", "sam")
        kw.setdefault("NAME", "Sam Smith")
        kw.setdefault("EMAIL", "sam@example.org")
        kw.setdefault("TAILNET", "example-tailnet.ts.net")
        kw.setdefault("TVHOME_ID", STID)
        self.config.write_text("".join(f"{k}='{v}'\n" for k, v in kw.items()))

    def tv(self, *args, input="", **env):
        e = box_env(self)
        e.update(env)
        return subprocess.run([SH, str(TV), *args], input=input, capture_output=True,
                              text=True, env=e)

    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def call(self, verb):
        """The first logged call whose verb (first argument) is verb."""
        return next(c for c in self.calls() if len(c) > 1 and c[1] == verb)


def test_detects_runtime_in_order(box):
    box.runtimes("docker")
    box.configure()
    box.tv("start")
    assert box.calls()[0][0] == "docker"


def test_prefers_apples_container(box):
    box.runtimes("container", "docker")
    box.configure()
    box.tv("start")
    assert {c[0] for c in box.calls()} == {"container"}


def test_finds_a_runtime_off_the_path(box, tmp_path):
    # Apps (the Claude app, say) can run tv with a bare PATH, missing where
    # Apple's container, Docker and Homebrew install their commands.
    extra = tmp_path / "usr-local-bin"
    extra.mkdir()
    (extra / "container").symlink_to(FAKE)
    box.configure()
    r = box.tv("start", TV_EXTRA_PATH=f"/nonexistent:{extra}")
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.calls()[0][0] == "container"


def test_a_runtime_on_the_path_wins_over_one_off_it(box, tmp_path):
    # Otherwise a test's fake runtime loses to this machine's real one.
    extra = tmp_path / "opt-homebrew-bin"
    extra.mkdir()
    (extra / "container").write_text(f"#!/bin/sh\ntouch {tmp_path}/real-runtime-used\nexit 1\n")
    (extra / "container").chmod(0o755)
    box.runtimes("docker")
    box.configure()
    box.tv("start", TV_EXTRA_PATH=str(extra))
    assert box.calls()[0][0] == "docker"
    assert not (tmp_path / "real-runtime-used").exists()


def test_no_runtime_at_all(box):
    box.configure()
    r = box.tv("start")
    assert r.returncode == 4
    assert "container runtime" in r.stdout + r.stderr


@pytest.mark.parametrize("runtime,hint", [("container", "container system start"),
                                          ("docker", "Docker Desktop")])
def test_runtime_not_running(box, runtime, hint):
    box.runtimes(runtime)
    box.configure()
    r = box.tv("start", FAKE_DOWN="1")
    assert r.returncode == 4
    assert hint in r.stdout + r.stderr


def test_start_args_quote_spaces(box):
    box.runtimes("docker")
    folder = box.home / "Terminal Values"
    box.configure(FOLDER=str(folder))
    box.tv("start")
    run = box.call("run")
    assert f"{folder}:/home/tv/terminalvalues" in run
    assert "tv-state:/state" in run
    assert "127.0.0.1:8484:8484" in run
    assert "--name" in run and run[run.index("--name") + 1] == "tvbox"
    assert run[-1] == "ghcr.io/terminal-values/tvbox@sha256:abc"
    assert "TVHOME_HOST=tvhome.example-tailnet.ts.net" in run
    assert f"TVHOME_SYNCTHING_ID={STID}" in run
    assert "TV_NAME=Sam Smith" in run and "TV_EMAIL=sam@example.org" in run


@pytest.mark.parametrize("runtime", ["container", "docker", "podman"])
@pytest.mark.parametrize("command", ["start", "update"])
def test_only_apple_container_needs_a_larger_mtu(box, runtime, command):
    box.runtimes(runtime)
    box.configure()
    if command == "start":
        r = box.tv("start")
    else:
        # The Mac app replaces an existing box with its pinned image.
        r = box.tv("update", "--to", "sha256:pinned", "--revision", NEW, FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    run = box.call("run")
    if runtime == "container":
        assert "--network" in run
        assert run[run.index("--network") + 1] == "default,mtu=1500"
    else:
        assert "--network" not in run


def test_start_existing_box_starts_it(box):
    box.runtimes("docker")
    box.configure()
    box.tv("start", FAKE_STATE="stopped")
    assert box.call("start")[2] == "tvbox"
    assert not [c for c in box.calls() if c[1] == "run"]


def test_runs_as_host_user(box):
    box.runtimes("docker")
    box.configure()
    box.tv("start")
    run = box.call("run")
    assert f"TV_UID={os.getuid()}" in run and f"TV_GID={os.getgid()}" in run


def test_rootless_podman_is_root_inside(box):
    box.runtimes("podman")
    box.configure()
    box.tv("start")
    assert "TV_UID=0" in box.call("run")


def test_status_when_stopped(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("status", FAKE_STATE="stopped")
    assert r.returncode == 3
    assert "not running" in r.stdout and "not syncing" in r.stdout


def test_commands_need_a_running_box(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("push", FAKE_STATE="stopped")
    assert r.returncode == 3
    assert "tv start" in r.stdout + r.stderr


@pytest.mark.parametrize("args,inside", [
    (["catch-up"], ["tvbox-catch-up"]),
    (["push"], ["tvbox-push"]),
    (["phone", "--json"], ["tvbox-phone", "--json"]),
    (["git", "status", "--short"], ["git", "status", "--short"]),
    (["passage", "ls"], ["passage", "ls"]),
])
def test_commands_exec_in_box(box, args, inside):
    box.runtimes("docker")
    box.configure()
    box.tv(*args, FAKE_STATE="running")
    ex = [c for c in box.calls() if len(c) > 1 and c[1] == "exec"][-1]
    assert ex[-len(inside):] == inside
    assert ex[ex.index("-w") + 1] == "/home/tv/terminalvalues"
    assert ex[ex.index("-u") + 1] == f"{os.getuid()}:{os.getgid()}"
    assert "tvbox" in ex


def test_join_refuses_foreign_folder(box):
    box.runtimes("docker")
    folder = box.home / "stuff"
    folder.mkdir()
    (folder / "notes.txt").write_text("mine")
    r = box.tv("join", "--folder", str(folder), input=INVITE)
    assert r.returncode == 2
    assert "--adopt" in r.stdout + r.stderr
    assert not [c for c in box.calls() if c[1] == "run"]


def test_join_adopts_when_asked(box):
    box.runtimes("docker")
    folder = box.home / "stuff"
    folder.mkdir()
    (folder / "notes.txt").write_text("mine")
    r = box.tv("join", "--folder", str(folder), "--adopt",
               input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"{folder}:/home/tv/terminalvalues" in box.call("run")


def test_join_makes_a_missing_folder_and_writes_config(box):
    box.runtimes("docker")
    r = box.tv("join", input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.home / "terminalvalues").is_dir()
    text = box.config.read_text()
    assert "LOGIN='sam'" in text and f"FOLDER='{box.home / 'terminalvalues'}'" in text
    assert "TAILNET='example-tailnet.ts.net'" in text and f"TVHOME_ID='{STID}'" in text
    assert "tskey" not in text
    assert "TVHOME_HOST=tvhome.example-tailnet.ts.net" in box.call("run")
    ex = box.call("exec")
    assert ex[-2:] == ["tvbox-join", "sam"] and "-i" in ex


def test_export_key_refuses_a_terminal(box):
    box.runtimes("docker")
    box.configure()
    # Not a tty in tests, so it would export; check the guard is in the script.
    assert "[ -t 1 ]" in TV.read_text()


FAKECURL = Path(__file__).resolve().parent / "fakecurl"
OLD = "a" * 40
NEW = "b" * 40


def updatable(box, revision=OLD):
    box.runtimes("docker")
    (box.bin / "curl").symlink_to(FAKECURL)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:old", REVISION=revision)


def test_update_shows_and_asks_yes(box):
    updatable(box)
    r = box.tv("update", input="y\n", FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Make the box smaller" in r.stdout and "Fix tv status" in r.stdout
    assert "The commit this box is on" not in r.stdout
    text = box.config.read_text()
    assert "IMAGE='ghcr.io/terminal-values/tvbox@sha256:newdigest'" in text
    assert f"REVISION='{NEW}'" in text
    assert box.call("rm")[-1] == "tvbox"
    assert box.call("run")[-1] == "ghcr.io/terminal-values/tvbox@sha256:newdigest"


def test_update_no_leaves_everything(box):
    updatable(box)
    before = box.config.read_text()
    r = box.tv("update", input="n\n", FAKE_STATE="running")
    assert box.config.read_text() == before
    assert not [c for c in box.calls() if c[1] in ("rm", "run")]


def test_update_when_current(box):
    updatable(box, revision=NEW)
    r = box.tv("update", FAKE_STATE="running")
    assert r.returncode == 0
    assert "up to date" in r.stdout
    assert not [c for c in box.calls() if c[1] in ("rm", "run")]


@pytest.mark.parametrize("bad", ["tskey-auth-x-y\n", "tvjoin:example-tailnet.ts.net:tskey-auth-x\n", "\n"])
def test_join_wants_the_whole_invitation(box, bad):
    box.runtimes("docker")
    r = box.tv("join", input=bad)
    assert r.returncode == 2
    assert "invitation" in r.stdout + r.stderr
    assert not [c for c in box.calls() if c[1] == "run"]


def test_run_runs_any_command_in_the_box(box):
    box.runtimes("docker")
    box.configure()
    box.tv("run", "sh", "-c", "echo hi", FAKE_STATE="running")
    assert box.call("exec")[-3:] == ["sh", "-c", "echo hi"]


def test_join_takes_an_invitation_without_a_final_newline(box):
    """pbpaste | tv join gives no newline at the end."""
    box.runtimes("docker")
    r = box.tv("join", input=INVITE.rstrip("\n"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "TVHOME_HOST=tvhome.example-tailnet.ts.net" in box.call("run")


def test_join_asks_for_name_and_email_and_keeps_them(box):
    box.runtimes("docker")
    r = box.tv("join", "--name", "Sam Smith", "--email", "sam@example.org",
               input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    text = box.config.read_text()
    assert "NAME='Sam Smith'" in text and "EMAIL='sam@example.org'" in text


@pytest.mark.parametrize("setup,want", [
    ({"runtimes": [], "config": True, "env": {}}, "no-runtime"),
    ({"runtimes": ["container"], "config": True, "env": {"FAKE_DOWN": "1"}}, "runtime-stopped"),
    ({"runtimes": ["container"], "config": False, "env": {}}, "not-joined"),
    ({"runtimes": ["container"], "config": True, "env": {"FAKE_STATE": "absent"}}, "stopped"),
    ({"runtimes": ["container"], "config": True, "env": {"FAKE_STATE": "stopped"}}, "stopped"),
    ({"runtimes": ["container"], "config": True, "env": {"FAKE_STATE": "running"}}, "running"),
])
def test_check_says_where_things_stand(box, setup, want):
    """For the Mac app: one word, always exit 0."""
    box.runtimes(*setup["runtimes"])
    if setup["config"]:
        box.configure()
    r = box.tv("check", **setup["env"])
    assert r.returncode == 0
    assert r.stdout.strip() == want


@pytest.mark.parametrize("runtime,argv", [
    ("container", ["container", "system", "start", "--enable-kernel-install"]),
    ("podman", ["podman", "machine", "start"]),
])
def test_runtime_start(box, runtime, argv):
    box.runtimes(runtime)
    box.tv("runtime-start")
    assert argv in box.calls()


def clipboard(box, contents):
    """A fake pbpaste that gives each of contents in turn (the last one
    from then on), and a fake pbcopy that records what it's given."""
    clip = box.tmp / "clip"
    clip.write_text("\n".join(contents))
    count = box.tmp / "clipcount"
    count.write_text("0")
    (box.bin / "pbpaste").write_text(f"""#!/bin/sh
n=$(cat {count}); echo $((n + 1)) > {count}
total=$(wc -l < {clip}); total=$((total + 1))
[ $n -ge $total ] && n=$((total - 1))
sed -n "$((n + 1))p" {clip} | tr -d '\\n'
""")
    (box.bin / "pbcopy").write_text(f"#!/bin/sh\ncat > {box.tmp / 'copied'}; echo copied >> {box.tmp / 'pbcopy.log'}\n")
    for f in ("pbpaste", "pbcopy"):
        (box.bin / f).chmod(0o755)
    for tool in ("wc", "tr", "sleep"):
        if not (box.bin / tool).exists():
            (box.bin / tool).symlink_to(shutil.which(tool))


def test_join_waits_for_the_invitation_on_the_clipboard(box):
    box.runtimes("docker")
    clipboard(box, ["some other text", "tvjoin:not-a-whole-one", INVITE.strip()])
    r = box.tv("join", "--name", "Sam", "--email", "s@example.org",
               "--from-clipboard", TV_POLL="0")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "copy the invitation" in r.stdout
    assert "TVHOME_HOST=tvhome.example-tailnet.ts.net" in box.call("run")
    assert (box.tmp / "copied").read_text() == ""  # the clipboard is cleared after


def test_join_from_clipboard_never_prints_the_key(box):
    box.runtimes("docker")
    clipboard(box, [INVITE.strip()])
    r = box.tv("join", "--name", "Sam", "--email", "s@example.org",
               "--from-clipboard", TV_POLL="0")
    assert "tskey-auth-x-y" not in r.stdout + r.stderr


def test_join_checks_the_runtime_before_asking_anything(box):
    box.configure(FOLDER="", LOGIN="")
    r = box.tv("join")
    assert r.returncode == 4
    assert "container runtime" in r.stdout + r.stderr
    assert "login" not in r.stdout.lower() and "invitation" not in r.stdout.lower()


# --- found in the outsider test, 2026-10-28 ----------------------------------

def busy_ports(box, *ports):
    """A fake nc: something on this computer listens on these ports."""
    allowed = " ".join(str(p) for p in ports)
    (box.bin / "nc").write_text(f'#!/bin/sh\nfor a; do p=$a; done\nfor b in {allowed}; do [ "$p" = "$b" ] && exit 0; done\nexit 1\n')
    (box.bin / "nc").chmod(0o755)


def port_busy_at_first(box, checks):
    """A fake nc: 8484 is busy for the first `checks` checks, then free."""
    count = box.tmp / "nccount"
    count.write_text("0")
    (box.bin / "nc").write_text(f'#!/bin/sh\nn=$(cat {count}); echo $((n + 1)) > {count}\n'
                                f'[ "$n" -lt {checks} ]\n')
    (box.bin / "nc").chmod(0o755)
    return count


def test_a_port_freed_a_moment_late_lets_the_box_start(box):
    box.runtimes("docker")
    box.configure()
    count = port_busy_at_first(box, 3)
    r = box.tv("start")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "127.0.0.1:8484:8484" in box.call("run")
    assert count.read_text().strip() == "4"


def test_a_port_that_stays_taken_is_refused_after_waiting(box):
    box.runtimes("docker")
    box.configure()
    count = port_busy_at_first(box, 1000)
    r = box.tv("start")
    assert r.returncode != 0 and "taken" in r.stdout + r.stderr
    assert count.read_text().strip() == "10"
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]


def test_waiting_for_the_port_pauses_between_checks(box):
    box.runtimes("docker")
    box.configure()
    port_busy_at_first(box, 2)
    (box.bin / "sleep").unlink(missing_ok=True)
    (box.bin / "sleep").write_text(f'#!/bin/sh\necho "$1" >> {box.tmp / "slept"}\n')
    (box.bin / "sleep").chmod(0o755)
    box.tv("start", TV_PORT_PAUSE="0.25")
    assert (box.tmp / "slept").read_text().split() == ["0.25", "0.25"]


def test_join_refuses_a_taken_port(box):
    box.runtimes("docker")
    busy_ports(box, 8484)
    r = box.tv("join", input=INVITE)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "8484" in out and "taken" in out and "PORT=" in out
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]
    assert not box.config.exists()


def test_start_refuses_a_taken_port_and_keeps_the_box(box):
    box.runtimes("docker")
    box.configure(PORT="8484")
    busy_ports(box, 8484)
    r = box.tv("start", FAKE_STATE="stopped")
    assert r.returncode != 0 and "taken" in r.stdout + r.stderr
    assert not [c for c in box.calls() if len(c) > 1 and c[1] in ("rm", "run", "start")]
    assert "PORT='8484'" in box.config.read_text()


def test_a_hand_set_port_still_starts(box):
    box.runtimes("docker")
    box.configure(PORT="8485")
    r = box.tv("start")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "127.0.0.1:8485:8484" in box.call("run")


def test_doctor_warns_off_8484(box):
    updatable(box, revision=NEW)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:abc", REVISION=NEW, PORT="8485")
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)
    assert res["port"]["status"] == "warning"
    assert "8485" in res["port"]["message"] and "PORT='8484'" in res["port"]["message"]


def test_doctor_port_taken_while_stopped_is_a_problem(box):
    updatable(box, revision=NEW)
    busy_ports(box, 8484)
    res = doctor_json(box, FAKE_STATE="stopped")
    assert res["port"]["status"] == "problem" and "another" in res["port"]["message"]


def test_a_config_without_port_uses_8484(box):
    box.runtimes("docker")
    box.configure()
    box.tv("start")
    assert "127.0.0.1:8484:8484" in box.call("run")


def test_a_failed_join_writes_no_config_and_says_to_retry(box):
    box.runtimes("docker")
    r = box.tv("join", input=INVITE, FAKE_RUN_FAILS="1")
    assert r.returncode != 0
    assert not box.config.exists()
    assert "tv join again" in r.stdout + r.stderr


def test_join_takes_back_a_folder_only_syncthing_has_touched(box):
    box.runtimes("docker")
    folder = box.home / "terminalvalues"
    (folder / ".stfolder").mkdir(parents=True)
    (folder / ".stignore").write_text("x\n")
    r = box.tv("join", input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr


def big_files_folder_markers(folder):
    """A folder as a join leaves it: Syncthing's markers, and a bigfiles/ of only
    the big files' folder's own."""
    (folder / ".stfolder").mkdir(parents=True)
    (folder / ".stignore").write_text("x\n")
    (folder / "bigfiles" / ".stfolder").mkdir(parents=True)
    (folder / "bigfiles" / ".stversions").mkdir()
    (folder / "bigfiles" / ".stignore").write_text("x\n")
    (folder / "bigfiles" / ".stignore-bigfiles").write_text("")


@pytest.mark.parametrize("finder", [False, True])
def test_join_also_takes_back_a_folder_with_an_empty_bigfiles(box, finder):
    box.runtimes("docker")
    folder = box.home / "terminalvalues"
    big_files_folder_markers(folder)
    if finder:
        # The Finder makes one in any directory a Mac user opens.
        (folder / "bigfiles" / ".DS_Store").write_bytes(b"\0\0\0\1Bud1")
    r = box.tv("join", input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already has files in it" not in r.stdout + r.stderr


def test_join_wont_take_a_folder_whose_bigfiles_has_a_file(box):
    box.runtimes("docker")
    folder = box.home / "terminalvalues"
    big_files_folder_markers(folder)
    (folder / "bigfiles" / "a.mov").write_text("x")
    r = box.tv("join", input=INVITE)
    assert r.returncode == 2
    assert "already has files in it" in r.stderr


def test_pages_opens_a_page_by_its_path(box):
    # Once www/ has a front page, a member's own page isn't in a listing.
    box.runtimes("docker")
    box.configure(PORT="8485")
    (box.bin / "open").write_text(f'#!/bin/sh\necho "$@" > {box.tmp}/opened\n')
    (box.bin / "open").chmod(0o755)
    r = box.tv("pages", "hello-sam.html", FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.tmp / "opened").read_text().strip() == "http://127.0.0.1:8485/hello-sam.html"
    box.tv("pages", "/notes/a b.html", FAKE_STATE="running")
    assert (box.tmp / "opened").read_text().strip() == "http://127.0.0.1:8485/notes/a%20b.html"


def test_an_unknown_command_says_so_and_suggests(box):
    # `tv catchup` printed the whole help, with no word of what was wrong.
    r = box.tv("catchup")
    assert r.returncode == 2
    assert "tv catchup isn't a command" in r.stderr and "tv catch-up" in r.stderr
    assert "tv uninstall" not in r.stderr
    r = box.tv("frobnicate")
    assert "isn't a command" in r.stderr and "tv help" in r.stderr


def test_help_lines_up():
    import re
    text = subprocess.run([SH, str(TV), "help"], capture_output=True, text=True).stdout
    rows = [line for line in text.splitlines() if line.startswith("  tv ")]
    starts = set()
    for line in rows:
        m = re.match(r"  tv .*?\S {2,}(\S)", line)
        assert m, line
        starts.add(m.start(1))
    assert len(starts) == 1, starts


# --- where the folder goes, and moving it (2026-10-29) -----------------------

def fake_tool(box, name, script):
    (box.bin / name).write_text("#!/bin/sh\n" + script + "\n")
    (box.bin / name).chmod(0o755)


def test_join_on_a_mac_puts_the_folder_in_documents(box):
    box.runtimes("container")
    fake_tool(box, "defaults", "echo 0")
    r = box.tv("join", input=INVITE, FAKE_UNAME="Darwin")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.home / "Documents" / "terminalvalues").is_dir()
    assert f"FOLDER='{box.home}/Documents/terminalvalues'" in box.config.read_text()
    assert f"{box.home}/Documents/terminalvalues" in r.stdout
    assert f"Your TVhome Folder is {box.home}/Documents/terminalvalues.\n" in r.stdout


def test_join_keeps_out_of_documents_icloud_syncs(box):
    box.runtimes("container")
    fake_tool(box, "defaults", '[ "$3" = FXICloudDriveDocuments ] && echo 1')
    r = box.tv("join", input=INVITE, FAKE_UNAME="Darwin")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"FOLDER='{box.home}/terminalvalues'" in box.config.read_text()
    assert "iCloud" in r.stdout


def test_join_on_linux_uses_the_xdg_documents_dir(box):
    box.runtimes("podman")
    docs = box.home / "Dokumente"
    docs.mkdir()
    fake_tool(box, "xdg-user-dir", f'[ "$1" = DOCUMENTS ] && echo {docs}')
    r = box.tv("join", input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"FOLDER='{docs}/terminalvalues'" in box.config.read_text()


def test_join_on_linux_without_documents_uses_home(box):
    box.runtimes("podman")
    fake_tool(box, "xdg-user-dir", f"echo {box.home}")
    r = box.tv("join", input=INVITE)
    assert f"FOLDER='{box.home}/terminalvalues'" in box.config.read_text()


def test_move_takes_the_folder_and_remakes_the_box(box):
    box.runtimes("docker")
    old, new = box.home / "terminalvalues", box.home / "Documents" / "tv"
    (old / "doc").mkdir(parents=True)
    (old / "doc" / "a.md").write_text("hi")
    box.configure(FOLDER=str(old))
    r = box.tv("move", str(new), FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (new / "doc" / "a.md").read_text() == "hi" and not old.exists()
    assert f"FOLDER='{new}'" in box.config.read_text()
    verbs = [c[1] for c in box.calls() if len(c) > 1]
    assert verbs.index("stop") < verbs.index("rm") < verbs.index("run")
    assert f"{new}:/home/tv/terminalvalues" in box.call("run")


def test_move_into_an_empty_folder_and_leaves_a_stopped_box_stopped(box):
    box.runtimes("docker")
    old, new = box.home / "terminalvalues", box.home / "elsewhere"
    old.mkdir()
    (old / "x").write_text("x")
    new.mkdir()
    box.configure(FOLDER=str(old))
    r = box.tv("move", str(new), FAKE_STATE="stopped")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (new / "x").exists()
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]


@pytest.mark.parametrize("dest", ["full", "inside"])
def test_move_refuses_a_full_folder_or_one_inside_itself(box, dest):
    box.runtimes("docker")
    old = box.home / "terminalvalues"
    old.mkdir()
    (old / "x").write_text("x")
    target = old / "sub" if dest == "inside" else box.home / "full"
    if dest == "full":
        target.mkdir()
        (target / "y").write_text("y")
    box.configure(FOLDER=str(old))
    r = box.tv("move", str(target), FAKE_STATE="stopped")
    assert r.returncode == 2
    assert (old / "x").exists() and f"FOLDER='{old}'" in box.config.read_text()
    assert "isn't a command" not in r.stderr


def test_move_takes_a_relative_path(box, tmp_path):
    box.runtimes("docker")
    old = box.home / "terminalvalues"
    old.mkdir()
    box.configure(FOLDER=str(old))
    e = {"PATH": str(box.bin), "HOME": str(box.home), "TV_CONFIG": str(box.config), "TV_EXTRA_PATH": "",
         "FAKE_LOG": str(box.log), "FAKE_STATE": "stopped"}
    r = subprocess.run([SH, str(TV), "move", "Documents/tv"], cwd=box.home, env=e,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"FOLDER='{box.home}/Documents/tv'" in box.config.read_text()


@pytest.mark.parametrize("unbuilt,digest,revision", [
    ("", "newdigest", NEW), ("1", "olderdigest", "d" * 40)])
def test_join_pins_the_newest_published_box(box, unbuilt, digest, revision):
    # Found in the Linux run: joining while the newest commit's image was
    # still building left the box unpinned, with no version recorded.
    box.runtimes("podman")
    (box.bin / "curl").symlink_to(FAKECURL)
    r = box.tv("join", input=INVITE, FAKE_UNBUILT=unbuilt)
    assert r.returncode == 0, r.stdout + r.stderr
    text = box.config.read_text()
    assert f"IMAGE='ghcr.io/terminal-values/tvbox@sha256:{digest}'" in text
    assert f"REVISION='{revision}'" in text


def test_joining_again_keeps_the_folder_it_has(box):
    # The final review: a second tv join (a new invitation, say) on a computer
    # whose folder is elsewhere made an empty one in Documents and mounted it.
    box.runtimes("podman")
    elsewhere = box.home / "Private" / "terminalvalues"
    (elsewhere / "doc").mkdir(parents=True)
    (elsewhere / "doc" / "a.md").write_text("hi")
    # No .git yet: a member who hasn't caught up. It's still TV's folder.
    (box.home / "Documents").mkdir()
    box.configure(FOLDER=str(elsewhere))
    r = box.tv("join", input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"FOLDER='{elsewhere}'" in box.config.read_text()
    assert f"{elsewhere}:/home/tv/terminalvalues" in box.call("run")
    assert not (box.home / "Documents" / "terminalvalues").exists()


# --- from the final review, 2026-10-29 --------------------------------------

@pytest.mark.parametrize("bad", [
    f"tvjoin:tail;net.ts.net:{STID}:sam:tskey-auth-x-y",
    f"tvjoin:$(id).ts.net:{STID}:sam:tskey-auth-x-y",
    "tvjoin:example-tailnet.ts.net:NOT-A-DEVICE-ID:sam:tskey-auth-x-y",
    f"tvjoin:example-tailnet.ts.net:{STID}:sam:tskey-auth-x y",
    f"tvjoin:example-tailnet.ts.net:{STID}:tskey-auth-x-y",  # older, without the login
    f"tvjoin:example-tailnet.ts.net:{STID}:Sam Smith:tskey-auth-x-y",
    f"tvjoin:example-tailnet.ts.net:{STID}:$(id):tskey-auth-x-y",
    f"tvjoin:example-tailnet.ts.net:{STID}:sam:extra:tskey-auth-x-y",
])
def test_join_refuses_an_invitation_that_isnt_well_formed(box, bad):
    # Its parts end up in a file the box sources as shell.
    box.runtimes("docker")
    r = box.tv("join", input=bad + "\n")
    assert r.returncode == 2
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]


def test_uninstall_with_the_runtime_stopped_removes_nothing(box):
    box.runtimes("docker")
    box.configure()
    (box.home / ".local/bin").mkdir(parents=True)
    (box.home / ".local/bin/tv").write_text("tv")
    r = box.tv("uninstall", FAKE_DOWN="1")
    assert r.returncode != 0
    assert "Removed" not in r.stdout
    assert box.config.exists() and (box.home / ".local/bin/tv").exists()


def test_uninstall_edits_a_symlinked_startup_file_in_place(box, tmp_path):
    # Stow and friends keep dotfiles as symlinks; mv over one replaced it.
    box.runtimes("docker")
    box.configure()
    real = tmp_path / "dotfiles-zshrc"
    real.write_text('alias x=y\nexport PATH="$HOME/.local/bin:$PATH"  # added by the tvbox installer\n')
    (box.home / ".zshrc").symlink_to(real)
    r = box.tv("uninstall", "--yes-keep-state")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.home / ".zshrc").is_symlink()
    assert real.read_text() == "alias x=y\n"


def test_export_key_to_a_file_only_you_can_read(box):
    box.runtimes("docker")
    box.configure()
    target = box.home / "tv-age-key.txt"
    r = box.tv("export-key", str(target), FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    assert target.exists() and oct(target.stat().st_mode & 0o777) == "0o600"
    assert box.call("exec")[-2:] == ["cat", "/state/home/.passage/identities"]


def test_join_from_clipboard_without_a_terminal_gives_up(box):
    # The Mac app has no Ctrl-C: if nothing's been copied, say so, don't hang.
    box.runtimes("docker")
    clipboard(box, ["something else"])
    r = box.tv("join", "--name", "Sam", "--email", "s@example.org",
               "--from-clipboard", TV_POLL="0")
    assert r.returncode == 2
    assert "copy" in (r.stdout + r.stderr).lower()
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]


# --- status --json, for the Mac app -----------------------------------------

def test_status_json_when_stopped(box):
    box.runtimes("docker")
    box.configure(PORT="8485")
    r = box.tv("status", "--json", FAKE_STATE="stopped")
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout)
    assert out["box"] == "stopped" and out["tailnet"] is None and out["sync"] is None
    assert out["folder"] == str(box.home / "terminalvalues") and out["port"] == 8485
    assert out["login"] == "sam" and out["name"] == "Sam Smith"
    assert out["runtime"] == "docker" and out["runtime_running"] is True


def test_status_json_quotes_odd_folder_names(box):
    box.runtimes("docker")
    odd = str(box.home / 'my "TV" folder\\here')
    box.configure(FOLDER=odd)
    r = box.tv("status", "--json", FAKE_STATE="absent")
    assert json.loads(r.stdout)["folder"] == odd


def test_status_json_with_runtime_down(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("status", "--json", FAKE_DOWN="1")
    assert r.returncode == 0, r.stdout + r.stderr
    out = json.loads(r.stdout)
    assert out["runtime_running"] is False and out["box"] == "absent"


def test_status_json_with_no_runtime(box):
    box.configure()
    out = json.loads(box.tv("status", "--json").stdout)
    assert out["runtime"] == "none" and out["runtime_running"] is False


def test_status_json_splices_the_box_half(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("status", "--json", FAKE_STATE="running",
               FAKE_EXEC_OUT='{"tailnet": "on", "sync": {"connected": true}}')
    out = json.loads(r.stdout)
    assert out["box"] == "running" and out["tailnet"] == "on" and out["sync"] == {"connected": True}
    assert box.call("exec")[-2:] == ["tvbox-status", "--json"]


# --- stats --json, for the Mac app ------------------------------------------

DU = "1000\t/state\n2000\t/home/tv/terminalvalues"


@pytest.mark.parametrize("runtime,memory", [
    ("container", 408944640), ("docker", 408944640), ("podman", 408900000)])
def test_stats_json(box, runtime, memory):
    box.runtimes(runtime)
    box.configure()
    r = box.tv("stats", "--json", FAKE_STATE="running", FAKE_EXEC_OUT=DU, TV_STATS_INTERVAL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert json.loads(r.stdout) == {"cpu_percent": 3.0, "memory_bytes": memory,
                                    "disk_bytes": 3000 * 1024}


def test_stats_without_disk_skips_du(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("stats", "--json", "--no-disk", FAKE_STATE="running")
    assert json.loads(r.stdout)["disk_bytes"] is None
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "exec"]


def test_stats_needs_a_running_box(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("stats", "--json", FAKE_STATE="stopped")
    assert r.returncode == 3


def test_stats_in_words_with_and_without_disk(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("stats", "--no-disk", FAKE_STATE="running")
    assert r.returncode == 0, r.stderr
    assert r.stdout == "CPU 3.00% · memory 390 MB\n"
    r = box.tv("stats", FAKE_STATE="running", FAKE_EXEC_OUT=DU)
    assert r.stdout == "CPU 3.00% · memory 390 MB · disk 2 MB\n"


def test_changes_and_a_pinned_catch_up_run_in_the_box(box):
    box.runtimes("docker")
    box.configure()
    box.tv("changes", "--diff", FAKE_STATE="running")
    assert box.call("exec")[-3:] == ["tvbox-catch-up", "--changes", "--diff"]
    box.log.write_text("")
    box.tv("catch-up", "--yes", "--to", "abc", "--secrets-to", "def", FAKE_STATE="running")
    assert box.call("exec")[-6:] == ["tvbox-catch-up", "--yes", "--to", "abc", "--secrets-to", "def"]


# --- identity and update, for the Mac app -----------------------------------

def test_identity_json(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("identity", "--json", FAKE_STATE="running",
               FAKE_EXEC_OUT=f'{{"syncthing": "{STID}", "age": "age1abc"}}')
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"login": "sam", "syncthing": STID, "age": "age1abc"}
    assert box.call("exec")[-1] == "tvbox-identity"


def test_update_check_json_lists_commits(box):
    updatable(box)
    r = box.tv("update", "--check", "--json", FAKE_STATE="running")
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"current": OLD, "latest": NEW, "available": True,
                                    "commits": ["Make the box smaller", "Fix tv status"]}
    assert not [c for c in box.calls() if c[1] in ("rm", "run")]


def test_update_check_json_when_current(box):
    updatable(box, revision=NEW)
    out = json.loads(box.tv("update", "--check", "--json", FAKE_STATE="running").stdout)
    assert out["available"] is False and out["commits"] == []


def test_update_yes_doesnt_ask(box):
    updatable(box)
    r = box.tv("update", "--yes", FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Update to it?" not in r.stdout
    assert f"REVISION='{NEW}'" in box.config.read_text()


def test_update_to_moves_to_that_image_without_github(box):
    updatable(box)
    (box.bin / "curl").unlink()  # any GitHub lookup would fail
    r = box.tv("update", "--to", "sha256:pinned", "--revision", "c" * 40, FAKE_STATE="running")
    assert r.returncode == 0, r.stdout + r.stderr
    text = box.config.read_text()
    assert "IMAGE='ghcr.io/terminal-values/tvbox@sha256:pinned'" in text and f"REVISION='{'c' * 40}'" in text
    assert box.call("run")[-1] == "ghcr.io/terminal-values/tvbox@sha256:pinned"


def apps_tv(box, tmp_path):
    """~/.local/bin/tv as the Mac app makes it: a link to the tv inside it."""
    app_tv = tmp_path / "Terminal Values.app/Contents/Resources/tv"
    app_tv.parent.mkdir(parents=True)
    shutil.copy(TV, app_tv)
    link = box.home / ".local/bin/tv"
    link.parent.mkdir(parents=True)
    link.symlink_to(app_tv)
    (box.bin / "open").write_text(f'#!/bin/sh\necho "$@" > {box.tmp}/opened\n')
    (box.bin / "open").chmod(0o755)
    env = {"PATH": str(box.bin), "HOME": str(box.home), "TV_CONFIG": str(box.config), "TV_EXTRA_PATH": "",
           "FAKE_LOG": str(box.log), "FAKE_STATE": "running"}
    return link, app_tv, env


def test_update_with_the_apps_tv_hands_over_to_the_app(box, tmp_path):
    # With the app installed, updates come with the app's own (Danny's call,
    # 2026-10-31): a terminal update would move the box ahead of the app, and
    # the app would move it back at its next start.
    updatable(box)
    link, app_tv, env = apps_tv(box, tmp_path)
    r = subprocess.run([SH, str(link), "update", "--yes"], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    # The app checks for updates at once, as if from Check for Updates….
    assert "Terminal Values" in r.stdout and "checking" in r.stdout
    assert (box.tmp / "opened").read_text().strip() == "tvhome://update"
    assert not [c for c in box.calls() if len(c) > 1 and c[1] in ("rm", "run", "stop", "pull")]
    assert link.is_symlink() and app_tv.read_text() == TV.read_text()


def test_the_apps_own_update_options_still_work(box, tmp_path):
    updatable(box)
    link, app_tv, env = apps_tv(box, tmp_path)
    r = subprocess.run([SH, str(link), "update", "--to", "sha256:pinned", "--revision", "c" * 40],
                       env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert box.call("run")[-1] == "ghcr.io/terminal-values/tvbox@sha256:pinned"
    r = subprocess.run([SH, str(link), "update", "--check", "--json"], env=env, capture_output=True, text=True)
    assert json.loads(r.stdout)["latest"] == NEW

# --- doctor -----------------------------------------------------------------

BOX_DOCTOR = json.dumps({"results": [
    {"id": i, "status": "ok", "message": f"{i} is fine", "fix": None}
    for i in ["tailnet", "route", "tvhome-ssh", "tvhome-pages", "tvhome-sync", "sync-errors",
              "folder", "stignore", "bigfiles", "age-key", "recipient", "disk-box"]]})
ALL_IDS = ["runtime", "box", "image", "tailnet", "route", "tvhome-ssh", "tvhome-pages",
           "tvhome-sync", "sync-errors", "folder", "stignore", "bigfiles", "age-key", "recipient",
           "disk-box", "disk-mac", "port", "links", "newer-box"]


def doctor_json(box, **env):
    r = box.tv("doctor", "--json", **env)
    assert r.returncode == 0, r.stdout + r.stderr
    return {x["id"]: x for x in json.loads(r.stdout)["results"]}


def test_doctor_all_ok(box):
    updatable(box, revision=NEW)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:abc", REVISION=NEW)
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)
    assert list(res) == ALL_IDS
    assert [i for i, x in res.items() if x["status"] != "ok"] == []


@pytest.mark.parametrize("fake,status,words", [
    ("ok", "ok", "TVhome links open on this computer."),
    ("down", "warning", "TVhome links don't answer through the box (got 000)."),
    ("refused", "warning", "TVhome links don't answer through the box (got 403).")])
def test_doctor_checks_links(box, fake, status, words):
    # Through folder.localhost, which browsers keep on this computer whatever
    # DNS says, so there's no DNS or router to blame any more.
    updatable(box, revision=NEW)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:abc", REVISION=NEW)
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR, FAKE_LINKS=fake)
    assert (res["links"]["status"], res["links"]["message"]) == (status, words)
    curl = [c for c in box.calls() if c[0] == "curl" and "http://folder.localhost:8484/folder/" in c]
    assert curl and "--resolve" in curl[0] and "folder.localhost:8484:127.0.0.1" in curl[0]
    assert "--noproxy" in curl[0]


def test_doctor_links_check_ignores_a_proxy(box):
    updatable(box, revision=NEW)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:abc", REVISION=NEW)
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR,
                      http_proxy="http://proxy.example:3128")
    assert res["links"]["status"] == "ok", res["links"]["message"]


def test_doctor_skips_links_when_stopped_or_off_8484(box):
    updatable(box, revision=NEW)
    assert "Not checked" in doctor_json(box, FAKE_STATE="stopped")["links"]["message"]
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:old", REVISION=NEW, PORT="8485")
    assert "Not checked" in doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)["links"]["message"]


def test_doctor_runtime_down_suggests_start_runtime(box):
    updatable(box, revision=NEW)
    res = doctor_json(box, FAKE_DOWN="1")
    assert res["runtime"]["status"] == "problem" and res["runtime"]["fix"] == "start-runtime"
    assert res["tailnet"]["status"] == "warning" and "isn't running" in res["tailnet"]["message"]


def test_doctor_box_stopped_skips_box_checks(box):
    updatable(box, revision=NEW)
    res = doctor_json(box, FAKE_STATE="stopped")
    assert res["box"]["fix"] == "start-box"
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "exec"]
    assert list(res) == ALL_IDS


def test_doctor_newer_box_suggests_update(box):
    updatable(box)
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)
    assert res["newer-box"]["status"] == "warning" and res["newer-box"]["fix"] == "update"


def test_doctor_in_words(box):
    updatable(box, revision=NEW)
    r = box.tv("doctor", FAKE_DOWN="1")
    assert "problem" in r.stdout and "tv runtime-start" in r.stdout


def test_doctor_in_words_has_every_check(box):
    updatable(box, revision=NEW)
    r = box.tv("doctor", FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)
    assert [line.split()[1] for line in r.stdout.splitlines()] == ALL_IDS


def test_doctor_on_an_older_box_says_why_it_didnt_check(box):
    # A running box from before tvbox-doctor: not "the box isn't running".
    updatable(box, revision=NEW)
    res = doctor_json(box, FAKE_STATE="running")  # the fake exec prints nothing
    assert "isn't running" not in res["tailnet"]["message"]
    assert "tv update" in res["tailnet"]["message"]


def test_status_json_from_an_older_box_is_still_json(box):
    # A box from before tvbox-status --json prints its sentences instead;
    # found when the Mac app first ran against Danny's box.
    box.runtimes("docker")
    box.configure()
    r = box.tv("status", "--json", FAKE_STATE="running",
               FAKE_EXEC_OUT="On TV's tailnet.\nUp to date with tvhome (12 files).")
    out = json.loads(r.stdout)
    assert out["box"] == "running" and out["tailnet"] is None and out["sync"] is None


def test_status_json_says_which_box_this_is(box):
    box.runtimes("docker")
    box.configure(REVISION="c" * 40)
    out = json.loads(box.tv("status", "--json", FAKE_STATE="stopped").stdout)
    assert out["revision"] == "c" * 40


# --- the release's pinned box (the final review) -----------------------------

def test_join_can_be_given_its_image(box):
    # The Mac app joins with the box its release was built with, not main's.
    box.runtimes("container")
    (box.bin / "curl").symlink_to(FAKECURL)
    r = box.tv("join", "--image", "sha256:pinned", "--revision", "c" * 40, input=INVITE)
    assert r.returncode == 0, r.stdout + r.stderr
    text = box.config.read_text()
    assert "IMAGE='ghcr.io/terminal-values/tvbox@sha256:pinned'" in text and f"REVISION='{'c' * 40}'" in text


def test_a_box_move_pulls_first_and_leaves_the_old_box_if_it_cant(box):
    # Offline after an app update: the old box must survive.
    updatable(box)
    before = box.config.read_text()
    r = box.tv("update", "--to", "sha256:pinned", "--revision", "c" * 40, FAKE_STATE="running", FAKE_PULL_FAILS="1")
    assert r.returncode != 0
    assert box.config.read_text() == before
    assert not [c for c in box.calls() if len(c) > 1 and c[1] in ("rm", "stop", "run")]


def test_a_box_move_pulls_before_removing(box):
    updatable(box)
    box.tv("update", "--to", "sha256:pinned", "--revision", "c" * 40, FAKE_STATE="running")
    verbs = [c[1] for c in box.calls() if len(c) > 1]
    assert verbs.index("pull") < verbs.index("rm")


def test_doctor_compares_with_the_apps_pin(box):
    updatable(box)  # main is newer than this box, but the app pins this box
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR, TV_PINNED_REVISION=OLD)
    assert res["newer-box"]["status"] == "ok"
    res = doctor_json(box, FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR, TV_PINNED_REVISION="d" * 40)
    assert res["newer-box"]["status"] == "warning" and res["newer-box"]["fix"] == "update"


def test_doctor_in_words_reads_the_boxs_compact_json(box):
    # Found on Danny's box: tvbox-doctor writes jq -c's compact JSON, and the
    # words form dropped every one of the box's checks.
    updatable(box, revision=NEW)
    compact = json.dumps(json.loads(BOX_DOCTOR), separators=(",", ":"))
    r = box.tv("doctor", FAKE_STATE="running", FAKE_EXEC_OUT=compact)
    assert [line.split()[1] for line in r.stdout.splitlines()] == ALL_IDS


# --- the login in the invitation ---------------------------------------------

def test_join_takes_the_login_from_the_invitation(box):
    box.runtimes("docker")
    r = box.tv("join", input=INVITE.replace(":sam:", ":liz:"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "LOGIN='liz'" in box.config.read_text()
    assert box.call("exec")[-2:] == ["tvbox-join", "liz"]


def test_join_no_longer_takes_a_login(box):
    box.runtimes("docker")
    r = box.tv("join", "--login", "sam", input=INVITE)
    assert r.returncode == 2
    assert not [c for c in box.calls() if len(c) > 1 and c[1] == "run"]


# --- tv link ------------------------------------------------------------------

CASES = json.loads((ROOT / "tests" / "link_cases.json").read_text())["cases"]


def linkable(box):
    box.runtimes("docker")
    box.configure()
    folder = box.home / "terminalvalues"
    for c in CASES:
        p = folder / c["path"]
        if c.get("dir"):
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
    return folder


@pytest.mark.parametrize("case", CASES, ids=lambda c: c["path"] or "(folder)")
def test_link_cases(box, case):
    folder = linkable(box)
    r = box.tv("link", str(folder / case["path"]))
    if "link" in case:
        assert r.returncode == 0, r.stderr
        assert r.stdout == case["link"] + "\n"
    else:
        assert r.returncode == 2 and r.stdout == ""
        assert {"git": "travels by git", "hidden": "is hidden"}[case["refused"]] in r.stderr


def test_link_takes_relative_paths_with_dot_dot(box):
    folder = linkable(box)
    r = subprocess.run([SH, str(TV), "link", "../doc/minutes/2026-10.md"], cwd=folder / "users",
                       capture_output=True, text=True, env=box_env(box))
    assert r.stdout.endswith("#doc/minutes/2026-10.md\n")


def test_link_through_a_symlinked_folder(box):
    folder = linkable(box)
    (box.home / "tvlink").symlink_to(folder)
    r = box.tv("link", str(box.home / "tvlink" / "doc" / "minutes" / "2026-10.md"))
    assert r.returncode == 0 and r.stdout.endswith("#doc/minutes/2026-10.md\n")


@pytest.mark.parametrize("where", ["terminalvalues2/doc/a.txt", "elsewhere.txt"])
def test_link_refuses_outside_the_folder(box, where):
    linkable(box)
    p = box.home / where
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")
    r = box.tv("link", str(p))
    assert r.returncode == 2 and "isn't in the TVhome Folder" in r.stderr


def test_link_refuses_a_missing_file(box):
    folder = linkable(box)
    r = box.tv("link", str(folder / "doc" / "nope.txt"))
    assert r.returncode == 2 and "There's no" in r.stderr


def test_link_on_a_mac_copies_it(box):
    folder = linkable(box)
    fake_tool(box, "pbcopy", f'#!/bin/sh\ncat > {box.tmp}/clip\n')
    r = box.tv("link", str(folder / "ledger"), FAKE_UNAME="Darwin")
    assert (box.tmp / "clip").read_text() == "https://home.terminalvalues.org/#ledger/"
    assert "clipboard" in r.stderr and r.stdout.strip().endswith("#ledger/")


def test_link_needs_no_box(box):
    folder = linkable(box)
    assert box.tv("link", str(folder / "ledger"), FAKE_DOWN="1").returncode == 0


def test_link_takes_a_name_starting_with_a_dash(box):
    folder = linkable(box)
    (folder / "doc" / "-dash.txt").write_text("x")
    for args in (["-dash.txt"], ["--", "-dash.txt"]):
        r = subprocess.run([SH, str(TV), "link", *args], cwd=folder / "doc",
                           capture_output=True, text=True, env=box_env(box))
        assert r.returncode == 0, r.stderr
        assert r.stdout.endswith("#doc/-dash.txt\n")


def test_link_with_only_a_double_dash_is_a_usage_error(box):
    linkable(box)
    fake_tool(box, "pbcopy", f'#!/bin/sh\ncat > {box.tmp}/clip\n')
    r = box.tv("link", "--", FAKE_UNAME="Darwin")
    assert r.returncode == 2 and "Usage" in r.stderr and r.stdout == ""
    assert not (box.tmp / "clip").exists()


def test_the_link_port_is_not_the_boxs_inner_port(box, tmp_path):
    """Links and the port published on this computer don't follow the box's inner port."""
    other = tmp_path / "tv-inner-9000"
    other.write_text(TV.read_text().replace("\nINNER_PORT=8484", "\nINNER_PORT=9000", 1))
    assert other.read_text() != TV.read_text()
    folder = linkable(box)
    (box.bin / "curl").symlink_to(FAKECURL)
    box.configure(IMAGE="ghcr.io/terminal-values/tvbox@sha256:abc", REVISION=NEW)

    def tv(*args, **env):
        return subprocess.run([SH, str(other), *args], capture_output=True, text=True,
                              env={**box_env(box), **env})
    r = tv("link", str(folder / "ledger"))
    assert r.stdout == "https://home.terminalvalues.org/#ledger/\n", r.stderr
    tv("start")
    assert "127.0.0.1:8484:9000" in box.call("run")
    r = tv("doctor", "--json", FAKE_STATE="running", FAKE_EXEC_OUT=BOX_DOCTOR)
    res = {x["id"]: x for x in json.loads(r.stdout)["results"]}
    assert res["port"]["status"] == "ok" and res["links"]["status"] == "ok", res


# --- decoding links ---------------------------------------------------------

LINKS = json.loads((ROOT / "tests" / "link_cases.json").read_text())


@pytest.mark.parametrize("case", [c for c in CASES if "link" in c], ids=lambda c: c["path"] or "(folder)")
def test_every_link_decodes_back(box, case):
    box.configure()
    r = box.tv("decode-link", case["link"])
    assert (r.returncode, r.stdout) == (0, f'{case["path"]}\t{"1" if case["dir"] else ""}\n')


@pytest.mark.parametrize("case", LINKS["decodes"], ids=lambda c: c["link"])
def test_other_forms_decode(box, case):
    box.configure()
    r = box.tv("decode-link", case["link"])
    assert (r.returncode, r.stdout) == (0, f'{case["path"]}\t{"1" if case["dir"] else ""}\n')


@pytest.mark.parametrize("case", LINKS["refused_links"], ids=lambda c: c["link"])
def test_bad_links_are_refused(box, case):
    box.configure()
    r = box.tv("decode-link", case["link"])
    assert (r.returncode, r.stdout, r.stderr) == (2, "", case["refused"] + "\n")


# --- tv link on a case-insensitive disk (a Mac's, usually) ---------------------

# dash's pwd -P gives the case on disk; bash's (a Mac's /bin/sh) keeps the case
# typed. tv must give the disk's case under both, since TVhome's disk isn't
# case-insensitive.
SHELLS = list(dict.fromkeys(s for s in (SH, shutil.which("bash")) if s))


def case_insensitive(path):
    probe = path / "CaseProbe"
    probe.mkdir()
    try:
        return (path / "caseprobe").exists()
    finally:
        probe.rmdir()


@pytest.fixture
def mixed_case(box, tmp_path):
    if not case_insensitive(tmp_path):
        pytest.skip("needs a case-insensitive filesystem")
    folder = linkable(box)
    (folder / "doc" / "Board").mkdir()
    (folder / "doc" / "Board" / "Oct.md").write_text("x")
    (folder / "ledger" / "journal.dat").write_text("x")
    return folder


def link_in(box, shell, cwd, *args, **env):
    return subprocess.run([shell, str(TV), "link", *args], cwd=cwd, capture_output=True,
                          text=True, env={**box_env(box), **env})


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("typed,want", [
    ("doc/board/oct.md", "doc/Board/Oct.md"),
    ("DOC/BOARD/OCT.MD", "doc/Board/Oct.md"),
    ("doc/Board/oct.md", "doc/Board/Oct.md"),
    ("LEDGER/journal.dat", "ledger/journal.dat"),
    ("doc/board", "doc/Board/"),
    ("Ledger", "ledger/")])
def test_link_uses_the_case_on_disk(box, mixed_case, shell, typed, want):
    r = link_in(box, shell, mixed_case, typed)
    assert r.returncode == 0, r.stderr
    assert r.stdout == "https://home.terminalvalues.org/#" + want + "\n"


@pytest.mark.parametrize("shell", SHELLS)
def test_link_from_a_cwd_typed_in_another_case(box, mixed_case, shell):
    cwd = str(mixed_case).replace("terminalvalues", "TerminalValues")
    r = link_in(box, shell, cwd, "doc/board/oct.md")
    assert r.stdout.endswith("#doc/Board/Oct.md\n"), r.stderr


@pytest.mark.parametrize("shell", SHELLS)
def test_link_with_the_folder_configured_in_another_case(box, mixed_case, shell):
    box.configure(FOLDER=str(mixed_case).replace("terminalvalues", "TERMINALVALUES"))
    r = link_in(box, shell, mixed_case, str(mixed_case / "doc" / "board" / "oct.md"))
    assert r.returncode == 0, r.stderr
    assert r.stdout.endswith("#doc/Board/Oct.md\n")


def ls_colours(tmp):
    """Does this ls colour its output when CLICOLOR_FORCE is set (a Mac's does)?"""
    f = tmp / "colour-probe"
    f.write_text("x")
    f.chmod(0o755)
    out = subprocess.run(["ls", "-1", str(tmp)], capture_output=True, text=True,
                         env={"PATH": os.environ["PATH"], "CLICOLOR": "1", "CLICOLOR_FORCE": "1",
                              "TERM": "xterm-256color"}).stdout
    f.unlink()
    return "\x1b" in out


def test_link_ignores_a_colouring_ls(box, tmp_path):
    if not ls_colours(tmp_path):
        pytest.skip("this ls doesn't colour its output")
    folder = linkable(box)
    run = folder / "doc" / "Run.sh"
    run.write_text("x")
    run.chmod(0o755)
    r = box.tv("link", str(run), CLICOLOR="1", CLICOLOR_FORCE="1", TERM="xterm-256color")
    assert r.stdout == "https://home.terminalvalues.org/#doc/Run.sh\n", r.stderr



@pytest.mark.parametrize("shell", SHELLS)
def test_link_prefers_the_name_typed_over_a_hard_link(box, mixed_case, shell):
    os.link(mixed_case / "doc" / "Board" / "Oct.md", mixed_case / "doc" / "Board" / "Aardvark.md")
    r = link_in(box, shell, mixed_case, "doc/board/oct.md")
    assert r.stdout.endswith("#doc/Board/Oct.md\n"), r.stdout + r.stderr


# --- tv open ------------------------------------------------------------------

def tv_on_a_terminal(box, *args, answer="y\n", **env):
    master, slave = os.openpty()
    os.write(master, answer.encode())
    e = box_env(box)
    e.update(env)
    try:
        return subprocess.run([SH, str(TV), *args], stdin=slave, capture_output=True, text=True, env=e)
    finally:
        os.close(slave)
        os.close(master)


def opener(box, name="xdg-open"):
    fake_tool(box, name, f'printf "%s\\n" "$@" >> {box.tmp}/opened')
    return box.tmp / "opened"


REASONS = {"not-a-link": "isn't a TVhome link", "traversal": "doesn't name a file in the TVhome Folder",
           "nul": "doesn't name a file in the TVhome Folder", "utf8": "doesn't name a file in the TVhome Folder",
           "git": "travels by git", "hidden": "is hidden"}


def openable(box):
    folder = linkable(box)
    for c in LINKS["decodes"]:
        p = folder / c["path"]
        if c["dir"]:
            p.mkdir(parents=True, exist_ok=True)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x")
    return folder


@pytest.mark.parametrize("case", LINKS["decodes"], ids=lambda c: c["link"])
def test_open_print_gives_the_local_path(box, case):
    folder = openable(box)
    opened = opener(box)
    r = box.tv("open", "--print", case["link"])
    want = str(folder / case["path"]) if case["path"] else str(folder)
    assert (r.returncode, r.stdout) == (0, want + "\n"), r.stderr
    assert not opened.exists()


@pytest.mark.parametrize("case", LINKS["refused_links"], ids=lambda c: c["link"])
def test_open_refuses_bad_links(box, case):
    openable(box)
    r = box.tv("open", case["link"])
    assert (r.returncode, r.stdout) == (2, "")
    assert REASONS[case["refused"]] in r.stderr


def test_open_never_echoes_a_pairing_link(box):
    # A #join= link holds a key: refused, and never repeated back.
    openable(box)
    r = box.tv("open", "--print", "https://home.terminalvalues.org/#join=tskey-auth-SECRETKEY")
    assert r.returncode == 2
    assert "SECRETKEY" not in r.stdout + r.stderr


def test_open_refuses_raw_bad_bytes_quietly(box):
    openable(box)
    r = subprocess.run([SH, str(TV), "open", "--print", b"tvhome://folder/doc/\xff"], capture_output=True,
                       env={**box_env(box), "LC_ALL": "en_US.UTF-8"})
    assert r.returncode == 2 and r.stdout == b""
    assert r.stderr.decode().strip() == "That link doesn't name a file in the TVhome Folder.", r.stderr


LINK = "tvhome://folder/doc/minutes/2026-10.md"


def test_open_asks_then_opens(box):
    folder = openable(box)
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", LINK)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"{folder}/doc/minutes/2026-10.md\n"
    assert "Open it?" in r.stderr
    assert opened.read_text() == f"{folder.resolve()}/doc/minutes/2026-10.md\n"


def test_open_declined_opens_nothing(box):
    openable(box)
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", LINK, answer="n\n")
    assert r.returncode == 0 and not opened.exists()


def test_open_without_a_terminal_only_prints(box):
    folder = openable(box)
    opened = opener(box)
    r = box.tv("open", LINK)
    assert (r.returncode, r.stdout) == (0, f"{folder}/doc/minutes/2026-10.md\n")
    assert not opened.exists()


@pytest.mark.parametrize("link", ["tvhome://folder/ledger/", "tvhome://folder/ledger"])
def test_open_a_folder_asks_and_opens(box, link):
    folder = openable(box)
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", link)
    assert r.returncode == 0, r.stderr
    assert opened.read_text() == f"{folder.resolve()}/ledger\n"


@pytest.mark.parametrize("link", ["tvhome://folder/doc/nope.txt",
                                  "http://box.terminalvalues.org:8484/folder/doc/nope.txt"])
def test_open_a_missing_file(box, link):
    folder = openable(box)
    r = box.tv("open", link)
    assert (r.returncode, r.stdout) == (3, f"{folder}/doc/nope.txt\n")
    assert "isn't on this computer yet" in r.stderr


def test_open_a_dangling_symlink_is_missing(box):
    folder = openable(box)
    (folder / "doc" / "dangling.md").symlink_to("nowhere.md")
    r = box.tv("open", "tvhome://folder/doc/dangling.md")
    assert r.returncode == 3 and "isn't on this computer yet" in r.stderr


FETCH = "That's a big file this computer hasn't fetched. Fetch it with: tv sync "


@pytest.mark.parametrize("link, target, shown", [
    ("tvhome://folder/bigfiles/broll/a.mov", None, "bigfiles/broll/a.mov"),
    ("tvhome://folder/doc/clip.mov", "../bigfiles/broll/a.mov", "doc/clip.mov"),
])
def test_open_says_how_to_fetch_a_big_file_that_isnt_here(box, link, target, shown):
    folder = openable(box)
    if target:
        (folder / "doc" / "clip.mov").symlink_to(target)
    for extra in ([], ["--print"]):
        r = box.tv("open", *extra, link)
        assert (r.returncode, r.stdout) == (3, f"{folder}/{shown}\n")
        assert FETCH + shown in r.stderr
        assert "Syncthing" not in r.stderr


def test_open_quotes_a_big_file_name_for_the_shell(box):
    folder = openable(box)
    r = box.tv("open", "tvhome://folder/bigfiles/broll/sf%20it's.mov")
    assert r.returncode == 3
    assert FETCH + "'bigfiles/broll/sf it'\\''s.mov'\n" in r.stderr


def test_open_still_says_not_here_for_a_document(box):
    folder = openable(box)
    (folder / "doc" / "elsewhere.md").symlink_to("../nowhere/x.md")
    for name in ("missing.md", "elsewhere.md"):
        r = box.tv("open", f"tvhome://folder/doc/{name}")
        assert r.returncode == 3
        assert "isn't on this computer yet" in r.stderr
        assert "big file" not in r.stderr


def test_open_refuses_a_symlink_out(box, tmp_path):
    folder = openable(box)
    (box.home / "outside").mkdir()
    (box.home / "outside" / "b.txt").write_text("x")
    (folder / "doc" / "away").symlink_to("../../outside")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/away/b.txt")
    assert (r.returncode, r.stdout) == (2, "")
    assert "outside the TVhome Folder" in r.stderr and not opened.exists()


def test_open_follows_a_relative_link_from_where_it_really_is(box):
    folder = openable(box)
    (folder / "doc" / "real").mkdir()
    (folder / "doc" / "real" / "t.md").write_text("x")
    (folder / "doc" / "via").symlink_to("real")
    (folder / "doc" / "real" / "l.md").symlink_to("t.md")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/via/l.md")
    assert r.returncode == 0, r.stderr
    assert opened.read_text() == f"{folder.resolve()}/doc/real/t.md\n"


def test_open_through_a_symlink_inside(box):
    folder = openable(box)
    (folder / "doc" / "alias.md").symlink_to("minutes/2026-10.md")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/alias.md")
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"{folder}/doc/alias.md\n"
    assert opened.read_text() == f"{folder.resolve()}/doc/minutes/2026-10.md\n"


def code_file(folder, kind):
    doc = folder / "doc"
    if kind == "exec":
        (doc / "x.pdf").write_text("x"); (doc / "x.pdf").chmod(0o755); return "x.pdf"
    if kind == "command":
        (doc / "run.command").write_text("x"); return "run.command"
    if kind == "app":
        (doc / "Thing.app").mkdir(); return "Thing.app"
    (doc / "run.sh").write_text("x")
    (doc / "notes.txt").symlink_to("run.sh"); return "notes.txt"


@pytest.mark.parametrize("kind", ["exec", "command", "app", "symlink"])
def test_open_will_not_open_code(box, kind):
    folder = openable(box)
    name = code_file(folder, kind)
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", f"tvhome://folder/doc/{name}")
    assert (r.returncode, r.stdout) == (1, f"{folder}/doc/{name}\n"), r.stderr
    assert "runs code when opened" in r.stderr and not opened.exists()


@pytest.mark.parametrize("upper", [False, True])
@pytest.mark.parametrize("ext", LINKS["runs_code_extensions"])
def test_open_runs_code_extensions(box, ext, upper):
    folder = openable(box)
    name = "X." + ext.upper() if upper else "x." + ext
    (folder / "doc" / name).write_text("x")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", f"tvhome://folder/doc/{name}")
    assert r.returncode == 1 and "runs code when opened" in r.stderr and not opened.exists()


def test_open_macro_documents_open(box):
    folder = openable(box)
    (folder / "doc" / "budget.xlsm").write_text("x")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/budget.xlsm")
    assert r.returncode == 0 and opened.read_text() == f"{folder.resolve()}/doc/budget.xlsm\n"


def test_open_on_a_mac_uses_open(box):
    folder = openable(box)
    opened = opener(box, "open")
    r = tv_on_a_terminal(box, "open", LINK, FAKE_UNAME="Darwin")
    assert r.returncode == 0 and opened.read_text() == f"{folder.resolve()}/doc/minutes/2026-10.md\n"
    (box.bin / "open").unlink()
    r = tv_on_a_terminal(box, "open", LINK, FAKE_UNAME="Darwin")
    assert r.returncode == 1


def test_open_with_nothing_to_open_it_with(box):
    openable(box)
    r = tv_on_a_terminal(box, "open", LINK)
    assert r.returncode == 1 and "xdg-open" in r.stderr


def test_open_needs_no_box(box):
    openable(box)
    r = box.tv("open", "--print", LINK, FAKE_DOWN="1")
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("args", [[], ["--"]])
def test_open_usage(box, args):
    openable(box)
    r = box.tv("open", *args)
    assert r.returncode == 2 and "Usage" in r.stderr


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a normalization-insensitive disk")
def test_open_finds_a_decomposed_name(box):
    folder = openable(box)
    (folder / "doc" / "café.txt").write_text("x")
    r = box.tv("open", "--print", "tvhome://folder/doc/caf%C3%A9.txt")
    assert r.returncode == 0, r.stderr


def test_open_print_refuses_a_symlink_out(box):
    folder = openable(box)
    (box.home / "outside").mkdir()
    (box.home / "outside" / "b.txt").write_text("x")
    (folder / "doc" / "away").symlink_to("../../outside")
    r = box.tv("open", "--print", "tvhome://folder/doc/away/b.txt")
    assert (r.returncode, r.stdout) == (2, "")
    assert "outside the TVhome Folder" in r.stderr


def test_open_print_says_a_missing_file_is_missing(box):
    folder = openable(box)
    r = box.tv("open", "--print", "tvhome://folder/doc/nope.txt")
    assert (r.returncode, r.stdout) == (3, f"{folder}/doc/nope.txt\n")
    assert "isn't on this computer yet" in r.stderr


def test_open_resolves_dot_dot_on_disk_not_by_spelling(box):
    folder = openable(box)
    doc = folder / "doc"
    (doc / "b" / "c").mkdir(parents=True)
    (doc / "b" / "t.md").write_text("x")
    (doc / "t.md").write_text("y")
    (doc / "sym").symlink_to("b/c")
    (doc / "lex").symlink_to("sym/../t.md")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/lex")
    assert r.returncode == 0, r.stderr
    want = os.path.realpath(doc / "lex")
    assert want.endswith("doc/b/t.md")
    assert opened.read_text() == want + "\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="needs a normalization-insensitive disk")
def test_open_opens_a_decomposed_name(box):
    folder = openable(box)
    (folder / "doc" / "cafe\u0301.txt").write_text("x")
    opened = opener(box)
    r = tv_on_a_terminal(box, "open", "tvhome://folder/doc/caf%C3%A9.txt")
    assert r.returncode == 0, r.stderr
    assert opened.read_text().strip().endswith(".txt")


def test_open_fails_with_1_whatever_the_openers_status(box):
    openable(box)
    fake_tool(box, "xdg-open", "exit 3")
    fake_tool(box, "open", "exit 3")
    r = tv_on_a_terminal(box, "open", LINK)
    assert r.returncode == 1 and "couldn't open it" in r.stderr


@pytest.mark.parametrize("swap,status,words", [
    ("code", 1, "runs code when opened"),
    ("gone", 3, "isn't on this computer yet"),
    ("outside", 2, "outside the TVhome Folder"),
])
def test_open_checks_again_after_the_answer(box, swap, status, words):
    """The file changes while the question waits; the answer is y."""
    folder = openable(box)
    opened = opener(box)
    target = folder / "doc" / "minutes" / "2026-10.md"
    master, slave = os.openpty()
    p = subprocess.Popen([SH, str(TV), "open", LINK], stdin=slave, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True, env=box_env(box))
    try:
        got = b""
        while b"Open it?" not in got:
            got += os.read(p.stderr.fileno(), 1024)
        target.unlink()
        if swap == "code":
            target.write_text("x")
            target.chmod(0o755)
        elif swap == "outside":
            (box.home / "outside.md").write_text("x")
            target.symlink_to(box.home / "outside.md")
        os.write(master, b"y\n")
        rest = p.stderr.read()
        p.wait(timeout=10)
    finally:
        os.close(slave)
        os.close(master)
        p.kill()
    assert p.returncode == status and words in rest and not opened.exists()


def test_phone_on_a_box_from_before_it(box):
    # The app updates itself before the box does: say so, not the runtime's error.
    box.runtimes("docker")
    box.configure()
    r = box.tv("phone", "--json", FAKE_STATE="running", FAKE_MISSING="tvbox-phone")
    assert r.returncode == 1
    assert "tv update" in r.stderr
    assert not [c for c in box.calls() if c[-1:] == ["tvbox-phone"] or c[-2:] == ["tvbox-phone", "--json"]]


def test_phone_needs_a_running_box(box):
    box.runtimes("docker")
    box.configure()
    r = box.tv("phone", FAKE_STATE="stopped")
    assert r.returncode == 3
    assert "tv start" in r.stdout + r.stderr


# --- Claude Code's Remote Control, in the TVhome Folder (2026-11-09) ----------

def fake_claude(box, where):
    where.mkdir(parents=True, exist_ok=True)
    (where / "claude").write_text(
        f'#!/bin/sh\npwd > {box.tmp}/claude-cwd\nprintf "%s\\n" "$@" > {box.tmp}/claude-args\n')
    (where / "claude").chmod(0o755)


def test_claude_rc_serves_the_folder(box):
    # Sessions share the folder itself: a worktree has the code but none of
    # TV's documents, which git doesn't carry.
    box.configure()
    (box.home / "terminalvalues").mkdir()
    fake_claude(box, box.bin)
    fake_tool(box, "open", f'echo "$@" > {box.tmp}/opened')
    r = box.tv("claude-rc", "--permission-mode", "plan", FAKE_UNAME="Darwin")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.tmp / "claude-cwd").read_text().strip() == str(box.home / "terminalvalues")
    assert (box.tmp / "claude-args").read_text().splitlines() == [
        "remote-control", "--spawn", "same-dir", "--name", "TVhome Folder",
        "--permission-mode", "plan"]
    assert (box.tmp / "opened").read_text().strip() == "https://claude.ai/code"
    assert "claude.ai/code" in r.stdout


def test_claude_rc_finds_claude_where_its_installer_puts_it(box):
    box.configure()
    (box.home / "terminalvalues").mkdir()
    fake_claude(box, box.home / ".local" / "bin")
    r = box.tv("claude-rc")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (box.tmp / "claude-args").read_text().startswith("remote-control\n")
    # No opener here, so it says where to go instead.
    assert "https://claude.ai/code" in r.stdout


def test_claude_rc_without_claude_says_how_to_get_it(box):
    box.configure()
    (box.home / "terminalvalues").mkdir()
    r = box.tv("claude-rc")
    assert r.returncode == 2
    assert "Claude Code isn't installed" in r.stderr and "https://" in r.stderr


def test_claude_rc_needs_to_have_joined(box):
    fake_claude(box, box.bin)
    r = box.tv("claude-rc")
    assert r.returncode == 2
    assert "tv join" in r.stderr
    assert not (box.tmp / "claude-args").exists()


# --- tv sync and tv unsync ------------------------------------------------------

def big_folder(box, **config):
    """A folder with a fetched talk, linked from doc/talks, and a running box."""
    box.runtimes("docker")
    box.configure(**config)
    folder = box.home / "terminalvalues"
    (folder / "bigfiles" / "talks").mkdir(parents=True)
    (folder / "bigfiles" / "talks" / "x.mp4").write_text("x")
    (folder / "doc" / "talks").mkdir(parents=True)
    (folder / "doc" / "talks" / "x.mp4").symlink_to("../../bigfiles/talks/x.mp4")
    return folder


def tv_in(box, cwd, *args, **env):
    e = box_env(box)
    e.setdefault("FAKE_STATE", "running")
    e.update(env)
    return subprocess.run([SH, str(TV), *args], cwd=cwd, capture_output=True, text=True, env=e)


def sent(box):
    """What tv asked the box's tvbox-bigfiles to do, or None if it didn't."""
    for c in box.calls():
        if len(c) > 1 and c[1] == "exec" and "tvbox-bigfiles" in c:
            return c[c.index("tvbox-bigfiles") + 1:]
    return None


def test_sync_lists_through_the_box(box):
    folder = big_folder(box)
    r = tv_in(box, folder, "sync", FAKE_EXEC_OUT="bigfiles/talks/x.mp4  here")
    assert r.returncode == 0, r.stderr
    assert sent(box) == ["list"]
    assert "bigfiles/talks/x.mp4" in r.stdout
    box.log.write_text("")
    assert tv_in(box, folder, "sync", "--json").returncode == 0
    assert sent(box) == ["list", "--json"]


def test_sync_passes_folder_relative_paths(box):
    folder = big_folder(box)
    (folder / "bigfiles" / "broll").mkdir()
    # doc/talks/x.mp4 is a link into bigfiles/: the box follows it, not tv.
    r = tv_in(box, folder / "doc" / "talks", "sync", "x.mp4", "../../bigfiles/broll/")
    assert r.returncode == 0, r.stderr
    assert sent(box) == ["sync", "doc/talks/x.mp4", "bigfiles/broll"]


def test_sync_takes_a_path_that_isnt_on_disk(box):
    folder = big_folder(box)
    r = tv_in(box, box.home, "sync", str(folder / "bigfiles" / "broll" / "nope.mov"))
    assert r.returncode == 0, r.stderr
    assert sent(box) == ["sync", "bigfiles/broll/nope.mov"]
    box.log.write_text("")
    r = tv_in(box, folder / "doc", "sync", "./../bigfiles/./broll/../broll/nope.mov")
    assert sent(box) == ["sync", "bigfiles/broll/nope.mov"]


def test_sync_wait_is_passed_on(box):
    folder = big_folder(box)
    r = tv_in(box, folder, "sync", "--wait", "bigfiles/talks/x.mp4")
    assert r.returncode == 0, r.stderr
    assert sent(box) == ["sync", "--wait", "bigfiles/talks/x.mp4"]


# From doc/: .. and its other spellings are the folder itself, which isn't a big file.
@pytest.mark.parametrize("where", ["/etc/hosts", "../../elsewhere", "..", "./../", "../talks/../..",
                                   "../../terminalvalues2/bigfiles/a.mov"])
def test_sync_refuses_outside_the_folder(box, where):
    folder = big_folder(box)
    for cmd in ("sync", "unsync"):
        r = tv_in(box, folder / "doc", cmd, where)
        assert r.returncode == 2, (cmd, r.stderr)
        assert f"{where} isn't in the TVhome Folder ({folder})." in r.stderr
    assert sent(box) is None


def test_sync_through_a_symlinked_folder(box):
    real = box.home / "terminalvalues"
    link = box.home / "tvlink"
    link.symlink_to(real)
    folder = big_folder(box, FOLDER=str(link))
    assert folder == real
    # The folder as configured, its physical path, or a working directory in it.
    for cwd, arg in [(box.home, str(link / "bigfiles" / "talks" / "x.mp4")),
                     (box.home, os.path.realpath(real) + "/bigfiles/talks/x.mp4"),
                     (link / "bigfiles", "talks/x.mp4")]:
        box.log.write_text("")
        r = tv_in(box, cwd, "sync", arg)
        assert r.returncode == 0, r.stderr
        assert sent(box) == ["sync", "bigfiles/talks/x.mp4"], arg


def test_sync_takes_a_name_starting_with_a_dash(box):
    folder = big_folder(box)
    r = tv_in(box, folder / "bigfiles", "sync", "--", "-odd-name.mov")
    assert r.returncode == 0, r.stderr
    assert sent(box) == ["sync", "bigfiles/-odd-name.mov"]
    # The box program takes no --, so a folder-relative path can't start with a dash.
    box.log.write_text("")
    tv_in(box, folder, "unsync", "--", "-odd-name.mov")
    assert sent(box) == ["unsync", "./-odd-name.mov"]
    # After --, an option's name is a path too.
    box.log.write_text("")
    tv_in(box, folder / "bigfiles", "sync", "--wait", "--", "a.mov", "--json")
    assert sent(box) == ["sync", "--wait", "bigfiles/a.mov", "bigfiles/--json"]


@pytest.mark.parametrize("cwd", ["bigfiles", "bigfiles/talks"])
def test_sync_refuses_an_empty_path(box, cwd):
    # As from an unset shell variable: not the working directory.
    folder = big_folder(box)
    for args in (["sync", ""], ["unsync", ""], ["unsync", "talks", ""]):
        r = tv_in(box, folder / cwd, *args)
        assert r.returncode == 2, (args, r.stderr)
        assert "An empty path isn't a file in the TVhome Folder." in r.stderr
    assert sent(box) is None


@pytest.mark.parametrize("args,usage", [
    (["sync", "--json", "bigfiles/talks/x.mp4"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["sync", "--wait"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["sync", "--bogus"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["sync", "bigfiles/talks/x.mp4", "--json"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["sync", "bigfiles/talks/x.mp4", "--wait"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["sync", "bigfiles/talks/x.mp4", "-x"], "Usage: tv sync [--wait] [PATH...]  or  tv sync --json"),
    (["unsync"], "Usage: tv unsync PATH..."),
    (["unsync", "--"], "Usage: tv unsync PATH..."),
    (["unsync", "-x"], "Usage: tv unsync PATH..."),
    (["unsync", "bigfiles/talks", "--wait"], "Usage: tv unsync PATH..."),
])
def test_sync_usage(box, args, usage):
    folder = big_folder(box)
    r = tv_in(box, folder, *args)
    assert r.returncode == 2 and usage in r.stderr
    assert sent(box) is None


def test_unsync_passes_paths_and_the_boxs_status(box):
    folder = big_folder(box)
    r = tv_in(box, folder / "doc" / "talks", "unsync", "x.mp4",
              FAKE_EXEC_STATUS="1", FAKE_EXEC_OUT="TVhome doesn't have it yet.")
    assert r.returncode == 1
    assert "TVhome doesn't have it yet." in r.stdout
    assert "before big files" not in r.stdout + r.stderr
    assert sent(box) == ["unsync", "doc/talks/x.mp4"]
    # Every status is the program's own, 127 included: tv adds nothing.
    for status in ("0", "1", "2", "3", "127"):
        for args in (["unsync", "bigfiles/talks"], ["sync", "bigfiles/talks"], ["sync"]):
            r = tv_in(box, folder, *args, FAKE_EXEC_STATUS=status)
            assert (r.returncode, r.stdout, r.stderr) == (int(status), "", ""), (args, status)


def test_sync_asks_the_box_for_the_program_first(box):
    folder = big_folder(box)
    tv_in(box, folder, "sync", "bigfiles/talks", FAKE_EXEC_STATUS="1")
    execs = [c for c in box.calls() if len(c) > 1 and c[1] == "exec"]
    assert execs[-1][-3:] == ["tvbox-bigfiles", "sync", "bigfiles/talks"]
    assert execs[-2][-3:] == ["sh", "-c", "command -v tvbox-bigfiles >/dev/null 2>&1"]
    calls = box.calls()
    assert calls[calls.index(execs[-1]) - 1] == execs[-2]


def test_sync_needs_the_box(box):
    folder = big_folder(box)
    for args in (["sync"], ["sync", "bigfiles/talks"], ["unsync", "bigfiles/talks"]):
        r = tv_in(box, folder, *args, FAKE_STATE="stopped")
        assert r.returncode == 3
        assert "The box isn't running. Start it with: tv start" in r.stderr
    assert sent(box) is None


def test_sync_on_an_older_box_says_to_update(box):
    # Apple's container exits 1 for a missing command, as tvbox-bigfiles does
    # for a refusal, so tv asks the box whether it has the program.
    folder = big_folder(box)
    for args in (["sync"], ["sync", "bigfiles/talks"], ["unsync", "bigfiles/talks"]):
        r = tv_in(box, folder, *args, FAKE_MISSING="tvbox-bigfiles", FAKE_EXEC_STATUS="1")
        assert r.returncode == 1
        assert "This box is from before big files. Get the new one with: tv update" in r.stderr
    assert sent(box) is None


def test_help_lists_sync_and_unsync():
    text = subprocess.run([SH, str(TV), "help"], capture_output=True, text=True).stdout
    assert "  tv sync [PATH]   list TV's big files" in text
    assert "  tv unsync PATH   remove this computer's copy" in text
    assert text.index("tv open LINK") < text.index("tv sync") < text.index("tv unsync")
