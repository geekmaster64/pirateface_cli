"""Which changed files the packing lock refuses. That pf still packs the cases is the packing-lock workflow's job."""

import re
import unittest
from pathlib import Path

from tests.packing.lock import SPEC_TEXT, frozen_problems, locked_text

SPEC, CASES, SCRIPT = "docs/PACKING_SPEC.md", "tests/packing/v1.1.json", "tests/packing/lock.py"
GUARD, CI = ".github/workflows/packing-guard.yml", ".github/workflows/ci.yml"
BUMP = "@@ -1,3 +1,3 @@ x\n a\n-(`User-Agent: pirateface/0.3.17`).\n+(`User-Agent: pirateface/0.3.18`).\n b"


def changed(name, status="modified", patch="@@ -1 +1 @@\n-a\n+b", **more):
    return {"filename": name, "status": status, "patch": patch, "changes": 2, **more}


class FrozenFiles(unittest.TestCase):
    def test_refused(self):
        for file in (
            changed(CASES),
            changed(CASES, "removed"),
            changed("elsewhere.json", "renamed", previous_filename=CASES),
            changed(CASES, patch=None),
            changed(SCRIPT),
            changed(GUARD, "removed"),
            changed(SPEC),
            changed(SPEC, "removed", BUMP),
            changed(SPEC, patch=None),
            changed(SPEC, patch=BUMP + "\n-c\n+d"),
            changed(SPEC, patch="@@ -1,2 +1,2 @@\n-a\n b\n+a"),  # two lines swapped
            changed("docs/PACKING_SPEC_v1.2.md"),
            changed(CI, patch="@@ -1 +1,2 @@\n a\n+  packing-lock:"),
            changed(".github/workflows/new.yml", "added", "@@ -0,0 +1 @@\n+    name: packing-guard"),
            changed(CI, patch=None),
        ):
            with self.subTest(file=file):
                self.assertEqual(len(frozen_problems([file])), 1)

    def test_allowed(self):
        files = [
            changed(SPEC, patch=BUMP),
            changed("docs/PACKING_SPEC_v1.2.md", "added"),
            changed("tests/packing/v1.2.json", "added", None),
            changed(CI),
            changed("src/pirateface/_internal/skip.py"),
        ]
        self.assertEqual(frozen_problems(files), [])


class LockedSpecText(unittest.TestCase):
    def setUp(self):
        self.spec = Path(SPEC_TEXT[0]).read_text(encoding="utf-8")

    def test_current_spec_and_version_bump_only_pass(self):
        self.assertTrue(locked_text(self.spec))
        bumped, count = re.subn(r"User-Agent: pirateface/\d+(\.\d+)*", "User-Agent: pirateface/9.9.9", self.spec)
        self.assertEqual(count, 1)
        self.assertNotEqual(bumped, self.spec)
        self.assertTrue(locked_text(bumped))

    def test_edited_rule_word_or_user_agent_line_fails(self):
        ua_extra, count = re.subn(r"(User-Agent: pirateface/\d+(?:\.\d+)*`\))", r"\1 extra", self.spec)
        self.assertEqual(count, 1)
        for changed_spec in (
            self.spec.replace("id_rsa", "id_rsa|id_ed25519", 1),
            self.spec.replace("Help keep open-weight models free", "Help keep open-weight models public", 1),
            ua_extra,
        ):
            with self.subTest():
                self.assertFalse(locked_text(changed_spec))


if __name__ == "__main__":
    unittest.main()
