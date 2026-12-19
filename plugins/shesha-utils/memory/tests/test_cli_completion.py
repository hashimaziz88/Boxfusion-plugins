"""Item 12: tab completion for PowerShell, bash and zsh, generated from the parser so it cannot go stale."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from .test_cli import run
from shmem import cli

REVIEW_ACTIONS = ["list", "accept", "reject", "supersede", "move", "promote", "edit"]


def working(shell: str):
    """The full path of a shell that actually runs (on Windows, a bare `bash` can be the WSL stub), else None.
    Full paths matter: CreateProcess searches System32 before PATH."""
    path = shutil.which(shell)
    if not path:
        return None
    try:
        ok = subprocess.run([path, "-c", "echo ok"], capture_output=True, text=True, timeout=30).stdout.strip() == "ok"
    except (OSError, subprocess.SubprocessError):
        ok = False
    return path if ok else None


BASH, ZSH = working("bash"), working("zsh")


def script(shell: str) -> str:
    code, out, err = run(["completion", shell])
    assert code == 0, err
    return out


class TreeTests(unittest.TestCase):
    def setUp(self):
        self.tree = cli._command_tree(cli.build_parser())

    def test_every_command_and_nested_command(self):
        self.assertEqual(set(self.tree["sub"]), {n for n, _ in cli.REGISTRY})
        self.assertEqual(set(self.tree["sub"]["share"]["sub"]), {"status", "on", "off", "default", "terms", "check", "retract"})
        self.assertEqual(self.tree["sub"]["review"]["choices"], REVIEW_ACTIONS)
        self.assertEqual(set(self.tree["sub"]["sync"]["sub"]), {"push", "pull"})
        self.assertEqual(set(self.tree["sub"]["source"]["sub"]), {"refresh"})
        self.assertIn("decision", self.tree["sub"]["write"]["opts"]["--type"])
        self.assertIn("--check", self.tree["sub"]["findings"]["flags"])

    def test_vault_is_offered_once_at_the_top(self):
        self.assertIn("--vault", self.tree["flags"])
        self.assertNotIn("--vault", self.tree["sub"]["search"].get("flags", []))

    def test_scripts_name_everything(self):
        for shell in ("powershell", "bash", "zsh"):
            text = script(shell)
            self.assertTrue(text.isascii(), shell)
            for word in [n for n, _ in cli.REGISTRY] + REVIEW_ACTIONS + ["retract"]:
                self.assertIn(word, text, (shell, word))


class BashTests(unittest.TestCase):
    @unittest.skipUnless(BASH, "bash not installed")
    def test_bash_syntax_and_completions(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "c.sh"
            f.write_text(script("bash"), encoding="utf-8", newline="\n")
            self.assertEqual(subprocess.run([BASH, "-n", f.as_posix()], capture_output=True).returncode, 0)
            probe = (f"source '{f.as_posix()}'; t(){{ COMP_WORDS=(\"$@\"); COMP_CWORD=$((${{#COMP_WORDS[@]}}-1)); "
                     "_shmem; echo \"${COMPREPLY[*]}\"; }; "
                     "t shmem rev; t shmem share ''; t shmem write --type ''; t shmem --vault x sea; t shmem findings --ch")
            res = subprocess.run([BASH, "-c", probe], capture_output=True, text=True, timeout=60)
        lines = res.stdout.splitlines()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(lines[0], "review")
        self.assertEqual(set(lines[1].split()) & {"status", "on", "off", "retract"}, {"status", "on", "off", "retract"})
        self.assertIn("decision", lines[2].split())
        self.assertEqual(lines[3], "search")
        self.assertEqual(lines[4], "--check")


class ZshTests(unittest.TestCase):
    @unittest.skipUnless(ZSH, "zsh not installed")
    def test_zsh_syntax(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "c.zsh"
            f.write_text(script("zsh"), encoding="utf-8", newline="\n")
            self.assertEqual(subprocess.run([ZSH, "-n", f.as_posix()], capture_output=True).returncode, 0)

    def test_zsh_uses_the_bash_bridge(self):
        text = script("zsh")
        self.assertIn("bashcompinit", text)
        self.assertIn("complete -F _shmem shmem", text)


class PowerShellTests(unittest.TestCase):
    PS = shutil.which("powershell") or shutil.which("pwsh")

    @unittest.skipUnless(PS, "PowerShell not installed")
    def test_powershell_parses_and_completes(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "c.ps1"
            f.write_text(script("powershell"), encoding="ascii")
            cmd = (f"Invoke-Expression ([IO.File]::ReadAllText('{f}')); "
                   "foreach ($t in @('shmem rev', 'shmem share re', 'shmem write --type go', 'shmem --vault x sea', "
                   "'shmem findings --ch')) { $r = TabExpansion2 -inputScript $t -cursorColumn $t.Length; "
                   "(($r.CompletionMatches | ForEach-Object CompletionText) -join ' ') }")
            res = subprocess.run([self.PS, "-NoProfile", "-NonInteractive", "-Command", cmd],
                                 capture_output=True, text=True, timeout=120)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.splitlines(), ["review", "retract", "gotcha", "search", "--check"])


if __name__ == "__main__":
    unittest.main()
