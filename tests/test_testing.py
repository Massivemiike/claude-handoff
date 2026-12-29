"""The testing record: which tests a project relies on, worked out from transcripts. All data is invented."""
import contextlib
import io
import json
import unittest
import uuid
import zipfile
from unittest import mock

from test_context import Base, ch, put, quiet, tree

SECRET = "Zq9xV2mK7pL4tR8wN3cY6bH1"


class Runs:
    """Lines of an invented transcript: shell calls and their results."""

    def __init__(self, cwd):
        self.cwd, self.lines, self.minute = str(cwd), [], 0

    def run(self, command, output="", error=False, tool="Bash", result=True):
        self.minute += 1
        call = "toolu_" + uuid.uuid4().hex[:10]
        when = f"2026-01-02T03:{self.minute:02d}:00.000Z"
        self.add("assistant", when, [{"type": "tool_use", "id": call, "name": tool, "input": {"command": command}}])
        if result:
            self.add("user", when, [{"type": "tool_result", "tool_use_id": call, "content": output, "is_error": error}])

    def add(self, kind, when, content):
        self.lines.append(json.dumps({"type": kind, "cwd": self.cwd, "timestamp": when,
                                      "message": {"content": content}}, separators=(",", ":")))

    def text(self):
        return "\n".join(self.lines) + "\n"


class ExtractTest(unittest.TestCase):
    def commands(self, shell, powershell=False):
        return ch.check_commands(shell, powershell)

    def test_recognised(self):
        for cmd in ("pytest -q", "python -m unittest discover -s tests", "python tests/test_thing.py", "tox -e py",
                    "npm test", "npm run lint", "pnpm run typecheck", "yarn build", "bun test", "npx vitest run",
                    "npx playwright test", "go test ./...", "cargo clippy", "dotnet test", "mvn -q test",
                    "./gradlew check", "bundle exec rspec", "Invoke-Pester", "tsc --noEmit", "eslint src", "ruff check .",
                    "mypy app", "shellcheck x.sh", "make check", "./scripts/smoke.sh", "python app.py --smoke",
                    "CI=true npm run test:e2e", "timeout 60 pytest", "uv run pytest"):
            self.assertEqual(len(self.commands(cmd)), 1, cmd)

    def test_false_positives(self):
        for cmd in ('git commit -m "add pytest and npm test"', 'grep -rn "npm test" .', "echo pytest", "ls tests",
                    "pip install pytest", "npm install jest", "which pytest", "pytest --version", "test -f x.py",
                    "python make_latest.py", 'python -c "import pytest"', "cat jest.config.js", "tsc -w",
                    "git commit -m \"$(cat <<'EOF'\nfix\npytest\nEOF\n)\"", "# pytest", "npm run dev", "F=$(ls test_a.py test_b.py)", "test_backup_*.py"):
            self.assertEqual(self.commands(cmd), [], cmd)

    def test_compound_keeps_the_folder(self):
        self.assertEqual(self.commands('cd web && npm install && npm test 2>&1 | tail -20; echo done'),
                         ["cd web && npm test"])
        self.assertEqual(self.commands("Set-Location web; npx jest", True), ["Set-Location web && npx jest"])

    def test_throwaway_folders_and_variables(self):
        self.assertEqual(self.commands('cd "$S/wt" && node --test a.test.js'), ["node --test a.test.js"])
        self.assertEqual(self.commands("cd /r/.claude/worktrees/x && pytest"), ["pytest"])
        self.assertEqual(self.commands("for f in *; do node --test $f; done"), [])
        self.assertEqual(ch.outcome_of("# tests 2\n# pass 2\n# fail 0", False), "passed")
        self.assertEqual(ch.outcome_of("# pass 1\n# fail 1", False), "failed")

    def test_redaction(self):
        for cmd in (f"API_KEY={SECRET} pytest", f"pytest --token {SECRET}", f"npm test -- --password={SECRET}",
                    f"pytest --url https://user:{SECRET}@host.invalid/x", f"pytest -H 'Authorization: Bearer {SECRET}'",
                    f"pytest {SECRET}", "DB_PASSWORD=hunter2 pytest"):
            for out in self.commands(cmd):
                self.assertNotIn(SECRET, out)
                self.assertNotIn("hunter2", out)
        self.assertEqual(self.commands('node --test --test-name-pattern="a b" x.test.js'),
                         ['node --test --test-name-pattern="a b" x.test.js'])
        self.assertEqual(self.commands("API_KEY=abc pytest -k login"), ["API_KEY=*** pytest -k login"])

    def test_more_secret_shapes(self):
        for cmd in ("pytest -u admin:hunter2", "npm test -- --user=admin:hunter2", "pytest --pass hunter2",
                    "pytest -H 'X-Api-Key: hunter2'", "npm test -- --header 'Cookie: s=hunter2'",
                    "Invoke-Pester -Password:hunter2"):
            for out in self.commands(cmd):
                self.assertNotIn("hunter2", out, cmd)
        self.assertEqual(self.commands("npx jest --passWithNoTests src"), ["npx jest --passWithNoTests src"])

    def test_variants_share_one_slot(self):
        r = Runs("/w")
        for i in range(60):
            r.run(f"pytest tests/test_{i}.py -q", "1 passed")
            r.run(f"python -m pytest -k case{i}", "1 passed")
            r.run(f"python tests/test_{i}.py", "ok")
            r.run(f"node --test src/m{i}.test.js", "ok")
        r.run("npm run lint", "ok")
        for i in range(50):
            r.run(f"pytest pkg{i}", "ok")
        found: dict = {}
        ch.scan_transcript([x.encode() for x in r.lines], "0" * 8, found, set())
        raw = list(found.values())
        got = ch.merge_commands(raw)
        by = {e["cmd"]: e for e in got}
        for want in ("pytest", "python -m pytest", "python tests/test_*.py", "node --test", "npm run lint"):
            self.assertIn(want, by)
        self.assertEqual(sum(by["node --test"]["seen"].values()), 60)
        self.assertEqual(len(by["node --test"]["examples"]), 3)
        self.assertEqual(len(got), ch.RECORD_LIMIT)
        block = ch.render_block({"commands": got, "suites": [], "ci": []}, "2026-01-02")
        again = ch.merge_commands(ch.parse_note(block)[0]["commands"], raw)
        self.assertEqual(ch.render_block({"commands": again, "suites": [], "ci": []}, "2026-01-02"), block)

    def test_removed_copies_of_the_project_fold_together(self):
        here = str(ch.Path(__file__).resolve().parent.parent)
        entry = {"cmd": "cd no-such-copy && pytest", "folder": here}
        self.assertEqual(ch.without_missing_folder(entry)["cmd"], "pytest")
        for kept in ("cd tests && pytest", "cd /c/elsewhere && pytest"):
            self.assertEqual(ch.without_missing_folder({**entry, "cmd": kept})["cmd"], kept)
        self.assertEqual(ch.general_command("node --test --test-reporter=tap a.test.js")[0], "node --test")

    def test_general_command(self):
        for cmd, want in (("node --test a/x.test.cjs b.test.cjs", "node --test"),
                          ("python -m unittest test_thing -k one", "python -m unittest"),
                          ("python -I t/test_a.py Some.test_it Other", "python t/test_*.py"),
                          ("node --test a.test.js b.test.js c.te ...", "node --test")):
            self.assertEqual(ch.general_command(cmd)[0], want)

    def test_stray_marker_keeps_hand_text(self):
        text = f"{ch.BEGIN_MARK}\nmine\n\n{ch.BEGIN_MARK}\n{ch.END_MARK}\ntail\n"
        _, before, after = ch.parse_note(text)
        self.assertIn("mine", before)
        self.assertIn("tail", after)
        self.assertEqual(ch.parse_note(f"see {ch.END_MARK}\n")[1], f"see {ch.END_MARK}\n")

    def test_outcomes_and_corrupt_lines(self):
        r = Runs("/w")
        r.run("pytest a", "3 passed in 1s")
        r.run("pytest b", "1 failed, 2 passed", error=True)
        r.run("pytest c", "boom", error=True)
        r.run("pytest d", "hello")
        r.run("pytest e", result=False)
        r.run("pytest f", "The user doesn't want to proceed", error=True)
        r.run("pytest a", "3 passed")
        lines = [x.encode() for x in ['{"type":"tool_use" "Bash" pytest broken', '"tool_use" "Bash" test', *r.lines]]
        found: dict = {}
        ch.scan_transcript(lines, "0" * 8, found, set())
        got = {e["cmd"]: (e["result"], sum(e["seen"].values())) for e in found.values() if e["seen"]}
        self.assertEqual(got, {"pytest a": ("passed", 2), "pytest b": ("failed", 1),
                               "pytest c": ("ended with an error", 1), "pytest d": ("finished", 1),
                               "pytest e": ("no result recorded", 1)})

    def test_cancel(self):
        progress = ch.Progress()
        progress.cancel()
        with self.assertRaises(ch.Cancelled):
            ch.scan_transcript([b"x"], "0" * 8, {}, set(), progress)


class MoveTest(Base):
    def fill_tests(self):
        a = self.a
        a.add_session()
        r = Runs(a.project)
        r.run("pytest -q", "3 passed")
        r.run(f"cd {a.project} && npm test", "ok")
        transcript = next(a.projects.rglob("*.jsonl"))
        put(transcript, transcript.read_text() + r.text())
        side = Runs(a.project)
        side.run("ruff check .", "fine")
        put(transcript.with_suffix("") / "subagents" / "agent-1.jsonl", side.text())
        put(a.project / "package.json", json.dumps({"scripts": {"test": "vitest run", "start": "x"}}))
        put(a.project / "tests" / "test_x.py", "")
        put(a.project / ".github" / "workflows" / "ci.yml", "jobs:\n  x:\n    steps:\n      - run: pytest\n")

    @property
    def source(self):
        target = self.target.path
        return next(a for a in self.a.accounts() if a.path != target)

    @property
    def target(self):
        """The one other account on the same PC."""
        folder = self.a.root / ch.SESSIONS_DIRNAME / "11111111-1111-1111-1111-111111111111" / str(uuid.UUID(int=2))
        if not folder.exists():
            put(folder / f"local_{uuid.UUID(int=3)}.json",
                json.dumps({"sessionId": f"local_{uuid.UUID(int=3)}", "cwd": str(self.a.project), "createdAt": 1}))
        return next(a for a in self.a.accounts() if a.path.name == folder.name)

    def note(self, pc):
        return (pc.memory / ch.RECORD_NAME).read_text()

    def copy(self, **kw):
        source = self.source
        target = self.target
        ch.copy_sessions(source.sessions, source, target, log=self.lines.append, **kw)

    def test_copy_writes_merges_repeats_and_undoes(self):
        self.fill_tests()
        put(self.a.memory / "MEMORY.md", "- [Build](build.md): how to build\n")
        before = tree(self.a.home)
        self.copy(dry_run=True)
        self.assertFalse((self.a.memory / ch.RECORD_NAME).exists())
        self.copy()
        note = self.note(self.a)
        for want in ("`pytest -q`", "`ruff check .`", "script `test` = `vitest run`", "test folder tests/ (1 file(s))",
                     "ci.yml runs `pytest`", "runs: 1", "passed", "type: project"):
            self.assertIn(want, note)
        index = (self.a.memory / "MEMORY.md").read_text()
        self.assertEqual(index.count("(testing-handoff.md)"), 1)
        self.assertIn("build.md", index)
        self.assertIn("run the tests to confirm", "\n".join(self.lines))
        once = tree(self.a.memory)
        with mock.patch.object(ch.dt, "date", wraps=ch.dt.date) as date:
            date.today.return_value = ch.dt.date(2030, 1, 1)
            self.copy()
        self.assertEqual(tree(self.a.memory), once)
        ch.undo_last(log=quiet)
        self.assertEqual(tree(self.a.memory), {"MEMORY.md": before[(self.a.memory / "MEMORY.md")
                                                                   .relative_to(self.a.home).as_posix()]})

    def test_added_lines_are_kept_and_counts_grow(self):
        self.fill_tests()
        self.copy()
        path = self.a.memory / ch.RECORD_NAME
        put(path, self.note(self.a) + "\nRun the slow suite on Fridays.\n")
        r = Runs(self.a.project)
        r.minute = 30
        r.run("pytest -q", "1 failed", error=True)
        transcript = next(self.a.projects.rglob("*.jsonl"))
        put(transcript, transcript.read_text() + r.text())
        self.copy()
        note = self.note(self.a)
        self.assertIn("Run the slow suite on Fridays.", note)
        record = ch.parse_note(note)[0]
        entry = next(e for e in record["commands"] if e["cmd"] == "pytest -q")
        self.assertEqual((sum(entry["seen"].values()), entry["result"]), (2, "failed"))

    def test_export_import_with_remap(self):
        self.fill_tests()
        source = tree(self.a.home)
        self.export()
        self.assertEqual(tree(self.a.home), source)
        self.load(dry_run=True)
        self.assertFalse((self.b.memory / ch.RECORD_NAME).exists())
        before = tree(self.b.home)
        self.load()
        note = self.note(self.b)
        self.assertIn(f"`cd {self.b.project} && npm test`", note)
        self.assertNotIn(str(self.a.project), note)
        self.assertIn("vitest run", note)  # from the zip: the project folder here is still empty
        once = tree(self.b.home)
        self.load()
        self.assertEqual(tree(self.b.home), once)
        ch.undo_last(log=quiet)
        self.assertEqual(tree(self.b.home), before)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            bundle = ch.Bundle(self.zip)
            ch.print_bundle(bundle, [self.b.projects])
            bundle.close()
        self.assertIn("Testing record for", out.getvalue())

    def test_old_zip_gets_a_record_from_its_transcripts(self):
        self.fill_tests()
        self.export()
        self.rewrite(lambda m: m.pop("testing") and None)
        self.load()
        self.assertIn("`pytest -q`", self.note(self.b))
        self.assertIn("`ruff check .`", self.note(self.b))

    def test_note_already_in_source_memory_is_merged(self):
        self.fill_tests()
        self.copy()
        self.export()
        put(self.b.memory / ch.RECORD_NAME, "My own testing notes.\n")
        self.load()
        note = self.note(self.b)
        self.assertTrue(note.startswith("My own testing notes."))
        self.assertEqual(note.count(ch.BEGIN_MARK), 1)
        self.assertFalse((self.b.memory / "testing-handoff.from-handoff.md").exists())
        once = tree(self.b.home)
        self.load()
        self.assertEqual(tree(self.b.home), once)

    def test_no_tests_no_memory_and_failure(self):
        self.a.add_session()
        self.copy()
        self.assertFalse(self.a.memory.exists())
        self.assertIn("no tests or checks found", "\n".join(self.lines))
        self.fill_tests()
        self.copy(include_memory=False)
        self.assertFalse((self.a.memory / ch.RECORD_NAME).exists())
        with mock.patch.object(ch, "transcript_runs", side_effect=RuntimeError("invented")):
            self.copy()
            self.export()
        self.assertIn("not made (invented)", "\n".join(self.lines))


if __name__ == "__main__":
    unittest.main()
