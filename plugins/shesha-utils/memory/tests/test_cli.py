"""The command line: crash-proof output, one vault check, index-backed reads, review validation, search text,
bare `shmem`, grouped help and did-you-mean, and --json for get and review list. Every test uses a temp vault."""
import contextlib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from . import cli_fixture
import shmem
from shmem import brief, cli, config, findings, frontmatter, term
from shmem.api import Engine

GOLDEN = Path(__file__).parent / "fixtures" / "cli"
MEMORY = Path(__file__).resolve().parents[1]


def run(argv, stdin=None):
    """main(argv) -> (code, stdout, stderr). SystemExit (argparse) is returned as its code."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(argv)
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue(), err.getvalue()


@contextlib.contextmanager
def no_configured_vault():
    """No SHMEM_VAULT, no plugin option and no ~/.shmem/config.json: the real vault can never be reached."""
    env = {k: v for k, v in os.environ.items() if k not in ("SHMEM_VAULT", "CLAUDE_PLUGIN_OPTION_VAULT_PATH")}
    with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(config, "user_config", return_value={}):
        yield


class FixtureCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.v = cli_fixture.build(Path(self.tmp.name) / "v")
        with Engine(self.v) as eng:
            eng.index.rebuild()
        self.vault = str(self.v)

    def tearDown(self):
        self.tmp.cleanup()

    def main(self, *argv):
        return run(["--vault", self.vault, *argv])


class CrashProofOutputTests(FixtureCase):
    """Item 1: UTF-8 on pipes, one-line errors, exit codes."""

    def _piped(self, *argv, setup=True):
        raw = io.BytesIO()
        pipe = io.TextIOWrapper(raw, encoding="cp1252")  # not a tty: what Bash or a redirect gives Python on Windows
        err = io.StringIO()
        patches = [mock.patch.object(sys, "stdout", pipe), contextlib.redirect_stderr(err)]
        if not setup:
            patches.append(mock.patch.object(term, "setup_streams", lambda: None))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            code = cli.main(["--vault", self.vault, *argv])
            pipe.flush()
        return code, raw.getvalue(), err.getvalue()

    def test_non_ascii_notes_survive_a_cp1252_pipe(self):
        for argv in (["search", "Unicode", "--all"], ["findings"], ["load", "--project", "alpha"],
                     ["get", "n-20260102-aaa001"], ["review", "list"]):
            code, data, err = self._piped(*argv)
            self.assertEqual(code, 0, (argv, err))
            text = data.decode("utf-8")  # raises if it is not UTF-8
            self.assertIn("\u2713", text, argv)

    def test_without_the_stream_fix_the_same_command_fails(self):
        code, _, err = self._piped("get", "n-20260102-aaa001", setup=False)  # the bug this item fixes
        self.assertEqual(code, term.EXIT_FAIL)
        self.assertIn("UnicodeEncodeError", err)

    def test_ctrl_c_and_unexpected_errors_are_one_line(self):
        with mock.patch.object(cli, "cmd_search", side_effect=KeyboardInterrupt):
            code, _, err = self.main("search", "x")
        self.assertEqual((code, err.strip()), (130, "stopped"))
        with mock.patch.object(cli, "cmd_search", side_effect=RuntimeError("boom")):
            code, _, err = self.main("search", "x")
        self.assertEqual(code, 1)
        self.assertIn("SHMEM_DEBUG", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(len(err.strip().splitlines()), 1)

    def test_shmem_debug_shows_the_real_error(self):
        with mock.patch.dict(os.environ, {"SHMEM_DEBUG": "1"}), \
                mock.patch.object(cli, "cmd_search", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                cli.main(["--vault", self.vault, "search", "x"])

    def test_broken_pipe_exits_quietly(self):
        with mock.patch.object(cli, "cmd_search", side_effect=BrokenPipeError):
            code, _, err = self.main("search", "x")
        self.assertEqual((code, err), (0, ""))

    def test_port_in_use_is_one_line_with_the_next_port(self):
        for exc in (OSError(10048, "in use"), OSError(98, "in use"), OSError(48, "in use")):
            with mock.patch.object(cli.view, "serve", side_effect=exc):
                code, _, err = self.main("view", "--serve", "8767")
            self.assertEqual(code, 1)
            self.assertIn("in use", err)
            self.assertIn("--serve 8768", err)

    def test_a_real_busy_port_is_refused(self):
        """A real listener holding the port with SO_REUSEADDR, as a running `shmem view --serve` does. On Windows that
        option used to let a second server bind the same port silently. An ephemeral port: never the owner's 8765."""
        holder = socket.socket()
        holder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        port = holder.getsockname()[1]
        try:
            with mock.patch.object(cli.webbrowser, "open") as opened:
                code, _, err = self.main("view", "--open", "--serve", str(port))
        finally:
            holder.close()
        self.assertEqual(code, 1, err)
        self.assertIn(f"port {port} is in use", err)
        opened.assert_not_called()  # the browser never opens onto a port that failed to bind

    def test_a_reader_that_leaves_the_pipe_early(self):
        """`shmem get <big note> | head -c 1`: exit 0 and no 'Exception ignored' noise (Windows reports EINVAL)."""
        big = self.v / "projects" / "alpha" / "rules" / "big.md"
        big.write_text(frontmatter.dump({"id": "n-20260108-big001", "title": "Big", "type": "rule", "project": "alpha",
                                         "status": "accepted", "source": "manual"}, "word " * 400000), encoding="utf-8")
        proc = subprocess.Popen([sys.executable, str(MEMORY / "shmem.py"), "--vault", self.vault, "get", "n-20260108-big001"],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        proc.stdout.read(1)
        proc.stdout.close()
        err = proc.stderr.read().decode("utf-8", "replace")
        proc.stderr.close()
        self.assertEqual(proc.wait(timeout=60), 0, err)
        self.assertNotIn("Exception ignored", err)
        self.assertNotIn("Traceback", err)

    def test_exit_codes_keep_their_numbers(self):
        self.assertEqual((term.EXIT_OK, term.EXIT_FAIL, term.EXIT_USAGE, term.EXIT_INTERRUPTED), (0, 1, 2, 130))


class RequireVaultTests(unittest.TestCase):
    """Item 3: one vault check for every command, and a mistyped path is refused, never created."""
    COMMANDS = (["search", "x"], ["findings"], ["share", "status"], ["config"], ["review", "list"], ["observations"],
                ["tokens"], ["load", "--project", "a"], ["get", "x"], ["open", "x"], ["index"], ["graph", "refresh"],
                ["brief", "--project", "a"], ["write", "--type", "rule", "--title", "t", "--body", "b"],
                ["sync", "push", "--dry-run"], ["migrate", "--dry-run"], ["extract", "--catch-up"],
                ["source", "refresh", "--dry-run"], ["packages", "refresh"], ["view"])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_missing_folder_is_refused_and_not_created(self):
        nope = self.root / "nope"
        for argv in self.COMMANDS:
            code, _, err = run(["--vault", str(nope), *argv])
            self.assertEqual(code, 2, argv)
            self.assertIn("shmem init", err, argv)
            self.assertFalse(nope.exists(), argv)

    def test_a_real_folder_without_shmem_gets_nothing_created(self):
        plain = self.root / "plain"
        plain.mkdir()
        for argv in self.COMMANDS:
            code, _, err = run(["--vault", str(plain), *argv])
            self.assertEqual(code, 2, argv)
            self.assertIn("No shmem vault at", err)
        self.assertEqual(list(plain.iterdir()), [])

    def test_init_still_creates_and_then_commands_work(self):
        v = self.root / "new"
        self.assertEqual(run(["--vault", str(v), "init"])[0], 0)
        self.assertEqual(run(["--vault", str(v), "search", "anything"])[0], 0)

    def test_no_vault_anywhere(self):
        with no_configured_vault():
            code, _, err = run(["search", "x"])
        self.assertEqual(code, 2)
        self.assertIn("No vault configured", err)

    def test_status_and_doctor_report_instead_of_failing(self):
        plain = self.root / "plain"
        plain.mkdir()
        code, out, _ = run(["--vault", str(plain), "status", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("not a shmem vault", json.loads(out)["vault"])
        code, out, _ = run(["--vault", str(plain), "doctor", "--json"])
        self.assertEqual(code, 1)
        self.assertIn("not a shmem vault", [r for r in json.loads(out) if r["check"] == "vault"][0]["detail"])
        self.assertEqual(list(plain.iterdir()), [])  # neither creates .shmem/ in a plain folder any more

    def test_the_message_has_one_home(self):
        hits = []
        for folder in (MEMORY / "engine", MEMORY / "adapters"):
            for f in folder.rglob("*.py"):
                if "No vault configured" in f.read_text(encoding="utf-8"):
                    hits.append(f.relative_to(MEMORY).as_posix())
        self.assertEqual(hits, ["engine/shmem/config.py"])


class IndexReadTests(FixtureCase):
    """Item 4: load, review list and findings read the index, kept fresh by a stat walk; output is unchanged."""
    GOLDENS = (("load_alpha.txt", ["load", "--project", "alpha"]),
               ("load_alpha_limit1.txt", ["load", "--project", "alpha", "--limit", "1", "--chars", "40"]),
               ("load_none.txt", ["load", "--project", "gamma"]),
               ("review_list.txt", ["review", "list"]),
               ("review_list_alpha.txt", ["review", "list", "--project", "alpha"]),
               ("findings.txt", ["findings", "--no-color"]),
               ("findings.json", ["findings", "--json"]))

    def test_output_is_byte_identical_to_the_file_walk_version(self):
        for name, argv in self.GOLDENS:
            code, out, err = self.main(*argv)
            self.assertEqual(code, 0, err)
            self.assertEqual(out, (GOLDEN / name).read_text(encoding="utf-8"), name)
        code, out, _ = self.main("load", "--cwd", self.tmp.name)  # not inside a repo: every project
        self.assertEqual(out, (GOLDEN / "load_all.txt").read_text(encoding="utf-8"))

    @staticmethod
    def _oracle(eng, project, limit):
        """The selection `load` made before, from the files."""
        mods = {m["module"] for m in eng.index.pins_for_project(project)} if project else set()
        shown = {}
        for n in eng.vault.iter_notes():
            if n.status != "accepted" or n.generated:
                continue
            if project and n.project != project and not (not n.project and mods.intersection(n.modules)):
                continue
            shown.setdefault(n.type, []).append(n)
        return {t: (len(shown[t]), [n.id for n in sorted(shown[t], key=lambda x: x.updated, reverse=True)[:limit]])
                for t in sorted(shown)}

    def test_load_scope_matches_the_file_walk(self):
        with Engine(self.v) as eng:
            for project in ("alpha", "beta", None, "gamma"):
                for limit in (1, 2, 15):
                    got = {t: (g["total"], [r["id"] for r in g["notes"]])
                           for t, g in brief.load_scope(eng.index, project, limit).items()}
                    self.assertEqual(got, self._oracle(eng, project, limit), (project, limit))

    def test_an_obsidian_edit_shows_without_shmem_index(self):
        p = self.v / "inbox" / "first.md"
        meta, body = frontmatter.parse(p.read_text(encoding="utf-8"))
        meta["status"] = "accepted"
        moved = self.v / "projects" / "alpha" / "gotchas" / "accepted-by-hand.md"
        moved.write_text(frontmatter.dump(meta, body), encoding="utf-8")
        p.unlink()
        later = time.time() + 5
        os.utime(moved, (later, later))
        code, out, _ = self.main("load", "--project", "alpha")
        self.assertEqual(code, 0)
        self.assertIn("Inbox one", out)
        self.assertNotIn("Inbox one", self.main("review", "list")[1])

    def test_no_rebuild_when_nothing_changed(self):
        with Engine(self.v) as eng:
            self.assertFalse(eng.ensure_fresh_index())

    def test_hooks_never_pay_for_the_freshness_walk(self):
        self.assertNotIn("ensure_fresh_index", (MEMORY / "adapters" / "hook.py").read_text(encoding="utf-8"))


class ReviewArgumentTests(FixtureCase):
    """Item 5: a review command line is checked before the engine is opened."""

    def test_missing_id_and_flags(self):
        code, _, err = self.main("review", "accept")
        self.assertEqual(code, 2)
        self.assertIn("needs a note id", err)
        code, _, err = self.main("review", "supersede", "n-20260106-bbb001")
        self.assertEqual(code, 2)
        self.assertIn("--by", err)
        code, _, err = self.main("review", "move", "n-20260106-bbb001")
        self.assertEqual(code, 2)
        self.assertIn("--module", err)

    def test_edit_with_nothing_to_change_leaves_the_file_alone(self):
        p = self.v / "inbox" / "first.md"
        before = p.read_bytes()
        code, _, err = self.main("review", "edit", "n-20260106-bbb001")
        self.assertEqual(code, 2)
        self.assertIn("needs --title or --body", err)
        self.assertEqual(p.read_bytes(), before)

    def test_unknown_id_is_still_exit_1(self):
        self.assertEqual(self.main("review", "accept", "n-missing")[0], 1)


class SearchTextTests(FixtureCase):
    """Item 6: readable search output, and a visible fallback from hybrid to full-text."""

    def test_format_hits_fits_the_width(self):
        rows = [{"id": "n-20260101-abc123", "type": "gotcha", "title": "A very long title " * 6, "project": "alpha",
                 "status": "accepted", "snippet": "word " * 80},
                {"id": "n-20260101-abc124", "type": "rule", "title": "Short", "project": "", "status": "inbox",
                 "snippet": "x"}]
        lines = cli.format_hits(rows, "subform", "full-text", width=60)
        self.assertTrue(all(len(line) <= 60 for line in lines), lines)
        self.assertIn("2 result(s)", lines[0])
        self.assertIn("shmem get", lines[-1])
        self.assertTrue(any("[inbox]" in line and "(shared)" in line for line in lines))

    def test_no_hits_say_what_to_try(self):
        self.assertIn("--all", " ".join(cli.format_hits([], "nothing", "full-text")))
        self.assertIn("fewer or different words", " ".join(cli.format_hits([], "x", "full-text", searched_all=True)))
        code, out, _ = self.main("search", "zzqqxx")
        self.assertEqual(code, 0)
        self.assertIn("No accepted notes match", out)

    def test_hybrid_fallback_is_announced(self):
        config.set_vault_setting(self.v, "retrieval_mode", "hybrid")
        with mock.patch.dict(sys.modules, {"shmem_vector": None}):
            code, out, err = self.main("search", "arrow")
        self.assertEqual(code, 0)
        self.assertIn("used full-text", err)
        self.assertIn("(full-text)", out)

    def test_json_rows_are_unchanged(self):
        code, out, _ = self.main("search", "arrow", "--json")
        rows = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(set(rows[0]), {"id", "title", "type", "project", "status", "snippet", "score"})


class HomeAndVersionTests(FixtureCase):
    """Item 7: bare `shmem` is a short overview; --version comes from __version__."""

    def test_bare_shmem(self):
        code, out, _ = run(["--vault", self.vault])
        self.assertEqual(code, 0)
        self.assertIn("Most useful", out)
        self.assertIn("shmem findings", out)
        self.assertIn("Inbox needs you: 2", out)
        self.assertIn(shmem.__version__, out)

    def test_bare_shmem_without_a_vault(self):
        with no_configured_vault():
            code, out, _ = run([])
        self.assertEqual(code, 0)
        self.assertIn("SHMEM_VAULT", out)

    def test_version(self):
        code, out, _ = run(["--version"])
        self.assertEqual((code, out.strip()), (0, f"shmem {shmem.__version__}"))

    def test_version_matches_the_plugin_manifest(self):
        manifest = Path(shmem.__file__).resolve().parents[3] / ".claude-plugin" / "plugin.json"
        if not manifest.exists():
            self.skipTest("installed without the plugin manifest")
        self.assertEqual(shmem.__version__, json.loads(manifest.read_text(encoding="utf-8"))["version"])


class HelpTests(unittest.TestCase):
    """Item 8: grouped help, and a suggestion for a mistyped command."""

    def test_every_command_is_in_exactly_one_group(self):
        cli.build_parser()
        names = [n for n, _ in cli.REGISTRY]
        grouped = [n for _, ns in cli.GROUPS for n in ns]
        self.assertEqual(len(grouped), len(set(grouped)), "a command is in two groups")
        self.assertEqual(sorted(names), sorted(grouped))
        for keep in ("observations", "tokens", "source", "open", "completion"):
            self.assertIn(keep, names)

    def test_help_has_the_group_headings(self):
        code, out, _ = run(["--help"])
        self.assertEqual(code, 0)
        for heading, _ in cli.GROUPS:
            self.assertIn(heading + ":", out)

    def test_did_you_mean(self):
        code, _, err = run(["searh", "x"])
        self.assertEqual(code, 2)
        self.assertIn("Did you mean `search`", err)
        code, _, err = run(["zzzz"])
        self.assertEqual(code, 2)
        self.assertIn("unknown command `zzzz`", err)
        self.assertNotIn("Did you mean", err)

    def test_other_errors_keep_argparse_text(self):
        code, _, err = run(["search"])
        self.assertEqual(code, 2)
        self.assertIn("required", err)
        code, _, err = run(["review", "bogus"])
        self.assertEqual(code, 2)
        self.assertIn("invalid choice", err)
        self.assertNotIn("unknown command", err)


class JsonOutputTests(FixtureCase):
    """Item 10: --json for get and review list; review list rows are findings' inbox rows."""

    def test_review_list_json_shares_the_findings_row(self):
        code, out, _ = self.main("review", "list", "--json")
        rows = json.loads(out)
        self.assertEqual(code, 0)
        with Engine(self.v) as eng:
            inbox = findings.collect(eng)["inbox"]
        self.assertEqual(set(rows[0]), set(inbox[0]))
        self.assertEqual({r["id"] for r in rows}, {r["id"] for r in inbox})

    def test_get_json(self):
        code, out, _ = self.main("get", "n-20260102-aaa001", "--json")
        n = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual((n["status"], n["title"]), ("accepted", "Unicode \u2713 arrows"))
        self.assertIn("\u2192", n["body"])

    def test_get_text_is_the_file(self):
        code, out, _ = self.main("get", "n-20260102-aaa001")
        self.assertEqual(code, 0)
        self.assertEqual(out, (self.v / "projects/alpha/gotchas/unicode.md").read_text(encoding="utf-8") + "\n")

    def test_get_unknown_id(self):
        code, _, err = self.main("get", "n-missing")
        self.assertEqual(code, 1)
        self.assertIn("no note with id n-missing", err)


class ExistingCommandsTests(FixtureCase):
    """Every existing subcommand still parses (the commands this release must keep)."""

    def test_parser_accepts_the_existing_command_lines(self):
        p = cli.build_parser()
        for argv in (["source", "refresh", "--project-root", "X", "--only", "services", "--dry-run", "--new", "--force"],
                     ["observations", "--project", "a", "--json"], ["tokens", "backfill", "--dry-run"],
                     ["share", "on", "alpha", "--yes"], ["share", "terms", "add", "Acme", "--domain"],
                     ["sync", "push", "--dry-run", "--project", "a"], ["packages", "refresh", "--entities"],
                     ["view", "--serve"], ["status", "--no-color"], ["doctor", "--json"], ["config", "set", "k", "v"]):
            self.assertTrue(callable(p.parse_args(argv).fn), argv)

    def test_tokens_and_observations_still_run(self):
        self.assertEqual(self.main("tokens", "--json")[0], 0)
        self.assertEqual(self.main("observations")[0], 0)


if __name__ == "__main__":
    unittest.main()
