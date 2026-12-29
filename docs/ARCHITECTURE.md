# Songmaker architecture

For an engineer changing Songmaker: which parts exist, who talks to whom, and how a take comes to be. What the product does is in [the vision](VISION.md); the detail of each part is in the documents [the README](../README.md#docs) lists.

## Context and scope

Musicians use Songmaker in a browser; their own agents, and agents with an account of their own, reach the same API on `/mcp`. Four systems stand outside.

```mermaid
flowchart LR
    musician([Musician]) -->|browser| songmaker[Songmaker]
    agent([Agent]) -->|/mcp| songmaker
    songmaker -->|sign-in| keycloak[Keycloak]
    songmaker -->|co-writer turn, cover picture| gateway[Agent gateway]
    songmaker -->|daily evidence anchor| ots[OpenTimestamps calendars]
    platform[Platform] -.->|runs, backs up, monitors| songmaker
```

*Who and what is outside Songmaker. Source: `songmaker_cli/server.py` and `songmaker_cli/agent/`.*

## Building blocks

Every request, whether from the web UI, a person's token or an agent, reaches one API in the web container. Anything that takes long becomes a job row that a worker claims.

```mermaid
flowchart LR
    web["songmaker-web<br/>FastAPI API + SvelteKit app"]
    music["songmaker-music-worker<br/>no GPU, orchestrates"]
    score["songmaker-scoring-worker<br/>Whisper, AudioBox"]
    ace["songmaker-acestep-worker<br/>GPU, ACE-Step"]
    pg[("PostgreSQL<br/>all data, job rows")]
    redis[("Redis<br/>sessions, rate limits,<br/>wakes, worker heartbeats")]
    files[("Audio volume<br/>takes, covers")]
    store[("Object store<br/>takes, covers")]
    web --> pg & redis & files & store
    music --> pg & redis & files
    score --> pg & redis & files
    music -->|HTTP and SSE| ace
    ace -->|registers| web
    ace -->|heartbeats| redis
```

*Which container does what, and who calls whom. Source: `docker/docker-compose.test.yml`.*

- **PostgreSQL is the source of truth.** A job is a committed row; [Persistence and jobs](#persistence-and-jobs) says how a worker finds it.
- **The music worker holds no GPU.** It claims `generate` jobs, picks an online ACE-Step worker through the scheduler, and masters what comes back. The ACE-Step workers own the GPU, one per GPU, and their number is a deployment choice.
- **Scoring is separate work.** The scoring worker claims `score` jobs and scores a take.
- **The co-writer runs inside the web container.** Its turn calls the agent gateway.

`.importlinter` holds the Python structure; `frontend/eslint.config.js` and `share-import-boundary.test.ts` hold the frontend's: API calls go through `lib/api`, only `historyController.ts` writes history, share pages import no signed-in state.

## The generate flow

From a person's request to a playable take.

```mermaid
sequenceDiagram
    actor M as Musician
    participant W as songmaker-web
    participant P as PostgreSQL
    participant R as Redis
    participant MW as music-worker
    participant A as acestep-worker
    M->>W: POST /api/songs/{id}/generate
    W->>W: rate limit, ownership check
    W->>P: job row, committed
    W-)R: wake queue/music
    W-->>M: job id
    R-)MW: wake
    MW->>P: claim the next due queued row
    MW->>R: admit one online worker
    MW->>A: load, upload inputs, generate
    A-->>MW: progress until done
    MW->>A: fetch the take
    MW->>MW: splice for a repaint, master, encode MP3
    MW->>P: take and its event, job completed
    M->>W: GET /api/jobs/{id}/stream
    W-->>M: progress, then the finished take
    M->>W: GET /audio/{owner_id}/{filename}
```

*The path of one generate request. Source: `generation_api.py`, `job_queue.py`, `jobs/generation.py` and `scheduler.py`.*

A job that cannot run fails with a named reason the musician reads on the surface: no worker online, a model that does not load, too little GPU memory.

## Deployment

The platform runs every block from the images the Release workflow pushes and owns the cluster, the backup and the alerts; this repository ships no deploy file. [The README](../README.md#deployment-and-the-test-stack) says how a release reaches it and how the test stack boots.

- **Test stack.** `docker/docker-compose.test.yml` runs the same blocks, the ACE-Step and scoring workers in its `gpu` profile, for CI's end-to-end boot, the probes and local runs.
- **Migrations.** The migrate init container (`songmaker-migrate` in the test stack) is the one owner of migrations: it runs `alembic upgrade head` before any app process starts.
- **Evidence anchor.** The only process that reaches the internet; the platform's manifests define it.

## Crosscutting concepts

### Sign-in

Sign-in, sessions and the request security layers are the `webauth` library's, with songmaker's layers in its two slots. Songmaker supplies its stores and request policies, and the library never reads songmaker's settings.

### Persistence and jobs

The row is the queue entry. A job's arguments live in its `jobs.payload`, committed with the row. A worker claims the oldest due queued row with one conditional update, so a job reaches one worker. A wake only tells a worker to look now; a poll every five seconds finds a row whose wake was lost, and a flush of Redis or a web process that dies after its commit loses no job. Before it creates a generation's row, the web process reads whether a music worker and an ACE-Step worker are online; a generation nothing can run commits already failed, so no worker claims it before the refusal.

Every process writes its owner id on the jobs it runs and holds a lease in Redis under it, renewed every five seconds and lasting fifteen. A web process fails the active jobs of an owner whose lease is gone with one restart verdict, so a crashed worker's jobs end within the lease span plus a tick, and a clean stop's within a tick. A lease it cannot read (an unreachable or freshly emptied Redis) is `unknown` and fails nothing. A worker's readiness probe reads its record of the lease.

A claimed job cut at its time limit or by a shutdown ends through one owner, `WorkerBase`. At the limit it writes the verdict before it cancels the task, so the ended row refuses whatever the task still writes. A shutdown writes nothing and leaves the row to the lease; a score's thread survives the cancel and may still write its own end.

Stale-job recovery is one rule over one policy table (`STALE_JOB_THRESHOLDS`, `job_timing.py`), run by the web process's lifecycle loop: a queued job fails by its worker's signal and its age, a running job by its heartbeat. The loop reads the signals from Redis; the query layer never does. Each failure is conditional on what was read, so a heartbeat or completion that lands first wins.

A cancel may reach any web process. Only the job id travels on a wake: the process drawing the cover or running the turn reads the job from PostgreSQL and stops it. A committed cancel also refuses the turn's later tool edits and the cover's publication, so a lost wake lets neither land.

A take commits its `generation.created` event under a per-user cursor in its own transaction. The event's song and take ids are not foreign keys, so history survives their deletion. A client that reconnects replays from its cursor or is told to resync; the database, not Redis, is the authority.

Row locks follow one order. A take's persist locks its job, then its reference recording, then its song. Admission locks the song; a save locks the reference it sets, then the song; a reference delete takes the reference alone. Purge runs serialize on their own lock, and a purge locks its songs before their takes. Several songs or takes are locked in id order (`lock_songs`, `lock_takes`), and every take deletion goes through `delete_takes`.

A take's evidence record commits with the take; no record, anchor or proof is ever changed, and a record goes only with its take. The evidence anchor stamps one day at a time. For each past UTC day that has evidence records no earlier day holds, it submits their Merkle root to the OpenTimestamps calendars and accepts the day once at least two answer; a later run upgrades a day's proof when a calendar has a Bitcoin attestation. Every record is anchored exactly once. Songmaker never checks a Bitcoin block: `ots verify` does that outside.

### Observability

Every process, the evidence anchor included, writes only [logline](https://github.com/overnightworks/logline)'s JSON lines to stdout under its own service name (`songmaker-web`, `songmaker-music-worker`, `songmaker-scoring-worker`, `songmaker-acestep-worker`, `songmaker-anchor-evidence`). Each claimed job runs in a trace of its own and ends with one `queued_job.ended` line carrying `job_id`, `duration_ms` and `outcome`; the anchor ends with `cron_job.ended`. An alert on a failed job or cron reads those lines. A line names a person by `sub` and a duration by `duration_ms`, because logline drops fields named like its deny list.

`/metrics` and `/health/details` sit behind the monitoring token. The platform's Prometheus scrapes `/metrics` and owns every alert rule; this repository ships none. `songmaker_last_job_failure_timestamp_seconds` skips a co-writer turn or cover suggestion that ended with a named agent problem: the person reads that reason on the surface, and the gateway's owner watches the gateway.

`/health` is readiness: it answers 503 exactly while PostgreSQL or Redis does not answer. A lease, lock or worker is contended across pods and never decides it, so a second pod turns Ready beside the first. A status degraded by such a cause stays 200, because a 503 over another container's GPU would block the deploy that fixes it.

## Constraints and reasons

- **One code path.** The web UI, a person's token and their agent's `/mcp` routes reach the same API, and the CLI only starts the server. A second path would need its own ownership checks and drift from the first.
- **Responses are built from the stored object.** `from_orm()` builds every response model, and the generated frontend types follow `api_models/`, so no hand-kept mapping sits between the database and the surface.
- **Audio carries the AI mark.** Generated audio and generated album covers carry the IPTC digital source type `trainedAlgorithmicMedia`, the machine-readable marking of Art. 50(2) of the AI Act; an uploaded cover is not AI-generated and does not.
- **Redis is required, and nothing in it is the only copy.** The web process waits for Redis at start and does not serve without it, because sessions' signals, rate limits and leases need it. Each route's limiter fails closed or open by its own policy. Job rows, owner stamps and evidence stay in PostgreSQL, so losing Redis costs a poll's delay and one more run of the idempotent crons.
- **Scoring is its own queue and process.** Its device and number of places scale apart from generation. Each scorer reports `ok`, `failed`, `timed_out` or `skipped`, and a run replaces only the stored values of the scorers that came back `ok`, so a failure keeps the value of an earlier run.
- **The scorer child holds no credential and is killed on timeout.** It loads third-party model weights, so its secret environment is scrubbed. A scorer over budget leaves a thread holding GPU memory that only the end of the process frees, so the run recycles the child. The watchdog sits above the slowest scorer's budget, so it never discards values a run produced, and the job bound sits above the watchdog.
- **Generation's clocks are ordered.** ACE-Step's poll window, the stream read timeout, the generate reaper and the worker's bound per take rise in that order, so the nearest clock catches each failure; the settings refuse another order. The job bound is the last resort: it ends the local job, not the ACE-Step task.
- **A deploy drains jobs.** A stopped music or scoring worker finishes its running job within `WORKER_DRAIN_TIMEOUT`; the platform's grace period must stay above it and the stop work, so a change moves both.
- **Database and audio are backed up and restored together.** One without the other leaves rows with no file or files with no row; the platform owns the schedule and the runbook. Album covers sit at `covers/{album_id}/` and song covers at `song-covers/{song_id}/`, not under `covers/songs/`, because an album slug can be `songs`.
- **A process holds at most pool size, overflow and one connection.** The one is headroom for the start-up engines that close before the pool opens. The ACE-Step worker opens no database. The platform sets the pool values and owns their sum against PostgreSQL's `max_connections`.
- **A process starts only on a migrated database.** `init_db` raises when the stored revision is not the script head and never migrates or stamps; the orchestrator restarts the process until the head matches. A failed migration rolls back, so the old processes keep serving. Migrations are expand-then-contract, because the old processes run against the migrated schema.

## Not chosen

- **A command-line client with its own path to the data.** It would duplicate the ownership and validation the API holds; the CLI starts the server and nothing more. Reopened if a task must run with the server down.
- **ACE-Step inside the music worker.** Ending its process is the only clean release of its GPU memory, and its restarts stay independent of the orchestrator. Reopened if ACE-Step unloads a model without leaving memory behind.

## Risks

- **The GPU is shared with speech.** Its use is agreed with speech's head. Each ACE-Step worker bounds its loaded models by an LRU budget (`VRAM_BUDGET_GB`) and reports its use by heartbeat; scoring adds to the same card when `SCORING_DEVICE` is `cuda`. Too little memory fails a job with a reason the musician reads.
- **A hung migration blocks every upgrade.** The advisory lock that serialises migrations has no `lock_timeout`.
- **A Redis outage takes the web pods out of rotation.** Every pod reports not Ready until Redis answers (see Observability) and returns on its own without a restart.
- **A process that loses its lease while it lives has its jobs failed.** A Redis outage longer than the lease span lets a sibling fail them with the restart verdict; every later write to those jobs is refused.
