import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
import shutil

from preflight.olm_catalog import load_fbc, parse_catalog
from preflight.olm_graph import resolve_path
from preflight.olm_images import collect_images
from preflight.olm_preflight import main


ROOT = Path(__file__).parent
FBC = ROOT / "fixtures" / "olm" / "web-terminal-v4.22-catalog.json"
FAKE_SKOPEO = ROOT / "fakes" / "fake-skopeo"
FAKE_OC = ROOT / "fakes" / "fake_oc_olm.py"
FAKE_SURVEY_OC = ROOT / "fakes" / "fake_oc_survey.py"
REGULAR = {"schemaVersion": 2,
           "mediaType": "application/vnd.docker.distribution.manifest.v2+json"}


class OlmCliTests(unittest.TestCase):
    def test_offline_missing_image_is_grouped_by_hop(self):
        catalog = parse_catalog(load_fbc(FBC))
        path = resolve_path(catalog.channels["web-terminal", "fast"], catalog.bundles, "1.16.0")
        image_set = collect_images(path.bundles)
        missing = next(image for image in catalog.bundles["web-terminal.v1.17.0"].related_images
                       if "web-terminal-exec" in image)
        table = {"mirror.example:8443/web-terminal" + image[len("registry.redhat.io/web-terminal"):]: REGULAR
                 for image in image_set.images if image != missing}
        rules = {"apiVersion": "v1", "kind": "List", "items": [
            {"kind": "ImageDigestMirrorSet", "spec": {"imageDigestMirrors": [
                {"source": "registry.redhat.io/web-terminal",
                 "mirrors": ["mirror.example:8443/web-terminal"]},
                {"source": "registry.redhat.io/redhat",
                 "mirrors": ["mirror.example:8443/redhat"]}]}},
            {"kind": "ImageTagMirrorSet", "spec": {"imageTagMirrors": [
                {"source": "registry.redhat.io/redhat",
                 "mirrors": ["mirror.example:8443/redhat"]}]}}
        ]}
        with tempfile.TemporaryDirectory() as tempdir:
            rule_path, table_path = Path(tempdir) / "idms.json", Path(tempdir) / "table.json"
            rule_path.write_text(json.dumps(rules), encoding="utf-8")
            table_path.write_text(json.dumps(table), encoding="utf-8")
            old = os.environ.get("PREFLIGHT_FAKE_TABLE")
            os.environ["PREFLIGHT_FAKE_TABLE"] = str(table_path)
            output = io.StringIO()
            try:
                with contextlib.redirect_stdout(output):
                    code = main(["--catalog-file", str(FBC), "--package", "web-terminal",
                                 "--channel", "fast", "--from-version", "1.16.0",
                                 "--idms", str(rule_path), "--skopeo", str(FAKE_SKOPEO)])
            finally:
                if old is None:
                    os.environ.pop("PREFLIGHT_FAKE_TABLE", None)
                else:
                    os.environ["PREFLIGHT_FAKE_TABLE"] = old
        self.assertEqual(code, 1)
        self.assertIn("web-terminal.v1.17.0:", output.getvalue())
        self.assertIn(missing, output.getvalue())

    def test_cluster_mode_pending_plan_and_dependency(self):
        old = os.environ.get("PREFLIGHT_OLM_CLUSTER_FIXTURES")
        os.environ["PREFLIGHT_OLM_CLUSTER_FIXTURES"] = str(ROOT / "fixtures" / "olm-cluster")
        output = io.StringIO()
        report_file = tempfile.NamedTemporaryFile("r", encoding="utf-8")
        try:
            with contextlib.redirect_stdout(output):
                code = main(["--from-cluster", "--subscription", "web-terminal",
                             "--namespace", "openshift-operators", "--catalog-file", str(FBC),
                             "--oc", str(FAKE_OC), "--no-check", "--json", report_file.name])
            report = json.load(report_file)
        finally:
            report_file.close()
            if old is None:
                os.environ.pop("PREFLIGHT_OLM_CLUSTER_FIXTURES", None)
            else:
                os.environ["PREFLIGHT_OLM_CLUSTER_FIXTURES"] = old
        self.assertEqual(code, 0)
        self.assertIn("devworkspace-operator >=0.6.0: satisfied", output.getvalue())
        self.assertIn("pending InstallPlan (next hop): web-terminal.v1.16.1", output.getvalue())
        self.assertEqual(report["comparison"], "MATCH")
        self.assertIn("pending manual InstallPlan", report["path_reason"])

    def test_cluster_forbidden_mirrors_continue_with_files(self):
        old = os.environ.copy()
        os.environ["PREFLIGHT_OLM_CLUSTER_FIXTURES"] = str(ROOT / "fixtures" / "olm-cluster")
        os.environ["PREFLIGHT_FAKE_FORBIDDEN_KINDS"] = (
            "imagedigestmirrorsets,imagetagmirrorsets,imagecontentsourcepolicies")
        error = io.StringIO()
        output = io.StringIO()
        try:
            with contextlib.redirect_stderr(error), contextlib.redirect_stdout(output):
                code = main(["--from-cluster", "--subscription", "web-terminal",
                    "--namespace", "openshift-operators", "--catalog-file", str(FBC),
                    "--idms", str(ROOT / "fixtures" / "olm-cluster" / "mirror-list.json"),
                    "--oc", str(FAKE_OC), "--no-check"])
        finally:
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(code, 0)
        self.assertEqual(error.getvalue().count("rules for it were not read"), 3)

    def test_dependency_version_satisfied(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--catalog-file", str(FBC), "--package", "web-terminal",
                         "--from-version", "1.16.0", "--dependency-version",
                         "devworkspace-operator=0.30.0", "--no-check"])
        self.assertEqual(code, 0)
        self.assertIn("devworkspace-operator >=0.6.0: satisfied", output.getvalue())

    def test_all_subscriptions_survey_uses_batch_reads(self):
        fixtures = ROOT / "fixtures" / "olm-survey"
        catalogs = {"web-terminal": "web-terminal-v4.22-catalog.json",
                    "devworkspace-operator": "devworkspace-operator-v4.22-catalog.json",
                    "openshift-gitops-operator": "openshift-gitops-operator-v4.22-catalog.json",
                    "example-operator": "synthetic-skiprange-catalog.json"}
        with tempfile.TemporaryDirectory() as tempdir:
            temp = Path(tempdir)
            catalog_root = temp / "catalog"
            for package, filename in catalogs.items():
                package_dir = catalog_root / package
                package_dir.mkdir(parents=True)
                shutil.copy(ROOT / "fixtures" / "olm" / filename, package_dir / filename)
            absent = catalog_root / "absent-operator"
            absent.mkdir(parents=True)
            (absent / "empty.json").write_text("[]", encoding="utf-8")
            calls = temp / "calls.jsonl"
            old = os.environ.copy()
            os.environ["PREFLIGHT_SURVEY_FIXTURES"] = str(fixtures)
            os.environ["PREFLIGHT_SURVEY_CALLS"] = str(calls)
            report = temp / "report.json"
            output = io.StringIO()
            try:
                with contextlib.redirect_stdout(output):
                    code = main(["--from-cluster", "--all-subscriptions", "--no-check",
                                 "--catalog-dir", str(catalog_root), "--oc", str(FAKE_SURVEY_OC),
                                 "--json", str(report)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            value = json.loads(report.read_text(encoding="utf-8"))
            calls_made = [json.loads(line) for line in calls.read_text().splitlines()]
        self.assertEqual(code, 1)
        self.assertEqual(value["summary"], {"MATCH": 3, "STALE-INSTALLPLAN": 1,
            "STALE-CURRENTCSV": 0, "MISMATCH": 1, "UNKNOWN": 1})
        by_name = {row["subscription"]: row for row in value["subscriptions"]}
        self.assertEqual(by_name["web-terminal"]["predicted_next_hop"],
                         "web-terminal.v1.16.1")
        self.assertEqual(by_name["devworkspace"]["reason"], "up-to-date")
        self.assertEqual(by_name["gitops"]["predicted_next_hop"],
                         "openshift-gitops-operator.v1.23.0")
        self.assertEqual(by_name["web-terminal-wrong-plan"]["comparison"], "MISMATCH")
        stale = by_name["example-stale-plan"]
        self.assertEqual(stale["comparison"], "STALE-INSTALLPLAN")
        self.assertEqual(stale["check_path"],
                         ["example-operator.v1.0.2", "example-operator.v1.0.4"])
        self.assertIn("approving the InstallPlan installs example-operator.v1.0.2",
                      stale["reason"])
        self.assertEqual(by_name["absent"]["comparison"], "UNKNOWN")
        self.assertEqual(calls_made, [
            ["get", "subscriptions.operators.coreos.com", "-A", "-o", "json"],
            ["get", "catalogsources", "-A", "-o", "json"],
            ["get", "installplans", "-A", "-o", "json"],
            ["get", "csv", "-A", "-o", "json"]])

    def test_survey_ignore_installplan_uses_catalog_path(self):
        fixtures = ROOT / "fixtures" / "olm-survey"
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            package_dir = root / "catalog" / "example-operator"
            package_dir.mkdir(parents=True)
            shutil.copy(ROOT / "fixtures" / "olm" / "synthetic-skiprange-catalog.json",
                        package_dir / "catalog.json")
            old = os.environ.copy()
            os.environ["PREFLIGHT_SURVEY_FIXTURES"] = str(fixtures)
            os.environ["PREFLIGHT_SURVEY_CALLS"] = str(root / "calls.jsonl")
            report = root / "report.json"
            output = io.StringIO()
            try:
                with contextlib.redirect_stdout(output):
                    main(["--from-cluster", "--all-subscriptions", "--namespace", "example-ns",
                          "--no-check", "--ignore-installplan", "--catalog-dir",
                          str(root / "catalog"), "--oc", str(FAKE_SURVEY_OC),
                          "--json", str(report)])
            finally:
                os.environ.clear()
                os.environ.update(old)
            rows = json.loads(report.read_text(encoding="utf-8"))["subscriptions"]
            row = next(item for item in rows if item["subscription"] == "example-stale-plan")
        self.assertEqual(row["comparison"], "STALE-INSTALLPLAN")
        self.assertEqual(row["check_path"], ["example-operator.v1.0.4"])
        self.assertIn("--ignore-installplan", row["path_reason"])

    def test_survey_all_forbidden_without_files_is_error(self):
        old = os.environ.copy()
        os.environ["PREFLIGHT_SURVEY_FIXTURES"] = str(ROOT / "fixtures" / "olm-survey")
        with tempfile.NamedTemporaryFile() as calls:
            os.environ["PREFLIGHT_SURVEY_CALLS"] = calls.name
            os.environ["PREFLIGHT_FAKE_FORBIDDEN_KINDS"] = (
                "imagedigestmirrorsets,imagetagmirrorsets,imagecontentsourcepolicies")
            error = io.StringIO()
            try:
                with contextlib.redirect_stderr(error):
                    code = main(["--from-cluster", "--all-subscriptions",
                                 "--oc", str(FAKE_SURVEY_OC)])
            finally:
                os.environ.clear()
                os.environ.update(old)
        self.assertEqual(code, 2)
        self.assertIn("cannot read mirror rules from the cluster (forbidden)", error.getvalue())


if __name__ == "__main__":
    unittest.main()
