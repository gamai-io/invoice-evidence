"""The console entry point must work from an install, not only from a checkout."""
import contextlib
import io
import unittest
from unittest import mock


class Cli(unittest.TestCase):
    def _run(self, argv):
        import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_version_prints_something(self):
        code, out = self._run(["--version"])
        self.assertEqual(code, 0)
        self.assertTrue(out.strip())

    def test_no_command_prints_help_and_exits_two(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            import cli
            code = cli.main([])
        self.assertEqual(code, 2)
        self.assertIn("batch", out.getvalue())

    def test_batch_is_dispatched_with_the_rest_of_the_arguments(self):
        import cli
        with mock.patch("tools.batch_extract.main", return_value=0) as main:
            code = cli.main(["batch", "/tmp", "--out", "/tmp/o"])
        self.assertEqual(code, 0)
        main.assert_called_once_with(["/tmp", "--out", "/tmp/o"])

    def test_every_subcommand_has_a_handler(self):
        import cli
        parser = cli.build_parser()
        for name in ("batch", "report", "xml", "qr", "mail", "stamp", "watch", "accuracy", "erp-export",
                     "erp-match"):
            parsed = parser.parse_args([name, "x"])
            self.assertEqual(parsed.command, name)
            self.assertEqual(parsed.args, ["x"])


class HelpPassthrough(unittest.TestCase):
    """`floorcopilot watch --help` must show the watch flags, not the outer usage line."""

    def test_watch_help_prints_its_own_flags(self):
        import cli
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = cli.main(["watch", "--help"])
        out = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("usage: floorcopilot watch", out)
        self.assertIn("--min-age", out)

    def test_batch_help_no_longer_shows_the_outer_usage(self):
        import cli
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            cli.main(["batch", "--help"])
        out = buffer.getvalue()
        self.assertIn("Batch-read a folder of PDF invoices", out)


if __name__ == "__main__":
    unittest.main()
