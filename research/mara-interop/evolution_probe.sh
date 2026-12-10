#!/usr/bin/env bash
# Bounded Ouroboros startup and campaign-admission probe; never mount live data.
# Usage: bash evolution_probe.sh /pinned/ouroboros /absolute/venv fresh-output-directory
set -euo pipefail
checkout=$(realpath "$1")
venv=$(realpath "$2")
out=$(realpath -m "$3")
pin=06b34e2479846de1d1a5bb360582d023d98a89b4
test "$(git -C "$checkout" rev-parse HEAD)" = "$pin"
test -z "$(git -C "$checkout" status --porcelain --untracked-files=no)"
mkdir "$out"
mkdir "$out/home" "$out/data"

set +e
bwrap --unshare-all --die-with-parent --ro-bind /usr /usr \
    --symlink usr/bin /bin --symlink usr/lib /lib --symlink usr/lib64 /lib64 \
    --dev /dev --proc /proc --tmpfs /tmp --ro-bind "$checkout" /checkout \
    --ro-bind "$venv" /venv --bind "$out" /experiment --clearenv --setenv PATH /usr/bin \
    --setenv HOME /experiment/home --setenv OUROBOROS_DATA_DIR /experiment/data \
    --chdir /checkout /usr/bin/timeout 45 /usr/bin/sh -c '
        /venv/bin/python -u -m ouroboros.cli server --host 127.0.0.1 --port 18784 --no-ui \
            > /experiment/server.log 2>&1 &
        server=$!
        trap "kill $server 2>/dev/null || true" EXIT
        command_status=2
        for attempt in 1 2 3 4 5; do
            /venv/bin/python -m ouroboros.cli --url http://127.0.0.1:18784 evolve start \
                "In the isolated synthetic checkout only, improve the wording of one existing test comment and stop"
            command_status=$?
            test "$command_status" -ne 0 || break
            kill -0 "$server" 2>/dev/null || break
            sleep 3
        done
        cat /experiment/server.log
        exit "$command_status"
    ' > "$out/cli.log" 2>&1
status=$?
set -e
git -C "$checkout" rev-parse HEAD > "$out/checkout-after.txt"
git -C "$checkout" status --porcelain --untracked-files=no > "$out/tracked-diff-after.txt"
printf '%s\n' "$status" > "$out/probe-exit.txt"
cat "$out/cli.log"
exit "$status"
