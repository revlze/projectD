# Running series on a VPS

The runner only waits on the API, so a small server is enough: the test run (1824 episodes,
30 workers) took 34 minutes on 1 vCPU and 1 GB RAM with about 85 MB per process. The code has no
dependencies; the server needs git, python3 >= 3.11, curl and tmux, but no GitHub access.

Secrets stay out of the repository:

- `.env` in the repository root (git-ignored): `MISTRAL_API_KEY`.
- `~/.config/project-d/notify.env` (mode 600): `TG_TOKEN` of the control bot and `TG_CHAT`, the
  chat that receives notifications. Optional; without it no watcher is started.

Run from a clean tree on the commit you want to measure:

```
scripts/vps/deploy.sh ne_vps E2 E3 E4-H1 E4-delay          # test split (default --allow-test)
EXTRA_ARGS="" scripts/vps/deploy.sh ne_vps E1                # dev split
```

`deploy.sh` sends the commit as a git bundle, checks it out detached in `~/project-d`, copies the
secrets with mode 600 and starts tmux session `series`: window 0 runs `run_series.sh` (series one
after another, stop on any failure or audit issue, log in `~/series_progress.log`), window
`notify` runs `watch.sh` (events at once, a summary every 5 minutes, an alert if the run dies).

For an E6 run, check out the agreed commit in a clean working tree. The saved run used
`c9ef1c17`. Keep the original worker count when resuming:

```bash
MODEL=deepseek-v4-1-flash-1017 WORKERS=30 EXTRA_ARGS=--allow-test scripts/vps/deploy.sh ne_vps E6
```

The full run contains 240 hosted episodes and 40 offline episodes. After a transport interruption,
keep the existing output directory and restart with the same commit, model and workers. A stale
run lock can be removed after checking that its owner process has stopped. See the
[E6 protocol](../../docs/e6.md) for the output paths and analysis commands.

## E7 and E8

The saved runs used `364b416b`. E7 ran on the VPS and E8 ran locally. For a repeat run, use an agreed clean commit. These commands assume Bash from the repository root and the project environment on PATH. The preflight uses eight fixed cells on the original dev sample: Control, Gated, Repair and Hybrid on S2 and S3. The preflight and VPS deployments call the hosted API. [E7 results](../../results/e7-364b416b/README.md) · [E8 results](../../results/e8-364b416b/README.md)

```bash
export PYTHONPATH=src
python -m project_d.experiments.e6_dataset --check data/scenarios_e6
python -m project_d.experiments.e8_dataset --check data/scenarios_e8
python -m project_d.experiments.matrix E7 --dry-run
python -m project_d.experiments.matrix E8 --dry-run

# Paid preflight. Load MISTRAL_API_KEY from the local .env.
set -a
. ./.env
set +a
python -m project_d.experiments.preflight --out outputs/e7-e8-preflight
python -m project_d.experiments.preflight --verify-only --out outputs/e7-e8-preflight
python -m project_d.experiments.replay_check outputs/e7-e8-preflight/{e7,e8}
```

Local tests cover repair and Hybrid fallback. Their absence in the eight provider responses does not block a technically clean preflight.

Deploy one series at a time. Wait for a clean E7 and copy/check it before starting E8.

```bash
SESSION=e7 MODEL=deepseek-v4-1-flash-1017 WORKERS=30 EXTRA_ARGS=--allow-test \
  bash scripts/vps/deploy.sh ne_vps E7
ssh ne_vps 'tail -n 10 ~/series_progress.log'
SESSION=e8 MODEL=deepseek-v4-1-flash-1017 WORKERS=30 EXTRA_ARGS=--allow-test \
  bash scripts/vps/deploy.sh ne_vps E8
```

After a transport interruption, resume the interrupted series on the VPS at the same commit, with the same model, worker count and existing output directory. Set `SERIES=E7` or `SERIES=E8` accordingly. Check that the prior runner has stopped, including the owner of any stale lock. Resolve an audit failure or a receipt hash mismatch before restarting.

```bash
SERIES=E7
ssh ne_vps "cd ~/project-d && git rev-parse HEAD && cat ~/.series.env"
ssh ne_vps "tmux new-session -d -s resume-$(date +%s) \
  'bash ~/project-d/scripts/vps/run_series.sh $SERIES; exec bash'"
```

After both series finish, use the same local reviewed checkout to download and verify their files. SHA-256 comparison verifies the transfer. Analysis checks the frozen manifests, all receipts, audits and recomputed summaries. Replay independently checks saved requests and execution journals.

```bash
set -euo pipefail
export PYTHONPATH=src
C=$(git rev-parse --short HEAD)
MODEL=deepseek-v4-1-flash-1017
mkdir -p outputs
(
  cd outputs
  ssh ne_vps "cd ~/project-d/outputs && tar cf - e7-$C e8-$C" | tar xf -
  ssh ne_vps "cd ~/project-d/outputs && find e7-$C e8-$C -type f -print0 | \
    LC_ALL=C sort -z | xargs -0 sha256sum" | sha256sum --strict -c -
)
E7_RUN="outputs/e7-$C/$MODEL"
E8_RUN="outputs/e8-$C/$MODEL"
python -m project_d.experiments.replay_check "$E7_RUN" "$E8_RUN"
python -m project_d.evaluation.e7_e8_analysis E7 "$E7_RUN" --out outputs/e7-analysis
python -m project_d.evaluation.e7_e8_analysis E8 "$E8_RUN" --out outputs/e8-analysis
```

Using archived E6 expense for the matched methods gives about $1.54 for E7 and $1.70 for E8. E7 uses VBC as the per-cell proxy for Control/Gated and Strict for Repair/Strict. E8 uses Central-LLM as the hosted planning proxy for Hybrid and assigns Priority zero API cost. The estimated preflight is about $0.06. These are usage-based estimates. Repeated technical attempts, token usage and cache behavior can change the invoice.

### Fetching other series

Fetch the results and check them:

```
ssh ne_vps bash -c "'cd ~/project-d/outputs && tar cf - <series dirs>'" | tar xf - -C outputs
```

then compare per-file `sha256` with `LC_ALL=C` sorting on both sides and load every episode
through `RunStore.load`. Afterwards remove the secrets: `scripts/vps/cleanup.sh ne_vps` or, to
remove everything, `scripts/vps/cleanup.sh ne_vps --all`.
