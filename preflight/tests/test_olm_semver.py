import unittest

from preflight.olm_semver import Version, matches


class SemverTests(unittest.TestCase):
    def test_ordering_prerelease_and_build(self):
        ordered = ["1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta",
                   "1.0.0-beta", "1.0.0-beta.2", "1.0.0-beta.11",
                   "1.0.0-rc.1", "1.0.0"]
        self.assertEqual(sorted(ordered, key=Version.parse), ordered)
        self.assertEqual(Version.parse("1.2.3+one"), Version.parse("1.2.3+two"))
        self.assertLess(Version.parse("1.10.0-0.1720402943.p"), Version.parse("1.10.0"))

    def test_ranges(self):
        self.assertTrue(matches("4.4.9", ">=4.4.0 <4.5.0"))
        self.assertFalse(matches("4.5.0", ">=4.4.0 <4.5.0"))
        self.assertTrue(matches("2.0.0", "<1.0.0 || >=2.0.0"))
        self.assertTrue(matches("1.2.2", "<1.2.3"))
        self.assertFalse(matches("1.2.3", "<1.2.3"))
        self.assertTrue(matches("1.2.3", "1.2.3"))
        with self.assertRaisesRegex(ValueError, "unsupported"):
            matches("1.2.3", "^1.2.0")


if __name__ == "__main__":
    unittest.main()
