"""Mail intake is tested with a fake mailbox: no network, no real inbox, no sending."""
import email
import hashlib
import json
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path

import mail_intake


def build(frm="supplier@example.com", subject="Faktura", parts=(("faktura.pdf", "application/pdf", b"%PDF-1.4 x"),)):
    msg = EmailMessage()
    msg["From"] = frm
    msg["Subject"] = subject
    msg.set_content("Tijelo poruke sa linkom https://example.com/ne-otvaraj")
    for name, ctype, payload in parts:
        maintype, subtype = ctype.split("/", 1)
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=name)
    return msg.as_bytes()


class FakeImap:
    def __init__(self, messages, fail_fetch=()):
        self.messages = messages
        self.fail_fetch = set(fail_fetch)
        self.logged_out = False
        self.selected_readonly = None

    def select(self, folder, readonly=False):
        self.selected_readonly = readonly
        return "OK", [b"1"]

    def uid(self, command, *args):
        if command == "search":
            return "OK", [b" ".join(k.encode() for k in self.messages.keys())]
        if command == "fetch":
            uid = args[0]
            key = uid.decode() if isinstance(uid, bytes) else str(uid)
            if key in self.fail_fetch:
                return "NO", [None]
            return "OK", [(b"1 (BODY[] {%d}" % len(self.messages[key]), self.messages[key])]
        return "NO", [None]

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]


class Poll(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.settings = mail_intake.Settings(host="imap.invalid", user="u", password="p",
                                             out_dir=base / "in", state_path=base / "in" / "state.json")

    def tearDown(self):
        self._tmp.cleanup()

    def run_poll(self, fake, settings=None):
        return mail_intake.poll(settings or self.settings, connection=lambda: fake)

    def test_pdf_attachment_is_saved_with_sha(self):
        fake = FakeImap({"1": build()})
        result = self.run_poll(fake)
        self.assertEqual(len(result["written"]), 1)
        item = result["written"][0]
        payload = Path(item["path"]).read_bytes()
        self.assertEqual(hashlib.sha256(payload).hexdigest(), item["sha256"])
        self.assertTrue(item["path"].endswith(".pdf"))
        self.assertTrue(fake.selected_readonly, "the folder must be opened read-only")
        self.assertTrue(fake.logged_out)

    def test_body_is_ignored(self):
        fake = FakeImap({"1": build()})
        result = self.run_poll(fake)
        self.assertEqual(len(result["written"]), 1)
        self.assertNotIn("ne-otvaraj", Path(result["written"][0]["path"]).read_text(errors="ignore"))

    def test_disallowed_type_is_skipped(self):
        fake = FakeImap({"1": build(parts=(("zlonamjerno.exe", "application/octet-stream", b"MZ"),))})
        result = self.run_poll(fake)
        self.assertEqual(result["written"], [])
        self.assertEqual(result["messages"], 1)

    def test_oversized_attachment_is_skipped(self):
        big = b"%PDF-" + b"0" * (mail_intake.MAX_ATTACHMENT + 10)
        fake = FakeImap({"1": build(parts=(("veliki.pdf", "application/pdf", big),))})
        result = self.run_poll(fake)
        self.assertEqual(result["written"], [])
        self.assertTrue(any("too large" in s["reason"] for s in result["skipped"]))

    def test_allowlist_blocks_other_senders(self):
        settings = mail_intake.Settings(host="h", user="u", password="p",
                                        allow_from=("dobavljac.ba",),
                                        out_dir=self.settings.out_dir, state_path=self.settings.state_path)
        result = self.run_poll(FakeImap({"1": build(frm="someone@elsewhere.com")}), settings)
        self.assertEqual(result["written"], [])
        self.assertTrue(any("not allowed" in s["reason"] for s in result["skipped"]))

    def test_seen_state_prevents_double_processing(self):
        fake = FakeImap({"1": build()})
        self.run_poll(fake)
        second = self.run_poll(FakeImap({"1": build()}))
        self.assertEqual(second["written"], [])
        self.assertEqual(second["messages"], 0)

    def test_fetch_failure_is_reported_not_fatal(self):
        fake = FakeImap({"1": build()}, fail_fetch={"1"})
        result = self.run_poll(fake)
        self.assertEqual(result["written"], [])
        self.assertTrue(any("fetch failed" in s["reason"] for s in result["skipped"]))

    def test_unsafe_filename_is_sanitised(self):
        fake = FakeImap({"1": build(parts=(("../../etc/passwd.pdf", "application/pdf", b"%PDF-x"),))})
        result = self.run_poll(fake)
        self.assertEqual(len(result["written"]), 1)
        self.assertNotIn("..", result["written"][0]["path"])

    def test_same_bytes_twice_share_one_file(self):
        fake = FakeImap({"1": build(), "2": build()})
        result = self.run_poll(fake)
        self.assertEqual(len(result["written"]), 2)
        self.assertEqual(result["written"][0]["path"], result["written"][1]["path"])

    def test_png_is_accepted(self):
        fake = FakeImap({"1": build(parts=(("sken.png", "image/png", b"\x89PNG\r\n\x1a\nx"),))})
        result = self.run_poll(fake)
        self.assertTrue(result["written"][0]["path"].endswith(".png"))

    def test_state_file_lists_seen_uids(self):
        self.run_poll(FakeImap({"7": build()}))
        state = json.loads(self.settings.state_path.read_text())
        self.assertEqual(state["seen"], ["7"])


if __name__ == "__main__":
    unittest.main()
