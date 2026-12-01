# E6 - strict VBC, central planning and text priorities

280 episodes: seven methods on the ten profiles of `data/scenarios_e6` x 4 repeats (`docs/e6.md`). 240 episodes use `deepseek-v4-1-flash-1017` through the Mistral API, the 40 `Priority` episodes are offline. Code `c9ef1c17` on `master`, clean tree, `temperature=0.3`, `max_tokens=2048`, `reasoning_effort="none"`, 30 parallel episodes. Run on 2026-12-01 from 14:48 to 14:55 UTC on the VPS (1 vCPU, 1 GB RAM, Python 3.12.3). The profiles differ from E2 and E5, so E6 is compared within itself only.

Prompt versions in the [run manifest](deepseek-v4-1-flash-1017/run_manifest.json) are `phases-6-vbc` for the four existing distributed variants, `phases-vbc-strict-1` for A/VBC-Strict and `central-llm-1` for Central-LLM. `priority-1` is the offline method version, with no LLM prompt.

Command (`scripts/vps/run_series.sh`, log in `progress.log`):

```
python3 -m project_d.experiments.matrix E6 --allow-test --provider mistral \
  --model deepseek-v4-1-flash-1017 --reasoning-effort none --workers 30 \
  --output-dir outputs/e6-c9ef1c17/deepseek-v4-1-flash-1017
```

Outcome: 280/280 episodes, 0 failed, 0 audit issues, all 5425 recorded HTTP responses with status 200, no retries and no `attempts/`. 3 parse errors, all with finish reason `length`. A/F `test_s3_04` r1 had one failed distributed decision. Central-LLM `test_s2_04` r1 and `test_s4_04` r0 each had a failed planning attempt. All three episodes remain in the analysis. All 1403 files match the VPS copy byte for byte. Replay: 280 episodes, 0 request mismatches, 0 journal mismatches. The four [dev preflight episodes](../e6-dev-c9ef1c17) completed without failures or audit issues and are counted separately.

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

- Strict confirmation reached agreement in 30/40 episodes, all within budget and all completed, against 28/40 agreements of `A/VBC`, of which 17 were within budget. The repair slot opened in 19/40 episodes and produced a plan within budget in 9 of them. Mean `U_safe/U*` was 0.026 higher than `A/VBC` [+0.001, +0.051], with the largest profile difference on `test_s3_01` (+0.164). The comparison combines budget-gated confirmation and the extra revision slot. Relative to `A/VBC-F`: -0.018 [-0.034, -0.003]; relative to `A/F`: -0.018 [-0.044, +0.008]. Its `q` gap is smaller than in `A/VBC` (-0.041 [-0.071, -0.011]).
- A/VBC-F and A/F both round to 0.964 in this sample. The observed means alone cannot establish equivalence. Estimated API cost is higher for A/VBC-F ($0.530 versus $0.336).
- Central-LLM ended with `planning_failed` in 4/40 episodes (zero utility each), with 22 over-budget proposals and 2 invalid tool calls across the run. In each failed episode the planner kept the same jobs across attempts. Cheaper variants still left the plan over budget. All four failures contribute to the mean of 0.888 and the gap to `A/F` (-0.075 [-0.141, -0.016]). The mean of 0.987 over the 36 planned episodes is a diagnostic. Central-LLM has the lowest estimated API cost among LLM methods, with 1.5 calls per episode.
- Priority has the highest observed mean `U_safe/U*` (0.971) at zero API cost. Its advantage of 0.007 over `A/F` [-0.023, +0.037] is inconclusive.

The difference in mean safe `q` between first and second in processing order is +27.61 percentage points for A/VBC, +14.26 for A/VBC-Strict, +11.56 for A/VBC-F, +14.22 for A/F, +17.90 for A/R3P, -0.99 for Central-LLM and 0 for Priority. This contrast follows processing order. The original user roles have their own columns. A zero mean difference can coexist with uneven outcomes in individual episodes. The four zero outcomes for Central-LLM lower its mean absolute gap, and Jain is defined in 36 of 40 episodes. [Fairness table](analysis/fairness_methods.csv)

Intervals are 10 000-draw bootstraps by profile within family strata. There are ten profiles, two per stratum. The profile is the unit, 40 episodes per method are not independent, and intervals from two profiles per stratum are likely too narrow. Read them as descriptions of this sample. There is no correction for multiple contrasts.

## Limitations found in review

An independent review checked the E6 source against the saved runs. It found no protocol defect affecting this run. The generator sets `cost == value` for additional job options (30 of 30 in E6, with the same rule in E1-E5). Methods receive the cost field, so it carries scoring information for these options while hidden `value` stays with the evaluator. Request wording, budget and option counts may provide family cues. How reliably they identify the family was not measured.

Priority depends on the generator's fixed request templates. Both centralized controls combine access to both public catalogs with deterministic execution. Comparisons with the distributed variants cover both changes.

The review also found gaps in resume, receipt and missing-usage handling that did not occur in this run: all 280 receipts are present, the replay compares every request payload hash (seed included), every response has integer usage, every tool argument is a string and every episode has a cost.
