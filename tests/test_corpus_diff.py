"""The comparison layer: a change is a diff of two stable snapshots, not an opinion.

Every case builds two in-memory records (the shape `measure_real.py --json-out` writes) and asserts what the
diff says. The last group checks the snapshot itself: two passes over the same files must hash the same once
`generated` is removed, or a diff would report noise as a change.
"""
from __future__ import annotations

import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import corpus_diff  # noqa: E402
import measure_real  # noqa: E402


def file_entry(name: str, verdict: str = "verified", net=100.0, vat=17.0, total=117.0, rate=0.17,
               problems=(), sha256: str = "0" * 64, source: str = "pdf-columns") -> dict:
    return {
        "name": name,
        "sha256": sha256,
        "verdict": verdict,
        "source": source,
        "problems_sorted": list(problems),
        "net": net,
        "vat": vat,
        "total": total,
        "rate": rate,
    }


def record(*entries: dict, corpus: str = "/tmp/corpus") -> dict:
    files = list(entries)
    return {
        "generated": "2026-12-04T12:00:00Z",
        "corpus": corpus,
        "files": files,
        "totals": {
            "verified": sum(1 for f in files if f["verdict"] == "verified"),
            "unverified": sum(1 for f in files if f["verdict"] == "unverified"),
            "errors": sum(1 for f in files if f["verdict"] == "error"),
            "no_totals": sum(1 for f in files
                             if f["verdict"] != "error"
                             and all(f[k] is None for k in ("net", "vat", "total"))),
        },
    }


class DiffClassification(unittest.TestCase):
    def test_new_verification_is_detected(self) -> None:
        result = corpus_diff.diff(
            record(file_entry("a.pdf", verdict="unverified", problems=("total 1 != 2",))),
            record(file_entry("a.pdf")),
        )
        self.assertEqual([item["name"] for item in result["new_verified"]], ["a.pdf"])
        self.assertEqual(result["false_verifications"], [])

    def test_lost_verification_is_detected(self) -> None:
        result = corpus_diff.diff(
            record(file_entry("a.pdf")),
            record(file_entry("a.pdf", verdict="unverified", problems=("vat mismatch",))),
        )
        self.assertEqual(result["lost_verified"], [{"name": "a.pdf", "after": "unverified"}])

    def test_problem_change_is_detected(self) -> None:
        result = corpus_diff.diff(
            record(file_entry("a.pdf", verdict="unverified", problems=("old", "same"))),
            record(file_entry("a.pdf", verdict="unverified", problems=("same", "new"))),
        )
        self.assertEqual(len(result["problem_changed"]), 1)
        item = result["problem_changed"][0]
        self.assertEqual(item["removed"], ["old"])
        self.assertEqual(item["added"], ["new"])

    def test_amount_change_is_detected(self) -> None:
        result = corpus_diff.diff(
            record(file_entry("a.pdf", net=100.0, vat=17.0, total=117.0)),
            record(file_entry("a.pdf", net=200.0, vat=34.0, total=234.0)),
        )
        self.assertEqual(len(result["amount_changed"]), 1)
        item = result["amount_changed"][0]
        self.assertEqual(item["before"]["total"], 117.0)
        self.assertEqual(item["after"]["total"], 234.0)

    def test_rate_only_change_is_an_amount_change(self) -> None:
        result = corpus_diff.diff(
            record(file_entry("a.pdf", net=100.0, vat=17.0, total=117.0, rate=0.17)),
            record(file_entry("a.pdf", net=100.0, vat=17.0, total=117.0, rate=0.19)),
        )
        self.assertEqual(len(result["amount_changed"]), 1)

    def test_new_file_is_detected(self) -> None:
        result = corpus_diff.diff(record(), record(file_entry("new.pdf")))
        self.assertEqual(result["new_files"], ["new.pdf"])

    def test_missing_file_is_detected(self) -> None:
        result = corpus_diff.diff(record(file_entry("gone.pdf")), record())
        self.assertEqual(result["missing_files"], ["gone.pdf"])

    def test_empty_inputs_are_zero_differences(self) -> None:
        result = corpus_diff.diff(record(), record())
        self.assertEqual(sum(len(result[key]) for key in result), 0)

    def test_identical_records_are_zero_differences(self) -> None:
        same = record(file_entry("a.pdf"), file_entry("b.pdf", verdict="unverified"))
        self.assertEqual(sum(len(value) for value in corpus_diff.diff(same, same).values()), 0)

    def test_output_names_are_sorted(self) -> None:
        result = corpus_diff.diff(record(), record(file_entry("c.pdf"), file_entry("a.pdf"), file_entry("b.pdf")))
        self.assertEqual(result["new_files"], ["a.pdf", "b.pdf", "c.pdf"])


class FalseVerifications(unittest.TestCase):
    def test_new_verification_that_does_not_add_up_exits_1(self) -> None:
        before = file_entry("bad.pdf", verdict="unverified")
        after = file_entry("bad.pdf", net=100.0, vat=17.0, total=999.0)
        self.assertTrue(corpus_diff.arithmetic_problems(after))
        with tempfile.TemporaryDirectory() as tmp:
            b = pathlib.Path(tmp) / "before.json"
            a = pathlib.Path(tmp) / "after.json"
            b.write_text(json.dumps(record(before)), encoding="utf-8")
            a.write_text(json.dumps(record(after)), encoding="utf-8")
            self.assertEqual(corpus_diff.main(["--before", str(b), "--after", str(a)]), 1)

    def test_rate_mismatch_on_new_verification_exits_1(self) -> None:
        before = file_entry("bad.pdf", verdict="unverified")
        after = file_entry("bad.pdf", net=100.0, vat=5.0, total=105.0, rate=0.17)
        with tempfile.TemporaryDirectory() as tmp:
            b = pathlib.Path(tmp) / "before.json"
            a = pathlib.Path(tmp) / "after.json"
            b.write_text(json.dumps(record(before)), encoding="utf-8")
            a.write_text(json.dumps(record(after)), encoding="utf-8")
            self.assertEqual(corpus_diff.main(["--before", str(b), "--after", str(a)]), 1)

    def test_new_verification_without_amounts_is_a_false_verification(self) -> None:
        before = file_entry("bad.pdf", verdict="unverified")
        after = file_entry("bad.pdf", net=None, vat=None, total=None, rate=None)
        result = corpus_diff.diff(record(before), record(after))
        self.assertEqual(len(result["false_verifications"]), 1)

    def test_clean_new_verification_exits_0(self) -> None:
        before = file_entry("good.pdf", verdict="unverified")
        after = file_entry("good.pdf")
        with tempfile.TemporaryDirectory() as tmp:
            b = pathlib.Path(tmp) / "before.json"
            a = pathlib.Path(tmp) / "after.json"
            b.write_text(json.dumps(record(before)), encoding="utf-8")
            a.write_text(json.dumps(record(after)), encoding="utf-8")
            self.assertEqual(corpus_diff.main(["--before", str(b), "--after", str(a)]), 0)


class StableSnapshot(unittest.TestCase):
    def _build(self, names):
        paths = [pathlib.Path(name) for name in names]
        with mock.patch.object(measure_real, "extract_entry",
                               side_effect=lambda path, **kwargs: file_entry(path.name)):
            return measure_real.build_record(paths, "/tmp/corpus")

    def test_two_passes_hash_the_same_without_generated(self) -> None:
        first = self._build(["b.pdf", "a.pdf"])
        second = self._build(["b.pdf", "a.pdf"])
        self.assertEqual(measure_real.record_hash(first), measure_real.record_hash(second))
        self.assertEqual(measure_real.canonical_bytes(first), measure_real.canonical_bytes(second))

    def test_files_are_sorted_by_name(self) -> None:
        built = self._build(["c.pdf", "a.pdf", "b.pdf"])
        self.assertEqual([f["name"] for f in built["files"]], ["a.pdf", "b.pdf", "c.pdf"])

    def test_totals_count_every_verdict(self) -> None:
        entries = [
            file_entry("v.pdf"),
            file_entry("u.pdf", verdict="unverified"),
            file_entry("e.pdf", verdict="error", net=None, vat=None, total=None, rate=None),
            file_entry("n.pdf", verdict="unverified", net=None, vat=None, total=None, rate=None),
        ]
        with mock.patch.object(measure_real, "extract_entry",
                               side_effect=lambda path, **kwargs: entries.pop(0)):
            built = measure_real.build_record([pathlib.Path(n) for n in
                                               ("v.pdf", "u.pdf", "e.pdf", "n.pdf")], "/tmp/corpus")
        self.assertEqual(built["totals"], {"verified": 1, "unverified": 2, "errors": 1, "no_totals": 1})

    def test_generated_is_the_only_volatile_field(self) -> None:
        first = self._build(["a.pdf"])
        second = dict(first)
        second["generated"] = "2099-01-01T00:00:00Z"
        self.assertNotEqual(first, second)
        self.assertEqual(measure_real.canonical_bytes(first), measure_real.canonical_bytes(second))


if __name__ == "__main__":
    unittest.main()


class ConfigurationGuard(unittest.TestCase):
    """Two snapshots taken with different defaults must not be subtracted from each other."""

    def test_mismatched_configuration_exits_three(self):
        import json, tempfile
        from tools import corpus_diff
        base = {"corpus": "x", "files": [],
                "totals": {"verified": 0, "unverified": 0, "errors": 0, "no_totals": 0}}
        a = dict(base); a["configuration"] = {"rules": None, "lang": "bos"}
        b = dict(base); b["configuration"] = {"rules": "supplier_rules.json", "lang": "bos"}
        with tempfile.TemporaryDirectory() as tmp:
            pa = pathlib.Path(tmp) / "a.json"; pa.write_text(json.dumps(a), encoding="utf-8")
            pb = pathlib.Path(tmp) / "b.json"; pb.write_text(json.dumps(b), encoding="utf-8")
            code = corpus_diff.main(["--before", str(pa), "--after", str(pb)])
        self.assertEqual(code, 3)
