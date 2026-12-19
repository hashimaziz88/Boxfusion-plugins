"""Runs the viewer's script in node when node is on PATH: the whole script must parse, and the pure block (string
builders, the router, the entity diagram) must behave. Skipped without node; the Python tests stay the gate."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem import view

NODE = shutil.which("node")
TEMPLATE = view.TEMPLATE.read_text(encoding="utf-8")
SCRIPTS = re.findall(r"<script>(.*?)</script>", TEMPLATE, re.S)
MAIN = SCRIPTS[-1]
PURE = MAIN[MAIN.index("// ==== pure ===="):MAIN.index("// ==== end pure ====")]

DRIVER = r"""
const vm = require('vm');
const fs = require('fs');
const ctx = vm.createContext({ URLSearchParams, console, encodeURIComponent, decodeURIComponent });
vm.runInContext(fs.readFileSync(process.argv[2], 'utf8') + `
;globalThis.__x = { esc, render, inline, parseHash, erdSvg, entityMarkdown, emptyState, table, card, ROUTES };`, ctx);
const x = ctx.__x, out = {};
out.esc = x.esc('<a"');
out.missing = x.render('[[Missing]]');
out.parsed = (() => { const r = x.parseHash('#/p/lakesidecrm/entities?q=loan&ns=X', () => false); return { v: r.v, p: r.p, tab: r.tab, q: r.qs.get('q'), ns: r.qs.get('ns'), path: r.path }; })();
out.legacy = (() => { const r = x.parseHash('#note-abc', id => id === 'note-abc'); return { v: r.v, id: r.id }; })();
out.overview = (() => { const r = x.parseHash('#/p/alpha', () => false); return { v: r.v, p: r.p, tab: r.tab }; })();
out.note = (() => { const r = x.parseHash('#/n/a%2Fb', () => false); return { v: r.v, id: r.id }; })();
out.module = (() => { const r = x.parseHash('#/m/Shesha.Enterprise', () => false); return { v: r.v, m: r.m }; })();
out.unknown = x.parseHash('#/nope/1', () => false).v;
out.bad = x.parseHash('#/search/%E0%A4%A', () => false).v;
const props = [{ name: 'Name', type: 'string', kind: 'scalar' }];
const from = []; for (let i = 0; i < 20; i++) from.push({ cls: 'Src' + i, prop: 'Target' });
const svg = x.erdSvg('alpha', 'Target', { class_name: 'Target', properties: props }, { from, to: [], reflists: [{ prop: 'S', type: 'RefListS' }], external: [{ prop: 'U', type: 'User' }] }, c => true);
out.erd_in = (svg.match(/class="erd-in"/g) || []).length;
out.erd_more = svg.includes('+5 more');
out.erd_ext = svg.includes('class="ext erd-out"');
out.erd_escaped = !x.erdSvg('a', '<b>', { class_name: '<b>', properties: [] }, {}, () => false).includes('<b>');
out.md = x.entityMarkdown('alpha', { class_name: 'Target', summary: 'S', properties: [{ name: 'A|B', type: 'int', doc: 'pipe' }] }, { to: [], from: from.slice(0, 1) });
out.empty = x.emptyState({ title: 'No match for "<x>"', clear: 'ef', cmd: 'shmem view' });
out.row = x.table(['A'], [{ go: '#/n/1', cells: ['<b>x</b>'] }]);
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "node is not on PATH")
class ViewerScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        for i, s in enumerate(SCRIPTS):
            (d / f"script{i}.js").write_text(s, encoding="utf-8")
        (d / "pure.js").write_text(PURE, encoding="utf-8")
        (d / "driver.js").write_text(DRIVER, encoding="utf-8")
        cls.dir = d

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_every_script_parses(self):
        for i in range(len(SCRIPTS)):
            r = subprocess.run([NODE, "--check", str(self.dir / f"script{i}.js")], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_pure_block_has_no_dom_access(self):
        self.assertNotRegex(PURE, r"\bdocument\.|\bwindow\.|\blocation\.|\$\(")

    def test_pure_block_behaviour(self):
        r = subprocess.run([NODE, str(self.dir / "driver.js"), str(self.dir / "pure.js")], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["esc"], "&lt;a&quot;")
        self.assertIn('class="missing"', out["missing"])
        self.assertEqual(out["parsed"], {"v": "project", "p": "lakesidecrm", "tab": "entities", "q": "loan", "ns": "X",
                                         "path": "p/lakesidecrm/entities"})
        self.assertEqual(out["legacy"], {"v": "note", "id": "note-abc"})
        self.assertEqual(out["overview"], {"v": "project", "p": "alpha", "tab": ""})
        self.assertEqual(out["note"], {"v": "note", "id": "a/b"})
        self.assertEqual(out["module"], {"v": "module", "m": "Shesha.Enterprise"})
        self.assertEqual((out["unknown"], out["bad"]), ("findings", "search"))
        self.assertEqual((out["erd_in"], out["erd_more"], out["erd_ext"], out["erd_escaped"]), (15, True, True, True))
        self.assertIn("| Field | Type | Meaning |", out["md"])
        self.assertIn("A\\|B", out["md"])
        self.assertIn("- Src0.Target", out["md"])
        self.assertIn("&lt;x&gt;", out["empty"])
        self.assertIn('data-clear="ef"', out["empty"])
        self.assertIn('<a class="rl" href="#/n/1">', out["row"])


if __name__ == "__main__":
    unittest.main()
