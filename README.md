# Agent Resource Coordination

Research project on coordinating LLM agents that compete for a shared, limited resource. The goal is to study how coordination mechanisms (reservation, locking, negotiation, etc.) behave under concurrency, reproduce race conditions in a controlled simulator, and check the key safety properties with a formal TLA+ model.

The research design and target contracts are in [docs/protocol.md](docs/protocol.md), [docs/system_spec.md](docs/system_spec.md), and [docs/experiments.md](docs/experiments.md). E0-E9 are complete.

Source repository: [revlze/agent-resource-coordination](https://github.com/revlze/agent-resource-coordination).

## Structure

```
project-d/
├── docs/               proposal, experiment protocol, design decisions
├── src/project_d/
│   ├── agents/         agent logic; acts on the environment only via tools
│   ├── environment/    shared resource and the effects of actions on it
│   ├── simulation/     event ordering and delays (reproducible interleavings)
│   ├── evaluation/     metrics and analysis of runs
│   └── experiments/    scenario generation, validation and experiment entrypoint
├── formal/tla/         TLA+ specifications of the abstract model
├── tests/              checks and historical unit-test fixtures
├── data/
│   ├── scenarios/      10 dev + 28 test profiles and their SHA-256 manifest
│   ├── scenarios_e6/   10 independent test profiles reused by the E7 ablation
│   └── scenarios_e8/   10 new test profiles, scoring layers and SHA-256 manifest
├── results/
│   ├── e1/              preserved diagnostic dev logs (code fc44bab in master)
│   ├── e6-c9ef1c17/     E6 run, replay and analysis
│   ├── e7-364b416b/     E7 factorial ablation run, replay and analysis
│   ├── e8-364b416b/     E8 Hybrid and scoring-sensitivity run, replay and analysis
│   ├── e9-5bc08dd0/     E9 offline Priority ablation, replay and analysis
│   ├── e7-e8-dev-364b416b/ E7/E8 dev preflight
│   └── fairness-e1-e5/  fairness metrics recalculated from saved journals
└── outputs/            run outputs (ignored by git)
```

Agents never touch the resource directly; they go through environment tools, so coordination mechanisms can change without rewriting agent logic. The environment defines what an action does; the simulator decides when it happens. The TLA+ model describes the agreed abstract system, not a translation of the Python code.

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
cp .env.example .env   # fill in API keys locally, never commit .env
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

Validate the tracked scenarios without LLM calls or rewriting data:

```bash
uv run python -m project_d.experiments.generator --check data/scenarios
uv run python -m project_d.experiments.e6_dataset --check data/scenarios_e6
uv run python -m project_d.experiments.matrix E1 --dry-run
uv run python -m project_d.experiments.matrix E5-dev --dry-run
uv run python -m project_d.experiments.matrix E5 --allow-test --dry-run
uv run python -m project_d.experiments.matrix E6 --dry-run
uv run python -m project_d.experiments.e8_dataset --check data/scenarios_e8
uv run python -m project_d.experiments.matrix E7 --dry-run
uv run python -m project_d.experiments.matrix E8 --dry-run
uv run python -m project_d.experiments.matrix E9-E6 --dry-run
uv run python -m project_d.experiments.matrix E9-E8 --dry-run
```

Dry runs describe the research matrix: E1=680, E2=1344, E3=240, E4-H1=144, E4-delay=96, E5-dev=40, E5=112 and E6=280 (240 LLM, 40 offline). E7 adds 160 hosted cells on the E6 profiles. E8 adds 280 cells (240 LLM, 40 offline) on new profiles. E9 adds 40 offline cells on each of the E6 and E8 samples. The runner implements 26 variants. Select the development baseline subset with:

```bash
uv run python -m project_d.experiments.matrix E1 --baseline-only --dry-run
```

The research entrypoint is `project_d.experiments.matrix`. Test series require `--allow-test` and the full selection. Each output directory has an immutable configuration manifest. Resume verifies SHA-256 receipts, audits complete episodes, and recomputes their summaries. Failed attempts are retained under `attempts/`. Scenario JSON uses LF on every platform. Generate data only into a scratch directory with `generator --out PATH`; the tracked sample remains fixed.

## Results of record

| Directory | Content |
| --- | --- |
| `results/e0-08b2675` | E0, 108 scripted runs without an LLM |
| `results/e1-7a475c0`, `results/e1s-9ad7d2e` | Final DeepSeek E1 on `dev`: 400 baseline and 280 structured episodes across 17 variants |
| `results/e1-9e36e07` | Historical Mistral Small and DeepSeek E1 across 16 variants |
| `results/test-32abf0e` | E2, E3, E4-H1 and E4-delay on `test`, 1824 episodes, one frozen configuration |
| `results/test-32abf0e/analysis` | Paired bootstrap, family and profile tables, E3/E4 joins, plan metrics, root conflict, usage, figures |
| [`results/test-32abf0e/annotation`](results/test-32abf0e/annotation) | 213 unique negotiation episodes for LLM-assisted annotation with human verification. The original E2 sample has 108 episodes, the E5 extension has 12, and the targeted conflict sample has 108, including 15 shared episodes. |
| `results/e5-dev-6a5b6f70` | E5-dev, 40 diagnostic episodes of A/VBC-F on `dev` |
| `results/e5-6a5b6f70` | E5, post-hoc exploratory: A/VBC-F on `test`, 112 episodes, compared with E2 on the same keys |
| [`results/e6-c9ef1c17`](results/e6-c9ef1c17/README.md) | E6 on 10 independent profiles, 280 episodes (240 LLM, 40 offline), replay and analysis |
| [`results/e7-364b416b`](results/e7-364b416b/README.md) | E7 factorial ablation of the confirmation gate and extra revision on the E6 profiles, 160 episodes, replay and analysis |
| [`results/e8-364b416b`](results/e8-364b416b/README.md) | E8 on 10 new profiles, 280 episodes (240 LLM, 40 offline) scored with two utility functions, replay and analysis |
| [`results/e9-5bc08dd0`](results/e9-5bc08dd0/) | E9 Priority-MaxCost ablation, 80 offline episodes and 120 scores across the E6 and E8 samples |
| [`results/e7-e8-dev-364b416b`](results/e7-e8-dev-364b416b/README.md) | E7/E8 preflight, 8 dev episodes |
| [`results/fairness-e1-e5`](results/fairness-e1-e5) | Individual utility, fairness and plan feasibility recalculated for E1-E5 |

Each run is documented with its configuration and outcome. The fairness tables are derived from the archived E1-E5 runs.

[Formal validation](formal/tla/validation.md) is complete. TLC checked two pilot models and nine configurations of the extended U/A/G model, including `U/VBC`. The checks produced four expected counterexamples and seven successful exhaustive searches. Twelve Python control traces include replays of the key transitions of all three extended counterexamples. The verification covers enforcement while G is active, the conditions for releasing G, the fact that it stays released, and budget safety during fallback under A. These results apply to the checked finite abstraction and selected Python traces.

The external AgentBeats submission is complete (see below). Negotiation annotation, human verification and reconciliation are complete. The final submission is due December 13, 2026. Individual defense is December 14.

## External evaluation (AgentBeats)

`agentbeats/` holds the green agent that serves this benchmark on [AgentBeats](https://agentbeats.dev/), the baseline purple agent, Docker images and Amber manifests; see [agentbeats/README.md](agentbeats/README.md).

## Reproducing the test analysis

These steps make no model calls; they recompute everything from the committed journals and summaries:

```bash
# statistics and tables (E2 bootstrap, E3 and E4-delay joined with E2 keys, E4-H1 journals)
uv run python -m project_d.evaluation.test_analysis results/test-32abf0e --out results/test-32abf0e/analysis
# main-job conflict outcomes, audited per journal
uv run python -m project_d.evaluation.root_report results/test-32abf0e/e2 results/test-32abf0e/e3 \
  results/test-32abf0e/e4-h1 results/test-32abf0e/e4-delay > results/test-32abf0e/analysis/root_conflict.csv
# root outcomes and per-agent first main-job submission times for E2 and E5
uv run python -m project_d.evaluation.root_report results/test-32abf0e/e2 results/e5-6a5b6f70 \
  --out results/test-32abf0e/analysis/root_conflict_e2_e5.csv \
  --timings-out results/test-32abf0e/analysis/root_submission_times_e2_e5.csv
# SVG figures, including matched E2/E3/E5 comparisons
uv run python -m project_d.evaluation.plots results/test-32abf0e/analysis \
  --test-results results/test-32abf0e \
  --e5-summary results/e5-6a5b6f70/deepseek-v4-1-flash-1017/summary.csv
# one contrast, as in docs/experiments.md
uv run python -m project_d.evaluation.bootstrap results/test-32abf0e/e2/deepseek-v4-1-flash-1017/summary.csv A/VBC A/R3P
# E5 (A/VBC-F) against E2 on the same keys
uv run python -m project_d.evaluation.e5_analysis results/e5-6a5b6f70/deepseek-v4-1-flash-1017/summary.csv \
  results/test-32abf0e/e2/deepseek-v4-1-flash-1017/summary.csv --out results/e5-6a5b6f70/analysis
# requests and journals of recorded episodes rebuilt through the current code
uv run python -m project_d.experiments.replay_check results/test-32abf0e/e2/deepseek-v4-1-flash-1017
```

The bootstrap uses 10 000 draws with seed 20261124, so the numbers reproduce exactly. To rerun a series itself (API key required), use the command in that series' README; for example, E2:

```bash
uv run python -m project_d.experiments.matrix E2 --allow-test --provider mistral \
  --model deepseek-v4-1-flash-1017 --reasoning-effort none --workers 30 \
  --output-dir outputs/e2-32abf0e/deepseek-v4-1-flash-1017
```

Hosted weights cannot be pinned, so a rerun reproduces the procedure, not the exact model outputs. The saved journals are the record.

## Supplementary experiment E6

E6 uses its own frozen sample. See the [E6 protocol](docs/e6.md) and [saved results](results/e6-c9ef1c17/README.md).

Replay and analysis of the saved run use the original LF bytes. On Windows, use a checkout with `core.autocrlf=false` set before checkout so the files match their receipts. Write regenerated tables to `outputs/`.

```bash
uv run python -m project_d.experiments.replay_check results/e6-c9ef1c17/deepseek-v4-1-flash-1017
uv run python -m project_d.evaluation.e6_analysis results/e6-c9ef1c17/deepseek-v4-1-flash-1017 \
  --out outputs/e6-analysis
uv run python -m project_d.evaluation.fairness_analysis --include-e1 --out outputs/fairness-e1-e5
```

## Supplementary experiments E7 and E8

[E7](docs/e7.md) isolates the confirmation gate and extra revision on the E6 profiles. [E8](docs/e8.md) compares Hybrid and six other methods on new profiles with two scoring functions. Saved results: [E7](results/e7-364b416b/README.md), [E8](results/e8-364b416b/README.md). See the [budget proof](formal/tla/proof.md), [Strict model checks](formal/tla/validation.md#6-strict) and [VPS commands](scripts/vps/README.md#e7-and-e8).

## Supplementary experiment E9

Priority-MaxCost selects the most expensive feasible plan when the explicit priorities and option preferences tie. E9 reuses the E6 and E8 profiles and compares the new executions with archived Priority. [Results and offline reproduction](docs/e9.md)

## Qualitative negotiation analysis

The completed analysis covers 213 episodes and 2,778 semantic labels. Reviewers recorded 3,341 decisions and resolved 8 disagreements. Human verification changed 33 semantic labels. The [final CSVs](results/test-32abf0e/annotation/final/) and [final analysis](results/test-32abf0e/annotation/analysis/final/) are available in the annotation directory.

Run from the repository root. Give the annotating LLM one file from `llm/batches/size-10/` together with the rubric and schema. Save its response in `llm/responses/`. Import each returned batch by its actual filename.

```bash
uv run python -m project_d.evaluation.annotation_sample prepare
uv run python -m project_d.evaluation.annotation_sample import results/test-32abf0e/annotation/llm/responses/batch-001.jsonl
uv run python -m project_d.evaluation.annotation_sample status
uv run python -m project_d.evaluation.annotation_sample verify
# Review the individual sheets, then export unresolved disagreements if any.
uv run python -m project_d.evaluation.annotation_sample merge
# If needed, fill disagreements.csv and run merge again before final analysis.
uv run python -m project_d.evaluation.annotation_analysis
```

The [annotation guide](results/test-32abf0e/annotation/README.md) describes edits, reconciliation and preliminary analysis.
