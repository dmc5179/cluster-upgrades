import json
import os
import unittest

from preflight import yamlmini
from preflight.mirrors import load_rules


ROOT = os.path.dirname(__file__)


class YAMLTests(unittest.TestCase):
    def fixture(self, name):
        return os.path.join(ROOT, "fixtures", "mirrors", name)

    def test_ocmirror_multidocument(self):
        documents = yamlmini.load(self.fixture("idms-itms-ocmirror.yaml"))
        self.assertEqual([item["kind"] for item in documents],
                         ["ImageDigestMirrorSet", "ImageTagMirrorSet"])
        rules = load_rules([self.fixture("idms-itms-ocmirror.yaml")])
        self.assertEqual(len(rules), 2)
        self.assertEqual(rules[0].mirrors,
                         ("mirror.example:8443/ocp4/openshift4",
                          "backup.example/ocp4/openshift4"))

    def test_oc_get_list_yaml_and_json(self):
        rules = load_rules([self.fixture("idms-list.yaml")])
        self.assertEqual(len(rules), 2)
        value = {"kind": "List", "items": [{"kind": "ImageTagMirrorSet",
                 "spec": {"imageTagMirrors": [{"source": "a/b", "mirrors": ["m/b"]}]}}]}
        documents = yamlmini.loads(json.dumps(value))
        self.assertEqual(documents[0]["items"][0]["kind"], "ImageTagMirrorSet")

    def test_icsp(self):
        rules = load_rules([self.fixture("icsp.yaml")])
        self.assertEqual((rules[0].source, rules[0].applies_to),
                         ("registry.redhat.io/ubi9", "digest"))

    def test_unsupported_flow_collection_is_clear(self):
        with self.assertRaisesRegex(yamlmini.YAMLError, "unsupported YAML"):
            yamlmini.loads("kind: List\nitems: []\n")

    def test_plain_apostrophe_and_quoted_hash(self):
        value = yamlmini.loads("plain: can't fail # comment\nquoted: 'it''s # data'\n")[0]
        self.assertEqual(value, {"plain": "can't fail", "quoted": "it's # data"})

    def test_indentless_sequences(self):
        value = yamlmini.loads("spec:\n  entries:\n  - source: example.com/a\n    mirrors:\n"
                               "    - mirror.example/a\n")[0]
        self.assertEqual(value["spec"]["entries"],
                         [{"source": "example.com/a", "mirrors": ["mirror.example/a"]}])


if __name__ == "__main__":
    unittest.main()
