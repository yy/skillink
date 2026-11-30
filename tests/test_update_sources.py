"""Exercise source fetch/review and apply updates using local Git remotes."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location(
    "update_sources", Path(__file__).resolve().parents[1] / "bin/update_sources.py"
)
updater = importlib.util.module_from_spec(SPEC)
with patch.object(
    sys, "path", [str(Path(__file__).resolve().parents[1] / "bin"), *sys.path]
):
    SPEC.loader.exec_module(updater)


class UpdateTests(unittest.TestCase):
    def git(self, root, *args):
        return subprocess.run(
            ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.remote = self.root / "remote.git"
        self.git(self.root, "init", "--bare", str(self.remote))
        self.author = self.root / "author"
        self.git(self.root, "clone", str(self.remote), str(self.author))
        self.commit(self.author, "initial")
        self.git(self.author, "push", "-u", "origin", "HEAD")
        self.checkout = self.root / "checkout"
        self.git(self.root, "clone", str(self.remote), str(self.checkout))
        self.manifest = self.root / "skills.toml"
        self.manifest.write_text(
            'format_version = 1\n[sources]\none = "checkout"\ntwo = "checkout"\n'
        )

    def commit(self, root, content):
        (root / "tracked.txt").write_text(content)
        self.git(root, "add", "tracked.txt")
        self.git(
            root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-m",
            content,
        )

    def update(self, **kwargs):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            result = updater.update(self.manifest, **kwargs)
        return result, output.getvalue()

    def test_dry_run_fetch_review_diff_and_apply(self):
        self.commit(self.author, "upstream")
        self.git(self.author, "push")
        before = self.git(self.checkout, "rev-parse", "HEAD")
        # Dry-run makes no network fetch and does not touch HEAD.
        result, output = self.update(dry_run=True)
        self.assertEqual(result, 0)
        self.assertEqual(output.count("WOULD FETCH"), 1)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), before)
        self.assertFalse((self.checkout / ".git/FETCH_HEAD").exists())
        # Default mode fetches and summarizes incoming commits without moving HEAD.
        result, output = self.update()
        self.assertEqual(result, 0)
        self.assertEqual(output.count("PENDING"), 1)
        self.assertIn("1 incoming commit", output)
        self.assertIn("tracked.txt", output)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), before)
        self.assertEqual((self.checkout / "tracked.txt").read_text(), "initial")
        # --diff shows incoming file diffs while still leaving working tree untouched.
        result, output = self.update(show_diff=True)
        self.assertEqual(result, 0)
        self.assertIn("+upstream", output)
        self.assertEqual((self.checkout / "tracked.txt").read_text(), "initial")
        # --apply fast-forwards the checkout.
        result, output = self.update(apply=True)
        self.assertEqual(result, 0)
        self.assertEqual(output.count("UPDATED"), 1)
        self.assertEqual((self.checkout / "tracked.txt").read_text(), "upstream")
        # Subsequent fetch reports up to date.
        result, output = self.update()
        self.assertEqual(result, 0)
        self.assertIn("UP TO DATE", output)

    def test_dirty_and_diverged_repositories_preserve_work(self):
        (self.checkout / "tracked.txt").write_text("local work")
        result, output = self.update(apply=True)
        self.assertEqual(result, 1)
        self.assertIn("local changes", output)
        self.assertEqual((self.checkout / "tracked.txt").read_text(), "local work")
        self.commit(self.checkout, "local commit")
        before = self.git(self.checkout, "rev-parse", "HEAD")
        self.commit(self.author, "upstream commit")
        self.git(self.author, "push")
        # Fetch mode detects divergence cleanly.
        result, output = self.update()
        self.assertEqual(result, 1)
        self.assertIn("DIVERGED", output)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), before)
        # Apply mode also refuses non-fast-forward merges.
        result, output = self.update(apply=True)
        self.assertEqual(result, 1)
        self.assertIn("FAILED", output)
        self.assertEqual(self.git(self.checkout, "rev-parse", "HEAD"), before)
        self.assertEqual((self.checkout / "tracked.txt").read_text(), "local commit")

    def test_missing_source_does_not_block_other_sources(self):
        with self.manifest.open("a") as stream:
            stream.write('missing = "missing"\n')
        result, output = self.update(apply=True)
        self.assertEqual(result, 1)
        self.assertIn("SKIP missing", output)
        self.assertIn("UPDATED one, two", output)

    def commit_files(self, root, files, message):
        for name, content in files.items():
            path = root / name
            if content is None:
                self.git(root, "rm", "-q", name)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            self.git(root, "add", name)
        self.git(
            root,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            message,
        )

    def test_pending_and_applied_changes_name_affected_profiles(self):
        skill = "---\nname: {0}\ndescription: Test\n---\nRun.\n"
        self.commit_files(
            self.author,
            {
                "skills/alpha/SKILL.md": skill.format("alpha"),
                "skills/gamma/SKILL.md": skill.format("gamma"),
                "skills/README.md": "index",
            },
            "skills",
        )
        self.git(self.author, "push", "-q")
        self.git(self.checkout, "pull", "-q", "--ff-only")
        self.manifest.write_text(
            'format_version = 1\n[sources]\nteam = "checkout/skills"\n'
            '[profiles.all]\ntarget = "a"\ninclude = ["team/*"]\n'
            'exclude = ["team/gamma"]\n'
            '[profiles.pick]\ntarget = "b"\ninclude = ["team/alpha"]\n'
        )
        self.commit_files(
            self.author,
            {
                "skills/alpha/SKILL.md": skill.format("alpha") + "More.\n",
                "skills/beta/SKILL.md": skill.format("beta"),
                "skills/beta/run.sh": "echo hi\n",
                "skills/gamma/SKILL.md": None,
                "skills/README.md": "new index",
                "skills/notes/todo.txt": "not a skill",
                "tracked.txt": "outside the source",
            },
            "upstream skills",
        )
        self.git(self.author, "push", "-q")
        expected = [
            "  team/alpha -> all, pick",
            "  team/beta (new) -> all",
            "  team/gamma (removed) -> no profiles",
        ]
        for kwargs in ({}, {"apply": True}):
            with self.subTest(**kwargs):
                result, output = self.update(**kwargs)
                self.assertEqual(result, 0)
                lines = [line for line in output.splitlines() if " -> " in line]
                self.assertEqual(lines, expected)
                self.assertNotIn("notes", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
