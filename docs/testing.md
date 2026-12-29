# Testing Guide

## Running Tests

GitHub CI explicitly sets `-n auto` for parallel test runs and owns the full suite.

The tests run in random order (`pytest-randomly`): each run prints its seed in the header, and an order-dependent failure is reproduced by passing that seed, `pytest -p randomly --randomly-seed=<n> <files>`.

A backend run with `TEST_SHARD=i` and `TEST_SHARDS=n` (1 ≤ i ≤ n) keeps the tests whose node id hashes into shard i of n and reports the rest as deselected; the partition is the same in every xdist worker and test order. Setting only one of the two, or a value outside that range, ends the run before any test runs. CI cuts the backend into three such shards; the `Backend (Python 3.14)` job compares the node ids of the newest report of each shard with one unsharded collection, and is red unless each collected test is in exactly one report.

```bash
# Backend — targeted (local / agents)
pytest tests/songmaker_cli/db --tb=short
pytest tests/songmaker_cli/test_library_pool.py tests/songmaker_cli/test_playlist_api.py
# PostgreSQL and Redis tests — a disposable server of each per run, -n auto
scripts/test_postgresql.sh tests/songmaker_cli/test_db_postgresql.py
scripts/test_postgresql.sh tests/songmaker_cli/test_acestep_state_redis.py

# Frontend — targeted (local / agents)
cd frontend && pnpm exec vitest run src/lib/stores/player.test.ts

# Full suite — CI only, or when the operator asks
coverage run --rcfile=.github/workflows/coveragerc-ci.ini -m pytest tests/ -n auto
coverage combine --rcfile=.github/workflows/coveragerc-ci.ini
coverage report --rcfile=.github/workflows/coveragerc-ci.ini --show-missing
cd frontend && pnpm check && pnpm lint && pnpm test:coverage && pnpm build
```

## Static analysis (SonarCloud)

GitHub CI calls the SHA-pinned `overnightworks/quality` reusable gate from `.github/workflows/ci.yml`. Its `quality / verdict` check combines `quality check`, Sonar findings and the mandatory job names in [`quality/config.toml`](../quality/config.toml). Failed or skipped dependencies still reach the verdict; cancelled runs do not start the caller. There are no actor or fork exclusions: missing `SONAR_TOKEN` fails closed, including tokenless forks. Dependabot needs the separately configured Dependabot secret.

The backend and frontend producers retain their separate coverage artifacts. The `coverage` assembly job downloads both, requires nonempty XML and LCOV reports, and uploads exactly those files as `coverage`, replacing the artifact on reruns. The gate restores it into the checkout; [`sonar-project.properties`](../sonar-project.properties) therefore names `coverage.xml` and `frontend-coverage/lcov.info`. The [SonarCloud project page](https://sonarcloud.io/project/overview?id=overnightworks_songmaker) shows the resulting analysis and coverage.

Findings from the run's own analysis block the verdict, including accepted and false-positive findings; the required bar is zero. The gate owns scan waiting and findings evaluation, so the properties file has no wait override or rule exemptions; the one rule exemption is the `[[sonar.allow]]` entry of [`quality/config.toml`](../quality/config.toml). On pull requests, existing default-branch Sonar findings are reported by default; `quality check` findings still block. This verdict does not replace SonarCloud's native coverage-on-new-code or hotspot-review gate: verify its actual check/rules status and keep it green wherever required.

A ruled sentence of `docs/*.md` is a list item that opens with its ID and a colon (`- REQ-SHARE-18: ...`). A test cites it by opening its Python docstring or its `it(` or `test(` title with the ID; quality's `spec-citation` rule is always on and holds no list, so an ID no test cites is red. A table-driven `it.each` title is not read, so an ID its tests prove needs a bare `it(` or `test(` that cites it.

Adoption is complete only after authenticated enforcement checks and the post-merge main run prove the verdict and both reports. The operator enables `quality_gate=true` after a green verdict and verifies the required context is exactly `quality / verdict`; older open PRs must merge main to supply that check. Automatic analysis must be off. Red main blocks deployment; retain the last green deployment and forward-fix. Any temporary enforcement rollback requires an explicit operator ruling.

The scope covers `src`, `frontend/src` and `scripts`. Backend `tests`, frontend unit tests, and frontend E2E tests are test scope. It excludes the vendored ACE-Step fork (`vendor/**`, maintained in its own repository), generated test artifacts (`frontend/e2e/test-results/**` and `frontend/playwright-report/**`), planning material (`plans/**`), dependencies (`**/node_modules/**`), SvelteKit output (`**/.svelte-kit/**`), and frontend build output (`frontend/build/**`). These are not product code and would distort the analysis.

Coverage exclusions are intentionally narrower and identical in `.github/workflows/coveragerc-ci.ini` and `sonar-project.properties`, except `scripts/**`, which only the Sonar side names because the `source_pkgs` of `coveragerc-ci.ini` never measure `scripts` and its lines would otherwise read as 0 % new code: `src/songmaker_cli/main.py` (CLI entry point and local recovery commands); `src/songmaker_cli/scoring/audiobox_aesthetics.py` and `src/songmaker_cli/scoring/emotional_dynamics.py` (heavy model runtime absent from CI); `src/songmaker_cli/scoring/text_accuracy.py` (Whisper model absent from CI); `src/songmaker_cli/db/migrations/versions/**` (historical Alembic/PostgreSQL deployment artifacts); `frontend/src/service-worker.ts` (browser/build runtime proven outside Vitest coverage); and `src/songmaker_cli/words.py` and `frontend/src/lib/words/**` (written by `design-catalogs` and proven by its `--check`). Testable scorers remain measured.

### Parallel Execution

CI runs tests in parallel via `pytest-xdist` (`-n auto` uses all CPU cores). All tests are isolated:
- Each test gets its own `tmp_path` for files
- A database test gets its worker's own PostgreSQL database, reset to its migrated state after the test (see [Database Tests](#database-tests))
- A test that needs a running worker arranges real leases on the app's fake asyncio Redis (`hold_a_worker_lease`) and a GPU worker's heartbeat there (`publish_worker_heartbeat`), never a patch of a liveness helper
- The `_reset_settings_cache` autouse fixture clears `Settings` per-test state
- Settings singletons are reset by fixtures; scorer model caches live in subprocesses
- Heavy scorer tests are excluded from CI coverage because the CI image doesn't ship the Whisper/provider model runtimes; the BPM, silence, and spectral scorers are measured because CI installs the `signal` extra (see `.github/workflows/coveragerc-ci.ini`)

### Database Tests

Every database test runs on a real PostgreSQL; no test uses another database engine.

**Running.** `scripts/test_postgresql.sh <files and pytest arguments>` starts a disposable container of Compose's PostgreSQL image, one of Compose's Redis image and one of Compose's Garage image, runs pytest against them and removes all three. Tests that need a Redis server (`tests/songmaker_cli/test_acestep_state_redis.py`) run this way too: the script exports the Redis container's address as `TEST_REDIS_URL`, and `tests/support/redis_server.py` gives each xdist worker its own Redis database on it, flushed before every case; a run without `TEST_REDIS_URL`, or with more workers than the server has databases, fails every Redis test. The Garage container serves the object store tests (`tests/songmaker_cli/test_object_store.py`, `tests/songmaker_cli/test_stored_files.py`, the queue-stream sweep and share tests, and every audio route): the script makes its bucket with `docker/scripts/make_garage_bucket.sh` and exports `TEST_S3_BUCKET` and the `AWS_*` variables the client reads; `tests/support/object_store.py` gives each case a queue-stream and a stored-file key prefix of its own in the shared bucket, and the `backend-shard` jobs get the same store from platform's garage action. It needs Docker and `.venv`, refuses to start under high machine load, caps the run and the container's lifetime, and does not use `probe-run`. Its header owns the limits and their values.

**Writing.** The database selection needs no marker: the case record (see CI PostgreSQL tests) decides from the fixture closure that a test is a database test. The `integration` mark of [Core and integration tests](#core-and-integration-tests) is a separate statement about imports. Pick the fixture by what the test needs:
- `pg_factory`: a session factory on this worker's migrated database; the fixture disposes its engine before the reset.
- `db_factory` and `seeded_db` (`tests/support/generation_job_world.py`): `pg_factory` together with `fresh_settings`, and on it a seeded user, album and song.
- `extra_pg_factory`: builds further migrated databases for a test that needs more than one; each is dropped afterwards.
- `empty_postgresql_url`: an empty database for a test that migrates it itself.
- `postgresql_url` and `postgresql_databases`: the worker's database URL and its owner, for a test that connects itself.

A test that takes `pg_factory` and `fresh_settings` lists `pg_factory` first, because `pg_factory` reads and caches the settings. A test closes every connection and disposes every engine it opens itself: a connection left open fails the test's teardown.

**Reset.** `tests/support/postgresql.py` owns the databases. Each run and xdist worker gets one database, named with the run and worker id and migrated through `alembic upgrade head`. After every test that used it, the owner locks every table under a lock and statement timeout, checks that the schemas and columns are those recorded after migration and the revision is at head, then empties every application table except `alembic_version` and restores the rows the migration seeded. Drift, or a check that cannot read the tables, fails that test before anything is removed, and the database is recreated; if that fails, or the first migration fails, every later database fixture of the worker errors with the original cause. A connection the test left open fails its teardown: one in a transaction makes the reset wait past its lock timeout, and every other client connected to the worker database while the reset holds its locks is found and ended before it can write, while one that connects only after the reset commits is the next reset's to find. The owner reports the open backends of that database (no SQL text) and terminates only those, before it restores a row. The administration URL names its database in its path; a query option that selects a database is refused. The owner never migrates, empties or drops the server's administration database, and it drops its own at the end of the run, also after an interrupt. `tests/test_postgresql_databases.py` proves these rules.

## Coverage Targets

- **CI backend**: three floors, all judged in the `backend-coverage` job of `.github/workflows/ci.yml`: `fail_under` of `.github/workflows/coveragerc-ci.ini` over lines and branches combined, judged by the `coverage xml` call of the "Combine backend coverage" step, and a line floor and a branch floor, each judged on its own by the "Coverage summary and floors" step, whose `env` owns the values. #2481 ends all three at 100 %. The job turns the raw coverage data of the three `Backend tests (shard n)` jobs (`coverage combine`, over each shard's newest attempt, the one whose report the `Backend (Python 3.14)` job compared) into the one `reports/coverage.xml` that Sonar reads. The "Coverage summary and floors" step reads that report, prints both measured percentages beside their floors in the step summary and fails below either; it also runs when `coverage xml` wrote the report and failed below `fail_under`. The shard jobs collect with `coverage run` over the same configuration, which judges no floor on a shard's part of the data, and join their per-process data files with `coverage combine` before uploading. The configuration turns branch measurement on, records relative paths and measures `songmaker_cli` + `songmaker_audio_engine` + `songmaker_acestep_engine` + `songmaker_acestep_worker` (the three heavy scoring modules are excluded; lightweight scoring modules remain measured, see `.github/workflows/coveragerc-ci.ini`). Its `source_dirs` adds `src/songmaker_cli/db/migrations`, because alembic loads `env.py` under a module name of its own, outside those packages. `backend-coverage` is a mandatory job in `quality/config.toml`, so a red floor turns `quality / verdict` red.
- **CI frontend**: `pnpm test:coverage` plus `pnpm build`. Vitest measures every `.ts` and `.svelte` file under `frontend/src/`, loaded by a test or not, except the test files and the test setup file (which Vitest leaves out itself; other test support under `src/tests/` is measured). The config excludes the generated `src/lib/words/**`, the re-export barrel `src/lib/index.ts` and `src/service-worker.ts` (browser/build runtime proven outside Vitest). Floors for statements, lines and branches on that set, and the preserved statement and line floors on `src/lib/**/*.ts`, live in `frontend/vitest.config.ts`, which owns the values.
- **CI PostgreSQL tests**: the `backend-shard` jobs (`.github/workflows/ci.yml`) together run every test, the database tests included, each against its own PostgreSQL service pinned to the platform's version (`TEST_DATABASE_URL`); a step before the tests turns off the service's `fsync`, `synchronous_commit` and `full_page_writes` and checks they took effect. It is the mandatory proof for migrations, concurrent writes and the locks that order them, transactional rollback, retention gaps and accounting; no other database stands in for these guarantees. `tests/support/database_case_record.py` decides which collected cases are database cases, by each case's fixture closure (it includes `postgresql_databases`, however a support helper reaches it), and records that as a `database_case` property in the junit report; `tests/support/node_id_record.py` records each case's `node_id` beside it. The `Backend (Python 3.14)` job reads those records over every shard's report and fails the build when a shard's report is missing, when no database case ran, when any recorded database case skipped, or when no reference quota case ran, and prints the case count of every module with one. A module skipped whole at collection would leave a record without a node id, which the identity check refuses, so a module that needs an absent dependency skips per test. One fixture in `tests/conftest.py` reads `TEST_DATABASE_URL`; a missing, malformed or unreachable server fails every database test, none skips. `tests/test_postgresql_url_owner.py` rejects a string or bytes constant containing `TEST_DATABASE_URL` in code anywhere under `tests/` but `conftest.py` and the check file itself, which has to name it; docstrings and comments are exempt, so any literal spelling of an environment read is caught. A computed environment key or a loop over `os.environ` gets past that check; only deliberate obfuscation does. The write-lock modules share `tests/support/postgres_lock_harness.py` (hold one writer at its commit, start the second, require through `pg_blocking_pids` that it waits behind the first). Component tables preserve draft references on the exact 409; desktop and 390px browser proof remains a separate landing requirement.
- **Resource-event transport**: `tests/songmaker_cli/test_resource_event_api.py` proves the full auth/session boundary, fresh/replay/gap/ahead protocol, paged retention races, exact user isolation, BIGINT-safe wire values, final production headers, 60-second termination (including a blocked outer ASGI send), Redis leases, and fail-closed limits. Protocol-generator tests remain deterministic and route tests use the real app/middleware stack.
- **CI Playwright**: measured and reported per project, never judged and never merged with Vitest's figures. The CI stack's web image is built with source maps (a build argument only `docker/docker-compose.test.yml` sets; a default build writes none), and `e2e/coverage-test.ts` records each test page's Chromium JavaScript coverage. Each shard uploads its raw recordings; after the shards, the `Browser suite` job merges a project's recordings, one store per shard, with `e2e/coverage-report.ts` into an LCOV file and an HTML report with `frontend/src/...` paths, uploaded as the `e2e-coverage-<project>-<attempt>` artifact beside the figures and collection time in the run summary. A step of that merge that fails or runs out of time shows as a warning and fails nothing. Pages from a spec's own `browser.newContext`, and popups, run unrecorded, so the report under-counts what those flows reach. The arms differ from Vitest's (a browser converter maps the minified bundle back to source, Vitest reads the dev-mode code), so the two reports are read side by side. A sweep reads the E2E report of the commit its slice builds on: an arm whose location that report shows reached gets no unit cell and is named "reached end to end".
- **Floors below 100 %**: every backend and frontend floor above sits below 100 %; #2481 raises them to 100 %.
- **Not measured**: `scripts/`, because the configuration's `source_pkgs` names only `songmaker_cli`, `songmaker_audio_engine`, `songmaker_acestep_engine` and `songmaker_acestep_worker`, so `scripts/` stays outside the coverage reports (Sonar scopes it but excludes it from coverage).

GitHub workflows (`.github/workflows/ci.yml` and `code-scanning.yml`) run on push/PR to `main`; `ci.yml` also runs on dispatch, and code scanning weekly. `e2e.yml` has no trigger of its own: `ci.yml` calls it as the `E2E` job, so the browser suite runs with every `ci.yml` run, under its concurrency group. The live checks are:

| Job | What |
|---|---|
| Backend static checks | `uv lock --check` · `ruff check src/ tests/` · `scripts/check_type_findings.py` (mypy with its pydantic plugin over `src/songmaker_cli`, ruff's `ANN401` over `src/`, and a nested-`Any` scan of `src/` for `dict[str, Any]`, against `scripts/check_type_findings.txt`; see below) · `scripts/check_no_silent_fallbacks.py src/` · `scripts/generate_types.py --check` · `design-catalogs --check` (every catalog is valid and `frontend/src/lib/words/` and `src/songmaker_cli/words.py` are what the generator writes from `frontend/src/lib/catalogs/`, with no stray file) · `scripts/check_refusal_keys.py` (see below); on `main` it alone writes the uv cache, since an entry written for a pull request is readable only by that pull request and counts against the shared quota |
| Backend tests (shard n) | pytest against a PostgreSQL service pinned to the platform's version (one database per xdist worker: dialect-specific migrations, concurrency, rollback, event retention gaps) a Redis service pinned like Compose's (`TEST_REDIS_URL`, one Redis database per xdist worker) and a Garage object store from platform's garage action (`TEST_S3_BUCKET`), on the tests of its shard, collecting coverage data judged in Combine backend coverage; each uploads its junit report and coverage data under a name of its shard and attempt. Each installs nothing at run time: the ffmpeg its tests run comes from the `dev` extra's locked `imageio-ffmpeg` |
| Backend (Python 3.14) | The mandatory aggregator: runs when a shard or the static checks fail, are cancelled or are skipped, and is red unless all succeeded; it also collects the tests and is red unless the newest report of every shard holds exactly the collected node ids, each once, then runs the database proof and the summary over every shard's report |
| Combine backend coverage | Combines the coverage data of each shard's newest attempt and judges the combined, line and branch floors (see Coverage Targets) |
| Quality | `quality / verdict`: `quality check`, Sonar findings, mandatory jobs and both coverage reports |
| Frontend | `pnpm check` · `pnpm lint` · `pnpm test:coverage` · `pnpm build` |
| E2E | Boots the CI stack (`docker/docker-compose.test.yml`: Postgres, Redis, web and the music worker; the stores start first, then the web image's `alembic upgrade head` runs against the empty database as platform's migrate init container runs it and `alembic_version` must equal the image's single head, then the apps boot in one `up --wait`, so a worker image that cannot start fails the boot), curl-smokes it (the anonymous `/health` answers only its status), then drives the library flows in Chromium against it, in shard jobs per Playwright project (`desktop`, `mobile`), the count being `SHARD_TOTAL` in `.github/workflows/e2e.yml`; each job cuts the project's files by `--shard` and has its own runner, stack and rate-limit window. `E2E / Browser suite` waits for every shard job of both projects and for the `webkit` leg (judged only by its leg result, not list-compared), runs even when one fails, is cancelled or is skipped, and is red unless all succeeded; it also lists each project's tests and is red unless the newest attempt of every shard reported exactly the listed tests, each once. |
| Render pass | Mandatory, and quality's `[languages] render_pass`: green only when the E2E run passed and `frontend/e2e/language-render.spec.ts`, which runs design's `assertRenderPass` on every surface in each further language at design's standard sizes inside the E2E legs, lists a test in both projects |
| Security | runs inside `quality / verdict`: quality's `python-security` rule (ruff's `S` rules; known false positives carry a `# noqa: S…` with its reason) · Python lockfiles are covered by quality's advisory rule (the frontend has only devDependencies, so no production audit applies, and its `pnpm-lock.yaml` is not audited until quality's advisory rule reads it) |

### No-silent-fallbacks check

`scripts/check_no_silent_fallbacks.py src/` has no per-violation allowlist. A
reported hit is a defect to fix, and a legitimate exception is expressed in
the code instead, as a narrow, documented role exemption tied to a specific
file's job:

- **Env reads** belong to the settings module of the package that needs them.
  All read forms count, including the ones carrying a fallback:
  `os.environ.get` / `.pop` / `.setdefault`, `os.getenv`, and `os.environ[K]`.
  Writes, `del`, augmented assignment, and `os.environ.copy()` are process
  state, not configuration, and are not reported. Three roles are out of
  scope, matched by path rather than by file name (so `api_models/settings.py`
  is still judged): `src/<package>/settings.py`, the Alembic migration
  `db/migrations/env.py` (it runs before Settings exists), and
  `src/songmaker_cli/env_override.py`, which owns `temporary_env_override()`
  — the single save-and-restore idiom for a library that reads a variable
  like `CUDA_VISIBLE_DEVICES` on its own.
- **A nullable timestamp** that the response computes is declared as
  `ComputedTimestamp` (`api_models/fields.py`). Plain `datetime | None` on a
  timestamp field still fails, because that is how a NOT NULL column gets
  misdescribed.
- **`cowriter/tools.py`** is exempt from the `dict[str, Any]`-in-signature
  rule: `execute_cowriter_tool` dispatches raw tool-call JSON across the
  heterogeneous handlers whose only shared shape is each tool's own JSON
  Schema (`CowriterTool.parameters`). Collapsing that into named per-tool
  argument models is a multi-file rework, tracked as a follow-up (#332,
  finding F15), not something this checker fixes by itself.

The same script holds three written rules of `AGENTS.md`:

- **`commit-in-queries`**: no `.commit(` call under
  `src/songmaker_cli/db/queries/`; the transaction owner commits.
- **`share-field-write`**: `is_shared` and `share_slug` are written (assignment,
  `setattr` with the literal name, `.values()` / `.update()` keyword or key)
  only in `db/queries/sharing.py` and `db/migrations/`.
- **`route-without-access-proof`**: a route decorator whose path has a
  parameter names an access proof in its handler or in a module-level function
  of the same module that the handler references, transitively. Proofs are any
  `check_*access*` name, the names in the checker's `ACCESS_PROOF_NAMES`, and
  `{slug}` in a `/shared/` path; no route or line has its own exception. It does
  not prove that the proof is applied to the right id, with the right
  `require_owner`, or before the effect, and it does not see ids in the body or
  query of a route without a path parameter, routes registered without a
  decorator, a path that is not a string literal, or a parameter that only a
  router prefix carries. Those stay with the reviewer and the ownership audit.

`tests/scripts/test_check_no_silent_fallbacks.py` runs the checker over the real
`src/` tree, over a table of read and write statements that pins that
boundary, over seeded files at every path that used to be exempt, and over a
planted breach and the permitted forms of each of the three rules.

### Type check ratchet

`python scripts/check_type_findings.py` runs mypy (config in `pyproject.toml`, pydantic plugin on) over `src/songmaker_cli`, ruff's `ANN401` over `src/`, and a nested-`Any` scan over `src/` that walks every `ast` node and reports each `dict[str, Any]` (an `Any` value type, however deep in an annotation, alias or field), in a `cast(...)` or a local annotation too, under the code `nested-any` and the name of its enclosing class or function (`module` at top level). `scripts/check_type_findings.txt` lists today's findings as `path :: code :: message`, with no line number, so an edit above a finding does not change it; a repeated finding repeats its line. The check is red on a finding the baseline lacks and on a baseline entry no longer found, so the baseline only shrinks. After a real fix, `python scripts/check_type_findings.py --regenerate` rewrites it; a new finding is fixed, never added. `ANN401` is run here and not selected in `[tool.ruff.lint]`, so `ruff check` stays green while its findings stand in the baseline.

### Refusal keys check

`scripts/check_refusal_keys.py` walks `src/songmaker_cli` for what the types of the generated
`songmaker_cli.words` leave open; its docstring gives the reason of each rule. A `Refusal(...)`
call names a string-literal key of the form `<resource>Refusal.<reason>` that is a plain entry of
`words.py`, takes an int literal status, passes exactly the sentence's gaps as keywords with no
`**` spread, and may add `headers=` for response headers, so a sentence names no gap `headers`. A
call of `words.text` passes a plain literal key and exactly its gaps (SQLAlchemy's `text` is not
counted). Every use of `words.message` is `message["<literal key>"](...)` without `**`.
`message_of`, `Message(...)` and a dict literal with exactly `key` and `values` are findings,
except in `db/message_column.py` and the migrations. No catalog text of any language says LoRA,
since a person reads of their voice.

The same check walks every `HTTPException(...)` call (by name or attribute), the raw answer
that carries an English `detail` only. Each carries a `# unread: <tag>` comment on one of its
lines, the tag giving the reason no person reads the answer; an unmarked call, an unknown tag
and a marker with no such call on its lines fail. The tags are `share` (public share routes,
the shared-access 429), `media` (media and static-file
fetches), `sse` (EventSource streams), `machine` (health and internal answers), `session`
(the 401 that ends a session) and `token` (a body whose `detail` is a typed token the page
words from the catalog). The summary line prints the count per tag. A raw answer a person
reads is raised as a `Refusal` instead.

A `message[...]` key is a stored one, since a database row may hold it after its writer has
changed. `scripts/stored_message_keys.txt` lists every stored key, and the same check holds it:
every key a `message[...]` call or a migration's `STORED_MESSAGE_KEYS` table (sentence to key)
can store is in the set, except a migration key that `scripts/retired_stored_message_keys.txt`
lists for a later migration (one line per retired key: the revision of the migration that retires
it, a space, the key; a malformed line, a repeated key or an unknown revision is red); every key
in the set is a plain source-language entry of the form `<resource>(Failure|Wait|Refusal).<reason>`
or `coverProblem.<reason>`; and in CI, where the static job checks out the history and passes
`--base-sha` (the pull request's base commit, the one the quality gate compares against), a key
the set lost since that commit has a line in the retired keys file whose revision belongs to a
migration the pull request adds. An unresolvable base commit is red.
A stored key leaves the set only with that migration.

`tests/scripts/test_check_refusal_keys.py` seeds a package for each rule and runs the check over
the real tree.

### API type contract

`scripts/generate_types.py --check` derives the browser contract from the
registered `api`, `audio_api`, `health_api`, `sharing_api`, and `shared_views_api` routers without starting the
application lifecycle. It follows every route's `response_model` and body
parameter through nested Pydantic annotations, then supplements that set with
exported `api_models` and checks that each discovered model has a TypeScript
interface in `frontend/src/lib/api/types.ts`. The output always states `Checked
N API models`. The only route role excluded is
`/api/internal/`: worker registration is a
backend-to-backend protocol rather than a browser surface.

Run `python scripts/generate_types.py` after changing a routed model, then
`python scripts/generate_types.py --check`. `tests/scripts/test_generate_types.py`
plants routed response, body, and nested models to prove a stale type file
fails with the missing model name and a regenerated file passes. A routed model
declared outside `songmaker_cli.api_models` that no named exemption in the
script holds makes both modes exit 1, naming the model and its module, before
anything is written.

## End-to-end flows

`frontend/e2e/` drives the real stack — Postgres, Redis and the web
container from `docker/docker-compose.test.yml` — through the click paths an operator
walks by hand. Unit tests keep missing those: every operator bug from
2026-08-23 (dead picker, ▶ after an album switch, shuffle, 429 storm) passed
them.

A test stack stays on this machine and dies with it. It publishes the web port
on loopback only (`127.0.0.1:${WEB_PORT}`), because a Docker-published port
bypasses ufw and an all-interface binding reaches the LAN. No service sets a
restart policy (Docker's default is `no`), so a stack nobody tore down does not
come back after a reboot. Every Compose call runs from the repository root as
`docker compose --project-directory . -f docker/docker-compose.test.yml`, so the
per-worktree project name and the relative paths hold.
`tests/test_packaging_boundary.py` renders the CI stack, with and without the
Voices overlay, through `docker compose config` and pins both.

Two Chromium projects walk the same flow: `desktop` at 1440×900 and `mobile` at
390×844 with touch input. The steps the two shells share are written once; the
mobile project adds what the compact shell does differently — bottom tabs (`phone-tabs.spec.ts`),
the editor opening on Edit, Now Playing's judging panel as a sheet,
the one 64px transport row with a thumb-sized play control — plus a 320-wide
check that the album header still reads as a title over its song count.
Which project runs a test is decided by its shell tag in
`frontend/playwright.config.ts`, never by a `test.skip` inside the test: a
test, or a describe whose every test belongs to one shell, carries
`ONLY_IN_SHELL.desktop` or `ONLY_IN_SHELL.mobile` from
`frontend/e2e/helpers.ts`, and the other shell's project leaves it out.

A third project, `webkit`, runs only `offline-route-load.spec.ts`, in its own job leg: WebKit keeps the failed fetch of a preloaded route chunk as its answer, so a section opened offline stays on the error page after reconnect unless the error page fetches the chunks again, which neither Chromium project can show. The other specs stay in Chromium, where the 8-shard matrix runs them. That leg installs no browser: it starts the `playwright-webkit` service of the test stack, Playwright's own image with WebKit and its system libraries, and the tests on the runner connect to its server (`PW_TEST_CONNECT_WS_ENDPOINT`) and carry the browser's loopback requests to the app (`PW_TEST_CONNECT_EXPOSE_NETWORK`), so reports and coverage are written on the runner as in every leg. The image's version follows `@playwright/test`: `scripts/check_pinned_images_match.py` fails when they differ, and the tag and digest in `docker/docker-compose.test.yml` move in the pull request that moves the package.

What a flow proves that a unit test cannot: the album pick really plays (the
transport offers Pause, not Retry), Now Playing opens on the judged take, a
take reaches a playlist and can be reordered and pruned there, a playlist row
plays and judges its take — docked beside the playlist on desktop, as a sheet
on mobile — while a tap on an editor take row plays it, shows the equalizer and
leaves Now Playing closed, shuffle toggles, and a share
link serves the album to a logged-out visitor. A second `library.spec.ts` test
proves the rail itself the same way (issue #326): a collapsed row's songs are
provably invisible and an expanded row's provably not — `grid-template-rows:
0fr` + `overflow: hidden` collapses to zero height only in a real layout
engine, which jsdom never runs — the rail's one-open-album rule holds as that
same real visibility, and Settings stays in view after the rail's own list is
scrolled. Any 429 or 5xx response, failed request, browser console error or
uncaught page exception fails the flow, and each flow holds a named `/api`
request budget per shell.

- **Projects run serially** (`fullyParallel: false`, one worker). In CI each
  shard of a project has its own job, stack and IP rate-limit window; locally both shells
  run one after the other in one stack behind one window, so their cost is
  additive and measurable instead of a burst. Each flow's measured count and budget are
  a code comment on its constant (`LIBRARY_FLOW_API_REQUEST_BUDGET`,
  `RAIL_FLOW_API_REQUEST_BUDGET` in `frontend/e2e/helpers.ts`) — that is the
  one place the number is written down, so it cannot drift out of sync with
  this doc the way it did before issue #326.
- **One seeded session per run.** There is no Keycloak in the CI stack, so no
  flow types a password. `frontend/e2e/support/seed_sessions.py` runs inside the
  web container and opens database sessions whose cookie the pinned library
  signs, and it creates the e2e admin (`E2E_ADMIN_USERNAME`) because the stack
  has no admin bootstrap. Global setup seeds an album, songs, takes, a pick and
  a share link through the public API with that admin's session and hands it to
  every attempt as storage state. Mutable fixtures (the playlist) are seeded
  per attempt so a retry starts clean. `auth-flows.spec.ts`
  starts from an explicitly empty storage state and proves what runs without
  Keycloak: the start redirect to the issuer, the signed-out, no-access and
  failed pages, and logout. The identity provider is a stub
  (`stubIdentityProvider`), and a real login is proven live, not in CI. The
  stack's `OIDC_ISSUER` names an issuer that never answers and its client secret
  is a throwaway file (`KEYCLOAK_CLIENT_SECRET_FILE`), as is the gateway key
  (`GATEWAY_KEY_FILE`); web boots without reaching the issuer. The stack's Redis
  refuses anonymous clients, with a throwaway users file and passwords for `app`
  and `gpu-worker`; the live Redis is open. The spec's numbers live in
  `frontend/e2e/README.md`.
- **Sign-in routes run against webauth's fake issuer.** `tests/songmaker_cli/test_auth_api_sign_in.py`
  drives `/auth/start`, `/auth/callback` and `/logout` (webauth's routes) through the real
  relying party; only the token request and the key set come from `webauth.testing.FakeIssuer`,
  which signs ID tokens with its own RSA key, so every token is verified as in production.
  `tests/support/issuer_slot.py` adds only what the fake lacks: the realm's people, a clock a test
  advances and the slot one test app's relying party talks to.
- **A signed-in request passes the real gate.** A test opens its session through
  `webauth.testing.signed_in_session` (`sign_in_session` and `sign_in_as` of `tests/support/web_app.py`
  wrap it) and sends the cookies it returns; no test overrides `get_current_user`.
- **The stores keep webauth's store contract.** `tests/songmaker_cli/test_auth_stores_contract_postgres.py` runs every check of `webauth.testing.store_contract.STORE_CHECKS` against what songmaker hands to webauth on PostgreSQL, its account store and webauth's session store inside songmaker's sign-in transaction, the cross-process sign-in check included (it spawns a second process on the same database). Run it with `scripts/test_postgresql.sh`.
- **Selectors are roles and accessible names** from the domain modules under `frontend/src/lib/constants/`.
  No `data-testid`. A row that cannot be found by its accessible name is an
  accessibility defect, not a selector problem.
- **Locally, never point them at port 8080** — that is the operator's stack.
  Boot the CI stack on its own project and a free loopback port
  (`scripts/free_loopback_port.sh`), run `probe-run pnpm test:e2e` against it, then
  `down -v --remove-orphans --rmi local`; the recipe is in `frontend/e2e/README.md`.
- Re-running against a warm stack trips the app's IP rate limit (120 requests
  per window) and the flow reports 429s. That is the guard working, not
  flakiness — reset the stack or wait out the window.
- The CI stack allows 200 resource-event stream opens per user. In the
  2026-09-05 CI run, 30 opens succeeded and the 31st returned 429.
- **`setOffline` does not cut an open event stream.** Chromium's offline
  emulation flips `navigator.onLine` and fires `offline`, but an SSE
  connection the page already holds keeps delivering, and nothing tells the
  page it dropped (checked 27.09.2026 against a plain `EventSource`). A flow
  that loses the network uses `loseNetwork` / `regainNetwork` from
  `frontend/e2e/helpers.ts`: it also stops the page's open loads
  (`window.stop()`, which ends the stream with an `error` the way a dropped
  network does) and refuses every reopen of the resource stream until the
  network returns. `loseNetwork(page, context, { keepOpenStreams: true })`
  skips the `window.stop()`: the streams already open keep delivering and only
  new requests are refused, the moment a stream's last event (a job's end) is
  already on its way when the network goes. Such a flow builds its `FlowGuard` with
  `losesNetworkOnPurpose`, so that guard does not count a request failed with
  `net::ERR_INTERNET_DISCONNECTED`, nor a load `window.stop()` ended in flight
  (`net::ERR_ABORTED` while the network is away); every other flow still fails
  on one.

`frontend/e2e/README.md` has the exact commands, the audio fixture, and the
budget rule.

### Voices E2E worker

The Voices browser flow adds `docker/docker-compose.e2e-voices.yml` to the normal CI
stack. It starts the test-only worker at
`tests/support/fake_training_worker.py`, which runs in the web image; the music
worker is the CI stack's, built from `docker/music-worker.Dockerfile`. The
Library E2E continues to use only `docker/docker-compose.test.yml`.

Run the script directly, not through `probe-run`. It builds the images, starts the
isolated stack under its own Compose project name and on a free loopback port and
waits until it is healthy; only the drive, `e2e/voices.spec.ts`, runs under
`probe-run`, so a long build does not eat the drive's cap. Its trap tears the stack
down on every exit:

```bash
scripts/voices_e2e_probe.sh
```

The fake worker uses the same internal worker registration, Redis heartbeat,
GPU-hold, task-SSE, and adapter-result contracts as the ACE-Step worker, and
signs in to Redis as `gpu-worker` like it. A
training whose sample caption is its `FAKE_HELD_TRAINING_CAPTION` stays at the
middle epoch until it is cancelled and then takes a few seconds to stop, so the
browser can cancel a running training and see the voice before it is free. It
only replaces model training and generation output; worker, job, and database
handling remain in the application. The two S5 occupancy jobs target one
dedicated song/version whose existing prompt exactly equals
`FAKE_GENERATION_OCCUPANCY_PROMPT`; no generation request carries a prompt.
All other fake generations produce a deterministic 1-second mono WAV from the
exact tuple `(prompt, seed, adapter path)`. The browser proof trains its voices
through the normal lifecycle, then proves the ready-mode chip, a foreign-mode
picker option named `not available for this model`, distinct WAV bytes with and
without the adapter, and that deleting the used voice leaves a playable take
named `voice deleted` after reload. It does not seed a ready status or adapter
storage path.

## Test Structure

New and moved backend tests mirror the code they test: a test for `src/songmaker_cli/db/queries/loras.py` lives in `tests/songmaker_cli/db/queries/` and is named for it, and the engine packages mirror under `tests/songmaker_acestep_engine/`, `tests/songmaker_audio_engine/` and `tests/songmaker_acestep_worker/`. `tests/conftest.py` holds the shared fixtures, and `tests/support/` the helpers and pytest plugins that tests import as `support.<module>`, never from `conftest`.

```
frontend/src/
├── lib/api/*.test.ts              API client modules: admin, client, fetch, LoRA,
│                                  resource-event decimal SSE payloads
├── lib/components/*.test.ts       Component tests: library, share status, frequent-action hitboxes,
│                                  components/share/share-import-boundary.test.ts (grep gate: nothing
│                                  under lib/share or components/share runtime-imports
│                                  stores/player|navigation|editor|takeActions|auth)
├── lib/stores/*.test.ts           Store coverage: admin polling, auth, editor, filter,
│                                  health, jobs, library search/context, resource sync
│                                  (hello/snapshot interleavings, replay, stale fetch,
│                                  bootstrap disconnect, resync, focus, retry, cleanup),
│                                  navigation, LoRA, player, playlists, toast
├── lib/services/*.test.ts         Audio player service tests (incl. the seat, the lock screen's
│                                  routing and following, a take's own address, unload); lyrics alignment transport (latest take wins,
│                                  synchronous fallback where the platform has no Worker)
├── lib/share/*.test.ts            Pure sharedCollection adapters; SharePlayback's places, order,
│                                  shuffle, seat ownership, and the share's lock screen
├── lib/utils/*.test.ts            Chat context, contrast, diff, and format helpers
└── routes/share/**/page.test.ts   Album/playlist/song/take share pages through their real
                                   +page.svelte entry points (loading/error/retry, the end of
                                   an album or playlist, Now Playing)
```

```
frontend/e2e/
├── global-setup.ts                One seeded admin session per run, seeds the library, saves the storage state
├── seed.ts                        Public-API seeding: per-run library, per-attempt playlist
├── helpers.ts                     Guards, shell facts, /api budgets, name matchers
├── library.spec.ts                Library flow and the rail's own disclosure/pin promises (#326),
│                                  both driven in the desktop and the mobile shell
└── fixtures/take.mp3              3-second tone imported as a real take
```

The auth library's own tests are not in this repository. They moved with
`webauth` to [overnightworks/webauth](https://github.com/overnightworks/webauth)
in #879 and run in that repository's CI; songmaker installs its pinned git tag
and proves the auth surface it builds on it through `test_auth_api_sign_in.py`,
`test_auth_api.py`, `test_auth_dependencies.py`, `test_server_middleware.py`, and `e2e/auth-flows.spec.ts`.

### Core and integration tests

A core test belongs to code that `core-imports-no-adapter` in `.importlinter` lists as core. It runs without a database, network or running program and reaches no adapter, directly or through a support module it imports. A test module that does reach an adapter carries `pytestmark = pytest.mark.integration` at module level, after its imports; a mark on a class or a test, or one a conftest sets, does not count, and a module that binds `pytestmark` already keeps its marks in that one list. Quality's `adapter-import` rule reports a core test that reaches an adapter and `integration-marker` an unmarked test that does. When one reports a test, move the adapter part into a module named after its adapter, or into a support module only if that module stays free of adapters, or give the module the mark. A core test that cannot lose its adapter takes `imports_adapter`, which `quality/baseline.toml` counts and only lets fall.

## Two-process tests

`tests/support/app_processes.py` starts real `songmaker server` processes for a test that needs more than one. Each gets a free port, its own worker id and data directory, one shared audio directory, throwaway secrets, and the case's database and Redis; the test waits for `/health` with a deadline. Every process is ended when the case ends, and the children die with the test process even if it is killed. `tests/songmaker_cli/test_server_two_web_processes.py` (shared sessions and rate window) and `tests/songmaker_cli/test_server_owner_recovery.py` (a process fails only the jobs of an owner that is gone) are the callers; `tests/support/web_cluster_world.py` holds their fixtures. Run one locally with `scripts/test_postgresql.sh tests/songmaker_cli/test_server_owner_recovery.py`. `tests/support/redis_proxy.py` puts a TCP hop between the processes and the case's Redis so a case can cut the line or pose as a Redis that restarted empty (its reported uptime restarts from zero); the case waits with `poll_until` and never sleeps.

A case that needs a co-writer turn passes `StandIns` to `web_processes`, and the children reach two stand-ins by origin. `tests/support/gateway_server.py` serves a `FakeGateway` (or `HeldGateway`) over HTTP, so a test scripts held, released, raising and stopped turns as it does in-process. `tests/support/https_issuer.py` serves `webauth.testing.FakeIssuer`'s key set and token answers over HTTPS behind a certificate that `trustme` issues, the source of every test certificate; the children trust it only through `SSL_CERT_FILE`, so the token refresh runs the production client. The `stand_in_cluster` fixture of `tests/support/web_cluster_world.py` starts both; `tests/songmaker_cli/test_server_cowriter_turn_across_processes.py` holds a turn in A and reads its reply in B.

`patch = subprocess` in `.github/workflows/coveragerc-ci.ini` makes the children and the xdist workers measure into the shard's combine.

## Testing Patterns

The frontend CI job runs `python3 ../scripts/check_style_literals.py` (from
`frontend/`) against `.svelte`, `.ts`, and `.css` files in `frontend/src`,
excluding `app.css` and comments. Test files (`*.test.ts` and `*.spec.ts`) are
excluded so issue references in test names are not counted as hex colors.
It counts hex and rgb/hsl colors, pixel `border-radius` declarations (including
longhands), `font-size` literals outside the
22/15/13/12/11/10 px scale (including equivalent rem values at a 16 px root),
and literal `box-shadow` declarations. A shadow containing a color counts in
both categories. `scripts/style-literals.txt` lists one `path count` line per
file (relative to `frontend/src`, sorted) with its current count. A file whose
count grows, or a new file with literals, fails and prints the stored and
current count with that file's literal locations. A file whose count fell, or
that is gone or has none, fails as stale until `--update` writes the smaller
baseline. `--update` never raises or adds an entry; ordinary checks never
rewrite the file. The same check also fails on any `var(--x)` in `frontend/src`
(`app.css` included, test files excluded) whose name no declaration defines,
and prints each as `path:line --x`; a fallback does not excuse an undefined
token, and there is no baseline. Declarations come from `frontend/src` (a
`--x:` in CSS, `<style>` blocks and inline `style` attributes, `style:--x`, and
any quoted `'--x'` string in script code, which is how `setProperty` receives its
name, directly or through a named constant; comments define nothing) and from
the installed design stylesheet under `frontend/node_modules`, which is
required: without it the check fails and names the path. The file fixtures in
`tests/scripts/test_check_style_literals.py` prove detection and ratchet behavior.

`scripts/test_helper_ratchet.sh` holds each helper name defined in more than one
test module: module-level private Python functions in `tests/`, and
top-level named functions, `const` function expressions, or `const` object literals in
`frontend/src/**/*.test.ts`.
Calls and repeated definitions within one file do not count.
`scripts/test_helper_ratchet.txt` lists one `tree name modules` line per
duplicated name (`backend` or `frontend`, sorted) with the number of test modules
that define it. A new duplicated name or a name in more modules fails, and one in
fewer modules or no longer duplicated fails as stale, each naming the stored and
current count. After consolidation, run `scripts/test_helper_ratchet.sh --update`
to commit the smaller baseline; it never raises or adds an entry, and normal
checks never rewrite it. Router-only API tests use `make_router_ctx` from
`tests/support/web_app.py` to prepare a context with an optional database and seed callback,
then `make_router_app(ctx, user=...)` to mount the router; with a `user` it opens a real session for the
account and the clients `web_client` builds on the app send its cookies. `make_authenticated_user`
(`tests/support/web_app.py`) builds active users with an explicit ID and optional role and username. Full
middleware and lifecycle tests continue to use `make_test_app`.

### Python

- **Real PostgreSQL** for DB tests: `seeded_db` (`tests/support/generation_job_world.py`) or `pg_factory` on the worker's database (see [Database Tests](#database-tests))
- **Synthesized audio** for mastering/scoring tests (sine waves via numpy)
- **Mock external services**: scheduler dispatch, Whisper model, Claude API, ffmpeg
- **The one real ffmpeg** is the `dev` extra's locked `imageio-ffmpeg` (a static GPL build, used by tests only; no image installs the extra). A test that runs it requests `locked_ffmpeg` (`tests/support/ffmpeg_binary.py`), which puts it on `PATH` as `ffmpeg` for that test; a missing package fails the test, and the machine's own ffmpeg is never used
- **Patch at the import location**, not the source: `patch("songmaker_cli.jobs.dispatch_generation_on_worker")`
- **Factory fixtures** in conftest.py for WAV bytes and stereo audio
- **`Settings` constructed with explicit kwargs** in tests; no monkeypatching of `os.environ` for the fields. Use `monkeypatch.setenv` only for the import-time env vars set in `tests/support/environment_defaults.py` (`DATABASE_URL`, which names no usable database so an engine built from settings fails at once, `REDIS_URL`, `SESSION_SECRET`, `SONGMAKER_INTERNAL_TOKEN`, `WORKER_ID`, `PUBLIC_BASE_URL`). A compose stack gets the four songmaker secrets as files: `scripts/write_throwaway_secrets.sh` writes throwaway ones into the directory its caller names (the CI e2e workflow and the probe scripts), and the caller sets `SONGMAKER_SECRETS_DIR`; a Compose call without that variable refuses, so no stack reads a default location.

### Frontend

- **jsdom** environment for the `src/` tests; the report test in `frontend/e2e` runs in node
- **Mock fetch** globally for API client tests
- **Mock stores** for component isolation
- **`vi.useFakeTimers()`** for job polling tests
- **Svelte store tests** use `get()` to read reactive values
- **A moved surface's text** comes from `#lib/words/en.ts` by key (`words['coverProblem.busy']`), never as a literal and never by reading a catalog; no test helper reads one
- **jsdom ships no `Worker`**, so `alignInWorker` runs the same pure alignment synchronously there.
  A test that needs to see the state *before* the answer arrives (`NowPlayingLyrics.test.ts`) stubs
  `Worker` with a fake that runs the real pure function and delivers it when the test says so. Every
  such fake `postMessage` **structured-clones its request**, so a take that could not really cross
  the worker boundary — reactive `$state` cues from a share page — fails in the test too
- **Runes need a `.svelte.ts` module**: `src/tests/reactive-fixtures.svelte.ts` hands a plain
  `.test.ts` a real `$state` proxy or props a mounted component follows when the test changes them
- **Hitbox floor tests measure the real cascade, not the hitbox sheet alone.** Vitest never extracts
  a mounted component's scoped `<style>` into the document, so a test that only injects the global
  hitbox sheet (`test-utils/hitbox.ts`) cannot see a component's own rule outrank it — that is exactly
  how the Breadcrumb link shrank to 0px and stayed unclickable (#185) while its hitbox test stayed
  green. `test-utils/component-styles.ts` recompiles a component's own source and injects its `<style>`
  pinned to the scope class already on the mounted DOM, so `frequent-hitbox.test.ts`'s inventory
  measures every target against hitbox sheet + component sheet together. It asserts the floor twice:
  once with `setPointer()` unset, at the exact specificity `[data-hitbox='frequent']` and its
  `@media (any-pointer: coarse)` variant ship at in production (jsdom cannot match `any-pointer`
  itself, hence `setPointer()`'s `html[data-pointer]` selectors exist at all — but that override is
  more specific than a two-class scoped selector, so it would mask the exact regression this exists
  to catch), and again through `setPointer('fine'|'coarse')` for the pixel values themselves.

## Adding Tests for New Features

1. Add unit tests for new functions/modules
2. Add API tests if new endpoints are added (use `TestClient` fixture in test_api.py)
3. Run the coverage command above to verify no gaps in new code
4. Frontend: add store tests for new state, component tests for new UI logic
5. A backend test module that reaches a database, the network, a served app or a started program takes the `integration` mark (see [Core and integration tests](#core-and-integration-tests))
