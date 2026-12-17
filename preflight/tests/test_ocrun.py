import os
from pathlib import Path
import tempfile
import unittest

from preflight.ocrun import run


class OcRunTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.marker = Path(self.tempdir.name) / "ran"
        self.fake = Path(self.tempdir.name) / "oc"
        self.fake.write_text("#!/bin/sh\nprintf x >> \"$PREFLIGHT_OC_MARKER\"\n", encoding="utf-8")
        self.fake.chmod(0o755)
        self.old = os.environ.get("PREFLIGHT_OC_MARKER")
        os.environ["PREFLIGHT_OC_MARKER"] = str(self.marker)

    def tearDown(self):
        if self.old is None:
            os.environ.pop("PREFLIGHT_OC_MARKER", None)
        else:
            os.environ["PREFLIGHT_OC_MARKER"] = self.old
        self.tempdir.cleanup()

    def test_allowed_forms_execute(self):
        forms = [["get", "pods", "-A", "-o", "json"],
                 ["get", "--raw", "/apis/example/v1"],
                 ["adm", "release", "info", "quay.io/release:tag"],
                 ["image", "extract", "quay.io/catalog:tag", "--confirm"],
                 ["image", "info", "quay.io/image:tag"],
                 ["version", "-o", "json"], ["whoami", "-t"]]
        for form in forms:
            with self.subTest(form=form):
                before = self.marker.read_text() if self.marker.exists() else ""
                run(str(self.fake), form)
                self.assertEqual(self.marker.read_text(), before + "x")

    def test_mutating_forms_are_rejected_before_execution(self):
        forms = [[verb, "thing"] for verb in
                 ("apply", "create", "patch", "edit", "delete", "replace", "label",
                  "annotate", "scale", "approve", "debug", "exec", "rsh", "rollout")]
        forms += [["adm", "upgrade"], ["set", "image", "deployment/x", "x=y"]]
        for form in forms:
            with self.subTest(form=form), self.assertRaisesRegex(RuntimeError, "refusing"):
                run(str(self.fake), form)
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
