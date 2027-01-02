import asyncio
import threading
import unittest
from unittest.mock import patch

from core.backends import OM2MClient


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = OM2MClient(
            "http://127.0.0.1:8282",
            "mn-cse",
            "mn-name",
            1.5,
        )

    @patch("core.backends.urllib.request.urlopen")
    async def test_successful_probe(self, urlopen):
        response = urlopen.return_value.__enter__.return_value
        response.status = 200
        response.read.return_value = b"response"

        result = await self.client.probe()

        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["http_status"], 200)
        self.assertGreaterEqual(result["elapsed_ms"], 0)

        request = urlopen.call_args.args[0]

        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, self.client.root)

    @patch("core.backends.urllib.request.urlopen")
    async def test_separate_probe_timeout(self, urlopen):
        self.client.probe_timeout = 0.3
        urlopen.return_value.__enter__.return_value.status = 200
        result = await self.client.probe()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 0.3)
        self.assertEqual(self.client.timeout, 1.5)

    async def test_probe_deadline_does_not_submit_overlapping_get(self):
        self.client.probe_timeout = 0.02
        release = threading.Event()

        def slow_probe():
            release.wait(1)
            return {"status": "ok", "http_status": 200, "elapsed_ms": 1}

        with patch.object(self.client, "_probe", side_effect=slow_probe) as probe:
            try:
                first = await self.client.probe()
                second = await self.client.probe()
                self.assertEqual(first["status"], "timeout")
                self.assertEqual(second["status"], "busy")
                probe.assert_called_once()
            finally:
                release.set()
                await asyncio.shield(self.client._probe_future)

    @patch("core.backends.urllib.request.urlopen")
    async def test_probe_timeout(self, urlopen):
        urlopen.side_effect = TimeoutError()

        result = await self.client.probe()

        self.assertEqual(result["status"], "timeout")
        self.assertIsNone(result["http_status"])
        self.assertGreaterEqual(result["elapsed_ms"], 0)


if __name__ == "__main__":
    unittest.main()
