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
    MW->>A: load the model, generate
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

### Persistence and jobs

The row is the queue entry. A job's arguments live in its `jobs.payload`, committed with the row. A worker claims the oldest due queued row with one conditional update, so a job reaches one worker. A wake only tells a worker to look now; a poll every five seconds finds a row whose wake was lost, and a flush of Redis or a web process that dies after its commit loses no job. Before it creates a generation's row, the web process reads whether a music worker and an ACE-Step worker are online; a generation nothing can run commits already failed, so no worker claims it before the refusal.

Every process writes its owner id on the jobs it runs and holds a lease in Redis under it, renewed every five seconds and lasting fifteen. A web process fails the active jobs of an owner whose lease is gone with one restart verdict, so a crashed worker's jobs end within the lease span plus a tick, and a clean stop's within a tick. A lease it cannot read (an unreachable or freshly emptied Redis) is `unknown` and fails nothing. Queued rows stay for a replacement worker to claim.

A claimed job that has to be cut ends through one owner, `WorkerBase`, which runs each job as a task of its own. At the job's time limit (the type's limit, once for each take of a generation or recording of a voice training) it first ends the row `failed` as too long (`timeout`) and then cancels the task, so the ended row refuses whatever the task still writes. A shutdown cancels a task still running after the drain and writes nothing: the row fails with the restart verdict once the worker's lease is gone. A score is the exception, since the cancel does not stop its thread, which may still write an end of its own.

Stale-job recovery is one rule in one policy table (`STALE_JOB_THRESHOLDS`, `job_timing.py`), run by the web process's lifecycle loop for every job type. The loop reads each type's worker signal (`alive`, `dead` or `unknown`) from Redis and hands it to the rule; the query layer never reads Redis.

- A queued job whose worker is `dead` fails once the restart grace has passed.
- A queued job whose signal is `unknown` fails once it has waited past the queued-age guard.
- A queued job whose worker is `alive` ignores that guard and fails only after a full queue could have run.
- A running job fails when its heartbeat stops for the type's threshold.

Each failure is a conditional update on the status and heartbeat the loop read, so a heartbeat or a completion that lands first wins. A job type without a row in the table is a loop failure that `/health/details` shows, never a skipped type.

The evidence anchor stamps one day at a time. For each past UTC day that has evidence records no earlier day holds, it submits their Merkle root to the OpenTimestamps calendars and accepts the day once at least two answer; a later run upgrades a day's proof when a calendar has a Bitcoin attestation. Every record is anchored exactly once. Songmaker never checks a Bitcoin block: `ots verify` does that outside.

### Observability

Every process, the evidence anchor included, writes only [logline](https://github.com/overnightworks/logline)'s JSON lines to stdout under its own service name (`songmaker-web`, `songmaker-music-worker`, `songmaker-scoring-worker`, `songmaker-acestep-worker`, `songmaker-anchor-evidence`). Each claimed job runs in a trace of its own and ends with one `queued_job.ended` line carrying `job_id`, `duration_ms` and `outcome`; the anchor ends with `cron_job.ended`. An alert on a failed job or cron reads those lines. A line names a person by `sub` and a duration by `duration_ms`, because logline drops fields named like its deny list.

`/metrics` and `/health/details` sit behind the monitoring token. The platform's Prometheus scrapes `/metrics` and owns every alert rule; this repository ships none. `songmaker_last_job_failure_timestamp_seconds` skips a co-writer turn or cover suggestion that ended with a named agent problem: the person reads that reason on the surface, and the gateway's owner watches the gateway.

`/health` is readiness and means this process can serve: it answers 503 exactly while PostgreSQL or Redis does not answer. A lease, a lock, a worker or an ACE-Step worker is contended across pods and never decides readiness, so a second pod turns Ready while the first holds them. A degraded status for such a cause stays a 200: a 503 would fail the web container's own healthcheck over another container's GPU and block a deploy for the length of the outage a fix is meant to end.

## Constraints and reasons

- **One code path.** The web UI, a person's token and their agent's `/mcp` routes reach the same API, and the CLI only starts the server. A second path would need its own ownership checks and drift from the first.
- **Responses are built from the stored object.** `from_orm()` builds every response model, and the generated frontend types follow `api_models/`, so no hand-kept mapping sits between the database and the surface.
- **Audio carries the AI mark.** Generated audio and generated album covers carry the IPTC digital source type `trainedAlgorithmicMedia`, the machine-readable marking of Art. 50(2) of the AI Act; an uploaded cover is not AI-generated and does not.
- **Redis is required, and nothing in it is the only copy.** The web process waits for Redis at start and does not serve without it, because sessions' signals, rate limits and leases need it. Each route's limiter fails closed or open by its own policy. Job rows, owner stamps and evidence stay in PostgreSQL, so losing Redis costs a poll's delay and one more run of the idempotent crons.
- **Scoring is its own queue and process.** Its device and number of places scale apart from generation. Each scorer reports `ok`, `failed`, `timed_out` or `skipped`, and a run replaces only the stored values of the scorers that came back `ok`, so a failure keeps the value of an earlier run.
- **The scorer child holds no credential and is killed on timeout.** It loads third-party model weights, so it is spawned with the secret environment scrubbed, and no scorer calls a provider. A scorer that blows its budget is abandoned but its thread still holds GPU memory; the run recycles the child, and the watchdog kills it, because only the end of the process frees that memory. The watchdog sits above the slowest scorer's budget so it never discards values a run produced, and the job bound sits above the watchdog.
- **Generation's clocks are ordered.** ACE-Step's 600 s poll window is below the scheduler's 630 s stream read timeout, which is below the generate reaper threshold, which is below the worker's bound for one take; a generate job's bound is that once for each take it makes. Each failure is then caught by the nearest clock, the settings refuse to load in another order, and the job bound is the last resort: it ends the local job and does not cancel the ACE-Step task, which runs on.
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
