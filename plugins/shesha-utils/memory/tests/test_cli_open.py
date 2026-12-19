"""Item 9: `shmem open <target>` deep-links the viewer; `view --open --serve` opens the served page, not the file."""
import unittest
from pathlib import Path
from unittest import mock

from . import ENGINE  # noqa: F401
from .test_cli import FixtureCase
from shmem import cli

PROJECTS = {
    "alpha": {"entities": ["Account", "Order", "Shared Thing"], "reflists": [("RefListStatus", "Status")]},
    "beta": {"entities": ["Account", "Slash/Name"], "reflists": [("RefListKind", "Kind")]},
}


class ResolveTargetTests(unittest.TestCase):
    def r(self, target, ids=()):
        return cli.resolve_target(target, set(ids), PROJECTS)

    def test_order_of_resolution(self):
        self.assertEqual(self.r("n-20260101-abc123", ids=["n-20260101-abc123"]), [("n-20260101-abc123", "#/n/n-20260101-abc123")])
        self.assertEqual(self.r("findings"), [("findings", "#/findings")])
        self.assertEqual(self.r("settings"), [("settings", "#/settings")])
        self.assertEqual(self.r("alpha"), [("alpha", "#/p/alpha")])
        self.assertEqual(self.r("Order"), [("alpha/Order", "#/e/alpha/Order")])
        self.assertEqual(self.r("beta/Account"), [("beta/Account", "#/e/beta/Account")])

    def test_one_class_in_two_projects_is_ambiguous(self):
        self.assertEqual([label for label, _ in self.r("Account")], ["alpha/Account", "beta/Account"])

    def test_reference_lists_by_name_or_list_name(self):
        self.assertEqual(self.r("Status"), [("alpha/RefListStatus", "#/r/alpha/RefListStatus")])
        self.assertEqual(self.r("RefListKind"), [("beta/RefListKind", "#/r/beta/RefListKind")])
        self.assertEqual(self.r("alpha/Status"), [("alpha/RefListStatus", "#/r/alpha/RefListStatus")])

    def test_case_is_ignored_only_when_nothing_matches_exactly(self):
        self.assertEqual(self.r("order"), [("alpha/Order", "#/e/alpha/Order")])

    def test_unknown_words_become_a_search_and_segments_are_quoted(self):
        self.assertEqual(self.r("subform data"), [("subform data", "#/search/subform%20data")])
        self.assertEqual(self.r("Shared Thing"), [("alpha/Shared Thing", "#/e/alpha/Shared%20Thing")])
        self.assertEqual(self.r("beta/Slash/Name"), [("beta/Slash/Name", "#/e/beta/Slash%2FName")])


class OpenCommandTests(FixtureCase):
    def test_print_gives_the_file_url_with_the_route(self):
        code, out, err = self.main("open", "alpha/Account", "--print")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.strip().startswith("file:"), out)
        self.assertTrue(out.strip().endswith("index.html#/e/alpha/Account"), out)
        self.assertTrue((self.v / ".shmem" / "view" / "index.html").exists())  # built because it was missing

    def test_a_note_id_and_a_reflist(self):
        self.assertTrue(self.main("open", "n-20260102-aaa001", "--print")[1].strip().endswith("#/n/n-20260102-aaa001"))
        self.assertTrue(self.main("open", "Status", "--print")[1].strip().endswith("#/r/alpha/RefListStatus"))

    def test_ambiguous_lists_the_choices_and_exits_2(self):
        code, _, err = self.main("open", "Account")
        self.assertEqual(code, 2)
        self.assertIn("shmem open alpha/Account", err)
        self.assertIn("shmem open beta/Account", err)

    def test_serve_opens_the_http_url_once_bound(self):
        opened = []

        def fake_serve(directory, port, root, on_ready=None):
            on_ready("http://127.0.0.1:8767/index.html")

        with mock.patch.object(cli.view, "serve", side_effect=fake_serve), \
                mock.patch.object(cli.webbrowser, "open", side_effect=opened.append):
            code, _, err = self.main("open", "alpha", "--serve", "8767")
        self.assertEqual(code, 0, err)
        self.assertEqual(opened, ["http://127.0.0.1:8767/index.html#/p/alpha"])

    def test_without_serve_the_file_link_opens_and_the_exact_link_is_explained(self):
        opened = []
        with mock.patch.object(cli.webbrowser, "open", side_effect=opened.append):
            code, out, _ = self.main("open", "findings")
        self.assertEqual(code, 0)
        self.assertTrue(opened[0].startswith("file:") and opened[0].endswith("#/findings"))
        self.assertIn("--serve", out)

    def test_view_open_serve_opens_http_not_file(self):
        opened = []

        def fake_serve(directory, port, root, on_ready=None):
            on_ready("http://127.0.0.1:8767/index.html")

        with mock.patch.object(cli.view, "serve", side_effect=fake_serve), \
                mock.patch.object(cli.webbrowser, "open", side_effect=opened.append), \
                mock.patch.object(cli.view, "open_in_browser", side_effect=lambda p: opened.append(p.as_uri())):
            code, _, err = self.main("view", "--open", "--serve", "8767")
        self.assertEqual(code, 0, err)
        self.assertEqual(opened, ["http://127.0.0.1:8767/index.html"])


class ServeCallbackTests(FixtureCase):
    def test_on_ready_runs_after_the_bind_with_the_real_port(self):
        """A real bind on an ephemeral port (never 8765): on_ready gets the bound URL, then the server stops."""
        from shmem import view
        got = []

        def ready(url):
            got.append(url)
            raise KeyboardInterrupt  # stops serve_forever's caller the way Ctrl+C would

        page = view.build(view.Vault(self.v))
        with mock.patch("builtins.print"), self.assertRaises(KeyboardInterrupt):
            view.serve(page.parent, 0, self.v, on_ready=ready)  # Ctrl+C is not swallowed by the callback guard
        self.assertEqual(len(got), 1)
        self.assertRegex(got[0], r"^http://127\.0\.0\.1:[1-9]\d*/index\.html$")


if __name__ == "__main__":
    unittest.main()
