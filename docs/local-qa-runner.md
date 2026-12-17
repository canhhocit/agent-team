# On-demand local QA runner

The Docker test runner is disabled by default. Without it, missing test evidence is
reported as `UNVERIFIED`; generated code is never executed on the host.

To opt in:

1. Build the Python 3.11 test image once:
   `docker build -f applications/platform-core/Dockerfile.test-runner -t aiteam-python311-test:local applications/platform-core`
2. Set `SANDBOX_ENABLED=true`.
3. Set `SANDBOX_HOST_WORKSPACE_ROOT` to the absolute workspace directory as seen by
   the Docker daemon. It must refer to the same host directory mounted at
   `/app/workspace` in `platform-core`. The runner checks this mapping with a
   temporary marker before invoking tests; an inaccessible mount remains
   `UNVERIFIED`.
4. Start the full Compose stack with the optional sandbox profile:
   `docker compose --env-file .env -f infrastructure/docker-compose.yml --profile sandbox up -d --build`
   The runner is sequential by default and bounded to 768 MiB, one CPU, and 300
   seconds. These limits can be adjusted with the `SANDBOX_*` settings.

Only Python 3.11 projects with a declared FastAPI dependency, a supported dependency
manifest, and discoverable Python tests are eligible. Dependencies are not installed
at run time; unsupported dependencies, missing images, insufficient Docker host
resources, missing tests, or an unavailable backend produce `UNVERIFIED`. The
container has no network, a read-only workspace/root filesystem, and bounded logs.
Only the process exit code determines `PASS` or `FAIL`.
