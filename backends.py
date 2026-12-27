"""CSE 容量模型，以及（選用的）真實 OM2M HTTP 呼叫。"""
import asyncio
import base64
import urllib.error
import urllib.request
from time import perf_counter
from concurrent.futures import ThreadPoolExecutor
from xml.sax.saxutils import escape

NS = 'xmlns:m2m="http://www.onem2m.org/xml/protocols"'


class CapacityModel:
    """固定 worker 數 + 有限佇列。過載時排隊變長、最後被拒絕。"""

    def __init__(self, workers, service_time, queue_limit):
        self.workers = workers
        self.service_time = service_time
        self.queue_limit = queue_limit
        self.slots = asyncio.Semaphore(workers)
        self.busy = 0
        self.queued = 0
        self._area = 0.0  # busy 對時間的積分
        self._last = self._mark = asyncio.get_running_loop().time()

    def _set_busy(self, delta):
        now = asyncio.get_running_loop().time()
        self._area += self.busy * (now - self._last)
        self._last = now
        self.busy += delta

    def take_utilization(self):
        """回傳上次呼叫到現在的平均使用率 0~1（即「模擬 CPU」）。"""
        self._set_busy(0)
        span = self._last - self._mark
        util = self._area / (span * self.workers) if span > 0 else 0.0
        self._area, self._mark = 0.0, self._last
        return util

    async def process(self):
        """佔用一個 worker 做完服務時間；佇列滿回傳 False。"""
        if self.busy >= self.workers and self.queued >= self.queue_limit:
            return False
        self.queued += 1
        try:
            await self.slots.acquire()
        finally:
            self.queued -= 1
        self._set_busy(+1)
        try:
            await asyncio.sleep(self.service_time)
        finally:
            self._set_busy(-1)
            self.slots.release()
        return True


class OM2MClient:
    """對一個 CSE 建立資源並寫入 contentInstance（僅用標準函式庫）。"""

    pool = ThreadPoolExecutor(max_workers=64)  # 固定大小，不隨 CPU 核心數改變

    def __init__(self, base_url, cse_id, cse_name, timeout, probe_timeout=None,
                 executor=None):
        self.root = f"{base_url}/~/{cse_id}/{cse_name}"
        self.timeout = timeout
        self.probe_timeout = timeout if probe_timeout is None else probe_timeout
        self.executor = self.pool if executor is None else executor
        self._probe_future = None

    def _post_detail(self, url, ty, body, trace=None):
        started = perf_counter()
        if trace is not None:
            trace["started_at"] = started
            trace["queue_ms"] = (started - trace["submitted_at"]) * 1000

        auth = "admin:admin"
        request = urllib.request.Request(url, data=body.encode(), method="POST", headers={
            "X-M2M-Origin": auth,
            "Authorization": "Basic " + base64.b64encode(auth.encode()).decode(),
            "Content-Type": f"application/xml;ty={ty}",
            "Accept": "application/xml",
        })
        http_status = 0
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                http_status = response.status
                reason = "ok" if http_status == 201 else f"http_{http_status}"
        except urllib.error.HTTPError as error:
            http_status = error.code
            reason = f"http_{error.code}"
        except TimeoutError:
            reason = "socket_timeout"
        except urllib.error.URLError as error:
            reason = (
                "socket_timeout"
                if isinstance(error.reason, TimeoutError)
                else "url_error"
            )
        except OSError:
            reason = "os_error"

        http_ms = (perf_counter() - started) * 1000
        if trace is not None:
            trace["http_ms"] = http_ms
            trace["http_status"] = http_status
            trace["reason"] = reason
        return {
            "ok": http_status == 201,
            "http_status": http_status,
            "queue_ms": trace["queue_ms"] if trace is not None else 0.0,
            "http_ms": http_ms,
            "reason": reason,
        }

    def _post(self, url, ty, body):
        return self._post_detail(url, ty, body)["http_status"]

    def setup(self):
        """建立 AE 與兩個 container；409 代表已存在。"""
        steps = [
            (self.root, 2, f'<m2m:ae {NS} rn="LOADTEST"><api>app.loadtest</api>'
                           '<rr>false</rr></m2m:ae>'),
        ]
        for name in ("low", "high"):
            steps.append((f"{self.root}/LOADTEST", 3,
                          f'<m2m:cnt {NS} rn="{name}"><mni>1000</mni></m2m:cnt>'))
        for url, ty, body in steps:
            status = self._post(url, ty, body)
            if status not in (201, 409):
                raise RuntimeError(f"建立資源失敗 HTTP {status}: {url}")

    async def write_detail(self, priority, value, trace=None):
        body = (f"<m2m:cin {NS}><cnf>text/plain:0</cnf>"
                f"<con>{escape(value)}</con></m2m:cin>")
        url = f"{self.root}/LOADTEST/{priority}"
        if trace is None:
            trace = {}
        trace["submitted_at"] = perf_counter()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self.executor, self._post_detail, url, 4, body, trace
        )

    async def write(self, priority, value):
        result = await self.write_detail(priority, value)
        return result["ok"]

    def _probe(self):
        """Measure the response time of a CSE GET request."""
        auth = "admin:admin"

        request = urllib.request.Request(
            self.root,
            method="GET",
            headers={
                "X-M2M-Origin": auth,
                "Authorization": (
                    "Basic "
                    + base64.b64encode(auth.encode()).decode()
                ),
                "Accept": "application/xml",
            },
        )

        start = perf_counter()
        http_status = None

        try:
            with urllib.request.urlopen(
                request, timeout=self.probe_timeout
            ) as response:
                response.read()
                http_status = response.status
                status = "ok" if http_status == 200 else "error"

        except urllib.error.HTTPError as error:
            http_status = error.code
            status = "http_error"

        except TimeoutError:
            status = "timeout"

        except urllib.error.URLError as error:
            status = (
                "timeout"
                if isinstance(error.reason, TimeoutError)
                else "connection_error"
            )

        except OSError:
            status = "connection_error"

        return {
            "status": status,
            "http_status": http_status,
            "elapsed_ms": (perf_counter() - start) * 1000,
        }

    async def probe(self):
        """Probe the CSE independently of workload requests."""
        loop = asyncio.get_running_loop()
        if self._probe_future is not None and not self._probe_future.done():
            # A timed-out socket operation may still be running. Do not
            # submit another GET until it actually finishes.
            return {
                "status": "busy", "http_status": None, "elapsed_ms": 0.0,
            }

        self._probe_future = loop.run_in_executor(None, self._probe)
        start = perf_counter()
        try:
            return await asyncio.wait_for(
                asyncio.shield(self._probe_future), self.probe_timeout
            )
        except asyncio.TimeoutError:
            return {
                "status": "timeout",
                "http_status": None,
                "elapsed_ms": (perf_counter() - start) * 1000,
            }
