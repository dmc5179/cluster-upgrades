import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from preflight.olm_catalog import Bundle, Channel, Entry, load_fbc, parse_catalog
from preflight.olm_graph import PathError, between, channel_head, resolve_path, upgrades_from
from preflight.olm_images import collect_images
from preflight.olm_semver import Version


ROOT = Path(__file__).parent
FIXTURES = ROOT / "fixtures" / "olm"


def loaded(name):
    return parse_catalog(load_fbc(FIXTURES / name))


def bundle(name, version):
    return Bundle(name, "p", version, "example/" + name + ":" + version)


class FixtureGraphTests(unittest.TestCase):
    def test_web_terminal_path_images_and_dependency(self):
        objects = load_fbc(FIXTURES / "web-terminal-v4.22-catalog.json")
        catalog = parse_catalog(objects)
        channel = catalog.channels["web-terminal", "fast"]
        path = resolve_path(channel, catalog.bundles, "1.16.0")
        expected_names = [f"web-terminal.v{version}" for version in
                          ("1.16.1", "1.16.2", "1.16.3", "1.17.0", "1.17.1", "1.17.2")]
        self.assertEqual([item.name for item in path.bundles], expected_names)
        self.assertEqual(path.head.name, "web-terminal.v1.17.2")
        selected = {item.name for item in path.bundles}
        expected_images = set()
        for obj in objects:
            if obj.get("schema") == "olm.bundle" and obj.get("name") in selected:
                expected_images.add(obj["image"])
                expected_images.update(item["image"] for item in obj.get("relatedImages", []))
        image_set = collect_images(path.bundles, "registry.redhat.io/redhat/redhat-operator-index:v4.22")
        self.assertEqual(set(image_set.images), expected_images |
                         {"registry.redhat.io/redhat/redhat-operator-index:v4.22"})
        self.assertEqual(len(image_set.images), len(expected_images) + 1)
        self.assertEqual([(item["package"], item["range"]) for item in image_set.required_packages],
                         [("devworkspace-operator", ">=0.6.0")])

    def test_devworkspace_path_uses_skips(self):
        catalog = loaded("devworkspace-operator-v4.22-catalog.json")
        channel = catalog.channels["devworkspace-operator", "fast"]
        path = resolve_path(channel, catalog.bundles, "0.29.0", "0.30.2")
        self.assertEqual([item.name for item in path.bundles], ["devworkspace-operator.v0.30.2"])

    def test_gitops_latest_highest_first(self):
        catalog = loaded("openshift-gitops-operator-v4.22-catalog.json")
        channel = catalog.channels["openshift-gitops-operator", "latest"]
        path = resolve_path(channel, catalog.bundles, "1.20.0")
        versions = [Version.parse(item.version) for item in path.bundles]
        print("gitops latest path from 1.20.0:", " -> ".join(item.name for item in path.bundles))
        self.assertEqual(path.bundles[-1].name, "openshift-gitops-operator.v1.23.0")
        self.assertTrue(all(left < right for left, right in zip(versions, versions[1:])))
        entries = {entry.name: entry for entry in channel.entries}
        prior = entries["openshift-gitops-operator.v1.20.0"]
        legal = [entry for entry in channel.entries if upgrades_from(entry, prior, catalog.bundles)]
        self.assertEqual(path.bundles[0].version,
                         max((catalog.bundles[item.name] for item in legal),
                             key=lambda item: Version.parse(item.version)).version)
        current = prior
        for item in path.bundles:
            self.assertTrue(upgrades_from(entries[item.name], current, catalog.bundles))
            current = entries[item.name]

    @unittest.skipUnless(shutil.which("opm"), "opm is not installed")
    def test_yaml_render_matches_saved_json_and_skiprange(self):
        with tempfile.TemporaryDirectory() as tempdir:
            shutil.copy(FIXTURES / "cluster-logging-v4.22-catalog.yaml",
                        Path(tempdir) / "catalog.yaml")
            rendered = load_fbc(tempdir)
        saved = load_fbc(FIXTURES / "cluster-logging-v4.22-rendered.json")
        self.assertEqual(rendered, saved)
        catalog = parse_catalog(rendered)
        channel = catalog.channels["cluster-logging", "stable-6.7"]
        path = resolve_path(channel, catalog.bundles, "6.7.0")
        self.assertEqual([item.version for item in path.bundles], ["6.7.1"])


class SyntheticGraphTests(unittest.TestCase):
    def test_skiprange_jump_preferred(self):
        bundles = {item.name: item for item in (bundle("p.v1.0.0", "1.0.0"),
                                                bundle("p.v1.1.0", "1.1.0"),
                                                bundle("p.v2.0.0", "2.0.0"))}
        channel = Channel("stable", (Entry("p.v1.0.0"),
                                     Entry("p.v1.1.0", replaces="p.v1.0.0"),
                                     Entry("p.v2.0.0", replaces="p.v1.1.0",
                                           skip_range=">=1.0.0 <2.0.0")), "p")
        path = resolve_path(channel, bundles, "1.0.0")
        self.assertEqual([item.version for item in path.bundles], ["2.0.0"])

    def test_skiprange_cannot_create_downgrade_hop(self):
        bundles = {item.name: item for item in (bundle("p.v1.0.0", "1.0.0"),
                                                bundle("p.v2.0.0", "2.0.0"),
                                                bundle("p.v3.0.0", "3.0.0"))}
        channel = Channel("stable", (Entry("p.v1.0.0", skip_range=">=2.0.0 <3.0.0"),
                                     Entry("p.v2.0.0"),
                                     Entry("p.v3.0.0", replaces="p.v1.0.0")), "p")
        with self.assertRaisesRegex(PathError, "last bundle reached was p.v2.0.0"):
            resolve_path(channel, bundles, "2.0.0", "3.0.0")

    def test_two_heads_warning_and_between(self):
        bundles = {item.name: item for item in (bundle("p.v1.0.0", "1.0.0"),
                                                bundle("p.v1.1.0", "1.1.0"),
                                                bundle("p.v1.2.0", "1.2.0"))}
        channel = Channel("stable", (Entry("p.v1.0.0"), Entry("p.v1.1.0"),
                                     Entry("p.v1.2.0", replaces="p.v1.1.0")), "p")
        head, warning = channel_head(channel, bundles)
        self.assertEqual(head.name, "p.v1.2.0")
        self.assertIn("2 heads", warning)
        path = between(channel, bundles, "1.0.0", "1.2.0")
        self.assertEqual([item.version for item in path.bundles], ["1.1.0", "1.2.0"])

    def test_unreachable_and_cycle(self):
        bundles = {item.name: item for item in (bundle("p.v1.0.0", "1.0.0"),
                                                bundle("p.v2.0.0", "2.0.0"))}
        disconnected = Channel("stable", (Entry("p.v1.0.0"), Entry("p.v2.0.0")), "p")
        with self.assertRaisesRegex(PathError, "last bundle reached was p.v1.0.0"):
            resolve_path(disconnected, bundles, "1.0.0", "2.0.0")
        cycle = Channel("stable", (Entry("p.v1.0.0", replaces="p.v2.0.0"),
                                    Entry("p.v2.0.0", replaces="p.v1.0.0")), "p")
        with self.assertRaisesRegex(PathError, "cycle"):
            resolve_path(cycle, bundles, "1.0.0")


if __name__ == "__main__":
    unittest.main()
