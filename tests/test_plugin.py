"""Checks the hook wiring that injects the reuse-first convention."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTEXT_CAP = 10_000  # Claude Code's per-string limit on hook context


def hook_config(event):
    [entry] = json.loads((ROOT / "hooks" / "hooks.json").read_text())["hooks"][event]
    [hook] = entry["hooks"]
    return entry, hook


def run_hook(event, plugin_root=ROOT, path=None, data_dir=None, codex=False, **fields):
    """Run the hook as Claude Code does on macOS/Linux: substitute ${CLAUDE_PLUGIN_ROOT}, then `sh -c` from the user's project with hook input on stdin.
    Codex also sets PLUGIN_ROOT."""
    _, hook = hook_config(event)
    command = hook["command"].replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_root))
    env = {k: v for k, v in os.environ.items() if k != "PLUGIN_ROOT"}
    env.update({**({"PATH": path} if path else {}), **({"CLAUDE_PLUGIN_DATA": data_dir} if data_dir else {}),
                **({"PLUGIN_ROOT": str(plugin_root)} if codex else {})})
    with tempfile.TemporaryDirectory() as project:
        return subprocess.run(
            ["/bin/sh", "-c", command],
            input=json.dumps({"hook_event_name": event, "cwd": project, **fields}),
            capture_output=True, text=True, timeout=10, cwd=project, env=env,
        )


def convention(plugin_root=ROOT):
    return (plugin_root / "hooks" / "library-first.md").read_text(encoding="utf-8")


class HookTests(unittest.TestCase):
    def assert_injects(self, result, event, plugin_root=ROOT):
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.isascii())
        self.assertEqual(json.loads(result.stdout), {"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": convention(plugin_root)}},
            "hook output is stale: run `python3 hooks/build.py` after editing library-first.md")

    def test_session_start_injects_convention(self):
        entry, hook = hook_config("SessionStart")
        self.assertEqual(entry["matcher"], "startup|resume|clear|compact")
        self.assertEqual(hook["timeout"], 10)
        self.assert_injects(run_hook("SessionStart"), "SessionStart")

    def test_subagent_start_injects_convention_for_every_agent_type(self):
        entry, hook = hook_config("SubagentStart")
        self.assertNotIn("matcher", entry)
        self.assertEqual(hook["timeout"], 10)
        self.assert_injects(run_hook("SubagentStart"), "SubagentStart")

    def test_hooks_run_without_python(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            os.symlink(shutil.which("cat"), Path(bin_dir) / "cat")
            for event in ("SessionStart", "SubagentStart"):
                self.assert_injects(run_hook(event, path=bin_dir), event)

    def test_convention_fits_context_cap(self):
        self.assertLess(len(convention()), CONTEXT_CAP)

    def test_build_and_hooks_handle_spaced_path_and_non_ascii_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            spaced = Path(tmp) / "plugin root with spaces"
            shutil.copytree(ROOT / "hooks", spaced / "hooks")
            with open(spaced / "hooks" / "library-first.md", "a", encoding="utf-8") as f:
                f.write("Prices like 1.234,50 € — fine.\n")
            subprocess.run([sys.executable, spaced / "hooks" / "build.py"], check=True, timeout=10)
            for event in ("SessionStart", "SubagentStart"):
                self.assert_injects(run_hook(event, spaced), event, spaced)


class StopCheckTests(unittest.TestCase):
    """The check Claude gets before it finishes a turn that wrote code, or only a plan or spec."""

    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.data_dir = data.name
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.project = Path(project.name)

    def fire(self, event, path=None, codex=False, **fields):
        return run_hook(event, path=path, data_dir=self.data_dir, codex=codex, session_id="session-1", **fields)

    def write(self, file_path="/project/app.py", **fields):
        result = self.fire("PostToolUse", tool_name="Write", tool_input={"file_path": file_path, "content": "x = 1\n"}, **fields)
        self.assert_silent(result)

    def shell(self, command, writes=(), **fields):
        """Announce a shell command to the hook, then change the files it writes, as the command itself would."""
        self.assert_silent(self.fire("PreToolUse", tool_name="Bash", tool_input={"command": command}, **{"cwd": str(self.project), **fields}))
        for name in writes:
            file = self.project / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("x = 1\n")

    def existing(self, name):
        """A project file last changed an hour ago."""
        file = self.project / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("x = 1\n")
        an_hour_ago = time.time() - 3600
        os.utime(file, (an_hour_ago, an_hour_ago))

    def stop(self, event="Stop", **fields):
        return self.fire(event, **{"stop_hook_active": False, "cwd": str(self.project), **fields})

    def assert_asks(self, result, event, check="stop-check.md", codex=False):
        self.assertEqual(result.returncode, 0, result.stderr)
        text = (ROOT / "hooks" / check).read_text(encoding="utf-8")
        # Codex takes a stop check only as a block decision.
        expected = {"decision": "block", "reason": text} if codex else {"hookSpecificOutput": {
            "hookEventName": event, "additionalContext": text}}
        self.assertEqual(json.loads(result.stdout), expected,
                         f"hook output is stale: run `python3 hooks/build.py` after editing {check}")

    def assert_silent(self, result):
        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_hooks_are_wired_to_writes_and_stops(self):
        entry, _ = hook_config("PostToolUse")
        self.assertEqual(entry["matcher"], "Write|Edit|MultiEdit|NotebookEdit")
        entry, hook = hook_config("PreToolUse")
        self.assertEqual((entry["matcher"], hook["timeout"]), ("Bash", 10))
        for event in ("Stop", "SubagentStop"):
            self.assertNotIn("matcher", hook_config(event)[0])

    def test_asks_once_when_the_turn_wrote_code(self):
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")
        self.assert_silent(self.fire("Stop", stop_hook_active=True))

    def test_silent_when_the_turn_wrote_no_code(self):
        self.assert_silent(self.fire("Stop", stop_hook_active=False))
        for data_or_notes in ("/project/config.json", "/project/notes.txt"):
            self.write(data_or_notes)
        self.assert_silent(self.fire("Stop", stop_hook_active=False))

    def test_asks_about_the_plan_when_the_turn_wrote_only_a_document(self):
        self.write("/project/docs/specs/chat-design.md")
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop", "plan-check.md")
        self.write("/project/docs/specs/chat-design.md")
        self.assert_silent(self.fire("Stop", stop_hook_active=True))
        self.assert_silent(self.fire("Stop", stop_hook_active=False))

    def test_code_outranks_a_document_written_in_the_same_turn(self):
        self.write("/project/docs/plans/chat.md")
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")
        self.assert_silent(self.fire("Stop", stop_hook_active=False))

    def test_documents_under_hidden_folders_are_a_tools_own_notes(self):
        for notes in ("/project/.claude/agent-memory/main/user.md", "/home/u/.claude/plans/a.md", "/project/.ref/prior-art/queues.md",
                      "C:\\project\\.claude\\memory\\user.md"):
            self.write(notes)
        self.assert_silent(self.fire("Stop", stop_hook_active=False))

    def test_a_document_in_a_worktree_or_a_hidden_project_still_counts(self):
        self.write("/project/.claude/worktrees/chat/docs/specs/chat-design.md")
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop", "plan-check.md")
        self.write("/home/u/.config/app/docs/plan.md", cwd="/home/u/.config/app")
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop", "plan-check.md")

    def test_subagent_answers_for_its_own_plan(self):
        self.write("/project/docs/plans/chat.md", agent_id="agent-7", agent_type="Plan")
        self.assert_silent(self.fire("Stop", stop_hook_active=False))
        self.assert_asks(self.fire("SubagentStop", stop_hook_active=False, agent_id="agent-7"), "SubagentStop", "plan-check.md")

    def test_fixes_made_in_answer_to_the_check_are_not_checked_again(self):
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")
        self.write()
        self.assert_silent(self.fire("Stop", stop_hook_active=True))
        self.assert_silent(self.fire("Stop", stop_hook_active=False))

    def test_asks_when_another_stop_hook_made_claude_write_more_code(self):
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=True), "Stop")

    def test_the_next_turn_is_checked_after_an_interrupted_one(self):
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")
        self.write()
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")

    def test_subagent_answers_for_its_own_code(self):
        self.write(agent_id="agent-7", agent_type="general-purpose")
        self.assert_silent(self.fire("Stop", stop_hook_active=False))
        self.assert_asks(self.fire("SubagentStop", stop_hook_active=False, agent_id="agent-7"), "SubagentStop")
        self.assert_silent(self.fire("SubagentStop", stop_hook_active=True, agent_id="agent-7"))

    def test_code_that_mentions_hook_fields_does_not_confuse_the_check(self):
        tricky = 'print({"session_id": "../../etc", "agent_id": "x", "file_path": "notes.md"})\n'
        self.assert_silent(self.fire("PostToolUse", tool_name="Write", tool_input={"content": tricky, "file_path": "/project/app.py"}))
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")

    def test_codex_gets_the_check_as_a_block_decision(self):
        self.write()
        self.assert_asks(self.fire("Stop", codex=True, stop_hook_active=False), "Stop", codex=True)
        self.assert_silent(self.fire("Stop", codex=True, stop_hook_active=True))
        self.write("/project/docs/plans/chat.md", agent_id="agent-7")
        self.assert_asks(self.fire("SubagentStop", codex=True, stop_hook_active=False, agent_id="agent-7"),
                         "SubagentStop", "plan-check.md", codex=True)

    def test_codex_patches_count_by_the_file_they_touch(self):
        patch = "*** Begin Patch\n*** Update File: {}\n@@\n-a = 1\n+a = 2\n*** End Patch\n"
        self.assert_silent(self.fire("PostToolUse", tool_name="apply_patch", tool_input={"command": patch.format("docs/plan.md")}))
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop", "plan-check.md")
        self.assert_silent(self.fire("PostToolUse", tool_name="apply_patch", tool_input={"command": patch.format("src/app.py")}))
        self.assert_asks(self.fire("Stop", stop_hook_active=False), "Stop")

    def test_a_patch_counts_every_file_it_writes(self):
        def patch(*files):
            body = "".join(f"*** {action} File: {name}\n" + ("" if action == "Delete" else "+a = 1\n") for action, name in files)
            self.assert_silent(self.fire("PostToolUse", tool_name="apply_patch",
                                         tool_input={"command": f"*** Begin Patch\n{body}*** End Patch\n"}))
        patch(("Update", "docs/plan.md"), ("Add", "src/app.py"))
        self.assert_asks(self.stop(), "Stop")
        patch(("Update", "config.json"), ("Update", "docs/plan.md"))
        self.assert_asks(self.stop(), "Stop", "plan-check.md")
        patch(("Delete", "src/old.py"))
        self.assert_silent(self.stop())

    def test_code_written_by_a_shell_command_counts(self):
        for command in (
            "cat > src/app.py <<'EOF'\nprint(\"hi\")\nEOF",
            "sed -i '' 's/a/b/' src/app.py",
            "python3 - <<'PY'\nfrom pathlib import Path\np=Path(\"src/app.py\")\np.write_text(p.read_text().replace('a','b'))\nPY",
            "cd src && printf 'a = 1' >app.py",
            "cd src\ncat > app.py <<'EOF'\na = 1\nEOF",
        ):
            with self.subTest(command=command):
                self.existing("src/app.py")
                self.shell(command, writes=["src/app.py"])
                self.assert_asks(self.stop(), "Stop")
                self.assert_silent(self.stop(stop_hook_active=True))

    def test_a_document_written_by_a_shell_command_counts(self):
        project = self.project / "app"
        project.mkdir()
        self.shell("cat > ../engine/docs/specs/design.md <<'DOCUMENT_EOF'\n# Design\nDOCUMENT_EOF",
                   writes=["engine/docs/specs/design.md"], cwd=str(project))
        self.assert_asks(self.stop(cwd=str(project)), "Stop", "plan-check.md")
        self.shell("cat >> .ref/prior-art/queues.md <<'EOF'\nnotes\nEOF", writes=[".ref/prior-art/queues.md"])
        self.assert_silent(self.stop())

    def test_a_shell_command_that_only_reads_does_not_count(self):
        self.existing("src/app.py")
        self.existing("docs/plan.md")
        self.shell("cat src/app.py docs/plan.md && python3 src/app.py > build.log && echo '{}' > config.json",
                   writes=["build.log", "config.json"])
        self.assert_silent(self.stop())

    def test_a_scratch_script_outside_the_project_does_not_count(self):
        self.shell(f"cat > {self.project}/probe.py <<'EOF'\nprint(1)\nEOF", writes=["probe.py"], cwd="/work/app")
        self.assert_silent(self.stop(cwd="/work/app"))

    def test_shell_commands_are_forgotten_when_the_turn_ends(self):
        self.shell("cat > app.py", writes=["app.py"])
        self.assert_asks(self.stop(), "Stop")
        self.shell("cat > app.py", writes=["app.py"])
        self.assert_silent(self.stop(stop_hook_active=True))
        self.existing("app.py")
        self.shell("cat app.py")
        self.assert_silent(self.stop())

    def test_subagent_answers_for_its_own_shell_commands(self):
        self.shell("cat > app.py", writes=["app.py"], agent_id="agent-7")
        self.assert_silent(self.stop())
        self.assert_asks(self.stop("SubagentStop", agent_id="agent-7"), "SubagentStop")

    def test_runs_with_only_basic_shell_tools(self):
        with tempfile.TemporaryDirectory() as bin_dir:
            for tool in ("sh", "cat", "mkdir", "rm"):
                os.symlink(shutil.which(tool), Path(bin_dir) / tool)
            self.assert_silent(self.fire("PostToolUse", path=bin_dir, tool_name="Edit",
                                         tool_input={"file_path": "/project/app.py", "old_string": "a", "new_string": "b"}))
            self.assert_asks(self.fire("Stop", path=bin_dir, stop_hook_active=False), "Stop")
            self.shell("cat > lib.py", writes=["lib.py"], path=bin_dir)
            self.assert_asks(self.stop(path=bin_dir), "Stop")


if __name__ == "__main__":
    unittest.main()
