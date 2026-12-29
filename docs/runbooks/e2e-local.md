# Runbook: run the browser tests locally

`scripts/e2e_stack.sh run` boots a test stack of its own on a free loopback port, runs one command
against it and removes the stack, its volumes and its images. Never port 8080: that is the live
stack's. The full suite and the WebKit leg run in CI.

## Needs

Docker, `probe-run` on PATH, and once per checkout:

```bash
env -C frontend pnpm install --frozen-lockfile
env -C frontend pnpm exec playwright install chromium
```

## Run

One spec:

```bash
bash scripts/e2e_stack.sh run env -C frontend pnpm test:e2e e2e/library.spec.ts --project=mobile
```

The Voices flow, on a stack that adds the fake training worker:

```bash
bash scripts/e2e_stack.sh run --voices env -C frontend pnpm test:e2e e2e/voices.spec.ts
```

Expected: the tests pass, the exit code is 0 and `docker compose ls -a` lists no new
`songmaker-e2e-` project. CI does not run the Voices flow.

## On failure

- A test failed: `frontend/test-results/<test>/` holds the screenshot and `error-context.md`, the
  page at the failure. Add `--trace on` to the command for a trace.
- Exit 75: the machine stayed busy and nothing was driven. Run it again later.
- Exit 124: the drive passed its cap. Run fewer tests.
- The stack did not boot: read the Compose output above the removal.
