import tempfile
import unittest
from pathlib import Path

from scripts import release


class ReleaseScriptTests(unittest.TestCase):
    def test_select_release_label_skips_when_missing(self):
        self.assertIsNone(release.select_release_label(["docs"]))

    def test_select_release_label_fails_when_multiple_labels_present(self):
        with self.assertRaises(ValueError):
            release.select_release_label(["release:patch", "release:minor"])

    def test_build_release_plan_bumps_minor_version(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            pyproject_path = Path(tmp_dir) / "pyproject.toml"
            pyproject_path.write_text(
                '[project]\nname = "kage-ai"\nversion = "1.2.3"\n',
                encoding="utf-8",
            )
            plan = release.build_release_plan(["release:minor"], pyproject_path)

        self.assertTrue(plan.release)
        self.assertEqual(plan.version, "1.3.0")
        self.assertEqual(plan.tag, "v1.3.0")

    def test_select_pending_release_label_uses_highest_priority_among_commits(self):
        merged_prs = [
            {"mergeCommit": {"oid": "a"}, "labels": [{"name": "release:patch"}]},
            {"mergeCommit": {"oid": "b"}, "labels": [{"name": "release:minor"}]},
            {"mergeCommit": {"oid": "released"}, "labels": [{"name": "release:major"}]},
            {"mergeCommit": None, "labels": [{"name": "release:major"}]},
        ]

        select = release.select_pending_release_label
        self.assertEqual(select(merged_prs, {"a", "b", "c"}), "release:minor")
        self.assertEqual(select(merged_prs, {"c"}), "")

    def test_apply_release_plan_updates_pyproject_version(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            pyproject_path = Path(tmp_dir) / "pyproject.toml"
            pyproject_path.write_text(
                '[project]\nname = "kage-ai"\nversion = "1.2.3"\n',
                encoding="utf-8",
            )
            plan = release.build_release_plan(["release:patch"], pyproject_path)
            release.apply_release_plan(plan, pyproject_path)
            content = pyproject_path.read_text(encoding="utf-8")

        self.assertIn('version = "1.2.4"', content)


if __name__ == "__main__":
    unittest.main()
