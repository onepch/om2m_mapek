"""執行一次實驗。預設是純模擬（虛擬時間，結果與主機性能無關）。"""
import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter

from core import config as C
from core.backends import CapacityModel, OM2MClient
from core.controller import Controller
from core.experiment_options import (
    parse_args,
    pool_allocation as _pool_allocation,
    positive_seconds,
    run_subdir_name,
)
from core.monitor import QoSMonitor, process_cpu_seconds, process_ram_mb
from core.qos_controller import QoSController
from core.rf_advisor import RFAdvisor
from core.workload import build_schedule, total_duration
from reporting.results import save_results, write_csv
from shadow.online_shadow import OnlineShadow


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


def main(argv=None):
    args = parse_args(argv)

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

    folder = save_results(
        args, requests, samples, probes, shadow, advisor, rf_decisions, evidence
    )
    print(f"完成：{len(requests)} 筆請求 → {folder}")


if __name__ == "__main__":
    main()
