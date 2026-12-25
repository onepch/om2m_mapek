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

### Clone the repository

Install Git and clone the full project.

```bash
git clone https://github.com/yunhsuan0510/om2m_mapek.git
cd om2m_mapek
```

If you need Docker and this checkout lacks `docker/run.sh`, run the following commands in the fresh clone to check out the [Docker branch](https://github.com/onepch/om2m_mapek/tree/docker).

```bash
git fetch https://github.com/onepch/om2m_mapek.git docker
git switch -c docker FETCH_HEAD
```

Run all remaining commands from this directory. Choose [manual setup](#manual-setup) to configure the CSEs yourself or [Docker setup](#docker-setup) to let Docker prepare them. Both methods support the same OM2M experiments.

| Mode | Description |
|---|---|
| `baseline` | No offloading |
| `naive` | Immediate threshold-based offloading |
| `mapek` | Original demand-based MAPE-K control |
| `mapek-qos` | Rule-based QoS control |
| `mapek-ml` | RF-assisted QoS control |

The `pair` command runs `mapek-qos` and then `mapek-ml` with the same seed. Each mode starts IN-CSE, waits for it to respond, starts MN-CSE and waits for it to respond before sending traffic. Both CSEs shut down after each mode.

### Manual setup

#### 1. Install Python dependencies

On Ubuntu or WSL 2, install Bash and [uv](https://docs.astral.sh/uv/getting-started/installation/). Use Python 3.10 for the pretrained model.

```bash
uv venv --python 3.10 .venv-ml
source .venv-ml/bin/activate
uv pip install -r requirements-ml.txt matplotlib==3.9.4
```

#### 2. Configure Eclipse OM2M

Install Java 8 and download the executable release of [Eclipse OM2M 1.4.1](https://download.eclipse.org/om2m/releases/1.4.1/eclipse-om2m-v1-4-1.zip). Extract it into a directory containing `in-cse/` and `mn-cse/`, each with `start.sh` and `configuration/config.ini`.

Use a dedicated test installation with the `admin:admin` credentials. **Setting `dbReset=true` clears the CSE database on every startup.** Check these settings in both configuration files.

| Configuration key | IN-CSE | MN-CSE |
|---|---|---|
| `org.eclipse.om2m.cseType` | `IN-CSE` | `MN` |
| `org.eclipse.om2m.cseBaseId` | `in-cse` | `mn-cse` |
| `org.eclipse.om2m.cseBaseName` | `in-name` | `mn-name` |
| `org.eclipse.equinox.http.jetty.http.port` | `8080` | `8282` |
| `org.eclipse.om2m.cseBaseAddress` | `127.0.0.1` | `127.0.0.1` |
| `org.eclipse.om2m.coap.port` | `5683` | `5684` |
| `org.eclipse.om2m.remoteCseAddress` | — | `127.0.0.1` |
| `org.eclipse.om2m.remoteCsePort` | — | `8080` |
| `org.eclipse.om2m.remoteCseId` | — | `in-cse` |
| `org.eclipse.om2m.remoteCseName` | — | `in-name` |
| `org.eclipse.om2m.dbReset` | `true` | `true` |

Set the OM2M installation path and check the configuration before running experiments. Replace the example path with your own.

```bash
export OM2M_DIR="$HOME/om2m-final-project/eclipse-om2m-v1-4-1/eclipse-om2m-v1-4-1"
python run_cse.py --check
```

Ports 8080 and 8282 must be free. Do not start the CSEs manually when using `run_cse.py`.

#### 3. Run an experiment

Run rule-based control without a model.

```bash
python run_cse.py mapek-qos --seed 1
```

For `mapek-ml` or `pair`, sign in to [Hugging Face](https://huggingface.co/Youness35271/QoSModel), download `random_forest_model.joblib` and save it as `models/random_forest_model.joblib`. [Verify the file](models/README.md) and use `--trust-model` only if you trust the source. Loading a Joblib file can execute code.

```bash
python run_cse.py pair --seed 1 --trust-model
```

To use a 60-second warm-up or the optional rule-based recovery policy:

```bash
python run_cse.py pair --seed 1 --warmup 60 --trust-model
python run_cse.py pair --seed 1 --recovery-policy rule --trust-model
```

Run `python run_cse.py --help` for additional options.

### Docker setup

On Linux or WSL 2, install Bash and Docker Engine with Compose v2 and Buildx. You do not need to install Python, Java or OM2M on the host. Run the launcher as your regular user. It uses `sudo` for Docker if needed.

The first build needs internet access. Docker downloads [Eclipse OM2M 1.4.1](https://download.eclipse.org/om2m/releases/1.4.1/), verifies its SHA-256 digest and configures both CSEs in a cached build layer. If the Eclipse server is unavailable, place the original archive at `docker/eclipse-om2m-v1-4-1.zip` before building. Keep the archive out of Git. Docker uses its own installation and ignores the host's `OM2M_DIR`.

```bash
# Optional: build the image and check CSE settings without starting either CSE
bash docker/run.sh --check

# Run rule-based control only
bash docker/run.sh mapek-qos --seed 1
```

For `mapek-ml` or `pair`, sign in to [Hugging Face](https://huggingface.co/Youness35271/QoSModel) and save the model as `models/random_forest_model.joblib`. Docker mounts the model directory read-only. The launcher verifies the SHA-256 digest before starting the experiment. Use `--trust-model` only if you trust the source. Loading a Joblib file can execute code.

```bash
# Compare rule-based and RF-assisted control
bash docker/run.sh pair --seed 1 --trust-model
```

The container uses loopback networking and resets only its private CSE databases. Results stay on the host after the container exits.

### View OM2M results

Open `dashboard.html` in a browser to replay request routing, queue length, simulated CPU usage, offload levels, P95 RTT and failure rate over time. Both launchers generate it automatically alongside `compare.png` in `results/auto/YYYYMMDD-HHMMSS-seedN/om2m_seedN/`. In Docker output, `/app/results/` corresponds to `results/` on the host.

For paired runs, the same folder contains separate `mapek-qos/` and `mapek-ml/` directories. The parent directory contains the CSE logs under `logs/`. With the default workload and seed 1, each mode generates 8,863 requests.

Compare success rate, mean RTT, P95 RTT, offloading ratio, and state transitions. RTT statistics include successful requests only, so interpret them alongside the success rate. RF predictions and inference times are recorded in `mapek-ml/rf_decisions.csv`.

### Reproducibility

With the same project version and workload settings, a fixed seed reproduces the planned request times and priorities. Actual delivery times, success rates and RTTs can vary with host load, hardware and process scheduling. When comparing runs, keep the environment and settings consistent and retain each mode’s `run_config.json` with its results.

OM2M experiments combine a simulated capacity model with real HTTP writes. They do not measure the intrinsic capacity limit of OM2M. Some original RF feature transformations remain unverified, and the comparative results are preliminary.

### Optional simulation

Use the Python environment from [manual setup](#manual-setup), step 1. Simulation runs do not need Java, OM2M or a pretrained model. Generate the plot and dashboard explicitly for this workflow.

```bash
for mode in baseline naive mapek; do
  python run_experiment.py --backend sim --mode "$mode" --seed 1
done
python report.py results/sim_seed1
python dashboard.py results/sim_seed1
```

Open `results/sim_seed1/dashboard.html` in a browser to view the simulation.

---

## 👥 Authors

Group 4 — [yunhsuan0510](https://github.com/yunhsuan0510) and [onepch](https://github.com/onepch)

---

## 📄 Reference and Model License

The QoS control strategy is adapted from [Adaptive QoS Management in OneM2M Standard: Machine Learning and Deep Learning for IoT Network Optimization](https://doi.org/10.1007/s10922-026-10071-4) (Et-Tousy et al., 2026).

The pretrained model is not distributed with this repository. Refer to the original model provider for its licensing terms.
