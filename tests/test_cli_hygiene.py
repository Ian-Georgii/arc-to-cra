"""The entry point under python3 -I, Python 3.8 syntax, and a scrub of the whole repository."""

import ast
import os
import re
import shutil
import subprocess
import sys
import unittest

from tests import helpers as h

REPO = h.ROOT
PKG = os.path.join(REPO, "arc2cra")


def repo_files():
    for dirpath, dirnames, filenames in os.walk(REPO):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for f in filenames:
            yield os.path.join(dirpath, f)


class EntryPoint(unittest.TestCase):
    def run_tool(self, python, *args):
        return subprocess.run([python, "-I", "-B", PKG] + list(args), stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=h.FIXTURES, timeout=120)

    def test_folder_runs_under_isolated_python(self):
        r = self.run_tool(sys.executable, "--version")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(b"arc2cra", r.stdout)
        r = self.run_tool(sys.executable, "--help")
        for cmd in (b"doctor", b"copy", b"check", b"recheck", b"undo"):
            self.assertIn(cmd, r.stdout)
        self.assertEqual(self.run_tool(sys.executable, "no-such-command").returncode, 2)
        self.assertEqual(self.run_tool(sys.executable).returncode, 2)

    @unittest.skipUnless(os.path.isfile("/usr/bin/python3"), "no system python3")
    def test_system_python(self):
        r = self.run_tool("/usr/bin/python3", "--help")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_package_folder_does_not_shadow_the_standard_library(self):
        code = ("import runpy, sys; sys.argv = ['arc2cra', '--version']; "
                "runpy.run_path(%r, run_name='__main__')" % PKG)
        r = subprocess.run([sys.executable, "-I", "-B", "-c",
                            code + "; import copy; print(copy.__file__)"], stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=60)
        self.assertNotIn(PKG.encode(), r.stdout.split(b"\n")[-2] if r.stdout.count(b"\n") > 1 else b"")


class Python38(unittest.TestCase):
    NEWER = re.compile(r"\.removeprefix\(|\.removesuffix\(|\.is_relative_to\(|functools\.cache\b|zoneinfo|"
                       r"\bmatch .*:\s*$|ExceptionGroup|\btomllib\b")

    def test_every_module_parses_as_python_38(self):
        for path in repo_files():
            if not path.endswith(".py"):
                continue
            check_names = os.path.abspath(path) != os.path.abspath(__file__)
            with open(path, encoding="utf-8") as f:
                src = f.read()
            ast.parse(src, filename=path, feature_version=(3, 8))
            for n, line in enumerate(src.splitlines(), 1):
                if check_names and self.NEWER.search(line) and "noqa: py38" not in line:
                    self.fail("%s:%d uses something newer than Python 3.8" % (os.path.relpath(path, REPO), n))


def author():
    """The author's name as LICENSE gives it. The tests read it from there, so no test file holds it."""
    with open(os.path.join(REPO, "LICENSE"), encoding="utf-8") as f:
        m = re.search(r"^Copyright \(c\) 2026 (.+)$", f.read(), re.M)
    return m.group(1).strip() if m else ""


class Scrub(unittest.TestCase):
    """No personal data: no home folder paths, no e-mail addresses, and the author's name only in LICENSE and
    README.md."""

    HOME_PATH = re.compile(r"/Us" + r"ers/[A-Za-z]|/ho" + r"me/[a-z]+/")
    EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")

    def test_no_personal_data(self):
        name = author()
        self.assertTrue(name, "LICENSE has no copyright line")
        # The full name, and the family name alone (the part that identifies), in any letter case.
        needles = {name.lower(), name.split()[-1].lower()}
        for path in repo_files():
            rel = os.path.relpath(path, REPO)
            with open(path, "rb") as f:
                text = f.read().decode("utf-8", "replace")
            if self.HOME_PATH.search(text):
                self.fail("%s holds a home folder path" % rel)
            if any(n in text.lower() for n in needles) and rel not in ("LICENSE", "README.md"):
                self.fail("%s names the author" % rel)
            if self.EMAIL.search(text):
                self.fail("%s holds an e-mail address" % rel)

    def test_no_stray_files(self):
        for path in repo_files():
            name = os.path.basename(path)
            self.assertNotEqual(name, ".DS_Store")
            self.assertFalse(name.endswith((".sqlite", ".db", ".log", ".corrupt")), name)
        self.assertFalse(os.path.isdir(os.path.join(REPO, "tests", "swift")))

    # The clone address of this repository itself, in the README's "Get it" step.
    OWN_REPO = re.compile(r"https://github\.com/[A-Za-z0-9-]+/arc-to-cra(\.git)?")

    def test_docs(self):
        """The README, the guide and the skill keep the fixed wording, link only to Cra's repository (and the README
        to this repository's own clone address), use no em dash, and never name the author outside the README."""
        docs = {}
        for rel in ("README.md", os.path.join("docs", "GUIDE.md"), os.path.join("skill", "arc2cra", "SKILL.md")):
            with open(os.path.join(REPO, rel), encoding="utf-8") as f:
                docs[rel] = f.read()
        readme, guide = docs["README.md"], docs[os.path.join("docs", "GUIDE.md")]
        skill = docs[os.path.join("skill", "arc2cra", "SKILL.md")]
        for needle in ("Tested with Cra 0.1.71, 1.0.0 and 1.0.1. Refuses safely on anything else. Updates are best "
                       "effort; pull requests welcome.",
                       "not affiliated with The Browser Company or Cra",
                       "optional, cosmetic (shows on the History page only)",
                       "cp -R skill/arc2cra ~/.claude/skills/"):
            self.assertIn(needle, readme)
            self.assertIn(needle, guide)
        self.assertIn("(docs/GUIDE.md)", readme)
        self.assertTrue(skill.startswith("---\nname: arc2cra\ndescription: "))
        self.assertIn("optional, cosmetic (shows on the History page only)", skill)
        family = author().split()[-1].lower()
        for rel, text in docs.items():
            self.assertNotIn("—", text, "%s uses an em dash" % rel)
            for url in re.findall(r"https?://[^\s)\]>`\"']+", text):
                ok = url.startswith("https://github.com/VictorKildahl/cra") or (
                    rel == "README.md" and self.OWN_REPO.fullmatch(url))
                self.assertTrue(ok, "%s links to %s" % (rel, url))
            if rel != "README.md":
                self.assertNotIn(family, text.lower(), "%s names the author" % rel)
            # Every relative link points at a file that is there, seen from the document's own folder.
            for target in re.findall(r"\]\(([^)#\s]+)(?:#[^)]*)?\)", text):
                if "://" in target:
                    continue
                path = os.path.normpath(os.path.join(REPO, os.path.dirname(rel), target))
                self.assertTrue(os.path.exists(path), "%s links to a missing %s" % (rel, target))

    def test_notices(self):
        name = author()
        self.assertTrue(name and len(name.split()) >= 2, "LICENSE needs a 'Copyright (c) 2026 <full name>' line")
        family = name.split()[-1].lower()
        with open(os.path.join(REPO, "LICENSE"), encoding="utf-8") as f:
            text = f.read()
        self.assertTrue(text.startswith("MIT License\n"))
        self.assertEqual(text.lower().count(family), 1)                       # the copyright line only
        with open(os.path.join(REPO, "README.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("- Written by %s." % name, text.splitlines())             # the README credit
        self.assertEqual(text.lower().count(family), 1)                       # and nowhere else in it
        with open(os.path.join(REPO, "THIRD_PARTY_NOTICES.md")) as f:
            text = f.read()
        for needle in ("The Chromium Authors", "Victor Kildahl"):
            self.assertIn(needle, text)
        # Each Chromium schema file points at its licence itself, and the notices name each one.
        for name in ("arc_history_schema.sql", "cra_history_schema.sql", "arc_favicons_schema.sql",
                     "cra_favicons_schema.sql"):
            self.assertIn("`%s`" % name, text)
            with open(os.path.join(h.FIXTURES, name), encoding="utf-8") as f:
                head = f.read().splitlines()[:2]
            self.assertIn("-- Chromium's schema text (BSD-3-Clause, The Chromium Authors); licence in "
                          "THIRD_PARTY_NOTICES.md.", head, name)


if __name__ == "__main__":
    unittest.main()
