import io
import json
import tempfile
import unittest

from preflight.checker import Result
from preflight.report import exit_code, print_summary, write_json


class ReportTests(unittest.TestCase):
    def test_exit_codes(self):
        self.assertEqual(exit_code([Result("a", "present")]), 0)
        self.assertEqual(exit_code([Result("a", "error")]), 2)
        self.assertEqual(exit_code([Result("a", "error"), Result("b", "missing")]), 1)
        self.assertEqual(exit_code([Result("a", "platform-missing")]), 1)

    def test_json_and_human_summary(self):
        results = [Result("a", "present", "m/a"), Result("b", "missing", error="nope")]
        output = io.StringIO()
        print_summary(results, output)
        self.assertIn("missing=1", output.getvalue())
        with tempfile.NamedTemporaryFile("r+", encoding="utf-8") as stream:
            write_json(stream.name, results)
            stream.seek(0)
            payload = json.load(stream)
        self.assertEqual(payload["summary"]["present"], 1)


if __name__ == "__main__":
    unittest.main()
