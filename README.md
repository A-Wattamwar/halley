# Halley

[![CI](https://github.com/A-Wattamwar/halley/actions/workflows/ci.yml/badge.svg)](https://github.com/A-Wattamwar/halley/actions/workflows/ci.yml)
[![Fixture replay](https://github.com/A-Wattamwar/halley/actions/workflows/halley-ci.yml/badge.svg)](https://github.com/A-Wattamwar/halley/actions/workflows/halley-ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

**Your production traffic is your test suite.**

Halley records the LLM calls of a production agent run, turns that run into a regression test in your repository, replays the tests in CI without calling the model, and bisects to the commit that broke one.

![halley ci passes on the last good commit, a prompt regression turns it red, and halley bisect names the commit that broke the fixture, all in replay with no live API calls](docs/demo/hero-ci-bisect.gif)

`halley ci` passes, a prompt change breaks it, `halley bisect` names the commit. No live calls, no API cost.

Halley is self-hosted and reads OpenTelemetry traces. It is pre-alpha: the loop above works end to end, and [what is and is not built](#status) is listed below.

## Why

Three things get hard once an LLM agent is in production:

- **Testing costs money.** Every CI run that calls a live model is paid for again.
- **Bugs do not reproduce.** The run that went wrong on Tuesday is gone, and the model behind it may have changed since.
- **Regressions are silent.** A small prompt edit or a provider's model update changes behaviour with no error and no stack trace.

Tracing tools show what happened. Halley takes the next step: a run that happened in production becomes a test that CI runs on every change.

## How it works

1. **Record.** A run is stored as a cassette: its LLM calls, tool calls, timing and cost. With the Python recorder the cassette holds the raw request and response bodies.
2. **Promote.** In the dashboard, one click turns a run into a fixture under `halley/fixtures/` in your repository. Halley infers invariants from the run, and you edit or remove any of them before the fixture is written:
   - structural: which tools were called, in what order, how many times
   - schema: the shape of each LLM output and tool payload
   - metric: bounds on latency and cost
3. **Replay.** `halley ci` runs your code against every fixture and answers its model calls from the cassette. In the default `pure` mode a call the cassette does not hold fails the run. In `hybrid` mode that call goes to the live model and the rest stay cached. The report says which invariant broke on which fixture.
4. **Bisect.** `halley bisect <fixture>` binary-searches your commits and names the one that broke the fixture.

## Try it

This replays a recorded fixture of the example agent. It needs Rust and Python 3, and no API key.

```bash
git clone https://github.com/A-Wattamwar/halley
cd halley

# build the CLI
(cd cli && cargo build --release)

# the example agent's environment
(cd examples/reasoning-agent-python && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt)

# replay the fixture
cd examples/replay-target
HALLEY_SDK_PY_PATH="$PWD/../../sdk-py" OPENAI_API_KEY=sk-halley-ci-noop TRACELOOP_BASE_URL="" \
  ../../cli/target/release/halley ci --only reasoning-agent-math
```

The run ends with `ALL PASSED` and makes no call to the model. The [fixture replay workflow](.github/workflows/halley-ci.yml) runs the same replay on every pull request.

There is no packaged release yet: the CLI is built from source, and `halley-sdk` is not on PyPI.

## Run the stack

```bash
cp .env.example .env
docker compose up
# dashboard   http://localhost:3000
# OTLP/HTTP   http://localhost:4318
# OTLP/gRPC   http://localhost:4317
```

This starts the ingester, the dashboard, the databases and the worker. The `.env` file holds development defaults. Point an OTLP exporter at the ingester and runs appear in the dashboard.

`halley ci` and `halley bisect` re-run your code, so they execute on a runner on your own machine, where your repository, environment and keys are, and the dashboard shows the results. Every dashboard action also shows the `halley` command to run in a terminal instead. [`docs/running-the-loop.md`](docs/running-the-loop.md) has the details.

## Two ways to capture a run

| | What you add | What you get |
|---|---|---|
| **Traces only** | Point your existing OTLP instrumentation at the ingester. No Halley code. | The dashboard and inferred invariants. Bodies are rebuilt from trace events, so they are not exact and cannot drive replay. |
| **Recorder** | `halley_sdk.patch()` in a Python app, or run it under `halley record`. | Raw request and response bodies, which `halley ci` and `halley bisect` replay exactly. |

Both write the same fixture format, described in [`docs/fixture-format.md`](docs/fixture-format.md).

## Status

Built:

- OTLP ingest for five trace formats (table below)
- dashboard: runs, spans, cost
- promoting a run to a fixture, with structural, schema and metric invariants
- `halley record`, `halley ci`, `halley diff`, `halley bisect`
- a GitHub Actions workflow that replays the fixtures on each pull request and publishes the results as a check
- the Python recorder

Limits of the recorder today:

- It records calls to OpenAI and Azure OpenAI made through `httpx` or `httpx2`, which the `openai` Python package is built on. Other providers are not recorded ([#5](https://github.com/A-Wattamwar/halley/issues/5)).
- Streamed responses are passed through and not recorded ([#6](https://github.com/A-Wattamwar/halley/issues/6)).

Not built:

- semantic invariants judged by an LLM (the runner is a stub and is off)
- a TypeScript recorder
- pushing fixtures through a GitHub App (fixtures are written to a local repository path)
- a Helm chart (Docker Compose only)

In progress: recording whole coding-agent sessions, to play back and fork. The design is [`docs/session-cassettes.md`](docs/session-cassettes.md). [`docs/ROADMAP.md`](docs/ROADMAP.md) has the rest.

## Supported trace formats

The ingester normalizes five formats into one schema. Attributes it does not know are kept as they are.

| Format | Detected by | Adapter |
|---|---|---|
| halley-raw | `source_dialect = "halley-raw"` | [halley_raw.rs](ingester/src/normalizer/halley_raw.rs) |
| OpenLLMetry / Traceloop (legacy) | any `traceloop.*` attribute | [openllmetry.rs](ingester/src/normalizer/openllmetry.rs) |
| OpenInference / Phoenix | `openinference.span.kind` or `llm.model_name` | [openinference.rs](ingester/src/normalizer/openinference.rs) |
| Vercel AI SDK | `ai.operationId` or `ai.model.*` | [vercel_ai.rs](ingester/src/normalizer/vercel_ai.rs) |
| OpenTelemetry GenAI | `gen_ai.system` or `gen_ai.provider.name` | [otel_genai.rs](ingester/src/normalizer/otel_genai.rs) |

They are tried in that order. Recent Traceloop versions emit the OpenTelemetry GenAI conventions and go through that adapter; see [`docs/research/openllmetry-2026-migration.md`](docs/research/openllmetry-2026-migration.md).

Quickstarts:

| Stack | Guide |
|---|---|
| Python + OpenAI (Traceloop) | [quickstart-python.md](docs/quickstart/quickstart-python.md) |
| Node.js + OpenAI (OpenInference) | [quickstart-typescript.md](docs/quickstart/quickstart-typescript.md) |
| Next.js + Vercel AI SDK | [quickstart-vercel.md](docs/quickstart/quickstart-vercel.md) |

## Architecture

```mermaid
flowchart TD
    app["Your app<br/>OpenLLMetry · OpenInference · Vercel AI SDK · OTel GenAI · halley-raw"]
    app -->|"OTLP/gRPC :4317 · OTLP/HTTP :4318 · POST /v1/spans/json"| ingester

    subgraph ingester["Rust ingester"]
        normalizer["Normalizer"]
    end

    ingester -->|CanonicalSpan| redis["Redis Streams"]
    redis --> writer["Writer task<br/>same binary"]
    writer --> clickhouse[("ClickHouse<br/>observations · bodies · pricing")]
    writer --> postgres[("Postgres<br/>auth · projects · API keys · jobs")]
    clickhouse --> dashboard["Next.js dashboard"]
    postgres --> dashboard
    dashboard -->|promote| fixtures["halley/fixtures/<br/>in your repository"]
    fixtures --> ci["halley ci · halley bisect"]
```

| Part | Built with |
|---|---|
| Ingester | Rust (`tokio`, `axum`, `tonic`, `prost`) |
| Queue | Redis Streams |
| Storage | ClickHouse for spans and bodies, Postgres for accounts, projects and jobs |
| CLI | Rust |
| Dashboard | Next.js 14, Tailwind |
| Worker | Node.js, BullMQ |
| Recorder | Python (`sdk-py/`) |

The full design is in [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md), and the decisions behind it in [`docs/DECISIONS.md`](docs/DECISIONS.md).

## Screenshots

![A CI result in the dashboard: 19 of 19 invariants passed in a replay with no live calls](docs/screenshots/run-ci-result.png)

![A bisect result in the dashboard, naming the commit that broke the fixture](docs/screenshots/bisect-result.png)

More are in [`docs/screenshots/`](docs/screenshots/).

## Performance

One load test of HTTP ingest, on an Apple M2 with 8 GB of RAM and every service in Docker on that machine: 4,792 spans a second sustained for five minutes, 1,438,636 spans written with none lost, p50 1.69 ms, p95 113.93 ms, p99 185.15 ms. The load generator could not keep to its target rate and dropped 61,389 iterations, and the ClickHouse writer was the limit. The write-up is decision D36 in [`docs/DECISIONS.md`](docs/DECISIONS.md).

```bash
docker compose up -d && make ready
make load-test
```

## Documentation

- [`docs/SCENARIO.md`](docs/SCENARIO.md): the loop told as one story. Start here.
- [`docs/running-the-loop.md`](docs/running-the-loop.md): dashboard, runner and terminal, from recording to bisect.
- [`docs/fixture-format.md`](docs/fixture-format.md): the fixture format.
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): system design and data model.
- [`docs/ROADMAP.md`](docs/ROADMAP.md): what is built and what is deferred.
- [`docs/`](docs/README.md): the full index.

## Development

```bash
pip install -e "sdk-py/[dev]"
python -m pytest sdk-py/tests
```

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) builds and tests every part on each pull request. Bugs and gaps are tracked in the [issues](https://github.com/A-Wattamwar/halley/issues).

## License

MIT. See [`LICENSE`](LICENSE).

## Authors

Built by [Ayush Wattamwar](https://ayushwattamwar.com) and [Hridaya Dande](https://hridayadande.com/).

Named after Edmond Halley, who turned an archive of past observations into a prediction that held.
