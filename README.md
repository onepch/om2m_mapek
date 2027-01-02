# oneM2M Adaptive Traffic Offloading

A MAPE-K-based traffic offloading system for Eclipse OM2M. When the local MN-CSE is overloaded, the gateway redirects low-priority sensor data or all incoming traffic to the cloud-side IN-CSE. The project compares rule-based QoS control with control assisted by a pretrained Random Forest (RF) model.

---

## 📁 Project Structure

```text
.
├── run_cse.py                    # Automated OM2M experiment launcher
├── run_experiment.py             # Main experiment script
├── report.py                     # Experiment summaries and plots
├── dashboard.py                  # Interactive visualization
├── diagnose.py                   # HTTP bottleneck and RF decision diagnostics
├── core/                         # Internal experiment implementation
│   ├── __init__.py
│   ├── config.py                 # Experiment configuration
│   ├── experiment_options.py     # CLI options, validation and run naming
│   ├── cse.py                    # CSE lifecycle and readiness checks
│   ├── workload.py               # Workload generation
│   ├── backends.py               # Simulation and OM2M backends
│   ├── monitor.py                # QoS and resource monitoring
│   ├── controller.py             # Rule-based MAPE-K control
│   ├── qos_controller.py         # QoS-based control
│   ├── author_rf.py              # Pretrained RF model loading
│   ├── feature_adapter.py        # RF feature conversion
│   └── rf_advisor.py             # RF-assisted decision making
├── reporting/                    # Result output, metrics and batch aggregation
│   ├── __init__.py
│   ├── metrics.py                # Data loading, consistency checks and metrics
│   ├── batch.py                  # Multi-seed summaries
│   └── results.py                # Per-run CSV and JSON output
├── templates/                    # Dashboard and diagnostics HTML templates
├── docker/                       # Container startup scripts
├── docs/                         # Architecture documentation
├── models/                       # Model documentation and storage
├── shadow/                       # Offline and online shadow evaluation
├── tests/                        # Unit tests
├── .dockerignore
├── .gitignore
├── Dockerfile                    # Python 3.10 and Java 8 runtime
├── compose.yaml                  # Experiment service and bind mounts
├── requirements-ml.txt           # Python dependencies
└── README.md                     # Project documentation
```

---

## 🚀 Usage

### Docker quick start

On Linux or WSL 2, install Bash and Docker Engine with Compose v2 and Buildx. Run the following commands from the repository root as your regular user. The launcher uses sudo for Docker if needed. No host Python, Java or OM2M installation is required.

```bash
# Optional: build the image and check CSE settings without starting either CSE
bash docker/run.sh --check

# Run rule-based control only
bash docker/run.sh mapek-qos --seed 1
```

For `mapek-ml`, `pair`, or `trio`, sign in to [Hugging Face](https://huggingface.co/Youness35271/QoSModel), download `random_forest_model.joblib` manually and save it as `models/random_forest_model.joblib`. Follow the [model verification instructions](models/README.md). The launcher checks the SHA-256 digest before starting the experiment. Loading a Joblib file can execute code, so use `--trust-model` only if you trust the source. Docker does not need your Hugging Face credentials.

```bash
# Compare rule-based and RF-assisted control
bash docker/run.sh pair --seed 1 --trust-model
```

The first build needs internet access. Docker downloads [Eclipse OM2M 1.4.1](https://download.eclipse.org/om2m/releases/1.4.1/), verifies its SHA-256 digest and configures both CSEs in a cached build layer. If the Eclipse server is unavailable, place the original archive at `docker/eclipse-om2m-v1-4-1.zip` before building. Keep the archive out of Git. Docker uses its own installation and ignores the host's `OM2M_DIR`.

The experiment container has only loopback networking and read-only model access. Each mode starts IN-CSE before MN-CSE and resets only the container's private test databases. Results and logs remain under `results/auto/` on the host. For a consistent resource reference, pass the same `--cores` and `--ram-mb` values across runs.

### Reproduce the reported comparison

Run all three modes with the model prepared above. The original runs used 8 logical CPUs and 11,901 MiB as normalization references. These flags do not allocate Docker resources.

```bash
bash docker/run.sh trio --seeds 10 11 12 --order rotate \
  --cores 8 --ram-mb 11901 --warmup 10 \
  --request-timeout 5 --probe-timeout 0.3 \
  --pool-mode split --pool-workers 64 \
  --qos-normal-rtt-ms 2000 --qos-critical-rtt-ms 4000 \
  --recovery-policy rule --trust-model
```

For the sensitivity run, change only the two RTT thresholds to 500 and 1500 ms. Keep the HTTP timeout at 5 seconds. Compare the batches separately.

Each container retains up to 10,000 content instances (`MNI` in `core/config.py`). Before sending traffic, the runner checks the high and low containers on both CSEs. A mismatch stops the run without changing existing limits.

### Local setup without Docker

#### 1. Prepare the environment

- Ubuntu or WSL 2 with Bash
- Python 3.10 and [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Java 8 and Eclipse OM2M 1.4.1 (required for OM2M experiments only)
- Python dependencies in `requirements-ml.txt` and Matplotlib for comparison plots

Run the following commands from the project root:

```bash
uv venv --python 3.10 .venv-ml
source .venv-ml/bin/activate
uv pip install -r requirements-ml.txt matplotlib
```

#### 2. Run a simulation (optional)

No OM2M installation or pretrained model is required for these three modes.

```bash
for mode in baseline naive mapek; do
  python run_experiment.py --backend sim --mode "$mode" --seed 1
done
python report.py results/sim_seed1
python dashboard.py results/sim_seed1
```

To run switching-cost sensitivity or `mapek` ablation studies without overwriting `results/sim_seed1` (variant flags automatically append a suffix such as `_sp200ms` or `_nowin`, or use `--tag`):

```bash
python run_experiment.py --backend sim --mode naive --seed 1 --switch-penalty-ms 200
python run_experiment.py --backend sim --mode mapek --seed 1 --switch-penalty-ms 200
python run_experiment.py --backend sim --mode mapek --seed 1 --no-window
python report.py results/sim_seed1_sp200ms
```

Open `results/sim_seed1/dashboard.html` in a browser to view the simulation.

#### 3. Configure Eclipse OM2M

Install Java 8 and download the executable release of [Eclipse OM2M 1.4.1](https://download.eclipse.org/om2m/releases/1.4.1/eclipse-om2m-v1-4-1.zip). Extract it into a directory containing `in-cse/` and `mn-cse/`, each with `start.sh` and `configuration/config.ini`.

Check the following settings in the two configuration files:

| Configuration key | IN-CSE | MN-CSE |
|---|---|---|
| `org.eclipse.om2m.cseType` | `IN-CSE` | `MN` |
| `org.eclipse.om2m.cseBaseId` | `in-cse` | `mn-cse` |
| `org.eclipse.om2m.cseBaseName` | `in-name` | `mn-name` |
| `org.eclipse.equinox.http.jetty.http.port` | `8080` | `8282` |
| `org.eclipse.om2m.remoteCseAddress` | — | `127.0.0.1` |
| `org.eclipse.om2m.remoteCsePort` | — | `8080` |
| `org.eclipse.om2m.remoteCseId` | — | `in-cse` |
| `org.eclipse.om2m.remoteCseName` | — | `in-name` |
| `org.eclipse.om2m.dbReset` | `true` | `true` |

Use a dedicated test installation with the `admin:admin` credentials. **Setting `dbReset=true` clears the CSE database on every startup.**

Set the OM2M installation path and check the configuration before running experiments. Replace the example path with your own.

```bash
export OM2M_DIR="$HOME/om2m-final-project/eclipse-om2m-v1-4-1/eclipse-om2m-v1-4-1"
python run_cse.py --check
```

Ports 8080 and 8282 must be free. Do not start the CSEs manually when using `run_cse.py`.

#### 4. Prepare the pretrained model

Download the RF model from [Hugging Face](https://huggingface.co/Youness35271/QoSModel) and save it as `models/random_forest_model.joblib`. Follow the [model verification instructions](models/README.md) to check its SHA-256 hash.

Joblib files may execute arbitrary code when loaded. Use `--trust-model` only after verifying the model source and file integrity. This step is required only for ML experiments.

#### 5. Run OM2M experiments

| Mode | Description |
|---|---|
| `baseline` | No offloading |
| `naive` | Immediate threshold-based offloading |
| `mapek` | Original demand-based MAPE-K control |
| `mapek-qos` | Rule-based QoS control |
| `mapek-ml` | RF-assisted QoS control |

Run a single experiment:

```bash
python run_cse.py mapek-qos --seed 1
```

Compare rule-based and RF-assisted control:

```bash
python run_cse.py pair --seed 1 --trust-model
```

The script starts IN-CSE first, waits until it is ready, and then starts MN-CSE. It runs each experiment with a separate CSE lifecycle and shuts down both CSEs afterward. Each run generates 8,863 requests with the default configuration and seed 1.

To use a 60-second warm-up, split the MN/IN HTTP executor pool (`--pool-mode split`), or enable the optional rule-based recovery policy:

```bash
python run_cse.py pair --seed 1 --warmup 60 --trust-model
python run_cse.py pair --seed 1 --pool-mode split --trust-model
python run_cse.py pair --seed 1 --recovery-policy rule --trust-model
```

Compare all three modes (`baseline`, `mapek-qos`, `mapek-ml`) across multiple seeds with rotated execution order and fixed resource/RTT settings:

```bash
python run_cse.py trio --seeds 1 2 3 --trust-model --cores 12 --ram-mb 8192 --pool-mode split --recovery-policy rule
```

Key control and experiment flags for the automatic launcher (`run_cse.py` or `bash docker/run.sh`):

- `--qos-normal-rtt-ms` / `--qos-critical-rtt-ms`: calibrated defaults are `500` / `1500` ms.
- `--rule-cpu-cores` / `--rule-ram-mb`: optional container quota denominators used **only** by the QoS rules (`--cores` / `--ram-mb` still scale RF features so the pretrained model inputs stay consistent; if omitted, rules use host capacity).
- `--overload-floor`: in `mapek-ml`, prevents the RF model from returning a level lower than the rule-triggered overload level (by default RF may override the rule-triggered level).
- `--recovery-policy rule`: keeps rule-gated recovery in both `mapek-qos` and `mapek-ml`.
- `--ml-guardrails` (in `run_cse.py`): preset enabling both `--overload-floor` and `--recovery-policy rule` while preserving the original pretrained RF model and real `time.time()` timestamps for out-of-distribution diagnostics in `diagnose.py`.
- `--order rotate|fixed` and `--seeds ...`: rotates mode execution order per seed in `trio` and writes `batch_summary.csv` via `report.py --batch`.
- `--switch-penalty-ms` / `--tag` (and `--no-window`, `--no-hysteresis`, `--no-dwell` for `mapek`, `--overload-floor` for `mapek-ml`): opt-in switching delay, overload floor, and ablation switches automatically append suffixes (such as `_sp200ms`, `_nowin`, `_floor`) to `<backend>_seed<N>` to keep variants separate from the default output directory.

Run `python run_cse.py --help` for additional options (all flags also work with `bash docker/run.sh`). For direct runs, use `python run_experiment.py --help`; it accepts individual modes and uses `--qos-cpu-cores` and `--mn-ram-mb` for the resource references instead of the launcher's `--cores` and `--ram-mb`. Batch execution, warm-up, CSE lifecycle management and `--ml-guardrails` belong to the automatic launcher.

#### 6. View the results

Single-seed results are saved under `results/auto/YYYYMMDD-HHMMSS-seedN/`, with CSE logs in `logs/` and experiment data in `om2m_seedN/` (plus any variant suffix). Multi-seed runs use `results/auto/YYYYMMDD-HHMMSS-batch/`, with one experiment directory per seed and a combined `batch_summary.csv`. Each completed run automatically generates:

- `compare.png`: comparison plots of P95 RTT, success rate, local/cloud failure rates, simulated local CPU, and offload level.
- `dashboard.html`: an interactive dashboard for replaying request routing, queue length, CPU usage, offload levels, P95 RTT, and failure rate over time (also supports combining results across runs).
- `diagnostics.html`: an interactive diagnostics report from `diagnose.py` breaking down MN/IN HTTP executor queue time, HTTP processing time, failure reasons, and RF feature/decision comparisons (with sensitivity checks when `mapek-ml` runs with `--trust-model`).
- `om2m_evidence.json` (within each mode directory): captured from live MN-CSE and IN-CSE resource trees (`LOADTEST` containers and latest `<m2m:cin>`) right before shutdown.

See [docs/architecture.md](docs/architecture.md) and [docs/architecture.svg](docs/architecture.svg) for the single-container dual-CSE architecture diagram, GET probe vs CIN write RTT comparison, and verification commands.

A paired run produces separate `mapek-qos/` and `mapek-ml/` directories under `om2m_seedN/`.

Compare success rate, mean RTT, P95 RTT, offloading ratio, and state transitions. RTT statistics include successful requests only, so interpret them alongside the success rate. Request-level HTTP queue/processing timings are recorded in `requests.csv`, and RF predictions and inference times are recorded in `mapek-ml/rf_decisions.csv`.

OM2M experiments combine a simulated capacity model with real HTTP writes. They do not measure the intrinsic capacity limit of OM2M. Some original RF feature transformations remain unverified, and the comparative results are preliminary.

---

## 👥 Authors

Group 4 — [林昀萱](https://github.com/yunhsuan0510) and [何佩臻](https://github.com/onepch)

---

## 📄 Reference and License

The QoS control strategy is adapted from [Adaptive QoS Management in OneM2M Standard: Machine Learning and Deep Learning for IoT Network Optimization](https://doi.org/10.1007/s10922-026-10071-4) (Et-Tousy et al., 2026).

The pretrained model is not distributed with this repository. Refer to the original model provider for its licensing terms.
