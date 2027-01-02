import unittest
from unittest.mock import Mock

from core.backends import OM2MClient


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.client = OM2MClient("http://mn", "mn-cse", "mn-name", 5)
        self.client._post = Mock(return_value=201)
        self.client._get_xml = Mock(return_value=(
            200, '<cnt xmlns="urn:test"><mni>10000</mni></cnt>'
        ))

    def test_read_back_both_limits(self):
        self.client.setup()
        self.assertEqual(self.client._get_xml.call_count, 2)
        for call in self.client._post.call_args_list[1:]:
            self.assertIn("<mni>10000</mni>", call.args[2])

    def test_existing_container_mismatch(self):
        self.client._post.return_value = 409
        self.client._get_xml.return_value = (200, "<cnt><mni>1000</mni></cnt>")
        with self.assertRaisesRegex(RuntimeError, "expected mni=10000,"):
            self.client.setup()

    def test_failed_read(self):
        self.client._get_xml.return_value = (503, "")
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            self.client.setup()
