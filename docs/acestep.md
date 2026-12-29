# ACE-Step Integration

Upstream: [ACE-Step 1.5](https://github.com/ace-step/ACE-Step-1.5). The vendored submodule is pinned to `ae8abf2` on the fork branch `songmaker/vendor-2026-10-30`, which adds only the Python 3.14 lift (`requires-python` `<3.15` and its re-lock) to `songmaker/vendor-2026-08-24` (`924604f`). That line is based on upstream `main` at `14c0211` and folds in, as clean merges (no squashes), the focused patches tracked upstream as [#1091](https://github.com/ace-step/ACE-Step-1.5/pull/1091) (VRAM preflight opt-out), [#1092](https://github.com/ace-step/ACE-Step-1.5/pull/1092) (DiT param exposure), [#1300](https://github.com/ace-step/ACE-Step-1.5/pull/1300) (failure-cache carries `error`), and [#1301](https://github.com/ace-step/ACE-Step-1.5/pull/1301) (duration-aware LM/DiT VRAM reserve). It also folds in `fix/batch-reduction-surfaced` on `overnightworks/ACE-Step-1.5` (`requested_batch_size`/`delivered_batch_size` in the job result), not yet submitted upstream. The loose fix branches `fix/failure-cache-carries-error` and `fix/duration-aware-lm-reserve` still exist for their upstream PRs but are no longer tracked independently; sync by fast-forwarding `songmaker/vendor-2026-10-30`, the branch the submodule tracks.

## How Songmaker Uses ACE-Step

ACE-Step runs in the platform Deployment `acestep-worker` (`apps/songmaker/acestep-worker.yaml` in the platform repository); the test stack runs one `acestep-worker-N` per GPU. Each
worker hosts a FastAPI wrapper (`src/songmaker_acestep_worker/wrapper.py`) that manages
an LRU cache of loaded models and exposes:

| Method | Path | Purpose |
|---|---|---|
| POST | `/load_model` | Load a model variant into VRAM (idempotent) |
| POST | `/evict_model` | Evict from VRAM |
| POST | `/pin_model` | Mark a loaded model as exempt from LRU eviction |
| POST | `/unpin_model` | Remove a model from the pinned set |
| POST | `/restart` | Ask the worker process to terminate so the platform restarts it |
| POST | `/generate` | Submit generation, returns `{task_id}`; the optional `inputs` name a source, reference and adapter by role (see below) |
| PUT | `/inputs/{sha256}?suffix=` | Store an input from the raw request body under its SHA-256 and a suffix of `.mp3`, `.wav`, `.flac`, `.ogg` or `.safetensors` |
| POST | `/gpu_hold/reserve` | Reserve an idle worker for LoRA training; the answer's token is the generation of the worker's GPU lock |
| POST | `/gpu_hold/renew` | Renew the hold of a token |
| POST | `/gpu_hold/release` | Release the hold of a token |
| POST | `/gpu_hold/handover` | Confirm that the worker owns the training hold of a token |
| POST | `/tasks/train_lora` | Submit a LoRA training task, returns `{task_id}`; it names uploaded `samples`, or a `dataset_dir` and an `output_dir` on the shared volume (see LoRA training handoff) |
| POST | `/download_model` | Download a model variant, returns `{task_id}` |
| GET | `/tasks/{id}` | Current task snapshot |
| POST | `/tasks/{id}/cancel` | Stop a running training; a finished one is left as it is (204), any other task kind answers 409, an unknown id 404 |
| GET | `/tasks/{id}/stream` | SSE: `progress`/`done`/`error` events; a generate task's `progress` event also carries its `phase` (`writing`/`rendering`), and `progress` is the fraction within that phase |
| GET | `/loaded_models` | Loaded models, pinned set and available modes (no in-tree caller; the heartbeat is published by the worker itself) |
| GET | `/health` | Liveness (the only route without the internal token) |

A generation can name its inputs as uploads into a container-local pool. The body is hashed while it streams into a temporary name in the pool and renamed to `<sha256><suffix>` only when the digest matches, so no reader sees a partial input and no client string reaches a path. A body over `INPUT_MAX_BYTES`, announced or grown while streaming, answers 413 and leaves no file; a mismatch answers 422, also for an input the pool already holds, whose body is hashed without being written, so it takes no room, evicts nothing and only makes that input the most recently used; an upload that does not fit `INPUT_POOL_MAX_BYTES` after evicting the least recently used inputs no running task names answers 507. `/generate` takes `inputs`, a map from the role `source`, `reference` or `adapter` to `{sha256, suffix}`, and fills the config's `src_audio_path`, `reference_audio_path` and `lora_path` from the pool. A named input that is absent answers 424 with `{"absent": [{sha256, suffix}]}`, distinct from the 409 answers (GPU held, mode not loaded), so the caller uploads and retries; a role that names an input and also a path in the config answers 422. A task pins what it names from admission until it ends, so eviction cannot remove an input between the check and the run; at the end the worker deletes the task's source and reference unless another running task names them, and keeps the adapter as a cache. Pins and recency live in memory, because the pool is emptied at every start. The config's path fields on the shared volume serve a music worker of an earlier release.

The music worker sends a generation this way and no path. Before each take, after the model load, it names each input by its digest, uploads the source and the reference, and only names the adapter. On a 424 it uploads what the answer names of the take's inputs and submits again; each input is sent again at most once per take, and a second absence fails the take. Each file has a total upload limit of its own, and the job's heartbeat moves after each model load and each file. A lost connection, a timeout or a 5xx during an upload leaves generation unavailable; any other refusal fails the take. Music reads every input from below the audio root without following a symlink.

Every route except `GET /health` needs the `X-Internal-Token` header: a missing header answers 422, a wrong or empty token 401. The routes sit on one router that carries the token check, so a new route is protected by default. `/health` stays open because the container healthcheck calls it headerless; the FastAPI `/docs`, `/redoc` and `/openapi.json` routes are switched off.

Workers self-register with the web container at startup
(`POST /api/internal/workers/register`) and heartbeat ephemeral state to
Redis with a 15s TTL. The `songmaker_acestep_engine.client.AceStepClient` lives inside
the worker container and talks to the upstream ACE-Step subprocess on
`127.0.0.1:8101` (default base port; each loaded model mode gets its own
port — see `ACESTEP_INNER_PORT` below).

```
music worker (python -m songmaker_cli.music_worker)
  → on a claimed generate job: scheduler dispatches the admitted worker
    → POST /load_model on worker (if needed)
    → PUT /inputs/{sha256} on worker (the take's source and reference, if any)
    → POST /generate on worker → task_id
    → consume SSE /tasks/{id}/stream until done
    → post_process_generation (in to_thread):
      → (before this, over the worker HTTP: GET /tasks/{id}/result into a
        temp file of music's own, then DELETE it on the worker)
      → read the fetched WAV
      → decode + splice (if repaint) + master + encode MP3
      → INSERT generation row
      → auto-enqueue a score job for it (own budget, not the user's
        rate limit — see below)

scoring worker (songmaker_cli.scoring_worker)
  → on score job:
    → load faster-whisper + AudioBox on demand
    → BPM, silence, spectral, text accuracy, aesthetics
```

### LoRA training handoff

A training names its samples in one of two forms, and a request with both or neither answers 422. The uploaded form lists `samples`, each an audio input of the pool (`{sha256, suffix}`, never `.safetensors`) with its `caption` and `lyrics`. Before the task takes the GPU hold, the wrapper pins the samples in the pool and answers 424 with the absent digests when one is missing, so the caller uploads and retries; a refusal after that unpins them for the retry. The runner lays the samples out as `checkpoint_dir/training/<task>/dataset` (`sample-0000.wav`, `.caption.txt`, `.lyrics.txt`, one set per sample), inside the Fork's safe root. The adapter returns through the task result route (`GET /tasks/{id}/result`, then `DELETE`): the export must hold exactly one regular `.safetensors` file, which becomes the task's result file, and any other content fails the task. The task's samples leave the pool when the training ends, whether it succeeded, failed or was cancelled, unless another running task names them. The result of an uploaded training has no `adapter_dir`.

The music worker sends this form and no path. It uploads each distinct recording once, after the card is reserved and before the model loads, and on a 424 sends once more what the answer names of its own recordings and submits again; a second 424 fails the training. After `done`, and only for a job still active, it fetches the result by the task id the worker answered into `training_tmp/<job>.part` of the voice, within one time limit below the time the worker keeps a result, then releases it and adopts it into the voice. `songmaker_cli/worker_transfer.py` owns these transfers, and a take's input uploads and result fetch with them. The shared-volume form (`dataset_dir`, `output_dir`) serves a music worker of an earlier release and runs as described below.

A LoRA job explicitly loads its selected mode before it submits the
Songmaker-owned training configuration. The worker then initializes
the Fork with that mode's canonical model name before scanning the dataset. It
physically stages the dataset inside the Fork's safe root, trains there, and
exports from the final training output into a separate export directory. Each
training poll updates the existing TaskStore progress stream, which Songmaker
consumes through SSE while the Fork reports progress; the timeout and heartbeat
ordering is enforced by `validate_job_timeout_orders` in `src/songmaker_cli/settings.py`.
In the shared-volume form the worker copies the exported adapter into the
caller's `output_dir`. In both forms the product job moves the adapter from
`training_tmp` to `user_loras/<user>/<id>/lora/` and marks the LoRA ready. The worker removes its workspace after success, failure, or
cancellation when `rmtree` succeeds. A `SIGKILL` can leave
`/opt/acestep/training/<id>` in the container layer; the product job removes the
voice's `training_tmp` directory.

Both model loads take minutes and keep the job alive: during `/load_model` the
job's heartbeat follows the hold renewal, and during the Fork's `/v1/init`, which
has its own limit and is not retried, the worker keeps sending progress events.
The worker fails a training that prepares no further recording and trains no
further step or epoch for 30 minutes, without waiting for the job's time limit.

A queued training waits as long as another one holds the card. It yields to
generations, and fails once they have kept the card from it for 1100 seconds.
That bound and the reaper's queue bounds do not run while another training holds
the card, and count from the later of its own queueing and the end of the last
training that held it; one cancelled or failed while it waited restarts nothing.

When a training ends, whether it succeeded, failed or was cancelled, the worker
stops that mode's ACE-Step child before it releases the GPU hold, because the
Fork does not put the LM back after a training. The scheduler loads the
mode again before the next take (or after one "not loaded" answer when its view
was stale), and the new child passes the same LM check as any load. The price is
one warm reload per training (under 30 seconds with a warm page cache). A kept
(pinned) mode stays pinned but is not resident until that reload.

A training Songmaker gives up after the handover is stopped the same way: the
job's time limit, a person's cancel, a job the reaper ends, or a lost progress
stream each call `POST /tasks/{id}/cancel`, and so does the music worker when
it finds its job ended right after the handover. The training task carries the job's
id (`task_id` in the request), so the web process can cancel a training whose
submit answer only the music worker saw. Every registered worker is asked; one
that cannot be reached is logged, and the job stays ended. The voice is free once
its job has stopped following the training, without waiting for the reaper.

A training succeeded only when the Fork left `output/final/lokr_weights.safetensors`
and its last status does not begin with `❌`: the Fork reports a training it gave up
as that status text, not as an error. The worker also fails it before training when
preprocessing prepared fewer samples than there are recordings; the Fork drops why,
so a sample lost to memory is reported as not prepared. The worker names a failure
in the task's `error_kind`, `gpu_out_of_memory` (the engine's memory markers, over
model start, preprocessing and training) or `samples_not_prepared`, and the product
job words it on the voice and the job, as it does `/load_model`'s 409 (memory) and
502 (the model could not be started, or memory when the detail says so). Every other
cause reads as `Worker training failed`. A voice that sang before stays `ready` with
its old adapter and model, carrying the failure's message; the worker's failure path
and the web's reconciliation settle an interrupted adapter swap first.

**Auto-scoring.** Every successfully persisted generation gets a
score job automatically — `jobs.generation.auto_score_generation`, called
from the generation job's own success path. This job is created with
`user_id=None` so it never counts against the manual re-score button's
per-user rate limit (`count_user_jobs_in_window` always filters on a
specific user id). The scoring worker's health is checked before the row exists,
because a committed row is claimable at once: if the worker is down, no row is
created and the generation still has no score row, so `lifecycle.score_backfill_loop`
(throttled, `SCORE_BACKFILL_BATCH_SIZE` generations every
`SCORE_BACKFILL_INTERVAL_SECONDS`) picks it up later, the same path that
also catches up generations that predate auto-scoring. The loop leaves out,
and counts no attempt for, a take whose score job is queued or running. An
attempt is counted only when a score job is tried: while the scoring worker is
down, a tick ends without counting one, so an outage of any length uses none
up. A generation the backfill loop cannot get scored is retried up to
`SCORE_BACKFILL_MAX_ATTEMPTS` times (tracked per generation in Redis, TTL
`SCORE_BACKFILL_ATTEMPT_TTL_SECONDS`)
before it is skipped, so one chronically-broken take cannot starve the rest
of the backlog out of every batch. Auto-score `Job` rows are system-owned
(`user_id=None`) — intentionally invisible and not cancelable through the
regular per-user job endpoints.

Client: `src/songmaker_acestep_engine/client.py` (HTTP client with retry, polling, model info)
Config: `src/songmaker_cli/config.py` (`build_ace_config()` merges defaults + user settings + song params)
Scheduler: `src/songmaker_cli/scheduler.py` (worker picker + SSE consumer with reconnect)

## Model Variants

| Model | Steps | Speed | Quality | Use case |
|-------|-------|-------|---------|----------|
| `acestep-v15-turbo` | 8 | ~10s on 3090 | Very good | Fast iteration |
| `acestep-v15-sft` | 50 | ~60s on 3090 | Best (2B) | Final renders |
| `acestep-v15-xl-turbo` | 8 | ~15s on 3090 | Excellent | Fast iteration (4B) |
| `acestep-v15-xl-sft` | 50 | ~90s on 3090 | Best overall | Final renders, default |
| `acestep-v15-xl-base` | 50 | ~90s on 3090 | Excellent | Supports ADG, extract, lego |

XL models (4B DiT) require ~12GB VRAM with offload, 20GB+ recommended.

LM models (text planner):
- `acestep-5Hz-lm-0.6B` — creative, good structure
- `acestep-5Hz-lm-1.7B` — ACE-Step's own `GPU_TIER_CONFIGS["tier6b"]` (`vendor/acestep/acestep/gpu_config.py`, 20-24GB cards, e.g. RTX 3090/4090) names this the `recommended_lm_model` for that VRAM class; a reasonable choice for a tighter card via `ACESTEP_LM_MODEL_PATH`
- `acestep-5Hz-lm-4B` — this deployment's default (`WorkerSettings.acestep_lm_model_path`): 123 historical xl-turbo takes over 120s ran on this card with 4B and never OOMed, and switching the LM would silently change the sound of existing productions. ACE-Step's own tier6b table only recommends 4B once VRAM is `"unlimited"` (≥24GB free for the LM allocator on top of the DiT) — see the VRAM Pre-flight Note below for how this deployment reconciles that gap

### Downloading models

The Admin → ACE-Step → Model Registry panel has a **Download** button on each row that's marked `not downloaded`. Clicking it queues a `download_model_on_worker` job that picks an online worker, calls `POST /download_model` on the worker, and streams progress (via the worker's `/tasks/{id}/stream` SSE → PG `Job` row → the existing `/api/jobs/{id}/stream` poll loop → the browser). Once `huggingface_hub.snapshot_download` finishes, the worker's next 5-second heartbeat publishes the new `available_modes` and the registry row flips to ✓ downloaded within ~10 seconds. With no worker online, a row's download state is `unknown_no_worker`, not `not_downloaded` — nobody is available to answer the question, so there is no Download button either.

Concurrency guard: the mode's download lock (family `download`, see [Locks in Redis](#locks-in-redis)) prevents two concurrent download jobs of the same mode. The job takes it before it calls the worker and releases it when it ends, and tandem keeps it while the job runs. The job writes its label `songmaker:acestep:download:{mode}` once, without expiry, as the first statement of the hold, and deletes it after the hold ends; a delete that Redis fails is logged and fails no download. The lock runs out 15 seconds after a crashed job; a label means something only while the lock is held, and a lock that is free or unknown makes it read as no download. The ACE-Step worker also runs one transfer per mode: a request for a mode already downloading returns the running task.

To fill a checkpoint directory without a running worker (a fresh install, or a restore after a lost disk), run `bash scripts/download_models.sh <directory>` on the host, where `<directory>` is the `checkpoints` directory a worker mounts. It fetches the six model repositories at the commits its table pins and needs `huggingface_hub` in `.venv` (`uv sync --frozen --inexact --extra acestep-worker`), no token. A file the Hub client has already fetched at that commit stays, so a second run completes an interrupted one; a repository the Hub does not answer for, or a file the client kept without recording it at that commit, ends the script non-zero. The repositories' Python files are left out, because the worker writes them from its image before every model load.

## Operating the worker pool

This section is the operator-facing reference for the ACE-Step worker pool architecture. For the cross-cutting flow (web → music-worker → acestep-worker) see [ARCHITECTURE.md](ARCHITECTURE.md#the-generate-flow). For trust boundaries and the internal token, see [security.md](security.md).

### Building the worker images

`docker/acestep-worker.Dockerfile` builds the worker in three stages, so building the worker image builds the whole chain and no image has to exist beforehand:

```
python:3.14-slim
  └── gpu-torch-base   (the fork lock's CUDA torch + nvidia libraries — heavy layer)
        └── acestep-base   (upstream ACE-Step source + delta deps at /opt/acestep)
              └── acestep-worker   (wrapper venv + entrypoint; the image the platform and the test stack run)
```

**The torch layer is the fork's lock.** `gpu-torch-base` creates the model venv in a layer of its own, then installs the packages only torch brings (torch, torchvision, torchaudio, the `nvidia-*` libraries, triton) with one `uv sync --frozen` of the vendored `pyproject.toml` and `uv.lock`. The same instruction derives the packages to skip: `uv tree` with the three torch packages pruned lists every package still reachable on the image's platform, and `--no-install-package` leaves those to the delta sync in `acestep-base`. The Dockerfile therefore holds no torch version, index or hash, and the layer's content (files and hashes) is a function of the lock and the Python minor version. A bump of torch is a bump of the fork's lock; a change to any other part of the lock re-runs the layer. Its digest stays the same across releases because the release fixes file times. Packages torch shares with the rest (numpy, sympy, filelock, ...) belong to the delta, so `import torch` works only from `acestep-base` on, where a layer of its own checks that the venv's torch is the lock's version and a CUDA build. **To bump torch,** bump the pins and the lock in the fork and move the submodule pointer; the Dockerfile stays as it is.

The other services are single-stage images (`songmaker-music-worker`: server extras only, no torch, no scoring; `songmaker-scoring-worker`: server + scoring + whisper, CPU torch; `songmaker-web`: server extras + frontend build, no torch).

**One Python for every image:** the `FROM python:3.14…` line of each Dockerfile is the only owner of the version. The `gpu-torch-base` stage creates the model venv on the image's own Python, so the model venv and the wrapper venv both run 3.14.

**Layers that repeat:** the release builds all four images with fixed file times, so a layer whose inputs did not change keeps its digest from one release to the next and a roll pulls only the layers that changed. The price is that every image's creation date reads 1970-01-01, so a filter or sort by an image's age treats a released image as old. A layer repeats only while it holds no logs, caches or wall-clock data: a `RUN` that writes a timestamp, a log or a package cache into its layer changes that layer's digest on every build.

**Who gets the GPU:** only the platform's `acestep-worker` Deployment (`runtimeClassName: nvidia`; `songmaker-acestep-worker-N` is the test stack's name for it). `songmaker-scoring-worker` is given no GPU device and defaults to `SCORING_DEVICE=cpu`, so it carries CPU torch and never touches VRAM. Generation VRAM therefore has exactly one owner and needs no cross-container arbitration. Setting `SCORING_DEVICE=cuda` would break that assumption: the scoring worker would additionally need GPU access in its platform manifest and a release/verify protocol against the acestep-worker, neither of which exists today.

**GPU telemetry and health:** NVML (`pynvml`) is used only in `src/songmaker_acestep_worker/gpu_util.py`. The worker reports VRAM in its heartbeat, which is republished on `/metrics`. `check_gpu_health()` makes the worker's `/health` answer 503 when `pynvml` is present but the device cannot be opened. A missing `pynvml` (CI, a unit test, a laptop) is not a broken worker and never blocks a job.

**The inner ACE-Step venv is baked into the `acestep-base` stage at `/opt/acestep/.venv`.** A host bind mount would make uv re-sync it from scratch on every fresh container (a 5–15 minute model-load gate), so it is baked into the image. The bind mount on `acestep-worker` only carries `./vendor/acestep/checkpoints` → `/opt/acestep/checkpoints` (the multi-GB model weights). The upstream source tree, the `.venv`, and everything else under `vendor/acestep/` is COPYed into the image at build time.

**FFmpeg is a system dependency of the ACE-Step worker image.** The `gpu-torch-base` stage installs the distro `ffmpeg` package, so the inner ACE-Step venv can load TorchCodec's shared FFmpeg libraries while decoding training audio and operators have `ffprobe` available for diagnosis.

The Python settings and the test stack (`docker/docker-compose.test.yml`) both default `WORKER_JOB_TIMEOUT` to
1000 seconds per take: a generate job gets it once for each take it makes, every
other job once, except voice training, which gets its own limit
(`LORA_TRAINING_JOB_TIMEOUT`, 3600 seconds by default) once for each recording of
the voice, counted when the job is claimed. `ACESTEP_STARTUP_TIMEOUT_SECONDS` is a separate
setting, 540 seconds in the Python default and in the platform's
`apps/songmaker/acestep-worker.yaml`: a load now
includes the eager DiT and LM init, which takes 5-8 minutes for a cold xl-turbo
with vLLM, and 540 s plus one eviction (15 s grace, 5 s kill) stays under the
scheduler's 600-second load timeout, so a slow load ends as the worker's own
error with its log tail.

**Music-worker image bloat fix:** music-worker has its own `docker/music-worker.Dockerfile` (server extras only), separate from `docker/scoring-worker.Dockerfile` (server + scoring + whisper), so it carries none of the ~5 GB of torch + scoring + whisper wheels and is ~860 MB. This is safe because music-worker's import chain (`music_worker.py` → `jobs.py` → `scoring.{pipeline,models}`) is torch-free at module load — torch imports inside the scoring stack are lazy (inside function bodies) and music-worker never registers `run_scoring_job`.

### Prometheus metric keys

The web container's `/metrics` endpoint exposes the following worker pool gauges (in addition to the existing HTTP, jobs, and queue depth metrics):

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `songmaker_acestep_workers_total` | gauge | `status="online\|loading\|offline"` | Count of registered workers in each status. `online` = heartbeat fresh and not currently loading a model. `loading` = heartbeat fresh and `target_loading` is non-null. `offline` = no heartbeat in the last 15 s (Redis TTL). |
| `songmaker_acestep_worker_loaded_models` | gauge | `worker_id="..."` | Number of models currently in the cache for that worker. Always emitted for every registered worker, including offline ones (offline workers report 0). |
| `songmaker_acestep_worker_queue_depth` | gauge | `worker_id="..."` | Per-worker generation queue depth, read from Redis. |
| `songmaker_acestep_worker_vram_used_gigabytes` | gauge | `worker_id="..."` | VRAM in use on that worker's GPU, taken from its own heartbeat. Emitted only for workers that reported a number — `songmaker-web` has no GPU and cannot measure one (the old `songmaker_gpu_vram_megabytes`, which tried to, always read empty and is gone). |
| `songmaker_acestep_worker_vram_total_gigabytes` | gauge | `worker_id="..."` | That GPU's total VRAM, same heartbeat source. |

**Useful Prometheus queries:**

- `sum(songmaker_acestep_workers_total) > 0` — at least one worker is registered
- `songmaker_acestep_workers_total{status="online"} == 0 and songmaker_acestep_workers_total{status="loading"} == 0` — pool is unhealthy (alert!)
- `sum(songmaker_acestep_worker_queue_depth)` — total backlog across all workers
- `max by (worker_id) (songmaker_acestep_worker_loaded_models)` — distribution of cached models per worker

**Durations:** `/metrics` exports no duration histograms (they would need persistent state across requests and a new dependency). Use the `Job.started_at`/`completed_at` columns directly via SQL for ad-hoc duration analysis.

### Redis key namespace reference

Operators need to know what's in Redis to debug stuck state. `songmaker_acestep_engine` is the one owner of the names the worker and the web share. Keys to know:

| Key pattern | Set by | Read by | TTL | Purpose |
|---|---|---|---|---|
| `songmaker:acestep:worker:{worker_id}` | `acestep-worker` heartbeat loop (every 5 s) | `admin_api` `/admin/workers`, `scheduler.pick_worker`, the health routes, `/metrics` | 15 s | Ephemeral worker state — JSON object with `loaded`, `target_loading`, `vram_used_gb`, `vram_total_gb`, `vram_measured`, `available_modes`, `queue_depth`, `training_hold_seconds`, `last_heartbeat_at` |
| `songmaker:acestep:admitted:{worker_id}` | Scheduler generation admission; the job's own release; the owner pass and the stale-job reaper for ended jobs; the worker at its start | `admin_api`, `scheduler.pick_worker`, `/metrics`, the worker's GPU hold | none | Set of the job ids admitted on the worker; its size is the queue depth |
| `songmaker:acestep:lm-failure:{worker_id}` | `acestep-worker` when a load comes up without its LM | `acestep-worker` at start, the health routes (existence only) | none | The mode whose LM failed to initialise; the restarted worker loads it before registering, then clears the key |
| `songmaker:acestep:download:{mode}` | `download_model_on_worker` job, while it holds the mode's download lock | admin endpoint pre-check, the refusal of a duplicate job | none; read only while the lock is held; deleted after the hold ends | The label of the download lock: the job_id of the job that holds it. It excludes nothing; the lock does. A crashed holder's label stays, unread, until the next holder overwrites it |

The Worker Pool panel mirrors a live hold as Training with the remaining hold lease; this projection never owns, renews, or releases the hold.

#### The ACE-Step worker's lease

Each ACE-Step worker holds a tandem lease: family `acestep-worker` under `songmaker-gpu`, holder the worker id, 15 s long (keys `songmaker-gpu:tandem:v1:l:acestep-worker:...`). Every reader takes the state key as the worker's sign of life; nothing reads the lease.

Each heartbeat tick (5 s) writes the state key first. A healthy worker (`gpu_healthy` true in that state) then renews the lease; otherwise it ends the one held under its id. A clean shutdown ends it too. A worker that is killed and back within 15 s goes on with its predecessor's lease while its GPU is healthy. A tick whose state write fails makes no lease call, so key and lease run out together.

A refused or failed lease call is logged as `heartbeat.publish_failed`, whose `part` names what failed (`state`, `lease_renewal`, `lease_end`, `state_removal`). It stops neither the worker's start, its state key nor its shutdown, so a Redis whose rules gain the key pattern after the worker started gets the lease at the next tick.

The worker serves the lapses of this family itself, for as long as its process runs, also with a broken GPU. No lapse has an effect, so while no worker runs, an ended or expired lease waits for the next start. An outage or a refusal of Redis does not end the serving. Any other error of tandem or the client does: the worker logs `lapse_serving.failed` and runs on without it.

#### Locks in Redis

Three single-flights are [tandem](https://github.com/overnightworks/tandem) `Locks`: `download` and `tick` under the key prefix `songmaker`, `gpu` under `songmaker-gpu`, which gives the GPU worker's hold and [lease](#the-ace-step-workers-lease) a tandem epoch of their own, apart from the app's leases and locks. tandem owns their keys (`<prefix>:tandem:v1:lock:<family>:...`), and a lock is read with `Locks.state` or, inside a script that writes beside it, with `tandem.lock_state`.

| Family | Name | Holder | Lasts | Purpose |
|---|---|---|---|---|
| `gpu` | worker id | the worker's `/gpu_hold/*` endpoints, which hold it for a LoRA training | 15 s, extended every 5 s | Keeps generation off a GPU a training uses |
| `download` | mode | `download_model_on_worker` | 15 s, extended every 5 s by tandem's `held` | One download per mode |
| `tick` | `job-reaper`, `score-backfill` | the web process that runs the tick | 60 s, never released | Throttles each periodic tick to one web process |

The generation of a lock is its token. A reserve reads the queue depth (the size of the admitted set), takes the lock, reads the depth again and gives the lock back when a generation was admitted in between; the reserve's generation is the token that `renew`, `release` and `handover` carry. The scheduler admits a generation with a script that reads the lock (`tandem.lock_state`) and adds the job id to the admitted set in one step, and `pick_worker` reads the lock with `Locks.state`. There is no forced release: a worker that starts ends the hold it finds, with the generation it reads, and a crashed holder's lock runs out after its span.

After a Redis restart, and on the very first use, `acquire` returns None and a lock reads unknown until the span has passed since the tandem epoch of its prefix, so two holders are never live together. No job fails in that window: a reserve answers 409 as for a busy GPU, a generation the scheduler may not admit waits in the queue as for a hold, a worker refuses `/generate` with the same 409, which the music worker answers by queueing the takes still missing again as for a hold, the wait of a generation whose hold is unsettled (no hold is live on any worker it could use) names its own reason, which claims nothing about training, because songmaker does not know whether one runs, and a download waits for the span; only a live holder fails a download as a duplicate. The worker's Redis client, like the web's, retries and replays a lost reply and times out, as tandem requires.

A download job whose lock is lost (it lapsed, or Redis restarted) stops and fails as `download_lock_lost`, leaving the lock and label to the new holder. The transfer it started on the ACE-Step worker cannot be cancelled and runs to its end; the worker answers the new holder's request for the mode with that running task, so a second transfer of the mode never runs beside it.

**Useful debug commands** (the test stack, from the shell that booted it, with `SONGMAKER_SECRETS_DIR` set). Its Redis refuses anonymous clients, so `redis-cli` signs in as `app`, which may not run `KEYS`; the password travels in the environment, never on a command line. The live Redis is open: on the platform run the same `redis-cli` calls in the Redis pod without `--user app`.

```bash
export REDISCLI_AUTH="$(cat "$SONGMAKER_SECRETS_DIR/redis-app-password")"
docker compose --project-directory . -f docker/docker-compose.test.yml exec -e REDISCLI_AUTH redis redis-cli --user app --scan --pattern 'songmaker:acestep:*'
docker compose --project-directory . -f docker/docker-compose.test.yml exec -e REDISCLI_AUTH redis redis-cli --user app GET 'songmaker:acestep:worker:acestep-worker-0'
docker compose --project-directory . -f docker/docker-compose.test.yml exec -e REDISCLI_AUTH redis redis-cli --user app TTL 'songmaker:acestep:worker:acestep-worker-0'
docker compose --project-directory . -f docker/docker-compose.test.yml exec -e REDISCLI_AUTH redis redis-cli --user app GET 'songmaker:acestep:download:xl-base'
```

If a download appears stuck, check the `download:{mode}` key. It is only the label of the download lock (the job_id of the holder); deleting it releases nothing, and it reads only while the lock is held. The lock runs out within 15 seconds of a holder that stopped extending it, so a download whose holder crashed can be started again after that; its label then reads as no download.

### Worker startup procedure

When an `acestep-worker` container starts:

1. The FastAPI server binds `WORKER_BIND_HOST` (loopback unless the deployment sets it) on `WORKER_PORT`.
   If the key `songmaker:acestep:lm-failure:{id}` exists, the worker first loads the mode it names (see [LM failure](#restart-procedure)). That retry runs before the server binds, so steps 1 to 6 follow it: until it has finished the port refuses connections, and the worker neither registers nor publishes a heartbeat.
2. `/health` returns **503** with detail `"awaiting control plane registration"`.
3. A background task tries to register with the control plane (`POST /api/internal/workers/register`). Backoff schedule: **1s → 2s → 5s → 10s → 30s → 60s ± 20% jitter forever**. The worker does not give up.
4. Container logs show one `acestep_worker.started` record (`worker_id`, `registration` = `enabled` or `disabled`) plus one `worker_registration_attempt.failed` warning per failed registration, carrying `attempt`, `retry_delay_ms` and the failure's traceback.
5. Once registration succeeds, the log emits one `worker.registered` record (`worker_id`), `/health` flips to **200 OK**, the docker healthcheck flips to healthy, and traffic flows.
6. The heartbeat loop (separate from the registration task) starts publishing to `songmaker:acestep:worker:{id}` every 5 s.

If a worker is stuck in step 3:

- Check container logs for the per-attempt `worker_registration_attempt.failed` warnings (their traceback names the cause)
- Verify the control plane URL is reachable from inside the worker container: `docker compose --project-directory . -f docker/docker-compose.test.yml exec songmaker-acestep-worker-0 curl -v http://songmaker-web:8080/health`
- Verify the worker and the web container mount the same `internal-token` file content (both read it from `/run/secrets/songmaker_internal_token`; a rotated file reaches them only after a recreate)

The cancel-on-shutdown behavior: if the worker is shut down (SIGTERM, container stop) while still in the registration loop, the lifespan finally block cancels the registration task and awaits its cleanup before exiting. No orphaned tasks survive shutdown.

### Restart procedure

The Worker Pool admin panel has a separated **Restart worker…** button at the end of each card. Clicking it opens a confirmation inside that card: **Restart `<id>`?**, **Running takes will stop.**, **Cancel** and **Restart**. Cancel or Escape closes it without restarting; only confirming with Restart calls `POST /api/admin/workers/{id}/restart`, which proxies to the worker's `POST /restart` endpoint. The worker logs the restart request, schedules `os.kill(os.getpid(), SIGTERM)` after a 100 ms delay (so the HTTP response is flushed first), and returns `{"status": "restarting", "pid": ...}`. Restart only works while the worker process is alive to receive that signal; when the card shows offline, the button is disabled and points at restarting the worker's container directly instead.

The container is already running when the SIGTERM lands, so the platform's pod restart policy starts *that same container* again — this narrow in-process case needs no redeploy and no reboot. The test stack sets no restart policy, so there the worker stays down until it is started (see [Restart policies](#restart-policies)). The new process goes through the normal startup sequence above (FastAPI bind → `/health` 503 → register → `/health` 200). Expected total downtime: ~10–15 s.

**In-flight generations fail.** Restarting kills the worker process, including any subprocess holding a generate task. Affected jobs surface as `error_type=worker_unreachable` in the user's job list. Restart only when the operator is willing to lose the in-flight work.

To verify the restart cycle from the admin UI: the Worker Pool card flips `online → offline → loading → online` over the cycle. The transitions are visible because the heartbeat TTL (15 s) outlasts the brief downtime.

**LM failure.** The worker ends itself a second way. A load whose child came up without its LM (with `ACESTEP_INIT_LLM` on) is stopped and answered with 502 carrying the child's log tail (the same text is in the traceback of the `acestep_subprocess.start_failed` record); the worker writes `songmaker:acestep:lm-failure:{id}` = the mode, asks its own server to shut down (no signal, so the code survives; takes still running end with the server's streams, and the process is forced out after 30 s however long a take's polling lasts) and exits with code **75**, so the platform's pod restart starts it again. At start the worker loads that mode before it registers: on success it clears the key and comes online with the mode resident; if the LM fails again the start fails (uvicorn's exit code 3) with the key kept, so the container keeps restarting and publishes no heartbeat meanwhile (the admin card reads offline); any other failure (unknown mode, capacity, a deleted checkpoint, a start error) clears the key, is kept as the worker's last error and the worker starts empty. A manual `POST /restart` writes no key and ends by SIGTERM, which uvicorn re-raises, so the container reads 143. There is no pacing between attempts beyond the platform's restart backoff. `/health/details` names the loop first: while a registered worker carries the key it answers `acestep_reason: "lm_init_failed"` next to `acestep: "unhealthy"` when no other registered worker is online (with one online it reads `healthy` and still names the reason), and `null` again once the restarted worker has cleared the key. Read a loop further with `docker inspect --format '{{.State.ExitCode}} {{.RestartCount}}' <container>` (75 after a load, 3 after a failed retry) and the container log for the child's tail.

### Restart policies

The test stack (`docker/docker-compose.test.yml`) sets no restart policy on any service, so a container whose process exits stays exited until `docker compose --project-directory . -f docker/docker-compose.test.yml up -d` or `docker start <container>`. A container that Compose merely *created* but never started (e.g. `docker compose --project-directory . -f docker/docker-compose.test.yml up` failing partway through, such as an NVIDIA driver mismatch) sits in state `Created` with `RestartCount: 0`, and no daemon start or host reboot brings it up. The only way out is an explicit `docker start <container>` or `docker compose --project-directory . -f docker/docker-compose.test.yml up -d`. On the platform, the pod's restart policy governs the workers; the platform owns its behaviour.

**`ps` hides this.** Without `-a` it omits containers in `Created`, so the stack can look fully up when a container has in fact never run once. Diagnose a suspected stuck container with:

```bash
docker compose --project-directory . -f docker/docker-compose.test.yml ps -a
```

**Boot start.** Starting the platform after a host boot is the platform's, not a unit of this repository. The test stack has no restart policy and no boot unit: start it again with `docker compose --project-directory . -f docker/docker-compose.test.yml up -d`, which starts every container regardless of the state it was left in (`running`, `exited` or `Created`).

### Deploys and generation jobs

A deploy stops music-worker and scoring-worker with a signal, and each drains its running jobs within its grace period ([the architecture](ARCHITECTURE.md#constraints-and-reasons)). Recreating acestep-worker, with its default 30 s grace, still kills whatever ACE-Step subprocess call is in flight: the affected jobs surface as `error_type=worker_unreachable`, as in [Restart procedure](#restart-procedure). No guard in this repository defers a deploy while a generation runs, so songmaker's head releases only while no generation runs on acestep-worker.

### pin_model semantics

The cache is normally LRU: when a new `load_model` would exceed the VRAM budget, the least-recently-used loaded model is evicted to make room. Capacity is planned against `max(measured VRAM used, sum of declared sizes of what's currently loaded)`, not the measurement alone: the declared sizes are the floor on an unmeasured GPU and before the first load. Each declared size is the DiT plus 10 GB for the LM while `ACESTEP_INIT_LLM` is on (`LM_DECLARED_SIZE_GB`), because a load returns only with the DiT and the LM resident (`ACESTEP_NO_INIT=0`); at the 24 GB default budget no second LM-bearing mode fits beside a loaded one. The full eviction plan — which models, in what order — is computed and checked against the budget before anything is actually unloaded; a load the plan can't satisfy is rejected outright, with nothing destroyed. **Pinning** marks a loaded model as exempt from eviction. Use it when a single-GPU multi-user deployment has a "must always be loaded" preference (e.g. the operator wants `sft` to stay resident regardless of how many other modes get loaded). Because every mode now declares its LM, pinning one mode blocks every other mode from loading (a capacity refusal) until it is unpinned.

How pinning interacts with the cache:

- `POST /api/admin/workers/{id}/pin_model` requires the model to already be loaded (returns 409 otherwise).
- `_evict_to_fit` builds the eviction plan in LRU order, skipping pinned **and** in-use models, and only executes it once the plan proves sufficient.
- If **all** loaded models are pinned (or otherwise ineligible) and the plan still doesn't fit, the cache raises `CapacityError` with a clear message naming the loaded, in-use, and pinned sets — without evicting anything. The admin must explicitly unpin one before the next load can succeed.
- Explicit `evict_model` (the admin **Unload** button) unpins implicitly — the operator asked for it. `_evict_to_fit` (LRU) does not unpin.
- Worker shutdown (`evict_all`) drains everything regardless of pin state.

Pin/unpin from the admin UI: each model row under **Models on this GPU** in the Worker Pool card has a **Keep loaded** switch next to its **Unload** button. The switch reflects the current state from the heartbeat (`pinned: list[str]`); Keep loaded prevents automatic unloading to make room, while explicit Unload also clears the pin.

### Load-while-generating refcount

Generations and model loads share the same cache. Without coordination, an admin who loads a different mode mid-generation would evict the in-use model and crash the running generation with a stale subprocess handle. The worker uses a **per-mode refcount**:

- The worker's `/generate` endpoint calls `cache.acquire_for_use(mode)` before spawning the runner. If the mode isn't loaded the endpoint returns 409.
- The runner spawn is wrapped in a `try/finally` that calls `cache.release(mode)` on completion (success **or** exception **or** cancellation).
- `_evict_to_fit` skips both pinned and in-use models (refcount > 0). If no eligible victim exists, the load fails with `CapacityError`.
- Explicit `evict_model` refuses to evict a mode with refcount > 0 (returns 409 with the in-flight count).

The user-visible failure mode: if an admin tries to load a model that would require evicting an in-use one, the load job ends `failed` with a message naming the loaded, in-use, and pinned sets in the job-tracking UI. The running generation continues unharmed.

### Download auto-retry

`download_model_on_worker` retries the SSE consumption phase up to **3 attempts** with linear backoff (5s → 10s) on the narrow set of transient failure modes:

- `WorkerTaskFailed` — the worker emitted an `error` SSE event (HF rate limit 429, transient HF blip, file system hiccup). Re-submission triggers a fresh `start_download`; HF `snapshot_download` resumes from cache.
- `httpx.RemoteProtocolError` / `httpx.ReadError` — the SSE stream broke mid-flight (worker process crashed, connection reset).

Terminal (no retry) failure modes:

- `httpx.ConnectError` — worker unreachable. Surfaced as `error_type=sse_transport`.
- HTTP 4xx/5xx on the `POST /download_model` submit — `error_type=worker_error`.
- `NoCapacityError` — no online workers — `error_type=no_workers`.
- Unknown mode — `error_type=invalid_mode`.

The mode's download lock (family `download`, see [Locks in Redis](#locks-in-redis)) is held across all retry attempts while tandem extends it for the job — concurrent admin clicks for the same mode are still rejected with 409 during the retry window. The lock is released and the label key (`songmaker:acestep:download:{mode}`) deleted exactly once when the job ends, regardless of which attempt succeeded or whether the retry budget was exhausted; a crashed music worker's lock runs out within 15 seconds, and its label then reads as no download.

### Troubleshooting playbooks

**"Docker cannot select the NVIDIA device driver"** — first confirm the host and explicit NVIDIA runtime independently:

```bash
nvidia-smi
docker info | grep -E 'Runtimes|nvidia'
docker run --rm --runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all \
  nvidia/cuda:12.4.0-base-ubuntu22.04 nvidia-smi
```

On this Docker 29 host, the legacy `--gpus all` / Compose `deploy.resources.reservations.devices` path fails even though the explicit NVIDIA runtime and CDI both work. The worker therefore uses `runtime: nvidia` plus `NVIDIA_VISIBLE_DEVICES`, and does not declare the failing deploy reservation. If the explicit-runtime test fails, stop: fix the NVIDIA Container Toolkit/daemon configuration before retrying Compose. If it succeeds, start exactly one worker and wait for registration before attempting generation.

**"Worker won't register"** — `/health` returns 503. Check container logs for `worker_registration_attempt.failed`; its traceback names the cause. Verify the control plane URL is reachable from inside the worker container with `docker compose --project-directory . -f docker/docker-compose.test.yml exec songmaker-acestep-worker-0 curl -v http://songmaker-web:8080/health`. Verify the worker and the web container mount the same `internal-token` file content (a rotated file reaches them only after a recreate). The retry loop never gives up — fix the root cause and the next backoff tick will succeed.

**"Jobs fail with an init error"** — a child without its LM no longer stays up serving that error: the worker exits with code 75 and retries the failed load when the platform restarts it (see [Restart procedure](#restart-procedure)). If takes keep failing, the LM cannot initialise (VRAM held by another process, a missing LM checkpoint): read `acestep_reason` in `GET /health/details` first (`lm_init_failed` means this loop), then check the key `songmaker:acestep:lm-failure:{worker_id}` with a `GET` as in the debug commands above, the restart count above and the container log's last lines, fix the cause, and the next restart comes online by itself.

**"Download stalls"** — check the download label with a `GET` of `songmaker:acestep:download:{mode}` as in the debug commands above. Cross-reference the value (a job_id) with the job's status in the admin UI. A label reads only while the lock is held, and the lock runs out within 15 seconds of a holder that stopped extending it, so nothing needs deleting by hand; a label without a live lock means nothing.

**"Load fails with CapacityError"** — two distinct messages, both actionable. If the worker has models loaded, the message names the loaded/pinned/in-use sets and how much VRAM is already in use (measured or, without a reader, estimated from declared sizes); if the in-use set is non-empty, wait for those generations to finish; if it's all pinned, unpin one explicitly. If the worker has **nothing** loaded and still can't fit the request, the message says so explicitly — VRAM outside this cache's tracking (a stray process, an unreleased subprocess) is holding the GPU; check `nvidia-smi` on the worker host before retrying. The Worker Pool card's per-mode buttons make the first case directly actionable; the second needs a host-level check.

**"Stale-job reaper killed my long generation"** — the reaper looks at `Job.heartbeat_at`. The running job calls `touch_heartbeat` on every SSE progress event from the worker (which fires every ~2 s for downloads and on every 3-second ACE-Step poll tick for a generation). If a long task is being killed unexpectedly, check whether the on_progress callback is wired into the SSE consumer — the contract is that *every* yielded event refreshes the heartbeat, not just the milestone events.

For the cross-cutting flow (web → music-worker → acestep-worker), see [ARCHITECTURE.md](ARCHITECTURE.md#the-generate-flow). For the trust boundaries and the internal token, see [security.md](security.md).

## Generation Parameters

The user-facing ACE-Step knobs are stored in `Version.generation_params`, can be set per-model in admin defaults, and are merged into `AceStepConfig`.

Priority: song params > preset params > admin defaults > model defaults. The preset layer is the person's default for new songs while it names a built-in or an existing preset whose model mode equals the job's, otherwise their default preset for the job's model. Top-level song/version fields (`bpm`, `audio_duration`, `key_scale`, `vocal_language`) are applied after that merge.

An optional submit key is sent only when it is set or differs from the protocol default. A repaint take always sends its range (`repainting_start`, `repainting_end`) and a cover take always sends `audio_cover_strength`.

| Parameter | Range | Default (turbo) | Default (SFT) | Effect |
|-----------|-------|-----------------|---------------|--------|
| `inference_steps` | 1-200 | 8 | 50 | More = slower, potentially higher quality |
| `guidance_scale` | 0-50 | 0.0 | 0.0 | CFG strength (turbo ignores this) |
| `shift` | 0-100 | 3.0 | 3.0 | 1.0 = natural/emotional, 3.0 = accurate lyrics |
| `thinking` | bool | true | true | Let the LM plan musical structure |
| `lm_temperature` | 0-5 | 0.85 | 0.85 | Higher = more creative (try 1.1-1.2) |
| `lm_top_k` | 0-1000 | 0 | 0 | LM sampling top-k; 0 disables top-k filtering |
| `lm_top_p` | 0-1 | 0.9 | 0.9 | LM sampling nucleus |
| `lm_cfg_scale` | 0-50 | 2.0 | 2.0 | LM classifier-free guidance |
| `lm_negative_prompt` | string | empty | empty | What to avoid |
| `infer_method` | ode/sde | ode | ode | sde = more textured/alive |
| `batch_size` | 1-8 | 1 | 1 | Parallel generations per request |
| `reference_audio_path` | string | empty | empty | The file of the version's linked reference recording; not a version, preset or default field |
| `repaint_mode` | conservative/balanced/aggressive | none | none | Server-side repaint preservation mode |
| `repaint_strength` | 0-1 | none | none | Intensity for balanced repaint mode |
| `lm_repetition_penalty` | 0.5-5 | 1.0 | 1.0 | Penalize LM token repetition |
| `use_cot_caption` | bool | true | true | LM chain-of-thought caption rewriting |
| `use_cot_language` | bool | true | true | LM chain-of-thought language detection |
| `use_adg` | bool | false | false | Adaptive Projected Guidance (no-op on turbo; honored on sft/base when `guidance_scale > 1.0`) |
| `cfg_interval_start` | 0-1 | 0.0 | 0.0 | CFG application start fraction |
| `cfg_interval_end` | 0-1 | 1.0 | 1.0 | CFG application end fraction |
| `sampler_mode` | euler/heun | euler | euler | Diffusion sampler |
| `velocity_norm_threshold` | >= 0 | 0.0 | 0.0 | DiT velocity normalization threshold; 0 disables |
| `velocity_ema_factor` | >= 0 | 0.0 | 0.0 | Exponential smoothing for DiT velocity; 0 disables |
| `latent_shift` | float | 0.0 | 0.0 | Shift latent-space center |
| `latent_rescale` | >= 0.1 | 1.0 | 1.0 | Rescale latent magnitude |
| `audio_cover_strength` | 0-1 | 1.0 | 1.0 | Strength for cover/reference guidance |
| `user_lora_id` | string | none | none | User-trained LoRA adapter ID |

Top-level song/version fields:

| Field | Range | Default | Effect |
|-------|-------|---------|--------|
| `audio_duration` | 0-600 | 0 (Auto) | Output length in seconds; 0 lets ACE-Step decide |
| `bpm` | 0-999 | 0 | Target BPM; 0 lets ACE-Step decide |
| `key_scale` | string | empty | Target key |
| `vocal_language` | string | empty | Vocal language hint |

## Modes

All modes use the same upstream ACE-Step task endpoint with different `task_type` + audio inputs. If the requested model isn't loaded on the chosen worker, the scheduler issues `POST /load_model` before `POST /generate`. A job's takes hold their mode only while each runs, so another job's load can evict it between two takes; when `POST /generate` then answers 409 `Mode {mode} not loaded; call /load_model first`, the scheduler reloads the mode once and resubmits the take.

| Mode | task_type | Trigger | What It Does |
|------|-----------|---------|--------------|
| Text2Music | `text2music` | Generate button | Generate from scratch (default) |
| Repaint | `repaint` | Repaint button on generation | Edit a time section — fix wrong lyrics, redo a chorus |
| Cover | `cover` | Cover button on generation | Re-interpret with different style/lyrics, keep melody |
| Reference | `text2music` + `reference_audio_path` | Upload in generation settings | Guide timbre/style from an external audio track |

**Repaint** uploads the original WAV as multipart `ctx_audio`, with `repainting_start` and `repainting_end` in seconds. Songmaker converts its 0.0-1.0 UI fractions to seconds before submission. `thinking` is auto-disabled. The result is a new generation — non-destructive. ACE-Step 1.5 adds server-side crossfade controls:
- `repaint_mode`: `conservative` / `balanced` / `aggressive` — how much source audio is preserved
- `repaint_strength`: 0-1, intensity for balanced mode
- `repaint_latent_crossfade_frames`: latent-level boundary blend width
- `repaint_wav_crossfade_sec`: waveform-level splice crossfade

When `repaint_mode` or `repaint_wav_crossfade_sec` is set, the server handles crossfading and the client-side splice (`splice_repaint_raw`) is skipped. The splice reads the source take's raw, unmastered WAV when one lies beside it, and its mastered WAV otherwise.

**Cover** uploads its source WAV as multipart `ctx_audio` and sends `audio_cover_strength` (0.0 = free reinterpretation, 1.0 = strict structure). `thinking` is auto-disabled. ACE-Step 1.5 adds `cover_noise_strength` (0-1) for noise blending control, sent only when set.

**Audio hand-off to the ACE-Step fork.** The worker fills the config's source and reference from its input pool, and its `AceStepClient` uploads those files in the `/release_task` multipart body: `src_audio_path` becomes `ctx_audio`, and `reference_audio_path` becomes `ref_audio`. It never sends either local absolute path as a request field. The fork rejects such paths (`release_task_audio_paths.py:40-41`) and persists multipart uploads to its temporary directory (`release_task_request_parser.py:104-132`); the latter is therefore the supported Repaint, Cover, and reference-audio contract.

**Reference audio** uploads via `POST /api/references` (max 50 MiB per file, .mp3/.wav/.flac/.ogg; aggregate quota per user, counted over the owner's `reference_recordings` rows: decimal 500 MB / 500,000,000 bytes and 50 files); the response is the stored record, its `filename` the stored basename (fields: `ReferenceRecordingResponse` in `src/songmaker_cli/api_models/references.py`). A version links its reference by that key (`versions.reference_recording_id`, `reference_recording_id` on `POST /api/songs` and `PUT /api/songs/{song_id}`: absent keeps the latest version's link, `null` clears it); the database refuses to delete a row a version or a take links. The job loads the job user's own row and sends its file to the worker with each take; a missing or foreign row, or a file that does not open as a regular file, fails the job. A request that still sends `generation_params.reference_audio_path` on a version, a preset or a global generation default is refused with 422. Each take links the row it ran with by `generations.reference_recording_id` (null for none, ON DELETE RESTRICT, archived takes included) and stores no path; the take's response carries the row as `reference`. A save checks the id against the owner's rows; the job checks the resolved path against the owner's reference directory. A take whose reference row is gone when it is saved fails the job (see below). See [reference upload admission](security.md#reference-audio-upload) for quota settings, storage refusals and cleanup ownership.

## CoT Response Data

The server returns `cot_caption` and `cot_lyrics` in generation results — the LM's chain-of-thought rewritten caption and lyrics. These are stored in `generation_params` and displayed in the frontend generation detail. Useful for understanding how the LM interpreted your prompt. Disable with `use_cot_caption: false` / `use_cot_language: false`.

**Not yet integrated**: Lego, Extract, Complete (require Base model support in Songmaker). Infinite duration remains exploratory.

## Environment Variables

There are two layers of env vars: ones the **acestep-worker container** reads at startup (managed by `WorkerSettings` in `src/songmaker_acestep_worker/settings.py`) and ones the worker passes to the **ACE-Step subprocess** when it spawns it (set in `src/songmaker_acestep_worker/subprocess_runner.py:build_env()`).

### Worker container env vars (`WorkerSettings`)

These are set on the worker's container in the platform's `apps/songmaker/acestep-worker.yaml` (on the test stack's `songmaker-acestep-worker-0`, in `docker/docker-compose.test.yml`) and read by the worker's Pydantic `Settings` at startup. `extra="forbid"` — typo'd names raise `ValidationError`.

| Var | Default | Purpose |
|-----|---------|---------|
| `WORKER_ID` | (required, no default) | Unique ID for this worker instance |
| `WORKER_HOST` | None | Hostname this worker advertises to the control plane |
| `WORKER_BIND_HOST` | `127.0.0.1` | Address the worker's FastAPI app listens on; the platform's Deployment and the test stack set `0.0.0.0` so the web container reaches it |
| `WORKER_PORT` | 8001 | Port the worker's FastAPI app listens on |
| `REDIS_URL` | (required) | Redis URL for heartbeat publishing |
| `redis_password` (file `/run/secrets/redis_password`) | None | The password of the user `REDIS_URL` names. Without the file the worker sends none; a named user that Redis refuses ends the start with Redis' authentication error. |
| `CONTROL_PLANE_URL` | None | Songmaker web URL for worker registration. If unset, registration is skipped. |
| `songmaker_internal_token` (file `/run/secrets/songmaker_internal_token`) | (required, non-empty) | Shared secret for control-plane auth. The worker refuses to start without it, and every route except `/health` checks it in the `X-Internal-Token` header (see "How Songmaker Uses ACE-Step"). |
| `VRAM_BUDGET_GB` | 24.0 | VRAM budget in GB. Passed to the ACE-Step subprocess as `MAX_CUDA_VRAM`. Lower values (e.g. 22 on a 24 GB card) cause ACE-Step to auto-fall-back to CPU VAE decode during xl-turbo generation, which is ~100x slower than GPU — raise the budget if the admin panel shows very slow xl-turbo generations at ~0% GPU util. |
| `GPU_ID` | None | CUDA device index passed deterministically to the inner process as `CUDA_VISIBLE_DEVICES` |
| `NVIDIA_VISIBLE_DEVICES` | `0` on the test stack | Host GPU exposed to the worker by the explicit NVIDIA container runtime |
| `ACESTEP_CHECKPOINT_DIR` | `/opt/acestep` | Where ACE-Step model weights live |
| `AUDIO_OUTPUT_DIR` | `/app/data/worker_output` | The worker's container-local output root for each task's result file: a generation's take (WAV) or an uploaded training's adapter (safetensors). The worker empties it at every start and refuses one that overlaps its shared audio root. Music fetches each result from it with `GET /tasks/{task_id}/result`, then frees it with `DELETE` of the same path; the task store's expiry sweep removes a file left behind together with its task record. The `done` payload carries no path |
| `INPUT_POOL_DIR` | `/app/data/worker_inputs` | The worker's container-local pool of uploaded inputs. The worker empties it at every start and refuses one that overlaps its shared audio root or its output root (the output root's emptiness is the GPU probe's proof; the pool's is not) |
| `INPUT_MAX_BYTES` | 268435456 (256 MiB) | The most bytes one input may have, the size `GENERATION_RESULT_MAX_BYTES` admits for a take |
| `INPUT_POOL_MAX_BYTES` | 2147483648 (2 GiB) | The most bytes the pool holds: one training's samples (20 x 50 MB) plus one generation's three inputs at the per-input bound |
| `ACESTEP_INNER_PORT` | 8101 | Base port for ACE-Step subprocesses (inside the container). Each loaded model mode gets `base_port + offset`, offset taken from the mode's position in `MODEL_CONFIG_PATHS` (`subprocess_runner.MODEL_INNER_PORT_OFFSETS`) — this keeps two simultaneously loaded modes from colliding on one port, which used to make the second mode's health check see the first mode's still-running server and falsely report ready |
| `ACESTEP_STARTUP_TIMEOUT_SECONDS` | 540 | Max seconds to wait for the subprocess to become healthy, which now includes the eager DiT and LM init. Cold xl-turbo + vLLM cold-init can take 5–8 min on the very first load after a container start (page cache and torch JIT cache are empty). Once warm, subsequent loads are <30 s. On timeout, the last 2 KB of the merged log is included in the `SubprocessStartError` and surfaces in the admin job error. |
| `ACESTEP_SHUTDOWN_GRACE_SECONDS` | 15 | SIGTERM grace period before SIGKILL |
| `ACESTEP_SHUTDOWN_KILL_SECONDS` | 5 | SIGKILL grace period |
| `ACESTEP_HEALTH_POLL_SECONDS` | 2.0 | Health-check interval during startup probe |
| `HF_TOKEN` | None | Hugging Face token for downloading model weights |
| `LOG_LEVEL` | `INFO` | The root level of logline, which writes the worker's JSON lines under the service name `songmaker-acestep-worker`: `debug`, `info`, `warning`, `error` or `critical`, case-insensitive; anything else stops the start |

### ACE-Step subprocess env vars (passed by the worker)

Most of these are set on the subprocess by `subprocess_runner.py:build_env()` when it spawns ACE-Step, computed from the worker settings above; you don't set them directly. The three tuning vars below (`ACESTEP_LM_DIT_RESERVE_DURATION_S`, `ACESTEP_LM_DIT_RESERVE_BATCH`, `ACESTEP_SKIP_VRAM_PREFLIGHT`) are not built there — `build_env()` copies the worker container's environment, so they ride along from the platform's `apps/songmaker/acestep-worker.yaml` and are read by ACE-Step itself.

| Var | Default / Source | Purpose |
|-----|---|---|
| `ACESTEP_API_HOST` | `127.0.0.1` (hardcoded) | Bind address (subprocess only listens on loopback inside the container) |
| `ACESTEP_API_PORT` | `ACESTEP_INNER_PORT` + this mode's offset (default base 8101) | Port this mode's subprocess listens on — unique per loaded mode, see `ACESTEP_INNER_PORT` above |
| `ACESTEP_DEVICE` | `cuda` | GPU/CPU device (override to `cpu` for non-GPU testing) |
| `ACESTEP_CONFIG_PATH` | per-mode (e.g. `acestep-v15-sft`) | DiT model variant — set dynamically per `load_model` call from `MODEL_CONFIG_PATHS` |
| `ACESTEP_NO_INIT` | `0` (hardcoded) | Load the DiT and the LM before the subprocess answers `/health`, so a load returns only when both are resident (ACE-Step's default defers them to the first generation) |
| `ACESTEP_INIT_LLM` | `1` | Load the LM on startup |
| `ACESTEP_LM_MODEL_PATH` | `acestep-5Hz-lm-4B` | LM model name. Default is this deployment's proven setup; lower to `acestep-5Hz-lm-1.7B` on a tighter card — ACE-Step's own `tier6b` `recommended_lm_model` (see Model Variants above) |
| `ACESTEP_LM_DIT_RESERVE_DURATION_S` | unset → GPU tier's `max_duration_with_lm` (480 on a 24GB card) | Longest track the LM keeps DiT inference room for. Lower it for a larger LM KV cache, raise it for longer tracks — see the VRAM Pre-flight Note |
| `ACESTEP_LM_DIT_RESERVE_BATCH` | unset → `1` | Samples per request the LM keeps DiT inference room for — see "The batch cliff" |
| `ACESTEP_SKIP_VRAM_PREFLIGHT` | `0` | Emergency bypass of the DiT VRAM pre-flight; a refused generation then OOMs instead — see the VRAM Pre-flight Note |
| `ACESTEP_LM_BACKEND` | `vllm` | LM inference backend |
| `ACESTEP_COMPILE_MODEL` | `0` | `torch.compile` the DiT model — slower startup, faster inference per generation |
| `MAX_CUDA_VRAM` | from `VRAM_BUDGET_GB` (default `24`) | Total VRAM budget in GB. ACE-Step **trusts this value as ground truth** — it does not cross-check against the physical GPU. On startup the subprocess prints `⚠️ DEBUG MODE: Simulating GPU memory as N GB (set via MAX_CUDA_VRAM)`; the worker does not forward the child's output lines to its own log. Setting this higher than the physical GPU lets ACE-Step's VAE stay on GPU when it should fall back, which will OOM during decode. Always set `VRAM_BUDGET_GB` ≤ physical VRAM. |
| `PYTORCH_CUDA_ALLOC_CONF` | `expandable_segments:True` (hardcoded) | PyTorch CUDA allocator config |
| `CUDA_VISIBLE_DEVICES` | from `GPU_ID` when set | Pins the inner ACE-Step process to the worker's configured device index |

## Failure Cause Contract

ACE-Step records a failed task's own words in its worker result record. The client raises it as the `GenerationFailedError` message, and the worker records it in the traceback of its `generation_task.failed` record. `status_message` only ever appears on *succeeded* analysis payloads; a failed worker result carries `error`.

This contract covers jobs that reach `mark_failed`. A job that dies before that point (before its failure handler) writes no terminal cache entry at all — a client sees a bare timeout instead of a cause. The fork's `run_one_job_runtime` calls model initialisation and handler selection outside its failure handler, so that gap is unpatched at the pinned commit.

`AceStepClient._poll_result` decodes the entry through `ResultItem`, logs an `acestep_task.failed` record carrying the `task_id`, the `error_type` and, for a [GPU memory failure](#gpu-memory-failures-in-worker-tasks), its code and figures, never ACE-Step's text, and raises `GenerationFailedError` with the traceback's **last line** (the exception and its message, e.g. `RuntimeError: Music generation failed: Insufficient free VRAM: need ~2.0 GB, only 1.3 GB available`), capped at `MAX_CAUSE_CHARS`. It never raises an empty message: without any detail it uses the named reason `generation failed (no detail from ACE-Step)`. The worker's generate runner puts an `AceStepError` message into the task error verbatim (other exception types keep their `TypeName: message` form); the scheduler relays that event as `WorkerGenerationFailed` (or `WorkerGpuOutOfMemory` for the typed GPU-memory kind), while an empty error field remains a `WorkerProtocolError`. The Generate job layer logs every `WorkerTaskFailed` cause with the job ID, including protocol errors and the `Worker stream went silent` diagnostic. For general worker and protocol failures, `jobs/generation_failure.py` selects both the persisted message, `jobFailure.generationFailed` ("Generating failed — try again."), and `error_type`, `generation_error`; the worker's own words stay in the logs and are never stored. Partial jobs store the same cause token in `jobs.error_message` and the takes they finished in `jobs.completed_takes` beside `take_count`. Songmaker's own sanitized errors, such as timeouts, keep their own messages. Every job read (the last-failed-generation, individual job, job stream and cancellation responses) carries the token as `error_message` and `completed_takes`, and answers `error`, the same failure as the agent's English sentence, built from them in one place (`JobResponse.from_orm`): a partial reads `c/n completed, f failed: cause`. Old rows are migrated once: an old Generate row whose cause is not a Songmaker message becomes `jobFailure.generationFailed` and its raw worker text is dropped for good.

If auto-loading a model fails, the scheduler translates the HTTP status error into `WorkerGenerationUnavailable`. Its cause is the string `detail` field of a JSON object response, otherwise the response body, or `Worker returned <status> with no detail` for an empty or whitespace-only body. This includes HTTP 409 capacity errors. Direct model loads use the same cause reader. Generate jobs persist `jobFailure.generationUnavailable` ("Generating isn't available right now.") with `error_type = generation_unavailable` and log the cause; direct admin load jobs persist the full cause as the `cause` of `jobFailure.workerReported`, without a new length cap. When generate, repaint or cover finds no running music worker or no online ACE-Step worker, it returns HTTP 503 with `{detail, message, error_type, job_id}`, where detail is "Generating isn't available right now.", `message` the token of that sentence and error_type `generation_unavailable`, and stores the job as FAILED with the same token and type. The same Generate classification covers no worker at admission, a mode still missing after one reload, stream silence, and exhausted reconnects. Load and submit transport failures before a response (including connection and read timeouts) preserve their original exception as the cause; they do not trigger an additional request. The existing one-time mode reload and bounded stream reconnection remain. Availability reaches every read as the stored token, partial results included. LoRA holds remain queued. LoRA training words its own failures (see [LoRA training handoff](#lora-training-handoff)). The job-level regression tests in [`tests/songmaker_cli/test_jobs.py`](../tests/songmaker_cli/test_jobs.py) pin the different persistence contracts and exercise auto-load errors through the real scheduler.

### GPU memory failures in worker tasks

For failed generation results, the client classifies the full selected cause
before shortening it. A cause holding one of the markers in the table below
produces `GpuOutOfMemoryError`, a subclass of `GenerationFailedError`.
`MemoryError` alone and bare `out of memory` remain ordinary generation failures. The
existing diagnostic selection, logging and shortening rules above still apply.

The `acestep_task.failed` record of such a failure names the limit in `reason`
and gives the sizes the full cause states, in GiB (ACE-Step's own "GB" is GiB)
and rounded to three decimals. Where a text holds several markers, the first row
decides. A size the text does not state leaves its field out.

| `reason` | marker | `needed_gb` | `free_gb` |
|---|---|---|---|
| `insufficient_free_vram` | `Insufficient free VRAM` (pre-flight) | the take's whole need | the memory the pre-flight counts as free |
| `cuda_out_of_memory` | `CUDA out of memory` (the card's allocator) | the one allocation that failed | the device's free memory |
| `out_of_memory_error` | `OutOfMemoryError` (class name alone) | none | none |
| `insufficient_kv_cache` | `Insufficient KV cache to schedule sequence` (language model) | none: it counts blocks | none |

The generate runner maps only that exception type to
`error_kind: "gpu_out_of_memory"`. Task GET responses and SSE events carry the
same snapshot field; it is explicitly `null` for other failures and for
pending, running and successful tasks. A submission error containing a GPU
marker is therefore still unclassified. Existing two-argument `TaskStore.fail`
calls remain valid. The heartbeat retains the latest failed task's diagnostic
and timestamp across subsequent successes.

This is classification after failure, with no new admission check, duration
limit or memory budget change. The scheduler consumes only the explicit
`gpu_out_of_memory` kind for generation streams; absent, null, malformed or
unknown kinds stay generic regardless of diagnostic wording. Downloads retain
their own failure class. Missing or empty error text remains a protocol error.

`jobs/generation_failure.py` maps the typed exception to “Too long for the GPU
right now — try a shorter duration.” and `gpu_out_of_memory`. It logs every
cause and gives OOM precedence over other take failures in either order;
otherwise the latest failure wins. The progress tracker retains that selected
failure and carries the OOM pair through subsequent RUNNING writes. Other
failures remain invisible until finalization. Remaining takes continue. FAILED
uses the selected line; PARTIAL prefixes it with `n/m completed, k failed: `.
The one exception is a take whose reference row was deleted while it generated: that failure stops the batch and ends the job FAILED with "The reference track was deleted while this take was generating." alone, whatever failed or was saved before it.
Job-level timeout, cancellation, recovery and reaper writes keep their own
contracts; user cancellation clears both error fields and preserves saved takes.
The `S8-*` cases in the scheduler, generation-failure, jobs and API tests verify
this contract through persistence, GET and live SSE. Reload recovers timestamped
OOM PARTIAL jobs until a newer generate-family attempt or a non-archived take
created strictly after completion supersedes them. Historical PARTIAL rows without
completion timestamps are not backfilled.
The client and worker contract is verified by the tests in
[`test_client.py`](../tests/songmaker_acestep_engine/test_client.py),
[`test_task_store.py`](../tests/songmaker_acestep_worker/test_task_store.py) and
[`test_wrapper.py`](../tests/songmaker_acestep_worker/test_wrapper.py).

## VRAM Pre-flight Note

The vendored fork keeps `_vram_preflight_check()` enabled by default. Before checking, CUDA generations run `gc.collect()` and `torch.cuda.empty_cache()` so cached allocations do not cause a false rejection. This behavior comes from upstream PR [#1091](https://github.com/ace-step/ACE-Step-1.5/pull/1091).

**Current file:** `vendor/acestep/acestep/core/generation/handler/generate_music.py` (around the `_vram_preflight_check()` call in `GenerateMusicMixin.generate_music()`)

**Emergency opt-out:** `ACESTEP_SKIP_VRAM_PREFLIGHT=1` skips only the safety check and logs a warning. The flag is CUDA-only and back to emergency semantics: the platform's `apps/songmaker/acestep-worker.yaml` sets it to `0`. With the check bypassed, a generation that would have been refused runs into an OOM instead. Because the worker copies its environment when starting the ACE-Step subprocess, the flag reaches the subprocess the same way any other passthrough var does.

Targeted fork tests lock both branches of the policy: the pre-flight runs when the flag is unset and is bypassed only for an explicit truthy opt-out.

### How the LM leaves room for the DiT

Upstream's pre-flight and LM allocator measure the same GPU with different rulers, which rejects long xl-turbo takes on this card. ACE-Step's LM allocator (`gpu_config.py:get_lm_gpu_memory_ratio`) keeps a *constant* `dit_reserve_gb = 1.5` free, while the pre-flight demands `DIT_INFERENCE_VRAM_PER_BATCH[dit_key] * batch * duration/60 + 0.5`. The two agree at 120s and diverge after that, so with `acestep-5Hz-lm-4B` resident the DiT is left 1.30 GB where a 165s take needs 1.88 GB.

The fork now sizes that reserve with the pre-flight's own formula — folded into `songmaker/vendor-2026-08-24` on `overnightworks/ACE-Step-1.5`, upstream PR [#1301](https://github.com/ace-step/ACE-Step-1.5/pull/1301). Three things changed:

- **The reserve is duration- and batch-aware.** `get_dit_inference_reserve_gb()` mirrors the pre-flight and adds `DIT_RESERVE_HEADROOM_GB = 0.5`. The LM initializes before any request, so the reserve is sized for the longest track and the batch size the deployment intends to render with the LM resident — the GPU tier's `max_duration_with_lm` (480s here) and one sample, overridable with `ACESTEP_LM_DIT_RESERVE_DURATION_S` and `ACESTEP_LM_DIT_RESERVE_BATCH`. The resident DiT's checkpoint path now reaches the LM init, so an XL DiT reserves XL activations instead of the default profile.
- **The reserve comes out of the KV cache, never out of the LM weights — and never below what the LM can legally need.** The floor is what nano-vllm's scheduler actually requires: blocks for a full `max_model_len` window, doubled because classifier-free guidance (`lm_cfg_scale > 1`, which songmaker sends on every request) schedules the conditional and the unconditional sequence as a pair. The floor is derived from the checkpoint's own `config.json` (layers × KV heads × head dim × dtype), not from an estimate table — for `acestep-5Hz-lm-4B` that is 2 × 4096 tokens × 144 KB = **1.13 GB**. When the reserve would cut into that floor, the shortfall is logged with the track length that *is* supported; when even the floor does not fit, the LM fails to initialize with that message instead of the DiT hitting an OOM or nano-vllm raising `Insufficient KV cache to schedule sequence` mid-generation. The `min(0.9, …)` ratio clamp logs a warning when it caps, too.
- **Memory the allocator cannot see is subtracted up front.** nano-vllm sizes the KV cache against PyTorch's allocator bookkeeping, which misses the CUDA context and fragmentation the driver reports — 1.42 GB at LM init in the measurement below, and still 1.24 GB when the KV cache was allocated. Without that correction every gigabyte reserved for the DiT was spent twice.

Measured on this RTX 3090 (23.53 GiB usable, xl-turbo + `acestep-5Hz-lm-4B`, 165s track, pre-flight bypassed so the run could complete):

| | before the fix (measured) | after the fix (same inputs) |
|---|---|---|
| LM ratio | 0.915 → clamped to 0.900, silently | 0.836, clamp not reached |
| KV cache | 2.46 GB / 17.9k tokens (≈2 CFG pairs) | 1.13 GB / 8.2k tokens (exactly one CFG pair of 4096-token windows) |
| free for the DiT | 1.28 GB | 2.43 GB |
| longest xl-turbo take that passes, batch 1 | ~96s | ~232s |

The DiT stage itself peaked at 23415 MiB of 24576 MiB against a 22813 MiB plateau while the LM ran — 0.59 GB where the pre-flight demanded 1.88 GB. The pre-flight is therefore still conservative by roughly a factor of three; the point of the fix is that the LM now respects that conservatism instead of contradicting it.

The KV cache is a floor, not a budget that shrinks with track length: one CFG pair of full context windows costs the same 1.13 GB whatever the track is. The LM's own 4096-token window only becomes the binding limit near ACE-Step's 600s ceiling (the 5 Hz LM emits 5 codes per second of audio — 825 codes for the 165s take above — plus the prompt), so on this card the DiT reserve binds first, at ~232s.

Two numbers describe that limit and they are not the same: the LM's startup warning names **~172s**, the pre-flight accepts up to **~232s**. The warning counts the reserve's own `DIT_RESERVE_HEADROOM_GB` slack, the pre-flight does not — the warning is the length that would still have half a gigabyte of margin, the pre-flight is where the estimate runs out. Tracks between the two pass, with less slack than the reserve aims for.

### The batch cliff

The pre-flight's demand scales with the batch size, and so does the reserve — but the reserve is sized once, at LM init, for `ACESTEP_LM_DIT_RESERVE_BATCH` (default 1, this deployment's real usage: songmaker sends `count=1` per request). With the 2.43 GB the LM leaves on this card:

| batch | pre-flight demand at 165s | longest take that passes |
|---|---|---|
| 1 | 1.88 GB | ~232s |
| 2 | 3.25 GB → refused | ~116s |
| 8 | 11.5 GB → refused | refused even at 60s (demand 4.5 GB) |

A refused batch job fails cleanly and its message names the remedy — `Insufficient free VRAM: need ~X GB, only Y GB available. Reduce batch size (currently N) or audio duration (currently Ns).` Raising `ACESTEP_LM_DIT_RESERVE_BATCH` makes the LM hold that room back on a card that *has* it; on this 24 GB card with the 4B LM there is nothing left to hold back (the KV floor already binds), so the real remedies for batch work here are a shorter track or a smaller LM.

`ACESTEP_LM_DIT_RESERVE_DURATION_S` is the other lever: lowering it hands the LM a larger KV cache (better for long lyrics), raising it hands the DiT more room. This deployment leaves both unset and takes the tier default, which on a 24 GB card with the 4B LM lands in the capped case and says so once per subprocess start.

### Batch reduction is surfaced, not refused

The pre-flight above only ever sees the batch size it's handed — and it isn't handed the one the caller asked for. `memory_utils.py:_vram_guard_reduce_batch()` runs first, inside `_prepare_generate_music_runtime()`, and can shrink a requested `batch_size` down to what free VRAM actually supports (e.g. 2 → 1) *before* `_vram_preflight_check()` ever runs on the (already-shrunk) number. The fork does not turn this into a hard refusal: it delivers what VRAM allows, but never silently. The fork now threads both numbers through the same job-result path `error` rides on:

- `GenerateMusicRequestMixin._prepare_generate_music_runtime()` returns `requested_batch_size` alongside the already-existing `actual_batch_size`.
- `_build_generate_music_success_payload()` puts both on the handler's result dict as `requested_batch_size` / `delivered_batch_size`.
- `inference.py`'s `GenerationResult` carries them through to `build_generation_success_response()` and `jobs/local_cache_updates.py:update_local_cache()` — the same `/query_result` payload `error` rides on.

On the songmaker side, `songmaker_acestep_engine.models.ResultItem`/`AceStepResult` parse the two fields (mirroring `error`/`status_message`). `StoredGenerationParams.batch_size` persists the *requested* side onto `Generation.generation_params` whenever it isn't the trivial default of 1 (which `ParamControls`/`acestep-param-fields.ts` expose as an editable knob). The chain is wired all the way through the worker: `songmaker_acestep_worker.models.GenerationTaskResult` and `src/songmaker_cli/scheduler.py`'s `GenerationTaskResultDTO` both carry `delivered_batch_size` (kept in lockstep by `tests/songmaker_cli/test_scheduler.py::test_dto_keys_match_worker_model_fields`, a drift guard), `wrapper.py`'s `default_generate_runner` copies `AceStepResult.delivered_batch_size` onto the task result, and `persist_generation_row()` writes `StoredGenerationParams.delivered_batch_size` onto the generation — but only when it actually diverges from the requested `batch_size` (the fork always reports a concrete delivered count, matching or not, so the persistence layer is what keeps an unreduced batch from adding noise to every row).

`TakeRow.svelte`'s `batchReduction` turns the pair into a `⚠ N of M` badge on the take row (the same pattern as the model badge) whenever both are present and differ. The take recipe panel (`recipe-summary.ts`) shows the same value next to "Batch Size" under Model & Sampling — `delivered_batch_size` isn't an editable `ParamControls` knob, so it gets an explicit registry-adjacent entry rather than falling into the generic "Other" catch-all.
