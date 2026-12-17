# Local QA runners

## Lite mode: local subprocess

Lite mode defaults to `SANDBOX_MODE=local`. `LocalSubprocessQARunner` runs a fast
static check (`ruff check` when available, otherwise `py_compile` on changed Python
files) followed by `pytest -q --tb=short` in the platform's shared virtualenv. It
does not create a virtualenv or install project dependencies per task.

The runner validates that the project source is inside the configured workspace,
uses one wall-clock timeout (`LOCAL_QA_TIMEOUT_SEC`, default 45 seconds, maximum 60),
and passes only `PATH`, `SYSTEMROOT`, `TEMP`, `TMP`, and a runner-controlled
`PYTHONPATH` to child processes. Provider API keys are not forwarded. A test result
is `PASS` only when static checks succeed and pytest exits with code 0; failed tests
are `FAIL`, while missing tests/setup and timeouts are `UNVERIFIED` or `ERROR`.

**This is not a security sandbox.** Pytest executes project code on the host. It may
access the network and other host resources available to the account, although
provider credentials are removed from its environment. Use this mode only for
workspaces you trust.

`run-local.ps1` installs the lightweight `[qa]` extra into `.venv-lite`; it contains
pytest and pytest-asyncio. No Docker service is needed.

## Optional Docker runner

Set `SANDBOX_MODE=docker` and `SANDBOX_ENABLED=true` to use the isolated Docker
backend instead. For Compose, build the test image once:

```powershell
docker build -f applications/platform-core/Dockerfile.test-runner -t aiteam-python311-test:local applications/platform-core
```

Set `SANDBOX_HOST_WORKSPACE_ROOT` to the absolute workspace directory as seen by the
Docker daemon. It must refer to the same host directory mounted at `/app/workspace`
in `platform-core`. The runner checks this mapping with a temporary marker before
invoking tests; an inaccessible mount remains `UNVERIFIED`.

Start the full stack with the optional sandbox profile:

```powershell
docker compose --env-file .env -f infrastructure/docker-compose.yml --profile sandbox up -d --build
```

The Docker runner is sequential by default and bounded to 768 MiB, one CPU, and
300 seconds. These limits can be adjusted with the `SANDBOX_*` settings. Only
Python 3.11 projects with a declared FastAPI dependency, a supported dependency
manifest, and discoverable Python tests are eligible. Dependencies are not
installed at run time; unsupported dependencies, missing images, insufficient
Docker host resources, missing tests, or an unavailable backend produce
`UNVERIFIED`. The container has no network, a read-only workspace/root filesystem,
and bounded logs. Only the process exit code determines `PASS` or `FAIL`.
