#!/bin/sh
# Builds the image and follows the demo in docs/docker-compose.md, then replaces the container and checks that the
# queue and the output are still there. It needs Docker, and it deletes the demo's volume when it ends.
set -eu
cd "$(dirname "$0")/../compose"
# Only the demo's settings and no keys, whatever your .env and shell say, so a test never deploys your repo
export COMPOSE_PROJECT_NAME=novare-test NOVARE_IMAGE=novare:test TZ=
export NOVARE_CONFIG="$PWD/config"
NOVARE_SSH=$(mktemp -d)
export NOVARE_SSH

compose() { docker compose --env-file /dev/null --profile web "$@"; }
novare() { compose exec -T novare novare "$@"; }
finish() {
    status=$?
    [ "$status" -eq 0 ] || compose logs || true
    compose down --volumes || true
    docker image rm "$NOVARE_IMAGE" || true
    rmdir "$NOVARE_SSH" || true
}
trap finish EXIT

wait_for() { # What to look for, then the command whose output has it
    text=$1
    shift
    tries=0
    until "$@" 2>&1 | grep -qF -- "$text"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 60 ]; then
            echo "Never saw: $text" >&2
            return 1
        fi
        sleep 1
    done
}

compose build novare
compose run --rm -T --entrypoint sh novare /usr/local/share/novare/demo.sh create
test "$(compose run --rm -T --entrypoint id novare -u)" = 1000
compose up -d
wait_for "counts as already deployed" compose logs novare
novare resume
compose exec -T novare sh /usr/local/share/novare/demo.sh change
wait_for "needs your approval" novare status
compose exec -T -e LOGNAME=tester novare novare approve 1
wait_for "Run #1 done." compose logs novare
compose exec -T novare grep -qx "release 2" /var/lib/novare/deployed
wait_for "demo.example.com" curl --silent --fail http://127.0.0.1:8731/runs/1

compose up -d --force-recreate
wait_for "#1 done" novare history
wait_for "PLAY RECAP" novare log 1
wait_for "Watching the main branch." compose logs novare
