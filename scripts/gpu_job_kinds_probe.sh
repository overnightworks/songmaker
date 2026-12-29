#!/usr/bin/env bash
# Proves on the real GPU that all five job kinds still work: generation,
# reference, repaint, cover and LoRA training, and then a generation with the
# voice just trained. It starts its own compose project (one acestep worker on
# the GPU, the web process, the music worker, Postgres and Redis), drives each
# kind through the API as a throwaway admin, and judges each by its outcome: a
# completed job, a take row whose mp3 and wav are served with its raw.wav beside
# them, a LoRA adapter fetched from the worker and released there, as the
# worker's log says, and adopted (status ready, its storage path holding the
# adapter's files), and nothing left in the worker's local output root. A take
# that reads a file (a reference, a repaint, a cover, the voice's adapter) also
# needs an input upload in the worker's log between its submit and its end, and
# the audio volume keeps no scratch directory for them. Before it tears the
# stack down it saves the GPU worker's log in a new temporary directory and
# prints where.
#
# Usage, run directly, not through probe-run:
#   scripts/gpu_job_kinds_probe.sh <deploy checkout>/vendor/acestep/checkpoints
# The script builds the images, starts the stack and waits until it is healthy on
# its own time, then runs only the drive under `probe-run -k 30 1700`. CAP 1700 +
# K 30 = 1730, within probe-run's 1830; K is the time the drive gets to stop after
# TERM. The teardown (`--profile gpu down -v --remove-orphans --rmi local`) runs
# in this script's trap after the drive, outside the cap; it was measured at about
# 2 s on the voices stack without the image removal, and a worker that still holds
# the GPU or the removal of the probe's images adds to it.
#
# Each run takes its own Compose project name and a free loopback port. The probe
# runs only while the card is free: before it builds or starts anything it reads
# `nvidia-smi` and refuses, naming each holder, while any process computes on the
# GPU (the live worker and speech included), or when nvidia-smi fails.
# The check and the start are not atomic: a holder that starts after the check is
# not guarded until platform's gpu:use switch exists (platform#521).
# The checkpoint directory is mounted read-only, so the probe cannot change the
# deploy's models. The script never touches the live project, port 8080 or an
# `.env`: every compose call reads an empty environment file instead of the
# checkout's `.env`, and every secret below is a throwaway.
#
# The exit code is the proof's: 0 only when all five kinds and the voice held and
# the teardown left nothing behind.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
PROBE_PORT="$("$SCRIPT_DIR/free_loopback_port.sh")"
PROJECT="songmaker-gpu-probe-$$"
WORKER_SERVICE=songmaker-acestep-worker-0
# Takes of 8 s and a LoRA of 5 epochs keep the whole proof well inside the cap.
TAKE_SECONDS=8
LORA_EPOCHS=5
JOB_TIMEOUT_SECONDS=420
LORA_TIMEOUT_SECONDS=900

usage() {
    echo "usage: $0 <checkpoints directory of the deploy checkout>" >&2
    exit 2
}

[[ $# -eq 1 ]] || usage
checkpoints="$1"
[[ -d "$checkpoints" ]] || { echo "not a directory: $checkpoints" >&2; usage; }
checkpoints="$(cd "$checkpoints" && pwd)"

refuse_while_any_process_holds_the_gpu() {
    local holders line pid rest
    if ! holders="$(nvidia-smi --query-compute-apps=pid,process_name,used_memory \
        --format=csv,noheader 2>&1)"; then
        echo "refusing to start: nvidia-smi failed, so the card cannot be shown free: $holders" >&2
        exit 3
    fi
    [[ -n "${holders//[[:space:]]/}" ]] || return 0
    while read -r line; do
        [[ -z "$line" ]] && continue
        pid="${line%%,*}"
        rest="${line#*, }"
        rest="${rest%, *}"
        echo "refusing to start: pid $pid (${rest%% *}) holds the GPU" >&2
    done <<<"$holders"
    exit 3
}
refuse_while_any_process_holds_the_gpu

WORK_DIR="$(mktemp -d)"
trap 'rm -rf "$WORK_DIR"' EXIT
secrets_env="$("$SCRIPT_DIR/write_throwaway_secrets.sh" "$WORK_DIR/secrets")"
mapfile -t secret_variables <<<"$secrets_env"
export "${secret_variables[@]}"
# Compose reads the checkout's `.env` unless it is handed another file.
: > "$WORK_DIR/empty.env"
unset COMPOSE_ENV_FILES

# Compose merges a volume by its container path: only the checkpoints entry changes.
cat > "$WORK_DIR/checkpoints-readonly.yml" <<'EOF'
services:
  songmaker-acestep-worker-0:
    volumes:
      - ${GPU_PROBE_CHECKPOINTS}:/opt/acestep/checkpoints:ro
EOF

export COMPOSE_PROJECT_NAME="$PROJECT"
export WEB_PORT="$PROBE_PORT"
export GPU_PROBE_CHECKPOINTS="$checkpoints"
export OIDC_ISSUER=https://keycloak.invalid/realms/gpu-probe
export PUBLIC_BASE_URL="http://localhost:$PROBE_PORT"
export LORA_TRAINING_EPOCHS="$LORA_EPOCHS"
export LORA_TRAINING_SAVE_EVERY_N_EPOCHS="$LORA_EPOCHS"

cd "$PROJECT_ROOT"
compose() {
    docker compose --env-file "$WORK_DIR/empty.env" \
        --project-directory . -f docker/docker-compose.test.yml \
        -f "$WORK_DIR/checkpoints-readonly.yml" "$@"
}
API_BASE="http://127.0.0.1:$PROBE_PORT"
cookie=""

teardown() {
    local status=$?
    trap - EXIT TERM
    local log_dir
    log_dir="$(mktemp -d)" &&
        compose --profile gpu logs --no-color "$WORKER_SERVICE" >"$log_dir/$WORKER_SERVICE.log" 2>&1 &&
        echo "the GPU worker's log: $log_dir/$WORKER_SERVICE.log" || status=1
    # The CI override puts the GPU and music services in the gpu profile; without
    # the profile, down leaves them running. The images it built go too: the
    # worker's alone is about 9 GB.
    compose --profile gpu down -v --remove-orphans --rmi local || status=1
    rm -rf "$WORK_DIR"
    local left
    left="$(docker ps -a -q --filter "label=com.docker.compose.project=$PROJECT")$(
        docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")"
    if [[ -n "$left" ]]; then
        echo "FAIL teardown: containers or volumes of $PROJECT remain" >&2
        status=1
    else
        echo "PROOF teardown: nothing of $PROJECT remains"
    fi
    exit "$status"
}
drive_pid=""
# The drive is stopped and awaited before the EXIT trap tears the stack down.
stop_drive() {
    if [[ -n "$drive_pid" ]]; then
        kill -TERM "$drive_pid" 2>/dev/null || true
        wait "$drive_pid" || true
    fi
    exit 143
}
trap teardown EXIT
trap stop_drive TERM

api() { # api METHOD PATH [curl args...]; the Origin passes the app's same-origin CSRF check
    local method="$1" path="$2"
    shift 2
    curl -fsS -X "$method" -b "$cookie" -H "Origin: $API_BASE" "$API_BASE$path" "$@"
}

api_json() { # api_json METHOD PATH JSON
    local method="$1" path="$2" json="$3"
    api "$method" "$path" -H 'Content-Type: application/json' -d "$json"
}

fail() {
    echo "FAIL $*" >&2
    exit 1
}

wait_for_job() { # wait_for_job JOB_ID LABEL
    local job="$1" label="$2" deadline=$((SECONDS + JOB_TIMEOUT_SECONDS)) status
    while ((SECONDS < deadline)); do
        status="$(api GET "/api/jobs/$job" | jq -r .status)"
        case "$status" in
            completed) return 0 ;;
            failed | partial | cancelled) fail "$label: job $job ended $status: $(api GET "/api/jobs/$job" | jq -c '{error,error_type}')" ;;
            *) ;; # queued or running: poll again
        esac
        sleep 5
    done
    fail "$label: job $job still $status after ${JOB_TIMEOUT_SECONDS}s"
}

newest_take() { # newest_take SONG_ID -> JSON of the song's newest generation
    local song="$1"
    api GET "/api/songs/$song" | jq -c '.generations | sort_by(.created_at) | last'
}

audio_file_exists() { # audio_file_exists RELATIVE_PATH: a non-empty file in the audio tree
    local relative="$1"
    compose exec -T songmaker-web sh -c 'test -s "$1"' _ "/app/data/audio/$relative"
}

prove_take() { # prove_take LABEL TAKE_JSON: an mp3 and a wav served, the raw.wav beside them
    local label="$1" take="$2" kind path size wav
    for kind in mp3_path wav_path; do
        path="$(jq -r ".$kind // empty" <<<"$take")"
        [[ -n "$path" ]] || fail "$label: take has no $kind"
        size="$(api GET "/audio/$path" | wc -c)"
        ((size > 1000)) || fail "$label: /audio/$path served only $size bytes"
    done
    wav="$(jq -r .wav_path <<<"$take")"
    audio_file_exists "${wav%.wav}.raw.wav" || fail "$label: no raw.wav beside $wav"
    echo "PROOF $label: take $(jq -r .id <<<"$take") with its mp3 and wav served and its raw.wav kept"
}

generate_kind() { # generate_kind LABEL PATH JSON SONG_ID
    local label="$1" path="$2" json="$3" song="$4" job
    job="$(api_json POST "$path" "$json" | jq -r .id)"
    wait_for_job "$job" "$label"
    prove_take "$label" "$(newest_take "$song")"
}

now() { date -u +%Y-%m-%dT%H:%M:%S.%NZ; }

# The worker's request lines carry the route's template and no task id or digest.
worker_requests() { # worker_requests SINCE ROUTE -> "METHOD STATUS" of each request to ROUTE since SINCE
    local since="$1" route="$2"
    compose logs --no-log-prefix --since "$since" "$WORKER_SERVICE" |
        jq -Rr --arg route "$route" 'fromjson? | objects
            | select(.event == "request.ended" and .route == $route)
            | "\(.method) \(.status)"'
}

generate_from_inputs() { # generate_from_inputs LABEL PATH JSON SONG_ID: a take that reads a file
    local label="$1" since requests
    since="$(now)"
    generate_kind "$@"
    requests="$(worker_requests "$since" '/inputs/{sha256}')"
    grep -qxF "PUT 204" <<<"$requests" \
        || fail "$label: the worker's log shows no input upload"
    echo "PROOF $label: its input was uploaded to the worker"
}

# The migrate service runs before the apps, as in e2e.yml: the stores first, then the apps.
compose --profile gpu up -d --wait postgres redis
compose --profile gpu up -d --build --wait \
    songmaker-web songmaker-music-worker "$WORKER_SERVICE"

drive() {
    echo "--- checkpoints read-only ---"
    if compose exec -T "$WORKER_SERVICE" sh -c 'touch /opt/acestep/checkpoints/.gpu-probe-write' 2>/dev/null; then
        fail "the worker could write into the checkpoint mount"
    fi
    echo "PROOF checkpoints: the worker cannot write into /opt/acestep/checkpoints"

    # The stack has no admin bootstrap: the seeding helper opens a database session
    # for a throwaway admin, signed as the app signs it.
    seeded="$(compose exec -T \
        -e 'SEED_SESSIONS_REQUEST={"seed":[{"username":"gpu-probe-admin","role":"admin"}]}' \
        songmaker-web /app/.venv/bin/python - < frontend/e2e/support/seed_sessions.py | tail -n 1)"
    cookie="$(jq -r '.[0] | "\(.session_cookie_name)=\(.session_cookie_value)"' <<<"$seeded")"
    # A fresh stack activates only songmaker's default model; the probe takes what it offers.
    model="$(api GET /api/settings/models | jq -r 'first.id // empty')"
    [[ -n "$model" ]] || fail "the stack offers no active model"

    album="$(api_json POST /api/albums '{"title":"gpu-probe album","artist":"gpu-probe"}' | jq -r .id)"
    song_body="$(jq -nc --arg album "$album" --argjson seconds "$TAKE_SECONDS" '{
        title: "gpu-probe song", album_id: $album, audio_duration: $seconds,
        lyrics: "[verse]\nla la la la\nla la la la", prompt: "calm piano, slow"}')"
    song="$(api_json POST /api/songs "$song_body" | jq -r .id)"
    generate_body="$(jq -nc --arg model "$model" '{count: 1, model: $model}')"

    # 1. Generation
    generate_kind generation "/api/songs/$song/generate" "$generate_body" "$song"
    source_take="$(newest_take "$song")"
    source_id="$(jq -r .id <<<"$source_take")"

    # 2. Reference: the first take, uploaded as the song's reference recording
    api GET "/audio/$(jq -r .wav_path <<<"$source_take")" -o "$WORK_DIR/reference.wav"
    reference="$(api POST /api/references -F "file=@$WORK_DIR/reference.wav;filename=reference.wav" | jq -r .id)"
    api_json PUT "/api/songs/$song" "$(jq -nc --arg id "$reference" '{reference_recording_id: $id}')" > /dev/null
    generate_from_inputs reference "/api/songs/$song/generate" "$generate_body" "$song"
    [[ "$(newest_take "$song" | jq -r '.reference.id // empty')" == "$reference" ]] \
        || fail "reference: the new take does not link the uploaded reference"
    echo "PROOF reference: the new take links reference $reference"

    # 3. Repaint the middle of the first take
    repaint_body="$(jq -nc --arg src "$source_id" --arg model "$model" '{
        src_generation_id: $src, repainting_start: 0.3, repainting_end: 0.6, count: 1, model: $model}')"
    generate_from_inputs repaint "/api/generations/$source_id/repaint" "$repaint_body" "$song"

    # 4. Cover of the first take
    cover_body="$(jq -nc --arg src "$source_id" --arg model "$model" '{
        src_generation_id: $src, count: 1, model: $model}')"
    generate_from_inputs cover "/api/generations/$source_id/cover" "$cover_body" "$song"

    # 5. LoRA training on three of the takes, then the adopted adapter
    voice="$(api_json POST /api/loras '{"name":"gpu-probe voice"}' | jq -r .id)"
    for take_id in $(api GET "/api/songs/$song" | jq -r '.generations | sort_by(.created_at) | .[:3][].id'); do
        api_json POST "/api/loras/$voice/samples/from-generation" \
            "$(jq -nc --arg id "$take_id" '{generation_id: $id}')" > /dev/null
    done
    # Every take is done: from here the worker answers for the training alone.
    submitted_after="$(now)"
    api_json POST "/api/loras/$voice/train" "$(jq -nc --arg model "$model" '{model: $model}')" > /dev/null
    lora_deadline=$((SECONDS + LORA_TIMEOUT_SECONDS))
    while ((SECONDS < lora_deadline)); do
        lora="$(api GET "/api/loras/$voice")"
        status="$(jq -r .status <<<"$lora")"
        [[ "$status" == ready ]] && break
        [[ "$status" == failed ]] && fail "lora: training failed: $(jq -c '{error}' <<<"$lora")"
        sleep 10
    done
    [[ "$(jq -r .status <<<"$lora")" == ready ]] || fail "lora: still $status after ${LORA_TIMEOUT_SECONDS}s"
    # A trained adapter is adopted as its storage path (jobs/lora_training.py, _mark_lora_ready).
    storage="$(jq -r '.storage_path // empty' <<<"$lora")"
    [[ -n "$storage" ]] || fail "lora: ready without a storage path"
    compose exec -T songmaker-web sh -c 'test -n "$(ls -A "$1")"' _ "/app/data/audio/$storage" \
        || fail "lora: no adapter files under $storage"
    echo "PROOF lora: voice $voice ready with its adapter adopted ($storage)"
    result_requests="$(worker_requests "$submitted_after" '/tasks/{task_id}/result')"
    for request in "GET 200" "DELETE 204"; do
        grep -qxF "$request" <<<"$result_requests" \
            || fail "lora: the worker's log shows no $request of the training's result"
    done
    echo "PROOF lora: the adapter was fetched from the worker and released there"

    # 6. A take with the voice just trained, on a song without a reference: the adapter
    # is the only file it reads, so an upload here is the adapter's.
    voiced_song="$(api_json POST /api/songs "$(jq -c --arg voice "$voice" \
        '.title = "gpu-probe voiced song" | .generation_params = {user_lora_id: $voice}' \
        <<<"$song_body")" | jq -r .id)"
    generate_from_inputs voice "/api/songs/$voiced_song/generate" "$generate_body" "$voiced_song"

    echo "--- no input scratch on the shared volume ---"
    compose exec -T songmaker-web sh -c 'test -d /app/data/audio && ! test -e /app/data/audio/.tmp' \
        || fail "inputs: the shared audio volume holds .tmp or cannot be read"
    echo "PROOF inputs: no .tmp under the shared audio volume"

    echo "--- nothing on the shared volume from the worker ---"
    # A missing audio volume or a failed listing fails here instead of reading as no take.
    compose exec -T songmaker-web sh -c \
        'set -eu; test -d /app/data/audio; test -d "$1" || exit 0; listing=$(ls -A "$1"); case "$listing" in *.wav*) exit 1 ;; *) ;; esac' \
        _ /app/data/audio/worker_output \
        || fail "generation: the shared audio volume's worker_output holds a take or cannot be read"
    echo "PROOF output: no take under the shared audio volume's worker_output"
    # An unset root, a missing one or a failed listing fails here instead of reading as empty.
    compose exec -T "$WORKER_SERVICE" sh -c \
        'set -eu; test -d "$AUDIO_OUTPUT_DIR"; listing=$(ls -A "$AUDIO_OUTPUT_DIR"); test -z "$listing"' \
        || fail "generation: the worker's local output root is not readable as empty"
    echo "PROOF output: the worker's local output root is empty"
    echo "PROOF all five job kinds and the trained voice held"
}

export API_BASE WORK_DIR PROJECT WORKER_SERVICE TAKE_SECONDS JOB_TIMEOUT_SECONDS LORA_TIMEOUT_SECONDS
export -f compose api api_json fail wait_for_job newest_take audio_file_exists prove_take generate_kind \
    now worker_requests generate_from_inputs drive
probe-run -k 30 1700 bash -c 'set -euo pipefail; drive' &
drive_pid=$!
wait "$drive_pid"
