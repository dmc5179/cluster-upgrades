import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from preflight.ocp_preflight import main


ROOT = os.path.dirname(__file__)
FIXTURES = os.path.join(ROOT, "fixtures")
CLUSTER = os.path.join(FIXTURES, "ocp-cluster")
IDMS = os.path.join(CLUSTER, "mirror-rules.json")
RELEASE = os.path.join(FIXTURES, "ocp", "release-4.22.25-x86_64.json")
SKOPEO = os.path.join(ROOT, "fakes", "fake-skopeo")
OC = os.path.join(ROOT, "fakes", "fake-oc")
DIGEST = "sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce"
IMAGE = "quay.io/openshift-release-dev/ocp-release@" + DIGEST


class OCPPreflightTests(unittest.TestCase):
    def setUp(self):
        self.old_env = os.environ.copy()
        os.environ["PREFLIGHT_FAKE_ALL_PRESENT"] = "1"
        os.environ["PREFLIGHT_FAKE_OC_FIXTURES"] = CLUSTER

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old_env)

    def run_cli(self, extra, idms=True):
        args = ["--to-image", IMAGE, "--skopeo", SKOPEO, "--oc", OC] + extra
        if idms:
            args += ["--idms", IDMS]
        output = io.StringIO()
        error = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
            code = main(args)
        return code, output.getvalue(), error.getvalue()

    def test_all_present_release_and_191_payload_images(self):
        with tempfile.NamedTemporaryFile("r", encoding="utf-8") as report:
            code, output, error = self.run_cli([
                "--release-info-json", RELEASE, "--signatures-dir", CLUSTER,
                "--json", report.name])
            value = json.load(report)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("payload image count: 191", output)
        self.assertEqual(value["summary"]["present"], 192)
        self.assertEqual(len(value["results"]), 192)

    def test_two_payload_images_missing(self):
        with open(RELEASE, encoding="utf-8") as stream:
            tags = json.load(stream)["references"]["spec"]["tags"]
        absent = [tags[17]["from"]["name"], tags[143]["from"]["name"]]
        os.environ["PREFLIGHT_FAKE_MISSING"] = "|".join(absent)
        code, output, _ = self.run_cli(["--release-info-json", RELEASE])
        self.assertEqual(code, 1)
        missing_lines = [line for line in output.splitlines() if line.startswith("missing ")]
        self.assertEqual(len(missing_lines), 2)
        self.assertTrue(all(image in output for image in absent))

    def test_signature_missing(self):
        with tempfile.TemporaryDirectory() as empty:
            code, output, _ = self.run_cli(
                ["--release-info-json", RELEASE, "--signatures-dir", empty])
        self.assertEqual(code, 1)
        self.assertIn("signature MISSING", output)

    def test_tag_ref_resolves_to_source_digest(self):
        with open(IDMS, encoding="utf-8") as stream:
            rules = json.load(stream)
        rules["items"].append({"apiVersion": "config.openshift.io/v1",
            "kind": "ImageTagMirrorSet", "metadata": {"name": "tags"},
            "spec": {"imageTagMirrors": [{
                "source": "quay.io/openshift-release-dev/ocp-release",
                "mirrors": ["mirror.example:8443/ocp4/release-images"]}]}})
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as stream:
            json.dump(rules, stream)
            stream.flush()
            args = ["--to-image", "quay.io/openshift-release-dev/ocp-release:4.22.25-x86_64",
                    "--idms", stream.name, "--release-info-json", RELEASE,
                    "--skopeo", SKOPEO]
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(args)
        self.assertEqual(code, 0)
        self.assertIn("target digest: " + DIGEST, output.getvalue())

    def test_version_mismatch_is_tool_error(self):
        code, _, error = self.run_cli(
            ["--release-info-json", RELEASE, "--to-version", "4.22.24"])
        self.assertEqual(code, 2)
        self.assertIn("expected 4.22.24", error)

    def test_cluster_mode(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--to-image", IMAGE, "--from-cluster", "--skopeo", SKOPEO,
                         "--oc", OC, "--release-info-json", RELEASE])
        self.assertEqual(code, 0)
        self.assertIn("signature present", output.getvalue())
        self.assertIn("cluster current version: 4.22.10", output.getvalue())
        self.assertIn("Upgradeable=True", output.getvalue())

    def test_cluster_conditions_as_on_a_real_healthy_cluster(self):
        """Real clusters omit Upgradeable when nothing blocks and leave Failing without a message."""
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            for item in Path(CLUSTER).iterdir():
                shutil.copy(item, root / item.name)
            version = json.loads((root / "clusterversion.json").read_text(encoding="utf-8"))
            version["status"]["conditions"] = [
                {"type": "RetrievedUpdates", "status": "True"},
                {"type": "Failing", "status": "False"},
                {"type": "Progressing", "status": "False", "message": "Cluster version is 4.22.10"},
            ]
            (root / "clusterversion.json").write_text(json.dumps(version), encoding="utf-8")
            os.environ["PREFLIGHT_FAKE_OC_FIXTURES"] = str(root)
            code, output, error = self.run_cli(["--from-cluster", "--release-info-json", RELEASE])
        self.assertEqual((code, error), (0, ""))
        self.assertIn("Upgradeable=True", output)
        self.assertIn("Failing=False", output)

    def test_cluster_empty_mirrors_merge_identity_idms(self):
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            (root / "mirror-rules.json").write_text(
                '{"apiVersion":"v1","kind":"List","items":[]}', encoding="utf-8")
            shutil.copy(Path(CLUSTER) / "signatures.json", root / "signatures.json")
            shutil.copy(Path(CLUSTER) / "clusterversion.json", root / "clusterversion.json")
            with open(IDMS, encoding="utf-8") as stream:
                identity = json.load(stream)
            for resource in identity["items"]:
                spec = resource.get("spec", {})
                for key in ("imageDigestMirrors", "imageTagMirrors", "repositoryDigestMirrors"):
                    for rule in spec.get(key, []):
                        rule["mirrors"] = [rule["source"]]
            idms = root / "identity.json"
            idms.write_text(json.dumps(identity), encoding="utf-8")
            os.environ["PREFLIGHT_FAKE_OC_FIXTURES"] = str(root)
            code, output, error = self.run_cli(
                ["--from-cluster", "--idms", str(idms), "--release-info-json", RELEASE],
                idms=False)
        self.assertEqual((code, error), (0, ""))
        self.assertIn("payload image count: 191", output)

    def test_forbidden_cluster_kind_warns_and_file_rules_continue(self):
        os.environ["PREFLIGHT_FAKE_FORBIDDEN_KINDS"] = "imagedigestmirrorsets"
        with tempfile.NamedTemporaryFile("r", encoding="utf-8") as report:
            code, _, error = self.run_cli(
                ["--from-cluster", "--release-info-json", RELEASE, "--json", report.name])
            value = json.load(report)
        self.assertEqual(code, 0)
        self.assertIn("imagedigestmirrorsets", error)
        self.assertIn("rules for it were not read", value["warnings"][0])

    def test_all_forbidden_without_files_is_error(self):
        os.environ["PREFLIGHT_FAKE_FORBIDDEN_KINDS"] = (
            "imagedigestmirrorsets,imagetagmirrorsets,imagecontentsourcepolicies")
        code, _, error = self.run_cli(
            ["--from-cluster", "--release-info-json", RELEASE], idms=False)
        self.assertEqual(code, 2)
        self.assertIn("cannot read mirror rules from the cluster (forbidden)", error)


if __name__ == "__main__":
    unittest.main()
