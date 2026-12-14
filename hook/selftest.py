"""Synthetic inputs, isolated under the system temporary directory."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
import install

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT.as_posix()
BASH_BASE = re.sub(r"^([a-zA-Z]):/", lambda m: "/" + m[1].lower() + "/", BASE)
OTHER = (ROOT.parent / "untrusted").as_posix()
COST = ROOT / "extras" / "cc_cost.py"
WAVE_CMD = "python " + shlex.quote((ROOT / "wave.py").as_posix())
sys.path.insert(0, str(ROOT))
from selftest_tmp import check_cleanup, scratch
MEMORY = (Path.home() / ".claude" / "projects" / "example-project" / "memory").as_posix() + "/"
DENIED = "本轮已用 5 次工具调用,这是中间活,停下写任务书用 wave.py 派出去"
REMIND = (
    "已派过 wave.py run 波次，尚未更新项目记忆。请用 Read 查看当前项目 memory/MEMORY.md，"
    "用 Edit 或 Write 记录值得保留的结论和下一步；无需更新或无权写入就直接结束，不要重试。"
)
STOP_OUTPUT = {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": REMIND}}


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="hook-case-", dir=SCRATCH)
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.env = os.environ.copy()
        self.env.pop("BASH_ENV", None)
        self.env["DISPATCH_COST_SCRIPT"] = str(COST)
        self.env.pop("WAVE_HOOK_RECEIPT", None)
        self.env.pop("WAVE_HOOK_TEMP", None)
        for key in ("TEMP", "TMP", "TMPDIR", "PYTHONPYCACHEPREFIX"):
            self.env[key] = temp.name

    def invoke(self, data, *, env=None):
        raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        proc = subprocess.run([sys.executable, *install.ARGS], cwd=self.work,
                              input=raw, capture_output=True, env=env or self.env, timeout=8)
        self.assertEqual(proc.stdout, b"")
        self.assertIn(proc.returncode, (0, 2))
        self.assertEqual(proc.stderr.decode().strip(), DENIED if proc.returncode == 2 else "")
        return proc.returncode

    def invoke_raw(self, data, *, env=None):
        raw = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode("utf-8")
        proc = subprocess.run([sys.executable, *install.ARGS], cwd=self.work,
                              input=raw, capture_output=True, env=env or self.env, timeout=8)
        self.assertIn(proc.returncode, (0, 2))
        if proc.stdout:
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stderr, b"")
            self.assertEqual(json.loads(proc.stdout), STOP_OUTPUT)
            return 0, json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
        return proc.returncode, proc.stderr.decode("utf-8").strip()

    def stop(self, session="main", env=None, **extra):
        return self.invoke_raw(dict(session_id=session, hook_event_name="Stop", **extra), env=env)

    def prompt(self, text="正常派活", session="main", env=None, **extra):
        self.assertEqual(
            self.invoke(dict(session_id=session, hook_event_name="UserPromptSubmit",
                             prompt=text, **extra), env=env),
            0,
        )

    def tool(self, name="Read", session="main", inputs=None, env=None, **extra):
        return self.invoke(dict(session_id=session, hook_event_name="PreToolUse",
                                tool_name=name, tool_input=inputs or {}, **extra), env=env)

    def post_tool(self, name="Bash", session="main", inputs=None, hook_event="PostToolUse", env=None, **extra):
        return self.invoke(dict(session_id=session, hook_event_name=hook_event,
                                tool_name=name, tool_input=inputs or {}, **extra), env=env)

    def completed_wave(self, name, *, inputs, **context):
        result = self.tool(name, inputs=inputs, **context)
        if result == 0:
            self.assertEqual(self.post_tool(name, inputs=inputs, **context,
                tool_response={"stdout": "wave=w 成功=1 验收不过=0 卡住=0 失败=0 跳过=0 总耗时=1.0s 总token=-"}), 0)
        return result

    def fill(self, session="main", env=None):
        self.assertEqual([self.tool(session=session, env=env) for _ in range(5)], [0] * 5)

    def test_limit(self):
        self.prompt()
        self.fill()
        self.assertEqual([self.tool(), self.tool()], [2, 2])

    def test_reset(self):
        self.fill()
        self.prompt()
        self.fill()
        self.assertEqual(self.tool(), 2)

    def test_overrides_expire(self):
        for phrase in ("请亲自处理", "这次你自己做"):
            self.prompt(phrase)
            self.fill()
            self.assertEqual(self.tool(), 0)
        self.prompt()
        self.fill()
        self.assertEqual(self.tool(), 2)

    def test_memory(self):
        self.fill()
        for name in ("Edit", "Write"):
            self.assertEqual(self.tool(name, inputs={"file_path": (MEMORY + "子目录/a.md").replace("/", "\\")}), 0)
        for path in (MEMORY + "../a", MEMORY.rstrip("/") + "2/a", "outside/a"):
            self.assertEqual(self.tool("Write", inputs={"file_path": path}), 2)
        # Item A: memory Read is exempted after budget; outside/traversal Read still blocked
        self.assertEqual(self.tool("Read", inputs={"file_path": MEMORY + "a.md"}), 0)
        for path in (MEMORY + "../a", MEMORY.rstrip("/") + "2/a", "outside/a"):
            self.assertEqual(self.tool("Read", inputs={"file_path": path}), 2)

    def test_bash(self):
        self.fill()
        for cmd in (f"{WAVE_CMD} wave.json", "python " + shlex.quote(COST.as_posix())):
            self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
        self.assertEqual(self.tool("Bash", inputs={"command": "python team.py"}), 2)
        self.assertEqual(self.tool("PowerShell", inputs={"command": "cc_cost.py"}), 2)

    def test_exemptions_count(self):
        self.assertEqual(self.tool("Bash", inputs={"command": "cc_cost.py"}, cwd=COST.parent.as_posix()), 0)
        self.assertEqual([self.tool() for _ in range(5)], [0, 0, 0, 0, 2])

    def test_independent_sessions(self):
        self.fill()
        self.prompt(session="other")
        self.assertEqual(self.tool(session="other"), 0)
        self.assertEqual(self.tool(), 2)

    def test_subagent(self):
        self.assertEqual(self.tool(agent_id="child", agent_type="Explore"), 0)
        self.fill()
        self.assertEqual(self.tool(agent_id="child"), 0)
        self.assertEqual(self.tool(agent_type="custom"), 2)

    def test_bad_input(self):
        self.fill()
        for data in (b"{", b"\xff", [], {}, {"session_id": "main", "hook_event_name": "PreToolUse"}):
            self.assertEqual(self.invoke(data), 0)
        self.assertEqual(self.tool(), 2)

    def test_corrupt_state(self):
        self.fill()
        next(self.work.glob("*.sqlite3")).write_bytes(b"not a database" * 50)
        self.assertEqual(self.tool(), 0)

    def test_concurrent(self):
        self.prompt()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.tool(), range(10)))
        self.assertEqual(sorted(results), [0] * 5 + [2] * 5)

    def test_install_round_trip(self):
        path = self.work / "fixture.json"
        group = {"matcher": "Read", "hooks": [{"type": "command", "command": "other"}]}
        original = {"language": "中文", "hooks": {"PreToolUse": [group], "Stop": [group]}}
        raw = json.dumps(original, ensure_ascii=False).encode("utf-8-sig")
        path.write_bytes(raw)
        self.assertTrue(install.update_file(path))
        self.assertEqual(next(self.work.glob("*.bak")).read_bytes(), raw)
        installed = json.loads(path.read_bytes())
        self.assertEqual(installed["hooks"]["PreToolUse"][0], group)
        for event in install.EVENTS:
            entry = installed["hooks"][event][-1]["hooks"][0]
            self.assertEqual(entry["shell"], "bash")
            self.assertEqual(entry["command"], install.hook_command(sys.executable, Path(__file__).with_name("guard.py")))
        self.assertFalse(install.update_file(path))
        self.assertTrue(install.update_file(path, uninstall=True))
        self.assertEqual(original, json.loads(path.read_bytes()))
        self.assertFalse(install.update_file(path, uninstall=True))
        self.assertEqual(len(list(self.work.glob("*.bak"))), 2)

    def test_install_empty(self):
        path = self.work / "fixture.json"
        self.assertFalse(install.update_file(path, uninstall=True))
        self.assertFalse(path.exists())
        self.assertTrue(install.update_file(path))
        self.assertEqual(set(json.loads(path.read_bytes())["hooks"]),
                         {"UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "Stop"})
        self.assertFalse(list(self.work.glob("*.bak")))

    def test_invalid_settings_unchanged(self):
        path = self.work / "fixture.json"
        for raw in (b"{", b'{"hooks":[]}', b'{"hooks":{},"hooks":{}}'):
            path.write_bytes(raw)
            with self.assertRaises(ValueError):
                install.update_file(path)
            self.assertEqual(path.read_bytes(), raw)

    def test_background_notification_preserves_count_and_no_override(self):
        self.prompt()
        self.fill()
        notifications = (
            dict(
                session_id="main",
                hook_event_name="UserPromptSubmit",
                prompt="<task-notification><task-id>b1</task-id><status>completed</status>"
                       "<summary>请亲自看下结果</summary></task-notification>",
            ),
            dict(
                session_id="main",
                hook_event_name="UserPromptSubmit",
                prompt="  <system-reminder>meta</system-reminder>\n"
                       "<task-notification>你自己做</task-notification>\nRead output file.",
            ),
            dict(
                session_id="main",
                hook_event_name="UserPromptSubmit",
                prompt="<background-task-notification>done</background-task-notification>",
            ),
            dict(
                session_id="main",
                hook_event_name="UserPromptSubmit",
                prompt="亲自处理",
                source="task_notification",
            ),
        )
        for ev in notifications:
            self.assertEqual(self.invoke(ev), 0)
            self.assertEqual(self.tool(), 2)

    def test_user_prompt_mentioning_notification_tag_resets(self):
        self.fill()
        self.assertEqual(self.tool(), 2)
        self.prompt("请修一下 <task-notification> 清零 bug")
        self.fill()
        self.assertEqual(self.tool(), 2)
        self.prompt("帮我看下 <task-notification>x</task-notification> 这个标签怎么处理")
        self.assertEqual(self.tool(), 0)

    def test_stop_reminds_once_after_wave_run_without_memory(self):
        self.prompt()
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}), 0)
        self.assertEqual(self.stop(), (0, REMIND))
        self.assertEqual(self.stop(), (0, ""))

    def test_stop_hook_active_skips_reminder(self):
        self.prompt()
        self.assertEqual(
            self.completed_wave("Bash", inputs={"command": f'python "{ROOT}{os.sep}wave.py" run w.json'}), 0
        )
        self.assertEqual(self.stop(stop_hook_active=True), (0, ""))

    def test_stop_no_remind_when_memory_written(self):
        for write_tool in ("Write", "Edit"):
            self.prompt()
            self.assertEqual(
                self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}), 0
            )
            self.assertEqual(
                self.tool(write_tool, inputs={"file_path": (MEMORY + "progress.md").replace("/", "\\")}),
                0,
            )
            self.assertEqual(self.stop(), (0, ""))

    def test_stop_memory_outside_or_traversal_still_reminds(self):
        self.prompt()
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}), 0)
        for path in ("outside/a.md", MEMORY + "../escape.md", MEMORY.rstrip("/") + "2/a.md"):
            self.assertEqual(self.tool("Write", inputs={"file_path": path}), 0)
        self.assertEqual(self.stop(), (0, REMIND))

    def test_stop_no_remind_for_non_run_wave_commands(self):
        self.prompt()
        for cmd in (
            f"{WAVE_CMD} check w.json",
            f"{WAVE_CMD} --selftest",
            f"{WAVE_CMD} run w.json --dry-run",
        ):
            self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
        self.assertEqual(self.stop(), (0, ""))

    def test_bg_notification_keeps_wave_flag_real_prompt_resets(self):
        self.prompt()
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}), 0)
        self.assertEqual(
            self.invoke(
                dict(
                    session_id="main",
                    hook_event_name="UserPromptSubmit",
                    prompt="<task-notification>wave finished</task-notification>",
                )
            ),
            0,
        )
        self.assertEqual(self.stop(), (0, REMIND))
        self.prompt("下一轮新任务")
        self.assertEqual(self.stop(), (0, ""))
        self.assertEqual(self.completed_wave("Bash", inputs={"command": f"{WAVE_CMD} run w2.json"}), 0)
        self.assertEqual(self.stop(), (0, REMIND))

    def test_stop_subagent_does_not_trigger_or_consume_reminder(self):
        self.prompt()
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}), 0)
        self.assertEqual(self.stop(agent_id="child-1"), (0, ""))
        self.assertEqual(self.stop(), (0, REMIND))

    def test_a_relative_wave_and_memory_read_after_budget(self):
        # Running wave.py from the repository or after cd exempts & triggers Stop reminder
        for cmd, cwd in (
            ("python wave.py run x.json", BASE),
            ("python ./wave.py run x.json", str(ROOT)),
            (f"cd {shlex.quote(BASE)} && python wave.py run x.json", OTHER),
            (f'cd /d "{ROOT}" && python .\\wave.py run x.json 2>&1', OTHER),
        ):
            self.prompt()
            self.fill()
            self.assertEqual(self.completed_wave("Bash", inputs={"command": cmd}, cwd=cwd), 0)
            self.assertEqual(self.stop(), (0, REMIND))

        # Relative wave.py in non-team cwd is NOT exempted and does NOT trigger Stop
        self.prompt()
        self.assertEqual(self.tool("Bash", inputs={"command": "python wave.py run x.json"}, cwd=OTHER), 0)
        self.assertEqual(self.stop(), (0, ""))
        self.prompt()
        self.fill()
        self.assertEqual(self.tool("Bash", inputs={"command": "python wave.py run x.json"}, cwd=OTHER), 2)

        # Full budget + wave dispatched -> Read/Glob/Grep memory allowed (no clear), Edit/Write clears Stop
        for write_tool in ("Edit", "Write"):
            self.prompt()
            self.fill()
            self.assertEqual(self.completed_wave("Bash", inputs={"command": "python wave.py run x.json"}, cwd=BASE), 0)
            self.assertEqual(self.tool("Read", inputs={"file_path": MEMORY + "progress.md"}), 0)
            self.assertEqual(self.tool("Glob", inputs={"pattern": "*.md", "path": MEMORY.rstrip("/")}), 0)
            self.assertEqual(self.tool("Grep", inputs={"pattern": "wave", "path": MEMORY}), 0)
            # Glob/Grep without explicit path or outside memory must be blocked
            self.assertEqual(self.tool("Glob", inputs={"pattern": "*.md"}), 2)
            self.assertEqual(self.tool("Grep", inputs={"pattern": "wave", "path": BASE}), 2)
            # Read/Glob/Grep did NOT clear Stop reminder
            self.assertEqual(self.stop(), (0, REMIND))

            # Fresh turn: Read then Write/Edit clears Stop reminder
            self.prompt()
            self.fill()
            self.assertEqual(self.completed_wave("Bash", inputs={"command": "python wave.py run x.json"}, cwd=BASE), 0)
            self.assertEqual(self.tool("Read", inputs={"file_path": MEMORY + "progress.md"}), 0)
            self.assertEqual(self.tool(write_tool, inputs={"file_path": MEMORY + "progress.md"}), 0)
            self.assertEqual(self.stop(), (0, ""))

    def test_b_bash_smuggling_and_dry_run_abbreviations(self):
        self.prompt()
        self.fill()
        blocked_cmds = (
            "# team/wave.py run x.json",
            'echo "team/wave.py run x.json"',
            "python -c \"print('cc_cost.py')\"",
            'git commit -m "team/wave.py"',
            f"python evil.py && {WAVE_CMD} check",
            "python -m wave run x.json",
            f"{WAVE_CMD} $(echo evil)",
        )
        for cmd in blocked_cmds:
            self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 2, f"should block: {cmd}")

        # None of these should trigger Stop reminder when budget allows execution
        non_run_cmds = (
            "# team/wave.py run x.json",
            'echo "team/wave.py run x.json"',
            f"{WAVE_CMD} run x.json --dry",
            f"{WAVE_CMD} run x.json --dry-",
            f"{WAVE_CMD} run x.json --dry-r",
            f"{WAVE_CMD} run x.json --dry-ru",
            f"{WAVE_CMD} run x.json --help",
            f"{WAVE_CMD} run x.json -h",
            f"{WAVE_CMD} wave.json",
        )
        for cmd in non_run_cmds:
            self.prompt()
            self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
            self.assertEqual(self.stop(), (0, ""), f"should not remind for: {cmd}")

    def test_c_dynamic_project_memory_paths(self):
        fake_home = self.work / "fake_home"
        custom_cfg = self.work / "custom_claude"
        env_home = self.env.copy()
        env_home["USERPROFILE"] = str(fake_home)
        env_home["HOME"] = str(fake_home)
        env_home.pop("CLAUDE_CONFIG_DIR", None)

        mem_team = (fake_home / ".claude" / "projects" / "project-one" / "memory").as_posix()
        mem_other = (fake_home / ".claude" / "projects" / "project-two" / "memory").as_posix()

        self.prompt(env=env_home)
        self.fill(env=env_home)
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}, env=env_home), 0)
        self.assertEqual(self.tool("Read", inputs={"file_path": mem_team + "/progress.md"}, env=env_home), 0)
        self.assertEqual(self.tool("Glob", inputs={"pattern": "*.md", "path": mem_other}, env=env_home), 0)
        self.assertEqual(self.tool("Write", inputs={"file_path": mem_team + "/progress.md"}, env=env_home), 0)
        self.assertEqual(self.stop(env=env_home), (0, ""))

        # Invalid/traversal/multi-level/non-.claude paths must be blocked and NOT clear Stop
        bad_paths = (
            mem_team + "/../escape.md",
            mem_team + "2/a.md",
            (fake_home / ".claude" / "projects" / "memory" / "a.md").as_posix(),
            (fake_home / ".claude" / "projects" / "a" / "b" / "memory" / "a.md").as_posix(),
            "outside/memory/a.md",
        )
        self.prompt("请亲自处理", env=env_home)
        self.assertEqual(self.completed_wave("Bash", inputs={"command": WAVE_CMD + " run w.json"}, env=env_home), 0)
        for p in bad_paths:
            self.assertEqual(self.tool("Write", inputs={"file_path": p}, env=env_home), 0)
        self.assertEqual(self.stop(env=env_home), (0, REMIND))

        self.prompt(env=env_home)
        self.fill(env=env_home)
        for p in bad_paths:
            self.assertEqual(self.tool("Write", inputs={"file_path": p}, env=env_home), 2, f"should block: {p}")
            self.assertEqual(self.tool("Read", inputs={"file_path": p}, env=env_home), 2, f"should block read: {p}")

        # CLAUDE_CONFIG_DIR override works too
        env_cfg = env_home.copy()
        env_cfg["CLAUDE_CONFIG_DIR"] = str(custom_cfg)
        mem_cfg = (custom_cfg / "projects" / "project-three" / "memory" / "note.md").as_posix()
        self.prompt(env=env_cfg)
        self.fill(env=env_cfg)
        self.assertEqual(self.tool("Edit", inputs={"file_path": mem_cfg}, env=env_cfg), 0)

    def test_d_bg_notification_precision_and_post_tool_confirmation(self):
        # Real user prompts starting with <task-notification> reset count AND enable override
        for real_prompt in (
            "<task-notification> 怎么处理？请亲自看",
            "<task-notification>x</task-notification> 这个标签报错，请亲自修",
        ):
            self.prompt()
            self.fill()
            self.assertEqual(self.tool(), 2)
            self.prompt(real_prompt)
            self.fill()
            self.assertEqual(self.tool(), 0, f"override should apply for user prompt: {real_prompt}")

        # Attributed <system-reminder> + closed notification containing 亲自 + footer -> still bg notification
        self.prompt()
        self.fill()
        attr_notif = (
            '  <system-reminder id="sr-1" type="meta">context</system-reminder>\n'
            '<task-notification id="n-1"><summary>请亲自处理</summary></task-notification>\n'
            "Read output file."
        )
        self.assertEqual(
            self.invoke(dict(session_id="main", hook_event_name="UserPromptSubmit", prompt=attr_notif)),
            0,
        )
        self.assertEqual(self.tool(), 2)

        # Preflight rejection / startup error via PostToolUse does not confirm dispatch
        cmd = WAVE_CMD + " run w.json"
        for resp in (
            "检查(a) 目录写冲突: 拒绝开跑 (发现 1 处冲突)\n结论: 拒绝开跑",
            "[wave 错误] wave 文件不存在: w.json",
            {"stderr": "usage: wave.py [-h] ...", "exit_code": 2},
        ):
            self.prompt()
            self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
            self.assertEqual(self.post_tool("Bash", inputs={"command": cmd}, tool_response=resp), 0)
            self.assertEqual(self.stop(), (0, ""), f"should not remind after preflight reject: {resp}")

        # PostToolUseFailure without summary does not confirm dispatch
        self.prompt()
        self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
        self.assertEqual(
            self.post_tool("Bash", inputs={"command": cmd}, hook_event="PostToolUseFailure", error="exit 1"),
            0,
        )
        self.assertEqual(self.stop(), (0, ""))

        # Genuine wave run (even exit_code=1 with summary) confirms wave_dispatched=2 -> reminds
        self.prompt()
        self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
        self.assertEqual(
            self.post_tool(
                "Bash",
                inputs={"command": cmd},
                tool_response={"stdout": "wave=w1 成功=0 失败=1 总耗时=1.2s 总token=100", "exit_code": 1},
            ),
            0,
        )
        # Subsequent rejected wave in same turn does NOT erase earlier confirmed wave
        self.assertEqual(self.tool("Bash", inputs={"command": cmd}), 0)
        self.assertEqual(
            self.post_tool("Bash", inputs={"command": cmd}, tool_response="结论: 拒绝开跑"),
            0,
        )
        self.assertEqual(self.stop(), (0, REMIND))

    def test_exact_trusted_path_and_unsafe_never_marks_wave(self):
        for command in ("python wave.py run w.json", "python shadow/team/wave.py run w.json",
                        "python shadow/cc_cost.py", "env -C shadow python wave.py run w.json",
                        f"{WAVE_CMD} run $(echo w.json)"):
            with self.subTest(command=command):
                self.prompt()
                self.assertEqual(self.tool("Bash", inputs={"command": command}), 0)
                self.assertEqual(self.post_tool(inputs={"command": command},
                    tool_response="wave=w 成功=1 失败=0 总耗时=1s"), 0)
                self.assertEqual(self.stop(), (0, ""))
                self.prompt()
                self.fill()
                self.assertEqual(self.tool("Bash", inputs={"command": command}), 2)

    def installed_event(self, event, **payload):
        entry = install.merge({})["hooks"][event][-1]["hooks"][0]
        raw = json.dumps(dict(session_id="main", hook_event_name=event, **payload)).encode()
        proc = self.run_bash(entry["command"], raw)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stderr, b"")
        return json.loads(proc.stdout) if proc.stdout else None

    def run_bash(self, command, raw, env=None):
        return subprocess.run([BASH, "--noprofile", "--norc", "-c", command], input=raw,
                              cwd=self.work, capture_output=True, env=env or self.env, timeout=8)

    def test_31_background_real_forms_at_limit(self):
        direct = f"{WAVE_CMD} run wave_example.json"
        relative = f"cd {shlex.quote(BASE)} && python wave.py run wave_example.json"
        self.fill()
        for command in (direct, relative, direct + " > run.log 2>&1", relative + " > run.log 2>&1",
                        "PYTHONIOENCODING=utf-8 " + direct, "sleep 3900 && " + direct):
            with self.subTest(command=command):
                inputs = {"command": command, "run_in_background": True, "description": "dispatch"}
                output = self.installed_event("PreToolUse", tool_name="Bash", tool_input=inputs)
                self.assertIsNotNone(output)
                updated = output["hookSpecificOutput"]["updatedInput"]
                self.assertEqual(set(updated), set(inputs))
                self.assertIs(updated["run_in_background"], True)
                self.assertEqual(updated["description"], "dispatch")
                self.assertTrue(updated["command"].endswith(" && " + command))
        for command in ("# " + direct, f'echo "{direct}"', f'"{direct}"',
                        "python elsewhere/wave.py run x.json", direct + " && cp x y",
                        "python evil.py && " + direct, direct + " > run.log 2>&1 && python other.py",
                        direct + " --team evil.py", direct + " --t=evil.py",
                        "PYTHONPATH=evil " + direct, "DISPATCH_AGY_BIN=other " + direct, "sleep 1 || " + direct, direct + " <<EOF"):
            with self.subTest(command=command):
                self.assertEqual(self.tool("Bash", inputs={"command": command, "run_in_background": True}), 2)

    def test_32_installed_background_ack_is_not_dispatch_receipt(self):
        inputs = {"command": f"sleep 3900 && {WAVE_CMD} run w.json", "run_in_background": True}
        tool = {"tool_name": "Bash", "tool_input": inputs}
        for actual_dispatch in (False, True):
            self.assertIsNone(self.installed_event("UserPromptSubmit", prompt="go"))
            result = self.installed_event("PreToolUse", **tool)
            updated = result["hookSpecificOutput"]["updatedInput"]
            self.assertIsNone(self.installed_event("PostToolUse", tool_name="Bash", tool_input=updated,
                                                  tool_response={"backgroundTaskId": "job-1"}))
            self.assertIsNone(self.installed_event("Stop"))
            if actual_dispatch:
                receipt = re.search(r"WAVE_HOOK_RECEIPT=([a-f0-9:]+)", updated["command"])[1]
                env = {**self.env, "WAVE_HOOK_RECEIPT": receipt}
                for finished in (False, True):
                    subprocess.run([sys.executable, "-IB", "-c",
                                    "import runpy,sys; runpy.run_path(sys.argv[1])['_record_hook_dispatch'](finished=sys.argv[2]=='True')",
                                    str(ROOT / "wave.py"), str(finished)], cwd=self.work, env=env, check=True, timeout=8)
                    if not finished:
                        self.assertIsNone(self.installed_event("Stop"))
            else:
                self.assertIsNone(self.installed_event("PostToolUseFailure", tool_name="Bash",
                                                      tool_input=updated, error="startup failed"))
            self.assertIsNone(self.installed_event("UserPromptSubmit", prompt="<task-notification>done</task-notification>"))
            self.assertEqual(self.installed_event("Stop"), STOP_OUTPUT if actual_dispatch else None)
            self.assertIsNone(self.installed_event("Stop"))

    def test_33_spaced_paths_and_startup_failure_are_nonblocking(self):
        spaced = self.work / "a path with spaces"
        spaced.mkdir()
        guard = spaced / "guard hook.py"
        shutil.copyfile(install.GUARD, guard)
        python = spaced / "python launcher"
        python.write_bytes(("#!/bin/bash\nexec " + shlex.quote(Path(sys.executable).as_posix()) + ' "$@"\n').encode())
        python.chmod(0o755)
        command = install.hook_command(python, guard)
        raw = b'{"session_id":"main","hook_event_name":"PreToolUse","tool_name":"Read","tool_input":{}}'
        self.fill()
        proc = self.run_bash(command, raw)
        self.assertEqual((proc.returncode, proc.stderr.decode().strip()), (2, DENIED))
        for bad_command in (install.hook_command(python, spaced / "missing.py"),
                            install.hook_command(spaced / "missing python", guard)):
            self.assertEqual(self.run_bash(bad_command, raw).returncode, 0)

    def test_installed_events_rejected_or_failed_wave_no_reminder(self):
        handlers = install.merge({})["hooks"]
        def registered(event, **payload):
            raw = json.dumps(dict(session_id="main", hook_event_name=event, **payload)).encode()
            entry = handlers[event][-1]["hooks"][0]
            proc = subprocess.run([BASH, "--noprofile", "--norc", "-c", entry["command"]], input=raw,
                                  capture_output=True, env=self.env, timeout=8)
            return proc.returncode, proc.stderr.decode("utf-8").strip()
        tool = dict(tool_name="Bash", tool_input={"command": WAVE_CMD + " run w.json"})
        for event, payload in (("PostToolUseFailure", {"error": "process exited 1"}),
                               ("PostToolUse", {"tool_response": {"stdout": "", "stderr": "startup crash"}}),
                               ("PostToolUse", {"tool_response": "结论: 拒绝开跑"}), (None, {})):
            self.assertEqual(registered("UserPromptSubmit", prompt="go"), (0, ""))
            self.assertEqual(registered("PreToolUse", **tool), (0, ""))
            if event:
                self.assertEqual(registered(event, **tool, **payload), (0, ""))
            self.assertEqual(registered("Stop"), (0, ""))

    def test_34_model_context_once_even_for_late_receipts(self):
        self.prompt()
        inputs = {"command": f"{WAVE_CMD} run x.json"}
        self.assertEqual(self.completed_wave("Bash", inputs=inputs), 0)
        self.assertEqual(self.installed_event("Stop"), STOP_OUTPUT)
        self.assertIsNone(self.installed_event("Stop", stop_hook_active=True))
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(next(self.work.glob("*.sqlite3")))) as db, db:
            db.execute("INSERT INTO background_wave VALUES ('late', 1, 2)")
        self.assertIsNone(self.installed_event("Stop"))
        self.assertIsNone(self.installed_event("Stop"))

    def test_35_readme_commands_at_limit(self):
        readme = (ROOT / "WAVE_README.md").read_text(encoding="utf-8")
        commands = re.findall(r"^python wave\.py .+$", readme, re.M)
        self.assertGreaterEqual(len(commands), 5)
        commands += [f"cd {shlex.quote(BASH_BASE)} && sleep 5 && cd . && sleep 0.2 && PYTHONUTF8=1 ANY_8='two words' python wave.py run w.json --team=./team.py",
                     f'env X= Y=2 {WAVE_CMD} run w.json --te "{BASH_BASE}/team.py"']
        for command in commands:
            with self.subTest(command=command):
                self.prompt()
                self.fill()
                inputs = {"command": command}
                self.assertEqual(self.completed_wave("Bash", inputs=inputs, cwd=BASE), 0)
                run = " run " in command and "--dry-run" not in command
                self.assertEqual(self.stop(), (0, REMIND if run else ""))
                if run:
                    output = self.installed_event("PreToolUse", tool_name="Bash", cwd=BASE,
                                                  tool_input={**inputs, "run_in_background": True})
                    self.assertTrue(output["hookSpecificOutput"]["updatedInput"]["command"].endswith(" && " + command))
        direct = f"python wave.py run w.json --team {shlex.quote(BASE)}/team.py"
        for command in (direct + " --te=../team.py", "cd other && sleep 1 && " + direct,
                        "X=$(date) " + direct, "'X=1' " + direct, "sleep 1 && echo ok && " + direct,
                        f"cd {shlex.quote(BASH_BASE)} && sleep 2 && " + direct + " ; date"):
            self.assertEqual(self.tool("Bash", inputs={"command": command}, cwd=BASE), 2, command)

    def test_36_failed_memory_write_and_all_skipped(self):
        inputs = {"command": WAVE_CMD + " run w.json"}
        self.prompt()
        self.post_tool(inputs=inputs, hook_event="PostToolUseFailure",
                       error="wave=w 成功=0 验收不过=0 卡住=0 失败=0 跳过=1 总耗时=0s")
        self.assertEqual(self.stop(), (0, ""))
        for success in (False, True):
            self.prompt()
            self.fill()
            self.assertEqual(self.completed_wave("Bash", inputs=inputs), 0)
            write = dict(name="Edit", inputs={"file_path": MEMORY + "progress.md"}, tool_use_id="id")
            self.assertEqual(self.tool(**write), 0)
            self.post_tool(**write, hook_event="PostToolUse" if success else "PostToolUseFailure")
            self.assertEqual(self.stop(), (0, "" if success else REMIND))

    def test_37_foreground_redirect_receipt_with_different_temp(self):
        self.prompt()
        self.fill()
        command = f"TMPDIR=other {WAVE_CMD} run w.json --team {shlex.quote(BASE)}/team.py > out.log 2>&1"
        result = self.installed_event("PreToolUse", tool_name="Bash", tool_use_id="fg",
                                      tool_input={"command": command})
        updated = result["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertEqual(self.tool("Bash", inputs={"command": updated}, tool_use_id="repeat"), 0)
        self.assertEqual(self.tool("Bash", inputs={"command": updated + " && date"}), 2)
        forged = re.sub(r":[a-f0-9]{32} ", ":" + "0" * 32 + " ", updated)
        self.assertEqual(self.tool("Bash", inputs={"command": forged}), 2)
        prefix, original = updated.split(" && ", 1)
        self.assertEqual(original, command)
        self.assertEqual(shlex.split(prefix)[0], "export")
        values = dict(item.split("=", 1) for item in shlex.split(prefix)[1:])
        self.assertEqual(Path(values["WAVE_HOOK_TEMP"]).resolve(), self.work.resolve())
        alternate = self.work / "different-temp"
        alternate.mkdir()
        env = {**self.env, **values, "TMPDIR": str(alternate)}
        probe = ("import runpy,sys; wave=runpy.run_path(sys.argv[1]); "
                 "assert not any(k.startswith('WAVE_HOOK_') for k in wave['_child_env']()); "
                 "wave['_record_hook_dispatch'](); wave['_record_hook_dispatch'](finished=True)")
        subprocess.run([sys.executable, "-IB", "-c", probe, str(ROOT / "wave.py")], cwd=self.work,
                       env=env, check=True, timeout=8)
        self.assertEqual(self.stop(), (0, REMIND))
        self.assertEqual(self.stop(), (0, ""))
        self.assertEqual(self.tool("Bash", inputs={"command": updated}), 2)

    def test_m_selftest_tmp_outside_hook_and_real_runs(self):
        work_res = self.work.resolve()
        root_res = ROOT.resolve()
        self.assertNotEqual(work_res, root_res)
        self.assertNotEqual(work_res.parent, root_res)
        self.assertEqual(work_res.parent, SCRATCH.resolve())
        self.assertEqual(SCRATCH.parent, Path(tempfile.gettempdir()).resolve())
        self.assertNotEqual(SCRATCH.parent, root_res)
        for forbidden in (root_res / "hook", root_res / "wave_runs", root_res / "work"):
            self.assertFalse(work_res.is_relative_to(forbidden.resolve()))
        self.assertEqual(list(ROOT.glob(".hook-test-*")), [])
        self.assertEqual(list(ROOT.glob(".hook-selftest-*")), [])
        check_cleanup(".hook-selftest-")


if __name__ == "__main__":
    BASH = shutil.which("bash")
    if BASH is None:
        sys.exit("需要 PATH 中的 Git Bash 来验证安装命令")
    with scratch(".hook-selftest-") as SCRATCH:
        result = unittest.TextTestRunner(verbosity=0).run(unittest.defaultTestLoader.loadTestsFromTestCase(Tests))
    passed = result.testsRun - len(result.failures) - len(result.errors)
    print(f"通过 {passed}/{result.testsRun}")
    sys.exit(0 if result.wasSuccessful() else 1)
