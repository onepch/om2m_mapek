# System Architecture and OM2M Write Verification

This document describes the single-container dual-CSE architecture, simulated capacity and cloud network delay models, the separation between GET health probes and CIN write RTT measurements, and how resource creation and contentInstance (`CIN`) writes are verified on both Eclipse OM2M CSEs.

---

## 1. Architecture Overview

Vector diagram: [architecture.svg](architecture.svg)

```mermaid
flowchart LR
    subgraph Docker["Docker Container (network_mode: none, 127.0.0.1)"]
        subgraph Py["Python Control & Monitoring (run_cse.py / run_experiment.py)"]
            W["core/workload.py\nPoisson arrivals (low / high)"]
            C["QoSController\nL0 / L1 / L2"]
            RF["RFAdvisor\n(random_forest_model.joblib, ro)"]
            M["QoSMonitor (5 s window CIN RTT/SR)\n+ /proc/mn_pid (real CPU/RAM)"]
            W --> C
            RF -.-> C
            M --> C
        end

        subgraph Sim["Simulated Capacity & Network Delay (core/backends.py / core/config.py)"]
            CL["Local CapacityModel\nworkers=4, service=40 ms, queue=200\n→ Simulated local CPU"]
            ND["CLOUD_NET_DELAY\n80 ms"] --> CC["Cloud CapacityModel\nworkers=32, service=40 ms, queue=200\n→ Simulated cloud CPU"]
            POOL["OM2MClient POST ThreadPool\nshared (64) / split (32+32)"]
            CL --> POOL
            CC --> POOL
        end

        subgraph OM2M["Two Eclipse OM2M 1.4.1 CSEs (Java 8)"]
            MN["MN-CSE (127.0.0.1:8282)\n/~/mn-cse/mn-name\nAE: LOADTEST → CNT: low, high → CIN"]
            IN["IN-CSE (127.0.0.1:8080)\n/~/in-cse/in-name\nCSR: mn-cse, AE: LOADTEST → CNT: low, high → CIN"]
            MN -. "remoteCse=127.0.0.1:8080" .-> IN
        end

        C -- "route=local" --> CL
        C -- "route=cloud" --> ND
        POOL -- "POST CIN (ty=4, 5 s timeout)" --> MN
        POOL -- "POST CIN (ty=4, 5 s timeout)" --> IN
        C -. "GET health probe (0.3 s timeout)" .-> MN
        C -. "Pre-escalation GET probe (0.3 s timeout)" .-> IN
        POOL -- "completed/ok/rtt_ms" --> M
    end
```

---

## 2. GET Health Probe vs. CIN Write RTT

| Aspect | GET Health Probe (Control Plane) | CIN Write RTT (Data Plane) |
|---|---|---|
| Entry points | `OM2MClient.probe()` (`core/backends.py`, `run_experiment.py` `collect_probes`) | `OM2MClient.write_detail()` (`run_experiment.py` `serve` / `send`) |
| HTTP request | `GET /~/{cse_id}/{cse_name}` | `POST /~/{cse_id}/{cse_name}/LOADTEST/{low\|high}` (`Content-Type: application/xml;ty=4`, `<m2m:cin>`) |
| Timeout | `probe_timeout = 0.3 s` | `request_timeout = 5.0 s` |
| Execution path | Runs on the default asyncio executor; **bypasses** `CapacityModel` and `CLOUD_NET_DELAY` | Passes through `CLOUD_NET_DELAY` (for cloud), `CapacityModel`, and the POST `ThreadPoolExecutor` (`shared` or `split`) |
| Output logs | `probes.csv` (MN polled every `0.5 s`), `rf_decisions.csv` / `control_decisions.csv` (`cloud_probe_ms`) | `requests.csv` (`rtt_ms`, `queue_ms`, `http_ms`, `http_status`, `detail_reason`) |
| Control role | 1. MN probe gates `L2` `standby_recovery`<br>2. IN probe checks cloud reachability before escalation (`cloud_unavailable` if unreachable) | Aggregated over a 5 s sliding window by `QoSMonitor` into `local_rtt_ms`, `local_success_rate_pct`, and `local_throughput_rps` |
| Design invariant | **GET probe latency never substitutes for CIN write QoS** | Reflects actual end-to-end resource creation latency in OM2M |

---

## 3. Resource Tree and CIN Write Verification

### Automatic Snapshot (`om2m_evidence.json`)

Before shutting down the CSEs at the end of each `om2m` run, `run_experiment.py` invokes `OM2MClient.snapshot_evidence()` on both `local` (MN-CSE) and `cloud` (IN-CSE) and writes `om2m_evidence.json` in the mode output directory:

* `http_201_counts`: total `HTTP 201 Created` responses recorded in `requests.csv` for `local` and `cloud` routes.
* `cse_snapshots.local` and `cse_snapshots.cloud`:
  * `cse_children`: child resources returned by `CSEBase?rcn=5` (such as the `mn-cse` remote CSE registration on IN-CSE and the `LOADTEST` `AE`).
  * `containers.low` and `containers.high`: container resource ID (`ri`), current instance count (`cni`, bounded by `mni=10000`), and the latest `<m2m:cin>` retrieved via `/la` (`ri`, `ct`, `con`, and raw XML).

### Manual Verification Commands

When both CSEs are running, the resource trees and latest written `CIN` instances can be queried directly via `curl`:

```bash
# 1. Inspect IN-CSE resource tree (shows mn-cse CSR and LOADTEST AE)
curl -s -H "X-M2M-Origin: admin:admin" -H "Accept: application/xml" \
  "http://127.0.0.1:8080/~/in-cse/in-name?rcn=5"

# 2. Inspect MN-CSE LOADTEST AE and containers
curl -s -H "X-M2M-Origin: admin:admin" -H "Accept: application/xml" \
  "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST?rcn=5"

# 3. Inspect the latest CIN written to MN-CSE and IN-CSE (/la)
curl -s -H "X-M2M-Origin: admin:admin" -H "Accept: application/xml" \
  "http://127.0.0.1:8282/~/mn-cse/mn-name/LOADTEST/high/la"

curl -s -H "X-M2M-Origin: admin:admin" -H "Accept: application/xml" \
  "http://127.0.0.1:8080/~/in-cse/in-name/LOADTEST/low/la"
```
