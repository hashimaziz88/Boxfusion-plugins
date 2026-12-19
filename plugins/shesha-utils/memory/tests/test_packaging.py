import base64
import json
import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "build_backend"))
import shmem_build  # noqa: E402


class PackagingTests(unittest.TestCase):
    def test_wheel_has_code_template_command_and_a_valid_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            name = shmem_build.build_wheel(tmp)
            self.assertRegex(name, r"^shmem-\d+\.\d+\.\d+-py3-none-any\.whl$")
            with zipfile.ZipFile(Path(tmp) / name) as z:
                names = set(z.namelist())
                self.assertIn("shmem/cli.py", names)
                self.assertIn("shmem/view_template.html", names)
                self.assertIn("shmem_vector/hybrid.py", names)
                self.assertFalse(any("__pycache__" in n or n.startswith("tests/") for n in names))
                dist = next(n.split("/")[0] for n in names if n.endswith(".dist-info/METADATA"))
                self.assertIn(b"shmem = shmem.cli:main", z.read(f"{dist}/entry_points.txt"))
                for line in z.read(f"{dist}/RECORD").decode().splitlines():
                    path, digest, size = line.split(",")
                    if not digest:
                        continue
                    data = z.read(path)
                    want = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
                    self.assertEqual((digest, int(size)), (f"sha256={want}", len(data)), path)

    def test_version_has_one_source(self):
        sys.path.insert(0, str(ROOT / "engine"))
        import shmem
        from shmem import status
        self.assertEqual(shmem_build._version(), shmem.__version__)
        self.assertEqual(status.VERSION, shmem.__version__)

    def test_sdist_rebuilds_from_itself(self):
        import tarfile
        with tempfile.TemporaryDirectory() as tmp:
            name = shmem_build.build_sdist(tmp)
            with tarfile.open(Path(tmp) / name) as t:
                members = t.getnames()
            self.assertTrue(any(m.endswith("build_backend/shmem_build.py") for m in members))
            self.assertTrue(any(m.endswith("engine/shmem/cli.py") for m in members))


PLUGIN = ROOT.parent
PLACEHOLDER = "${user_config.python_cmd}"


class LaunchCommandTests(unittest.TestCase):
    """macOS has no `python`: every memory hook and the MCP server run the Python named by the python_cmd option."""

    def setUp(self):
        self.manifest = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.hooks = json.loads((PLUGIN / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]

    def entries(self):
        return [(event, h) for event, groups in self.hooks.items() for g in groups for h in g["hooks"]]

    def test_python_cmd_option_defaults_to_python_and_is_not_sensitive(self):
        opt = self.manifest["userConfig"]["python_cmd"]
        self.assertEqual((opt["type"], opt["default"]), ("string", "python"))
        self.assertFalse(opt.get("sensitive", False))

    def test_every_memory_hook_runs_python_cmd_in_exec_form(self):
        memory = [(e, h) for e, h in self.entries() if "memory/adapters/hook.py" in json.dumps(h)]
        self.assertEqual(len(memory), 8)
        for event, h in memory:
            self.assertEqual(h["command"], PLACEHOLDER, event)  # exec form: the value is never passed to a shell
            self.assertEqual(h["args"][0], "${CLAUDE_PLUGIN_ROOT}/memory/adapters/hook.py", event)

    def test_logger_hooks_are_left_in_shell_form(self):
        logger = [h for _, h in self.entries() if "cc_logger.py" in h["command"]]
        self.assertEqual(len(logger), 5)
        for h in logger:
            self.assertNotIn("user_config", h["command"])
            self.assertNotIn("args", h)

    def test_mcp_server_runs_python_cmd(self):
        server = self.manifest["mcpServers"]["shesha-memory"]
        self.assertEqual(server["command"], PLACEHOLDER)
        self.assertEqual(server["args"], ["${CLAUDE_PLUGIN_ROOT}/memory/adapters/mcp_server.py"])


if __name__ == "__main__":
    unittest.main()
