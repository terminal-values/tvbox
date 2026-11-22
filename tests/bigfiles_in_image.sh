#!/bin/sh
# Big files against real Syncthing, inside tvbox:dev (bigfiles_sync_test.sh
# starts it). Two Syncthings on localhost: "hub", standing in for TVhome,
# and "member", a member's box, which tvbox-bigfiles drives. The unit tests
# (test_bigfiles.py) use a fake Syncthing; this checks the real one behaves
# as the fake does. Everything is made in a temporary directory on the
# container's own disk. The exit status is the number of failed checks.
fails=0
ok()   { echo "ok: $*"; }
fail() { echo "FAIL: $*"; fails=$((fails + 1)); }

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
dir()   { case $1 in hub) echo "$HUB" ;; member) echo "$MEM" ;; esac; }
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

# The hub shares documents and big files; the member has the box's rules,
# made as the box makes them.
mkdir -p "$HUB/.stfolder" "$MEM/.stfolder" "$W/state"
printf '(?i)CLAUDE.md\n!/doc\n!/bigfiles\n*\n' > "$HUB/.stignore"
cp /etc/tvbox/stignore "$MEM/.stignore"
export TVBOX_API="http://127.0.0.1:$(gport member)" TVBOX_ST="$W/member-home" \
    TVBOX_INSIDE="$MEM" TVBOX_STATE="$W/state" TVBOX_ENV="$W/tvhome.env" \
    TVBOX_BIG_BYTES=1000000 TVBOX_SETTLE=0 TVBOX_WAIT=30
tvbox-bigfiles tidy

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
    api "$n" POST config/devices -f -o /dev/null \
        -d "{\"deviceID\":\"$oid\",\"name\":\"$o\",\"addresses\":[\"tcp://127.0.0.1:$(sport "$o")\"]}" ||
        fail "$n doesn't take $o's device"
    api "$n" POST config/folders -f -o /dev/null \
        -d "{\"id\":\"terminalvalues\",\"path\":\"$(dir "$n")\",\"fsWatcherEnabled\":false,\"rescanIntervalS\":3600,\"ignorePerms\":true,\"devices\":[{\"deviceID\":\"$oid\"}]}" ||
        fail "$n doesn't take the folder"
done

field() { # field NAME JQ: from NAME's db/status
    api "$1" GET "db/status?folder=terminalvalues" | jq -r "$2"
}
scan() { api "$1" POST "db/scan?folder=terminalvalues" >/dev/null; }
# NAME's state, what it needs, its own index's sequence, and the sequence
# of the other's index it has, then whether it has heard from the other.
view() {
    local o oid; o=$(other "$1"); eval "oid=\$${o}_id"
    printf '%s %s\n' "$(field "$1" "\"\(.state) \(.needTotalItems) \(.sequence) \(.remoteSequence[\"$oid\"] // -1)\"")" \
        "$(api "$1" GET "db/completion?folder=terminalvalues&device=$oid" | jq -r .remoteState)"
}
# settle WHAT: scan both, then wait until both are idle with nothing
# needed, each has the other's latest index, three looks running. If they
# never get there, what follows would be checked mid-transfer: a FAIL.
settle() {
    local what="$1"
    scan hub; scan member
    good=0 i=0
    while [ $good -lt 3 ] && [ $i -lt 240 ]; do
        sleep 0.5; i=$((i + 1))
        set -- $(view hub) $(view member)
        if [ "$1 $2 $5 $6" = "idle 0 valid idle" ] && [ "$7 ${10}" = "0 valid" ] &&
           [ "$3" = "$9" ] && [ "$8" = "$4" ]; then
            good=$((good + 1))
        else
            good=0
        fi
    done
    [ $good -ge 3 ] || fail "never settled $what: hub $(view hub); member $(view member)"
}
big() { # big PATH [BYTES]: a file of random bytes
    mkdir -p "$(dirname "$1")"; head -c "${2:-3000000}" /dev/urandom > "$1"
}
bf() { tvbox-bigfiles "$@"; }
lines() { cat "$MEM/.stignore-bigfiles"; }
has_line() { grep -qxF -- "$1" "$MEM/.stignore-bigfiles"; }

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
# only with a hub that would take a CLAUDE.md, and offers its own.
printf '!/doc\n!/bigfiles\n*\n' > "$HUB/.stignore"
echo "member's instructions" > "$MEM/bigfiles/review/sub/CLAUDE.md"
bf pass
settle "with a hub that takes CLAUDE.md (4)"
if ! grep -qi claude "$MEM/.stignore-bigfiles" && [ ! -e "$HUB/bigfiles/review/sub/CLAUDE.md" ] &&
   [ ! -e "$MEM/bigfiles/review/CLAUDE.md" ]; then
    ok "4. a CLAUDE.md in a synced directory gets no line and goes neither way, by the member's rules"
else
    fail "4. with a hub that takes CLAUDE.md: lines $(lines | tr '\n' ' '); on the hub: $(cd "$HUB" && find bigfiles/review -iname claude.md | tr '\n' ' '); on the member: $(cd "$MEM" && find bigfiles/review -iname claude.md | tr '\n' ' ')"
fi
printf '(?i)CLAUDE.md\n!/doc\n!/bigfiles\n*\n' > "$HUB/.stignore"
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
line_gone=yes; grep -q 'take 2' "$MEM/.stignore-bigfiles" && line_gone=no
copy_gone=yes; [ -e "$MEM/$TAKE" ] && copy_gone=no
if [ $s = 0 ] && [ $line_gone = yes ] && [ $copy_gone = yes ] && [ -f "$HUB/$TAKE" ]; then
    ok "16. after unsync the line is gone, the member's copy is gone, and the hub still has it"
else
    fail "16. unsync exit $s; line gone: $line_gone; member's copy gone: $copy_gone; lines: $(lines | tr '\n' ' '); it said: $said"
fi
settle "after unsync (6)"; settle "after unsync, again (6)"
if [ ! -e "$MEM/$TAKE" ] && [ -f "$HUB/$TAKE" ] && ! grep -q 'take 2' "$MEM/.stignore-bigfiles"; then
    ok "6. an unsynced file stays gone from the member after two settles, and stays on the hub"
else
    fail "6. after two settles: member has it: $([ -e "$MEM/$TAKE" ] && echo yes || echo no); hub has it: $([ -f "$HUB/$TAKE" ] && echo yes || echo no)"
fi

# 7. With the hub away, unsync of a file only the member has is refused.
stop hub
big "$MEM/bigfiles/new/two.mov" 1500000
bf pass
said=$(bf unsync bigfiles/new/two.mov 2>&1); s=$?
if [ $s = 1 ] && [ -f "$MEM/bigfiles/new/two.mov" ] && has_line '!/bigfiles/new/two.mov'; then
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
   [ ! -e "$MEM/bigfiles/doc/hub.bin" ] && ! has_line '!/bigfiles/doc/hub.bin' && [ ! -L "$HUB/doc/hub.bin" ]; then
    ok "9. a big file the hub made in doc/ isn't swept by the member"
else
    fail "9. arrived: $arrived; member's doc/hub.bin is a symlink: $([ -L "$MEM/doc/hub.bin" ] && echo yes || echo no); lines: $(lines | tr '\n' ' ')"
fi

# 10. Without .stignore-bigfiles the folder stops; tidy brings it back.
cp "$MEM/.stignore-bigfiles" "$W/saved-lines"
rm -f "$MEM/.stignore-bigfiles"
scan member
i=0; until [ "$(field member .state)" = error ] || [ $i -gt 40 ]; do i=$((i + 1)); sleep 0.5; done
stopped=$(field member '"\(.state): \(.error)"')
bf tidy
scan member
i=0; until [ "$(field member .state)" = idle ] || [ $i -gt 40 ]; do i=$((i + 1)); sleep 0.5; done
back=$(field member '"\(.state)\(.error)"')
case $stopped in
    error:*) if [ "$back" = idle ]; then
                 ok "10. without .stignore-bigfiles the folder is in error ($stopped); tidy and a scan bring it back"
             else
                 fail "10. after tidy and a scan the folder is $back"
             fi ;;
    *) fail "10. without .stignore-bigfiles the folder is '$stopped', not in error" ;;
esac
cp "$W/saved-lines" "$MEM/.stignore-bigfiles"   # as it was, for what follows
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
   has_line '!/bigfiles/broll/other.mov' && [ "$unedited" != missing ] && [ "$hub_now" = "$unedited" ]; then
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
   [ ! -e "$MEM/bigfiles/doc/$odd.bin" ] && ! grep -q odd "$MEM/.stignore-bigfiles"; then
    ok "14. pass exits 0, sweeps an ordinary big file, and leaves two files with non-UTF-8 names where they were, without lines"
else
    fail "14. pass exit $s; lines: $(lines | tr '\n' ' '); doc/: $(\ls "$MEM/doc" | tr '\n' ' ')"
fi
rm -f "$MEM/doc/$odd.bin" "$MEM/bigfiles/odd/$odd.mov"; rmdir "$MEM/bigfiles/odd"

# 15. The count tv status subtracts: what's under bigfiles/, out of Syncthing's
# globalFiles, leaves the documents.
settle "before counting (15)"
total=$(bf status | jq .total)
global=$(field member .globalFiles)
hub_big=$(find "$HUB/bigfiles" -type f ! -iname claude.md | wc -l)
hub_docs=$(find "$HUB/doc" -type f | wc -l)
echo "   15: status total $total, member's globalFiles $global; the hub has $hub_big files under bigfiles/, $hub_docs in doc/"
case "$total$global" in
    *[!0-9]*) number=no ;;
    *) number=yes; [ -n "$total" ] && [ -n "$global" ] || number=no ;;
esac
if [ $number = no ]; then
    fail "15. not whole numbers: status total '$total', globalFiles '$global'"
elif [ "$total" = "$hub_big" ] && [ $((global - total)) = "$hub_docs" ]; then
    ok "15. status's total is the hub's big files, and globalFiles less it the hub's documents"
else
    fail "15. status total $total, globalFiles $global; hub: $hub_big big files, $hub_docs documents"
fi

exit "$fails"
