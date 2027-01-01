# Me-Agent

A self-hosted agent and its hive, two small services you run on your own
machine with Docker Compose and your own Ollama model server. You give the
agent a task in plain words plus the documents it may use; it answers from
those documents, cites the lines it used, and refuses a task it cannot ground.

Nothing is hosted and no API key is needed. What the agent knows how to do
comes from **domain kits**: YAML sheets compiled into blocks (see below).

## Status

**Working, run locally. Not deployed anywhere.** Checked on 1 January 2027
at commit `f42c4a2` (version 1.1.0).

- **CI on `main`: passing** at that commit (GitHub Actions, workflow `CI`).
- **Deployment: none.** This repo names no hosted copy and has no workflow that
  publishes one. You build and run it yourself.
- **Last activity: 25 December 2026.** Missions resume after a restart, the
  agent and the hive share one set of lending rules, and synced memories keep
  their embeddings on the agent and can be searched by them.

### What works, and what proves it

| What | Proved by |
|---|---|
| The whole stack starts, and a real model (`llama3.2:3b`) answers the berth fee and water/cement ratio missions from the attached documents, with citations. The same kits refuse when no evidence is attached | CI job "Phase B live E2E", cases in `tests/live/evidence_missions.json` |
| Grounding, evidence upload and listing, the mission queue, priority, resume after a restart, the cost cap | CI job "Phase A gates" (`tests/unit`, `tests/integration`, `tests/e2e`) |
| Lending an agent to someone else, with scopes, quota, revocation and a usage record | the same job, with recorded or mock model replies |
| Agent login to the hive, sessions, admin tokens, memory sync and conflict records | the same job |
| Storing a memory's embedding on the hive and the agent, and finding the nearest memories | the same job (`tests/unit/test_memory_vectors.py`) |
| The air-gap verifier passes in a container with no network | CI job "Phase B verify-airgap" |
| A fresh clone passes the test steps below | CI job "Fresh clone, README steps" |

### Not built, not used, or not proven

- **`make up` against an Ollama server on your machine is not run by CI.** CI
  runs the same start script, but always with the bundled Ollama.
- **The two decision gates (maximum dwell, exposure limit) and the exposure
  class lookup have no live mission.** In a gate the model decides the yes/no
  and nothing checks it against the rule. Its reason must be a phrase found in
  your evidence, or the step is refused.
- **Synced memory is not used in answers.** The hive and agent store and sync
  it, but a mission sees only its own evidence and its earlier steps.
- **Web search and vector search exist as functions, but no mission calls
  them.** The `tools` a kit lists are not calls the model can make.
- **Nothing here computes an embedding.** A memory has one only if whoever sent
  it supplied it.
- **`required_confidence` is accepted and ignored.** Confidence is 1.0 when
  every step passed and 0.0 on failure, not a graded score.
- **Payments:** `POST /billing/*` on the hive answers 501. Usage can be
  exported, but no payment provider is connected.
- **One active agent per hive.** A second agent's login gets 409.
- **No air-gapped mission has been shown.** The air-gap image carries the
  Ollama program but no model.
- **Windows** is not a supported way to run the stack; `make up` needs a POSIX
  shell (Git Bash or WSL).

`KNOWN_INCOMPLETE.md` is the repo's own register of deferred work.

## What you need

- **Docker** with the **compose v2** plugin (`docker compose version` must
  answer): <https://docs.docker.com/get-docker/>.
- **make** (on Debian/Ubuntu: `sudo apt install make`).
- **Python 3**, used once by `make run` to generate credentials. The tests and
  the steps below need **Python 3.11** (the package pins `>=3.11,<3.12`).
- For `make up` only: **Ollama** running on this machine
  (<https://ollama.com/download>) and the Python environment from the next
  section, active. Its Ollama check imports `httpx`.

## Five-minute path: run the tests, no Docker or model needed

```sh
python3.11 -m venv .venv
. .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install --require-hashes -r requirements.txt
pip install -e . --no-deps
python -m pytest tests/unit/test_supply_chain.py tests/unit/test_challenge_budget.py
```

The whole unit suite is the same command on the directory:

```sh
python -m pytest tests/unit
```

`pip install -e .` matters: it makes the `domain-kits/` directory importable
as `domain_kits`. The tests write their logs to a fresh temporary directory
unless you set `DATA_DIR`. CI runs these same steps on a clean checkout (job
"Fresh clone, README steps" in `.github/workflows/ci.yml`; the job holds its
own copy of the commands, so change both together).

Other targets, which CI runs with `TEST_MODE=true` set: `make detect` (stub and
secret scan), `make test-integration`, `make test-e2e` and
`make mutation-gate` (empties the functions of three core modules one at a time
and checks that the tests notice). `make verify-airgap` needs Docker on Linux.

## Run it

### Simplest: `make run`, with its own Ollama

```sh
make run     # hive + agent + their own Ollama server
make down    # stops all three (your data and the downloaded model stay)
```

The Ollama container downloads the model named in `config/model.env`
(`llama3.2:3b`, about 2 GB) on first start and loads it, so the first start
takes a few minutes. The model stays on the `ollama-data` volume. CI's live
job takes this path.

### On an Ollama server you already have: `make up`

```sh
. .venv/bin/activate     # the environment from the five-minute path
make up                  # start hive + agent
make down                # stop them (your data stays)
```

`make up` checks that Ollama answers on `http://127.0.0.1:11434` and downloads
the model if it is missing. That is a download only: it never loads or unloads
a model and never starts a second Ollama.

The agent's container reaches your Ollama at `host.docker.internal:11434`. On
Linux, Ollama normally listens on the loopback address only, which a container
cannot reach: set Ollama's own `OLLAMA_HOST` so that it listens on an address
the container can use, or use `make run`. While the agent cannot reach the
server, missions wait in the queue and say so.

### Both ways

- The first run writes fresh random credentials to `.env`. That file stays on
  this machine and is never committed.
- The hive is on http://localhost:8001 and the agent on http://localhost:8000.
  Both ports are published on this machine only. The command returns when both
  services are healthy.
- Data lives on the Docker volumes `hive-data` and `agent-data`. `make down`
  keeps them.
- If the Ollama server has another model loaded, missions wait and report
  "waiting for the model server". The agent never evicts another model.

## Give it a mission

Every call needs the `AGENT_API_TOKEN` from `.env`, as a bearer token. Upload
each document first: the body is the file itself (UTF-8 text, up to 1 MB), the
last path segment its file name.

```sh
TOKEN=$(sed -n 's/^AGENT_API_TOKEN=//p' .env)
echo "Container type: dry. Dwell hours: 24. Base rate: 10 USD/hr." > tariff.txt
curl -s -X POST http://localhost:8000/evidence/tariff.txt \
  -H "Authorization: Bearer $TOKEN" --data-binary @tariff.txt
# {"path": "/data/evidence/upload-<id>/tariff.txt", "type": "txt", "bytes": 60}
```

Each upload gets its own directory, so two files of one name never overwrite
each other. A file name may hold only letters, digits, dots, dashes and
underscores, and must start with a letter or digit. An empty body, or one that
is not UTF-8 text (a PDF, for example), is refused. For a larger text file, copy it
into the container instead:

```sh
docker compose exec -T agent-instance mkdir -p /data/evidence/my-job
docker compose cp tariff.txt agent-instance:/data/evidence/my-job/tariff.txt
```

Then post the mission with the `path` you got back (or copied to):

```sh
curl -s -X POST http://localhost:8000/mission \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"natural_language": "Calculate berth fee for a dry container using attached tariff evidence",
       "domain_hint": "port_terminal",
       "attached_evidence": [{"type": "txt", "path": "/data/evidence/upload-<id>/tariff.txt"}]}'
```

The call returns at once with a `mission_id`. Poll `GET /mission/{mission_id}`
(same header) until the body carries `result`; before that `status` is
`queued` or `running`. `result` holds the outcome `status` (`success` or
`failure`), each step's output, the `citations` (the exact evidence lines) and
the `confidence`.

Optional mission fields:

- `domain_hint` names the kit to use. Without it the agent matches the words
  of the task against the names of every kit's blocks.
- `priority`, 1 (most urgent) to 10, default 5. Missions run one at a time;
  among equals, the one accepted first goes first.
- `max_cost_usd`, default 1.0. It is checked against the price you set per
  step with `STEP_COST_USD` in `.env`. With no price set, it never refuses.

An accepted mission survives a restart: the next start queues it again, and it
continues from its first unfinished step (the reply then carries
`resumed_from`). If it is still unfinished after being resumed three times, it
ends as a failure.

## Grounding and refusal

- Every number and text value in a result must appear in a cited line of your
  evidence: a number beside its own label (a column header counts), a text as
  whole words. The model gets one retry; if a value is still not held by any
  line, the step is refused and the reason names the field. True/false values
  are not checked.
- A value a kit defines by a formula (for example `berth_fee_usd = dwell_hours
  * base_rate_usd_per_hour`) is computed from the cited operands, not taken
  from the model, when each operand has one clear value.
- A mission whose kit needs evidence and that has none is refused, with
  `confidence` 0.0, no citations, and a reason that says evidence is required.

## Lend the agent

The owner can let someone else run missions for a limited time, on chosen kits
and with a mission quota, without sharing the owner's token.

1. `POST /lend` (owner token) with `borrower`, `scopes` (any of
   `mission:submit`, `mission:read`, `evidence:upload`, `evidence:read`),
   `domains`, `ttl_seconds` (up to 30 days) and `max_missions` (up to 1000).
   The reply holds a one-time `redeem_code`.
2. The borrower sends `{"code": "..."}` to `POST /lend/redeem` and gets a
   token. It lasts at most one hour and cannot be renewed: a longer loan needs
   a new grant.
3. `POST /lend/{grant_id}/revoke` (owner) ends it at once.

A borrower sees only the evidence and missions of its own grant. `GET
/lend/{grant_id}/usage`, `/usage/summary` and `/usage/export?format=csv` show
what was used. The hive has the same lend, redeem and revoke routes for an
admin (its `POST /lend` also takes `agent_id`); the agent learns of a revocation
on its next exchange with the hive. Design and rules: `docs/LENDING.md`.

Hive admin commands run in its container, for example:

```sh
docker compose exec hive-server python -m hive.admin_cli token          # admin token, valid 1 hour
docker compose exec hive-server python -m hive.admin_cli token revoke   # end all admin tokens
```

## Domain kits

A kit is one YAML sheet in `domain-kits/sheets/`: lookup tables, calculations
(with their formulas), decision rules and failure modes. The hive image and
`make compile-domain` compile every sheet there. Two kits ship:

- `port_ops.yaml` (domain `port_terminal`): berth tariff lookup, berth fee,
  maximum dwell gate.
- `concrete_mix.yaml` (domain `concrete_mix`): EN 206 Annex F exposure class
  limits, water/cement ratio, exposure limit gate.

To add a kit, add a sheet and start the stack again. No kit is named in the
code. `tests/unit/test_every_domain_kit.py` checks every sheet, and
`tests/live/evidence_missions.json` needs at least one evidence mission and
one refusal for each kit's domain.

## Configuration

| Name | Where | Meaning |
|---|---|---|
| `HIVE_JWT_KEY`, `AGENT_API_TOKEN`, `AGENT_SECRET`, `AGENT_ID` | `.env`, written on first run | the hive's signing key, the owner's API token, the agent's secret and name on the hive |
| `STEP_COST_USD` | `.env`, optional | your price for one step, for the cost cap |
| `OLLAMA_MODEL` | `config/model.env` | the model, named in this one place |
| `OLLAMA_URL` | shell or `.env`, optional | the address the agent's container uses for Ollama |
| `OLLAMA_HOST_URL` | shell, optional | the address `make up` checks from your machine |
| `UP_WAIT_SECONDS` | shell, optional | how long to wait for healthy services (default 900) |

## Layout

- `agent/`: the agent. API and start-up in `bootstrapper.py`, queue in
  `comms.py`, planner in `orchestrator/engine.py`, model steps and grounding in
  `swarm/`, plus `lending.py`, `metering.py` and `memory.py`.
- `hive/`: login, sync, blocks and hive-held grants. Routes in `main.py`,
  admin commands in `admin_cli.py`.
- `common/`: shared data models, model client, database, logging.
- `domain-kits/`: the kit sheets and their compiler.
- `scripts/`: start and stop scripts, repo checks, the live check.
- `tests/`: unit, integration, e2e, live cases.
- `SELF_AGENT_SPEC_V1.md`: the specification, with its amendments.
  `docs/SHIP_GATE_MEAGENT.md` is a dated record from August 2026, not the
  current state.

Read `CONTRIBUTING.md` before you commit: it sets the commit identity and how
changes are merged.

## Relation to Me-Agent

This repository began on 15 October 2026 as a single-commit copy of
[Me-Agent](https://github.com/bopoadz-del/Me-Agent) at its last commit,
`ea560af`, and replaces it. All work since then is here.

## Licence

MIT. See `LICENSE`.
