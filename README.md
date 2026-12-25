# oneM2M Adaptive Traffic Offloading

A MAPE-K-based traffic offloading system for Eclipse OM2M. When the local MN-CSE is overloaded, the gateway redirects low-priority sensor data or all incoming traffic to the cloud-side IN-CSE. The project compares rule-based QoS control with control assisted by a pretrained Random Forest (RF) model.

---

## 📁 Project Structure

```text
.
├── config.py             # Experiment configuration
├── workload.py           # Workload generation
├── backends.py           # Simulation and OM2M backends
├── monitor.py            # QoS and resource monitoring
├── controller.py         # Rule-based MAPE-K control
├── qos_controller.py     # QoS-based control
├── author_rf.py          # Pretrained RF model loading
├── feature_adapter.py    # RF feature conversion
├── rf_advisor.py         # RF-assisted decision making
├── run_experiment.py     # Main experiment script
├── run_cse.py            # Automated CSE lifecycle management
├── report.py             # Experiment summaries and plots
├── dashboard.py          # Interactive visualization
├── Dockerfile            # Python 3.10 and Java 8 runtime
├── compose.yaml          # Experiment service and bind mounts
├── docker/               # Container startup scripts
├── models/               # Model documentation and storage
├── shadow/               # Offline and online shadow evaluation
├── tests/                # Unit tests
├── requirements-ml.txt   # Python dependencies
└── README.md             # Project documentation
```

---

## 🚀 Usage

### Docker quick start

On Linux or WSL 2, install Docker Engine with Compose v2 and Buildx. Prepare the extracted OM2M test installation as described in step 3 below. The default path is `../eclipse-om2m-v1-4-1/eclipse-om2m-v1-4-1` relative to the repository. For a different location, export `OM2M_DIR` pointing to the directory containing both CSEs. Stop any host CSEs using that installation before copying it. Use a clean test installation without external database connections.

Run these commands from the repository root as your regular user. The launcher uses sudo for Docker if needed. The initial build requires internet access. The container includes Python, Java and the Python packages.

```bash
# Validate paths and ports without starting the CSEs
bash docker/run.sh --check

# Run the rule-based experiment
bash docker/run.sh mapek-qos --seed 1

# After completing step 4, compare both modes in one run
bash docker/run.sh pair --seed 1 --trust-model
```

The container runs both CSEs and the Python controller on its own loopback network. It copies the read-only installation once per container and starts IN before MN for each mode. The model directory is mounted read-only. Results and logs remain in the host's `results/auto/` directory after the container exits. See step 6 for the dashboard. For a consistent CPU and RAM reference across machines, pass the same `--cores` and `--ram-mb` values to each run.

### 1. Prepare the environment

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

### 2. Run a simulation (optional)

No OM2M installation or pretrained model is required for these three modes.

```bash
for mode in baseline naive mapek; do
  python run_experiment.py --backend sim --mode "$mode" --seed 1
done
python report.py results/sim_seed1
python dashboard.py results/sim_seed1
```

Open `results/sim_seed1/dashboard.html` in a browser to view the simulation.

### 3. Configure Eclipse OM2M

Install Java 8 and download the executable release of [Eclipse OM2M 1.4.1](https://gitlab.eclipse.org/eclipse/om2m/om2m/-/releases). Extract it into a directory containing `in-cse/` and `mn-cse/`, each with `start.sh` and `configuration/config.ini`.

Check the following settings in the two configuration files:

| Configuration key | IN-CSE | MN-CSE |
|---|---|---|
| `org.eclipse.om2m.cseType` | `IN` | `MN` |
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

### 4. Prepare the pretrained model

Download the RF model from [Hugging Face](https://huggingface.co/Youness35271/QoSModel) and save it as `models/random_forest_model.joblib`. Follow the [model verification instructions](models/README.md) to check its SHA-256 hash.

Joblib files may execute arbitrary code when loaded. Use `--trust-model` only after verifying the model source and file integrity. This step is required only for ML experiments.

### 5. Run OM2M experiments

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

To use a 60-second warm-up or the optional rule-based recovery policy:

```bash
python run_cse.py pair --seed 1 --warmup 60 --trust-model
python run_cse.py pair --seed 1 --recovery-policy rule --trust-model
```

Run `python run_cse.py --help` for additional options.

### 6. View the results

Results are saved under `results/auto/YYYYMMDD-HHMMSS-seedN/`, with CSE logs in `logs/` and experiment data in `om2m_seedN/`. A paired run produces separate `mapek-qos/` and `mapek-ml/` directories and a comparison plot (`compare.png`).

Generate an interactive dashboard (`dashboard.html`) for a single run or across separate `run_cse.py` runs:

```bash
# Single run directory
python dashboard.py results/auto/YYYYMMDD-HHMMSS-seed1/om2m_seed1

# Combine the latest run of each mode under results/auto (optionally filter by --seed)
python dashboard.py results/auto --seed 1
```

Compare success rate, mean RTT, P95 RTT, offloading ratio, and state transitions. RTT statistics include successful requests only, so interpret them alongside the success rate. RF predictions and inference times are recorded in `mapek-ml/rf_decisions.csv`.

OM2M experiments combine a simulated capacity model with real HTTP writes. They do not measure the intrinsic capacity limit of OM2M. Some original RF feature transformations remain unverified, and the comparative results are preliminary.

---

## 👥 Authors

Group 4 — [yunhsuan0510](https://github.com/yunhsuan0510) and [onepch](https://github.com/onepch)

---

## 📄 Reference and License

The QoS control strategy is adapted from [Adaptive QoS Management in OneM2M Standard: Machine Learning and Deep Learning for IoT Network Optimization](https://doi.org/10.1007/s10922-026-10071-4) (Et-Tousy et al., 2026).

The pretrained model is not distributed with this repository. Refer to the original model provider for its licensing terms.
