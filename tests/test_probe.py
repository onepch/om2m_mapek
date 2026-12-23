import unittest
from unittest.mock import patch

from backends import OM2MClient


class ProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.client = OM2MClient(
            "http://127.0.0.1:8282",
            "mn-cse",
            "mn-name",
            1.5,
        )

    @patch("backends.urllib.request.urlopen")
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

    @patch("backends.urllib.request.urlopen")
    async def test_probe_timeout(self, urlopen):
        urlopen.side_effect = TimeoutError()

        result = await self.client.probe()

        self.assertEqual(result["status"], "timeout")
        self.assertIsNone(result["http_status"])
        self.assertGreaterEqual(result["elapsed_ms"], 0)


if __name__ == "__main__":
    unittest.main()
