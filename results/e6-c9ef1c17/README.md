# E6 - strict VBC, central planning and text priorities

280 episodes: seven methods on the ten profiles of `data/scenarios_e6` x 4 repeats (`docs/e6.md`). 240 episodes use `deepseek-v4-1-flash-1017` through the Mistral API, the 40 `Priority` episodes are offline. Code `c9ef1c17` on `master`, clean tree, prompt `phases-6-vbc`, `temperature=0.3`, `max_tokens=2048`, `reasoning_effort="none"`, 30 parallel episodes. Run on 2026-12-01 from 14:48 to 14:55 UTC on the VPS (1 vCPU, 1 GB RAM, Python 3.12.3). The profiles differ from E2 and E5, so E6 is compared within itself only.

Command (`scripts/vps/run_series.sh`, log in `progress.log`):

```
python3 -m project_d.experiments.matrix E6 --allow-test --provider mistral \
  --model deepseek-v4-1-flash-1017 --reasoning-effort none --workers 30 \
  --output-dir outputs/e6-c9ef1c17/deepseek-v4-1-flash-1017
```

Outcome: 280/280 episodes, 0 failed, 0 audit issues, all 5425 recorded HTTP responses with status 200, no retries and no `attempts/`. 3 parse errors, all with finish reason `length` (A/F `test_s3_04` r1, Central-LLM `test_s2_04` r1 and `test_s4_04` r0), each a lost turn in a completed episode. All 1403 files match the VPS copy byte for byte. Replay: 280 episodes, 0 request mismatches, 0 journal mismatches. The preflight on four dev episodes (`results/e6-dev-c9ef1c17`) was clean and is not a result.

Analysis (`analysis/`): `PYTHONPATH=src python -m project_d.evaluation.e6_analysis results/e6-c9ef1c17/deepseek-v4-1-flash-1017 --out results/e6-c9ef1c17/analysis`.

## Methods (mean over 40 episodes; `methods.csv`, `fairness_methods.csv`)

| Method | U_safe/U* | q mean (safe) | q min (safe) | q gap | Both main jobs | Agreed | Agreed within budget | est. USD, total |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A/F | 0.964 | 0.786 | 0.615 | 0.342 | 0.700 | - | - | 0.336 |
| A/R3P | 0.942 | 0.775 | 0.597 | 0.356 | 0.700 | - | - | 0.254 |
| A/VBC | 0.920 | 0.771 | 0.580 | 0.381 | 0.675 | 28/40 | 17/28 | 0.368 |
| A/VBC-F | 0.964 | 0.781 | 0.606 | 0.351 | 0.700 | 37/40 | 33/37 | 0.530 |
| A/VBC-Strict | 0.946 | 0.774 | 0.604 | 0.340 | 0.700 | 30/40 | 30/30 | 0.400 |
| Central-LLM | 0.888 | 0.715 | 0.558 | 0.313 | 0.625 | - | - | 0.033 |
| Priority | 0.971 | 0.795 | 0.634 | 0.323 | 0.700 | - | - | 0 |

No method violated the budget. Total estimated API cost of the run is $1.92 (usage of completed episodes; the provider's bill may differ).

## Observations

- Strict confirmation reached agreement in 30/40 episodes, all within budget and all completed, against 28/40 agreements of `A/VBC`, of which 17 were within budget. The repair slot opened in 19/40 episodes and produced a plan within budget in 9 of them. Utility relative to `A/VBC`: +0.026 [+0.001, +0.051], carried mainly by `test_s3_01` (+0.164). Relative to `A/VBC-F`: -0.018 [-0.034, -0.003]; relative to `A/F`: -0.018 [-0.044, +0.008]. Its `q` gap is smaller than in `A/VBC` (-0.041 [-0.071, -0.011]).
- Central-LLM ended with `planning_failed` in 4/40 episodes (zero utility each); 22 over-budget proposals and 2 invalid tool calls. Its mean over the 36 planned episodes is 0.987, so the gap to `A/F` (-0.075 [-0.141, -0.016]) comes from failed planning. It is the cheapest LLM method, with 1.5 calls per episode.
- Priority has the highest utility (0.971) at zero API cost, but its parser knows the generator's request templates and the execution is deterministic. It is a reference, not evidence that LLM coordination is unnecessary. It is not better than `A/F` by utility (+0.007 [-0.023, +0.037]).

Intervals are 10 000-draw bootstraps by profile within family strata. There are ten profiles, two per stratum. The profile is the unit, 40 episodes per method are not independent, and intervals from two profiles per stratum are likely too narrow. Read them as descriptions of this sample. There is no correction for multiple contrasts.

## Limitations found in review

An independent code review of the E6 changes (GPT-6.2 Sol, read-only, checked against the recorded data) found no defect in the executed protocol. It found one property of the data that affects interpretation: in the generator, every additional job has `cost == value` (30 of 30 additional options here; the same rule generates the E1-E5 profiles), and the request wording, budget and option counts allow the family to be recovered. Agents and Priority see costs, not values, but the costs of additional jobs carry the scoring information.

The review also found gaps in resume, receipt and missing-usage handling that did not occur in this run: all 280 receipts are present, the replay compares every request payload hash (seed included), every response has integer usage, every tool argument is a string and every episode has a cost.
