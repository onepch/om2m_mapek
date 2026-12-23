"""執行一次實驗。預設是純模擬（虛擬時間，結果與主機性能無關）。"""
import argparse
import asyncio
import csv
import os
from pathlib import Path

import config as C
from backends import CapacityModel, OM2MClient
from controller import Controller
from workload import build_schedule, total_duration
import time
from monitor import QoSMonitor, process_ram_mb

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

async def run(args, probes=None):
    loop = asyncio.get_running_loop()
    local = CapacityModel(C.LOCAL_WORKERS, C.SERVICE_TIME, C.QUEUE_LIMIT)
    cloud = CapacityModel(C.CLOUD_WORKERS, C.SERVICE_TIME, C.QUEUE_LIMIT)
    clients = {}
    if args.backend == "om2m":
        clients = {
            "local": OM2MClient(args.mn_url, args.mn_id, args.mn_name, C.CLIENT_TIMEOUT),
            "cloud": OM2MClient(args.in_url, args.in_id, args.in_name, C.CLIENT_TIMEOUT),
        }
        for client in clients.values():
            client.setup()

    controller = Controller(args.mode)
    requests, samples = [], []
    arrivals = {"low": 0, "high": 0}
    start = loop.time()

    qos_monitor = QoSMonitor(window_seconds=5.0)
    qos_monitor.started_at = start

    async def serve(route, priority):
        if route == "cloud":
            await asyncio.sleep(C.CLOUD_NET_DELAY)
        model = local if route == "local" else cloud
        if not await model.process():
            return "rejected"
        # 真實寫入放在 worker 之外，容量模型才不受主機快慢影響
        if clients and not await clients[route].write(priority, "23.5"):
            return "error"
        return "ok"

    async def send(phase, priority):
        sent = loop.time()
        arrivals[priority] += 1
        route, level = controller.route(priority), controller.level
        try:
            status = await asyncio.wait_for(serve(route, priority), C.CLIENT_TIMEOUT)
        except asyncio.TimeoutError:
            status = "timeout"
        finished = loop.time()
        rtt_ms = (finished - sent) * 1000

        requests.append([round(sent - start, 4), phase, priority, route, level,
                         status,  round(rtt_ms, 2)])

        qos_monitor.record(finished, route, status, rtt_ms)

    async def monitor():
        last_time = loop.time()
        last_cpu = process_cpu_seconds(args.mn_pid) if args.mn_pid else 0.0
        tick = 0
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
            level = controller.update(now - start, rho_total, rho_high, queued)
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
            samples.append([
                round(now - start, 2),
                level,
                round(rho_total, 3),
                round(rho_high, 3),
                queued,
                round(local.take_utilization() * 100, 1),
                round(cloud.take_utilization() * 100, 1),
                real_cpu,
                time.time() if args.backend == "om2m" else "",
                real_ram_mb,
                real_ram_pct,
                qos["completed"],
                qos["successful"],
                qos["rtt_ms"],
                qos["success_rate_pct"],
                qos["throughput_rps"]
            ])

    monitor_task = asyncio.create_task(monitor())
    probe_tasks = []
    if probes is not None:
        probe_tasks.append(
            asyncio.create_task(collect_probes(clients["local"], controller, start, probes,))
        )
    tasks = []
    for at, phase, priority in build_schedule(args.seed):
        await asyncio.sleep(max(0, start + at - loop.time()))
        tasks.append(asyncio.create_task(send(phase, priority)))
    await asyncio.gather(*tasks, monitor_task, *probe_tasks)
    return requests, samples


def write_csv(path, header, rows):
    with open(path, "w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["baseline", "naive", "mapek"], required=True)
    parser.add_argument("--backend", choices=["sim", "om2m"], default="sim")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", default="results")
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
    args = parser.parse_args()
    if args.probe and args.backend != "om2m":
        parser.error("--probe requires --backend om2m")
    if args.mn_ram_mb is not None and args.mn_ram_mb <= 0:
        parser.error("--mn-ram-mb must be positive")

    if args.backend == "sim" and args.mn_pid:
        parser.error("--mn-pid requires --backend om2m")

    loop = VirtualClockLoop() if args.backend == "sim" else asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    probes = [] if args.probe else None
    try:
        requests, samples = loop.run_until_complete(run(args, probes))
    finally:
        loop.close()

    folder = Path(args.out) / f"{args.backend}_seed{args.seed}" / args.mode
    folder.mkdir(parents=True, exist_ok=True)
    write_csv(folder / "requests.csv",
              ["t", "phase", "priority", "route", "level", "status", "rtt_ms"],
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
    print(f"完成：{len(requests)} 筆請求 → {folder}")


if __name__ == "__main__":
    main()
