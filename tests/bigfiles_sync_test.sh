#!/bin/sh
# Big files against two real Syncthings: runs bigfiles_in_image.sh in a
# throwaway container from tvbox:dev (image_test.sh builds it), with tests/
# mounted read-only. The exit status is the number of failed checks. It
# takes several minutes: some checks run during a transfer held to 300 KiB/s.
cd "$(dirname "$0")/.." || exit 1
RT=${TV_RUNTIME:-container}
IMAGE=tvbox:dev
NAME=tvbox-bigfiles-test
cleanup() {
    $RT rm -f "$NAME" >/dev/null 2>&1 || $RT stop "$NAME" >/dev/null 2>&1
    $RT rm "$NAME" >/dev/null 2>&1
}
cleanup
trap cleanup EXIT
trap 'exit 130' INT TERM
# As a member's uid, not root, so the folder and the program share an owner.
$RT run --rm --name "$NAME" --user 1000:1000 -v "$PWD/tests:/tests:ro" \
    --entrypoint /bin/sh "$IMAGE" /tests/bigfiles_in_image.sh
