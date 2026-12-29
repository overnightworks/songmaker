#!/usr/bin/env bash
# Boots and removes the test stack, for CI and for a local browser run
# (docs/runbooks/e2e-local.md).
#
#   env DIR    writes the throwaway secret files into DIR and prints every NAME=VALUE the
#              stack and the specs need, built from WEB_PORT
#   stores     starts PostgreSQL and Redis
#   apps       builds and starts the web app and the music worker
#   down       removes the stack, its volumes and the images it built
#   run [--voices] COMMAND...
#              boots a stack of its own on a free loopback port, runs COMMAND against it from the
#              repository root and removes the stack; --voices adds the fake training worker
#
# env, stores, apps and down act on the caller's Compose project. CI calls them one by one, because
# it proves the migration before the apps start and reads the logs before the removal.
#
# Run `run` directly, not through probe-run: it builds the images, starts the stack and waits until
# it is healthy on its own time, then runs only COMMAND under `probe-run -k 30 1700`. CAP 1700 + K
# 30 = 1730, within probe-run's 1830; K is the time the drive gets to stop after TERM. The removal
# runs in this script's trap after the drive, outside the cap; it was measured at about 2 s without
# the image removal.
#
# The exit code of `run` is COMMAND's; a failed build or start exits non-zero, prints the services'
# logs and still removes the stack.

set -euo pipefail
# A failing command inside $(...) ends the run; bash drops errexit there otherwise.
shopt -s inherit_errexit

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

compose=(docker compose --project-directory . -f docker/docker-compose.test.yml)
app_services=(songmaker-music-worker songmaker-web)

usage() {
    echo "usage: $0 env DIR | stores | apps | down | run [--voices] COMMAND..." >&2
    exit 2
}

fail() {
    echo "e2e_stack: $1" >&2
    exit 1
}

# Every long step is a child that is waited for, so a signal reaches the trap while it runs.
child=""
await() {
    local status=0
    "$@" <&0 &
    child=$!
    wait "$child" || status=$?
    child=""
    return "$status"
}

stop() {
    local exit_status="$1"
    # PIPE too: bash reports the killed child on stderr, which may be a closed pipe.
    trap '' INT TERM HUP PIPE
    if [[ -n $child ]]; then
        kill -TERM "$child" 2>/dev/null || true
        wait "$child" || true
    fi
    exit "$exit_status"
}
trap 'stop 129' HUP
trap 'stop 130' INT
trap 'stop 143' TERM

print_environment() {
    local secrets_environment
    : "${WEB_PORT:?WEB_PORT must be set}"
    secrets_environment="$("$SCRIPT_DIR/write_throwaway_secrets.sh" "$1")"
    echo "$secrets_environment"
    # The admin account the seeding helper creates (frontend/e2e/support/seed_sessions.py).
    echo "E2E_ADMIN_USERNAME=e2e-ci-admin"
    # No identity provider runs in this stack: web boots without reaching the issuer, and the
    # specs stub whatever leaves the app's origin.
    echo "OIDC_ISSUER=https://keycloak.invalid/realms/e2e"
    # Share links need a public address; no proxy stands in front of this stack.
    echo "PUBLIC_BASE_URL=http://localhost:$WEB_PORT"
    echo "E2E_BASE_URL=http://localhost:$WEB_PORT"
}

# The stack has no restart policy, so the apps start only once the stores are healthy.
start_stores() {
    await "${compose[@]}" up -d --wait postgres redis
}

start_apps() {
    await "${compose[@]}" up -d --build --wait "${app_services[@]}"
}

# Without its profile, down leaves a profile's service running. --rmi local removes the built images.
# Compose handles INT and TERM even when it inherits them as ignored, so it runs in a session of
# its own, where a signal to the terminal's process group cannot cancel the removal. Its output
# goes to a file first: the caller's pipe may already be closed, and SIGPIPE would kill Compose.
remove_stack() {
    local log status=0
    log="$(mktemp)"
    await setsid --wait "${compose[@]}" --profile gpu --profile webkit down -v --remove-orphans --rmi local >"$log" 2>&1 || status=$?
    cat "$log" || true
    rm -f "$log"
    return "$status"
}

secrets_dir=""
stack_started=""
end_run() {
    local status=$?
    # PIPE too: a closed output pipe must not end this shell before the secrets are removed.
    trap '' INT TERM HUP PIPE
    if [[ -n $stack_started ]] && ! remove_stack; then
        echo "e2e_stack: the removal failed; project $COMPOSE_PROJECT_NAME may still be up" >&2 || true
        ((status)) || status=1
    fi
    rm -rf "$secrets_dir"
    exit "$status"
}

run() {
    if [[ ${1:-} == --voices ]]; then
        shift
        compose+=(-f docker/docker-compose.e2e-voices.yml)
        app_services+=(songmaker-voices-e2e-worker)
        export E2E_VOICES_STACK=1
    fi
    (($#)) || usage
    command -v probe-run >/dev/null || fail "probe-run is not on PATH; the command runs only under it"

    local stack_environment stack_variables
    WEB_PORT="$("$SCRIPT_DIR/free_loopback_port.sh")"
    [[ $WEB_PORT != 8080 ]] || fail "8080 is the live stack's port; run again"
    export WEB_PORT COMPOSE_PROJECT_NAME="songmaker-e2e-$$"
    trap end_run EXIT
    secrets_dir="$(mktemp -d)"
    stack_environment="$(print_environment "$secrets_dir")"
    mapfile -t stack_variables <<<"$stack_environment"
    export "${stack_variables[@]}"

    # A process id repeats, and a stack left under this name is not this run's to remove.
    local project_label="label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" taken
    taken="$(docker ps --all --quiet --filter "$project_label")"
    taken+="$(docker volume ls --quiet --filter "$project_label")"
    [[ -z $taken ]] || fail "project $COMPOSE_PROJECT_NAME already exists; run again"

    stack_started=1
    if ! { start_stores && start_apps; }; then
        # Compose names only the service that failed; the removal takes its log with it.
        await "${compose[@]}" logs --no-color || true
        exit 1
    fi
    await probe-run -k 30 1700 "$@"
}

verb="${1:-}"
(($#)) && shift
case "$verb" in
    env)
        (($# == 1)) || usage
        print_environment "$1"
        ;;
    stores)
        (($# == 0)) || usage
        start_stores
        ;;
    apps)
        (($# == 0)) || usage
        start_apps
        ;;
    down)
        (($# == 0)) || usage
        remove_stack
        ;;
    run) run "$@" ;;
    *) usage ;;
esac
