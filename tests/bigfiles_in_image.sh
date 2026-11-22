#!/bin/sh
# Big files against real Syncthing, inside tvbox:dev (bigfiles_sync_test.sh
# starts it). Two Syncthings on localhost: "hub", standing in for TVhome,
# and "member", a member's box, which tvbox-bigfiles drives. Each has the
# two folders the box has: the documents' (terminalvalues) and, nested in
# it at bigfiles/, the big files' (terminalvalues-bigfiles). The unit tests
# (test_bigfiles.py) use a fake Syncthing; this checks the real one behaves
# as the fake does, also while a big file is transferring. Everything is
# made in a temporary directory on the container's own disk. The exit
# status is the number of failed checks.
fails=0
ok()   { echo "ok: $*"; }
fail() { echo "FAIL: $*"; fails=$((fails + 1)); }

D=terminalvalues            # the documents' folder
B=terminalvalues-bigfiles   # the big files' folder, at bigfiles/
W=$(mktemp -d "${TMPDIR:-/tmp}/bigfiles.XXXXXX") || exit 1
HUB=$W/hub
MEM=$W/member
hub_pid= member_pid=
stop() { # stop NAME: Syncthing NAME exits, and is waited for
    eval "pid=\$${1}_pid"
    [ -n "$pid" ] || return 0
    kill "$pid" 2>/dev/null
    wait "$pid" 2>/dev/null
    eval "${1}_pid="
}
cleanup() { stop hub; stop member; }
trap cleanup EXIT
trap 'exit 130' INT TERM

# Each listens on 127.0.0.1 only, on its own ports, and finds the other only
# at the address it's given: no discovery, relays or NAT traversal.
sport() { case $1 in hub) echo 22101 ;; member) echo 22102 ;; esac; }
gport() { case $1 in hub) echo 18391 ;; member) echo 18392 ;; esac; }
other() { case $1 in hub) echo member ;; member) echo hub ;; esac; }
dir()   { # dir NAME FOLDER: where NAME keeps FOLDER
    case $1 in hub) printf %s "$HUB" ;; member) printf %s "$MEM" ;; esac
    [ "$2" = "$B" ] && printf /bigfiles
    echo
}
for n in hub member; do
    syncthing generate --home="$W/$n-home" --no-default-folder >"$W/$n-generate.log" 2>&1 ||
        { fail "syncthing generate for $n: $(cat "$W/$n-generate.log")"; exit "$fails"; }
    sed -i \
        -e '/<listenAddress>/d' \
        -e "s|<options>|<options><listenAddress>tcp://127.0.0.1:$(sport $n)</listenAddress>|" \
        -e "s|<address>127.0.0.1:8384</address>|<address>127.0.0.1:$(gport $n)</address>|" \
        -e 's|<globalAnnounceEnabled>true|<globalAnnounceEnabled>false|' \
        -e 's|<localAnnounceEnabled>true|<localAnnounceEnabled>false|' \
        -e 's|<relaysEnabled>true|<relaysEnabled>false|' \
        -e 's|<natEnabled>true|<natEnabled>false|' \
        -e 's|<urAccepted>0|<urAccepted>-1|' \
        -e 's|<crashReportingEnabled>true|<crashReportingEnabled>false|' \
        -e 's|<autoUpgradeIntervalH>12|<autoUpgradeIntervalH>0|' \
        -e 's|<startBrowser>true|<startBrowser>false|' \
        -e 's|<reconnectionIntervalS>60|<reconnectionIntervalS>2|' \
        "$W/$n-home/config.xml"
    eval "${n}_key=\$(sed -n 's|.*<apikey>\(.*\)</apikey>.*|\1|p' \"\$W/\$n-home/config.xml\")"
done

# The hub shares doc/ in the documents' folder, and everything but
# CLAUDE.md in the big files'. The member's two folders are made as
# tvbox-configure makes them: the box's rules, the list made by tidy, then
# the big files' rules, which include it.
mkdir -p "$HUB/.stfolder" "$HUB/bigfiles/.stfolder" "$W/state"
hub_big_rules() { printf '(?i)CLAUDE.md\n' > "$HUB/bigfiles/.stignore"; }
printf '(?i)CLAUDE.md\n!/doc\n*\n' > "$HUB/.stignore"
hub_big_rules
export TVBOX_API="http://127.0.0.1:$(gport member)" TVBOX_ST="$W/member-home" \
    TVBOX_INSIDE="$MEM" TVBOX_STATE="$W/state" TVBOX_ENV="$W/tvhome.env" \
    TVBOX_STIGNORE=/etc/tvbox/stignore TVBOX_STIGNORE_BIG=/etc/tvbox/stignore-bigfiles \
    TVBOX_BIG_BYTES=1000000 TVBOX_SETTLE=0 TVBOX_WAIT=30
mkdir -p "$MEM/.stfolder"
cp /etc/tvbox/stignore "$MEM/.stignore"
mkdir -p "$MEM/bigfiles/.stfolder"
tvbox-bigfiles tidy || fail "tidy before Syncthing starts"
cp /etc/tvbox/stignore-bigfiles "$MEM/bigfiles/.stignore"

api() { # api NAME METHOD PATH [curl options]: Syncthing NAME's REST API
    local n=$1 m=$2 p=$3 k; shift 3
    eval "k=\$${n}_key"
    curl -sS --noproxy '*' -X "$m" -H "X-API-Key: $k" "http://127.0.0.1:$(gport "$n")/rest/$p" "$@"
}
start() { # start NAME: Syncthing NAME runs, and answers
    STNOUPGRADE=1 syncthing serve --home="$W/$1-home" --no-browser --no-restart >>"$W/$1.log" 2>&1 &
    eval "${1}_pid=$!"
    i=0
    until api "$1" GET system/ping >/dev/null 2>&1; do
        i=$((i + 1)); [ $i -gt 60 ] && { fail "Syncthing $1 doesn't answer: $(tail -5 "$W/$1.log")"; return 1; }
        sleep 0.5
    done
    # The edits to config.xml above do nothing if a default is spelled
    # differently: make sure it stays off the network, or go no further.
    if ! api "$1" GET config/options | jq -e '[.globalAnnounceEnabled, .localAnnounceEnabled,
            .relaysEnabled, .natEnabled] == [false, false, false, false] and
            (.listenAddresses | length > 0 and all(startswith("tcp://127.0.0.1:")))' >/dev/null ||
       ! api "$1" GET config/gui | jq -e '.address | startswith("127.0.0.1:")' >/dev/null; then
        fail "Syncthing $1 isn't kept to 127.0.0.1: $(api "$1" GET config/options | jq -c \
            '{globalAnnounceEnabled, localAnnounceEnabled, relaysEnabled, natEnabled, listenAddresses}')"
        return 1
    fi
}
start hub && start member || exit "$fails"
hub_id=$(api hub GET system/status | jq -r .myID)
member_id=$(api member GET system/status | jq -r .myID)
printf "TVHOME_SYNCTHING_ID='%s'\n" "$hub_id" > "$TVBOX_ENV"
for n in hub member; do
    o=$(other "$n"); eval "oid=\$${o}_id"
    # As the box has it: no limit on how many folders work at once.
    api "$n" PATCH config/options -f -o /dev/null -d '{"maxFolderConcurrency": -1}' ||
        fail "$n doesn't take maxFolderConcurrency"
    api "$n" POST config/devices -f -o /dev/null \
        -d "{\"deviceID\":\"$oid\",\"name\":\"$o\",\"addresses\":[\"tcp://127.0.0.1:$(sport "$o")\"]}" ||
        fail "$n doesn't take $o's device"
    # The big files' folder has the box's short queue of blocks, at both ends.
    for f in $D $B; do
        extra=; [ $f = $B ] && extra=',"pullerMaxPendingKiB":2048'
        api "$n" POST config/folders -f -o /dev/null \
            -d "{\"id\":\"$f\",\"path\":\"$(dir "$n" $f)\",\"fsWatcherEnabled\":false,\"rescanIntervalS\":3600,\"ignorePerms\":true$extra,\"devices\":[{\"deviceID\":\"$oid\"}]}" ||
            fail "$n doesn't take the folder $f"
    done
done
# Syncthing passes over a setting it doesn't know: read each one back.
for n in hub member; do
    got=$(api "$n" GET "config/folders/$B" | jq -r .pullerMaxPendingKiB)
    if [ "$got" = 2048 ]; then
        ok "$n's big files' folder has pullerMaxPendingKiB 2048"
    else
        fail "$n's big files' folder has pullerMaxPendingKiB '$got', not 2048"
    fi
    got=$(api "$n" GET config/options | jq -r .maxFolderConcurrency)
    if [ "$got" = -1 ]; then
        ok "$n has maxFolderConcurrency -1"
    else
        fail "$n has maxFolderConcurrency '$got', not -1"
    fi
done

field() { # field NAME FOLDER JQ: from NAME's db/status of FOLDER
    api "$1" GET "db/status?folder=$2" | jq -r "$3"
}
# A scan is waited for 10 seconds at most: the big files' folder doesn't
# answer one while it transfers.
scan() { api "$1" POST "db/scan?folder=$2" -m 10 >/dev/null 2>&1; }
# NAME's state in FOLDER, what it needs, its own index's sequence, and the
# sequence of the other's index it has, then whether it has heard from the
# other.
view() {
    local o oid; o=$(other "$1"); eval "oid=\$${o}_id"
    printf '%s %s\n' "$(field "$1" "$2" "\"\(.state) \(.needTotalItems) \(.sequence) \(.remoteSequence[\"$oid\"] // -1)\"")" \
        "$(api "$1" GET "db/completion?folder=$2&device=$oid" | jq -r .remoteState)"
}
settled() { # settled FOLDER: both idle with nothing needed, each with the other's latest index
    set -- $(view hub "$1") $(view member "$1")
    [ "$1 $2 $5 $6 $7 ${10}" = "idle 0 valid idle 0 valid" ] && [ "$3" = "$9" ] && [ "$8" = "$4" ]
}
# settle WHAT [FOLDER...]: scan both, then wait until each folder (both, if
# none is named) is settled on both, three looks running. If they never get
# there, what follows would be checked mid-transfer: a FAIL.
settle() {
    local what="$1" folders all f; shift
    folders=${*:-$D $B}
    for f in $folders; do scan hub $f; scan member $f; done
    good=0 i=0
    while [ $good -lt 3 ] && [ $i -lt 240 ]; do
        sleep 0.5; i=$((i + 1))
        all=yes
        for f in $folders; do settled $f || { all=no; break; }; done
        if [ $all = yes ]; then good=$((good + 1)); else good=0; fi
    done
    [ $good -ge 3 ] || fail "never settled $what: $(for f in $folders; do
        printf '%s: hub %s, member %s; ' $f "$(view hub $f)" "$(view member $f)"; done)"
}
big() { # big PATH [BYTES]: a file of random bytes
    mkdir -p "$(dirname "$1")"; head -c "${2:-3000000}" /dev/urandom > "$1"
}
bf() { tvbox-bigfiles "$@"; }
num() { case $1 in ""|*[!0-9]*) return 1 ;; esac; }  # whether $1 is a whole number
LIST=$MEM/bigfiles/.stignore-bigfiles
lines() { cat "$LIST"; }
has_line() { grep -qxF -- "$1" "$LIST"; }
arrives() { # arrives FILE SECONDS: whether FILE is the same on both within SECONDS
    local i=0
    until cmp -s "$HUB/$1" "$MEM/$1"; do
        i=$((i + 1)); [ $i -gt $(($2 * 2)) ] && return 1
        sleep 0.5
    done
}

# 1. Documents and symlinks arrive; big files don't.
TAKE='bigfiles/broll/b-roll [take 2] *final*.mov'
big "$HUB/$TAKE" 3000000
big "$HUB/bigfiles/broll/other.mov" 2500000
big "$HUB/bigfiles/review/a.mp4" 2000000
big "$HUB/bigfiles/review/sub/b.mp4" 1500000
echo "agent instructions" > "$HUB/bigfiles/review/CLAUDE.md"
mkdir -p "$HUB/doc"; echo hello > "$HUB/doc/notes.md"
ln -s "../$TAKE" "$HUB/doc/clip.mov"
settle "for the hub's first files (1)"
if cmp -s "$HUB/doc/notes.md" "$MEM/doc/notes.md" && [ -L "$MEM/doc/clip.mov" ] &&
   [ "$(readlink "$MEM/doc/clip.mov")" = "../$TAKE" ] && [ ! -e "$MEM/$TAKE" ] &&
   [ ! -e "$MEM/bigfiles/broll/other.mov" ] && [ ! -e "$MEM/bigfiles/review/a.mp4" ]; then
    ok "1. a document and a symlink arrive, the symlink unchanged; big files don't"
else
    fail "1. on the member: $(cd "$MEM" && find doc bigfiles 2>/dev/null | tr '\n' ' '); clip.mov -> $(readlink "$MEM/doc/clip.mov")"
fi

# 2. list names what the hub has, with sizes, none of it here.
got=$(bf list --json | jq -c '[.files[] | [.path, .size, .state]]')
want='[["bigfiles/broll/b-roll [take 2] *final*.mov",3000000,"absent"],["bigfiles/broll/other.mov",2500000,"absent"],["bigfiles/review/a.mp4",2000000,"absent"],["bigfiles/review/sub/b.mp4",1500000,"absent"]]'
if [ "$got" = "$want" ]; then
    ok "2. list --json names the hub's big files with their sizes, all absent"
else
    fail "2. list --json gave $got"
fi

# 3. Syncing one file, whose name has pattern characters, fetches it alone.
bf sync "$TAKE" >/dev/null
settle "after sync of one file (3)"
if cmp -s "$HUB/$TAKE" "$MEM/$TAKE" && [ ! -e "$MEM/bigfiles/broll/other.mov" ]; then
    ok "3. sync of '$TAKE' fetches it and not its neighbour"
else
    fail "3. after sync: $(cd "$MEM" && find bigfiles | tr '\n' ' ')"
fi

# 4. Syncing a directory fetches what's below it, but never CLAUDE.md.
bf sync bigfiles/review >/dev/null
settle "after sync of a directory (4)"
if cmp -s "$HUB/bigfiles/review/a.mp4" "$MEM/bigfiles/review/a.mp4" &&
   cmp -s "$HUB/bigfiles/review/sub/b.mp4" "$MEM/bigfiles/review/sub/b.mp4" &&
   [ ! -e "$MEM/bigfiles/review/CLAUDE.md" ]; then
    ok "4. sync of a directory fetches everything below it, but not its CLAUDE.md"
else
    fail "4. after sync: $(cd "$MEM" && find bigfiles/review | tr '\n' ' ')"
fi
# That much the hub's own rules see to. What the member's rules do shows
# only with a hub whose big files' rules would take a CLAUDE.md, and which
# offers its own.
: > "$HUB/bigfiles/.stignore"
echo "member's instructions" > "$MEM/bigfiles/review/sub/CLAUDE.md"
bf pass
settle "with a hub that takes CLAUDE.md (4)"
if ! grep -qi claude "$LIST" && [ ! -e "$HUB/bigfiles/review/sub/CLAUDE.md" ] &&
   [ ! -e "$MEM/bigfiles/review/CLAUDE.md" ]; then
    ok "4. a CLAUDE.md in a synced directory gets no line and goes neither way, by the member's rules"
else
    fail "4. with a hub that takes CLAUDE.md: lines $(lines | tr '\n' ' '); on the hub: $(cd "$HUB" && find bigfiles/review -iname claude.md | tr '\n' ' '); on the member: $(cd "$MEM" && find bigfiles/review -iname claude.md | tr '\n' ' ')"
fi
hub_big_rules
rm -f "$MEM/bigfiles/review/sub/CLAUDE.md"
settle "with the hub's rules back (4)"

# 5. A file the member puts in bigfiles/ goes to the hub after a pass, not before.
big "$MEM/bigfiles/new/one.mov" 2000000
settle "before the pass (5)"
before=no; [ -e "$HUB/bigfiles/new/one.mov" ] && before=yes
bf pass
settle "after the pass (5)"
if [ $before = no ] && cmp -s "$MEM/bigfiles/new/one.mov" "$HUB/bigfiles/new/one.mov"; then
    ok "5. a file made on the member under bigfiles/new/ reaches the hub after pass, not before"
else
    fail "5. on the hub before the pass: $before; after: $(cd "$HUB" && find bigfiles/new 2>/dev/null | tr '\n' ' ')"
fi

# 6 and 16. Unsync: the line goes, then the member's copy; the hub keeps its.
said=$(bf unsync "$TAKE" 2>&1); s=$?
line_gone=yes; grep -q 'take 2' "$LIST" && line_gone=no
copy_gone=yes; [ -e "$MEM/$TAKE" ] && copy_gone=no
if [ $s = 0 ] && [ $line_gone = yes ] && [ $copy_gone = yes ] && [ -f "$HUB/$TAKE" ]; then
    ok "16. after unsync the line is gone, the member's copy is gone, and the hub still has it"
else
    fail "16. unsync exit $s; line gone: $line_gone; member's copy gone: $copy_gone; lines: $(lines | tr '\n' ' '); it said: $said"
fi
settle "after unsync (6)"; settle "after unsync, again (6)"
if [ ! -e "$MEM/$TAKE" ] && [ -f "$HUB/$TAKE" ] && ! grep -q 'take 2' "$LIST"; then
    ok "6. an unsynced file stays gone from the member after two settles, and stays on the hub"
else
    fail "6. after two settles: member has it: $([ -e "$MEM/$TAKE" ] && echo yes || echo no); hub has it: $([ -f "$HUB/$TAKE" ] && echo yes || echo no)"
fi

# 7. With the hub away, unsync of a file only the member has is refused.
stop hub
big "$MEM/bigfiles/new/two.mov" 1500000
bf pass
said=$(bf unsync bigfiles/new/two.mov 2>&1); s=$?
if [ $s = 1 ] && [ -f "$MEM/bigfiles/new/two.mov" ] && has_line '!/new/two.mov'; then
    ok "7. with the hub stopped, unsync of a file only the member has exits 1 and keeps it and its line"
else
    fail "7. unsync exit $s; file there: $([ -f "$MEM/bigfiles/new/two.mov" ] && echo yes || echo no); lines: $(lines | tr '\n' ' '); it said: $said"
fi
start hub || exit "$fails"
settle "with the hub back (7)"

# 8. The sweep: a big file made in doc/ on the member moves under bigfiles/,
# with a symlink where it was, on the hub too.
big "$MEM/doc/talks/talk.bin" 2000000
bf pass
settle "after the sweep (8)"
conflicts=$(find "$HUB" "$MEM" -name '*sync-conflict*' | wc -l)
if [ -f "$HUB/bigfiles/doc/talks/talk.bin" ] && cmp -s "$MEM/bigfiles/doc/talks/talk.bin" "$HUB/bigfiles/doc/talks/talk.bin" &&
   [ -L "$HUB/doc/talks/talk.bin" ] && [ "$(readlink "$HUB/doc/talks/talk.bin")" = ../../bigfiles/doc/talks/talk.bin ] &&
   [ "$conflicts" -eq 0 ]; then
    ok "8. a big file made in doc/talks/ on the member reaches the hub under bigfiles/, a symlink in its place, no conflicts"
else
    fail "8. hub has: $(cd "$HUB" && find doc/talks bigfiles/doc 2>/dev/null | tr '\n' ' '); link: $(readlink "$HUB/doc/talks/talk.bin"); conflict copies: $conflicts"
fi

# 9. A big file another box made in doc/ is that box's to move.
big "$HUB/doc/hub.bin" 2000000
settle "for the hub's big document (9)"
arrived=no; cmp -s "$HUB/doc/hub.bin" "$MEM/doc/hub.bin" && arrived=yes
bf pass
settle "after the pass (9)"
if [ $arrived = yes ] && [ -f "$MEM/doc/hub.bin" ] && [ ! -L "$MEM/doc/hub.bin" ] &&
   [ ! -e "$MEM/bigfiles/doc/hub.bin" ] && ! has_line '!/doc/hub.bin' && [ ! -L "$HUB/doc/hub.bin" ]; then
    ok "9. a big file the hub made in doc/ isn't swept by the member"
else
    fail "9. arrived: $arrived; member's doc/hub.bin is a symlink: $([ -L "$MEM/doc/hub.bin" ] && echo yes || echo no); lines: $(lines | tr '\n' ' ')"
fi

# 10. Without the list the big files' folder stops, and only it: the
# documents' folder stays idle and goes on syncing. tidy brings it back.
cp "$LIST" "$W/saved-lines"
rm -f "$LIST"
scan member $B
i=0; until [ "$(field member $B .state)" = error ] || [ $i -gt 40 ]; do i=$((i + 1)); sleep 0.5; done
stopped=$(field member $B '"\(.state): \(.error)"')
docs_then=$(field member $D .state)
echo "written while big files are stopped" > "$HUB/doc/while-stopped.md"
scan hub $D
crossed=no; arrives doc/while-stopped.md 60 && crossed=yes
docs_now=$(field member $D '"\(.state)\(.error)"')
still=$(field member $B .state)
doctor=$(bf doctor | jq -r '"\(.fix) \(.message)"')
said=$(bf sync bigfiles/broll/other.mov 2>&1); s=$?
listed=no; [ -e "$LIST" ] && listed=yes
fetched=no; [ -e "$MEM/bigfiles/broll/other.mov" ] && fetched=yes
bf tidy
scan member $B
i=0; until [ "$(field member $B .state)" = idle ] || [ $i -gt 40 ]; do i=$((i + 1)); sleep 0.5; done
back=$(field member $B '"\(.state)\(.error)"')
case $stopped in
    error:*) if [ "$docs_then $docs_now $crossed $still" = "idle idle yes error" ]; then
                 ok "10. without the list the big files' folder is in error ($stopped); the documents' folder stays idle and syncs a new document"
             else
                 fail "10. without the list the documents' folder was '$docs_then', then '$docs_now'; a new document crossed: $crossed; the big files' folder meanwhile: $still"
             fi
             case $doctor in
                 "start-box The big files' folder has stopped: "*)
                     ok "10. while the big files' folder has stopped, doctor says so first" ;;
                 *) fail "10. while the big files' folder has stopped, doctor said: $doctor" ;;
             esac
             want="The big files' folder has stopped with an error, so nothing can be fetched. tv doctor says what is wrong."
             if [ $s = 1 ] && [ "$said" = "$want" ] && [ $listed = no ] && [ $fetched = no ]; then
                 ok "10. while the big files' folder has stopped, sync of a file exits 1, says why and changes nothing"
             else
                 fail "10. while the big files' folder has stopped, sync exit $s; the list made again: $listed; fetched: $fetched; it said: $said"
             fi
             if [ "$back" = idle ]; then
                 ok "10. tidy and a scan bring the big files' folder back"
             else
                 fail "10. after tidy and a scan the big files' folder is $back"
             fi ;;
    *) fail "10. without the list the big files' folder is '$stopped', not in error" ;;
esac
cp "$W/saved-lines" "$LIST"   # as it was, for what follows
settle "with the lines back (10)"

# 11. A new file at a name the hub has and the member never had: both kept.
big "$HUB/bigfiles/other/same.mov" 3000000
settle "for the hub's file (11)"
sleep 2
big "$MEM/bigfiles/other/same.mov" 2000000
hubsum=$(md5sum < "$HUB/bigfiles/other/same.mov") memsum=$(md5sum < "$MEM/bigfiles/other/same.mov")
bf pass
settle "after the pass (11)"; settle "after the pass, again (11)"
sums=$(for f in "$HUB"/bigfiles/other/* "$MEM"/bigfiles/other/*; do [ -f "$f" ] && md5sum < "$f"; done)
copies=$(find "$HUB/bigfiles/other" "$MEM/bigfiles/other" -name 'same.sync-conflict-*.mov' | wc -l)
doctor=$(bf doctor)
echo "   11: the copy is on the hub: $(find "$HUB/bigfiles/other" -name '*sync-conflict*' | wc -l), on the member: $(find "$MEM/bigfiles/other" -name '*sync-conflict*' | wc -l)"
if printf '%s\n' "$sums" | grep -qxF "$hubsum" && printf '%s\n' "$sums" | grep -qxF "$memsum" && [ "$copies" -ge 1 ]; then
    ok "11. a new file at a name the hub has: both versions kept, one as a .sync-conflict- copy"
else
    fail "11. hub has $(cd "$HUB" && \ls bigfiles/other | tr '\n' ' '); member has $(cd "$MEM" && \ls bigfiles/other | tr '\n' ' ')"
fi
fetch_first=no
[ "$(find "$MEM/bigfiles/other" -name '*sync-conflict*' | wc -l)" -eq 0 ] && fetch_first=yes
case $fetch_first:$doctor in
    yes:*"conflict cop"*"Fetch one that isn't on this computer with tv sync"*|no:*"conflict cop"*)
        ok "11. doctor warns of the conflict copy (and to fetch it first, if only the hub has it: $fetch_first)" ;;
    *) fail "11. doctor says $doctor" ;;
esac

# 12. An edit just before an unsync, while the hub is slow to take it.
bf sync bigfiles/broll/other.mov >/dev/null
settle "after sync (12)"
api hub PATCH config/options -f -o /dev/null -d '{"maxRecvKbps": 8, "limitBandwidthInLan": true}'
sleep 1
sum() { [ -f "$1" ] && md5sum < "$1" || echo missing; }
unedited=$(sum "$HUB/bigfiles/broll/other.mov")
# More than Syncthing lets through at once before its limit applies.
head -c 2000000 /dev/urandom >> "$MEM/bigfiles/broll/other.mov"
edited=$(sum "$MEM/bigfiles/broll/other.mov")
said=$(bf unsync bigfiles/broll/other.mov 2>&1); s=$?
hub_now=$(sum "$HUB/bigfiles/broll/other.mov")
if [ $s = 1 ] && [ "$(sum "$MEM/bigfiles/broll/other.mov")" = "$edited" ] &&
   has_line '!/broll/other.mov' && [ "$unedited" != missing ] && [ "$hub_now" = "$unedited" ]; then
    ok "12. unsync straight after an edit the hub hasn't got exits 1, keeping the edit and the line"
else
    fail "12. unsync exit $s; edit kept: $([ "$(sum "$MEM/bigfiles/broll/other.mov")" = "$edited" ] && echo yes || echo no); hub's copy unedited: $([ "$hub_now" = "$unedited" ] && echo yes || echo "no ($hub_now)"); lines: $(lines | tr '\n' ' '); it said: $said"
fi

# 13. A second unsync straight after the refusal doesn't delete it either.
said=$(bf unsync bigfiles/broll/other.mov 2>&1); s=$?
hub_now=$(sum "$HUB/bigfiles/broll/other.mov")
if [ $s = 1 ] && [ "$(sum "$MEM/bigfiles/broll/other.mov")" = "$edited" ] && [ "$hub_now" = "$unedited" ]; then
    ok "13. a second unsync while the hub lacks the edit exits 1 and keeps the file"
else
    fail "13. second unsync exit $s; hub's copy unedited: $([ "$hub_now" = "$unedited" ] && echo yes || echo "no ($hub_now)"); member's file: $(\ls -l "$MEM/bigfiles/broll/" | tr '\n' ' '); it said: $said"
fi
api hub PATCH config/options -f -o /dev/null -d '{"maxRecvKbps": 0, "limitBandwidthInLan": false}'
settle "with the hub's speed back (12)"
hub_has=no; [ "$(sum "$HUB/bigfiles/broll/other.mov")" = "$edited" ] && hub_has=yes
said=$(bf unsync bigfiles/broll/other.mov 2>&1); s=$?
if [ $hub_has = yes ] && [ $s = 0 ] && [ ! -e "$MEM/bigfiles/broll/other.mov" ] &&
   [ "$(sum "$HUB/bigfiles/broll/other.mov")" = "$edited" ]; then
    ok "12. with the hub's speed back, it gets the edit and unsync then succeeds"
else
    fail "12. hub has the edit: $hub_has; unsync exit $s; member's copy still there: $([ -e "$MEM/bigfiles/broll/other.mov" ] && echo yes || echo no); it said: $said"
fi

# 14. Names that aren't UTF-8 are left alone; the pass goes on around them.
odd=$(printf 'odd-\377')
big "$MEM/doc/$odd.bin" 2000000
big "$MEM/bigfiles/odd/$odd.mov" 2000000
big "$MEM/doc/plain.bin" 2000000
bf pass; s=$?
if [ $s = 0 ] && [ -L "$MEM/doc/plain.bin" ] && [ -f "$MEM/bigfiles/doc/plain.bin" ] &&
   [ -f "$MEM/doc/$odd.bin" ] && [ ! -L "$MEM/doc/$odd.bin" ] && [ -f "$MEM/bigfiles/odd/$odd.mov" ] &&
   [ ! -e "$MEM/bigfiles/doc/$odd.bin" ] && ! grep -q odd "$LIST"; then
    ok "14. pass exits 0, sweeps an ordinary big file, and leaves two files with non-UTF-8 names where they were, without lines"
else
    fail "14. pass exit $s; lines: $(lines | tr '\n' ' '); doc/: $(\ls "$MEM/doc" | tr '\n' ' ')"
fi
rm -f "$MEM/doc/$odd.bin" "$MEM/bigfiles/odd/$odd.mov"; rmdir "$MEM/bigfiles/odd"

# 15. The counts: status's total is what the hub has in the big files'
# folder, which is that folder's globalFiles; the documents' folder counts
# only the documents.
settle "before counting (15)"
total=$(bf status | jq .total)
big_global=$(field member $B .globalFiles)
docs_global=$(field member $D .globalFiles)
hub_big=$(cd "$HUB/bigfiles" && find . -path ./.stfolder -prune -o -type f ! -iname claude.md ! -name .stignore -print | wc -l)
hub_docs=$(find "$HUB/doc" -type f | wc -l)
echo "   15: status total $total; the member's globalFiles: big files $big_global, documents $docs_global; the hub has $hub_big files under bigfiles/, $hub_docs in doc/"
case "$total$big_global$docs_global" in
    *[!0-9]*) number=no ;;
    *) number=yes; [ -n "$total" ] && [ -n "$big_global" ] && [ -n "$docs_global" ] || number=no ;;
esac
if [ $number = no ]; then
    fail "15. not whole numbers: status total '$total', globalFiles '$big_global' and '$docs_global'"
elif [ "$total" = "$hub_big" ] && [ "$big_global" = "$hub_big" ] && [ "$docs_global" = "$hub_docs" ]; then
    ok "15. status's total and the big files' folder's globalFiles are the hub's big files; the documents' globalFiles its documents"
else
    fail "15. status total $total, globalFiles $big_global (big files) and $docs_global (documents); hub: $hub_big big files, $hub_docs documents"
fi

# 17 to 19. A big file arriving slowly: the member's receiving is held to
# 300 KiB/s, and the file is big enough to take minutes, so that each check
# runs while it is still on its way.
X=bigfiles/xfer/big.mov XSIZE=80000000
SECOND=bigfiles/xfer/second.mov THIRD=bigfiles/xfer/third.mov
PART=$MEM/bigfiles/xfer/.syncthing.big.mov.tmp   # Syncthing's partial file
big "$HUB/$THIRD" 2000000
big "$HUB/$SECOND" 500000
settle "for the transfer's other files (17)"
bf sync "$THIRD" >/dev/null
settle "with the third file here (17)"
cmp -s "$HUB/$THIRD" "$MEM/$THIRD" || fail "17. the third file didn't arrive before the transfer"
api member PATCH config/options -f -o /dev/null -d '{"maxRecvKbps": 300, "limitBandwidthInLan": true}' ||
    fail "17. the member doesn't take a limit on receiving"
big "$HUB/$X" $XSIZE
scan hub $B
indexed() { [ "$(api member GET "db/file?folder=$B&file=${X#bigfiles/}" | jq -r .global.size 2>/dev/null)" = $XSIZE ]; }
i=0; until indexed || [ $i -gt 60 ]; do i=$((i + 1)); sleep 0.5; done
indexed || fail "17. the big file wasn't in the member's index after 30 seconds"
bf sync "$X" >/dev/null
began=$(date +%s)
xstate() { bf list --json | jq -r --arg p "$X" '.files[] | select(.path == $p) | "\(.state) \(.percent)"'; }
partial() { stat -c '%s bytes, %b blocks of %B' "$PART" 2>/dev/null || echo "no partial file"; }
occupied() { # the bytes the partial file takes up on disk
    local b u; b=$(stat -c %b "$PART" 2>/dev/null) u=$(stat -c %B "$PART" 2>/dev/null)
    echo $((${b:-0} * ${u:-0}))
}
running() { # running LABEL: whether the big file is still on its way; a FAIL if not
    case $(xstate) in fetching*) return 0 ;; esac
    fail "$1: the transfer had ended before the check ran ($(xstate)), so it shows nothing"
    return 1
}

# 17. Commands while it transfers. list: the percentage climbs, short of 100.
i=0 x=
while [ $i -lt 60 ]; do
    x=$(xstate)
    case $x in "fetching 0"|"") ;; fetching*) break ;; esac
    i=$((i + 1)); sleep 0.5
done
p1=${x#* } seen1=$(partial)
sleep 8
x=$(xstate); p2=${x#* } seen2=$(partial)
echo "   17: list said ${p1}% and then ${p2}%, 8 seconds apart; the partial file: $seen1, then $seen2"
case "$p1$p2" in ""|*[!0-9]*) p1=0 p2=0 ;; esac
if [ "${x%% *}" = fetching ] && [ "$p1" -gt 0 ] && [ "$p2" -gt "$p1" ] && [ "$p2" -lt 100 ]; then
    ok "17. during a transfer list --json shows it fetching, at ${p1}% and then ${p2}%"
else
    fail "17. during a transfer list --json gave '$x' after ${p1}%"
fi
# sync of a second file is taken, and says it waits.
if running "17. sync during a transfer"; then
    said=$(bf sync "$SECOND" 2>&1); s=$?
    want="Fetching 1 file, 500 KB. tv sync shows progress.
It starts after the transfer that's running now."
    if [ $s = 0 ] && [ "$said" = "$want" ] && has_line '!/xfer/second.mov'; then
        ok "17. sync of a second file during a transfer exits 0 and says it starts after"
    else
        fail "17. sync during a transfer exit $s; lines: $(lines | tr '\n' ' '); it said: $said"
    fi
fi
# unsync of a file already here is refused at once, and keeps it.
if running "17. unsync during a transfer"; then
    t=$(date +%s); said=$(bf unsync "$THIRD" 2>&1); s=$?; took=$(($(date +%s) - t))
    want="A big file is being transferred, so nothing can be removed just now. tv sync shows when it's done."
    if [ $s = 1 ] && [ "$said" = "$want" ] && [ $took -le 3 ] && cmp -s "$HUB/$THIRD" "$MEM/$THIRD" &&
       has_line '!/xfer/third.mov'; then
        ok "17. unsync during a transfer exits 1 in ${took}s, says why, and keeps the file and its line"
    else
        fail "17. unsync during a transfer exit $s after ${took}s; still here: $(cmp -s "$HUB/$THIRD" "$MEM/$THIRD" && echo yes || echo no); lines: $(lines | tr '\n' ' '); it said: $said"
    fi
fi
# pass gives a new file its line.
if running "17. pass during a transfer"; then
    big "$MEM/bigfiles/xfer/mine.mov" 1000000
    t=$(date +%s); bf pass; s=$?; took=$(($(date +%s) - t))
    if [ $s = 0 ] && has_line '!/xfer/mine.mov'; then
        ok "17. pass during a transfer exits 0 in ${took}s and gives a new file its line"
    else
        fail "17. pass during a transfer exit $s after ${took}s; lines: $(lines | tr '\n' ' ')"
    fi
fi
# status: what's to come is the big file less what has arrived, and the
# second file, not yet begun. What has arrived is measured before and
# after, so a block that arrives meanwhile can't make it wrong.
if running "17. status during a transfer"; then
    a1=$(occupied); out=$(bf status); s=$?; a2=$(occupied)
    nb=$(printf '%s' "$out" | jq .need_bytes) nf=$(printf '%s' "$out" | jq .need_files)
    hi=$((XSIZE - a1 + 500000)) lo=$((XSIZE - a2 + 500000))
    echo "   17: status's need_bytes $nb (between $lo and $hi), need_files $nf"
    case "$nb$nf" in ""|*[!0-9]*) nb=-1 ;; esac
    if [ $s = 0 ] && [ "$nb" -ge "$lo" ] && [ "$nb" -le "$hi" ] && [ "$nb" -lt $XSIZE ] && [ "$nf" = 2 ]; then
        ok "17. status during a transfer counts 2 files to come, $nb bytes, less than the big file"
    else
        fail "17. status during a transfer exit $s: $out"
    fi
fi

# 18. Documents cross both ways while it transfers.
if running "18. documents during a transfer"; then
    echo "from the hub" > "$HUB/doc/during-hub.md"
    echo "from the member" > "$MEM/doc/during-member.md"
    t0=$(date +%s) made=$(xstate)
    scan hub $D; scan member $D
    to_member= to_hub= while_member= while_hub=
    while [ $(($(date +%s) - t0)) -lt 150 ] && { [ -z "$to_member" ] || [ -z "$to_hub" ]; }; do
        sleep 1
        # Arrived, and then still transferring: so it arrived during the transfer.
        if [ -z "$to_member" ] && cmp -s "$HUB/doc/during-hub.md" "$MEM/doc/during-hub.md"; then
            to_member=$(($(date +%s) - t0)) while_member=$(xstate)
        fi
        if [ -z "$to_hub" ] && cmp -s "$MEM/doc/during-member.md" "$HUB/doc/during-member.md"; then
            to_hub=$(($(date +%s) - t0)) while_hub=$(xstate)
        fi
    done
    echo "   18: the transfer began $((t0 - began))s before the documents, made at ($made); the hub's reached the member after ${to_member:-?}s (the big file then: ${while_member:-?}), the member's the hub after ${to_hub:-?}s (${while_hub:-?})"
    # Each arrived while the big file was fetching, and further on than when
    # the documents were made: a stalled transfer is fetching too.
    p0=${made#fetching } pm=${while_member#fetching } ph=${while_hub#fetching }
    if [ "${made%% *}/${while_member%% *}/${while_hub%% *}" = fetching/fetching/fetching ] &&
       num "$p0" && num "$pm" && num "$ph" && [ "$pm" -gt "$p0" ] && [ "$ph" -gt "$p0" ]; then
        ok "18. documents cross both ways during a transfer that is moving: made at ${p0}%, to the member in ${to_member}s (${pm}%), to the hub in ${to_hub}s (${ph}%)"
    else
        fail "18. during a transfer (at ${made:-?} when the documents were made) the hub's document reached the member: ${to_member:-not in 150s} (big file: ${while_member:-}); the member's the hub: ${to_hub:-not in 150s} (big file: ${while_hub:-})"
    fi
fi
echo "   17-18: the big file is $(xstate), $(($(date +%s) - began))s after it began"
api member PATCH config/options -f -o /dev/null -d '{"maxRecvKbps": 0, "limitBandwidthInLan": false}' ||
    fail "19. the member's limit on receiving wasn't lifted"

# 19. Afterwards: everything arrives, and the third file can go.
i=0; until cmp -s "$HUB/$SECOND" "$MEM/$SECOND" || [ $i -gt 60 ]; do i=$((i + 1)); sleep 0.5; done
echo "   19: the second file arrived without a scan from this test: $(cmp -s "$HUB/$SECOND" "$MEM/$SECOND" && echo yes || echo no)"
settle "after the transfer (19)"
said=$(bf unsync "$THIRD" 2>&1); s=$?
if cmp -s "$HUB/$X" "$MEM/$X" && cmp -s "$HUB/$SECOND" "$MEM/$SECOND" && [ $s = 0 ] &&
   [ ! -e "$MEM/$THIRD" ] && [ -f "$HUB/$THIRD" ] && ! has_line '!/xfer/third.mov'; then
    ok "19. afterwards the big file and the second are here, and unsync of the third succeeds"
else
    fail "19. big file here: $(cmp -s "$HUB/$X" "$MEM/$X" && echo yes || echo no); second: $(cmp -s "$HUB/$SECOND" "$MEM/$SECOND" && echo yes || echo no); unsync exit $s; third still here: $([ -e "$MEM/$THIRD" ] && echo yes || echo no); it said: $said"
fi

# 20. A hub that doesn't share big files with the member: list and doctor
# say so, and the documents go on.
api hub GET "config/folders/$B" > "$W/big-folder.json"
jq --arg id "$member_id" '.devices |= map(select(.deviceID != $id))' "$W/big-folder.json" |
    api hub PUT "config/folders/$B" -f -o /dev/null -H 'Content-Type: application/json' -d @- ||
    fail "20. the hub doesn't take its big files' folder unshared"
remote() { api member GET "db/completion?folder=$B&device=$hub_id" | jq -r .remoteState; }
i=0; until [ "$(remote)" = notSharing ] || [ $i -gt 60 ]; do i=$((i + 1)); sleep 0.5; done
r=$(remote); [ "$r" = notSharing ] || fail "20. the member never saw the hub stop sharing big files: $r"
said=$(bf list 2>&1); s=$?
doctor=$(bf doctor | jq -r '"\(.status): \(.message)"')
# A big file made in doc/ isn't swept while the hub doesn't take big files.
U=doc/unshared.bin
big "$MEM/$U" 2000000
bf pass
unswept=no
[ -f "$MEM/$U" ] && [ ! -L "$MEM/$U" ] && [ ! -e "$MEM/bigfiles/$U" ] && ! has_line "!/$U" && unswept=yes
echo "written while big files aren't shared" > "$HUB/doc/unshared.md"
settle "with big files unshared (20)" $D
if [ $s = 0 ] && [ "$said" = "TVhome hasn't shared big files with this box yet." ]; then
    ok "20. with big files unshared, list says TVhome hasn't shared them"
else
    fail "20. with big files unshared, list exit $s said: $said"
fi
if [ "$doctor" = "warning: TVhome hasn't shared big files with this box yet. If you have only just updated, ask Danny." ]; then
    ok "20. with big files unshared, doctor warns of it"
else
    fail "20. with big files unshared, doctor said: $doctor"
fi
if cmp -s "$HUB/doc/unshared.md" "$MEM/doc/unshared.md"; then
    ok "20. with big files unshared, a new document still arrives"
else
    fail "20. with big files unshared, the new document didn't arrive: $(view member $D)"
fi
if [ $unswept = yes ]; then
    ok "20. with big files unshared, pass leaves a big file in doc/ where it is"
else
    fail "20. with big files unshared, pass moved $U: a symlink: $([ -L "$MEM/$U" ] && echo yes || echo no); lines: $(lines | tr '\n' ' ')"
fi
api hub PUT "config/folders/$B" -f -o /dev/null -H 'Content-Type: application/json' -d @"$W/big-folder.json" ||
    fail "20. the hub doesn't take its big files' folder shared again"
i=0; until [ "$(remote)" = valid ] || [ $i -gt 60 ]; do i=$((i + 1)); sleep 0.5; done
r=$(remote); [ "$r" = valid ] || fail "20. the member never saw the hub share big files again: $r"
# Once the two have settled, so the pass runs on a member that has caught
# up with the hub. A pass run straight after the first "valid" once swept
# nothing, which in the box the next pass would make up.
settle "with big files shared again (20)"
r=$(remote) t=$(date +%s); said=$(bf pass 2>&1); s=$? took=$(($(date +%s) - t))
settle "after the sweep (20)"
if [ -L "$MEM/$U" ] && [ "$(readlink "$MEM/$U")" = ../bigfiles/$U ] && has_line "!/$U" &&
   cmp -s "$MEM/bigfiles/$U" "$HUB/bigfiles/$U" && [ -L "$HUB/$U" ]; then
    ok "20. with big files shared again, pass sweeps it, and the hub has it under bigfiles/"
else
    fail "20. with big files shared again (seen as $r), pass exit $s after ${took}s said '$said'; the member's $U is a symlink: $([ -L "$MEM/$U" ] && echo yes || echo no); lines: $(lines | tr '\n' ' '); the hub has: $(cd "$HUB" && find doc/unshared.bin bigfiles/doc 2>/dev/null | tr '\n' ' ')"
fi

exit "$fails"
