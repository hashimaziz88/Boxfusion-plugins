"""The viewer in a real browser (Chromium through Playwright), on a fixture vault opened from disk. Skipped when
Playwright or its browser is not installed: the engine needs neither, and the static and node tests stay the gate."""
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import view
from shmem.api import Engine
from shmem.vault import Note

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    sync_playwright = None

ROUTES = ["#/findings", "#/notes", "#/notes?kind=all&status=inbox", "#/observations", "#/modules", "#/m/Shesha", "#/settings",
          "#/graph", "#/search/account", "#/p/alpha", "#/p/alpha/entities?q=acc", "#/p/alpha/api", "#/p/alpha/permissions",
          "#/p/alpha/migrations", "#/p/alpha/modules", "#/p/alpha/notes", "#/p/beta", "#/p/beta/entities",
          "#/e/alpha/Account", "#/r/alpha/RefListStatus", "#/nope"]


@unittest.skipUnless(sync_playwright, "playwright is not installed")
class ViewerInBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        eng = Engine(Path(cls.tmp.name) / "v")
        eng.vault.init()
        cls.cand = eng.write_note(Note(type="gotcha", title="Account <b>save</b> trap", body="Account needs [[Missing]].",
                                       project="alpha", source="session:abcdef12", status="inbox"))
        cls.other = eng.write_note(Note(type="rule", title="Second inbox", body="b", project="alpha", status="inbox"))
        eng.write_note(Note(type="session", title="Session one", body="s", project="alpha", source="session:abcdef12", status="accepted"))
        # measured notes, so the token cards show real figures: a saving in alpha, no saving in beta
        eng.write_note(Note(type="decision", title="Use Hangfire", body="Retries go through Hangfire.", project="alpha",
                            source="session:abcdef12", status="accepted", generated=True, extra={"discovery_tokens": 5000}))
        eng.write_note(Note(type="observation", title="Fixed the retry", body="Changed the retry policy.", project="alpha",
                            source="session:abcdef12", status="accepted", generated=True, extra={"discovery_tokens": 4000}))
        eng.write_note(Note(type="how-to", title="Long write-up", body="word " * 400, project="beta",
                            source="session:beef0001", status="accepted", generated=True, extra={"discovery_tokens": 10}))
        eng.vault.write_json("projects/alpha/_modules.json", {"project": "alpha", "modules": [{"module": "Shesha", "package_id": "Shesha.Application", "version": "1.0"}]})
        eng.vault.write_json("projects/beta/_modules.json", {"project": "beta", "modules": [{"module": "Shesha", "package_id": "Shesha.Application", "version": "2.0"}]})
        eng.vault.write_json("projects/alpha/_entities.json", {"project": "alpha", "entities": [
            {"class_name": "Account", "namespace": "A", "summary": "An account.", "properties": [
                {"name": "Owner", "type": "Person", "kind": "entity"}, {"name": "Status", "type": "RefListStatus", "kind": "reflist"}]},
            {"class_name": "Person", "namespace": "A", "properties": [{"name": "Main", "type": "Account", "kind": "entity"}]}]})
        eng.vault.write_json("projects/alpha/_reflists.json", {"project": "alpha", "reflists": [{"name": "RefListStatus", "listName": "Status", "items": [{"value": 1, "name": "On", "label": "On"}]}]})
        eng.vault.write_json("projects/alpha/_services.json", {"project": "alpha", "services": [
            {"name": "AccountAppService", "summary": "<img src=x onerror=alert(1)>", "entities": ["Account"], "authorize": {"state": "none"}, "endpoints": [
                {"name": "GetAsync", "http": "GET", "route": "/api/services/app/Account/Get", "route_source": "convention", "authorize": {"state": "none"}}]}]})
        eng.vault.write_json("projects/alpha/_migrations.json", {"project": "alpha", "migrations": [{"class": "M1", "number": "1", "summary": "m"}], "tables": []})
        eng.vault.write_json("projects/alpha/_permissions.json", {"project": "alpha", "permissions": [{"name": "app:X"}], "roles": []})
        eng.vault.write_json("modules/Shesha/_inventory.json", {"module": "Shesha", "items": [
            {"package_id": "Shesha.Application", "package_version": "1.0", "item_type": "form", "name": "f1", "written_into": "Other", "overwrite_risk": True}]})
        eng.index.rebuild()
        cls.url = view.build(eng.vault).resolve().as_uri()
        eng.close()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser downloaded
            cls.tmp.cleanup()
            raise unittest.SkipTest(f"no Chromium for Playwright: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.tmp.cleanup()

    def page(self, width=1440, height=900):
        pg = self.browser.new_page(viewport={"width": width, "height": height})
        errors = []
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.on("dialog", lambda d: (errors.append("dialog: " + d.message), d.dismiss()))
        self.addCleanup(pg.close)
        return pg, errors

    def test_every_route_renders_without_errors_at_both_widths(self):
        for width in (1440, 375):
            pg, errors = self.page(width, 800)
            pg.goto(self.url + "#/findings")
            for r in ROUTES:
                pg.evaluate("h => location.hash = h", r)
                pg.wait_for_timeout(60)
                self.assertTrue(pg.evaluate("document.querySelector('#view').innerHTML.length > 0 || location.hash === '#/graph'"), r)
                self.assertLessEqual(pg.evaluate("document.documentElement.scrollWidth"), width, (width, r))
            self.assertEqual(errors, [], width)

    def test_rows_walk_with_j_and_k_and_typing_is_ignored(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/p/alpha/entities")
        pg.locator("#view h1").click()
        pg.keyboard.press("j")
        pg.keyboard.press("j")
        self.assertEqual(pg.evaluate("[...document.querySelectorAll('#view tr')].findIndex(t => t.classList.contains('row-cur'))"), 2)
        pg.keyboard.press("k")
        self.assertEqual(pg.evaluate("[...document.querySelectorAll('#view tr')].findIndex(t => t.classList.contains('row-cur'))"), 1)
        pg.locator("#ef").focus()
        pg.keyboard.press("j")
        self.assertEqual(pg.input_value("#ef"), "j")  # a keystroke in a filter types, it does not move rows
        self.assertEqual(errors, [])

    def test_help_dialog_is_accessible(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/findings")
        pg.locator("#bGraph").focus()
        pg.evaluate("document.activeElement.blur(); document.querySelector('#bTheme').focus()")
        pg.keyboard.press("?")
        self.assertEqual(pg.get_attribute(".modal", "role"), "dialog")
        self.assertIn("Next row in a table", pg.inner_text(".modal"))
        pg.keyboard.press("Tab")
        pg.keyboard.press("Tab")
        self.assertTrue(pg.evaluate("document.querySelector('.modal').contains(document.activeElement)"))  # focus stays inside
        pg.keyboard.press("Escape")
        self.assertEqual(pg.locator(".modal").count(), 0)
        self.assertEqual(pg.evaluate("document.activeElement.id"), "bTheme")  # focus returns to the opener
        self.assertEqual(errors, [])

    def test_filters_live_in_the_address_without_history_entries(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/notes")
        before = pg.evaluate("history.length")
        pg.click("button.facet[data-facet=status][data-val=inbox]")
        pg.fill("#nfq", "account")
        self.assertIn("status=inbox", pg.evaluate("location.hash"))
        self.assertIn("q=account", pg.evaluate("location.hash"))
        self.assertEqual(pg.evaluate("history.length"), before)
        self.assertEqual(pg.locator("#nfq-out a.rl").count(), 1)
        pg.reload()
        self.assertEqual(pg.input_value("#nfq"), "account")  # restored from the address
        self.assertEqual(pg.get_attribute("button.facet[data-facet=status][data-val=inbox]", "aria-pressed"), "true")
        pg.fill("#q", "acc")
        pg.wait_for_timeout(400)
        pg.fill("#q", "account")
        pg.wait_for_timeout(400)
        self.assertEqual(pg.evaluate("location.hash"), "#/search/account")
        self.assertEqual(pg.evaluate("history.length"), before + 1)  # one entry for the search, none per keystroke
        self.assertEqual(errors, [])

    def test_inbox_note_shows_review_banner_and_walks_the_queue(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/n/" + self.cand.id)
        banner = pg.inner_text(".banner.review")
        self.assertIn("Waiting for review", banner)
        self.assertEqual(pg.get_attribute(".banner.review button.copy", "data-cmd"), f"shmem review accept {self.cand.id}")
        self.assertIn("from session abcdef12", pg.inner_text("#view"))
        self.assertIn("&lt;b&gt;", pg.inner_html("#view h1"))  # titles are text, not markup
        self.assertEqual(pg.locator("#view a.missing").count(), 1)
        self.assertEqual(errors, [])

    def test_entity_page_has_diagram_and_code_sections(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/e/alpha/Account")
        self.assertEqual(pg.locator("svg.erd a.erd-in").count(), 1)  # Person.Main -> Account
        self.assertEqual(pg.locator("svg.erd a.erd-out").count(), 1)  # Account.Owner -> Person
        self.assertIn("Mentioned in notes (1)", pg.inner_text("#view"))
        self.assertIn("Services (1, 1 endpoints)", pg.inner_text("#view"))
        pg.goto(self.url + "#/p/alpha/api")
        self.assertEqual(pg.locator("#view img").count(), 0)  # a summary with markup is shown as text
        self.assertIn("derived", pg.inner_text("#view"))
        self.assertEqual(errors, [])

    def test_token_cards_on_findings_projects_and_observations(self):
        pg, errors = self.page()
        for r in ("#/findings", "#/p/alpha", "#/observations", "#/p/alpha/observations"):
            pg.goto(self.url + r)
            self.assertEqual(pg.locator("#view .tok").count(), 1, r)
            text = pg.inner_text("#view .tok").lower()  # card labels are upper-cased by CSS
            self.assertIn("token savings", text, r)
            self.assertIn("saved (", text, r)
            self.assertIn("took to discover", text, r)
            self.assertNotIn("no discovery cost recorded yet", text, r)
        pg.goto(self.url + "#/observations")
        self.assertIn("~4.0k", pg.inner_text("#view .tok"))  # observations only: the decision's 5000 is not in it
        pg.goto(self.url + "#/p/beta")
        text = pg.inner_text("#view .tok").lower()
        self.assertIn("no saving", text)
        self.assertIn("1/1", text)
        pg.goto(self.url + "#/p/gamma-none")
        self.assertEqual(errors, [])

    def test_print_hides_the_chrome_and_keeps_the_diagram(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/e/alpha/Account")
        pg.emulate_media(media="print")
        for sel in ("header", "#tree", "#side"):
            self.assertFalse(pg.is_visible(sel), sel)
        self.assertTrue(pg.is_visible("svg.erd"))
        self.assertTrue(pg.is_visible("#view table"))
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
