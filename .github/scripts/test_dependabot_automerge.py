import copy
import json
import unittest
from unittest.mock import patch

import dependabot_automerge as merge


OLD = "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
NEW = "        uses: actions/checkout@abcdefabcdefabcdefabcdefabcdefabcdefabcd # v7.0.2"


def changed_file(old=OLD, new=NEW, **overrides):
    return {
        "filename": ".github/workflows/test.yml",
        "status": "modified",
        "patch": f"@@ -1,2 +1,2 @@\n-{old}\n+{new}\n context",
        "deletions": 1,
        "additions": 1,
        **overrides,
    }


def pull_request():
    return {
        "state": "open",
        "draft": False,
        "user": {"login": "dependabot[bot]"},
        "base": {"ref": "development", "sha": "base"},
        "head": {"sha": "head"},
        "changed_files": 1,
    }


class PatchTests(unittest.TestCase):
    def test_allowed_version_and_sha_updates(self):
        self.assertTrue(merge.eligible_patch(changed_file()))
        self.assertTrue(merge.eligible_patch(changed_file(
            "    - uses: 'owner/action/path@v1.2.3'",
            "    - uses: 'owner/action/path@v2.0.0-rc.1'",
        )))

    def test_rejects_non_version_changes(self):
        for file in (
            changed_file(new=NEW.replace("actions/checkout", "attacker/checkout")),
            changed_file(new=NEW.replace(" # v7.0.2", " # changed")),
            changed_file(new=NEW + " # extra"),
            changed_file(new=NEW.replace("        uses:", "      - uses:")),
            changed_file(new=NEW.replace("abcdefabcdefabcdefabcdefabcdefabcdefabcd", "main")),
            changed_file(filename=".github/dependabot.yaml"),
            changed_file(status="added"),
            changed_file(patch=None),
            changed_file(additions=2),
            changed_file(patch=f"@@ -1,2 +1,2 @@\n-{OLD}\n+{NEW}\n-run: echo safe\n+run: echo unsafe", deletions=2, additions=2),
        ):
            with self.subTest(file=file):
                self.assertFalse(merge.eligible_patch(file))


class MergeTests(unittest.TestCase):
    def setUp(self):
        self.pr = pull_request()
        self.api = patch.object(merge, "api", side_effect=[self.pr, copy.deepcopy(self.pr)]).start()
        self.files = patch.object(merge, "files_for_pr", return_value=[changed_file()]).start()
        self.checks = patch.object(merge, "checks_pass", return_value=True).start()
        self.gh = patch.object(merge, "gh").start()
        self.addCleanup(patch.stopall)

    def test_passing_checks_merge_exact_head(self):
        merge.process_pr("owner/repo", 1)
        self.assertEqual(self.gh.call_count, 1)
        self.assertIn("sha=head", self.gh.call_args.args)

    def test_checks_not_passing_does_not_merge(self):
        self.checks.return_value = False
        merge.process_pr("owner/repo", 1)
        self.gh.assert_not_called()

    def test_changed_head_or_base_is_not_merged(self):
        for field in ("head", "base"):
            with self.subTest(field=field):
                changed = copy.deepcopy(self.pr)
                changed[field]["sha"] = "different"
                self.api.side_effect = [self.pr, changed]
                self.gh.reset_mock()
                merge.process_pr("owner/repo", 1)
                self.gh.assert_not_called()

    def test_other_authors_targets_and_extra_changes_are_not_merged(self):
        for update in (
            {"user": {"login": "someone"}},
            {"base": {"ref": "feature", "sha": "base"}},
            {"draft": True},
            {"changed_files": 2},
        ):
            with self.subTest(update=update):
                pr = {**self.pr, **update}
                self.api.side_effect = [pr]
                self.gh.reset_mock()
                merge.process_pr("owner/repo", 1)
                self.gh.assert_not_called()


class ChecksTests(unittest.TestCase):
    def page(self, checks, head="head"):
        return {"data": {"repository": {"pullRequest": {"commits": {"nodes": [
            {"commit": {"oid": head, "statusCheckRollup": {"contexts": {"nodes": checks}}}}
        ]}}}}}

    def test_all_pages_and_check_types_must_pass(self):
        passing = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}
        status = {"__typename": "StatusContext", "state": "SUCCESS"}
        with patch.object(merge, "gh") as gh:
            for pages, expected in (
                ([self.page([passing]), self.page([status])], True),
                ([self.page([])], False),
                ([self.page([passing], head="different")], False),
                ([self.page([passing]), self.page([{**status, "state": "FAILURE"}])], False),
                ([self.page([{**passing, "conclusion": "SKIPPED"}])], False),
                ([self.page([{**passing, "status": "IN_PROGRESS", "conclusion": None}])], False),
            ):
                with self.subTest(pages=pages):
                    gh.return_value.stdout = json.dumps(pages)
                    self.assertEqual(merge.checks_pass("owner/repo", 1, "head"), expected)


if __name__ == "__main__":
    unittest.main()
