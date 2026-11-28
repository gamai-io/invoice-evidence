"""A wrong model name must fail in seconds with the served list, not hang for minutes.

The first run of the service against a local Ollama that had `qwen2.5vl:3b` (the default asked for
`7b`) ended as a 502 after ~140 s. That is a configuration error presented as an outage, which is
worse than an error: it looks like the product is broken.
"""
from __future__ import annotations

import unittest
from unittest import mock

import meta_adapter


class FakeResponse:
    def __init__(self, payload, status: int = 200):
        self._payload = payload
        self.status_code = status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise meta_adapter.httpx.HTTPStatusError("boom", request=None, response=None)

    def json(self):
        return self._payload


class Preflight(unittest.TestCase):
    def setUp(self):
        self._saved = (meta_adapter.available, meta_adapter.LOCAL_VISION_MODEL)
        meta_adapter.available = lambda: False
        meta_adapter.LOCAL_VISION_MODEL = "qwen2.5vl:7b"

    def tearDown(self):
        meta_adapter.available, meta_adapter.LOCAL_VISION_MODEL = self._saved

    def test_a_served_model_passes(self):
        with mock.patch.object(meta_adapter.httpx, "get",
                               return_value=FakeResponse({"data": [{"id": "qwen2.5vl:7b"}]})):
            out = meta_adapter.preflight()
        self.assertTrue(out["ok"])
        self.assertIn("qwen2.5vl:7b", out["served"])

    def test_a_missing_model_names_what_is_served(self):
        with mock.patch.object(meta_adapter.httpx, "get",
                               return_value=FakeResponse({"data": [{"id": "qwen2.5vl:3b"}]})):
            with self.assertRaises(meta_adapter.VisionUnavailable) as ctx:
                meta_adapter.preflight()
        self.assertIn("qwen2.5vl:3b", str(ctx.exception))
        self.assertIn("LOCAL_VISION_MODEL", str(ctx.exception))

    def test_an_unreachable_endpoint_is_a_configuration_error(self):
        with mock.patch.object(meta_adapter.httpx, "get", side_effect=OSError("refused")):
            with self.assertRaises(meta_adapter.VisionUnavailable) as ctx:
                meta_adapter.preflight()
        self.assertIn("not answering", str(ctx.exception))

    def test_vision_does_not_call_the_model_when_preflight_fails(self):
        called = {"post": 0}
        with mock.patch.object(meta_adapter.httpx, "get",
                               return_value=FakeResponse({"data": [{"id": "other"}]})), \
             mock.patch.object(meta_adapter.httpx, "post",
                               side_effect=lambda *a, **k: called.__setitem__("post", called["post"] + 1)):
            with self.assertRaises(meta_adapter.VisionUnavailable):
                meta_adapter.vision(b"img", "prompt")
        self.assertEqual(called["post"], 0)


if __name__ == "__main__":
    unittest.main()
