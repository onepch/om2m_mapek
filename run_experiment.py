"""執行一次實驗。預設是純模擬（虛擬時間，結果與主機性能無關）。"""
import argparse
import asyncio
import csv
import json
import sys
import os
from pathlib import Path

from core import config as C
from core.backends import CapacityModel, OM2MClient
from core.controller import Controller
from core.qos_controller import QoSController
from core.workload import build_schedule, total_duration
import time
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
from core.monitor import QoSMonitor, process_ram_mb
import math
from shadow.online_shadow import OnlineShadow, SHADOW_FIELDS
from core.rf_advisor import RFAdvisor

class VirtualClockLoop(asyncio.SelectorEventLoop):
    """虛擬時鐘：需要等待時直接把時間往前撥。

    注意：用到 asyncio 的內部屬性 _selector（已在 CPython 上使用此做法，
    未來 Python 版本若改動內部實作，這裡需跟著調整）。
    """

    def __init__(self):
        super().__init__()
        self._virtual_now = 0.0
        real_select = self._selector.select

        def select(timeout=None):
            if timeout and timeout > 0:
                self._virtual_now += timeout
            return real_select(0)

        self._selector.select = select

    def time(self):
        return self._virtual_now


def process_cpu_seconds(pid):
    """讀 /proc 取得行程累計 CPU 秒數（僅 Linux / WSL）。"""
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")

async def collect_probes(client, controller, start, probes):
    """Collect independent MN-CSE probe measurements."""
    loop = asyncio.get_running_loop()
    interval = C.SAMPLE_INTERVAL
    end = start + total_duration()
    next_at = start + interval

    while next_at < end:
        await asyncio.sleep(max(0, next_at - loop.time()))

        sent = loop.time()

        if sent >= end:
            break

        level = controller.level
        result = await client.probe()
        finished = loop.time()

        probes.append([
            round(sent - start, 4),
            round(finished - start, 4),
            level,
            result["status"],
            result["http_status"],
            result["elapsed_ms"],
        ])

        next_at += interval

        while next_at <= finished:
            next_at += interval

def deadline_status(raw_status, elapsed_s, timeout_s):
    """Classify client-observed completion before rounding the RTT."""
    return "timeout" if elapsed_s > timeout_s else raw_status


def _pool_allocation(pool_mode, pool_workers):
    if pool_mode == "split":
        local_workers = pool_workers // 2
        return local_workers, pool_workers - local_workers
    return pool_workers, pool_workers


def _extract_http_trace(trace, raw_status, status, now_pc):
    if "http_status" in trace:
        queue_ms = round(trace.get("queue_ms", 0.0), 2)
        http_ms = round(trace.get("http_ms", 0.0), 2)
        http_status = trace["http_status"]
        reason = trace.get("reason", raw_status)
        if status == "timeout" and reason == "ok":
            reason = "http_deadline_timeout"
        return queue_ms, http_ms, http_status, reason
    if "started_at" in trace:
        queue_ms = round(trace["queue_ms"], 2)
        http_ms = round((now_pc - trace["started_at"]) * 1000, 2)
        return queue_ms, http_ms, "", "http_deadline_timeout"
    if "submitted_at" in trace:
        queue_ms = round((now_pc - trace["submitted_at"]) * 1000, 2)
        return queue_ms, 0.0, "", "pool_queue_timeout"
    if raw_status == "rejected":
        return "", "", "", "capacity_rejected"
    if status == "timeout":
        return "", "", "", f"{trace.get('stage', 'unknown')}_timeout"
    return "", "", "", raw_status


def run_subdir_name(backend, seed, *, no_window=False, no_hysteresis=False,
                    no_dwell=False, switch_penalty_ms=0.0,
                    overload_floor=False, tag=None):
    """Build run directory name so ablation/penalty variants do not overwrite baseline runs."""
    parts = [f"{backend}_seed{seed}"]
    if no_window:
        parts.append("nowin")
    if no_hysteresis:
        parts.append("nohyst")
    if no_dwell:
        parts.append("nodwell")
    if switch_penalty_ms > 0:
        sp_txt = f"{switch_penalty_ms:g}".replace(".", "p")
        parts.append(f"sp{sp_txt}ms")
    if overload_floor:
        parts.append("floor")
    if tag:
        cleaned = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in str(tag)).strip("-_")
        if cleaned:
            parts.append(cleaned)
    return "_".join(parts)


async def run(args, probes=None, shadow=None, advisor=None, rf_decisions=None, evidence=None):
    loop = asyncio.get_running_loop()
    local = CapacityModel(C.LOCAL_WORKERS, C.SERVICE_TIME, C.QUEUE_LIMIT)
    cloud = CapacityModel(C.CLOUD_WORKERS, C.SERVICE_TIME, C.QUEUE_LIMIT)
    clients = {}
    created_executors = []
    if args.backend == "om2m":
        pool_mode = getattr(args, "pool_mode", "shared")
        pool_workers = getattr(args, "pool_workers", 64)
        local_workers, cloud_workers = _pool_allocation(pool_mode, pool_workers)
        if pool_mode == "split":
            local_exec = ThreadPoolExecutor(max_workers=local_workers)
            cloud_exec = ThreadPoolExecutor(max_workers=cloud_workers)
            created_executors = [local_exec, cloud_exec]
        else:
            shared_exec = ThreadPoolExecutor(max_workers=pool_workers)
            local_exec = cloud_exec = shared_exec
            created_executors = [shared_exec]
        clients = {
            "local": OM2MClient(args.mn_url, args.mn_id, args.mn_name, args.request_timeout, args.probe_timeout),
            "cloud": OM2MClient(args.in_url, args.in_id, args.in_name, args.request_timeout, args.probe_timeout),
        }
        clients["local"].executor = local_exec
        clients["cloud"].executor = cloud_exec
        for client in clients.values():
            client.setup()

    qos_control = args.mode in ("mapek-qos", "mapek-ml")
    if qos_control:
        controller = QoSController(
            args.rf_cpu_cores, args.mn_ram_mb,
            args.qos_normal_rtt_ms, args.qos_critical_rtt_ms,
            recovery_policy=args.recovery_policy,
            rule_cores=getattr(args, "rule_cpu_cores", None),
            rule_memory=getattr(args, "rule_ram_mb", None),
            enforce_overload_floor=getattr(args, "overload_floor", False),
        )
        if rf_decisions is None:
            rf_decisions = []
    else:
        controller = Controller(
            args.mode,
            use_window=not getattr(args, "no_window", False),
            use_hysteresis=not getattr(args, "no_hysteresis", False),
            use_dwell=not getattr(args, "no_dwell", False),
        )
    requests, samples = [], []
    arrivals = {"low": 0, "high": 0}
    start = loop.time()
    switch_penalty_s = getattr(args, "switch_penalty_ms", 0.0) / 1000.0
    switch_penalty_until = -1.0

    qos_monitor = QoSMonitor(window_seconds=5.0)
    qos_monitor.started_at = start

    async def serve(route, priority, trace):
        if switch_penalty_s > 0 and loop.time() < switch_penalty_until:
            trace["stage"] = "switch_penalty"
            await asyncio.sleep(switch_penalty_s)
        if route == "cloud":
            trace["stage"] = "cloud_delay"
            await asyncio.sleep(C.CLOUD_NET_DELAY)
        trace["stage"] = "capacity_queue"
        model = local if route == "local" else cloud
        if not await model.process():
            return "rejected"
        # 真實寫入放在 worker 之外，容量模型才不受主機快慢影響
        if clients:
            trace["stage"] = "http_pool"
            client = clients[route]
            if hasattr(client, "write_detail"):
                result = await client.write_detail(priority, "23.5", trace=trace)
                if not result["ok"]:
                    return "error"
            elif not await client.write(priority, "23.5"):
                return "error"
        return "ok"

    async def send(phase, priority):
        sent = loop.time()
        arrivals[priority] += 1
        route, level = controller.route(priority), controller.level
        trace = {}
        try:
            raw_status = await asyncio.wait_for(
                serve(route, priority, trace), args.request_timeout
            )
        except asyncio.TimeoutError:
            raw_status = "timeout"
        finished = loop.time()
        now_pc = perf_counter()
        elapsed = finished - sent
        status = deadline_status(raw_status, elapsed, args.request_timeout)
        rtt_ms = elapsed * 1000
        queue_ms, http_ms, http_status, detail_reason = _extract_http_trace(
            trace, raw_status, status, now_pc
        )

        requests.append([round(sent - start, 4), phase, priority, route, level,
                         status, round(rtt_ms, 2), raw_status,
                         queue_ms, http_ms, http_status, detail_reason])

        qos_monitor.record(finished, route, status, rtt_ms)

    async def monitor():
        nonlocal switch_penalty_until
        last_time = loop.time()
        last_cpu = process_cpu_seconds(args.mn_pid) if args.mn_pid else 0.0
        tick = 0
        next_progress = 10.0
        while loop.time() - start < total_duration():
            tick += 1
            await asyncio.sleep(max(0, start + tick * C.SAMPLE_INTERVAL - loop.time()))
            now = loop.time()
            span, last_time = now - last_time, now
            # 需求指標：所有進入閘道的請求，不受卸載與否影響
            capacity = C.LOCAL_WORKERS / C.SERVICE_TIME
            rho_total = (arrivals["low"] + arrivals["high"]) / span / capacity
            rho_high = arrivals["high"] / span / capacity
            arrivals.update(low=0, high=0)
            queued = local.queued
            local_util = round(local.take_utilization() * 100, 1)
            cloud_util = round(cloud.take_utilization() * 100, 1)
            real_cpu = ""
            real_ram_mb = ""
            real_ram_pct = ""
            if args.mn_pid:
                cpu = process_cpu_seconds(args.mn_pid)
                real_cpu = round((cpu - last_cpu) / span * 100, 1)
                last_cpu = cpu

                real_ram_mb = process_ram_mb(args.mn_pid)

                if args.mn_ram_mb:
                    real_ram_pct = round(
                        real_ram_mb / args.mn_ram_mb * 100, 2
                     )

            qos = qos_monitor.snapshot(now)
            timestamp = (
                time.time() if args.backend == "om2m" else ""
            )

            sample = {
                "t": round(now - start, 2), "level": controller.level, "timestamp": timestamp,
                "mn_real_cpu_pct": real_cpu, "mn_real_ram_mb": real_ram_mb, "local_rtt_ms": qos["rtt_ms"],
                "local_success_rate_pct": qos["success_rate_pct"], "local_throughput_rps": qos["throughput_rps"],
            }

            previous_level = controller.level

            if qos_control:
                # Use only a recent, completed MN probe for standby
                # recovery. Never substitute GET latency for CIN QoS.
                probe_ok = bool(
                    probes and probes[-1][3] == "ok"
                    and 0 <= now - start - probes[-1][1]
                    <= 2 * C.SAMPLE_INTERVAL
                )
                t_dec_start = perf_counter()
                result = await controller.decide(
                    sample, rho_total, rho_high, queued, probe_ok,
                    advisor=advisor, cloud_probe=clients["cloud"].probe,
                )
                decision_ms = round((perf_counter() - t_dec_start) * 1000, 3)
                decision_time = loop.time() - start
                level = controller.level
                rf_decisions.append([
                    sample["t"],
                    round(decision_time, 4),
                    previous_level,
                    advisor.symptom if advisor is not None else "",
                    advisor.score if advisor is not None else "",
                    result["status"],
                    result["reason"],
                    result.get("rf_prediction", ""),
                    result.get("inference_ms", ""),
                    level,
                    result["rule_class"],
                    result["trigger_reason"],
                    result["decision_source"],
                    result["window_samples"],
                    result["planned_level"],
                    result["cloud_probe_status"],
                    result["cloud_probe_ms"],
                    result["mn_probe_ok"],
                    decision_ms,
                ])
            else:
                level = controller.update(
                    now - start, rho_total, rho_high, queued
                )

            if switch_penalty_s > 0 and level != previous_level:
                switch_penalty_until = now + 1.0

            if shadow is not None:
                sample["level"] = level
                shadow.submit(sample)

            samples.append([
                round(now - start, 2),
                level,
                round(rho_total, 3),
                round(rho_high, 3),
                queued,
                local_util,
                cloud_util,
                real_cpu,
                timestamp,
                real_ram_mb,
                real_ram_pct,
                qos["completed"],
                qos["successful"],
                qos["rtt_ms"],
                qos["success_rate_pct"],
                qos["throughput_rps"],
            ])

            if args.progress and now - start >= next_progress:
                print(
                    f"進度：{now - start:.1f}/{total_duration():g} s"
                    f"｜已完成 {len(requests)} 筆｜Level {level}",
                    flush=True,
                )
                next_progress = (int((now - start) / 10) + 1) * 10

            if qos_control:
                # Do not count missed periods as consecutive observations
                # or run back-to-back polls after a slow inference/probe.
                elapsed_ticks = int(
                    (loop.time() - start) / C.SAMPLE_INTERVAL
                )
                if elapsed_ticks > tick:
                    controller.qos_window.clear()
                    tick = elapsed_ticks

    monitor_task = asyncio.create_task(monitor())

    probe_tasks = []
    if probes is not None:
        probe_tasks.append(
            asyncio.create_task(collect_probes(clients["local"], controller, start, probes,))
        )
    try:
        tasks = []
        for at, phase, priority in build_schedule(args.seed):
            await asyncio.sleep(max(0, start + at - loop.time()))
            tasks.append(asyncio.create_task(send(phase, priority)))
        await asyncio.gather(*tasks, monitor_task, *probe_tasks)
        if shadow is not None:
            await shadow.finish()
        if evidence is not None and clients:
            for role, client in clients.items():
                if hasattr(client, "snapshot_evidence"):
                    try:
                        evidence[role] = await loop.run_in_executor(
                            None, client.snapshot_evidence
                        )
                    except Exception as exc:
                        evidence[role] = {"error": str(exc)}
        return requests, samples
    finally:
        for executor in created_executors:
            executor.shutdown(wait=False)


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(rows)


def positive_seconds(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("Expected finite positive seconds")
    return number


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["baseline", "naive", "mapek", "mapek-qos", "mapek-ml"], required=True)
    parser.add_argument("--backend", choices=["sim", "om2m"], default="sim")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="results")
    parser.add_argument("--request-timeout", type=positive_seconds,
                        default=C.CLIENT_TIMEOUT,
                        help="End-to-end request deadline in seconds")
    parser.add_argument("--probe-timeout", type=positive_seconds,
                        default=C.CLIENT_TIMEOUT,
                        help="Independent GET probe deadline in seconds")
    parser.add_argument("--pool-mode", choices=("shared", "split"), default="shared",
                        help="Share one POST executor across MN/IN or split equally")
    parser.add_argument("--pool-workers", type=int, default=64,
                        help="Total POST executor workers across MN and IN")
    parser.add_argument("--progress", action="store_true",
                        help="Print experiment progress every 10 seconds")
    parser.add_argument("--mn-url", default="http://127.0.0.1:8282")
    parser.add_argument("--mn-id", default="mn-cse")
    parser.add_argument("--mn-name", default="mn-name")
    parser.add_argument("--in-url", default="http://127.0.0.1:8080")
    parser.add_argument("--in-id", default="in-cse")
    parser.add_argument("--in-name", default="in-name")
    parser.add_argument("--mn-pid", type=int, help="MN-CSE 的 Java PID（記錄真實 CPU）")
    parser.add_argument(
        "--mn-ram-mb",
        type=float,
        default=None,
        help="MN-CSE memory reference capacity in MiB"
    )
    parser.add_argument("--probe", action="store_true", help="Enable active MN-CSE probing",)
    parser.add_argument("--shadow-model", default=None)
    parser.add_argument("--shadow-cpu-cores", type=int)
    parser.add_argument("--shadow-score", type=float)
    parser.add_argument("--trust-model", action="store_true")
    parser.add_argument("--rf-model")
    parser.add_argument("--rf-cpu-cores", "--qos-cpu-cores",
                        dest="rf_cpu_cores", type=int)
    parser.add_argument("--rule-cpu-cores", type=int, default=None,
                        help="Optional CPU core quota used only by QoS rules (keeps RF features unchanged)")
    parser.add_argument("--rule-ram-mb", type=float, default=None,
                        help="Optional RAM MiB quota used only by QoS rules (keeps RF features unchanged)")
    parser.add_argument("--qos-normal-rtt-ms", type=float, default=C.QOS_NORMAL_RTT_MS)
    parser.add_argument("--qos-critical-rtt-ms", type=float, default=C.QOS_CRITICAL_RTT_MS)
    parser.add_argument("--no-window", action="store_true",
                        help="Ablation for mapek: disable multi-poll voting window")
    parser.add_argument("--no-hysteresis", action="store_true",
                        help="Ablation for mapek: disable hysteresis band")
    parser.add_argument("--no-dwell", action="store_true",
                        help="Ablation for mapek: disable minimum dwell before downgrade")
    parser.add_argument("--switch-penalty-ms", type=float, default=0.0,
                        help="Optional stabilization delay (ms) added for 1s after a level switch")
    parser.add_argument("--overload-floor", action="store_true",
                        help="In mapek-ml, prevent RF from choosing a level below the overload trigger")
    parser.add_argument("--tag", default=None,
                        help="Optional suffix added to the <backend>_seed<N> output folder")
    parser.add_argument("--subdir", default=None,
                        help=argparse.SUPPRESS)
    parser.add_argument(
        "--recovery-policy", choices=("original", "rule"), default="original",
        help="Keep Stage 8 decisions or require rule-approved recovery",
    )
    parser.add_argument("--rf-symptom", type=int, choices=[0, 1, 2])
    parser.add_argument("--rf-score", type=float)
    args = parser.parse_args()
    if args.pool_workers <= 0:
        parser.error("--pool-workers must be positive")
    if args.pool_mode == "split" and args.pool_workers < 2:
        parser.error("--pool-mode split requires at least 2 --pool-workers")
    if (args.recovery_policy == "rule"
            and args.mode not in ("mapek-qos", "mapek-ml")):
        parser.error("--recovery-policy rule requires mapek-qos or mapek-ml")
    if not math.isfinite(args.switch_penalty_ms) or args.switch_penalty_ms < 0:
        parser.error("--switch-penalty-ms must be finite and non-negative")
    if args.rule_cpu_cores is not None and args.rule_cpu_cores <= 0:
        parser.error("--rule-cpu-cores must be positive")
    if args.rule_ram_mb is not None and (not math.isfinite(args.rule_ram_mb) or args.rule_ram_mb <= 0):
        parser.error("--rule-ram-mb must be finite and positive")
    if (args.no_window or args.no_hysteresis or args.no_dwell) and args.mode != "mapek":
        parser.error("--no-window, --no-hysteresis, and --no-dwell require --mode mapek")
    if args.overload_floor and args.mode != "mapek-ml":
        parser.error("--overload-floor requires --mode mapek-ml")
    if args.mode in ("mapek-qos", "mapek-ml"):
        if args.backend != "om2m" or not args.probe:
            parser.error("QoS control requires OM2M and --probe")

        required = {
            "--mn-pid": args.mn_pid,
            "--mn-ram-mb": args.mn_ram_mb,
            "--qos-cpu-cores": args.rf_cpu_cores,
        }
        if args.mode == "mapek-ml":
            required.update({
                "--rf-model": args.rf_model,
                "--rf-symptom": args.rf_symptom,
                "--rf-score": args.rf_score,
            })
        missing = [
            name for name, value in required.items()
            if value is None or value == ""
        ]
        if missing:
            parser.error("QoS control requires: " + ", ".join(missing))

        if (
            args.mn_pid <= 0 or args.rf_cpu_cores <= 0
            or args.mn_ram_mb <= 0
            or not math.isfinite(args.mn_ram_mb)
            or not math.isfinite(args.qos_normal_rtt_ms)
            or not math.isfinite(args.qos_critical_rtt_ms)
            or not 0 < args.qos_normal_rtt_ms < args.qos_critical_rtt_ms
        ):
            parser.error("Invalid QoS control parameters")

        if args.request_timeout * 1000 <= args.qos_critical_rtt_ms:
            print(
                "Warning: request deadline is not above the critical RTT "
                "threshold; successful RTT cannot reach it.",
                file=sys.stderr,
            )
        if args.mode == "mapek-ml" and not math.isfinite(args.rf_score):
            parser.error("ML control requires a finite score")
        if args.shadow_model:
            parser.error("Disable shadow mode during QoS control")

    if args.mode != "mapek-ml" and (
        args.rf_model or args.rf_symptom is not None
        or args.rf_score is not None
    ):
        parser.error("RF model, symptom and score require --mode mapek-ml")

    if args.shadow_model:
        if args.backend != "om2m":
            parser.error("Shadow mode requires OM2M")
        if not args.mn_pid:
            parser.error("Shadow mode requires --mn-pid")
        if not args.mn_ram_mb or args.mn_ram_mb <= 0:
            parser.error("Shadow mode requires --mn-ram-mb")
        if not math.isfinite(args.mn_ram_mb):
            parser.error("Memory capacity must be finite")
        if not args.shadow_cpu_cores or args.shadow_cpu_cores <= 0:
            parser.error("Shadow mode requires CPU capacity")
        if (
            args.shadow_score is None
            or not math.isfinite(args.shadow_score)):
            parser.error("Shadow mode requires a finite score")
    if args.probe and args.backend != "om2m":
        parser.error("--probe requires --backend om2m")
    if args.mn_ram_mb is not None and args.mn_ram_mb <= 0:
        parser.error("--mn-ram-mb must be positive")

    if args.backend == "sim" and args.mn_pid:
        parser.error("--mn-pid requires --backend om2m")

    shadow = None
    if args.shadow_model:
        from core.author_rf import AuthorRF

        model = AuthorRF(
            args.shadow_model, trust_model=args.trust_model,
        )

        shadow = OnlineShadow(
            model, args.shadow_cpu_cores, args.mn_ram_mb, args.shadow_score,
        )

    advisor = None
    rf_decisions = []

    if args.mode == "mapek-ml":
        from core.author_rf import AuthorRF

        model = AuthorRF(
            args.rf_model,
            trust_model=args.trust_model,
        )

        advisor = RFAdvisor(
            model,
            args.rf_cpu_cores,
            args.mn_ram_mb,
            args.rf_symptom,
            args.rf_score,
        )

    loop = VirtualClockLoop() if args.backend == "sim" else asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    probes = [] if args.probe else None
    evidence = {} if args.backend == "om2m" else None
    try:
        requests, samples = loop.run_until_complete(
            run(args, probes, shadow, advisor, rf_decisions, evidence=evidence)
        )
    finally:
        loop.close()

    subdir = args.subdir or run_subdir_name(
        args.backend,
        args.seed,
        no_window=args.no_window,
        no_hysteresis=args.no_hysteresis,
        no_dwell=args.no_dwell,
        switch_penalty_ms=args.switch_penalty_ms,
        overload_floor=args.overload_floor,
        tag=args.tag,
    )
    folder = Path(args.out) / subdir / args.mode
    folder.mkdir(parents=True, exist_ok=True)
    local_pool_workers, cloud_pool_workers = _pool_allocation(
        args.pool_mode, args.pool_workers
    )
    metadata = {
        "mode": args.mode, "backend": args.backend, "seed": args.seed,
        "request_timeout_s": args.request_timeout,
        "deadline_metric": "client_elapsed_unrounded",
        "recovery_policy": args.recovery_policy,
        "probe_timeout_s": args.probe_timeout,
        "pool_mode": args.pool_mode,
        "pool_workers": args.pool_workers,
        "mni": C.MNI if args.backend == "om2m" else None,
        "local_pool_workers": local_pool_workers if args.backend == "om2m" else None,
        "cloud_pool_workers": cloud_pool_workers if args.backend == "om2m" else None,
        "qos_normal_rtt_ms": args.qos_normal_rtt_ms,
        "qos_critical_rtt_ms": args.qos_critical_rtt_ms,
        "rule_cpu_cores": args.rule_cpu_cores,
        "rule_ram_mb": args.rule_ram_mb,
        "switch_penalty_ms": args.switch_penalty_ms,
        "overload_floor": args.overload_floor if args.mode == "mapek-ml" else None,
        "use_window": not args.no_window,
        "use_hysteresis": not args.no_hysteresis,
        "use_dwell": not args.no_dwell,
        "sample_interval_s": C.SAMPLE_INTERVAL,
        "rf_cpu_cores": args.rf_cpu_cores,
        "mn_ram_mb": args.mn_ram_mb,
        "rf_symptom": args.rf_symptom, "rf_score": args.rf_score,
    }
    (folder / "run_config.json").write_text(
        json.dumps(metadata, indent=2) + "\n", encoding="utf-8"
    )
    write_csv(folder / "requests.csv",
              ["t", "phase", "priority", "route", "level", "status", "rtt_ms",
               "raw_status", "queue_ms", "http_ms", "http_status",
               "detail_reason"],
              sorted(requests))
    write_csv(folder / "samples.csv",
              ["t", "level", "rho_total", "rho_high", "local_queue",
               "local_cpu_pct", "cloud_cpu_pct", "mn_real_cpu_pct",
               "timestamp", "mn_real_ram_mb", "mn_real_ram_pct",
               "local_completed", "local_successful", "local_rtt_ms",
               "local_success_rate_pct", "local_throughput_rps"], samples)
    if probes is not None:
        write_csv(
            folder / "probes.csv",
            [ "t_start", "t_end", "level", "status", "http_status", "elapsed_ms",],
            probes,)
    if shadow is not None:
        write_csv(
            folder / "shadow.csv",
            SHADOW_FIELDS,
            [
                [row.get(field, "") for field in SHADOW_FIELDS]
                for row in shadow.rows
            ],
        )
    if args.mode in ("mapek-qos", "mapek-ml"):
        filename = (
            "rf_decisions.csv" if advisor is not None
            else "control_decisions.csv"
        )
        write_csv(
            folder / filename,
            ["t", "decision_time", "previous_level", "symptom_encoded",
             "performance_score", "status", "reason", "rf_prediction",
             "inference_ms", "level", "rule_class", "trigger_reason",
             "decision_source", "window_samples", "planned_level",
             "cloud_probe_status", "cloud_probe_ms", "mn_probe_ok",
             "decision_ms"],
            rf_decisions,
        )
    if evidence:
        ev_payload = {
            "mode": args.mode,
            "seed": args.seed,
            "http_201_counts": {
                "local": sum(1 for r in requests if r[3] == "local" and r[10] == 201),
                "cloud": sum(1 for r in requests if r[3] == "cloud" and r[10] == 201),
            },
            "cse_snapshots": evidence,
        }
        (folder / "om2m_evidence.json").write_text(
            json.dumps(ev_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
    print(f"完成：{len(requests)} 筆請求 → {folder}")


if __name__ == "__main__":
    main()
