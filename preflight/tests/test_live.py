import os
import tempfile
import unittest

from preflight.ocp_preflight import main
from preflight.mirrors import Rule, rules_to_idms_yaml


@unittest.skipUnless(os.environ.get("PREFLIGHT_LIVE") == "1" and
                     os.environ.get("PREFLIGHT_AUTHFILE"),
                     "set PREFLIGHT_LIVE=1 and PREFLIGHT_AUTHFILE")
class LiveTests(unittest.TestCase):
    def test_full_release_preflight(self):
        image = ("quay.io/openshift-release-dev/ocp-release@sha256:"
                 "e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce")
        release = "quay.io/openshift-release-dev/ocp-release"
        payload = "quay.io/openshift-release-dev/ocp-v4.0-art-dev"
        rules = [Rule(release, [release], "digest"), Rule(payload, [payload], "digest")]
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as idms, \
                tempfile.NamedTemporaryFile("r", encoding="utf-8") as report:
            idms.write(rules_to_idms_yaml(rules))
            idms.flush()
            code = main(["--to-image", image, "--idms", idms.name,
                         "--authfile", os.environ["PREFLIGHT_AUTHFILE"],
                         "--json", report.name, "--timeout", "120"])
            report.seek(0)
            import json
            value = json.load(report)
        self.assertEqual(code, 0)
        self.assertEqual(value["summary"]["present"], 192)

    def test_two_images_with_blob_checks(self):
        import json
        from preflight.cli_core import main as image_main

        images = [
            "quay.io/openshift-release-dev/ocp-release@sha256:e753f017d635ed0d1f9a2c11e2a4737da00d6752851c488eb048ce2a04f5c0ce",
            "registry.redhat.io/web-terminal/web-terminal-exec-rhel9@sha256:027e8485bf62d74dda72809cf70616aaae9bbf582a7c4bc9558d505ebbff6bdb",
        ]
        rules = [Rule("quay.io/openshift-release-dev/ocp-release",
                      ["quay.io/openshift-release-dev/ocp-release"], "digest"),
                 Rule("registry.redhat.io/web-terminal/web-terminal-exec-rhel9",
                      ["registry.redhat.io/web-terminal/web-terminal-exec-rhel9"], "digest")]
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as idms, \
                tempfile.NamedTemporaryFile("r", encoding="utf-8") as report:
            idms.write(rules_to_idms_yaml(rules))
            idms.flush()
            argv = ["--idms", idms.name, "--authfile", os.environ["PREFLIGHT_AUTHFILE"],
                    "--check-blobs", "--json", report.name]
            for image in images:
                argv.extend(("--image", image))
            code = image_main(argv)
            report.seek(0)
            value = json.load(report)
        self.assertEqual(code, 0)
        self.assertEqual(len(value["results"]), 2)
        self.assertTrue(all(item["blobs_checked"] > 0 for item in value["results"]))


@unittest.skipUnless(os.environ.get("PREFLIGHT_LIVE") == "1" and
                     os.environ.get("PREFLIGHT_AUTHFILE"),
                     "set PREFLIGHT_LIVE=1 and PREFLIGHT_AUTHFILE")
class OlmLiveTests(unittest.TestCase):
    def test_web_terminal_catalog_and_images(self):
        import json
        from preflight.olm_preflight import main as olm_main

        rules = {"apiVersion": "v1", "kind": "List", "items": [
            {"kind": "ImageDigestMirrorSet", "spec": {"imageDigestMirrors": [
                {"source": "registry.redhat.io", "mirrors": ["registry.redhat.io"]}]}},
            {"kind": "ImageTagMirrorSet", "spec": {"imageTagMirrors": [
                {"source": "registry.redhat.io", "mirrors": ["registry.redhat.io"]}]}}
        ]}
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as idms, \
                tempfile.NamedTemporaryFile("r", encoding="utf-8") as report:
            json.dump(rules, idms)
            idms.flush()
            code = olm_main([
                "--catalog-image", "registry.redhat.io/redhat/redhat-operator-index:v4.22",
                "--package", "web-terminal", "--channel", "fast",
                "--from-version", "1.16.0", "--idms", idms.name,
                "--authfile", os.environ["PREFLIGHT_AUTHFILE"], "--json", report.name,
            ])
            report.seek(0)
            value = json.load(report)
        self.assertEqual(code, 0)
        self.assertEqual(value["summary"]["present"], value["image_count"])


if __name__ == "__main__":
    unittest.main()
