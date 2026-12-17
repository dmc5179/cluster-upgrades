import os
import tempfile
import unittest

from preflight.mirrors import (Rule, merge_rules, render_strict_registries_conf,
                               resolve, load_rules, rules_to_idms_yaml)


DIGEST = "@sha256:" + "a" * 64


class MirrorTests(unittest.TestCase):
    def test_merge_cluster_first_and_deduplicates(self):
        cluster = [Rule("registry.example/app", ["cluster/a", "shared/app"], "digest")]
        files = [Rule("registry.example/app", ["shared/app", "file/a"], "digest"),
                 Rule("registry.example/other", ["file/other"], "digest")]
        merged = merge_rules(cluster, files)
        self.assertEqual(merged[0].mirrors, ("cluster/a", "shared/app", "file/a"))
        self.assertEqual(merged[1].source, "registry.example/other")

    def test_longest_prefix_and_order(self):
        rules = [Rule("quay.io/foo", ["m/base"], "digest"),
                 Rule("quay.io/foo/bar", ["m/one", "m/two"], "digest")]
        self.assertEqual(resolve("quay.io/foo/bar/app" + DIGEST, rules),
                         ["m/one/app" + DIGEST, "m/two/app" + DIGEST])

    def test_path_boundary(self):
        rules = [Rule("quay.io/foo", ["m/foo"], "digest")]
        self.assertEqual(resolve("quay.io/foobar/app" + DIGEST, rules), [])

    def test_digest_versus_tag_and_no_match(self):
        rules = [Rule("quay.io/foo", ["m/d"], "digest"),
                 Rule("quay.io/foo", ["m/t"], "tag")]
        self.assertEqual(resolve("quay.io/foo/app" + DIGEST, rules), ["m/d/app" + DIGEST])
        self.assertEqual(resolve("quay.io/foo/app:v1", rules), ["m/t/app:v1"])
        self.assertEqual(resolve("example.com/app:v1", rules), [])

    def test_strict_config(self):
        text = render_strict_registries_conf("quay.io/foo", "mirror:8443/bar", True)
        self.assertIn('prefix = "quay.io/foo"', text)
        self.assertIn('location = "mirror:8443/bar"', text)
        self.assertIn("insecure = true", text)
        self.assertNotIn("registry.mirror", text)

    def test_rules_to_idms_yaml_round_trip(self):
        rules = [Rule("quay.io/a", ["mirror/a", "backup/a"], "digest",
                      "NeverContactSource"), Rule("quay.io/t", ["mirror/t"], "tag")]
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as stream:
            stream.write(rules_to_idms_yaml(rules))
            path = stream.name
        try:
            self.assertEqual(load_rules([path]), [rules[0]])
        finally:
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
