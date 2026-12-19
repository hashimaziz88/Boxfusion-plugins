import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import config
from shmem.project_resolver import resolve


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                        "GIT_COMMITTER_EMAIL": "t@t"})


class ResolverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.main = self.base / "LakeSideCRM"
        (self.main / "backend" / "src").mkdir(parents=True)
        git(self.main, "init", "-q", "-b", "main")
        (self.main / "a.txt").write_text("x")
        git(self.main, "add", "a.txt")
        git(self.main, "commit", "-q", "-m", "init")
        self.wt = self.base / "lakesidecrm-wt-123"
        git(self.main, "worktree", "add", "-q", str(self.wt), "-b", "feat")
        (self.wt / "deep" / "dir").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def test_main_checkout(self):
        r = resolve(self.main / "backend" / "src")
        self.assertEqual(r.name, "lakesidecrm")
        self.assertFalse(r.is_worktree)

    def test_worktree_resolves_to_the_same_project(self):
        r = resolve(self.wt / "deep" / "dir")
        self.assertEqual(r.name, "lakesidecrm")
        self.assertTrue(r.is_worktree)
        self.assertEqual(Path(r.root).resolve(), self.main.resolve())

    def test_not_a_repo_gives_none(self):
        self.assertIsNone(resolve(self.base))


class ConfigTests(unittest.TestCase):
    def test_env_parsing_and_defaults(self):
        env = {"CLAUDE_PLUGIN_OPTION_MEMORY_ENABLED": "true", "CLAUDE_PLUGIN_OPTION_VAULT_PATH": "C:/v",
               "CLAUDE_PLUGIN_OPTION_AUTO_EXTRACT": "false"}
        s = config.load(env=env)
        self.assertTrue(s.memory_enabled)
        self.assertFalse(s.auto_extract)
        self.assertTrue(s.prompt_recall)
        self.assertEqual(s.hub_url, "http://localhost:21021")
        self.assertEqual(str(s.vault_path).replace("\\", "/"), "C:/v")

    def test_off_by_default(self):
        s = config.load(env={})
        self.assertFalse(s.memory_enabled)
        self.assertIsNone(s.vault_path)

    def test_child_flag(self):
        self.assertTrue(config.is_child({"SHMEM_CHILD": "1"}))
        self.assertFalse(config.is_child({}))


if __name__ == "__main__":
    unittest.main()
