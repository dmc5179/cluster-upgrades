import json
import os
import tempfile
import unittest
from unittest import mock

from preflight.checker import check_images
from preflight.mirrors import Rule
from preflight.registry_http import BlobCheck


ROOT = os.path.dirname(__file__)
FAKE = os.path.join(ROOT, "fakes", "fake-skopeo")
REGULAR = {"schemaVersion": 2,
           "mediaType": "application/vnd.docker.distribution.manifest.v2+json"}
INDEX = {"schemaVersion": 2,
         "mediaType": "application/vnd.oci.image.index.v1+json",
         "manifests": [
             {"digest": "sha256:" + "c" * 64,
              "platform": {"os": "linux", "architecture": "amd64"}},
             {"digest": "sha256:" + "d" * 64,
              "platform": {"os": "linux", "architecture": "arm64"}}]}


class FakeMixin:
    def run_fake(self, images, rules, table, **kwargs):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8") as stream:
            json.dump(table, stream)
            stream.flush()
            old = os.environ.get("PREFLIGHT_FAKE_TABLE")
            os.environ["PREFLIGHT_FAKE_TABLE"] = stream.name
            try:
                return check_images(images, rules, skopeo=FAKE, **kwargs)
            finally:
                if old is None:
                    os.environ.pop("PREFLIGHT_FAKE_TABLE", None)
                else:
                    os.environ["PREFLIGHT_FAKE_TABLE"] = old


class CheckerTests(FakeMixin, unittest.TestCase):
    digest = "sha256:" + "a" * 64
    image = "quay.io/org/app@" + digest
    rules = [Rule("quay.io/org", ["first/org", "second/org"], "digest")]

    def test_present_first_and_second_and_missing(self):
        first = self.run_fake([self.image], self.rules,
                              {"first/org/app@" + self.digest: REGULAR})
        self.assertEqual((first[0].status, first[0].mirror),
                         ("present", "first/org/app@" + self.digest))
        second = self.run_fake([self.image], self.rules,
                               {"second/org/app@" + self.digest: REGULAR})
        self.assertEqual((second[0].status, second[0].mirror),
                         ("present", "second/org/app@" + self.digest))
        missing = self.run_fake([self.image], self.rules, {})
        self.assertEqual(missing[0].status, "missing")
        self.assertIn("second/org/app", missing[0].error)

    def test_no_rule_and_deduplicate(self):
        results = self.run_fake([self.image, self.image, "other.io/app:tag"],
                                self.rules,
                                {"first/org/app@" + self.digest: REGULAR})
        self.assertEqual(len(results), 2)
        self.assertEqual(results[1].status, "no-mirror-rule")

    def test_index_child_present_and_missing(self):
        child = "sha256:" + "c" * 64
        base = "first/org/app@"
        present = self.run_fake([self.image], self.rules,
                                {base + self.digest: INDEX, base + child: REGULAR})
        self.assertEqual(present[0].status, "present")
        missing = self.run_fake([self.image], self.rules, {base + self.digest: INDEX})
        self.assertEqual(missing[0].status, "missing")
        self.assertIn("child", missing[0].error)

    def test_platform_missing(self):
        no_s390x = self.run_fake([self.image], self.rules,
                                 {"first/org/app@" + self.digest: INDEX,
                                  "second/org/app@" + self.digest: INDEX}, arch="s390x")
        self.assertEqual(no_s390x[0].status, "platform-missing")

    def test_failure_classification_across_mirrors(self):
        one_rule = [Rule("quay.io/org", ["first/org"], "digest")]
        auth = {"first/org/app@" + self.digest: {"_error": "unauthorized"}}
        self.assertEqual(self.run_fake([self.image], one_rule, auth)[0].status, "error")

        mixed = {"first/org/app@" + self.digest: {"_error": "unauthorized"},
                 "second/org/app@" + self.digest: {"_error": "manifest unknown"}}
        self.assertEqual(self.run_fake([self.image], self.rules, mixed)[0].status, "missing")

        recovered = {"first/org/app@" + self.digest: {"_error": "denied"},
                     "second/org/app@" + self.digest: REGULAR}
        self.assertEqual(self.run_fake([self.image], self.rules, recovered)[0].status, "present")

    def test_blob_checks_are_deduplicated(self):
        manifest = {**REGULAR, "config": {"digest": "sha256:config"},
                    "layers": [{"digest": "sha256:shared"}]}
        other_digest = "sha256:" + "b" * 64
        other = "quay.io/org/app@" + other_digest
        table = {"first/org/app@" + self.digest: manifest,
                 "first/org/app@" + other_digest: manifest}
        with mock.patch("preflight.checker.RegistryClient") as client_class:
            client_class.return_value.check_blob.return_value = BlobCheck("present")
            results = self.run_fake([self.image, other], self.rules, table, check_blobs=True)
        self.assertEqual(client_class.return_value.check_blob.call_count, 2)
        self.assertEqual([item.blobs_checked for item in results], [2, 2])

    def test_manifest_list_uses_child_blobs(self):
        child = "sha256:" + "c" * 64
        index = {**INDEX, "config": {"digest": "sha256:index-config"}}
        child_manifest = {**REGULAR, "config": {"digest": "sha256:child-config"},
                          "layers": [{"digest": "sha256:child-layer"}]}
        table = {"first/org/app@" + self.digest: index,
                 "first/org/app@" + child: child_manifest}
        with mock.patch("preflight.checker.RegistryClient") as client_class:
            client_class.return_value.check_blob.return_value = BlobCheck("present")
            result = self.run_fake([self.image], self.rules, table, check_blobs=True)[0]
        digests = [call.args[2] for call in client_class.return_value.check_blob.call_args_list]
        self.assertEqual(digests, ["sha256:child-config", "sha256:child-layer"])
        self.assertEqual(result.blobs_checked, 2)

    def test_foreign_layers_are_skipped(self):
        manifest = {**REGULAR, "config": {"digest": "sha256:config"}, "layers": [
            {"digest": "sha256:normal", "mediaType": "application/vnd.oci.image.layer.v1.tar"},
            {"digest": "sha256:foreign", "mediaType": "application/vnd.docker.image.rootfs.foreign.diff.tar.gzip"},
            {"digest": "sha256:nondist", "mediaType": "application/vnd.oci.image.layer.nondistributable.v1.tar"},
            {"digest": "sha256:urls", "urls": ["https://example.invalid/blob"]},
        ]}
        with mock.patch("preflight.checker.RegistryClient") as client_class:
            client_class.return_value.check_blob.return_value = BlobCheck("present")
            self.run_fake([self.image], self.rules,
                          {"first/org/app@" + self.digest: manifest}, check_blobs=True)
        digests = [call.args[2] for call in client_class.return_value.check_blob.call_args_list]
        self.assertEqual(digests, ["sha256:config", "sha256:normal"])

    def test_blob_missing_is_failure(self):
        manifest = {**REGULAR, "config": {"digest": "sha256:config"}}
        with mock.patch("preflight.checker.RegistryClient") as client_class:
            client_class.return_value.check_blob.return_value = BlobCheck("missing")
            result = self.run_fake([self.image], self.rules,
                {"first/org/app@" + self.digest: manifest}, check_blobs=True)[0]
        self.assertEqual(result.status, "blob-missing")
        self.assertEqual(result.missing_blobs, ["sha256:config"])
        from preflight.report import exit_code
        self.assertEqual(exit_code([result]), 1)

    def test_flag_off_does_not_use_registry_http(self):
        with mock.patch("preflight.checker.RegistryClient") as client_class:
            result = self.run_fake([self.image], self.rules,
                {"first/org/app@" + self.digest: REGULAR})[0]
        client_class.assert_not_called()
        self.assertEqual((result.status, result.blobs_checked, result.missing_blobs),
                         ("present", None, []))


class PayloadFixtureTests(FakeMixin, unittest.TestCase):
    def test_release_fixture_two_missing(self):
        fixture = os.path.join(ROOT, "fixtures", "ocp", "release-4.22.25-x86_64.json")
        with open(fixture, encoding="utf-8") as stream:
            release = json.load(stream)
        images = [tag["from"]["name"] for tag in release["references"]["spec"]["tags"]]
        source = "quay.io/openshift-release-dev/ocp-v4.0-art-dev"
        mirror = "mirror.example:8443/ocp4/openshift4"
        absent = {images[17], images[143]}
        table = {mirror + image[len(source):]: REGULAR for image in images if image not in absent}
        results = self.run_fake(images, [Rule(source, [mirror], "digest")], table, workers=16)
        missing = {result.image for result in results if result.status == "missing"}
        self.assertEqual(len(images), 191)
        self.assertEqual(missing, absent)
        from preflight.report import exit_code
        self.assertEqual(exit_code(results), 1)


if __name__ == "__main__":
    unittest.main()
