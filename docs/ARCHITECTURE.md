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
    store[("Object store<br/>queue-stream snapshots")]
    web --> pg & redis & files & store
    music --> pg & redis & files
    score --> pg & redis & files
    music -->|HTTP and SSE| ace
    ace -->|registers, heartbeats| web
```

*Which container does what, and who calls whom. Source: `docker/docker-compose.test.yml`.*

- **PostgreSQL is the source of truth.** A job is a committed row; a Redis wake only tells a worker to look now, and a poll finds a row whose wake was lost.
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
    MW->>A: admit one online worker, load the model, generate
    A-->>MW: progress until done
    MW->>A: fetch the take
    MW->>MW: splice for a repaint, master, encode MP3
    MW->>P: take and its event, job completed
    M->>W: GET /api/jobs/{id}/stream
    W-->>M: progress, then the finished take
    M->>W: GET /api/audio/{owner_id}/{filename}
```

*The path of one generate request. Source: `generation_api.py`, `job_queue.py`, `jobs/generation.py` and `scheduler.py`.*

A job that cannot run fails with a named reason the musician reads on the surface: no worker online, a model that does not load, too little GPU memory.

## Deployment

The platform runs every block from the images the Release workflow pushes and owns the cluster, the backup and the alerts; this repository ships no deploy file. [The README](../README.md#deployment-and-the-test-stack) says how a release reaches it and how the test stack boots.

- **Test stack.** `docker/docker-compose.test.yml` runs the same blocks, the ACE-Step and scoring workers in its `gpu` profile, for CI's end-to-end boot, the probes and local runs.
- **Migrations.** The migrate init container (`songmaker-migrate` in the test stack, the platform's init container live) is the one owner of migrations: it runs `alembic upgrade head` before any app process starts.
- **Evidence anchor.** A daily CronJob with the music-worker image is the only process that reaches the internet.
