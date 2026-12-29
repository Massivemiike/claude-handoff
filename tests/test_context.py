"""Moving what Claude learned: memory, instructions and skills. All data here is invented."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

_STATE = tempfile.mkdtemp(prefix="ch-state-")
os.environ["CLAUDE_HANDOFF_HOME"] = _STATE  # before the import: the tool picks its state folder at load
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import claude_handoff as ch  # noqa: E402


def quiet(*_):
    pass


def put(path: Path, text: str, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    if mtime:
        os.utime(path, (mtime, mtime))
    return path


def tree(top: Path) -> dict:
    return {f.relative_to(top).as_posix(): f.read_bytes() for f in top.rglob("*") if f.is_file()}


class PC:
    """An invented PC: a home folder, a Claude folder, one account and one project."""

    def __init__(self, top: Path):
        self.home = top
        self.config = top / ".claude"
        self.projects = self.config / "projects"
        self.project = top / "work" / "widget"
        self.root = top / "appdata"
        acct = self.root / ch.SESSIONS_DIRNAME / str(uuid.uuid4()) / str(uuid.uuid4())
        acct.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        self.project.mkdir(parents=True)

    def accounts(self):
        return ch.scan([self.root], [self.projects])

    @property
    def memory(self) -> Path:
        return self.projects / ch.encode_project_dir(str(self.project)) / "memory"

    def add_session(self):
        cli, sid = str(uuid.uuid4()), "local_" + str(uuid.uuid4())
        line = {"type": "user", "cwd": str(self.project), "timestamp": "2026-01-02T03:04:05.000Z"}
        put(self.projects / ch.encode_project_dir(str(self.project)) / f"{cli}.jsonl", json.dumps(line, separators=(",", ":")) + "\n")
        record = {"sessionId": sid, "cliSessionId": cli, "cwd": str(self.project), "title": "Invented", "createdAt": 1}
        put(self.accounts()[0].path / f"{sid}.json", json.dumps(record))


class Base(unittest.TestCase):
    def setUp(self):
        self.top = Path(tempfile.mkdtemp(prefix="ch-"))
        self.addCleanup(shutil.rmtree, self.top, True)
        self.a, self.b = PC(self.top / "a"), PC(self.top / "b")
        for patch in (mock.patch.object(ch, "STATE_DIR", self.top / "state"),
                      mock.patch.object(Path, "home", return_value=self.top / "nobody"),
                      mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.a.config)})):
            patch.start()
            self.addCleanup(patch.stop)
        self.zip = self.top / "move.zip"
        self.lines: list[str] = []

    def fill(self):
        a = self.a
        a.add_session()
        put(a.memory / "MEMORY.md", "- [Build](build.md): how to build\n", 2000)
        put(a.memory / "build.md", "new build notes", 2000)
        put(a.memory / "feedback_token_use.md", "be economical")
        put(a.config / "CLAUDE.md", "user instructions")
        put(a.config / "skills" / "demo" / "SKILL.md", "a skill")
        put(a.config / "workflows" / "w.js", "a workflow")
        put(a.config / "plans" / "p.md", "a plan")
        put(a.config / "plugins" / "installed_plugins.json", json.dumps({"plugins": {"demo@market": [{"x": "y"}]}}))
        put(a.project / "CLAUDE.md", "project instructions, see @../shared.md and `@ignored.md`")
        put(a.project.parent / "shared.md", "outside")
        put(a.project / "HANDOFF.md", "where we are")
        put(a.project / "sub" / "CLAUDE.md", "sub instructions")
        put(a.project / "sub" / ".claude" / "rules" / "r.md", "a rule")
        for secret in (a.config / ".credentials.json", a.config / "settings.json", a.project / ".env",
                       a.project / ".mcp.json", a.project / ".claude" / "settings.local.json",
                       a.config / "skills" / "demo" / "api_token.json", a.config / "skills" / "demo" / "x.pem",
                       a.memory / "secrets.md"):
            put(secret, "SECRET-VALUE")
        put(a.project / "node_modules" / "CLAUDE.md", "dependency")

    def export(self, **kw):
        sessions = [s for acct in self.a.accounts() for s in acct.sessions]
        ch.export_bundle(sessions, self.zip, log=self.lines.append, config_dir=self.a.config, **kw)

    def load(self, **kw):
        bundle = ch.Bundle(self.zip)
        try:
            return ch.import_bundle(bundle, None, self.b.accounts()[:1], {str(self.a.project): str(self.b.project)},
                                    projects_dirs=[self.b.projects], log=self.lines.append, **kw)
        finally:
            bundle.close()

    def rewrite(self, change):
        """Alter the zip's manifest; change(manifest) returns extra entries to add."""
        with zipfile.ZipFile(self.zip) as z:
            data = {n: z.read(n) for n in z.namelist()}
        manifest = json.loads(data[ch.MANIFEST_NAME])
        for name, body in (change(manifest) or {}).items():
            data[name] = body
            manifest["files"][name] = {"sha256": ch.sha256(body), "size": len(body)}
        data[ch.MANIFEST_NAME] = json.dumps(manifest).encode()
        with zipfile.ZipFile(self.zip, "w") as z:
            for name, body in data.items():
                z.writestr(name, body)


class ContextTest(Base):
    def test_round_trip_to_another_home(self):
        self.fill()
        self.export()
        self.load()
        b = self.b
        self.assertEqual((b.memory / "build.md").read_text(), "new build notes")
        self.assertEqual((b.memory / "build.md").stat().st_mtime, 2000)
        self.assertTrue((b.memory / "feedback_token_use.md").is_file())
        for rel in ("CLAUDE.md", "skills/demo/SKILL.md", "workflows/w.js", "plans/p.md"):
            self.assertTrue((b.config / rel).is_file(), rel)
        for rel in ("CLAUDE.md", "HANDOFF.md", "sub/CLAUDE.md", "sub/.claude/rules/r.md"):
            self.assertTrue((b.project / rel).is_file(), rel)
        self.assertFalse((b.project / "node_modules").exists())
        with zipfile.ZipFile(self.zip) as z:
            manifest = json.loads(z.read(ch.MANIFEST_NAME))
        self.assertEqual(manifest["plugins"], ["demo@market"])
        self.assertEqual([Path(p).name for p in manifest["externalImports"]], ["shared.md"])
        self.assertIn("demo@market", "\n".join(self.lines))

    def test_secrets_never_in_zip(self):
        self.fill()
        self.export()
        with zipfile.ZipFile(self.zip) as z:
            for name in z.namelist():
                self.assertNotIn(b"SECRET-VALUE", z.read(name), name)
        self.assertIn("Left out on purpose", "\n".join(self.lines))

    def test_no_memory_leaves_it_all_out(self):
        self.fill()
        self.export(include_memory=False)
        with zipfile.ZipFile(self.zip) as z:
            self.assertEqual([n for n in z.namelist() if n.startswith(("memory/", "context/"))], [])

    def test_newer_memory_wins_and_older_does_not(self):
        self.fill()
        self.export()
        put(self.b.memory / "build.md", "old notes", 1000)
        put(self.b.memory / "feedback_token_use.md", "newer here", 4_000_000_000 - 1)
        put(self.b.memory / "MEMORY.md", "- local line\n")
        put(self.b.config / "CLAUDE.md", "mine")
        put(self.b.config / "skills" / "demo" / "SKILL.md", "my skill")
        self.load()
        self.assertEqual((self.b.memory / "build.md").read_text(), "new build notes")
        self.assertEqual((self.b.memory / "feedback_token_use.md").read_text(), "newer here")
        index = (self.b.memory / "MEMORY.md").read_text()
        self.assertIn("local line", index)
        self.assertIn("build.md", index)
        self.assertEqual((self.b.config / "CLAUDE.md").read_text(), "mine")
        self.assertEqual((self.b.config / "CLAUDE.from-handoff.md").read_text(), "user instructions")
        self.assertEqual(sorted(p.name for p in (self.b.config / "skills" / "demo").iterdir()), ["SKILL.md"])

    def test_double_import_is_a_no_op_and_undo_restores(self):
        self.fill()
        self.export()
        put(self.b.memory / "build.md", "old notes", 1000)
        put(self.b.config / "CLAUDE.md", "mine")
        before = tree(self.b.home)
        self.load()
        after = tree(self.b.home)
        self.load()
        self.assertEqual(tree(self.b.home), after)
        ch.undo_last(log=quiet)  # the second import changed nothing, so this undoes the first
        self.assertEqual(tree(self.b.home), before)

    def test_newer_handoff_wins_and_older_does_not(self):
        self.fill()
        put(self.a.project / "HANDOFF.md", "where we are", 2000)
        self.export()
        mine = self.b.project / "HANDOFF.md"
        put(mine, "stale", 1000)
        self.load()
        self.assertEqual(mine.read_text(), "where we are")
        self.assertEqual(mine.stat().st_mtime, 2000)
        self.assertIn("Read HANDOFF.md, the testing record and your memory first", "\n".join(self.lines))
        once = tree(self.b.home)
        self.load()
        self.assertEqual(tree(self.b.home), once)
        ch.undo_last(log=quiet)
        self.assertEqual(mine.read_text(), "stale")
        put(mine, "later work", 3000)
        self.load()
        self.assertEqual(mine.read_text(), "later work")
        self.assertFalse((self.b.project / "HANDOFF.from-handoff.md").exists())

    def test_old_zip_without_context_or_dates(self):
        self.fill()
        self.export()

        def old(manifest):
            for key in ("context", "plugins", "externalImports"):
                manifest.pop(key)
            for info in manifest["files"].values():
                info.pop("mtime", None)
        self.rewrite(old)
        put(self.b.memory / "build.md", "local notes")
        self.load()
        self.assertEqual((self.b.memory / "build.md").read_text(), "local notes")
        self.assertEqual((self.b.memory / "build.from-handoff.md").read_text(), "new build notes")
        self.assertIn("(build.from-handoff.md)", (self.b.memory / "MEMORY.md").read_text())
        once = tree(self.b.home)
        self.load()
        self.assertEqual(tree(self.b.home), once)

    def test_crafted_entries_are_rejected(self):
        self.fill()
        self.export()
        original = self.zip.read_bytes()
        bad = [("user", "settings.json"), ("user", "hooks/h.sh"), ("user", "skills/../settings.json"),
               ("user", "projects/x.jsonl"), ("user", "skills/p/.claude-plugin/plugin.json"),
               ("user", "skills/p/hooks.json"), ("project", ".claude/settings.json"), ("project", ".mcp.json"),
               ("project", "src/main.py"), ("project", ".git/CLAUDE.md"), ("project", "../CLAUDE.md")]
        for scope, rel in bad:
            self.zip.write_bytes(original)

            def add(manifest):
                prefix = "context/user" if scope == "user" else "context/project/9"
                manifest["context"].append({"scope": scope, "cwd": str(self.a.project), "prefix": prefix, "files": [rel]})
                return {f"{prefix}/{rel}": b"{}"}
            self.rewrite(add)
            with self.assertRaises(ValueError, msg=rel):
                ch.Bundle(self.zip)

        self.zip.write_bytes(original)
        self.rewrite(lambda m: m["context"].append({"scope": "project", "cwd": str(self.top / "elsewhere" / "x"),
                                                    "for": str(self.a.project), "prefix": "context/project/9",
                                                    "files": []}))
        with self.assertRaises(ValueError):
            ch.Bundle(self.zip)

    def test_one_target_only(self):
        self.fill()
        self.export()
        bundle = ch.Bundle(self.zip)
        self.addCleanup(bundle.close)
        account = self.b.accounts()[0]
        for targets in ([], [account, account]):
            with self.assertRaises(ValueError):
                ch.import_bundle(bundle, None, targets, {}, projects_dirs=[self.b.projects], log=quiet)
        for value in ("all", "one,two"):
            args = mock.Mock(import_zip=str(self.zip), target=value, export=None, undo=False, copy=None, inspect=None, testing_report=None,
                             dry_run=True, data_root=[str(self.b.root)], projects_dir=[str(self.b.projects)])
            with self.assertRaisesRegex(SystemExit, "one account at a time"):
                ch.run_cli(args)

    def test_dry_run_writes_nothing(self):
        self.fill()
        self.export()
        put(self.b.memory / "build.md", "old notes", 1000)
        before = sorted(p.as_posix() for p in self.b.home.rglob("*"))
        self.load(dry_run=True)
        self.assertEqual(sorted(p.as_posix() for p in self.b.home.rglob("*")), before)

    def test_git_root_and_settings_memory_folder(self):
        self.a.add_session()
        repo = self.a.project.parent
        (repo / ".git").mkdir()
        put(self.a.projects / ch.encode_project_dir(str(repo)) / "memory" / "root.md", "root note", 2000)
        self.export()
        (self.b.project.parent / ".git").mkdir()
        self.load()
        home = self.b.projects / ch.encode_project_dir(str(self.b.project.parent)) / "memory"
        self.assertEqual((home / "root.md").read_text(), "root note")

        chosen = self.top / "chosen"
        put(chosen / "kept.md", "from the chosen folder")
        put(chosen / "data.bin", "not a note")
        put(self.a.config / "settings.json", json.dumps({"autoMemoryDirectory": str(chosen), "apiKey": "SECRET-VALUE"}))
        self.export()
        with zipfile.ZipFile(self.zip) as z:
            names = z.namelist()
            self.assertTrue(any(n.endswith("/kept.md") for n in names))
            self.assertFalse(any(n.endswith(("data.bin", "settings.json")) for n in names))
        put(self.b.config / "settings.json", json.dumps({"autoMemoryDirectory": str(self.top / "there")}))
        self.load()
        self.assertTrue((self.top / "there" / "kept.md").is_file())


    def test_very_long_name_does_not_spoil_the_zip(self):
        self.fill()
        rel = "skills/" + "/".join(["d" * 90] * 4) + "/" + "f" * 22 + ".md"
        self.assertTrue(ch.safe_rel(rel))
        put(ch.long_path(self.a.config) / rel, "deep")
        self.export()
        self.load()
        self.assertTrue((self.b.memory / "build.md").is_file())

    def test_memory_subfolder_named_like_a_topic_travels(self):
        self.fill()
        put(self.a.memory / "token-usage" / "note.md", "a note")
        self.export()
        self.load()
        self.assertTrue((self.b.memory / "token-usage" / "note.md").is_file())

    def test_more_key_and_env_files_stay_behind(self):
        for name in ("prod.env", "id_ecdsa", "putty.ppk"):
            self.assertTrue(ch.left_out_reason(name), name)


def tearDownModule():
    shutil.rmtree(_STATE, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
