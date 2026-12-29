# Songmaker

AI-powered song generation platform. Create albums and songs with lyrics + style prompts, generate music via [ACE-Step](https://github.com/ace-step/ACE-Step), auto-master to MP3, and score quality.

SvelteKit frontend + FastAPI backend + PostgreSQL + Redis + job workers + GPU ACE-Step worker.

## Deployment and the test stack

The platform serves Songmaker: it runs the web app, both job workers, the ACE-Step GPU worker, PostgreSQL, Redis and the S3 object store (the web's bucket, `SONGMAKER_S3_BUCKET`, is read for a take's audio and covers before the audio volume) from the images the Release workflow pushes. This repository ships no deploy file.

[`docker/docker-compose.test.yml`](docker/docker-compose.test.yml) is the test stack: CI's e2e boot, the GPU and Voices probes and local e2e runs boot it with throwaway secrets. CI's e2e job and a local browser run boot and remove it with `scripts/e2e_stack.sh`; [docs/runbooks/e2e-local.md](docs/runbooks/e2e-local.md) runs the browser tests against it. The ACE-Step worker runs only in the `gpu` profile.

## Operations

- **Updates:** the platform deploys a release tag (`vYYYY.MM.DD.N` on `main`) through Flux; songmaker's head, after agreeing the deployment with platform's head, dispatches the Release workflow with a version, which gates `main`, pushes the images to GHCR and sets the tag, and a merge to `main` alone deploys nothing.
- **Backup:** PostgreSQL and the audio volume are backed up together and restored by the platform's k8up (platform `docs/runbooks/restore-a-database.md`, which names songmaker's audio files). What is left under the bucket's `queue-streams/` prefix needs none: the web sweeps it.
- **Container confinement:** [docs/security.md](docs/security.md#container-confinement).

## Development

The commands for local tests and the static checks are in [AGENTS.md](AGENTS.md#commands); the lint and type checks CI runs, test structure and coverage gates are in [docs/testing.md](docs/testing.md). The live app never runs from the local `.venv`. Run `bash scripts/setup_git.sh` once per clone: it registers the git merge driver that merges `en.po` entry by entry (worktrees share it); without it git merges the catalog line by line.

## Docs

- [AGENTS.md](AGENTS.md): commands, rules and owners. Read this first if you are contributing.
- [docs/VISION.md](docs/VISION.md): what Songmaker does, who uses it today, and what it deliberately is not
- Ruled product sentences, one page per surface: [catalog](docs/catalog.md), [library](docs/library.md), [generation](docs/generation.md), [co-writer](docs/co-writer.md), [sharing](docs/sharing.md)
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): the overview: context, building blocks, the generate flow, deployment
- [docs/architecture.md](docs/architecture.md): the frontend's layers, history, Now Playing, share pages and API client
- [docs/security.md](docs/security.md): auth, sessions, CSRF, rate limiting, security headers, trust boundaries
- [docs/testing.md](docs/testing.md): test structure, fixtures, coverage targets
- [docs/acestep.md](docs/acestep.md): ACE-Step integration, model variants, worker pool, generation parameters
- [docs/navigation.md](docs/navigation.md): the rules of navigation, each under the ID its test cites
- [docs/mockups/](docs/mockups): pictures of surfaces not built yet

## License

MIT
