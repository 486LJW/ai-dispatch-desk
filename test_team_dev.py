from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import team


def _write_run(runs_dir: Path, name: str, meta: dict | None = None, log: str | None = None):
    rd = runs_dir / name
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "task.md").write_text("dummy task", encoding="utf-8")
    if meta is not None:
        (rd / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    if log is not None:
        (rd / "log.txt").write_text(log, encoding="utf-8")
    return rd


# ---------------------------------------------------------------------------
# 1. 用量解析 (parse_usage)
# ---------------------------------------------------------------------------

def test_parse_usage_agy_gemini():
    log = (
        "some stderr warning\n"
        "===== stdout =====\n"
        '{"truncated_head": \n'
        '{"event":"init","init":{"model":"gemini-4-neon-high"}}\n'
        '{"event":"message","text":"working..."}\n'
        '{"event":"result","result":{"status":"SUCCESS","response":"done",'
        '"usage":{"input_tokens":12000,"output_tokens":850,"thinking_tokens":0,'
        '"cache_read_tokens":9500,"total_tokens":12850}}}\n'
    )
    assert team.parse_usage("agy", log) == {
        "input_tokens": 12000,
        "output_tokens": 850,
        "thinking_tokens": 0,
        "cache_read_tokens": 9500,
        "total_tokens": 12850,
    }


def test_parse_usage_agy_opus():
    log = (
        "===== stdout =====\n"
        '{"event":"init","model":"claude-opus-5-5-high"}\n'
        '{"event":"result","status":"SUCCESS","response":"ok",'
        '"usage":{"input_tokens":5400,"output_tokens":1100,'
        '"cache_read_input_tokens":4000,"total_tokens":10500}}\n'
    )
    assert team.parse_usage("agy", log) == {
        "input_tokens": 5400,
        "output_tokens": 1100,
        "thinking_tokens": None,
        "cache_read_tokens": 4000,
        "total_tokens": 10500,
    }


def test_parse_usage_agy_camel_and_never_guesses_total():
    log = (
        '{"event":"result","result":{"usage":{'
        '"inputTokens":"3000","outputTokens":400,'
        '"thoughtTokens":250,"cachedContentTokenCount":1200}}}\n'
    )
    assert team.parse_usage("agy", log) == {
        "input_tokens": 3000,
        "output_tokens": 400,
        "thinking_tokens": 250,
        "cache_read_tokens": 1200,
        "total_tokens": None,
    }


def test_parse_usage_codex():
    log = (
        "OpenAI Codex v0.154.0\n"
        "model: gpt-6.2-astra\n"
        "some output...\n"
        "\x1b[2mtokens used\x1b[0m\n"
        "34,567\n"
    )
    assert team.parse_usage("codex", log) == {
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "cache_read_tokens": None,
        "total_tokens": 34567,
    }

    log_inline = "tokens used: 1,000\nmore text\ntokens used\n2500\n"
    assert team.parse_usage("codex", log_inline)["total_tokens"] == 2500


@pytest.mark.parametrize("tool", ["dsh", "ds", "gemini", "unknown_tool"])
def test_parse_usage_other_tools_all_null(tool):
    log = '{"event":"result","usage":{"total_tokens":999}}\ntokens used\n999\n'
    assert team.parse_usage(tool, log) == team.empty_usage()


@pytest.mark.parametrize(
    "tool,log",
    [
        ("agy", ""),
        ("agy", None),
        ("agy", "not json at all\n{broken json"),
        ("agy", '{"event":"result","result":{"usage":"invalid"}}\n'),
        ("agy", '{"event":"result","result":{"usage":{"input_tokens":true,"total_tokens":"abc"}}}\n'),
        ("agy", '{"event":"result","result":{"usage":{"input_tokens":100'),  # 截断
        ("codex", ""),
        ("codex", "tokens used\n"),  # 截断无数字
        ("codex", "tokens used\n12,3\n"),  # 数字在千位处截断
        ("codex", "tokens used: not_a_number\n"),
    ],
)
def test_parse_usage_truncated_or_malformed_returns_null(tool, log):
    assert team.parse_usage(tool, log) == team.empty_usage()


def test_parse_usage_real_samples_if_present():
    samples_dir = Path(__file__).resolve().parent / "samples"
    if not samples_dir.exists():
        pytest.skip("samples/ 目录不存在")
    found = 0
    for log_file in samples_dir.rglob("*log*.txt"):
        found += 1
        meta_file = log_file.parent / "meta.json"
        tool = None
        if meta_file.exists():
            tool = json.loads(meta_file.read_text(encoding="utf-8")).get("tool")
        if not tool:
            low = str(log_file).lower()
            tool = "codex" if "codex" in low else ("agy" if "agy" in low else "other")
        u = team.parse_usage(tool, log_file.read_text(encoding="utf-8", errors="replace"))
        assert set(u.keys()) == set(team.USAGE_KEYS)
        for v in u.values():
            assert v is None or (isinstance(v, int) and not isinstance(v, bool) and v >= 0)
    if found == 0:
        pytest.skip("samples/ 下未找到 *log*.txt")


# ---------------------------------------------------------------------------
# 2. 超时、非零退出、启动失败、被中断均写出 meta.json + 保存 log
# ---------------------------------------------------------------------------

def test_exec_cmd_statuses():
    st, rc, out_b, _err_b, _msg = team._exec_cmd([sys.executable, "-c", "print('hello')"], timeout=10)
    assert st == "ok" and rc == 0 and b"hello" in out_b

    st, rc, _out_b, _err_b, _msg = team._exec_cmd([sys.executable, "-c", "import sys; sys.exit(4)"], timeout=10)
    assert st == "error" and rc == 4

    st, rc, out_b, err_b, msg = team._exec_cmd(
        [
            sys.executable,
            "-c",
            "import sys, time; print('out_before', flush=True); "
            "sys.stderr.write('err_before\\n'); sys.stderr.flush(); time.sleep(30)",
        ],
        timeout=1.5,
    )
    assert st == "timeout"
    assert rc is None
    assert b"out_before" in out_b
    assert b"err_before" in err_b
    assert "timeout" in msg

    st, rc, _out_b, _err_b, msg = team._exec_cmd(["nonexistent_binary_for_team_test_xyz"], timeout=5)
    assert st == "error" and rc is None and msg


def test_run_role_timeout_writes_meta_and_preserves_log(tmp_path, monkeypatch):
    fake_ds_dir = tmp_path / "ds"
    fake_ds_dir.mkdir()
    (fake_ds_dir / "ds.py").write_text(
        "import sys, time\n"
        "sys.stderr.write('partial_log_before_timeout\\n')\n"
        "sys.stderr.flush()\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(team, "HERE", tmp_path)
    monkeypatch.setattr(team, "DS_DIR", fake_ds_dir)

    _out, meta, rd = team.run_role("ds", tmp_path, "hang task", timeout=1.5, tag="tmo")

    assert (rd / "meta.json").exists()
    saved = json.loads((rd / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "timeout"
    assert saved["status"] == "timeout"
    assert saved["exit"] is None
    assert saved["role"] == "ds"
    assert saved["usage"] == team.empty_usage()
    assert (rd / "log.txt").exists()
    assert "partial_log_before_timeout" in (rd / "log.txt").read_text(encoding="utf-8")


def test_run_role_nonzero_and_launch_fail_and_interrupt(tmp_path, monkeypatch):
    fake_ds_dir = tmp_path / "ds"
    fake_ds_dir.mkdir()
    (fake_ds_dir / "ds.py").write_text(
        "import sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(team, "HERE", tmp_path)
    monkeypatch.setattr(team, "DS_DIR", fake_ds_dir)

    # 非零退出
    _out, meta, rd = team.run_role("ds", tmp_path, "fail task", timeout=10, tag="nz")
    assert meta["status"] == "error"
    assert meta["exit"] == 2
    assert json.loads((rd / "meta.json").read_text(encoding="utf-8"))["status"] == "error"

    # 启动失败
    def fake_run_oserror(*args, **kwargs):
        raise FileNotFoundError("executable not found")

    monkeypatch.setattr(subprocess, "run", fake_run_oserror)
    _out, meta2, rd2 = team.run_role("ds", tmp_path, "launch fail", timeout=10, tag="lf")
    assert meta2["status"] == "error"
    assert meta2["exit"] is None
    assert (rd2 / "meta.json").exists()
    assert "executable not found" in (rd2 / "log.txt").read_text(encoding="utf-8")

    # 被中断 (KeyboardInterrupt)
    def fake_run_interrupt(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(subprocess, "run", fake_run_interrupt)
    with pytest.raises(KeyboardInterrupt):
        team.run_role("ds", tmp_path, "ctrl c", timeout=10, tag="int")

    int_dirs = list((tmp_path / "runs").glob("*_ds_int"))
    assert len(int_dirs) == 1
    int_meta = json.loads((int_dirs[0] / "meta.json").read_text(encoding="utf-8"))
    assert int_meta["status"] == "interrupted"
    assert int_meta["exit"] is None
    assert (int_dirs[0] / "log.txt").exists()


def test_run_role_records_usage_for_agy_and_codex(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "HERE", tmp_path)

    agy_stdout = (
        '{"event":"init","init":{"model":"gemini-4-neon-high"}}\n'
        '{"event":"result","result":{"status":"SUCCESS","response":"all good",'
        '"usage":{"input_tokens":2000,"output_tokens":300,"thinking_tokens":150,'
        '"cache_read_tokens":500,"total_tokens":2450}}}\n'
    ).encode("utf-8")

    def fake_agy_run(*args, **kwargs):
        return subprocess.CompletedProcess(args[0], 0, stdout=agy_stdout, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_agy_run)
    out, meta, rd = team.run_role("agy", tmp_path, "check", timeout=60, tag="agyok")
    assert out == "all good"
    assert meta["status"] == "ok"
    assert meta["usage"] == {
        "input_tokens": 2000,
        "output_tokens": 300,
        "thinking_tokens": 150,
        "cache_read_tokens": 500,
        "total_tokens": 2450,
    }
    assert json.loads((rd / "meta.json").read_text(encoding="utf-8"))["usage"] == meta["usage"]

    codex_out = b"model: gpt-6.2-astra\nworked\ntokens used\n8,765\n"

    def fake_codex_run(cmd, *args, **kwargs):
        out_path = Path(cmd[cmd.index("-o") + 1])
        out_path.write_text("codex reply", encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, stdout=codex_out, stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_codex_run)
    out2, meta2, _rd2 = team.run_role("codex", tmp_path, "check", timeout=60, tag="cdxok")
    assert out2 == "codex reply"
    assert meta2["status"] == "ok"
    assert meta2["model"] == "gpt-6.2-astra"
    assert meta2["usage"] == {
        "input_tokens": None,
        "output_tokens": None,
        "thinking_tokens": None,
        "cache_read_tokens": None,
        "total_tokens": 8765,
    }


# ---------------------------------------------------------------------------
# 3. grade 兼容旧留档与无 meta.json 提示
# ---------------------------------------------------------------------------

def test_grade_missing_meta_shows_human_message(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "HERE", tmp_path)
    _write_run(tmp_path / "runs", "20261201_100000_codex_oldhang", meta=None)

    with pytest.raises(SystemExit) as exc:
        team.grade("oldhang", 0, 0, 0, "timeout")
    assert "meta.json" in str(exc.value)


def test_grade_works_on_legacy_meta(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "HERE", tmp_path)
    rd = _write_run(
        tmp_path / "runs",
        "20261201_100001_codex_legacy",
        meta={
            "role": "codex",
            "tool": "codex",
            "model": "gpt-6.2-astra",
            "type": "review",
            "date": "2026-12-01",
            "dir": str(tmp_path),
            "write": False,
            "seconds": 42.0,
            "exit": 0,
            "empty": False,
        },
    )
    team.grade("legacy", 3, 1, 0, "good")
    updated = json.loads((rd / "meta.json").read_text(encoding="utf-8"))
    assert updated["grade"]["ok"] == 3
    assert updated["grade"]["wrong"] == 1
    assert updated["seconds"] == 42.0


# ---------------------------------------------------------------------------
# 4. stats 带用量和失败,旧留档缺失 usage 不拉低平均
# ---------------------------------------------------------------------------

def test_stats_usage_failures_and_legacy_missing_usage(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(team, "HERE", tmp_path)
    runs = tmp_path / "runs"

    # agy 组: 4 次调用 (2 次带 usage: 1000 和 3000; 1 次旧留档无 usage; 1 次未打分 timeout)
    # 平均 token 必须是 (1000+3000)/2 = 2,000,不能被缺失拉低
    # 平均耗时必须是 (20+40+20+40)/4 = 30
    _write_run(
        runs,
        "20261210_010000_agy_a",
        meta={
            "role": "agy",
            "model": "gemini-4-neon-high",
            "type": "code",
            "seconds": 20.0,
            "exit": 0,
            "status": "ok",
            "usage": {"input_tokens": 800, "output_tokens": 200, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 1000},
            "grade": {"ok": 4, "wrong": 1, "fab": 0},
        },
    )
    _write_run(
        runs,
        "20261210_020000_agy_b",
        meta={
            "role": "agy",
            "model": "gemini-4-neon-high",
            "type": "code",
            "seconds": 40.0,
            "exit": 0,
            "status": "ok",
            "usage": {"input_tokens": 2500, "output_tokens": 500, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 3000},
            "grade": {"ok": 5, "wrong": 0, "fab": 0},
        },
    )
    _write_run(
        runs,
        "20261205_030000_agy_legacy",
        meta={
            "role": "agy",
            "model": "gemini-4-neon-high",
            "type": "code",
            "seconds": 20.0,
            "exit": 0,
            "grade": {"ok": 2, "wrong": 0, "fab": 1},
        },
    )
    _write_run(
        runs,
        "20261210_040000_agy_tmo",
        meta={
            "role": "agy",
            "model": "gemini-4-neon-high",
            "type": "code",
            "seconds": 40.0,
            "exit": None,
            "status": "timeout",
            "usage": team.empty_usage(),
        },
    )

    # codex 组: 1 次旧留档无 usage, exit=1 应计入 error (0/1), token 显示 -
    _write_run(
        runs,
        "20261205_050000_codex_err",
        meta={
            "role": "codex",
            "model": "gpt-6.2-astra",
            "type": "review",
            "seconds": 15.0,
            "exit": 1,
        },
    )

    # bench 留档应被忽略
    _write_run(
        runs,
        "20261210_060000_agy_bench_q1",
        meta={
            "role": "agy",
            "model": "should-not-appear",
            "type": "other",
            "seconds": 5.0,
            "exit": 0,
            "status": "ok",
            "usage": {"total_tokens": 999999},
        },
    )

    team.stats()
    out = capsys.readouterr().out

    assert "should-not-appear" not in out
    assert "还有 2 次没打分" in out

    agy_line = next(ln for ln in out.splitlines() if "gemini-4-neon-high" in ln)
    # 次数=4, 超/错=1/0, 核对=13, 对=11, 错=1, 编=1, 总tok=4,000, 均tok=2,000, 均秒=30
    cols = agy_line.split()
    assert cols[0] == "agy"
    assert cols[3] == "4"
    assert cols[4] == "1/0"
    assert cols[5] == "13"
    assert cols[9] == "4,000"
    assert cols[10] == "2,000"
    assert cols[11] == "30"

    codex_line = next(ln for ln in out.splitlines() if "gpt-6.2-astra" in ln)
    ccols = codex_line.split()
    assert ccols[0] == "codex"
    assert ccols[3] == "1"
    assert ccols[4] == "0/1"
    assert ccols[9] == "-"
    assert ccols[10] == "-"
    assert ccols[11] == "15"


# ---------------------------------------------------------------------------
# 5. safe_copy 遇到不可读子目录不崩且照常扫描密钥
# ---------------------------------------------------------------------------

def test_safe_copy_skips_unreadable_dir_and_scans_secrets(tmp_path, monkeypatch, capsys):
    src = tmp_path / "src_repo"
    (src / "sub").mkdir(parents=True)
    (src / "locked").mkdir()
    (src / ".git").mkdir()
    (src / "ok.py").write_text("print('hello')\n", encoding="utf-8")
    (src / "sub" / "cfg.py").write_text("api_key = " + "x" * 20, encoding="utf-8")
    (src / "locked" / "hidden.txt").write_text("cannot read", encoding="utf-8")
    (src / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    monkeypatch.setattr(team, "HERE", tmp_path)

    locked_resolved = (src / "locked").resolve()
    real_scandir = os.scandir

    def fake_scandir(path="."):
        if not isinstance(path, int) and Path(os.fspath(path)).resolve() == locked_resolved:
            raise PermissionError(13, "拒绝访问", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", fake_scandir)

    team.safe_copy(src, "demo_copy")
    out = capsys.readouterr().out

    dst = tmp_path / "work" / "demo_copy"
    assert (dst / "ok.py").exists()
    assert (dst / "sub" / "cfg.py").exists()
    assert not (dst / ".git").exists()
    assert "locked" in out
    assert "cfg.py" in out


# ---------------------------------------------------------------------------
# 6. 安全红线回归检查
# ---------------------------------------------------------------------------

def test_security_guards_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "HERE", tmp_path)

    # protected 受保护目录不给 --write
    protected_dir = tmp_path / "protected" / "proj"
    protected_dir.mkdir(parents=True)
    with pytest.raises(SystemExit) as exc:
        team.run_role("ds", protected_dir, "edit", write=True)
    assert "受保护" in str(exc.value)

    # agy 拒绝写用户目录 / 系统盘
    with pytest.raises(SystemExit) as exc2:
        team.run_role("agy", Path.home(), "edit", write=True)
    assert "拒绝" in str(exc2.value)

    # clean_env 剥离 Claude 认证环境变量
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret-val")
    monkeypatch.setenv("CLAUDE_CODE_SESSION", "sess-val")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("NORMAL_VAR", "keep-me")
    env = team.clean_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_CODE_SESSION" not in env
    assert "CLAUDECODE" not in env
    assert env.get("NORMAL_VAR") == "keep-me"

@pytest.mark.parametrize("tool,flag,readonly,editable", [
    ("codex", "-s", "read-only", "workspace-write"),
    ("gemini", "--approval-mode", "plan", "auto_edit"),
    ("agy", "--mode", "plan", "accept-edits"),
    ("dsh", "--write", None, None),
])
@pytest.mark.parametrize("write", [False, True])
def test_helper_permissions_and_environment(tmp_path, monkeypatch, tool, flag, readonly, editable, write):
    monkeypatch.setattr(team, "HERE", tmp_path)
    monkeypatch.setattr(team, "ROLES", {tool: {"tool": tool, "model": "example"}})
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("SystemDrive", "test-system-volume")
    monkeypatch.setenv("DISPATCH_AGY_BIN", str(tmp_path / "helper"))
    private = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_SESSION", "CLAUDECODE",
               "CLAUDE_CODE_OAUTH_TOKEN", "WAVE_HOOK_RECEIPT")
    for key in private:
        monkeypatch.setenv(key, "test")
    calls = []

    def fake_run(cmd, **opts):
        calls.append((cmd, opts))
        return subprocess.CompletedProcess(cmd, 0, stdout=b"{}", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    team.run_role(tool, tmp_path, "sample", write=write)
    (cmd, opts), = calls
    assert not set(private).intersection(opts["env"])
    if tool == "dsh":
        assert (flag in cmd) == write
    else:
        assert cmd[cmd.index(flag) + 1] == (editable if write else readonly)
    if tool == "agy":
        assert cmd[0] == str(tmp_path / "helper")


def test_custom_protected_name(tmp_path, monkeypatch):
    monkeypatch.setattr(team, "HERE", tmp_path)
    monkeypatch.setenv("DISPATCH_PROTECTED", os.pathsep.join(["other", "original"]))
    with pytest.raises(SystemExit, match="受保护"):
        team.run_role("codex", tmp_path / "original" / "sub", "sample", write=True)
    assert not (tmp_path / "runs").exists()

@pytest.mark.parametrize("job", [
    {"file": "task.md", "write": True},
    {"goal": "sample"},
    {"file": "task.md", "fix_rounds": 1},
])
def test_wave_refuses_protected_outputs(tmp_path, monkeypatch, job):
    monkeypatch.setenv("DISPATCH_PROTECTED", "original")
    target = tmp_path / "original" / "new"
    spec = tmp_path / "wave.json"
    task = {"role": "codex", "dir": str(target), "id": "demo", **job}
    spec.write_text(json.dumps({"tasks": [task]}), encoding="utf-8")
    result = subprocess.run([sys.executable, str(team.HERE / "wave.py"), "run", str(spec), "--dry-run"],
                            capture_output=True, encoding="utf-8", timeout=15)
    assert result.returncode == 1 and "受保护" in result.stderr
    assert not target.exists()
