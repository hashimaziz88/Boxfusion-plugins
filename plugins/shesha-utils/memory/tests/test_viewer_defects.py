"""Regressions for three viewer defects: a note holding '<!--' then '<script' blanked the served page; a module note
with no pin or inventory, and a project note, had no working link; the diagram's '+N more' ignored Enter and Space.
The payload and graph checks need no browser; the served-page checks run in Chromium through Playwright when present."""
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import view
from shmem.api import Engine
from shmem.vault import Note

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - optional
    sync_playwright = None

POISON = "HTML comments look like <!--<script> and that is all."


def make_vault(root: Path) -> dict:
    """A small vault: the poison note, a module note nobody pins, a pinned module with its note, a project note and an
    entity with more incoming references than the diagram shows."""
    eng = Engine(root)
    eng.vault.init()
    ids = {}
    ids["poison"] = eng.write_note(Note(type="gotcha", title="Poison", body=POISON, project="alpha", status="accepted")).id
    ids["orphan"] = eng.write_note(Note(type="module", title="orphan-mod", body="A vault module, not a package.",
                                        status="accepted")).id
    ids["shesha"] = eng.write_note(Note(type="module", title="Shesha", body="The framework.", status="accepted")).id
    ids["project"] = eng.write_note(Note(type="project", title="alpha", body="The alpha project.", status="accepted")).id
    ids["user"] = eng.write_note(Note(type="rule", title="Uses orphan", body="See [[orphan-mod]].", project="alpha",
                                      modules=["orphan-mod"], status="accepted")).id
    eng.vault.write_json("projects/alpha/_modules.json", {"project": "alpha", "modules": [
        {"module": "Shesha", "package_id": "Shesha.Application", "version": "1.0"}]})
    ents = [{"class_name": "Target", "namespace": "A", "properties": []}]
    ents += [{"class_name": f"Src{i}", "namespace": "A", "properties": [{"name": "T", "type": "Target", "kind": "entity"}]}
             for i in range(18)]
    eng.vault.write_json("projects/alpha/_entities.json", {"project": "alpha", "entities": ents})
    eng.index.rebuild()
    page = view.build(eng.vault)
    eng.close()
    return {"page": page, "ids": ids, "root": root}


def payload_of(page: Path) -> tuple:
    raw = page.with_name("data.js").read_text(encoding="utf-8")
    return raw, json.loads(raw[len("window.VAULT_DATA = "):-2])


class PayloadAndGraphTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.v = make_vault(Path(cls.tmp.name) / "v")
        cls.raw, cls.data = payload_of(cls.v["page"])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_payload_has_no_raw_angle_bracket_and_round_trips(self):
        body = self.raw[len("window.VAULT_DATA = "):-2]
        self.assertNotIn("<", body)  # covers '</', '<!--' and '<script' at once
        self.assertEqual(body, json.dumps(json.loads(body), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"))
        notes = {n["id"]: n for n in self.data["notes"]}
        self.assertEqual(notes[self.v["ids"]["poison"]]["body"].strip(), POISON)  # the text itself is unchanged

    def test_graph_sends_an_unpinned_module_to_its_note(self):
        nodes = {n["k"]: n for n in self.data["graph"]["nodes"]}
        self.assertNotIn("orphan-mod", self.data["modules"])
        self.assertEqual(nodes["m:orphan-mod"]["go"], "#/n/" + self.v["ids"]["orphan"])
        self.assertEqual(nodes["m:Shesha"]["go"], "#/m/Shesha")  # a module the page knows keeps its module page
        self.assertEqual(nodes["p:alpha"]["go"], "#/p/alpha")

    def test_graph_without_module_list_uses_the_pins(self):
        g = view._graph([{"id": "x", "title": "mod", "type": "module", "kind": "catalogue", "links": []}], [])
        self.assertEqual(g["nodes"][0]["go"], "#/n/x")  # no module page known: the note
        g = view._graph([{"id": "x", "title": "mod", "type": "module", "kind": "catalogue", "links": []}], [], {"mod": {}})
        self.assertEqual(g["nodes"][0]["go"], "#/m/mod")

    def test_template_carries_the_fixes(self):
        # the static gate where Playwright is absent: the browser tests below exercise these lines
        page = view.TEMPLATE.read_text(encoding="utf-8")
        self.assertIn("n.type === 'module' && Object.prototype.hasOwnProperty.call(MODS, n.title)", page)  # noteHref
        self.assertIn("if (mn) return location.replace('#/n/' + enc(mn.id));", page)  # vModule falls back to the note
        self.assertIn("Open the project note", page)  # vProject links its note
        self.assertIn("closest('[data-scroll][role=button]')", page)  # Enter and Space on '+N more'


@unittest.skipUnless(sync_playwright, "playwright is not installed")
class ServedViewerDefectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.v = make_vault(Path(cls.tmp.name) / "v")
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), view._handler(cls.v["page"].parent, cls.v["root"], "t0ken"))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}/index.html"
        cls.file_url = cls.v["page"].resolve().as_uri()
        try:
            cls.pw = sync_playwright().start()
            cls.browser = cls.pw.chromium.launch()
        except Exception as exc:  # noqa: BLE001 - no browser downloaded
            cls.srv.shutdown()
            cls.srv.server_close()
            cls.tmp.cleanup()
            raise unittest.SkipTest(f"no Chromium for Playwright: {exc}")

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.tmp.cleanup()

    def page(self, width=1440):
        pg = self.browser.new_page(viewport={"width": width, "height": 900})
        errors = []
        pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        pg.on("pageerror", lambda e: errors.append(str(e)))
        self.addCleanup(pg.close)
        return pg, errors

    def test_served_page_renders_with_comment_and_script_in_a_note(self):
        for url in (self.url, self.file_url):
            pg, errors = self.page()
            pg.goto(url + "#/n/" + self.v["ids"]["poison"])
            self.assertEqual(pg.evaluate("typeof window.VAULT_DATA"), "object", url)
            self.assertEqual(pg.locator("#view h1").count(), 1, url)
            self.assertIn("<!--<script>", pg.inner_text("#view"), url)  # shown as text, never parsed
            self.assertEqual(errors, [], url)

    def test_module_note_rows_link_to_a_page_that_exists(self):
        pg, errors = self.page()
        pg.goto(self.url + "#/notes?kind=all&type=module")
        hrefs = pg.eval_on_selector_all("#view a.rl", "as => as.map(a => a.getAttribute('href'))")
        self.assertIn("#/n/" + self.v["ids"]["orphan"], hrefs)
        self.assertIn("#/m/Shesha", hrefs)
        self.assertNotIn("#/m/orphan-mod", hrefs)
        pg.goto(self.url + "#/n/" + self.v["ids"]["user"])  # a wikilink to the module title goes the same way
        self.assertEqual(pg.locator(f"#view a[href='#/n/{self.v['ids']['orphan']}']").count(), 1)
        pg.goto(self.url + "#/m/orphan-mod")  # a typed or shared module address falls back to the note
        pg.wait_for_function("location.hash.startsWith('#/n/')")
        self.assertEqual(pg.evaluate("location.hash"), "#/n/" + self.v["ids"]["orphan"])
        self.assertNotIn("No module called", pg.inner_text("#view"))
        self.assertEqual(errors, [])

    def test_project_page_links_its_project_note(self):
        for width in (1440, 375):
            pg, errors = self.page(width)
            pg.goto(self.url + "#/p/alpha")
            self.assertEqual(pg.locator(f"#side a[href='#/n/{self.v['ids']['project']}']").count(), 1, width)
            self.assertLessEqual(pg.evaluate("document.documentElement.scrollWidth"), width)  # the side panel fits
            self.assertEqual(errors, [], width)

    def test_more_control_in_the_diagram_answers_enter_and_space(self):
        for key in ("Enter", " "):
            pg, errors = self.page()
            pg.goto(self.url + "#/e/alpha/Target")
            more = pg.locator("svg.erd g.more")
            self.assertEqual(more.count(), 1)
            self.assertEqual(more.get_attribute("role"), "button")
            more.focus()
            pg.keyboard.press(key)
            self.assertEqual(pg.evaluate("document.activeElement.id"), "e-from", key)
            self.assertEqual(errors, [], key)


if __name__ == "__main__":
    unittest.main()
