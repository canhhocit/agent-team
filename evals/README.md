# Lite Eval Benchmark

The benchmark runs the existing Platform Core workflow sequentially (`concurrency=1`) and stores aggregate metrics in `evals/results.db`. Each fixture is copied to a temporary workspace, initialized as a local Git repository, measured, and removed in `finally`. No Docker, cloud tracing, or vector database is used.

Run commands from the repository root:

```powershell
python evals/run_eval.py --dry-run --all
python evals/run_eval.py --only E01,E03
python evals/run_eval.py --all --max-tokens 120000 --notes "baseline"
python evals/run_eval.py --all --delay 3 --max-tokens 120000 --notes "rate-limited baseline"
python evals/run_eval.py --compare <run_a> <run_b>
```

`--dry-run` validates the task catalog and fixtures, copies each fixture to a temporary directory, creates an initial Git commit, records `DRY_RUN` rows, and makes no LLM calls. `--only` accepts comma-separated task IDs. A real run requires the normal Lite `.env` provider setup; evaluation uses an ephemeral Platform Core SQLite database while results remain in `evals/results.db`. `--max-tokens` sets the per-task token budget for that run.
`--delay` waits the requested number of seconds between real tasks; it defaults to `0`, while `3`-`5` seconds is a reasonable starting point for providers with rate limits. Dry runs do not accept a non-zero delay.

The Node/TS profile never installs packages. To reuse one dependency tree instead of duplicating `node_modules`, install the fixture's declared dev dependencies once into an external directory and pass that directory to the runner:

```powershell
npm install --prefix C:\aiteam-eval-node-modules typescript tsx @types/node
python evals/run_eval.py --all --node-modules C:\aiteam-eval-node-modules\node_modules
```

The runner links that directory into each temporary Node fixture (a Windows junction where available). Do not copy `node_modules` into this repository. Missing Node dependencies leave the Node profile `UNVERIFIED`; dependencies are never downloaded by the runner.

`PASS` tasks are judged from observed QA status, not model self-report. Clarification and plan-only cases are compared against their expected workflow statuses. `first_pass_rate` is the share of tasks matching all expectations with zero repair retries.

## Shared run snapshot

[`reports/baseline-groq-gpt-oss-2026-12-18.json`](reports/baseline-groq-gpt-oss-2026-12-18.json) is a sanitized, committed snapshot of one diagnostic run. It is not a stable capability baseline: most tasks stopped during BA clarification and the final task hit a provider rate limit. The SQLite results database remains local and ignored; commit JSON snapshots when results need to be shared.
