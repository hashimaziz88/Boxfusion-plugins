"""Item 11: one colour rule in term.py, used by status and findings."""
import io
import os
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from .test_cli import FixtureCase, MEMORY
from shmem import findings, status, term
from shmem.api import Engine


class FakeTty(io.StringIO):
    def isatty(self):
        return True


def env_without(*keys, **extra):
    env = {k: v for k, v in os.environ.items() if k not in keys}
    env.update(extra)
    return mock.patch.dict(os.environ, env, clear=True)


class ColourRuleTests(unittest.TestCase):
    KEYS = ("NO_COLOR", "FORCE_COLOR", "TERM")

    def test_the_order_of_the_rule(self):
        with env_without(*self.KEYS, NO_COLOR="1"):
            self.assertFalse(term.color_enabled(FakeTty()))
        with env_without(*self.KEYS, FORCE_COLOR="1"):
            self.assertTrue(term.color_enabled(io.StringIO()))
            self.assertFalse(term.color_enabled(io.StringIO(), no_color=True))  # the flag beats everything
        with env_without(*self.KEYS, TERM="dumb"):
            self.assertFalse(term.color_enabled(FakeTty()))
        with env_without(*self.KEYS):
            self.assertFalse(term.color_enabled(io.StringIO()))  # a pipe or a file: never colour

    def test_paint(self):
        self.assertEqual(term.paint("x", "bold", False), "x")
        self.assertEqual(term.paint("x", "bold", True), "\033[1mx\033[0m")
        self.assertEqual(term.paint("x", "38;5;208", True), "\033[38;5;208mx\033[0m")  # a raw SGR code passes through

    def test_no_console_spawning(self):
        hits = [f.name for f in (MEMORY / "engine" / "shmem").glob("*.py") if "os.system(" in f.read_text(encoding="utf-8")]
        self.assertLessEqual(len(hits), 1)
        self.assertTrue(set(hits) <= {"term.py"})


class StatusRenderTests(unittest.TestCase):
    INFO = {"engine": "shmem 1.0", "vault": "C:/v", "notes": "3 (2 accepted, 1 inbox)"}

    @staticmethod
    def _before(info: dict, color: bool) -> str:
        """status.render as it was before term.paint (the oracle for byte-identical output)."""
        c = (lambda code, t: f"\033[{code}m{t}\033[0m") if color else (lambda code, t: t)
        title = f"{os.environ.get('USERNAME') or os.environ.get('USER') or 'you'}@shmem"
        right = [c("1;38;5;208", title), "-" * len(title)]
        right += [f"{c('1;38;5;208', k)}: {v}" for k, v in info.items()]
        right += ["", "".join(c(f"4{i}", "   ") for i in range(8))]
        width = max(len(line) for line in status.LOGO)
        out = []
        for i in range(max(len(status.LOGO), len(right))):
            logo = status.LOGO[i] if i < len(status.LOGO) else ""
            out.append(c("38;5;208", logo.ljust(width)) + "   " + (right[i] if i < len(right) else ""))
        return "\n".join(line.rstrip() for line in out)

    def test_render_is_byte_identical(self):
        for color in (False, True):
            self.assertEqual(status.render(self.INFO, color), self._before(self.INFO, color), color)
        self.assertNotIn("\033", status.render(self.INFO, False))


class FindingsColourTests(FixtureCase):
    def test_findings_text_colour_only_when_asked(self):
        with Engine(self.v) as eng:
            data = findings.collect(eng)
        plain = findings.text(data, color=False)
        self.assertNotIn("\033", plain)
        coloured = findings.text(data, color=True)
        self.assertIn("\033[1;33mInbox: 2 note(s) waiting for review\033[0m", coloured)  # needs you: warning colour
        self.assertIn("\033[1mOverwrite risks: 0", coloured)  # nothing to do: just bold

    def test_limit_flag(self):
        code, out, _ = self.main("findings", "--limit", "1", "--no-color")
        self.assertEqual(code, 0)
        self.assertIn("... 1 more: `shmem review list`", out)

    def test_piped_findings_has_no_escape_codes(self):
        code, out, _ = self.main("findings")
        self.assertEqual(code, 0)
        self.assertNotIn("\033", out)


if __name__ == "__main__":
    unittest.main()
