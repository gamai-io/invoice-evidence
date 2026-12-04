"""The QR helper must never pretend it produced a code.

Neither encoder is a dependency, so every test either skips with a reason or
checks that the failure is reported as a failure.
"""
import os
import tempfile
import unittest

import qr


class QrCodes(unittest.TestCase):
    def test_availability_is_reported_honestly(self):
        info = qr.info()
        self.assertIn("available", info)
        if info["available"]:
            self.assertIn(info["encoder"], ("segno", "qrcode"))
        else:
            self.assertIsNone(info["encoder"])

    def test_svg_is_a_document_or_an_explicit_none(self):
        out = qr.svg("https://example.test/verify?id=abcdefghijklmnop")
        if not qr.available():
            self.assertIsNone(out)
            return
        self.assertIsNotNone(out)
        self.assertIn("<svg", out)

    def test_png_reports_false_without_an_encoder(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "code.png")
            wrote = qr.png("https://example.test/verify?id=abcdefghijklmnop", path)
            if not qr.available():
                self.assertFalse(wrote)
                self.assertFalse(os.path.exists(path))
                return
            self.assertTrue(wrote)
            self.assertTrue(os.path.exists(path))
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(8), b"\x89PNG\r\n\x1a\n")

    def test_url_shape(self):
        self.assertEqual(qr.verify_url("https://gamai.io/", "abc"),
                         "https://gamai.io/verify?id=abc")
        self.assertEqual(qr.verify_url("https://gamai.io", "abc"),
                         "https://gamai.io/verify?id=abc")

    def test_encoding_a_verify_link_is_accepted(self):
        url = qr.verify_url("https://gamai.io", "t" * 16)
        out = qr.svg(url)
        if qr.available():
            self.assertIsNotNone(out)


if __name__ == "__main__":
    unittest.main()
