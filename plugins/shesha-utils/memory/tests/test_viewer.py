"""The viewer: what view.build puts in data.js (pure helpers and a fixture vault) and static checks on the template."""
import argparse
import json
import re
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import brief, cli, findings, view
from shmem.api import Engine
from shmem.vault import CATALOGUE_TYPES, Note, note_kind

TEMPLATE = view.TEMPLATE.read_text(encoding="utf-8")


def script() -> str:
    return re.findall(r"<script>(.*?)</script>", TEMPLATE, re.S)[-1]


def css() -> str:
    return re.search(r"<style>(.*?)</style>", TEMPLATE, re.S).group(1)


def func_body(name: str) -> str:
    """The text of a top-level `function name(...) {...}` in the page script (brace matched)."""
    s = script()
    i = s.index(f"function {name}(")
    j = s.index("{", i)
    depth = 0
    for k in range(j, len(s)):
        depth += {"{": 1, "}": -1}.get(s[k], 0)
        if depth == 0:
            return s[i:k + 1]
    raise AssertionError(name)


def payload(out: Path) -> dict:
    raw = out.with_name("data.js").read_text(encoding="utf-8")
    return json.loads(raw[len("window.VAULT_DATA = "):-2])


def nrec(type_, title, id_=None, **kw):
    rec = {"id": id_ or title.lower().replace(" ", "-"), "title": title, "type": type_, "links": [], "modules": [], "project": "", "body": ""}
    rec.update(kw)
    rec["kind"] = note_kind(rec)
    return rec


# ---------- item 1: kind ----------
class NoteKindTests(unittest.TestCase):
    def test_note_kind_uses_type_not_source(self):
        cat = [Note(type="config-item", title="c", body="", source="extractor:packages"),
               Note(type="module", title="m", body="", source="extractor:graph"),
               Note(type="entity", title="e", body="", source="dictionary:x"),
               Note(type="project", title="p", body="", source="extractor:graph")]
        self.assertEqual({note_kind(n) for n in cat}, {"catalogue"})
        self.assertEqual(note_kind(Note(type="rule", title="r", body="", source="dictionary:x")), "knowledge")
        self.assertEqual(note_kind(Note(type="session", title="s", body="", generated=True)), "worklog")
        self.assertEqual(note_kind(Note(type="observation", title="o", body="", generated=True)), "worklog")
        self.assertEqual(note_kind(Note(type="decision", title="d", body="", source="session:abc", generated=True)), "knowledge")
        self.assertEqual(note_kind(Note(type="decision", title="d", body="", source="migrated:y")), "knowledge")
        self.assertEqual(note_kind({"type": "gotcha"}), "knowledge")

    def test_brief_excludes_the_shared_catalogue_types(self):
        self.assertEqual(brief.PROMPT_EXCLUDE_TYPES, CATALOGUE_TYPES + ("session",))


# ---------- pure helpers ----------
class GraphTests(unittest.TestCase):
    def test_graph_merges_note_and_pin_nodes(self):
        notes = [nrec("project", "alpha", "project-a", project="alpha", modules=["Shesha"], links=["Shesha"]),
                 nrec("module", "Shesha", "module-s", modules=["Shesha"])]
        g = view._graph(notes, [{"project": "alpha", "module": "Shesha", "version": "1", "package_id": "x"}])
        keys = [n["k"] for n in g["nodes"]]
        self.assertEqual(sorted(keys), ["m:Shesha", "p:alpha"])
        self.assertEqual(len(g["edges"]), 1)
        go = {n["k"]: n["go"] for n in g["nodes"]}
        self.assertEqual(go, {"p:alpha": "#/p/alpha", "m:Shesha": "#/m/Shesha"})

    def test_graph_keeps_session_notes_and_drops_catalogue(self):
        notes = [nrec("decision", "Use X", "d1", source="session:x", generated=True, project="alpha"),
                 nrec("session", "Session one", "s1", project="alpha"),
                 nrec("config-item", "form f", "c1", modules=["Shesha"]),
                 nrec("entity", "Account", "e1", project="alpha"),
                 nrec("observation", "Did a thing", "o1", project="alpha")]
        keys = {n["k"] for n in view._graph(notes, [])["nodes"]}
        self.assertEqual(keys, {"d1", "s1", "p:alpha"})
        go = {n["k"]: n["go"] for n in view._graph(notes, [])["nodes"]}
        self.assertEqual(go["d1"], "#/n/d1")

    def test_graph_edges_unique(self):
        notes = [nrec("rule", "R", "r1", project="alpha", links=["alpha", "alpha", "Other"]),
                 nrec("project", "alpha", "pa", project="alpha"), nrec("gotcha", "Other", "o1", links=["R"])]
        g = view._graph(notes, [])
        self.assertEqual(len(g["edges"]), len({tuple(e) for e in g["edges"]}))
        self.assertEqual(len(g["edges"]), 2)  # r1-p:alpha (once, from project and link), r1-o1 (both directions merge)


class ModulesTests(unittest.TestCase):
    def test_modules_groups_versions_and_flags_unread(self):
        pins = [{"project": "alpha", "module": "Shesha", "version": "1.0", "package_id": "Shesha.Application"},
                {"project": "beta", "module": "Shesha", "version": "2.0", "package_id": "Shesha.Application"}]
        inv = [{"module": "Shesha", "package_version": "1.0", "item_type": "form", "n": 3, "risk": 1},
               {"module": "Shesha", "package_version": "1.0", "item_type": "role", "n": 2, "risk": 2}]
        m = view._modules(pins, inv)["Shesha"]
        self.assertEqual([(v["version"], v["projects"]) for v in m["versions"]], [("1.0", ["alpha"]), ("2.0", ["beta"])])
        self.assertEqual((m["inventory_versions"], m["unread_versions"], m["risk_total"]), (["1.0"], ["2.0"], 3))


class RelationsAndMentionsTests(unittest.TestCase):
    ENTITIES = [{"class_name": "Account", "properties": [
        {"name": "Owner", "type": "Person", "kind": "entity"}, {"name": "Status", "type": "RefListStatus", "kind": "reflist"},
        {"name": "Creator", "type": "User", "kind": "entity"}, {"name": "Name", "type": "string", "kind": "scalar"}]},
        {"class_name": "Person", "properties": []}, {"class_name": "LoanApplication", "properties": []}]

    def test_relations_links_both_ways(self):
        r = view._relations(self.ENTITIES)
        self.assertEqual(r["Account"]["to"], [{"prop": "Owner", "type": "Person", "collection": False}])
        self.assertEqual(r["Person"]["from"], [{"cls": "Account", "prop": "Owner"}])
        self.assertEqual(r["Account"]["reflists"], [{"prop": "Status", "type": "RefListStatus"}])
        self.assertEqual(r["Account"]["external"], [{"prop": "Creator", "type": "User"}])

    def test_mentions_whole_word_only(self):
        notes = [nrec("rule", "LoanApplication rule", "n1", project="alpha"),
                 nrec("rule", "History", "n2", body="LoanApplicationHistory grows", project="alpha"),
                 nrec("config-item", "LoanApplication form", "n3"),
                 nrec("gotcha", "Elsewhere", "n4", body="LoanApplication", project="beta"),
                 nrec("gotcha", "No project", "n5", body="see Account and LoanApplication.")]
        m = view._mentions(notes, {"alpha": {"entities": self.ENTITIES}})
        self.assertEqual(m, {"alpha": {"LoanApplication": ["n1", "n5"], "Account": ["n5"]}})


# ---------- a fixture vault built into data.js ----------
class BuildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.eng = Engine(Path(self.tmp.name) / "v")
        self.eng.vault.init()
        self.cand = self.eng.write_note(Note(type="gotcha", title="Cand", body="LoanApplication save needs </script> care",
                                             project="alpha", source="session:abcdef123456", status="inbox"))
        self.eng.write_note(Note(type="config-item", title="form f", body="b", modules=["Shesha"], source="extractor:packages",
                                 status="accepted", generated=True))
        self.ent_note = self.eng.write_note(Note(type="entity", title="LoanApplication", body="An application. Base: x",
                                                 project="alpha", source="dictionary:alpha", status="accepted", generated=True))
        self.orphan = self.eng.write_note(Note(type="entity", title="Gone", body="Removed from code", project="alpha",
                                               source="dictionary:alpha", status="accepted", generated=True))
        self.eng.vault.write_json("projects/alpha/_modules.json", {"project": "alpha", "modules": [
            {"module": "Shesha", "package_id": "Shesha.Application", "version": "1.0"}]})
        self.eng.vault.write_json("projects/alpha/_entities.json", {"project": "alpha", "entities": [
            {"class_name": "LoanApplication", "namespace": "A", "summary": "An application.", "base": "FullAuditedEntity<Guid>",
             "file": "LoanApplication.cs", "properties": [{"name": "Owner", "type": "Person", "kind": "entity"}]}]})
        self.eng.vault.write_json("modules/Shesha/_inventory.json", {"module": "Shesha", "items": [
            {"package_id": "Shesha.Application", "package_version": "1.0", "item_type": "form", "name": "f1",
             "written_into": "Other", "overwrite_risk": True, "risk_note": "writes into Other"}]})
        self.eng.index.rebuild()

    def tearDown(self):
        self.eng.close()
        self.tmp.cleanup()

    def build(self):
        out = view.build(self.eng.vault, Path(self.tmp.name) / "out" / "index.html")
        return out, payload(out)

    def test_build_tags_each_note_with_kind(self):
        _, d = self.build()
        kinds = {n["title"]: n["kind"] for n in d["notes"]}
        self.assertEqual((kinds["Cand"], kinds["form f"], kinds["LoanApplication"]), ("knowledge", "catalogue", "catalogue"))

    def test_build_emits_modules(self):
        _, d = self.build()
        self.assertEqual(d["modules"]["Shesha"]["risk_total"], 1)
        self.assertEqual(d["modules"]["Shesha"]["risks"][0]["name"], "f1")
        self.assertNotIn("inventory", d)

    def test_build_emits_graph_relations_and_mentions(self):
        _, d = self.build()
        self.assertIn(self.cand.id, {n["k"] for n in d["graph"]["nodes"]})
        self.assertEqual(d["dictionary"]["alpha"]["relations"]["LoanApplication"]["external"], [{"prop": "Owner", "type": "Person"}])
        self.assertEqual(d["mentions"], {"alpha": {"LoanApplication": [self.cand.id]}})

    def test_data_js_is_compact_and_safe(self):
        out, _ = self.build()
        raw = out.with_name("data.js").read_text(encoding="utf-8")
        body = raw[len("window.VAULT_DATA = "):-2]
        self.assertEqual(body, json.dumps(json.loads(body), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c"))
        self.assertNotIn("<", body)  # no "</script", "<!--" or "<script" can reach the inline script of the served page

    def test_entity_body_dropped_only_when_dictionary_has_it(self):
        _, d = self.build()
        notes = {n["id"]: n for n in d["notes"]}
        self.assertNotIn("body", notes[self.ent_note.id])
        self.assertEqual(notes[self.orphan.id]["body"].strip(), "Removed from code")
        self.assertIn("body", notes[self.cand.id])

    def test_tokenomics_for_every_dashboard(self):
        _, d = self.build()
        t = d["tokenomics"]
        self.assertEqual(set(t), {"overall", "projects", "observations"})
        self.assertIn("alpha", t["projects"])
        self.assertEqual(set(t["observations"]), {"overall", "projects"})
        for s in (t["overall"], t["projects"]["alpha"], t["observations"]["overall"]):
            self.assertIn("text", s)
            self.assertEqual(set(s["fmt"]), {"discovery_tokens", "read_tokens_measured", "read_tokens", "savings"})

    def test_tokenomics_counts_measured_observations(self):
        self.eng.write_note(Note(type="observation", title="Did X", body="b", project="alpha", source="session:s1",
                                 status="accepted", generated=True, extra={"discovery_tokens": 5000}))
        self.eng.index.rebuild()
        _, d = self.build()
        o = d["tokenomics"]["observations"]
        self.assertEqual((o["overall"]["measured"], o["overall"]["discovery_tokens"]), (1, 5000))
        self.assertEqual(o["projects"]["alpha"]["fmt"]["discovery_tokens"], "5.0k")
        self.assertGreater(o["overall"]["savings"], 0)

    def test_findings_inbox_rows_carry_accept_and_reject(self):
        row = findings.collect(self.eng)["inbox"][0]
        self.assertIn(self.cand.id, row["accept"])
        self.assertIn(self.cand.id, row["reject"])


# ---------- static checks on the template ----------
class TemplateTests(unittest.TestCase):
    def test_served_mode_markers_are_intact(self):
        self.assertEqual(TEMPLATE.count('<script src="data.js"></script>'), 1)
        self.assertLess(TEMPLATE.index("</head>"), TEMPLATE.index('<script src="data.js">'))
        self.assertNotIn("</head>", TEMPLATE[:TEMPLATE.index("</head>")])

    def test_inbox_commands_come_from_findings_only(self):
        self.assertNotIn("review accept", TEMPLATE)
        self.assertNotIn("review reject", TEMPLATE)
        self.assertIn("row.accept", func_body("vNote"))
        self.assertIn("row.reject", func_body("vNote"))

    def test_entity_diagram_markdown_and_print(self):
        for name in ("erdSvg", "entityMarkdown"):
            self.assertIn(f"function {name}(", script())
        pr = re.search(r"@media print \{(.*?)\n\}", css(), re.S).group(1)
        self.assertIn("#tree", pr)
        self.assertIn("header", pr)
        self.assertIn("position:static", pr)

    def test_filters_do_not_push_history(self):
        self.assertNotIn("location.hash =", func_body("bindFilter"))
        self.assertNotIn("location.hash =", func_body("vNotes"))
        handler = script()[script().index("$('#q').addEventListener('input'"):]
        handler = handler[:handler.index("}, 250); });")]
        self.assertNotIn("location.hash =", handler)
        self.assertIn("history.replaceState", handler)  # on the search page the address is rewritten in place
        self.assertIn("history.replaceState", func_body("setParams"))

    def test_every_input_has_a_label_and_dialog_and_toast_are_announced(self):
        for tag in re.findall(r"<input\b[^>]*>", TEMPLATE):
            self.assertIn("aria-label", tag, tag)
        self.assertIn('role="dialog"', func_body("modal"))
        self.assertIn('aria-modal="true"', func_body("modal"))
        self.assertIn("Escape", func_body("modal"))
        self.assertRegex(TEMPLATE, r'<div id="toast"[^>]*aria-live=')
        self.assertIn("aria-current", func_body("buildNav"))

    def test_rows_and_cards_are_real_links(self):
        s = script()
        table = s[s.index("const table ="):s.index("const card =")]
        self.assertIn('<a class="rl" href=', table)
        card = s[s.index("const card ="):s.index("const copyBtn =")]
        self.assertIn('<a class="card', card)
        self.assertIn('<button type="button" class="card', card)

    @staticmethod
    def _tokens(block: str) -> dict:
        return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{3,8})", block))

    @staticmethod
    def _ratio(a: str, b: str) -> float:
        def lum(h):
            h = h.lstrip("#")
            h = "".join(c * 2 for c in h) if len(h) == 3 else h[:6]
            ch = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            ch = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in ch]
            return 0.2126 * ch[0] + 0.7152 * ch[1] + 0.0722 * ch[2]
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    PAIRS = (("on-accent", "accent-btn"), ("accent-d", "tint"), ("ink", "panel"), ("mute", "bg"), ("mute", "panel"),
             ("blue", "panel"), ("c-blue-fg", "c-blue-bg"), ("c-green-fg", "c-green-bg"), ("c-amber-fg", "c-amber-bg"))

    def test_contrast_pairs_meet_aa(self):
        c = css()
        light = self._tokens(c[c.index(":root {"):c.index("}", c.index(":root {"))])
        dark_block = c[c.index(":root[data-theme=dark] {"):]
        dark = self._tokens(dark_block[:dark_block.index("}")])
        for theme, tok in (("light", light), ("dark", dark)):
            for fg, bg in self.PAIRS:
                self.assertGreaterEqual(self._ratio(tok[fg], tok[bg]), 4.5, f"{theme}: {fg} on {bg}")

    def test_dark_blocks_define_the_same_tokens(self):
        c = css()
        media = re.search(r":root:not\(\[data-theme=light\]\) \{(.*?)\}", c, re.S).group(1)
        forced = re.search(r":root\[data-theme=dark\] \{(.*?)\}", c, re.S).group(1)
        self.assertEqual(self._tokens(media), self._tokens(forced))
        light = self._tokens(c[c.index(":root {"):c.index("}", c.index(":root {"))])
        self.assertEqual(set(light), set(self._tokens(forced)))

    def test_no_raw_colours_in_css_outside_theme_blocks(self):
        c = css()
        c = re.sub(r":root \{.*?\}", "", c, count=1, flags=re.S)
        c = re.sub(r"@media \(prefers-color-scheme: dark\) \{ :root:not\(\[data-theme=light\]\) \{.*?\} \}", "", c, flags=re.S)
        c = re.sub(r":root\[data-theme=dark\] \{.*?\}", "", c, flags=re.S)
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", c), [])

    def test_theme_choice_survives_storage_errors(self):
        head = re.findall(r"<script>(.*?)</script>", TEMPLATE, re.S)[0]
        self.assertIn("try", head)
        self.assertIn("shmem-theme", head)
        self.assertIn("getComputedStyle", func_body("drawGraph"))

    def test_help_is_generated_from_keys(self):
        self.assertIn("KEYS.map", func_body("showHelp"))
        self.assertEqual(TEMPLATE.count("Next row in a table"), 1)  # one list of shortcuts, not two
        self.assertNotIn("e.key === '/'", script())  # '/' lives in KEYS like the rest

    def test_routes_cover_every_link(self):
        s = script()
        paths = re.findall(r"\{ name: '(\w+)', path: '([^']+)' \}", s)
        firsts = {p.split("/")[0] for _, p in paths}
        used = set(re.findall(r"#/([a-z]+)[/'`?\"]", TEMPLATE))
        self.assertTrue(used, "no links found")
        self.assertEqual(used - firsts, set())
        views = s[s.index("const VIEWS = {"):s.index("};", s.index("const VIEWS = {"))]
        for name, _ in paths:
            self.assertRegex(views, rf"\b{name}:", name)

    def test_cli_links_match_the_routes(self):
        prefixes = set(re.findall(r'f"#/([a-z]+)/', Path(cli.__file__).read_text(encoding="utf-8")))
        firsts = {p.split("/")[0] for _, p in re.findall(r"\{ name: '(\w+)', path: '([^']+)' \}", script())}
        self.assertTrue(prefixes)
        self.assertEqual(prefixes - firsts, set())

    def test_shmem_open_knows_the_modules_page(self):
        self.assertEqual(cli.resolve_target("modules", set(), {}), [("modules", "#/modules")])

    def test_nothing_matches_literal_gone(self):
        self.assertNotIn("Nothing matches.", TEMPLATE)
        self.assertIn("function emptyState(", script())

    def test_every_command_in_template_exists(self):
        parser = cli.build_parser()

        def subs(p):
            for a in p._actions:
                if isinstance(a, argparse._SubParsersAction):
                    return a.choices
            return {}

        def flags(p):
            return {o for a in p._actions for o in a.option_strings}

        found = set(re.findall(r"shmem ([a-z][\w-]*)(?: ([a-z][\w-]*))?(?: (--[\w-]+))?", TEMPLATE))
        self.assertGreater(len(found), 8)
        top = subs(parser)
        for cmd, second, flag in sorted(found):
            self.assertIn(cmd, top, f"shmem {cmd}")
            p = top[cmd]
            if second and subs(p):
                self.assertIn(second, subs(p), f"shmem {cmd} {second}")
                p = subs(p)[second]
                if flag:
                    self.assertIn(flag, flags(p), f"shmem {cmd} {second} {flag}")
            elif flag and not second:
                self.assertIn(flag, flags(p), f"shmem {cmd} {flag}")

    def test_code_tabs_hidden_when_empty_and_text_escaped(self):
        tabs = func_body("projTabs")
        self.assertIn("['api', 'permissions', 'migrations'].includes(k) || n > 0", tabs)
        api = func_body("vProject")[func_body("vProject").index("tab === 'api'"):func_body("vProject").index("tab === 'permissions'")]
        for field in ("s.summary", "e.summary", "e.route", "e.name", "s.name"):
            self.assertRegex(api, rf"esc\({re.escape(field)}")
            self.assertNotRegex(api, rf"\$\{{{re.escape(field)}\}}")

    def test_token_cards_on_every_dashboard(self):
        self.assertIn("tokenBlock(", func_body("vFindings"))
        self.assertIn("tokenBlock(TOK && TOK.projects[p]", func_body("vProject"))
        self.assertIn("tokenBlock(ts", func_body("vObservations"))
        tb = func_body("tokenBlock")
        self.assertIn("s.fmt.", tb)
        self.assertIn("shmem tokens backfill", tb)
        self.assertNotIn("/ 4", tb)  # the page does no token arithmetic


if __name__ == "__main__":
    unittest.main()
