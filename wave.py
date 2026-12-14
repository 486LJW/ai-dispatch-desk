#!/usr/bin/env python3
"""wave.py - 并行任务波次调度与自动验收器。

用法:
  python wave.py run <wave.json> [--team <team.py 路径>] [--max-parallel N] [--dry-run]
  python wave.py check [wave.json]
  python wave.py --selftest
"""

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import redirect_stdout
from pathlib import Path
from typing import Iterable, Any, Dict, List, Optional, Tuple

WAVE_HOME = Path(__file__).resolve().parent
VALID_TASK_TYPES = ("review", "research", "code", "critic", "other")
MAX_SUMMARY_LINES = 60
MAX_CHECK_LINES = 15
MAX_TAIL_LINES = 8
MAX_ACCEPT_LINE_LEN = 80
MAX_REASON_LEN = 120
ACCEPT_TAIL_STORE_LINES = 15
DEFAULT_FIX_TAIL_LINES = 200
AGY_MIN_WEEKLY_PCT = 5
MAX_STATE_JSON_BYTES = 5 * 1024 * 1024
LEGACY_ACTIVE_WAVE_TTL_SEC = 24 * 3600
_FAILED_SUMMARY_STATUSES = ("accept_fail", "stuck", "error", "timeout")
_BAD_DEP_STATUSES = ("accept_fail", "stuck", "error", "timeout", "skipped")
_TERMINAL_STATUSES = ("ok", "accept_fail", "stuck", "error", "timeout", "skipped")
_ACTIVE_STATUSES = ("pending", "running")
_META_OK_STATUSES = ("ok", "success")
_DEFAULT_QUOTA_CHECKER_OVERRIDE: Optional[Any] = None
_DEFAULT_RUNS_ROOT_OVERRIDE: Optional[Path] = None

_PCT_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*%$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

_INVALID_ID_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_ARCHIVE_RE = re.compile(r"留档\s+(.+?)(?:\s+={3,}\s*)?$")
_ACCEPT_TIME_RE = re.compile(r"\bin\s+\d+(?:\.\d+)?s\b")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?\b")
_TEAM_EMPTY_HINT_RE = re.compile(
    r"\[没有输出[,，]看留档目录里的\s*log\.txt[。.]402=欠费[,，]请停止派活\]"
)
_BILLING_402_RE = re.compile(r"HTTP(?:/\d(?:\.\d)?)? 402 Payment Required(?:: 欠费)?", re.I)


def _configure_utf8_stdio() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S")


def _norm_dir(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path_str)))


def _dirs_overlap(norm_a: str, norm_b: str) -> bool:
    if not norm_a or not norm_b:
        return False
    if norm_a == norm_b:
        return True
    try:
        common = os.path.commonpath([norm_a, norm_b])
    except ValueError:
        return False
    return common == norm_a or common == norm_b


def _sanitize_name(name: str) -> str:
    cleaned = _INVALID_ID_RE.sub("_", name.strip())
    cleaned = cleaned.replace(" ", "_").strip(".")
    return cleaned or "wave"


def _to_text(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _to_int_nonbool(val: Any) -> Optional[int]:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        s = val.strip().replace(",", "")
        if s.isdigit():
            return int(s)
    return None


def _default_team_path() -> Path:
    for cand in (
        WAVE_HOME / "team.py",
        WAVE_HOME.parent / "team.py",
        WAVE_HOME.parent.parent / "team.py",
    ):
        if cand.is_file():
            return cand
    return WAVE_HOME / "team.py"


def _child_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "WAVE_HOOK_"))}
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3] + "..."


def _last_non_empty_line(text: str) -> str:
    for ln in reversed(text.splitlines()):
        s = " ".join(ln.strip().split())
        if s:
            return s
    return ""


def _tail_lines(text: str, limit: int) -> List[str]:
    lines = [ln.rstrip("\r") for ln in text.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) > limit:
        lines = lines[-limit:]
    return lines


def _record_hook_dispatch(*, finished: bool = False) -> None:
    """Advance this Bash invocation's receipt: pending -> dispatched -> finished."""
    receipt = os.environ.get("WAVE_HOOK_RECEIPT", "")
    if not re.fullmatch(r"[a-f0-9]{64}:[a-f0-9]{32}", receipt):
        return
    import sqlite3
    from contextlib import closing

    key, token = receipt.split(":")
    try:
        root = os.environ.get("WAVE_HOOK_TEMP") or tempfile.gettempdir()
        path = Path(root) / f"cc-cost-guard-{key}.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=2)) as db, db:
            prior = int(finished)
            db.execute("UPDATE background_wave SET dispatched = ? WHERE token = ? AND dispatched = ?",
                       (prior + 1, token, prior))
    except (OSError, ValueError, sqlite3.Error):
        pass


def _detect_billing_402(text: str) -> bool:
    return bool(_BILLING_402_RE.fullmatch(text.strip()))


def _is_billing_stderr(text: str) -> bool:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) == 1:
        return _detect_billing_402(lines[0])
    return (len(lines) > 2 and lines[0] == "Traceback (most recent call last):"
            and bool(re.fullmatch(r"urllib\.error\.HTTPError: HTTP Error 402: Payment Required", lines[-1], re.I)))


def _billing_error(error: Any) -> bool:
    if isinstance(error, dict):
        return (any(_to_int_nonbool(error.get(field)) == 402
                    for field in ("code", "status", "http_status", "status_code"))
                or _detect_billing_402(str(error.get("message") or "")))
    return isinstance(error, str) and _detect_billing_402(error)


def _billing_from_archive(archive: Path, details: Dict[str, Any]) -> bool:
    tool = details.get("tool")
    failed = (str(details.get("status")).lower() in ("error", "failed", "failure")
              and _to_int_nonbool(details.get("exit")) not in (None, 0))
    if tool not in ("gemini", "agy") and not failed:
        return False
    try:
        with (archive / "log.txt").open("rb") as stream:
            data = stream.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            return False
        text = data.decode("utf-8", errors="replace").replace("\r\n", "\n")
        if tool in ("ds", "dsh"):
            return _is_billing_stderr(text)
        if tool == "codex":
            last = _ANSI_ESCAPE_RE.sub("", text).strip().split("\n")[-1].strip()
            return bool(details.get("empty") is True and re.fullmatch(
                r"ERROR: (?:unexpected status |HTTP(?:/\d(?:\.\d)?)? )402 Payment Required(?:[: ,].*)?", last, re.I))
        if tool not in ("gemini", "agy"):
            return False
        stderr, separator, stdout = text.partition("\n===== stdout =====\n")
        if not separator:
            return False
        if failed and _is_billing_stderr(stderr):
            return True
        if tool == "gemini":
            payload = json.loads(stdout[stdout.index("{"):])
            return isinstance(payload, dict) and _billing_error(payload.get("error"))
        result = None
        for line in stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("event") == "result":
                result = event["result"] if isinstance(event.get("result"), dict) else event
        return bool(result and _billing_error(result.get("error")))
    except (OSError, ValueError, RecursionError):
        return False


def _atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(payload, encoding="utf-8")
    for attempt in range(3):
        try:
            os.replace(str(tmp), str(path))
            return
        except PermissionError:
            if attempt == 2:
                path.write_text(payload, encoding="utf-8")
                try:
                    tmp.unlink()
                except OSError:
                    pass
                return
            time.sleep(0.05)


def load_and_validate_wave(
    wave_path: Path, max_parallel_override: Optional[int] = None
) -> Dict[str, Any]:
    """读取并校验 wave.json,检测字段合法性、重复/未知 id 和循环依赖。"""
    if not wave_path.is_file():
        raise ValueError(f"wave 文件不存在: {wave_path}")
    try:
        raw = json.loads(wave_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"解析 wave.json 失败: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError("wave.json 顶层必须是 JSON 对象")

    name = raw.get("name")
    if name is None or (isinstance(name, str) and not name.strip()):
        name = wave_path.stem
    elif not isinstance(name, str):
        raise ValueError("name 必须是字符串")
    else:
        name = name.strip()

    mp = raw.get("max_parallel", 4)
    if max_parallel_override is not None:
        mp = max_parallel_override
    if isinstance(mp, bool) or not isinstance(mp, int) or mp < 1:
        raise ValueError(f"max_parallel 必须是 >= 1 的整数,收到: {mp!r}")

    default_fix_tail = raw.get("fix_tail_lines", DEFAULT_FIX_TAIL_LINES)
    if (
        isinstance(default_fix_tail, bool)
        or not isinstance(default_fix_tail, int)
        or default_fix_tail < 1
    ):
        raise ValueError(
            f"fix_tail_lines 必须是 >= 1 的整数,收到: {default_fix_tail!r}"
        )

    raw_tasks = raw.get("tasks")
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError("tasks 必须是非空数组")

    tasks: List[Dict[str, Any]] = []
    seen_ids = set()

    for idx, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise ValueError(f"tasks[{idx}] 必须是对象")

        tid = item.get("id")
        if not isinstance(tid, str) or not tid.strip():
            raise ValueError(f"tasks[{idx}].id 必须是非空字符串")
        tid = tid.strip()
        if _INVALID_ID_RE.search(tid) or tid in (".", "..") or ".." in tid:
            raise ValueError(f"tasks[{idx}].id 包含非法文件名字符: {tid!r}")
        if tid in seen_ids:
            raise ValueError(f"任务 id 重复: {tid!r}")
        seen_ids.add(tid)

        role = item.get("role")
        if not isinstance(role, str) or not role.strip():
            raise ValueError(f"任务 {tid!r} 的 role 必须是非空字符串")
        role = role.strip()

        tdir = item.get("dir")
        if not isinstance(tdir, str) or not tdir.strip():
            raise ValueError(f"任务 {tid!r} 的 dir 必须是非空字符串")
        tdir = tdir.strip()

        has_file = item.get("file") is not None
        has_goal = item.get("goal") is not None
        if has_file and has_goal:
            raise ValueError(f"任务 {tid!r} 不能同时指定 file 和 goal")
        if not has_file and not has_goal:
            raise ValueError(f"任务 {tid!r} 必须指定 file 或 goal 之一")

        tfile: Optional[str] = None
        goal: Optional[str] = None
        auto_task_file: Optional[str] = None
        if has_file:
            raw_file = item.get("file")
            if not isinstance(raw_file, str) or not raw_file.strip():
                raise ValueError(f"任务 {tid!r} 的 file 必须是非空字符串")
            tfile = raw_file.strip()
        else:
            raw_goal = item.get("goal")
            if not isinstance(raw_goal, str) or not raw_goal.strip():
                raise ValueError(f"任务 {tid!r} 的 goal 必须是非空字符串")
            goal = raw_goal.strip()
            auto_task_file = str(Path(tdir) / "TASK_AUTO.md")

        raw_ctx = item.get("context_files", [])
        if raw_ctx is None:
            raw_ctx = []
        if not isinstance(raw_ctx, list) or not all(
            isinstance(x, str) and x.strip() for x in raw_ctx
        ):
            raise ValueError(f"任务 {tid!r} 的 context_files 必须是非空字符串数组")
        context_files = [x.strip() for x in raw_ctx]

        raw_rules = item.get("rules", [])
        if raw_rules is None:
            raw_rules = []
        if not isinstance(raw_rules, list) or not all(
            isinstance(x, str) and x.strip() for x in raw_rules
        ):
            raise ValueError(f"任务 {tid!r} 的 rules 必须是非空字符串数组")
        rules_list = list(raw_rules)

        write = item.get("write", False)
        if not isinstance(write, bool):
            raise ValueError(f"任务 {tid!r} 的 write 必须是布尔值")

        ttype = item.get("type", "other")
        if not isinstance(ttype, str) or ttype not in VALID_TASK_TYPES:
            raise ValueError(
                f"任务 {tid!r} 的 type 必须是 {VALID_TASK_TYPES} 之一,收到: {ttype!r}"
            )

        tag = item.get("tag")
        if tag is None or (isinstance(tag, str) and not tag.strip()):
            tag = tid
        elif not isinstance(tag, str):
            raise ValueError(f"任务 {tid!r} 的 tag 必须是字符串")
        else:
            tag = tag.strip()

        timeout = item.get("timeout", 1800)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError(f"任务 {tid!r} 的 timeout 必须是正数,收到: {timeout!r}")
        timeout_int = max(1, int(timeout))

        after = item.get("after", [])
        if after is None:
            after = []
        if not isinstance(after, list) or not all(
            isinstance(x, str) and x.strip() for x in after
        ):
            raise ValueError(f"任务 {tid!r} 的 after 必须是字符串数组")
        after_clean = [x.strip() for x in after]

        retry = item.get("retry", 0)
        if isinstance(retry, bool) or not isinstance(retry, int) or retry < 0:
            raise ValueError(f"任务 {tid!r} 的 retry 必须是非负整数,收到: {retry!r}")

        fix_rounds = item.get("fix_rounds", 0)
        if isinstance(fix_rounds, bool) or not isinstance(fix_rounds, int) or fix_rounds < 0:
            raise ValueError(
                f"任务 {tid!r} 的 fix_rounds 必须是非负整数,收到: {fix_rounds!r}"
            )

        # Planning and repair can create files even before the helper starts.
        if write or has_goal or fix_rounds:
            from dispatch_paths import is_protected
            if is_protected(tdir):
                raise ValueError(f"任务 {tid!r} 拒绝写入受保护的目录 {tdir!r}")

        fix_tail_lines = item.get("fix_tail_lines", default_fix_tail)
        if (
            isinstance(fix_tail_lines, bool)
            or not isinstance(fix_tail_lines, int)
            or fix_tail_lines < 1
        ):
            raise ValueError(
                f"任务 {tid!r} 的 fix_tail_lines 必须是 >= 1 的整数,收到: {fix_tail_lines!r}"
            )

        raw_fix_note = item.get("fix_note")
        if raw_fix_note is None:
            fix_note = ""
        elif not isinstance(raw_fix_note, str):
            raise ValueError(f"任务 {tid!r} 的 fix_note 必须是字符串")
        else:
            fix_note = raw_fix_note

        raw_bak = item.get("backup_globs", [])
        if raw_bak is None:
            raw_bak = []
        if not isinstance(raw_bak, list):
            raise ValueError(f"任务 {tid!r} 的 backup_globs 必须是字符串数组")
        backup_globs: List[str] = []
        for g_idx, pat in enumerate(raw_bak):
            if not isinstance(pat, str) or not pat.strip():
                raise ValueError(
                    f"任务 {tid!r} 的 backup_globs[{g_idx}] 必须是非空字符串"
                )
            pat_clean = pat.strip().replace("\\", "/")
            if (
                pat_clean.startswith("/")
                or Path(pat_clean).is_absolute()
                or (len(pat_clean) >= 2 and pat_clean[1] == ":")
                or ".." in pat_clean.split("/")
            ):
                raise ValueError(
                    f"任务 {tid!r} 的 backup_globs[{g_idx}] 必须是任务目录内的相对通配,收到: {pat!r}"
                )
            backup_globs.append(pat_clean)

        raw_accept = item.get("accept", [])
        if raw_accept is None:
            raw_accept = []
        if not isinstance(raw_accept, list):
            raise ValueError(f"任务 {tid!r} 的 accept 必须是数组")
        accept_list: List[Dict[str, Any]] = []
        for a_idx, a_item in enumerate(raw_accept):
            if not isinstance(a_item, dict):
                raise ValueError(f"任务 {tid!r} 的 accept[{a_idx}] 必须是对象")
            acmd = a_item.get("cmd")
            if (
                not isinstance(acmd, list)
                or not acmd
                or not all(isinstance(x, str) for x in acmd)
            ):
                raise ValueError(
                    f"任务 {tid!r} 的 accept[{a_idx}].cmd 必须是非空字符串列表(不经 shell)"
                )
            acwd = a_item.get("cwd", tdir)
            if not isinstance(acwd, str) or not acwd.strip():
                raise ValueError(f"任务 {tid!r} 的 accept[{a_idx}].cwd 必须是非空字符串")
            atimeout = a_item.get("timeout", 900)
            if (
                isinstance(atimeout, bool)
                or not isinstance(atimeout, (int, float))
                or atimeout <= 0
            ):
                raise ValueError(
                    f"任务 {tid!r} 的 accept[{a_idx}].timeout 必须是正数"
                )
            expect_exit = a_item.get("expect_exit", 0)
            if isinstance(expect_exit, bool) or not isinstance(expect_exit, int):
                raise ValueError(
                    f"任务 {tid!r} 的 accept[{a_idx}].expect_exit 必须是整数"
                )
            accept_list.append(
                {
                    "cmd": list(acmd),
                    "cwd": acwd.strip(),
                    "timeout": float(atimeout),
                    "expect_exit": expect_exit,
                }
            )

        tasks.append(
            {
                "id": tid,
                "role": role,
                "dir": tdir,
                "_norm_dir": _norm_dir(tdir),
                "file": tfile,
                "goal": goal,
                "context_files": context_files,
                "rules": rules_list,
                "auto_task_file": auto_task_file,
                "write": write,
                "_writes_dir": bool(write or goal is not None),
                "type": ttype,
                "tag": tag,
                "timeout": timeout_int,
                "after": after_clean,
                "accept": accept_list,
                "retry": retry,
                "fix_rounds": fix_rounds,
                "fix_tail_lines": fix_tail_lines,
                "fix_note": fix_note,
                "backup_globs": backup_globs,
            }
        )

    # Check unknown after references
    for t in tasks:
        for dep in t["after"]:
            if dep not in seen_ids:
                raise ValueError(f"任务 {t['id']!r} 的 after 引用了不存在的任务 id: {dep!r}")
            if dep == t["id"]:
                raise ValueError(f"检测到自依赖循环: {t['id']!r} -> {t['id']!r}")

    list(_dependency_order(tasks))

    return {
        "name": name,
        "max_parallel": mp,
        "tasks": tasks,
    }


def _dependency_order(tasks: List[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    tasks_by_id = {task["id"]: task for task in tasks}
    remaining = {task["id"]: len(task["after"]) for task in tasks}
    dependents: Dict[str, List[str]] = {tid: [] for tid in remaining}
    for task in tasks:
        for dep in task["after"]:
            dependents[dep].append(task["id"])
    ready = [tid for tid, count in remaining.items() if count == 0]
    for tid in ready:
        yield tasks_by_id[tid]
        for successor in dependents[tid]:
            remaining[successor] -= 1
            if remaining[successor] == 0:
                ready.append(successor)
    if len(ready) != len(tasks):
        stuck = [tid for tid, count in remaining.items() if count]
        raise ValueError("检测到循环依赖，无法排序: " + ", ".join(stuck[:10]))


def compute_batches(tasks: List[Dict[str, Any]]) -> List[List[Dict[str, Any]]]:
    """按依赖层级划分先后批次(同层内有同目录写冲突也会标注)。"""
    levels: Dict[str, int] = {}
    for task in _dependency_order(tasks):
        levels[task["id"]] = max((levels[dep] + 1 for dep in task["after"]), default=0)
    batches: List[List[Dict[str, Any]]] = [[] for _ in range(max(levels.values(), default=-1) + 1)]
    for task in tasks:
        batches[levels[task["id"]]].append(task)
    return batches


def build_team_cmd(
    team_path: Path,
    task: Dict[str, Any],
    *,
    file_override: Optional[str] = None,
    write_override: Optional[bool] = None,
    tag_override: Optional[str] = None,
) -> List[str]:
    tfile = file_override if file_override is not None else task["file"]
    use_write = task["write"] if write_override is None else write_override
    use_tag = tag_override if tag_override is not None else task["tag"]
    cmd = [
        sys.executable,
        str(team_path),
        "ask",
        task["role"],
        "--dir",
        task["dir"],
        "-f",
        str(tfile),
    ]
    if use_write:
        cmd.append("--write")
    cmd += [
        "--type",
        task["type"],
        "--tag",
        use_tag,
        "--timeout",
        str(int(task["timeout"])),
    ]
    return cmd


def format_dry_run(wave: Dict[str, Any], team_path: Path) -> str:
    lines: List[str] = []
    lines.append(
        f"[DRY-RUN] wave={wave['name']} tasks={len(wave['tasks'])} "
        f"max_parallel={wave['max_parallel']} team={team_path}"
    )
    batches = compute_batches(wave["tasks"])
    for idx, batch in enumerate(batches, start=1):
        # Detect same-dir / parent-child write serialization within this batch
        write_tasks = [t for t in batch if t["_writes_dir"]]
        serial_notes: List[str] = []
        visited_w = set()
        for i, _wt in enumerate(write_tasks):
            if i in visited_w:
                continue
            comp = [i]
            visited_w.add(i)
            qi = 0
            while qi < len(comp):
                cur_i = comp[qi]
                qi += 1
                for j, other_wt in enumerate(write_tasks):
                    if j not in visited_w and _dirs_overlap(
                        write_tasks[cur_i]["_norm_dir"], other_wt["_norm_dir"]
                    ):
                        visited_w.add(j)
                        comp.append(j)
            if len(comp) > 1:
                ids = [write_tasks[c_idx]["id"] for c_idx in comp]
                norms = {write_tasks[c_idx]["_norm_dir"] for c_idx in comp}
                lbl = "同目录写自动串行" if len(norms) == 1 else "父子目录写自动串行"
                serial_notes.append(f"{'/'.join(ids)} {lbl}")
        note_s = f" ({'; '.join(serial_notes)})" if serial_notes else ""
        lines.append(f"批次 {idx} ({len(batch)} 条){note_s}:")
        for t in batch:
            after_s = f" after={t['after']}" if t["after"] else ""
            retry_s = f" retry={t['retry']}" if t["retry"] else ""
            fix_s = f" fix_rounds={t['fix_rounds']}" if t["fix_rounds"] else ""
            mode_s = " [goal->TASK_AUTO.md]" if t["goal"] is not None else ""
            lines.append(f"  - {t['id']} [{t['role']}]{mode_s}{after_s}{retry_s}{fix_s}")
            if t["goal"] is not None:
                auto_file = t["auto_task_file"]
                lines.append(f"    goal: {_truncate(' '.join(t['goal'].split()), 120)}")
                if t["context_files"]:
                    lines.append(f"    context_files: {t['context_files']}")
                if t["rules"]:
                    lines.append(f"    rules: {len(t['rules'])} 条(原样写入 TASK_AUTO.md)")
                plan_cmd = build_team_cmd(
                    team_path,
                    t,
                    file_override=f"<run_dir>/{t['id']}.plan.md",
                    write_override=True,
                    tag_override=f"{t['tag']}_plan",
                )
                main_cmd = build_team_cmd(team_path, t, file_override=auto_file)
                lines.append(
                    f"    step1(写任务书 -> {auto_file}): {subprocess.list2cmdline(plan_cmd)}"
                )
                lines.append(f"    step2(正式派活): {subprocess.list2cmdline(main_cmd)}")
            else:
                cmd = build_team_cmd(team_path, t)
                lines.append(f"    cmd: {subprocess.list2cmdline(cmd)}")
            for a_idx, acc in enumerate(t["accept"], start=1):
                lines.append(
                    f"    accept{a_idx} (cwd={acc['cwd']}, expect={acc['expect_exit']}, "
                    f"timeout={acc['timeout']}s): {subprocess.list2cmdline(acc['cmd'])}"
                )
            if t["fix_rounds"] > 0:
                if not t["accept"]:
                    lines.append(
                        f"    fix_loop: fix_rounds={t['fix_rounds']} "
                        "(注意: 未配置 accept 命令,不会触发返工循环)"
                    )
                else:
                    fix_fail_tmpl = str(Path(t["dir"]) / "ACCEPT_FAIL_<R>.txt")
                    fix_cmd = build_team_cmd(
                        team_path,
                        t,
                        file_override=f"<run_dir>/{t['id']}.fix<R>.md",
                        tag_override=f"{t['tag']}_fix<R>",
                    )
                    lines.append(
                        f"    fix_loop: 最多 {t['fix_rounds']} 轮 "
                        f"(验收不过写 {fix_fail_tmpl} 尾部 {t['fix_tail_lines']} 行; "
                        "连续两轮失败摘要相同标 stuck 提前停)"
                    )
                    if t["backup_globs"]:
                        bak_tmpl = str(Path(t["dir"]) / "_fix_bak" / "round<R>")
                        lines.append(f"    fix_backup: {t['backup_globs']} -> {bak_tmpl}/")
                    if t["fix_note"]:
                        note_preview = _truncate(" ".join(t["fix_note"].split()), 100)
                        lines.append(f"    fix_note: {note_preview}")
                    lines.append(f"    fix_cmd(返工重派): {subprocess.list2cmdline(fix_cmd)}")
    return "\n".join(lines)


def _find_archive_dir(
    output_text: str,
    team_path: Path,
    role: str,
    tag: str,
    attempt_start_ts: float,
) -> Optional[Path]:
    """从 team.py 输出找「留档 <路径>」;找不到则按 tag 在 runs/ 中找最新目录。"""
    for ln in output_text.splitlines():
        if not (ln.startswith(f"===== {role} ") and ln.rstrip().endswith(" =====")):
            continue
        m = _ARCHIVE_RE.search(ln.strip())
        if m:
            raw_p = m.group(1).strip().strip('"').strip("'")
            cand = Path(raw_p)
            if not cand.is_absolute():
                rel_team = team_path.parent / cand
                if rel_team.is_dir():
                    return rel_team.resolve()
            if cand.is_dir():
                return cand.resolve()

    runs_dir = team_path.resolve().parent / "runs"
    if not tag or not runs_dir.is_dir():
        return None

    exact_role_suffix = f"_{role}_{tag}"
    tag_suffix = f"_{tag}"
    best_role: List[Tuple[float, str, Path]] = []
    best_tag: List[Tuple[float, str, Path]] = []

    try:
        entries = list(runs_dir.iterdir())
    except OSError:
        return None

    for d in entries:
        if not d.is_dir():
            continue
        mf = d / "meta.json"
        if not mf.is_file():
            continue
        try:
            mtime = mf.stat().st_mtime
        except OSError:
            continue
        if mtime < attempt_start_ts - 5.0:
            continue
        if d.name.endswith(exact_role_suffix):
            best_role.append((mtime, d.name, d))
        elif d.name.endswith(tag_suffix):
            best_tag.append((mtime, d.name, d))

    chosen = best_role or best_tag
    if not chosen:
        return None
    chosen.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return chosen[0][2].resolve()


def _read_meta(archive_dir: Optional[Path]) -> Optional[Dict[str, Any]]:
    if archive_dir is None:
        return None
    mf = archive_dir / "meta.json"
    if not mf.is_file():
        return None
    try:
        data = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _extract_tokens(meta: Optional[Dict[str, Any]]) -> Optional[int]:
    if not isinstance(meta, dict):
        return None
    usage = meta.get("usage")
    if not isinstance(usage, dict):
        return None
    return _to_int_nonbool(usage.get("total_tokens"))


def _outer_timeout_for_task(timeout_sec: int) -> float:
    # team.py 对 agy/dsh 内部给 timeout + 60s 宽限;长任务给 +90s 让 team.py 写完 meta.json
    if timeout_sec >= 30:
        return float(timeout_sec + 90)
    return float(timeout_sec) + 1.5


def _run_accept_commands(
    task: Dict[str, Any], run_dir: Path, log_prefix: str = ""
) -> Tuple[bool, List[Dict[str, Any]], str]:
    results: List[Dict[str, Any]] = []
    all_ok = True
    failed_raw_out = ""
    for idx, acc in enumerate(task["accept"], start=1):
        if log_prefix:
            log_name = f"{task['id']}.{log_prefix}.accept{idx}.log"
        else:
            log_name = f"{task['id']}.accept{idx}.log"
        log_path = run_dir / log_name
        t0 = time.monotonic()
        status = "error"
        exit_code: Optional[int] = None
        out_text = ""
        try:
            r = subprocess.run(
                acc["cmd"],
                cwd=acc["cwd"],
                env=_child_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=acc["timeout"],
                shell=False,
            )
            exit_code = r.returncode
            out_text = _to_text(r.stdout)
            status = "ok" if exit_code == acc["expect_exit"] else "error"
        except subprocess.TimeoutExpired as exc:
            out_text = _to_text(exc.stdout)
            if out_text and not out_text.endswith("\n"):
                out_text += "\n"
            out_text += f"[accept timeout after {acc['timeout']}s]\n"
            status = "timeout"
            exit_code = None
        except OSError as exc:
            out_text = f"[accept oserror] {exc}\n"
            status = "error"
            exit_code = None

        elapsed = round(time.monotonic() - t0, 2)
        log_path.write_text(out_text, encoding="utf-8", errors="replace")
        last_ln = _last_non_empty_line(out_text)
        if not last_ln:
            if status == "timeout":
                last_ln = f"timeout after {acc['timeout']}s"
            else:
                last_ln = f"exit={exit_code}"
        last_ln = _truncate(last_ln, MAX_ACCEPT_LINE_LEN)
        tail_15 = _tail_lines(out_text, ACCEPT_TAIL_STORE_LINES)

        results.append(
            {
                "index": idx,
                "cmd": acc["cmd"],
                "cwd": acc["cwd"],
                "expect_exit": acc["expect_exit"],
                "exit_code": exit_code,
                "status": status,
                "seconds": elapsed,
                "last_line": last_ln,
                "tail_15": tail_15,
                "log_file": log_name,
            }
        )
        if status != "ok":
            all_ok = False
            failed_raw_out = out_text
            break

    return all_ok, results, failed_raw_out


def _add_tokens(acc: Optional[int], val: Optional[int]) -> Optional[int]:
    if isinstance(val, int):
        return (acc or 0) + val
    return acc


def _accept_failure_signature(failed_acc: Dict[str, Any]) -> Tuple[Any, ...]:
    norm_lines: List[str] = []
    for ln in failed_acc.get("tail_15") or []:
        s = ln.strip()
        s = _ISO_TS_RE.sub("<TS>", s)
        s = _ACCEPT_TIME_RE.sub("in <TIME>", s)
        norm_lines.append(s)
    return (
        failed_acc.get("index"),
        failed_acc.get("status"),
        failed_acc.get("exit_code"),
        "\n".join(norm_lines),
    )


def _write_accept_fail_file(
    task_dir: Path,
    round_idx: int,
    failed_acc: Dict[str, Any],
    raw_out_text: str,
    tail_lines_limit: int,
) -> Path:
    task_dir.mkdir(parents=True, exist_ok=True)
    out_path = task_dir / f"ACCEPT_FAIL_{round_idx}.txt"
    all_lines = [ln.rstrip("\r") for ln in raw_out_text.splitlines()]
    while all_lines and not all_lines[-1].strip():
        all_lines.pop()
    total_lines = len(all_lines)
    if total_lines > tail_lines_limit:
        kept = all_lines[-tail_lines_limit:]
        trunc_note = f"[共 {total_lines} 行,仅保留尾部 {tail_lines_limit} 行]\n"
    else:
        kept = all_lines
        trunc_note = ""

    cmd_str = subprocess.list2cmdline(failed_acc.get("cmd") or [])
    header = (
        f"# 验收失败输出 (触发第 {round_idx} 轮返工)\n"
        f"# 命令: {cmd_str}\n"
        f"# 目录: {failed_acc.get('cwd')}\n"
        f"# 状态: {failed_acc.get('status')} (exit={failed_acc.get('exit_code')}, "
        f"expect={failed_acc.get('expect_exit')})\n"
        f"---\n"
    )
    body = "\n".join(kept)
    if body:
        body += "\n"
    out_path.write_text(header + trunc_note + body, encoding="utf-8", errors="replace")
    return out_path


def _backup_files(
    task_dir: Path, backup_globs: List[str], round_idx: int
) -> Tuple[Optional[str], List[str]]:
    if not backup_globs:
        return None, []
    base = task_dir.resolve()
    if not base.is_dir():
        return None, []
    bak_root = base / "_fix_bak" / f"round{round_idx}"
    copied: List[str] = []
    seen_rel = set()
    for pat in backup_globs:
        for src in sorted(base.glob(pat)):
            if not src.is_file():
                continue
            try:
                src_res = src.resolve()
                rel = src_res.relative_to(base)
            except (OSError, ValueError):
                continue
            if rel.parts and rel.parts[0] == "_fix_bak":
                continue
            rel_key = rel.as_posix()
            if rel_key in seen_rel:
                continue
            seen_rel.add(rel_key)
            dst = bak_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(src_res), str(dst))
            copied.append(rel_key)
    return (str(bak_root) if copied else None), copied


def _build_plan_prompt(task: Dict[str, Any], auto_task_file: str) -> str:
    lines: List[str] = [
        "# 写任务书（自动展开目标）",
        "",
        "你现在的步骤是**写任务书**（不是直接实施最终代码）：请先阅读下面的上下文文件，"
        f"把目标展开成一份完整、清晰、可直接执行的任务书，保存到本任务目录的 `TASK_AUTO.md`（路径：`{auto_task_file}`）。",
        "",
        "## 目标（goal）",
        task["goal"],
        "",
        "## 需要先阅读的上下文文件（context_files）",
    ]
    if task["context_files"]:
        for cf in task["context_files"]:
            lines.append(f"- `{cf}`")
    else:
        lines.append("- 无指定文件，请自行查看当前任务目录结构与关键文件了解上下文。")

    lines.append("")
    lines.append("## 红线（rules，必须原样写入不得改弱）")
    if task["rules"]:
        lines.append("以下红线必须**逐条原样写入** `TASK_AUTO.md` 的「硬规矩」章节，不得删除、合并或改弱：")
        for r in task["rules"]:
            lines.append(f"- {r}")
    else:
        lines.append("- 无额外指定红线。")

    lines += [
        "",
        "## `TASK_AUTO.md` 必须包含以下五个部分",
        "1. **背景**：基于上下文文件说明当前现状、涉及的文件与约束。",
        "2. **硬规矩**：逐条原样写入上述红线（不得改弱），并明确不运行任何命令、只读写当前任务目录等要求。",
        "3. **要做的**：具体、分步、可执行的实现或分析清单。",
        "4. **交付物**：需要新建或修改的文件路径清单。",
        "5. **自检方式**：说明交回前如何静态核对，以及外部验收关注点。",
        "",
        "## 本步硬规矩",
        "- 本步只创建或覆盖写入 `TASK_AUTO.md`，不要修改其他业务代码或测试文件。",
        "- 不运行任何命令。",
        "- 只读写当前任务目录内的文件。",
    ]
    return "\n".join(lines) + "\n"


def _build_fix_prompt(
    task: Dict[str, Any],
    orig_task_file: str,
    accept_fail_file: str,
    failed_acc: Dict[str, Any],
    round_idx: int,
) -> str:
    max_rounds = int(task["fix_rounds"])
    cmd_str = subprocess.list2cmdline(failed_acc.get("cmd") or [])
    lines: List[str] = [
        f"# 自动返工任务书（第 {round_idx}/{max_rounds} 轮）",
        "",
        f"本任务验收未通过，请进行第 {round_idx} 轮返工（最多 {max_rounds} 轮）。",
        "",
        "## 必读文件",
        f"- 原任务书（请先重读，确认原目标与红线）：`{orig_task_file}`",
        f"- 本轮验收失败输出文件：`{accept_fail_file}`",
        "",
        "## 本轮失败验收命令",
        f"- 命令：`{cmd_str}`",
        f"- 工作目录：`{failed_acc.get('cwd')}`",
        f"- 状态：`{failed_acc.get('status')}`（退出码={failed_acc.get('exit_code')}，期望退出码={failed_acc.get('expect_exit')}）",
        "",
        "## 固定规矩（严格遵守）",
        "1. 不许删除或放宽已有的检查和测试来通过验收。",
        "2. 先判断是产品代码错还是测试写错并分别处理（产品代码错则修产品代码；确属测试写错须对照原任务书核实后再改并说明依据）。",
        f"3. 拿不准的地方不要硬改，写进任务目录的 `NOTES_FIX_{round_idx}.md` 说明疑问、选项和原因。",
        "4. 不运行任何命令（只使用读写文件工具修改代码和文档，交回后由调度工具重新验收）。",
        "5. 只读写当前任务目录内的文件，不要碰目录以外的文件。",
    ]
    body = "\n".join(lines) + "\n"
    if task["fix_note"]:
        body += "\n## 本任务补充红线\n\n" + task["fix_note"] + "\n"
    return body


def _extract_dispatch_tail(
    out_text: str,
    archive_path: Optional[Path],
    hit_402: bool,
    err_msg: Optional[str],
) -> List[str]:
    cleaned_out = _TEAM_EMPTY_HINT_RE.sub("", out_text).strip()
    tail_source = out_text
    if archive_path is not None and (archive_path / "log.txt").is_file():
        try:
            arch_log = (archive_path / "log.txt").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            arch_log = ""
        if arch_log.strip() and (
            not cleaned_out or len(cleaned_out.splitlines()) <= 1 or hit_402
        ):
            tail_source = arch_log
    tail = _tail_lines(tail_source, MAX_TAIL_LINES)
    if not tail and err_msg:
        tail = [err_msg]
    return tail


def _dispatch_team_with_retry(
    *,
    cmd: List[str],
    team_path: Path,
    role: str,
    tag: str,
    timeout_sec: int,
    retry: int,
    log_path: Path,
    stop_402_event: threading.Event,
    phase: str = "main",
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    t0 = time.monotonic()
    outer_timeout = _outer_timeout_for_task(timeout_sec)
    max_attempts = 1 + int(retry)
    attempt_logs: List[str] = []

    final_status = "error"
    final_exit: Optional[int] = None
    final_meta: Optional[Dict[str, Any]] = None
    final_archive: Optional[Path] = None
    final_out = ""
    final_err: Optional[str] = None
    hit_402 = False
    attempts_done = 0
    tokens_sum: Optional[int] = None

    for attempt in range(1, max_attempts + 1):
        if attempt > 1 and stop_402_event.is_set():
            break
        attempts_done = attempt
        if on_progress is not None:
            prog_updates: Dict[str, Any] = {
                "phase": phase,
                "current_attempt": attempt,
            }
            if phase in ("plan", "main"):
                prog_updates["attempts"] = attempt
            on_progress(**prog_updates)
        attempt_start_wall = time.time()
        exit_code: Optional[int] = None
        out_text = ""
        timed_out = False
        os_err = ""

        try:
            r = subprocess.run(
                cmd,
                env=_child_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=outer_timeout,
                shell=False,
            )
            exit_code = r.returncode
            out_text = _to_text(r.stdout)
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            out_text = _to_text(exc.stdout)
            if out_text and not out_text.endswith("\n"):
                out_text += "\n"
            out_text += f"[wave timeout after {outer_timeout}s]\n"
        except OSError as exc:
            os_err = str(exc)
            out_text = f"[wave oserror] {exc}\n"

        if max_attempts > 1:
            attempt_logs.append(f"===== Attempt {attempt}/{max_attempts} =====\n{out_text}")
        else:
            attempt_logs.append(out_text)

        archive_dir = _find_archive_dir(
            out_text, team_path, role, tag, attempt_start_wall
        )
        meta = _read_meta(archive_dir)
        if not os_err and (timed_out or (meta or {}).get("status") == "timeout"
                           or _to_int_nonbool((meta or {}).get("exit")) is not None):
            _record_hook_dispatch()
        tokens_sum = _add_tokens(tokens_sum, _extract_tokens(meta))

        if timed_out:
            att_status = "timeout"
            att_err = f"派活超时 ({outer_timeout}s)"
        elif os_err:
            att_status = "error"
            att_err = f"启动失败: {os_err}"
        elif exit_code != 0:
            att_status = "error"
            att_err = f"team.py 退出码 {exit_code}"
        elif meta is not None:
            raw_m_status = meta.get("status")
            m_status_norm = (
                raw_m_status.strip().lower() if isinstance(raw_m_status, str) else ""
            )
            m_empty = bool(meta.get("empty"))
            if m_status_norm == "timeout":
                att_status = "timeout"
                att_err = f"meta.status={raw_m_status}"
            elif m_status_norm not in _META_OK_STATUSES:
                att_status = "error"
                att_err = f"meta.status={raw_m_status}"
            elif m_empty:
                att_status = "error"
                att_err = "meta.empty=true"
            else:
                att_status = "ok"
                att_err = None
        else:
            att_status = "ok"
            att_err = None

        is_402 = False
        if (not os_err and not timed_out and meta and archive_dir and att_status in ("ok", "error")
                and _billing_from_archive(archive_dir, meta)):
            att_status = "error"
            is_402 = True
        if att_status == "error" and not os_err:
            details = meta or {}
            meta_status = str(details.get("status") or "").strip().lower()
            output_lines = [
                line.strip() for line in out_text.splitlines()
                if line.strip() and not _ARCHIVE_RE.search(line.strip())
            ]
            is_402 = is_402 or exit_code == 402 or (
                meta_status in ("error", "failed", "failure")
                and _to_int_nonbool(details.get("exit")) == 402
            ) or (
                meta_status in ("error", "failed", "failure")
                and (details.get("http_status") == 402
                     or _detect_billing_402(str(details.get("error") or "")))
            )
            if not is_402 and exit_code == 1 and len(output_lines) == 1:
                is_402 = _detect_billing_402(output_lines[0])
            if (not is_402 and exit_code in (0, 1) and details.get("empty") is True
                    and len(output_lines) == 1 and _TEAM_EMPTY_HINT_RE.fullmatch(output_lines[0])
                    and archive_dir is not None):
                try:
                    with (archive_dir / "log.txt").open(encoding="utf-8", errors="replace") as stream:
                        diagnostic = stream.read(4097).strip().splitlines()
                    is_402 = (len(diagnostic) == 2 and diagnostic[0] == "request failed"
                              and _detect_billing_402(diagnostic[1]))
                except OSError:
                    pass
            if is_402:
                hit_402 = True
                stop_402_event.set()
                att_err = "检测到 402 欠费"
                if on_progress is not None:
                    on_progress(hit_402=True)

        final_status = att_status
        final_exit = exit_code
        final_meta = meta
        final_archive = archive_dir
        final_out = out_text
        final_err = att_err

        if att_status == "ok" or is_402:
            break

    log_path.write_text("\n".join(attempt_logs), encoding="utf-8", errors="replace")

    meta_sec = None
    if isinstance(final_meta, dict):
        ms = final_meta.get("seconds")
        if isinstance(ms, (int, float)) and not isinstance(ms, bool):
            meta_sec = round(float(ms), 2)

    return {
        "status": final_status,
        "attempts": attempts_done,
        "seconds": round(time.monotonic() - t0, 2),
        "meta_seconds": meta_sec,
        "exit_code": final_exit,
        "empty": bool(final_meta.get("empty")) if isinstance(final_meta, dict) else None,
        "tokens": tokens_sum,
        "archive_path": final_archive,
        "archive_dir": str(final_archive) if final_archive else None,
        "archive_name": final_archive.name if final_archive else None,
        "hit_402": hit_402,
        "error": final_err,
        "out_text": final_out,
    }


def _execute_task(
    task: Dict[str, Any],
    team_path: Path,
    run_dir: Path,
    stop_402_event: threading.Event,
    on_progress: Optional[Any] = None,
) -> Dict[str, Any]:
    task_t0 = time.monotonic()
    task_dir = Path(task["dir"])
    total_tokens: Optional[int] = None
    hit_402 = False
    plan_result: Optional[Dict[str, Any]] = None
    fix_history: List[Dict[str, Any]] = []
    fix_rounds_used = 0
    effective_task_file = task["file"]

    def emit(**updates: Any) -> None:
        if on_progress is not None:
            on_progress(**updates)

    # Step 0 (optional): goal mode -> write TASK_AUTO.md first
    if task["goal"] is not None:
        auto_task_path = Path(task["auto_task_file"])
        task_dir.mkdir(parents=True, exist_ok=True)
        plan_prompt_name = f"{task['id']}.plan.md"
        plan_prompt_path = run_dir / plan_prompt_name
        plan_prompt_path.write_text(
            _build_plan_prompt(task, str(auto_task_path)), encoding="utf-8"
        )
        plan_tag = f"{task['tag']}_plan"
        plan_log_name = f"{task['id']}.plan.log"
        plan_cmd = build_team_cmd(
            team_path,
            task,
            file_override=str(plan_prompt_path),
            write_override=True,
            tag_override=plan_tag,
        )
        plan_disp = _dispatch_team_with_retry(
            cmd=plan_cmd,
            team_path=team_path,
            role=task["role"],
            tag=plan_tag,
            timeout_sec=task["timeout"],
            retry=task["retry"],
            log_path=run_dir / plan_log_name,
            stop_402_event=stop_402_event,
            phase="plan",
            on_progress=on_progress,
        )
        total_tokens = _add_tokens(total_tokens, plan_disp["tokens"])
        hit_402 = hit_402 or plan_disp["hit_402"]
        plan_result = {
            "status": plan_disp["status"],
            "attempts": plan_disp["attempts"],
            "seconds": plan_disp["seconds"],
            "tokens": plan_disp["tokens"],
            "archive_dir": plan_disp["archive_dir"],
            "archive_name": plan_disp["archive_name"],
            "prompt_file": plan_prompt_name,
            "log_file": plan_log_name,
            "auto_task_file": str(auto_task_path),
            "error": plan_disp["error"],
        }

        if plan_disp["status"] != "ok":
            err_msg = f"写任务书失败: {plan_disp['error']}"
            tail = _extract_dispatch_tail(
                plan_disp["out_text"],
                plan_disp["archive_path"],
                plan_disp["hit_402"],
                err_msg,
            )
            return {
                "status": plan_disp["status"],
                "phase": "done",
                "attempts": plan_disp["attempts"],
                "current_attempt": plan_disp["attempts"],
                "finished_at": _now_iso(),
                "seconds": round(time.monotonic() - task_t0, 2),
                "meta_seconds": plan_disp["meta_seconds"],
                "exit_code": plan_disp["exit_code"],
                "empty": plan_disp["empty"],
                "tokens": total_tokens,
                "archive_dir": plan_disp["archive_dir"],
                "archive_name": plan_disp["archive_name"],
                "hit_402": hit_402,
                "error": err_msg,
                "log_file": plan_log_name,
                "accept_results": [],
                "plan_result": plan_result,
                "fix_rounds_used": 0,
                "fix_history": [],
                "_summary_tail": tail,
            }

        auto_ok = False
        if auto_task_path.is_file():
            try:
                auto_ok = bool(
                    auto_task_path.read_text(encoding="utf-8", errors="replace").strip()
                )
            except OSError:
                auto_ok = False
        if not auto_ok:
            err_msg = f"写任务书步骤未生成非空的 {auto_task_path.name}"
            plan_result["status"] = "error"
            plan_result["error"] = err_msg
            return {
                "status": "error",
                "phase": "done",
                "attempts": plan_disp["attempts"],
                "current_attempt": plan_disp["attempts"],
                "finished_at": _now_iso(),
                "seconds": round(time.monotonic() - task_t0, 2),
                "meta_seconds": plan_disp["meta_seconds"],
                "exit_code": plan_disp["exit_code"],
                "empty": plan_disp["empty"],
                "tokens": total_tokens,
                "archive_dir": plan_disp["archive_dir"],
                "archive_name": plan_disp["archive_name"],
                "hit_402": hit_402,
                "error": err_msg,
                "log_file": plan_log_name,
                "accept_results": [],
                "plan_result": plan_result,
                "fix_rounds_used": 0,
                "fix_history": [],
                "_summary_tail": [err_msg],
            }

        if stop_402_event.is_set():
            err_msg = "402 欠费停止(写任务书后中止)"
            return {
                "status": "error",
                "phase": "done",
                "attempts": plan_disp["attempts"],
                "current_attempt": plan_disp["attempts"],
                "finished_at": _now_iso(),
                "seconds": round(time.monotonic() - task_t0, 2),
                "meta_seconds": plan_disp["meta_seconds"],
                "exit_code": plan_disp["exit_code"],
                "empty": plan_disp["empty"],
                "tokens": total_tokens,
                "archive_dir": plan_disp["archive_dir"],
                "archive_name": plan_disp["archive_name"],
                "hit_402": hit_402,
                "error": err_msg,
                "log_file": plan_log_name,
                "accept_results": [],
                "plan_result": plan_result,
                "fix_rounds_used": 0,
                "fix_history": [],
                "_summary_tail": [err_msg],
            }

        effective_task_file = str(auto_task_path)

    # Step 1: formal task dispatch
    main_cmd = build_team_cmd(team_path, task, file_override=effective_task_file)
    log_name = f"{task['id']}.log"
    main_disp = _dispatch_team_with_retry(
        cmd=main_cmd,
        team_path=team_path,
        role=task["role"],
        tag=task["tag"],
        timeout_sec=task["timeout"],
        retry=task["retry"],
        log_path=run_dir / log_name,
        stop_402_event=stop_402_event,
        phase="main",
        on_progress=on_progress,
    )
    total_tokens = _add_tokens(total_tokens, main_disp["tokens"])
    hit_402 = hit_402 or main_disp["hit_402"]

    final_status = main_disp["status"]
    final_exit = main_disp["exit_code"]
    final_meta_sec = main_disp["meta_seconds"]
    final_empty = main_disp["empty"]
    final_archive = main_disp["archive_path"]
    last_dispatch_archive = main_disp["archive_path"]
    final_out = main_disp["out_text"]
    final_err = main_disp["error"]
    attempts_done = main_disp["attempts"]

    # Step 2: accept + optional auto-fix loop
    accept_results: List[Dict[str, Any]] = []
    if final_status == "ok" and task["accept"]:
        emit(phase="accept", attempts=attempts_done, current_attempt=attempts_done)
        acc_ok, accept_results, failed_raw_out = _run_accept_commands(task, run_dir)
        if not acc_ok:
            final_status = "accept_fail"
            failed_acc = accept_results[-1]
            final_err = (
                f"accept{failed_acc['index']} {failed_acc['status']} "
                f"(exit={failed_acc['exit_code']})"
            )
            prev_sig = _accept_failure_signature(failed_acc)
            last_failed_acc = failed_acc
            last_failed_raw_out = failed_raw_out
            max_fix = int(task["fix_rounds"])

            if max_fix > 0:
                for r in range(1, max_fix + 1):
                    if stop_402_event.is_set():
                        final_err = f"{final_err} (402 欠费停止返工)"
                        break

                    fix_rounds_used = r
                    fix_phase = f"fix{r}"
                    emit(phase=fix_phase, fix_rounds_used=r, current_attempt=1)
                    task_dir.mkdir(parents=True, exist_ok=True)
                    accept_fail_path = _write_accept_fail_file(
                        task_dir,
                        r,
                        last_failed_acc,
                        last_failed_raw_out,
                        task["fix_tail_lines"],
                    )
                    bak_dir, bak_files = _backup_files(
                        task_dir, task["backup_globs"], r
                    )

                    fix_prompt_name = f"{task['id']}.fix{r}.md"
                    fix_prompt_path = run_dir / fix_prompt_name
                    fix_prompt_text = _build_fix_prompt(
                        task,
                        str(effective_task_file),
                        str(accept_fail_path),
                        last_failed_acc,
                        r,
                    )
                    fix_prompt_path.write_text(fix_prompt_text, encoding="utf-8")

                    fix_tag = f"{task['tag']}_fix{r}"
                    fix_log_name = f"{task['id']}.fix{r}.log"
                    fix_cmd = build_team_cmd(
                        team_path,
                        task,
                        file_override=str(fix_prompt_path),
                        tag_override=fix_tag,
                    )
                    fix_disp = _dispatch_team_with_retry(
                        cmd=fix_cmd,
                        team_path=team_path,
                        role=task["role"],
                        tag=fix_tag,
                        timeout_sec=task["timeout"],
                        retry=task["retry"],
                        log_path=run_dir / fix_log_name,
                        stop_402_event=stop_402_event,
                        phase=fix_phase,
                        on_progress=(
                            (lambda _r=r, **kw: emit(fix_rounds_used=_r, **kw))
                            if on_progress is not None
                            else None
                        ),
                    )
                    total_tokens = _add_tokens(total_tokens, fix_disp["tokens"])
                    hit_402 = hit_402 or fix_disp["hit_402"]
                    final_exit = fix_disp["exit_code"]
                    final_empty = fix_disp["empty"]
                    final_meta_sec = fix_disp["meta_seconds"]
                    last_dispatch_archive = fix_disp["archive_path"]
                    if fix_disp["archive_path"] is not None:
                        final_archive = fix_disp["archive_path"]
                    final_out = fix_disp["out_text"]

                    round_rec: Dict[str, Any] = {
                        "round": r,
                        "accept_fail_file": str(accept_fail_path),
                        "backup_dir": bak_dir,
                        "backup_files": bak_files,
                        "fix_task_file": fix_prompt_name,
                        "log_file": fix_log_name,
                        "attempts": fix_disp["attempts"],
                        "seconds": fix_disp["seconds"],
                        "tokens": fix_disp["tokens"],
                        "archive_dir": fix_disp["archive_dir"],
                        "archive_name": fix_disp["archive_name"],
                        "status": fix_disp["status"],
                        "stuck": False,
                        "error": fix_disp["error"],
                        "accept_results": [],
                    }

                    if fix_disp["status"] != "ok":
                        fix_history.append(round_rec)
                        final_status = fix_disp["status"]
                        final_err = f"fix{r}: {fix_disp['error']}"
                        break

                    emit(
                        phase="accept",
                        fix_rounds_used=r,
                        current_attempt=fix_disp["attempts"],
                    )
                    r_acc_ok, r_accept_results, r_failed_raw_out = _run_accept_commands(
                        task, run_dir, log_prefix=f"fix{r}"
                    )
                    round_rec["accept_results"] = r_accept_results
                    accept_results = r_accept_results

                    if r_acc_ok:
                        round_rec["status"] = "ok"
                        round_rec["error"] = None
                        fix_history.append(round_rec)
                        final_status = "ok"
                        final_err = None
                        break

                    r_failed_acc = r_accept_results[-1]
                    curr_sig = _accept_failure_signature(r_failed_acc)
                    is_stuck = curr_sig == prev_sig
                    round_rec["stuck"] = is_stuck
                    if is_stuck:
                        round_rec["status"] = "stuck"
                        round_rec["error"] = (
                            f"连续两轮验收失败摘要相同 "
                            f"(accept{r_failed_acc['index']} exit={r_failed_acc['exit_code']})"
                        )
                        fix_history.append(round_rec)
                        final_status = "stuck"
                        final_err = f"fix{r}: {round_rec['error']}"
                        break

                    round_rec["status"] = "accept_fail"
                    round_rec["error"] = (
                        f"accept{r_failed_acc['index']} {r_failed_acc['status']} "
                        f"(exit={r_failed_acc['exit_code']})"
                    )
                    fix_history.append(round_rec)
                    final_status = "accept_fail"
                    final_err = f"fix{r}: {round_rec['error']}"
                    prev_sig = curr_sig
                    last_failed_acc = r_failed_acc
                    last_failed_raw_out = r_failed_raw_out

    # Prepare failure tail (only used for accept_fail / stuck / error / timeout tasks)
    tail_for_summary: List[str] = []
    if final_status in ("accept_fail", "stuck") and accept_results:
        tail_for_summary = _tail_lines(
            "\n".join(accept_results[-1]["tail_15"]), MAX_TAIL_LINES
        )
    elif final_status in ("error", "timeout"):
        tail_for_summary = _extract_dispatch_tail(
            final_out, last_dispatch_archive, hit_402, final_err
        )

    elapsed_total = round(time.monotonic() - task_t0, 2)
    return {
        "status": final_status,
        "phase": "done",
        "attempts": attempts_done,
        "current_attempt": attempts_done,
        "finished_at": _now_iso(),
        "seconds": elapsed_total,
        "meta_seconds": final_meta_sec,
        "exit_code": final_exit,
        "empty": final_empty,
        "tokens": total_tokens,
        "archive_dir": str(final_archive) if final_archive else None,
        "archive_name": final_archive.name if final_archive else None,
        "hit_402": hit_402,
        "error": final_err,
        "log_file": log_name,
        "accept_results": accept_results,
        "plan_result": plan_result,
        "fix_rounds_used": fix_rounds_used,
        "fix_history": fix_history,
        "_summary_tail": tail_for_summary,
    }


def _create_run_dir(runs_root: Path, wave_name: str) -> Path:
    runs_root.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M%S")
    base = f"{ts}_{_sanitize_name(wave_name)}"
    cand = runs_root / base
    seq = 1
    while cand.exists():
        cand = runs_root / f"{base}_{seq}"
        seq += 1
    cand.mkdir(parents=True, exist_ok=True)
    return cand


def _task_lifecycle_info(
    st: Dict[str, Any], *, stopped_by_billing: bool = False
) -> Tuple[bool, bool, str]:
    """返回 (是否终态, 是否还会自动重试/返工, 可读标签)。"""
    status = st.get("status")
    if status in _TERMINAL_STATUSES:
        return True, False, "终态·不再重试/返工"
    if stopped_by_billing or bool(st.get("hit_402")):
        return False, False, "非终态·欠费已停(不再重试/返工)"
    retry_max = int(st.get("retry") or 0)
    if st.get("current_attempt") is not None:
        cur_att = int(st["current_attempt"])
    else:
        cur_att = int(st.get("attempts") or 0)
    fix_max = int(st.get("fix_rounds") or 0)
    fix_used = int(st.get("fix_rounds_used") or 0)
    if "has_accept" in st:
        has_accept = bool(st.get("has_accept"))
    else:
        has_accept = bool(st.get("accept"))
    phase = str(st.get("phase") or "")
    if phase == "accept":
        has_retry_left = False
    else:
        has_retry_left = retry_max > 0 and cur_att < (1 + retry_max)
    has_fix_left = has_accept and fix_max > 0 and fix_used < fix_max
    will_auto = has_retry_left or has_fix_left
    if will_auto:
        return False, True, "非终态·可自动重试/返工"
    return False, False, "非终态·进行中(无自动重试/返工)"


def _format_failure_reason(st: Dict[str, Any]) -> str:
    """提取失败或跳过任务的单行直接原因; ok 及进行中任务返回空串。"""
    status = st.get("status")
    if status == "ok" or status in _ACTIVE_STATUSES:
        return ""
    err = " ".join(str(st.get("error") or "").split())
    if status == "skipped":
        return _truncate(err or "已跳过", MAX_REASON_LEN)
    if status in ("accept_fail", "stuck"):
        acc_res = st.get("accept_results") or []
        last_acc = (
            " ".join(str(acc_res[-1].get("last_line") or "").split())
            if acc_res
            else ""
        )
        if err and last_acc and last_acc not in err:
            raw = f"{err} | {last_acc}"
        else:
            raw = err or last_acc or str(status)
        return _truncate(raw, MAX_REASON_LEN)
    if status == "timeout":
        return "超时"
    for line in reversed(st.get("_summary_tail") or []):
        text = str(line).strip()
        if re.fullmatch(r"(?:ERROR\s*:\s*\S.*|FATAL_[A-Z0-9_]+)", text, re.I):
            return _truncate("帮手返回 " + " ".join(text.split()), MAX_REASON_LEN)
    return _truncate(err or "帮手调用失败（详情见运行日志）", MAX_REASON_LEN)


def _format_task_row(
    st: Dict[str, Any],
    *,
    inline_reason: str = "",
    stopped_by_billing: bool = False,
) -> str:
    tid = st["id"]
    role = st["role"]
    status = st["status"]
    _, _, lifecycle_s = _task_lifecycle_info(
        st, stopped_by_billing=stopped_by_billing
    )
    fix_used = st.get("fix_rounds_used", 0)
    fix_max = st.get("fix_rounds", 0)
    fix_s = f"fix={fix_used}/{fix_max}" if fix_max else f"fix={fix_used}"
    sec = st.get("seconds")
    sec_s = f"{sec:.1f}s" if isinstance(sec, (int, float)) else "-"
    tok = st.get("tokens")
    tok_s = f"{tok:,}" if isinstance(tok, int) else "-"

    acc_res = st.get("accept_results") or []
    if acc_res:
        acc_s = _truncate(acc_res[-1].get("last_line") or "-", MAX_ACCEPT_LINE_LEN)
    else:
        acc_s = "-"

    arch_s = st.get("archive_name") or "-"
    row = (
        f"- {tid} | {role} | {status} | {lifecycle_s} | {fix_s} | {sec_s} | "
        f"{tok_s} | {acc_s} | {arch_s}"
    )
    if inline_reason:
        row += f" | 原因: {inline_reason}"
    return row


def format_summary(state: Dict[str, Any]) -> str:
    """生成不超过 60 行的汇总文本(用于 summary.md 和最终 stdout)。"""
    tasks = state["tasks"]
    counts = state["counts"]
    n_ok = counts.get("ok", 0)
    n_acc_fail = counts.get("accept_fail", 0)
    n_stuck = counts.get("stuck", 0)
    n_fail = counts.get("error", 0) + counts.get("timeout", 0)
    n_skip = counts.get("skipped", 0)
    n_run = counts.get("running", 0)
    n_pend = counts.get("pending", 0)
    elapsed = state.get("elapsed_seconds", 0.0)
    has_any_tok = any(isinstance(t.get("tokens"), int) for t in tasks)
    tok_s = f"{state.get('total_tokens', 0):,}" if has_any_tok else "-"

    stopped_by_billing = bool(state.get("stopped_by_402"))
    prefix = "【欠费,已停】 " if stopped_by_billing else ""
    active_part = f" 进行中={n_run} 排队={n_pend}" if (n_run or n_pend) else ""
    overview = (
        f"{prefix}wave={state['name']} "
        f"成功={n_ok} 验收不过={n_acc_fail} 卡住={n_stuck} 失败={n_fail} 跳过={n_skip}"
        f"{active_part} 总耗时={elapsed:.1f}s 总token={tok_s}"
    )

    lines: List[str] = [overview]

    # Case A: 1 + len(tasks) > MAX_SUMMARY_LINES -> prioritize failed -> skipped -> active -> ok, cap at 60
    if 1 + len(tasks) > MAX_SUMMARY_LINES:
        failed_first = [
            t for t in tasks if t["status"] in _FAILED_SUMMARY_STATUSES
        ]
        skipped_next = [t for t in tasks if t["status"] == "skipped"]
        active_next = [t for t in tasks if t["status"] in _ACTIVE_STATUSES]
        ok_last = [
            t
            for t in tasks
            if t["status"] not in _FAILED_SUMMARY_STATUSES
            and t["status"] != "skipped"
            and t["status"] not in _ACTIVE_STATUSES
        ]
        ordered = failed_first + skipped_next + active_next + ok_last
        show_n = MAX_SUMMARY_LINES - 2  # 1 overview + 1 omitted note
        for t in ordered[:show_n]:
            reason = _format_failure_reason(t)
            lines.append(
                _format_task_row(
                    t,
                    inline_reason=reason,
                    stopped_by_billing=stopped_by_billing,
                )
            )
        omitted = len(ordered) - show_n
        lines.append(f"... 省略 {omitted} 条任务(完整记录见 state.json)")
        return "\n".join(lines[:MAX_SUMMARY_LINES])

    # Case B: all task rows fit; allocate dedicated 1-line reason where budget allows, else inline
    reasons = {t["id"]: _format_failure_reason(t) for t in tasks}
    fail_reason_cnt = sum(
        1 for t in tasks if t["status"] in _FAILED_SUMMARY_STATUSES and reasons[t["id"]]
    )
    skip_reason_cnt = sum(
        1 for t in tasks if t["status"] == "skipped" and reasons[t["id"]]
    )
    extra_budget = MAX_SUMMARY_LINES - (1 + len(tasks))
    separate_fail = fail_reason_cnt <= extra_budget
    separate_skip = separate_fail and (fail_reason_cnt + skip_reason_cnt <= extra_budget)

    for t in tasks:
        st_name = t["status"]
        reason = reasons[t["id"]]
        if st_name in _FAILED_SUMMARY_STATUSES and reason and separate_fail:
            lines.append(_format_task_row(t, stopped_by_billing=stopped_by_billing))
            lines.append(f"  原因: {reason}")
        elif st_name == "skipped" and reason and separate_skip:
            lines.append(_format_task_row(t, stopped_by_billing=stopped_by_billing))
            lines.append(f"  原因: {reason}")
        else:
            lines.append(
                _format_task_row(
                    t,
                    inline_reason=reason,
                    stopped_by_billing=stopped_by_billing,
                )
            )

    # Append tails ONLY for failed / accept_fail / stuck tasks, strictly within remaining budget
    if len(lines) > MAX_SUMMARY_LINES:
        lines = lines[: MAX_SUMMARY_LINES - 1] + ["... (已截断至60行)"]
    return "\n".join(lines)


def _strip_internal_fields(state: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(state)
    clean_tasks = []
    for t in state["tasks"]:
        ct = {k: v for k, v in t.items() if not k.startswith("_")}
        clean_tasks.append(ct)
    out["tasks"] = clean_tasks
    return out


def _is_pid_alive(pid: int) -> bool:
    """仅用标准库检测进程是否存活。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        try:
            import ctypes

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.GetExitCodeProcess.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            k32.GetExitCodeProcess.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            handle = k32.OpenProcess(0x1000, 0, pid)
            if not handle:
                return ctypes.get_last_error() == 5
            try:
                exit_code = ctypes.c_uint32(0)
                if k32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == 259
                return True
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _get_pid_create_time(pid: int) -> Optional[float]:
    """仅用标准库获取进程创建时间(Unix 秒时间戳); 无权打开或进程不存在返回 None。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if os.name == "nt":
        try:
            import ctypes

            class _FILETIME(ctypes.Structure):
                _fields_ = [
                    ("dwLowDateTime", ctypes.c_uint32),
                    ("dwHighDateTime", ctypes.c_uint32),
                ]

            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            k32.OpenProcess.restype = ctypes.c_void_p
            k32.GetProcessTimes.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
                ctypes.POINTER(_FILETIME),
            ]
            k32.GetProcessTimes.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int

            handle = k32.OpenProcess(0x1000, 0, pid)
            if not handle:
                return None
            try:
                ct, et, kt, ut = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
                if not k32.GetProcessTimes(
                    handle,
                    ctypes.byref(ct),
                    ctypes.byref(et),
                    ctypes.byref(kt),
                    ctypes.byref(ut),
                ):
                    return None
                ft_100ns = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
                if ft_100ns <= 0:
                    return None
                return round(ft_100ns / 10_000_000.0 - 11644473600.0, 3)
            finally:
                k32.CloseHandle(handle)
        except Exception:
            return None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        rparen = stat_text.rfind(")")
        if rparen < 0:
            return None
        fields = stat_text[rparen + 2 :].split()
        if len(fields) < 20:
            return None
        start_ticks = int(fields[19])
        clk = os.sysconf("SC_CLK_TCK")
        btime = None
        for ln in Path("/proc/stat").read_text(encoding="utf-8", errors="replace").splitlines():
            if ln.startswith("btime "):
                btime = float(ln.split()[1])
                break
        if btime is None or clk <= 0:
            return None
        return round(btime + start_ticks / float(clk), 3)
    except Exception:
        return None


def _parse_iso_ts(val: Any) -> Optional[float]:
    if not isinstance(val, str) or not val.strip():
        return None
    try:
        return time.mktime(time.strptime(val.strip()[:19], "%Y-%m-%dT%H:%M:%S"))
    except Exception:
        return None


def _scan_active_waves(
    runs_root: Path,
    *,
    pid_alive_fn: Optional[Any] = None,
    pid_create_time_fn: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    """扫描 runs_root 下一级子目录的 state.json,找出当前在跑波次及其待写/在写目录。"""
    alive_fn = pid_alive_fn if pid_alive_fn is not None else _is_pid_alive
    check_ct = (pid_alive_fn is None) or (pid_create_time_fn is not None)
    ct_fn = (
        pid_create_time_fn
        if pid_create_time_fn is not None
        else _get_pid_create_time
    )
    if not runs_root.is_dir():
        return []
    try:
        entries = sorted(runs_root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    now_wall = time.time()
    active: List[Dict[str, Any]] = []
    for entry in entries:
        if not entry.is_dir() or entry.name.startswith("_selftest_"):
            continue
        sf = entry / "state.json"
        if not sf.is_file():
            continue
        try:
            st_stat = sf.stat()
        except OSError:
            continue
        if st_stat.st_size > MAX_STATE_JSON_BYTES:
            continue
        try:
            data = json.loads(sf.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if data.get("finished_at") is not None:
            continue

        raw_pid = data.get("pid")
        raw_tasks = data.get("tasks")
        if not isinstance(raw_tasks, list):
            raw_tasks = []

        pid_val: Optional[int] = None
        pid_time_unknown = False
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool):
            pid_val = raw_pid
            try:
                if not alive_fn(pid_val):
                    continue
            except Exception:
                continue
            if check_ct:
                raw_saved_ct = data.get("pid_create_time")
                saved_ct = (
                    float(raw_saved_ct)
                    if isinstance(raw_saved_ct, (int, float))
                    and not isinstance(raw_saved_ct, bool)
                    else None
                )
                try:
                    cur_ct = ct_fn(pid_val)
                except Exception:
                    cur_ct = None
                pid_time_unknown = cur_ct is None
                if saved_ct is not None:
                    if cur_ct is not None and abs(cur_ct - saved_ct) > 2.0:
                        continue
                else:
                    started_ts = _parse_iso_ts(data.get("started_at"))
                    if cur_ct is not None and started_ts is not None and cur_ct > started_ts + 5.0:
                        continue
                    pid_time_unknown = True
        else:
            if now_wall - st_stat.st_mtime > LEGACY_ACTIVE_WAVE_TTL_SEC:
                continue
            has_active_task = any(
                isinstance(t, dict) and t.get("status") in _ACTIVE_STATUSES
                for t in raw_tasks
            )
            if not has_active_task:
                continue

        state_cwd = data.get("cwd")
        rel_base: Optional[str] = None
        if isinstance(state_cwd, str) and Path(state_cwd.strip()).is_absolute():
            rel_base = state_cwd.strip()

        write_dirs: Dict[Optional[str], List[str]] = {}
        dir_labels: Dict[Optional[str], str] = {}
        for t in raw_tasks:
            if not isinstance(t, dict):
                continue
            if t.get("status") not in _ACTIVE_STATUSES:
                continue
            if not (t.get("write") or t.get("goal") is not None):
                continue
            raw_nd = t.get("norm_dir")
            tdir = t.get("dir")
            if isinstance(raw_nd, str) and Path(raw_nd.strip()).is_absolute():
                nd = _norm_dir(raw_nd.strip())
                label = tdir.strip() if isinstance(tdir, str) and tdir.strip() else raw_nd.strip()
            else:
                tdir_s = tdir.strip() if isinstance(tdir, str) else ""
                if tdir_s and Path(tdir_s).is_absolute():
                    nd = _norm_dir(tdir_s)
                    label = tdir_s
                elif tdir_s and rel_base is not None and not Path(tdir_s).anchor:
                    nd = _norm_dir(os.path.join(rel_base, tdir_s))
                    label = tdir_s
                else:
                    nd = None
                    label = "写目录无法确定（旧状态缺少可信启动目录）"
            tid = str(t.get("id") or "?")
            write_dirs.setdefault(nd, []).append(tid)
            dir_labels.setdefault(nd, label)

        active.append(
            {
                "name": str(data.get("name") or entry.name),
                "run_dir_name": entry.name,
                "run_dir": str(entry),
                "pid": pid_val,
                "pid_time_unknown": pid_time_unknown,
                "write_dirs": write_dirs,
                "dir_labels": dir_labels,
            }
        )
    return active


def _check_dir_conflicts(
    wave: Optional[Dict[str, Any]], active_waves: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    if wave is None:
        return []
    cur_writes: Dict[str, List[str]] = {}
    cur_labels: Dict[str, str] = {}
    for t in wave["tasks"]:
        if t["_writes_dir"]:
            cur_writes.setdefault(t["_norm_dir"], []).append(t["id"])
            cur_labels.setdefault(t["_norm_dir"], t["dir"])
    if not cur_writes:
        return []

    conflicts: List[Dict[str, Any]] = []
    for aw in active_waves:
        for nd, my_tids in cur_writes.items():
            for other_nd, other_tids in aw["write_dirs"].items():
                if other_nd is None or _dirs_overlap(nd, other_nd):
                    conflicts.append(
                        {
                            "dir": cur_labels[nd],
                            "norm_dir": nd,
                            "other_dir": aw["dir_labels"].get(other_nd, other_nd),
                            "other_norm_dir": other_nd,
                            "tasks": list(my_tids),
                            "other_wave": aw["name"],
                            "other_run_dir": aw["run_dir_name"],
                            "other_pid": aw["pid"],
                            "pid_time_unknown": aw["pid_time_unknown"],
                            "other_tasks": list(other_tids),
                        }
                    )
    return conflicts


def _is_agy_role(role: str) -> bool:
    r = (role or "").strip().lower()
    return (
        r == "agy"
        or r.startswith("agy_")
        or r.startswith("agy-")
        or r.startswith("antigravity")
    )


def _find_agy_executable(
    *,
    which_fn: Optional[Any] = None,
    env: Optional[Dict[str, str]] = None,
    is_file_fn: Optional[Any] = None,
) -> Optional[Path]:
    """Use the same override as team.py, including when PATH also contains agy."""
    config = os.environ if env is None else env
    which = which_fn if which_fn is not None else shutil.which
    is_file = is_file_fn if is_file_fn is not None else Path.is_file
    configured = config.get("DISPATCH_AGY_BIN")
    if configured:
        path = Path(configured)
        return path if is_file(path) else None
    for name in ("agy", "agy.exe"):
        found = which(name)
        if found and is_file(Path(found)):
            return Path(found)
    return None


def _unknown_agy_quota(reason: str) -> Dict[str, Any]:
    return {
        "status": "unknown",
        "reason": reason,
        "group": None,
        "weekly_pct": None,
        "weekly_disabled": False,
        "weekly_reset": None,
        "five_hour_pct": None,
        "five_hour_disabled": False,
        "five_hour_reset": None,
        "groups": {},
    }


def parse_agy_usage(text: str) -> Dict[str, Any]:
    """解析 `agy.exe usage` 输出,以 Gemini Models 周额度与 5 小时额度作为反重力(agy)判断依据。"""
    groups: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for raw_line in (text or "").splitlines():
        line = _ANSI_ESCAPE_RE.sub("", raw_line).strip("\r\n")
        if not line.strip():
            continue
        if "\t" in line:
            parts = [p.strip() for p in line.split("\t")]
        else:
            parts = [p.strip() for p in re.split(r"\s{2,}", line.strip())]
        if len(parts) < 3:
            continue
        group_name, metric_name, raw_val = parts[0], parts[1], parts[2]
        reset_at = parts[3] if len(parts) >= 4 and parts[3] else None
        if not group_name or not metric_name or not raw_val:
            continue

        val_lower = raw_val.lower()
        if val_lower == "disabled":
            disabled = True
            pct: Optional[Any] = None
        else:
            m = _PCT_RE.match(raw_val)
            if not m:
                continue
            disabled = False
            fval = float(m.group(1))
            pct = int(fval) if fval.is_integer() else fval

        m_low = metric_name.lower()
        if "weekly" in m_low:
            mkey = "weekly"
        elif "five hour" in m_low or "5 hour" in m_low or "5h" in m_low:
            mkey = "five_hour"
        else:
            mkey = metric_name

        groups.setdefault(group_name, {})[mkey] = {
            "pct": pct,
            "disabled": disabled,
            "reset_at": reset_at,
            "raw": raw_val,
        }

    gemini_name: Optional[str] = None
    for gname in groups:
        if gname.strip().lower() == "gemini models":
            gemini_name = gname
            break
    if gemini_name is None:
        for gname in groups:
            if "gemini" in gname.strip().lower():
                gemini_name = gname
                break

    if gemini_name is None or "weekly" not in groups[gemini_name]:
        out = _unknown_agy_quota("未在 agy usage 输出中解析到 Gemini Models 周额度")
        out["groups"] = groups
        return out

    weekly = groups[gemini_name]["weekly"]
    five_hour = groups[gemini_name].get("five_hour")
    return {
        "status": "ok",
        "reason": None,
        "group": gemini_name,
        "weekly_pct": weekly["pct"],
        "weekly_disabled": bool(weekly["disabled"]),
        "weekly_reset": weekly["reset_at"],
        "five_hour_pct": five_hour["pct"] if five_hour else None,
        "five_hour_disabled": bool(five_hour["disabled"]) if five_hour else False,
        "five_hour_reset": five_hour["reset_at"] if five_hour else None,
        "groups": groups,
    }


def query_agy_quota(
    *, agy_bin: Optional[Path] = None, timeout: float = 15.0
) -> Dict[str, Any]:
    """调用 `agy.exe usage` 查询反重力额度;失败或无法解析时返回 status=unknown。"""
    exe = Path(agy_bin) if agy_bin is not None else _find_agy_executable()
    if exe is None or not exe.is_file():
        return _unknown_agy_quota("未找到 agy.exe(请检查 DISPATCH_AGY_BIN 或 PATH)")
    try:
        r = subprocess.run(
            [str(exe), "usage"],
            env=_child_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return _unknown_agy_quota(f"agy usage 查询超时 ({timeout}s)")
    except OSError as exc:
        return _unknown_agy_quota(f"调用 agy.exe 失败: {exc}")

    out_text = _to_text(r.stdout)
    if r.returncode != 0:
        hint = _truncate(_last_non_empty_line(out_text) or f"exit={r.returncode}", 80)
        return _unknown_agy_quota(f"agy usage 返回退出码 {r.returncode}: {hint}")

    parsed = parse_agy_usage(out_text)
    parsed["agy_bin"] = str(exe)
    return parsed


def _evaluate_preflight(
    wave: Optional[Dict[str, Any]],
    *,
    runs_root: Path,
    quota_checker: Optional[Any] = None,
    pid_alive_fn: Optional[Any] = None,
    pid_create_time_fn: Optional[Any] = None,
) -> Dict[str, Any]:
    active_waves = _scan_active_waves(
        runs_root,
        pid_alive_fn=pid_alive_fn,
        pid_create_time_fn=pid_create_time_fn,
    )
    dir_conflicts = _check_dir_conflicts(wave, active_waves)

    if quota_checker is not None:
        qfn = quota_checker
    elif _DEFAULT_QUOTA_CHECKER_OVERRIDE is not None:
        qfn = _DEFAULT_QUOTA_CHECKER_OVERRIDE
    else:
        qfn = query_agy_quota

    try:
        raw_quota = qfn()
        if not isinstance(raw_quota, dict):
            quota = _unknown_agy_quota("额度查询返回格式无效")
        else:
            quota = dict(raw_quota)
            quota.setdefault("status", "unknown")
            quota.setdefault("reason", None)
            quota.setdefault("weekly_pct", None)
            quota.setdefault("weekly_disabled", False)
            quota.setdefault("five_hour_pct", None)
            quota.setdefault("five_hour_disabled", False)
            quota.setdefault("groups", {})
    except Exception as exc:
        quota = _unknown_agy_quota(f"额度查询异常: {exc}")

    agy_tasks = (
        [t["id"] for t in wave["tasks"] if _is_agy_role(t["role"])]
        if wave is not None
        else []
    )
    rejected_tasks: Dict[str, str] = {}
    allowed_agy_tasks: List[str] = []
    agy_deny_kind: Optional[str] = None

    if quota.get("status") == "ok":
        w_dis = bool(quota.get("weekly_disabled"))
        w_pct = quota.get("weekly_pct")
        fh_dis = bool(quota.get("five_hour_disabled"))
        fh_pct = quota.get("five_hour_pct")

        weekly_bad = (
            w_dis
            or w_pct is None
            or isinstance(w_pct, bool)
            or not isinstance(w_pct, (int, float))
            or w_pct < AGY_MIN_WEEKLY_PCT
        )
        fh_is_num = (
            fh_pct is not None
            and not isinstance(fh_pct, bool)
            and isinstance(fh_pct, (int, float))
        )
        five_hour_bad = fh_dis or (fh_is_num and fh_pct <= 0)

        if weekly_bad or five_hour_bad:
            agy_mode = "deny"
            w_desc = "disabled" if w_dis else f"{w_pct}%"
            fh_desc = "disabled" if fh_dis else f"{fh_pct}%"
            if weekly_bad and five_hour_bad:
                agy_deny_kind = "both"
                reason = (
                    f"派前检查拒绝: 反重力周额度不足且 5 小时额度不足"
                    f"(Gemini 周剩余 {w_desc} < {AGY_MIN_WEEKLY_PCT}%, 5h={fh_desc})"
                )
            elif weekly_bad:
                agy_deny_kind = "weekly"
                reason = (
                    f"派前检查拒绝: 反重力周额度不足"
                    f"(Gemini 周剩余 {w_desc} < {AGY_MIN_WEEKLY_PCT}%)"
                )
            else:
                agy_deny_kind = "five_hour"
                reason = (
                    f"派前检查拒绝: 反重力 5 小时额度不足"
                    f"(Gemini 5h={fh_desc})"
                )
            for tid in agy_tasks:
                rejected_tasks[tid] = reason
        else:
            agy_mode = "allow"
            allowed_agy_tasks = list(agy_tasks)
    else:
        agy_mode = "limit_1"
        if agy_tasks and wave is not None:
            agy_set = set(agy_tasks)
            has_agy_dep: Dict[str, bool] = {}
            for task in _dependency_order(wave["tasks"]):
                has_agy_dep[task["id"]] = any(
                    dep in agy_set or has_agy_dep[dep] for dep in task["after"]
                )
            candidates = [tid for tid in agy_tasks if not has_agy_dep[tid]]
            chosen = candidates[0] if candidates else agy_tasks[0]
            allowed_agy_tasks = [chosen]
            q_reason = quota.get("reason") or "原因未知"
            for tid in agy_tasks:
                if tid != chosen:
                    rejected_tasks[tid] = (
                        f"派前检查限流: 反重力额度查不到({q_reason}),本波最多放行 1 条 agy 任务"
                    )

    return {
        "dir_conflict": bool(dir_conflicts),
        "conflicts": dir_conflicts,
        "active_waves": [
            {
                "name": aw["name"],
                "run_dir": aw["run_dir_name"],
                "pid": aw["pid"],
                "write_dirs": [aw["dir_labels"][nd] for nd in aw["write_dirs"]],
            }
            for aw in active_waves
        ],
        "quota": quota,
        "agy_min_weekly_pct": AGY_MIN_WEEKLY_PCT,
        "agy_mode": agy_mode,
        "agy_deny_kind": agy_deny_kind,
        "agy_tasks": agy_tasks,
        "allowed_agy_tasks": allowed_agy_tasks,
        "rejected_tasks": rejected_tasks,
    }


def format_preflight(
    preflight: Dict[str, Any],
    wave: Optional[Dict[str, Any]] = None,
    *,
    max_lines: int = MAX_CHECK_LINES,
) -> str:
    """格式化派前检查结果,严格不超过 max_lines(默认 15 行)。"""
    lines: List[str] = []
    agy_tasks = preflight.get("agy_tasks") or []
    active_waves = preflight.get("active_waves") or []
    conflicts = preflight.get("conflicts") or []
    quota = preflight.get("quota") or {}
    agy_mode = preflight.get("agy_mode", "limit_1")
    agy_deny_kind = preflight.get("agy_deny_kind")
    allowed_agy = preflight.get("allowed_agy_tasks") or []
    rejected = preflight.get("rejected_tasks") or {}

    if wave is not None:
        other_cnt = len(wave["tasks"]) - len(agy_tasks)
        lines.append(
            f"[派前检查] wave={wave['name']} tasks={len(wave['tasks'])} "
            f"(agy={len(agy_tasks)}, 其他={other_cnt})"
        )
    else:
        lines.append("[派前检查] 环境状态 (未指定 wave.json)")

    # (a) Cross-wave write directory conflict
    if conflicts:
        lines.append(f"检查(a) 目录写冲突: 拒绝开跑 (发现 {len(conflicts)} 处冲突)")
        max_conf_lines = max(1, max_lines - 6)
        for c in conflicts[:max_conf_lines]:
            pid_s = f"pid={c['other_pid']}" if c.get("other_pid") is not None else "pid=未知"
            other_dir = c.get("other_dir")
            other_nd = c.get("other_norm_dir")
            if other_dir and other_nd != c.get("norm_dir"):
                dir_desc = f"{c['dir']} <-> {other_dir}"
            else:
                dir_desc = c["dir"]
            lines.append(
                f"  - 冲突目录={dir_desc} | 在跑波次={c['other_wave']} "
                f"({c['other_run_dir']}, {pid_s}) | 本波={','.join(c['tasks'])} "
                f"vs 在跑={','.join(c['other_tasks'])}"
                + (" | 进程创建时间无法核实，按在跑处理" if c.get("pid_time_unknown") else "")
                + "；等待退出后重试；若确认波次和子任务均已停止，请由维护者归档该运行目录的 state.json"
            )
        if len(conflicts) > max_conf_lines:
            lines.append(f"  - ... 另有 {len(conflicts) - max_conf_lines} 处冲突省略")
    elif wave is not None:
        has_writes = any(t["_writes_dir"] for t in wave["tasks"])
        if has_writes:
            lines.append(f"检查(a) 目录写冲突: 通过 (无冲突; 当前在跑波次={len(active_waves)})")
        else:
            lines.append(
                f"检查(a) 目录写冲突: 通过 (本波全为只读任务; 当前在跑波次={len(active_waves)})"
            )
    else:
        lines.append(f"检查(a) 当前在跑波次: {len(active_waves)} 个")
        max_aw_lines = max(0, max_lines - 6)
        for aw in active_waves[:max_aw_lines]:
            pid_s = f"pid={aw['pid']}" if aw.get("pid") is not None else "pid=未知"
            wdirs = ", ".join(aw["write_dirs"]) if aw["write_dirs"] else "无写目录任务"
            lines.append(f"  - {aw['name']} ({aw['run_dir']}, {pid_s}): 写目录={_truncate(wdirs, 90)}")
        if len(active_waves) > max_aw_lines:
            lines.append(f"  - ... 另有 {len(active_waves) - max_aw_lines} 个在跑波次省略")

    # (b) Antigravity (agy) quota
    if quota.get("status") == "ok":
        w_s = "disabled" if quota.get("weekly_disabled") else f"{quota.get('weekly_pct')}%"
        if quota.get("five_hour_disabled"):
            fh_s = "disabled"
        elif quota.get("five_hour_pct") is not None:
            fh_s = f"{quota.get('five_hour_pct')}%"
        else:
            fh_s = "-"
        if agy_mode == "allow":
            lines.append(
                f"检查(b) 反重力额度: 充足 (Gemini 周={w_s}, 5h={fh_s}; "
                f"阈值周>={AGY_MIN_WEEKLY_PCT}%, 5h>0%) -> 放行全部 agy 任务"
            )
        elif agy_deny_kind == "five_hour":
            lines.append(
                f"检查(b) 反重力额度: 5 小时额度不足 (Gemini 周={w_s}, 5h={fh_s}; "
                "5h 需 >0%) -> 拒绝本波全部 agy 任务, 其他角色照常"
            )
        else:
            lines.append(
                f"检查(b) 反重力额度: 不足 (Gemini 周={w_s}, 5h={fh_s}; "
                f"阈值周>={AGY_MIN_WEEKLY_PCT}%, 5h>0%) -> 拒绝本波全部 agy 任务, 其他角色照常"
            )
    else:
        q_reason = _truncate(str(quota.get("reason") or "未知原因"), 80)
        lines.append(
            f"检查(b) 反重力额度: 查不到 ({q_reason}) -> 本波最多放行 1 条 agy 任务, 其他角色照常"
        )

    if wave is not None and rejected:
        allow_s = ",".join(allowed_agy) if allowed_agy else "无"
        rej_s = _truncate(",".join(rejected.keys()), 80)
        lines.append(
            f"  - agy 门控结果: 放行={allow_s} | 拒绝/限流({len(rejected)}条)={rej_s}"
        )

    # Verdict line
    if conflicts:
        lines.append("结论: 拒绝开跑 (存在跨波次目录写冲突)")
    elif rejected:
        lines.append(
            f"结论: 部分受限 ({len(rejected)} 条 agy 任务将被拒绝/限流, 其他任务照常)"
        )
    elif agy_mode == "deny":
        if agy_deny_kind == "five_hour":
            lines.append("结论: 反重力 5 小时额度不足 (派活时将拒绝 agy 任务, 其他角色照常)")
        else:
            lines.append("结论: 反重力周额度不足 (派活时将拒绝 agy 任务, 其他角色照常)")
    elif quota.get("status") != "ok":
        lines.append("结论: 反重力额度查不到 (派活时每波最多放行 1 条 agy 任务)")
    else:
        lines.append("结论: 通过")

    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [f"... (已截断至 {max_lines} 行)"]
    return "\n".join(lines)


def check_wave(
    wave_path: Optional[Path] = None,
    *,
    runs_root: Optional[Path] = None,
    quota_checker: Optional[Any] = None,
    pid_alive_fn: Optional[Any] = None,
    pid_create_time_fn: Optional[Any] = None,
) -> Tuple[int, str, Dict[str, Any]]:
    """只做派前检查(不建 wave_runs 目录,不派活),输出不超过 15 行。"""
    wave = load_and_validate_wave(wave_path) if wave_path is not None else None
    if runs_root is not None:
        root = runs_root
    elif _DEFAULT_RUNS_ROOT_OVERRIDE is not None:
        root = _DEFAULT_RUNS_ROOT_OVERRIDE
    else:
        root = WAVE_HOME / "wave_runs"
    preflight = _evaluate_preflight(
        wave,
        runs_root=root,
        quota_checker=quota_checker,
        pid_alive_fn=pid_alive_fn,
        pid_create_time_fn=pid_create_time_fn,
    )
    text = format_preflight(preflight, wave, max_lines=MAX_CHECK_LINES)
    ok = (
        (not preflight["dir_conflict"])
        and (not preflight["rejected_tasks"])
        and (preflight["agy_mode"] == "allow")
    )
    return (0 if ok else 1), text, preflight


def run_wave(
    wave_path: Path,
    team_path: Path,
    max_parallel_override: Optional[int] = None,
    dry_run: bool = False,
    runs_root: Optional[Path] = None,
    *,
    quota_checker: Optional[Any] = None,
    pid_alive_fn: Optional[Any] = None,
    pid_create_time_fn: Optional[Any] = None,
    on_preflight: Optional[Any] = None,
) -> Tuple[int, str, Optional[Path], Optional[Dict[str, Any]]]:
    """执行一整波任务。返回 (exit_code, output_text, run_dir, final_state)。"""
    wave = load_and_validate_wave(wave_path, max_parallel_override=max_parallel_override)

    if dry_run:
        return 0, format_dry_run(wave, team_path), None, None

    if not team_path.is_file():
        raise ValueError(f"team.py 不存在: {team_path}")

    if runs_root is not None:
        root = runs_root
    elif _DEFAULT_RUNS_ROOT_OVERRIDE is not None:
        root = _DEFAULT_RUNS_ROOT_OVERRIDE
    else:
        root = WAVE_HOME / "wave_runs"
    preflight = _evaluate_preflight(
        wave,
        runs_root=root,
        quota_checker=quota_checker,
        pid_alive_fn=pid_alive_fn,
        pid_create_time_fn=pid_create_time_fn,
    )
    preflight_text = format_preflight(preflight, wave, max_lines=MAX_CHECK_LINES)
    if preflight["dir_conflict"]:
        return 1, preflight_text, None, None

    if on_preflight is not None:
        on_preflight(preflight_text)

    run_dir = _create_run_dir(root, wave["name"])
    state_path = run_dir / "state.json"

    tasks = wave["tasks"]
    tasks_by_id = {t["id"]: t for t in tasks}
    task_order = [t["id"] for t in tasks]
    max_parallel = wave["max_parallel"]
    wave_cwd = os.getcwd()
    pid_create_time = _get_pid_create_time(os.getpid())

    task_states: Dict[str, Dict[str, Any]] = {}
    for t in tasks:
        task_states[t["id"]] = {
            "id": t["id"],
            "role": t["role"],
            "dir": t["dir"],
            "norm_dir": t["_norm_dir"],
            "file": t["file"],
            "goal": t["goal"],
            "auto_task_file": t["auto_task_file"],
            "write": t["write"],
            "type": t["type"],
            "tag": t["tag"],
            "timeout": t["timeout"],
            "after": list(t["after"]),
            "has_accept": bool(t["accept"]),
            "retry": t["retry"],
            "fix_rounds": t["fix_rounds"],
            "fix_rounds_used": 0,
            "fix_tail_lines": t["fix_tail_lines"],
            "backup_globs": list(t["backup_globs"]),
            "status": "pending",
            "phase": "pending",
            "attempts": 0,
            "current_attempt": 0,
            "started_at": None,
            "finished_at": None,
            "seconds": None,
            "meta_seconds": None,
            "exit_code": None,
            "empty": None,
            "tokens": None,
            "archive_dir": None,
            "archive_name": None,
            "hit_402": False,
            "error": None,
            "log_file": None,
            "accept_results": [],
            "plan_result": None,
            "fix_history": [],
            "_summary_tail": [],
        }

    for tid, reason in preflight["rejected_tasks"].items():
        if tid in task_states:
            task_states[tid]["status"] = "skipped"
            task_states[tid]["phase"] = "done"
            task_states[tid]["error"] = reason
            task_states[tid]["finished_at"] = _now_iso()

    wave_t0 = time.monotonic()
    started_at = _now_iso()
    stop_402_event = threading.Event()
    state_lock = threading.RLock()

    def build_state_snapshot(finished: bool = False) -> Dict[str, Any]:
        counts = {
            "pending": 0,
            "running": 0,
            "ok": 0,
            "accept_fail": 0,
            "stuck": 0,
            "error": 0,
            "timeout": 0,
            "skipped": 0,
        }
        total_tok = 0
        ordered_list = []
        stopped_by_billing = stop_402_event.is_set()
        for tid in task_order:
            st = task_states[tid]
            s = st["status"]
            if s in counts:
                counts[s] += 1
            if isinstance(st.get("tokens"), int):
                total_tok += st["tokens"]
            term, will_auto, _ = _task_lifecycle_info(
                st, stopped_by_billing=stopped_by_billing
            )
            st["terminal"] = term
            st["will_auto_retry_or_fix"] = will_auto
            ordered_list.append(st)
        return {
            "name": wave["name"],
            "pid": os.getpid(),
            "pid_create_time": pid_create_time,
            "cwd": wave_cwd,
            "wave_file": str(wave_path.resolve()),
            "team_py": str(team_path.resolve()),
            "run_dir": str(run_dir.resolve()),
            "max_parallel": max_parallel,
            "started_at": started_at,
            "finished_at": _now_iso() if finished else None,
            "elapsed_seconds": round(time.monotonic() - wave_t0, 2),
            "stopped_by_402": stopped_by_billing,
            "preflight": preflight,
            "counts": counts,
            "total_tokens": total_tok,
            "tasks": ordered_list,
        }

    def save_state(finished: bool = False) -> Dict[str, Any]:
        with state_lock:
            snap = build_state_snapshot(finished=finished)
            _atomic_write_json(state_path, _strip_internal_fields(snap))
            return snap

    def make_progress_cb(tid: str) -> Any:
        def _on_progress(**updates: Any) -> None:
            with state_lock:
                st = task_states.get(tid)
                if st is None or st["status"] in _TERMINAL_STATUSES:
                    return
                st.update(updates)
                if updates.get("hit_402"):
                    stop_402_event.set()
                save_state(finished=False)

        return _on_progress

    save_state(finished=False)

    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        running: Dict[Any, str] = {}
        active_write_dirs: Dict[str, str] = {}

        while True:
            changed = False
            with state_lock:
                # 1. 402 halt -> mark all pending tasks skipped
                if stop_402_event.is_set():
                    for tid in task_order:
                        if task_states[tid]["status"] == "pending":
                            task_states[tid]["status"] = "skipped"
                            task_states[tid]["phase"] = "done"
                            task_states[tid]["error"] = "402 欠费停止"
                            task_states[tid]["finished_at"] = _now_iso()
                            changed = True

                # 2. Propagate dependency failures to pending tasks
                progressed = True
                while progressed:
                    progressed = False
                    for tid in task_order:
                        if task_states[tid]["status"] != "pending":
                            continue
                        bad_deps = [
                            d
                            for d in tasks_by_id[tid]["after"]
                            if task_states[d]["status"] in _BAD_DEP_STATUSES
                        ]
                        if bad_deps:
                            task_states[tid]["status"] = "skipped"
                            task_states[tid]["phase"] = "done"
                            task_states[tid]["error"] = f"前置任务未通过: {','.join(bad_deps)}"
                            task_states[tid]["finished_at"] = _now_iso()
                            changed = True
                            progressed = True

                # 3. Launch eligible pending tasks
                if not stop_402_event.is_set():
                    for tid in task_order:
                        if len(running) >= max_parallel:
                            break
                        if task_states[tid]["status"] != "pending":
                            continue
                        t = tasks_by_id[tid]
                        if not all(task_states[d]["status"] == "ok" for d in t["after"]):
                            continue
                        if t["_writes_dir"] and any(
                            _dirs_overlap(t["_norm_dir"], active_nd)
                            for active_nd in active_write_dirs.values()
                        ):
                            continue

                        task_states[tid]["status"] = "running"
                        task_states[tid]["phase"] = (
                            "plan" if t["goal"] is not None else "main"
                        )
                        task_states[tid]["started_at"] = _now_iso()
                        if t["_writes_dir"]:
                            active_write_dirs[tid] = t["_norm_dir"]
                        fut = pool.submit(
                            _execute_task,
                            t,
                            team_path,
                            run_dir,
                            stop_402_event,
                            make_progress_cb(tid),
                        )
                        running[fut] = tid
                        changed = True

                if changed:
                    save_state(finished=False)

            if not running:
                break

            done, _ = wait(running.keys(), return_when=FIRST_COMPLETED)
            for fut in done:
                tid = running.pop(fut)
                t = tasks_by_id[tid]
                if t["_writes_dir"]:
                    active_write_dirs.pop(tid, None)
                try:
                    res = fut.result()
                except Exception as exc:
                    res = {
                        "status": "error",
                        "phase": "done",
                        "finished_at": _now_iso(),
                        "error": f"内部异常: {exc}",
                        "_summary_tail": [f"内部异常: {exc}"],
                    }
                with state_lock:
                    task_states[tid].update(res)
                    if res.get("hit_402"):
                        stop_402_event.set()
            save_state(finished=False)

    final_snap = save_state(finished=True)
    summary_text = format_summary(final_snap)
    (run_dir / "summary.md").write_text(summary_text + "\n", encoding="utf-8")

    all_ok = all(t["status"] == "ok" for t in final_snap["tasks"])
    exit_code = 0 if all_ok else 1
    _record_hook_dispatch(finished=True)
    return exit_code, summary_text, run_dir, final_snap


_FAKE_TEAM_SCRIPT = r'''#!/usr/bin/env python3
"""临时自测用 fake_team.py,行为由 -f 指定的 JSON 任务文件或任务目录下的 _fake_helper.json 控制。"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


def write_event(event_dir, payload):
    if not event_dir:
        return
    ed = Path(event_dir)
    ed.mkdir(parents=True, exist_ok=True)
    fname = f"{time.time_ns()}_{os.getpid()}_{payload['tag']}_{payload['event']}.json"
    (ed / fname).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def apply_write_files(work_dir, write_files):
    if not isinstance(write_files, dict):
        return
    for rel, content in write_files.items():
        p = work_dir / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(content), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd")
    ap.add_argument("role")
    ap.add_argument("--dir", required=True)
    ap.add_argument("-f", "--file", required=True)
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--type", default="other")
    ap.add_argument("--tag", default="")
    ap.add_argument("--timeout", type=int, default=1800)
    args = ap.parse_args()

    work_dir = Path(args.dir)
    task_path = Path(args.file)
    prompt_text = task_path.read_text(encoding="utf-8")

    cfg = None
    try:
        parsed = json.loads(prompt_text)
        if isinstance(parsed, dict):
            cfg = parsed
    except Exception:
        cfg = None

    helper_cfg_path = work_dir / "_fake_helper.json"
    helper_cfg = None
    if helper_cfg_path.is_file():
        helper_cfg = json.loads(helper_cfg_path.read_text(encoding="utf-8"))
        calls_path = work_dir / "_fake_calls.jsonl"
        rec = {
            "tag": args.tag,
            "role": args.role,
            "dir": args.dir,
            "file": args.file,
            "write": args.write,
            "type": args.type,
            "prompt_text": prompt_text,
        }
        with calls_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    if cfg is None:
        h = helper_cfg or {}
        m_fix = re.search(r"_fix(\d+)$", args.tag or "")
        if (args.tag or "").endswith("_plan"):
            cfg = dict(h.get("plan", {}))
            if cfg.get("write_auto", True):
                auto_content = cfg.get(
                    "auto_task_content",
                    "# 自动任务书\n## 背景\nauto\n## 硬规矩\nauto\n## 要做的\nauto\n## 交付物\nauto\n## 自检方式\nauto\n",
                )
                work_dir.mkdir(parents=True, exist_ok=True)
                (work_dir / "TASK_AUTO.md").write_text(str(auto_content), encoding="utf-8")
        elif m_fix:
            r_key = m_fix.group(1)
            fix_map = h.get("fix", {})
            if isinstance(fix_map, dict) and r_key in fix_map:
                cfg = dict(fix_map[r_key])
            elif isinstance(fix_map, dict) and "default" in fix_map:
                cfg = dict(fix_map["default"])
            else:
                cfg = {}
        else:
            cfg = dict(h.get("formal", {}))

    # Track attempt count per task file (retries of same task are strictly sequential)
    cnt_path = task_path.with_suffix(task_path.suffix + ".attempts")
    attempt = 1
    if cnt_path.exists():
        try:
            attempt = int(cnt_path.read_text(encoding="utf-8").strip()) + 1
        except ValueError:
            attempt = 1
    cnt_path.write_text(str(attempt), encoding="utf-8")

    event_dir = cfg.get("event_dir")
    t0 = time.time()
    write_event(
        event_dir,
        {
            "tag": args.tag,
            "role": args.role,
            "dir": args.dir,
            "write": args.write,
            "event": "start",
            "t": t0,
            "attempt": attempt,
        },
    )

    ready_tmpl = cfg.get("ready_file")
    if ready_tmpl:
        rp = Path(str(ready_tmpl).format(attempt=attempt))
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(str(attempt), encoding="utf-8")

    gate_tmpl = cfg.get("gate_file")
    if gate_tmpl:
        gp = Path(str(gate_tmpl).format(attempt=attempt))
        deadline = time.monotonic() + 10.0
        while not gp.exists() and time.monotonic() < deadline:
            time.sleep(0.02)

    sleep_s = float(cfg.get("sleep", 0.0))
    if sleep_s > 0:
        time.sleep(sleep_s)

    if cfg.get("write_files"):
        apply_write_files(work_dir, cfg["write_files"])

    t1 = time.time()
    write_event(
        event_dir,
        {
            "tag": args.tag,
            "role": args.role,
            "dir": args.dir,
            "write": args.write,
            "event": "end",
            "t": t1,
            "attempt": attempt,
        },
    )

    fail_times = int(cfg.get("fail_times", 0))
    if attempt <= fail_times:
        exit_code = int(cfg.get("fail_exit_code", 1))
        meta_status = cfg.get("fail_meta_status", "error")
        meta_empty = bool(cfg.get("fail_meta_empty", False))
        out_text = cfg.get("fail_stdout", f"failed attempt {attempt}")
    else:
        exit_code = int(cfg.get("exit_code", 0))
        meta_status = cfg.get("meta_status", "ok" if exit_code == 0 else "error")
        meta_empty = bool(cfg.get("meta_empty", False))
        out_text = cfg.get("stdout", f"ok {args.tag}")

    write_meta = bool(cfg.get("write_meta", True))
    print_archive = bool(cfg.get("print_archive", True))
    tokens = cfg.get("tokens", None)
    elapsed = round(t1 - t0, 2)

    rd = None
    if write_meta:
        runs_dir = Path(__file__).resolve().parent / "runs"
        ts = time.strftime("%Y%m%d_%H%M%S")
        suffix = f"_{args.tag}" if args.tag else ""
        rd = runs_dir / f"{ts}_{os.getpid()}_{attempt}_{args.role}{suffix}"
        rd.mkdir(parents=True, exist_ok=True)
        meta = {
            "role": args.role,
            "tool": cfg.get("meta_tool", "fake"),
            "model": "fake-v1",
            "type": args.type,
            "date": time.strftime("%Y-%m-%d"),
            "dir": args.dir,
            "write": args.write,
            "seconds": elapsed,
            "exit": cfg.get("meta_exit", exit_code),
            "status": meta_status,
            "empty": meta_empty,
            "usage": {
                "input_tokens": None,
                "output_tokens": None,
                "thinking_tokens": None,
                "cache_read_tokens": None,
                "total_tokens": tokens,
            },
        }
        (rd / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        if cfg.get("log_txt"):
            (rd / "log.txt").write_text(str(cfg["log_txt"]), encoding="utf-8")

    if rd is not None and print_archive:
        print(
            f"===== {args.role}  {elapsed}s  status={meta_status}  "
            f"exit={meta['exit']}  留档 {rd} ====="
        )

    if cfg.get("emit_402"):
        print("HTTP 402 Payment Required: 欠费")
    elif out_text:
        print(out_text)

    sys.exit(exit_code)


if __name__ == "__main__":
    main()
'''


def _read_events(event_dir: Path) -> List[Dict[str, Any]]:
    if not event_dir.is_dir():
        return []
    out = []
    for p in event_dir.glob("*.json"):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            pass
    return out


def _peak_concurrency(events: List[Dict[str, Any]]) -> int:
    pts: List[Tuple[float, int]] = []
    for ev in events:
        if ev.get("event") == "start":
            pts.append((float(ev["t"]), 1))
        elif ev.get("event") == "end":
            pts.append((float(ev["t"]), -1))
    # Sort end (-1) before start (+1) at identical timestamps
    pts.sort(key=lambda x: (x[0], x[1]))
    cur = 0
    peak = 0
    for _, delta in pts:
        cur += delta
        if cur > peak:
            peak = cur
    return peak


def _intervals_by_tag(events: List[Dict[str, Any]]) -> Dict[str, Tuple[float, float]]:
    starts: Dict[str, float] = {}
    ends: Dict[str, float] = {}
    for ev in events:
        tag = ev["tag"]
        t = float(ev["t"])
        if ev["event"] == "start":
            starts[tag] = min(starts.get(tag, t), t)
        elif ev["event"] == "end":
            ends[tag] = max(ends.get(tag, t), t)
    return {k: (starts[k], ends[k]) for k in starts if k in ends}


def run_selftest() -> int:
    sys.dont_write_bytecode = True
    from selftest_tmp import scratch
    from unittest.mock import patch

    with scratch(".wave-selftest-") as root, patch.dict(os.environ):
        os.environ.pop("WAVE_HOOK_RECEIPT", None)
        os.environ.pop("WAVE_HOOK_TEMP", None)
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        return _run_selftest(root)


def _run_selftest(tmp_root: Path) -> int:
    """运行离线自测(仅使用系统临时目录内的 fake_team.py 与离线额度 mock)。"""
    global _DEFAULT_QUOTA_CHECKER_OVERRIDE, _DEFAULT_RUNS_ROOT_OVERRIDE
    orig_quota_override = _DEFAULT_QUOTA_CHECKER_OVERRIDE
    orig_runs_root_override = _DEFAULT_RUNS_ROOT_OVERRIDE
    _DEFAULT_QUOTA_CHECKER_OVERRIDE = lambda: {
        "status": "ok",
        "reason": None,
        "group": "Gemini Models",
        "weekly_pct": 27,
        "weekly_disabled": False,
        "weekly_reset": "2030-01-17T12:00:00Z",
        "five_hour_pct": 34,
        "five_hour_disabled": False,
        "five_hour_reset": "2030-01-12T12:00:00Z",
        "groups": {},
    }

    try:
        fake_team = tmp_root / "fake_team.py"
        fake_team.write_text(_FAKE_TEAM_SCRIPT, encoding="utf-8")
        wave_runs_tmp = tmp_root / "wave_runs"
        _DEFAULT_RUNS_ROOT_OVERRIDE = wave_runs_tmp

        def make_case_dir(name: str) -> Path:
            d = tmp_root / name
            d.mkdir(parents=True, exist_ok=True)
            return d

        def write_task_cfg(case_dir: Path, tid: str, cfg: Dict[str, Any]) -> Path:
            case_dir.mkdir(parents=True, exist_ok=True)
            p = case_dir / f"task_{tid}.json"
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            return p

        def write_helper_cfg(work_dir: Path, cfg: Dict[str, Any]) -> Path:
            work_dir.mkdir(parents=True, exist_ok=True)
            p = work_dir / "_fake_helper.json"
            p.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            return p

        def read_helper_calls(work_dir: Path) -> List[Dict[str, Any]]:
            p = work_dir / "_fake_calls.jsonl"
            if not p.is_file():
                return []
            return [
                json.loads(ln)
                for ln in p.read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]

        def write_wave(case_dir: Path, wave_obj: Dict[str, Any]) -> Path:
            case_dir.mkdir(parents=True, exist_ok=True)
            p = case_dir / "wave.json"
            p.write_text(json.dumps(wave_obj, ensure_ascii=False, indent=2), encoding="utf-8")
            return p

        def task_spec(
            tid: str,
            work_dir: Path,
            task_file: Optional[Path] = None,
            *,
            role: str = "agy",
            write: bool = False,
            ttype: str = "code",
            tag: Optional[str] = None,
            timeout: int = 30,
            after: Optional[List[str]] = None,
            accept: Optional[List[Dict[str, Any]]] = None,
            retry: int = 0,
            dir_override: Optional[str] = None,
            goal: Optional[str] = None,
            context_files: Optional[List[str]] = None,
            rules: Optional[List[str]] = None,
            fix_rounds: Optional[int] = None,
            fix_tail_lines: Optional[int] = None,
            fix_note: Optional[str] = None,
            backup_globs: Optional[List[str]] = None,
        ) -> Dict[str, Any]:
            work_dir.mkdir(parents=True, exist_ok=True)
            obj: Dict[str, Any] = {
                "id": tid,
                "role": role,
                "dir": dir_override if dir_override is not None else str(work_dir),
                "write": write,
                "type": ttype,
                "tag": tag if tag is not None else tid,
                "timeout": timeout,
                "after": after or [],
                "accept": accept or [],
                "retry": retry,
            }
            if task_file is not None:
                obj["file"] = str(task_file)
            if goal is not None:
                obj["goal"] = goal
            if context_files is not None:
                obj["context_files"] = context_files
            if rules is not None:
                obj["rules"] = rules
            if fix_rounds is not None:
                obj["fix_rounds"] = fix_rounds
            if fix_tail_lines is not None:
                obj["fix_tail_lines"] = fix_tail_lines
            if fix_note is not None:
                obj["fix_note"] = fix_note
            if backup_globs is not None:
                obj["backup_globs"] = backup_globs
            return obj

        def test_01_parallel_speedup() -> None:
            cd = make_case_dir("t01")
            ev_dir = cd / "events"
            sleep_each = 0.8
            tasks = []
            for tid in ("p1", "p2", "p3"):
                tf = write_task_cfg(cd, tid, {"sleep": sleep_each, "event_dir": str(ev_dir)})
                tasks.append(task_spec(tid, cd / f"w_{tid}", tf))
            wf = write_wave(cd, {"name": "t01", "max_parallel": 4, "tasks": tasks})
            t0 = time.monotonic()
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            elapsed = time.monotonic() - t0
            assert code == 0, f"expected exit 0, got {code}"
            assert st["counts"]["ok"] == 3, f"expected 3 ok, got {st['counts']}"
            serial_sum = sleep_each * 3
            assert elapsed < serial_sum - 0.5, (
                f"expected parallel elapsed < {serial_sum - 0.5:.2f}s, got {elapsed:.2f}s"
            )
            peak = _peak_concurrency(_read_events(ev_dir))
            assert peak >= 2, f"expected parallel peak >= 2, got {peak}"

        def test_02_max_parallel_limit() -> None:
            cd = make_case_dir("t02")
            ev_dir = cd / "events"
            tasks = []
            for tid in ("m1", "m2", "m3", "m4"):
                tf = write_task_cfg(cd, tid, {"sleep": 0.55, "event_dir": str(ev_dir)})
                tasks.append(task_spec(tid, cd / f"w_{tid}", tf))
            wf = write_wave(cd, {"name": "t02", "max_parallel": 2, "tasks": tasks})
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            assert st["counts"]["ok"] == 4
            peak = _peak_concurrency(_read_events(ev_dir))
            assert peak == 2, f"expected peak concurrency == 2, got {peak}"

        def test_03_same_dir_write_serial() -> None:
            cd = make_case_dir("t03")
            ev_dir = cd / "events"
            shared = cd / "shared_repo"
            shared.mkdir(parents=True, exist_ok=True)
            # Use two different spellings of the same path to test normalization too
            d1 = str(shared).replace("\\", "/")
            d2 = str(shared).replace("/", "\\") + os.sep
            tf1 = write_task_cfg(cd, "w1", {"sleep": 0.4, "event_dir": str(ev_dir)})
            tf2 = write_task_cfg(cd, "w2", {"sleep": 0.4, "event_dir": str(ev_dir)})
            tasks = [
                task_spec("w1", shared, tf1, write=True, dir_override=d1),
                task_spec("w2", shared, tf2, write=True, dir_override=d2),
            ]
            wf = write_wave(cd, {"name": "t03", "max_parallel": 4, "tasks": tasks})
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            assert st["counts"]["ok"] == 2
            evs = _read_events(ev_dir)
            peak = _peak_concurrency(evs)
            assert peak == 1, f"same-dir write tasks overlapped! peak={peak}"
            ivs = _intervals_by_tag(evs)
            assert ivs["w1"][1] <= ivs["w2"][0] + 0.02 or ivs["w2"][1] <= ivs["w1"][0] + 0.02

        def test_04_after_order_and_skip() -> None:
            cd = make_case_dir("t04")
            ev_dir = cd / "events"
            tf_a = write_task_cfg(cd, "a", {"sleep": 0.25, "event_dir": str(ev_dir)})
            tf_b = write_task_cfg(cd, "b", {"sleep": 0.1, "event_dir": str(ev_dir)})
            tf_c = write_task_cfg(cd, "c", {"sleep": 0.1, "exit_code": 1, "event_dir": str(ev_dir)})
            tf_d = write_task_cfg(cd, "d", {"sleep": 0.1, "event_dir": str(ev_dir)})
            tf_e = write_task_cfg(cd, "e", {"sleep": 0.1, "event_dir": str(ev_dir)})
            tasks = [
                task_spec("a", cd / "wa", tf_a),
                task_spec("b", cd / "wb", tf_b, after=["a"]),
                task_spec("c", cd / "wc", tf_c),
                task_spec("d", cd / "wd", tf_d, after=["c"]),
                task_spec("e", cd / "we", tf_e, after=["d"]),
            ]
            wf = write_wave(cd, {"name": "t04", "max_parallel": 4, "tasks": tasks})
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            by_id = {t["id"]: t["status"] for t in st["tasks"]}
            assert by_id == {
                "a": "ok",
                "b": "ok",
                "c": "error",
                "d": "skipped",
                "e": "skipped",
            }, f"unexpected statuses: {by_id}"
            evs = _read_events(ev_dir)
            ivs = _intervals_by_tag(evs)
            assert "a" in ivs and "b" in ivs
            assert ivs["a"][1] <= ivs["b"][0] + 0.02, f"b started before a finished: {ivs}"
            assert "d" not in ivs and "e" not in ivs, f"skipped tasks were executed: {ivs}"

        def test_05_cycle_and_unknown_id() -> None:
            cd = make_case_dir("t05")
            tf1 = write_task_cfg(cd, "x", {})
            tf2 = write_task_cfg(cd, "y", {})
            wf_cycle = write_wave(
                cd / "cycle",
                {
                    "name": "t05_cycle",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec("x", cd / "wx", tf1, after=["y"]),
                        task_spec("y", cd / "wy", tf2, after=["x"]),
                    ],
                },
            )
            got_cycle_err = False
            try:
                run_wave(wf_cycle, fake_team, runs_root=wave_runs_tmp)
            except ValueError as exc:
                got_cycle_err = "循环" in str(exc)
            assert got_cycle_err, "cycle dependency did not raise ValueError"

            wf_unk = write_wave(
                cd / "unk",
                {
                    "name": "t05_unk",
                    "max_parallel": 2,
                    "tasks": [task_spec("x", cd / "wx", tf1, after=["no_such_task"])],
                },
            )
            got_unk_err = False
            try:
                run_wave(wf_unk, fake_team, runs_root=wave_runs_tmp)
            except ValueError as exc:
                got_unk_err = "不存在" in str(exc)
            assert got_unk_err, "unknown after id did not raise ValueError"

        def test_06_accept_fail_reason_without_success_body() -> None:
            cd = make_case_dir("t06")
            w_ok = cd / "w_ok"
            w_bad = cd / "w_bad"
            tf_ok = write_task_cfg(
                cd, "ok_t", {"stdout": "OK_SECRET_BODY_LINE_1\nOK_SECRET_BODY_LINE_2"}
            )
            tf_bad = write_task_cfg(cd, "bad_t", {"stdout": "dispatch succeeded"})
            tasks = [
                task_spec(
                    "ok_t",
                    w_ok,
                    tf_ok,
                    accept=[
                        {
                            "cmd": [sys.executable, "-c", "print('pytest 42 passed')"],
                            "cwd": str(w_ok),
                            "timeout": 30,
                            "expect_exit": 0,
                        }
                    ],
                ),
                task_spec(
                    "bad_t",
                    w_bad,
                    tf_bad,
                    accept=[
                        {
                            "cmd": [
                                sys.executable,
                                "-c",
                                "import sys; print('ACC_FAIL_L1'); print('ACC_FAIL_MARKER'); sys.exit(3)",
                            ],
                            "cwd": str(w_bad),
                            "timeout": 30,
                            "expect_exit": 0,
                        }
                    ],
                ),
            ]
            wf = write_wave(cd, {"name": "t06", "max_parallel": 2, "tasks": tasks})
            code, summary, rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            by_id = {t["id"]: t for t in st["tasks"]}
            assert by_id["ok_t"]["status"] == "ok"
            assert by_id["bad_t"]["status"] == "accept_fail"
            assert "pytest 42 passed" in summary, f"missing ok accept line: {summary}"
            assert "ACC_FAIL_MARKER" in summary, f"missing accept_fail reason: {summary}"
            assert "OK_SECRET_BODY_LINE" not in summary, f"ok task leaked tail: {summary}"
            assert rd is not None and (rd / "bad_t.accept1.log").is_file()
            assert (rd / "summary.md").read_text(encoding="utf-8") == summary + "\n"

        def test_07_retry_then_ok() -> None:
            cd = make_case_dir("t07")
            tf = write_task_cfg(
                cd,
                "r1",
                {
                    "fail_times": 1,
                    "fail_exit_code": 1,
                    "fail_stdout": "transient error",
                    "stdout": "second attempt ok",
                },
            )
            wf = write_wave(
                cd,
                {
                    "name": "t07",
                    "max_parallel": 2,
                    "tasks": [task_spec("r1", cd / "wr1", tf, retry=1)],
                },
            )
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0 after retry, got {code}"
            t_st = st["tasks"][0]
            assert t_st["status"] == "ok", f"expected ok, got {t_st}"
            assert t_st["attempts"] == 2, f"expected 2 attempts, got {t_st['attempts']}"

        def test_08_timeout_handling() -> None:
            cd = make_case_dir("t08")
            tf_hard = write_task_cfg(cd, "to_hard", {"sleep": 6.0})
            tf_meta = write_task_cfg(
                cd,
                "to_meta",
                {"sleep": 0.05, "exit_code": 0, "meta_status": "timeout", "stdout": "timed out"},
            )
            wf = write_wave(
                cd,
                {
                    "name": "t08",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec("to_hard", cd / "wh", tf_hard, timeout=1),
                        task_spec("to_meta", cd / "wm", tf_meta, timeout=10),
                    ],
                },
            )
            t0 = time.monotonic()
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            elapsed = time.monotonic() - t0
            assert code == 1, f"expected exit 1, got {code}"
            by_id = {t["id"]: t["status"] for t in st["tasks"]}
            assert by_id["to_hard"] == "timeout", f"expected hard timeout, got {by_id}"
            assert by_id["to_meta"] == "timeout", f"expected meta timeout, got {by_id}"
            assert elapsed < 5.5, f"timeout took too long: {elapsed:.2f}s"

        def test_09_stop_on_402() -> None:
            cd = make_case_dir("t09")
            ev_dir = cd / "events"
            tf1 = write_task_cfg(
                cd, "q1", {"sleep": 0.1, "emit_402": True, "exit_code": 1, "event_dir": str(ev_dir)}
            )
            tf2 = write_task_cfg(
                cd, "q2", {"sleep": 1.0, "exit_code": 0, "event_dir": str(ev_dir)}
            )
            tf3 = write_task_cfg(
                cd, "q3", {"sleep": 0.1, "exit_code": 0, "event_dir": str(ev_dir)}
            )
            tf4 = write_task_cfg(
                cd, "q4", {"sleep": 0.1, "exit_code": 0, "event_dir": str(ev_dir)}
            )
            tasks = [
                task_spec("q1", cd / "wq1", tf1),
                task_spec("q2", cd / "wq2", tf2),
                task_spec("q3", cd / "wq3", tf3),
                task_spec("q4", cd / "wq4", tf4),
            ]
            wf = write_wave(cd, {"name": "t09", "max_parallel": 2, "tasks": tasks})
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            assert st["stopped_by_402"] is True, "expected stopped_by_402=True"
            by_id = {t["id"]: t["status"] for t in st["tasks"]}
            assert by_id["q1"] == "error", f"q1 status wrong: {by_id}"
            assert by_id["q2"] == "ok", f"q2 (already running) should finish ok: {by_id}"
            assert by_id["q3"] == "skipped" and by_id["q4"] == "skipped", (
                f"queued tasks should be skipped after 402: {by_id}"
            )
            ran_tags = {ev["tag"] for ev in _read_events(ev_dir)}
            assert "q3" not in ran_tags and "q4" not in ran_tags, (
                f"dispatched tasks after 402: {ran_tags}"
            )
            assert "欠费,已停" in summary, f"missing 欠费,已停 marker in summary: {summary}"

        def test_10_summary_under_60_lines() -> None:
            cd = make_case_dir("t10")
            tasks = []
            many_lines = "\n".join(f"err line {j}" for j in range(1, 16))
            for i in range(1, 31):
                tid = f"t{i:02d}"
                is_fail = i <= 8
                tf = write_task_cfg(
                    cd,
                    tid,
                    {
                        "sleep": 0.0,
                        "exit_code": 1 if is_fail else 0,
                        "stdout": many_lines if is_fail else f"ok {tid}",
                    },
                )
                tasks.append(task_spec(tid, cd / f"w_{tid}", tf))
            wf = write_wave(cd, {"name": "t10_30tasks", "max_parallel": 8, "tasks": tasks})
            code, summary, rd, _st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1
            lines = summary.splitlines()
            assert len(lines) <= MAX_SUMMARY_LINES, (
                f"summary exceeded {MAX_SUMMARY_LINES} lines: {len(lines)}"
            )
            assert rd is not None
            assert (rd / "summary.md").read_text(encoding="utf-8") == summary + "\n"
            for i in range(1, 31):
                assert f"t{i:02d}" in summary, f"missing task t{i:02d} in summary"

        def test_11_token_aggregation() -> None:
            cd = make_case_dir("t11")
            tf1 = write_task_cfg(
                cd, "tok1", {"tokens": 1234, "write_meta": True, "print_archive": True}
            )
            tf2 = write_task_cfg(
                cd, "tok2", {"tokens": 5678, "write_meta": True, "print_archive": False}
            )
            tasks = [
                task_spec("tok1", cd / "w1", tf1),
                task_spec("tok2", cd / "w2", tf2),
            ]
            wf = write_wave(cd, {"name": "t11_tok", "max_parallel": 2, "tasks": tasks})
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            assert st["total_tokens"] == 6912, f"expected 6912 tokens, got {st['total_tokens']}"
            first_line = summary.splitlines()[0]
            assert "6,912" in first_line, f"overview line missing total tokens: {first_line}"
            by_id = {t["id"]: t for t in st["tasks"]}
            assert by_id["tok2"]["archive_name"], "tag fallback failed to locate archive dir"

        def test_12_dry_run_no_subprocess() -> None:
            cd = make_case_dir("t12")
            tf1 = write_task_cfg(cd, "d1", {})
            tf2 = write_task_cfg(cd, "d2", {})
            wf = write_wave(
                cd,
                {
                    "name": "t12_dry",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec("d1", cd / "w1", tf1, write=True),
                        task_spec("d2", cd / "w1", tf2, write=True, after=["d1"]),
                    ],
                },
            )
            orig_run = subprocess.run
            orig_popen = subprocess.Popen
            calls = []

            def forbid_run(*args, **kwargs):
                calls.append(("run", args))
                raise AssertionError("subprocess.run called during --dry-run")

            def forbid_popen(*args, **kwargs):
                calls.append(("Popen", args))
                raise AssertionError("subprocess.Popen called during --dry-run")

            subprocess.run = forbid_run
            subprocess.Popen = forbid_popen
            try:
                code, output, rd, st = run_wave(
                    wf, fake_team, dry_run=True, runs_root=wave_runs_tmp
                )
            finally:
                subprocess.run = orig_run
                subprocess.Popen = orig_popen

            assert calls == [], f"subprocess called during dry-run: {calls}"
            assert code == 0, f"expected exit 0, got {code}"
            assert rd is None and st is None
            assert "DRY-RUN" in output and "批次 1" in output and "批次 2" in output
            assert "d1" in output and "d2" in output

        def test_13_fix_round1_fail_round2_pass() -> None:
            cd = make_case_dir("t13")
            w = cd / "w_f1"
            w.mkdir(parents=True, exist_ok=True)
            (w / "state.txt").write_text("0", encoding="utf-8")
            tf = write_task_cfg(cd, "f1", {"tokens": 100})
            write_helper_cfg(
                w,
                {
                    "fix": {
                        "1": {"write_files": {"state.txt": "1"}, "tokens": 200},
                        "2": {"write_files": {"state.txt": "2"}, "tokens": 300},
                    }
                },
            )
            acc_code = (
                "import pathlib, sys; "
                "v = pathlib.Path('state.txt').read_text(encoding='utf-8').strip(); "
                "print(f'CHECK state={v}'); "
                "sys.exit(0 if v == '2' else 1)"
            )
            wf = write_wave(
                cd,
                {
                    "name": "t13_fix_ok",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "f1",
                            w,
                            tf,
                            write=True,
                            fix_rounds=3,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            code, summary, rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0 after 2 fix rounds, got {code}"
            t_st = st["tasks"][0]
            assert t_st["status"] == "ok", f"expected ok, got {t_st['status']}"
            assert t_st["fix_rounds_used"] == 2, f"expected 2 fix rounds, got {t_st['fix_rounds_used']}"
            assert t_st["tokens"] == 600, f"expected 600 tokens, got {t_st['tokens']}"
            assert st["total_tokens"] == 600, f"expected total 600, got {st['total_tokens']}"
            assert (w / "ACCEPT_FAIL_1.txt").is_file()
            assert "CHECK state=0" in (w / "ACCEPT_FAIL_1.txt").read_text(encoding="utf-8")
            assert (w / "ACCEPT_FAIL_2.txt").is_file()
            assert "CHECK state=1" in (w / "ACCEPT_FAIL_2.txt").read_text(encoding="utf-8")
            assert not (w / "ACCEPT_FAIL_3.txt").exists()
            assert "fix=2/3" in summary and "600" in summary, f"summary missing fix/tokens: {summary}"
            assert rd is not None
            assert (rd / "f1.fix1.log").is_file() and (rd / "f1.fix2.log").is_file()
            assert (rd / "f1.fix2.accept1.log").is_file()
            calls = read_helper_calls(w)
            assert len(calls) == 3, f"expected 3 helper calls, got {len(calls)}"
            assert all(c["role"] == "agy" and c["dir"] == str(w) for c in calls)

        def test_14_fix_exhaust_rounds() -> None:
            cd = make_case_dir("t14")
            w = cd / "w_ex"
            w.mkdir(parents=True, exist_ok=True)
            (w / "stage.txt").write_text("0", encoding="utf-8")
            tf = write_task_cfg(cd, "ex1", {"tokens": 50})
            write_helper_cfg(
                w,
                {
                    "fix": {
                        "1": {"write_files": {"stage.txt": "1"}, "tokens": 60},
                        "2": {"write_files": {"stage.txt": "2"}, "tokens": 70},
                    }
                },
            )
            acc_code = (
                "import pathlib, sys; "
                "v = pathlib.Path('stage.txt').read_text(encoding='utf-8').strip(); "
                "print(f'ERR_STAGE_{v}'); "
                "sys.exit(2)"
            )
            wf = write_wave(
                cd,
                {
                    "name": "t14_exhaust",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "ex1",
                            w,
                            tf,
                            write=True,
                            fix_rounds=2,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            t_st = st["tasks"][0]
            assert t_st["status"] == "accept_fail", f"expected accept_fail, got {t_st['status']}"
            assert t_st["fix_rounds_used"] == 2, f"expected 2 rounds used, got {t_st['fix_rounds_used']}"
            assert len(t_st["fix_history"]) == 2
            assert t_st["tokens"] == 180, f"expected 180 tokens, got {t_st['tokens']}"
            assert (w / "ACCEPT_FAIL_1.txt").is_file() and (w / "ACCEPT_FAIL_2.txt").is_file()
            assert "accept_fail" in summary and "fix=2/2" in summary and "ERR_STAGE_2" in summary

        def test_15_fix_stuck_early_stop() -> None:
            cd = make_case_dir("t15")
            w1 = cd / "w_st1"
            w2 = cd / "w_st2"
            w1.mkdir(parents=True, exist_ok=True)
            tf1 = write_task_cfg(cd, "st1", {"tokens": 100})
            tf2 = write_task_cfg(cd, "st2", {"tokens": 999})
            write_helper_cfg(w1, {"fix": {"default": {"tokens": 110}}})
            acc_code = (
                "import sys; "
                "print('AssertionError: constant failure'); "
                "print('1 failed in 0.42s'); "
                "sys.exit(1)"
            )
            wf = write_wave(
                cd,
                {
                    "name": "t15_stuck",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "st1",
                            w1,
                            tf1,
                            write=True,
                            fix_rounds=4,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w1),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        ),
                        task_spec("st2", w2, tf2, after=["st1"]),
                    ],
                },
            )
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            by_id = {t["id"]: t for t in st["tasks"]}
            assert by_id["st1"]["status"] == "stuck", f"expected stuck, got {by_id['st1']['status']}"
            assert by_id["st1"]["fix_rounds_used"] == 1, (
                f"expected early stop at round 1, got {by_id['st1']['fix_rounds_used']}"
            )
            assert by_id["st1"]["tokens"] == 210, f"expected 210 tokens, got {by_id['st1']['tokens']}"
            assert by_id["st2"]["status"] == "skipped", f"downstream should be skipped: {by_id['st2']}"
            calls = read_helper_calls(w1)
            assert len(calls) == 2, f"expected only 2 calls (initial + fix1), got {len(calls)}"
            assert not (w1 / "ACCEPT_FAIL_2.txt").exists()
            assert "stuck" in summary and "fix=1/4" in summary and "卡住=1" in summary

        def test_16_fix_rounds_zero_legacy() -> None:
            cd = make_case_dir("t16")
            w1 = cd / "w_z1"
            w2 = cd / "w_z2"
            tf1 = write_task_cfg(cd, "z1", {"tokens": 40})
            tf2 = write_task_cfg(cd, "z2", {"tokens": 60})
            write_helper_cfg(w1, {})
            write_helper_cfg(w2, {})
            acc_code = "import sys; print('LEGACY_ACC_FAIL'); sys.exit(1)"
            wf = write_wave(
                cd,
                {
                    "name": "t16_zero",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "z1",
                            w1,
                            tf1,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w1),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        ),
                        task_spec(
                            "z2",
                            w2,
                            tf2,
                            fix_rounds=0,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w2),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        ),
                    ],
                },
            )
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1, f"expected exit 1, got {code}"
            for tid, wd in (("z1", w1), ("z2", w2)):
                t_st = next(t for t in st["tasks"] if t["id"] == tid)
                assert t_st["status"] == "accept_fail", f"{tid} status wrong: {t_st['status']}"
                assert t_st["fix_rounds_used"] == 0
                assert t_st["fix_history"] == []
                assert t_st["attempts"] == 1
                assert len(read_helper_calls(wd)) == 1
                assert not (wd / "ACCEPT_FAIL_1.txt").exists()
                assert not (wd / "_fix_bak").exists()

        def test_17_goal_mode_plan_then_run() -> None:
            cd = make_case_dir("t17")
            w = cd / "w_g1"
            write_helper_cfg(
                w,
                {
                    "plan": {
                        "tokens": 150,
                        "auto_task_content": (
                            "# 自动任务书\n"
                            "## 背景\n基于 README.md\n"
                            "## 硬规矩\n- 严禁修改接口签名\n- 只用标准库\n"
                            "## 要做的\n生成 deliverable.txt\n"
                            "## 交付物\ndeliverable.txt\n"
                            "## 自检方式\n检查文件内容\n"
                        ),
                    },
                    "formal": {
                        "tokens": 250,
                        "write_files": {"deliverable.txt": "goal_done"},
                    },
                },
            )
            acc_code = (
                "import pathlib, sys; "
                "txt = pathlib.Path('deliverable.txt').read_text(encoding='utf-8').strip(); "
                "print('DELIV=' + txt); "
                "sys.exit(0 if txt == 'goal_done' else 1)"
            )
            wf = write_wave(
                cd,
                {
                    "name": "t17_goal",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "g1",
                            w,
                            None,
                            role="codex",
                            write=True,
                            goal="实现目标模块并产出 deliverable.txt",
                            context_files=["README.md", "src/core.py"],
                            rules=["严禁修改接口签名", "只用标准库"],
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            code, summary, rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            t_st = st["tasks"][0]
            assert t_st["status"] == "ok", f"expected ok, got {t_st}"
            assert t_st["tokens"] == 400, f"expected 400 total tokens, got {t_st['tokens']}"
            assert st["total_tokens"] == 400
            assert (w / "TASK_AUTO.md").is_file()
            calls = read_helper_calls(w)
            assert len(calls) == 2, f"expected 2 calls (plan + formal), got {len(calls)}"
            plan_call, formal_call = calls[0], calls[1]
            assert plan_call["tag"] == "g1_plan" and plan_call["write"] is True
            assert plan_call["role"] == "codex"
            p_txt = plan_call["prompt_text"]
            for must in (
                "实现目标模块并产出 deliverable.txt",
                "README.md",
                "src/core.py",
                "严禁修改接口签名",
                "只用标准库",
                "背景",
                "硬规矩",
                "要做的",
                "交付物",
                "自检方式",
                "TASK_AUTO.md",
            ):
                assert must in p_txt, f"plan prompt missing {must!r}"
            assert formal_call["tag"] == "g1" and formal_call["role"] == "codex"
            assert Path(formal_call["file"]).name == "TASK_AUTO.md"
            assert t_st["plan_result"] is not None and t_st["plan_result"]["status"] == "ok"
            assert rd is not None and (rd / "g1.plan.md").is_file() and (rd / "g1.plan.log").is_file()
            assert "400" in summary

        def test_18_goal_and_file_conflict() -> None:
            cd = make_case_dir("t18")
            tf = write_task_cfg(cd, "c1", {})
            wf_both = write_wave(
                cd / "both",
                {
                    "name": "t18_both",
                    "max_parallel": 2,
                    "tasks": [task_spec("c1", cd / "w1", tf, goal="同时给 file 和 goal")],
                },
            )
            got_both_err = False
            try:
                run_wave(wf_both, fake_team, runs_root=wave_runs_tmp)
            except ValueError as exc:
                got_both_err = "file" in str(exc) and "goal" in str(exc)
            assert got_both_err, "providing both file and goal did not raise ValueError"

            wf_neither = write_wave(
                cd / "neither",
                {
                    "name": "t18_neither",
                    "max_parallel": 2,
                    "tasks": [task_spec("c2", cd / "w2", None)],
                },
            )
            got_neither_err = False
            try:
                run_wave(wf_neither, fake_team, runs_root=wave_runs_tmp)
            except ValueError as exc:
                got_neither_err = "file" in str(exc) and "goal" in str(exc)
            assert got_neither_err, "providing neither file nor goal did not raise ValueError"

        def test_19_fix_prompt_rules_and_note() -> None:
            cd = make_case_dir("t19")
            w = cd / "w_n1"
            w.mkdir(parents=True, exist_ok=True)
            (w / "ok.flag").write_text("no", encoding="utf-8")
            tf = write_task_cfg(cd, "n1", {"tokens": 80})
            write_helper_cfg(
                w,
                {"fix": {"1": {"write_files": {"ok.flag": "yes"}, "tokens": 90}}},
            )
            acc_code = (
                "import pathlib, sys\n"
                "if pathlib.Path('ok.flag').read_text(encoding='utf-8').strip() == 'yes':\n"
                "    print('PASSED')\n"
                "    sys.exit(0)\n"
                "for i in range(1, 21):\n"
                "    print(f'LINE_{i:02d}')\n"
                "sys.exit(1)\n"
            )
            note_text = "特例红线：严禁修改 schema.json\n且保留旧接口兼容"
            wf = write_wave(
                cd,
                {
                    "name": "t19_note",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "n1",
                            w,
                            tf,
                            write=True,
                            fix_rounds=1,
                            fix_tail_lines=5,
                            fix_note=note_text,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            code, _summary, rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            assert st["tasks"][0]["fix_rounds_used"] == 1
            fail_txt = (w / "ACCEPT_FAIL_1.txt").read_text(encoding="utf-8")
            for k in range(16, 21):
                assert f"LINE_{k:02d}" in fail_txt, f"missing LINE_{k:02d} in ACCEPT_FAIL_1.txt"
            assert "LINE_01" not in fail_txt and "LINE_15" not in fail_txt, (
                f"tail limit not applied: {fail_txt}"
            )
            assert rd is not None
            fix_prompt = (rd / "n1.fix1.md").read_text(encoding="utf-8")
            for must in (
                str(tf),
                str(w / "ACCEPT_FAIL_1.txt"),
                "第 1/1 轮",
                "不许删除或放宽",
                "产品代码错还是测试写错",
                "NOTES_FIX_1.md",
                "不运行任何命令",
                note_text,
            ):
                assert must in fix_prompt, f"fix prompt missing {must!r}"
            assert fix_prompt.rstrip().endswith(note_text), "fix_note not appended verbatim at end"
            calls = read_helper_calls(w)
            assert len(calls) == 2 and calls[1]["prompt_text"] == fix_prompt

        def test_20_backup_globs_created() -> None:
            cd = make_case_dir("t20")
            w = cd / "w_bk"
            (w / "src" / "sub").mkdir(parents=True, exist_ok=True)
            (w / "src" / "a.py").write_text("v0", encoding="utf-8")
            (w / "src" / "sub" / "b.py").write_text("b0", encoding="utf-8")
            (w / "ignore.txt").write_text("keep_out", encoding="utf-8")
            tf = write_task_cfg(cd, "bk1", {"tokens": 30})
            write_helper_cfg(
                w,
                {
                    "fix": {
                        "1": {"write_files": {"src/a.py": "v1"}, "tokens": 40},
                        "2": {"write_files": {"src/a.py": "v2"}, "tokens": 50},
                    }
                },
            )
            acc_code = (
                "import pathlib, sys; "
                "v = pathlib.Path('src/a.py').read_text(encoding='utf-8').strip(); "
                "print('VAL=' + v); "
                "sys.exit(0 if v == 'v2' else 1)"
            )
            wf = write_wave(
                cd,
                {
                    "name": "t20_backup",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "bk1",
                            w,
                            tf,
                            write=True,
                            fix_rounds=2,
                            backup_globs=["src/**/*.py"],
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc_code],
                                    "cwd": str(w),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            code, _summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0, f"expected exit 0, got {code}"
            assert st["tasks"][0]["fix_rounds_used"] == 2
            assert (w / "_fix_bak" / "round1" / "src" / "a.py").read_text(encoding="utf-8") == "v0"
            assert (w / "_fix_bak" / "round1" / "src" / "sub" / "b.py").read_text(encoding="utf-8") == "b0"
            assert not (w / "_fix_bak" / "round1" / "ignore.txt").exists()
            assert (w / "_fix_bak" / "round2" / "src" / "a.py").read_text(encoding="utf-8") == "v1"
            assert not (w / "_fix_bak" / "round2" / "_fix_bak").exists()

        def test_21_dry_run_goal_and_fix() -> None:
            cd = make_case_dir("t21")
            w = cd / "w_dry"
            wf = write_wave(
                cd,
                {
                    "name": "t21_dry_gf",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "gf1",
                            w,
                            None,
                            write=True,
                            goal="补齐单元测试并修复边界 bug",
                            context_files=["README.md"],
                            rules=["不许改公开 API"],
                            fix_rounds=2,
                            fix_tail_lines=150,
                            fix_note="不许删除已有用例",
                            backup_globs=["src/*.py"],
                            accept=[
                                {
                                    "cmd": [sys.executable, "-m", "pytest", "-q"],
                                    "cwd": str(w),
                                    "timeout": 60,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            orig_run = subprocess.run
            orig_popen = subprocess.Popen

            def forbid(*args, **kwargs):
                raise AssertionError("subprocess called during --dry-run")

            subprocess.run = forbid
            subprocess.Popen = forbid
            try:
                code, output, rd, st = run_wave(
                    wf, fake_team, dry_run=True, runs_root=wave_runs_tmp
                )
            finally:
                subprocess.run = orig_run
                subprocess.Popen = orig_popen

            assert code == 0 and rd is None and st is None
            for must in (
                "DRY-RUN",
                "goal->TASK_AUTO.md",
                "step1(写任务书",
                "step2(正式派活)",
                "TASK_AUTO.md",
                "fix_loop",
                "ACCEPT_FAIL_<R>.txt",
                "150 行",
                "fix_backup",
                "_fix_bak",
                "fix_note",
                "fix_cmd",
            ):
                assert must in output, f"dry-run output missing {must!r}: {output}"

        def test_22_preflight_cross_wave_dir_conflict() -> None:
            cd = make_case_dir("t22")
            runs_22 = cd / "runs_22"
            shared = cd / "shared_repo"
            shared.mkdir(parents=True, exist_ok=True)
            other_dir = runs_22 / "20261212_100000_other_active"
            other_dir.mkdir(parents=True, exist_ok=True)
            other_state = {
                "name": "other_active",
                "pid": 424242,
                "finished_at": None,
                "tasks": [
                    {
                        "id": "ow1",
                        "dir": str(shared).replace("/", "\\"),
                        "write": True,
                        "goal": None,
                        "status": "running",
                    }
                ],
            }
            (other_dir / "state.json").write_text(
                json.dumps(other_state, ensure_ascii=False), encoding="utf-8"
            )

            ev_dir = cd / "events"
            tf_w = write_task_cfg(cd, "cw1", {"event_dir": str(ev_dir)})
            wf_write = write_wave(
                cd / "w_write",
                {
                    "name": "t22_conflict",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "cw1",
                            shared,
                            tf_w,
                            write=True,
                            dir_override=str(shared).replace("\\", "/") + "/",
                        )
                    ],
                },
            )

            # 1) Active PID writing same dir -> rejected before creating run_dir or dispatching
            code, out, rd, st = run_wave(
                wf_write,
                fake_team,
                runs_root=runs_22,
                pid_alive_fn=lambda pid: pid == 424242,
            )
            assert code == 1 and rd is None and st is None, f"expected conflict reject: {code}, {out}"
            assert "拒绝开跑" in out and "other_active" in out, f"missing conflict detail: {out}"
            assert "20261212_100000_other_active" in out and shared.name in out
            assert _read_events(ev_dir) == [], "conflicting wave should not dispatch tasks"
            assert len(list(runs_22.iterdir())) == 1, "conflicting wave should not create run_dir"

            # 2) Dead PID (stale state) -> ignored, wave runs ok
            code_dead, _out_dead, rd_dead, st_dead = run_wave(
                wf_write,
                fake_team,
                runs_root=runs_22,
                pid_alive_fn=lambda _pid: False,
            )
            assert code_dead == 0 and rd_dead is not None and st_dead is not None
            assert st_dead["pid"] == os.getpid()

            # 3) Read-only wave on same dir while other wave active -> allowed
            tf_ro = write_task_cfg(cd, "ro1", {})
            wf_ro = write_wave(
                cd / "w_ro",
                {
                    "name": "t22_ro",
                    "max_parallel": 2,
                    "tasks": [task_spec("ro1", shared, tf_ro, write=False)],
                },
            )
            code_ro, _out_ro, _rd_ro, st_ro = run_wave(
                wf_ro,
                fake_team,
                runs_root=runs_22,
                pid_alive_fn=lambda pid: pid == 424242,
            )
            assert code_ro == 0 and st_ro is not None and st_ro["counts"]["ok"] == 1

            # 4) Finished other wave -> allowed even if pid alive
            other_state["finished_at"] = "2026-12-12T10:05:00"
            (other_dir / "state.json").write_text(
                json.dumps(other_state, ensure_ascii=False), encoding="utf-8"
            )
            code_fin, _out_fin, _rd_fin, st_fin = run_wave(
                wf_write,
                fake_team,
                runs_root=runs_22,
                pid_alive_fn=lambda pid: pid == 424242,
            )
            assert code_fin == 0 and st_fin is not None and st_fin["counts"]["ok"] == 1

        def test_23_agy_usage_parse_and_path_lookup() -> None:
            cd = make_case_dir("t23")
            sample = (
                "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                "Gemini Models\tFive Hour Limit Remaining\t34%\t2030-01-12T12:00:00Z\n"
                "Claude and GPT models\tWeekly Limit Remaining\t0%\t2030-01-17T12:00:00Z\n"
                "Claude and GPT models\tFive Hour Limit Remaining\tdisabled\t\n"
            )
            q = parse_agy_usage(sample)
            assert q["status"] == "ok", f"expected ok, got {q}"
            assert q["weekly_pct"] == 27 and q["weekly_disabled"] is False
            assert q["five_hour_pct"] == 34 and q["five_hour_disabled"] is False
            assert q["weekly_reset"] == "2030-01-17T12:00:00Z"
            cg = q["groups"]["Claude and GPT models"]
            assert cg["weekly"]["pct"] == 0 and cg["weekly"]["disabled"] is False
            assert cg["five_hour"]["disabled"] is True and cg["five_hour"]["pct"] is None

            q_dis = parse_agy_usage(
                "Gemini Models\tWeekly Limit Remaining\tdisabled\t\n"
            )
            assert q_dis["status"] == "ok" and q_dis["weekly_disabled"] is True

            q_unk = parse_agy_usage(
                "Claude and GPT models\tWeekly Limit Remaining\t50%\t2030-01-17T12:00:00Z\n"
            )
            assert q_unk["status"] == "unknown"

            assert _is_agy_role("agy") and _is_agy_role("AGY")
            assert _is_agy_role("agy_pro") and _is_agy_role("agy-2") and _is_agy_role("antigravity")
            assert not _is_agy_role("codex") and not _is_agy_role("dsh") and not _is_agy_role("agya")

            # Use only synthetic executables for both lookup methods.
            fake_bin = cd / "tools" / "agy.exe"
            fake_bin.parent.mkdir(parents=True, exist_ok=True)
            fake_bin.write_text("dummy", encoding="utf-8")
            override = {"DISPATCH_AGY_BIN": str(fake_bin)}
            assert _find_agy_executable(env=override, which_fn=lambda _: None) == fake_bin
            assert _find_agy_executable(env={}, which_fn=lambda _: str(fake_bin)) == fake_bin
            assert _find_agy_executable(env={}, which_fn=lambda _: None) is None
            assert _find_agy_executable(env={"DISPATCH_AGY_BIN": str(cd / "missing")},
                                        which_fn=lambda _: str(fake_bin)) is None

        def test_24_preflight_low_quota_denies_agy_others_run() -> None:
            cd = make_case_dir("t24")
            for mode_name, raw_usage in (
                (
                    "zero_pct",
                    "Gemini Models\tWeekly Limit Remaining\t0%\t2030-01-17T12:00:00Z\n"
                    "Gemini Models\tFive Hour Limit Remaining\t10%\t2030-01-12T12:00:00Z\n",
                ),
                (
                    "disabled",
                    "Gemini Models\tWeekly Limit Remaining\tdisabled\t\n",
                ),
            ):
                sub_cd = cd / mode_name
                sub_cd.mkdir(parents=True, exist_ok=True)
                ev_dir = sub_cd / "events"
                tf_a = write_task_cfg(sub_cd, "a1", {"event_dir": str(ev_dir)})
                tf_c = write_task_cfg(sub_cd, "c1", {"event_dir": str(ev_dir)})
                tf_d = write_task_cfg(sub_cd, "d1", {"event_dir": str(ev_dir)})
                wf = write_wave(
                    sub_cd,
                    {
                        "name": f"t24_{mode_name}",
                        "max_parallel": 3,
                        "tasks": [
                            task_spec("a1", sub_cd / "wa1", tf_a, role="agy"),
                            task_spec("c1", sub_cd / "wc1", tf_c, role="codex"),
                            task_spec("d1", sub_cd / "wd1", tf_d, role="codex", after=["a1"]),
                        ],
                    },
                )
                pf_msgs: List[str] = []
                code, summary, _rd, st = run_wave(
                    wf,
                    fake_team,
                    runs_root=wave_runs_tmp,
                    quota_checker=lambda u=raw_usage: parse_agy_usage(u),
                    on_preflight=pf_msgs.append,
                )
                assert code == 1, f"{mode_name}: expected exit 1, got {code}"
                assert len(pf_msgs) == 1, f"{mode_name}: expected preflight printed once"
                assert "检查(a)" in pf_msgs[0] and "检查(b)" in pf_msgs[0] and "不足" in pf_msgs[0]
                assert st is not None
                by_id = {t["id"]: t for t in st["tasks"]}
                assert by_id["a1"]["status"] == "skipped"
                assert "周额度不足" in (by_id["a1"]["error"] or "")
                assert by_id["c1"]["status"] == "ok"
                assert by_id["d1"]["status"] == "skipped"
                assert "前置任务未通过" in (by_id["d1"]["error"] or "")
                ran_tags = {ev["tag"] for ev in _read_events(ev_dir)}
                assert ran_tags == {"c1"}, f"{mode_name}: unexpected dispatched tags: {ran_tags}"
                assert st["preflight"]["agy_mode"] == "deny"
                assert "周额度不足" in summary

        def test_25_preflight_unknown_quota_limits_one_agy() -> None:
            cd = make_case_dir("t25")
            ev_dir = cd / "events"
            tasks = [
                task_spec("g1", cd / "wg1", write_task_cfg(cd, "g1", {"event_dir": str(ev_dir)}), role="agy"),
                task_spec("g2", cd / "wg2", write_task_cfg(cd, "g2", {"event_dir": str(ev_dir)}), role="agy"),
                task_spec("g3", cd / "wg3", write_task_cfg(cd, "g3", {"event_dir": str(ev_dir)}), role="agy_pro"),
                task_spec("cx1", cd / "wcx1", write_task_cfg(cd, "cx1", {"event_dir": str(ev_dir)}), role="codex"),
            ]
            wf = write_wave(cd, {"name": "t25_unk", "max_parallel": 4, "tasks": tasks})
            pf_msgs: List[str] = []
            code, summary, _rd, st = run_wave(
                wf,
                fake_team,
                runs_root=wave_runs_tmp,
                quota_checker=lambda: _unknown_agy_quota("模拟找不到 agy.exe"),
                on_preflight=pf_msgs.append,
            )
            assert code == 1, f"expected exit 1, got {code}"
            assert len(pf_msgs) == 1
            assert "查不到" in pf_msgs[0] and "模拟找不到 agy.exe" in pf_msgs[0]
            assert st is not None
            by_id = {t["id"]: t for t in st["tasks"]}
            assert by_id["g1"]["status"] == "ok"
            assert by_id["cx1"]["status"] == "ok"
            assert by_id["g2"]["status"] == "skipped" and "最多放行 1 条" in (by_id["g2"]["error"] or "")
            assert by_id["g3"]["status"] == "skipped" and "最多放行 1 条" in (by_id["g3"]["error"] or "")
            ran_tags = {ev["tag"] for ev in _read_events(ev_dir)}
            assert ran_tags == {"g1", "cx1"}, f"expected only g1 & cx1 dispatched, got {ran_tags}"
            assert "最多放行 1 条" in summary

        def test_26_check_subcommand_readonly_and_under_15_lines() -> None:
            global _DEFAULT_QUOTA_CHECKER_OVERRIDE, _DEFAULT_RUNS_ROOT_OVERRIDE
            cd = make_case_dir("t26")
            runs_26 = cd / "runs_26_empty"
            w1 = cd / "w1"
            tf1 = write_task_cfg(cd, "ck1", {})
            wf = write_wave(
                cd,
                {
                    "name": "t26_check",
                    "max_parallel": 2,
                    "tasks": [task_spec("ck1", w1, tf1, role="agy", write=True)],
                },
            )

            # 1) check_wave must not create runs_root or invoke subprocesses
            orig_run = subprocess.run
            orig_popen = subprocess.Popen
            saved_q_ov = _DEFAULT_QUOTA_CHECKER_OVERRIDE
            saved_r_ov = _DEFAULT_RUNS_ROOT_OVERRIDE

            def forbid(*_args, **_kwargs):
                raise AssertionError("subprocess called during check_wave")

            subprocess.run = forbid
            subprocess.Popen = forbid
            try:
                code_ok, txt_ok, pf_ok = check_wave(
                    wf,
                    runs_root=runs_26,
                    quota_checker=lambda: parse_agy_usage(
                        "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                    ),
                )
                code_no_wf, txt_no_wf, _pf_no_wf = check_wave(
                    None,
                    runs_root=runs_26,
                    quota_checker=lambda: _unknown_agy_quota("离线模拟"),
                )

                # Real CLI main(["check"]) across all quota states
                _DEFAULT_RUNS_ROOT_OVERRIDE = runs_26
                cli_cases = (
                    (
                        "weekly_zero",
                        lambda: parse_agy_usage(
                            "Gemini Models\tWeekly Limit Remaining\t0%\t2030-01-17T12:00:00Z\n"
                            "Gemini Models\tFive Hour Limit Remaining\t34%\t2030-01-12T12:00:00Z\n"
                        ),
                        1,
                    ),
                    (
                        "weekly_disabled",
                        lambda: parse_agy_usage(
                            "Gemini Models\tWeekly Limit Remaining\tdisabled\t\n"
                            "Gemini Models\tFive Hour Limit Remaining\t34%\t2030-01-12T12:00:00Z\n"
                        ),
                        1,
                    ),
                    (
                        "five_hour_zero",
                        lambda: parse_agy_usage(
                            "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                            "Gemini Models\tFive Hour Limit Remaining\t0%\t2030-01-12T12:00:00Z\n"
                        ),
                        1,
                    ),
                    (
                        "five_hour_disabled",
                        lambda: parse_agy_usage(
                            "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                            "Gemini Models\tFive Hour Limit Remaining\tdisabled\t\n"
                        ),
                        1,
                    ),
                    (
                        "unknown",
                        lambda: _unknown_agy_quota("离线模拟查不到"),
                        1,
                    ),
                    (
                        "both_ok",
                        lambda: parse_agy_usage(
                            "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                            "Gemini Models\tFive Hour Limit Remaining\t34%\t2030-01-12T12:00:00Z\n"
                        ),
                        0,
                    ),
                )
                for cname, qfn, expect_code in cli_cases:
                    _DEFAULT_QUOTA_CHECKER_OVERRIDE = qfn
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        cli_code = main(["check"])
                    cli_out = buf.getvalue()
                    assert cli_code == expect_code, (
                        f"main(['check']) {cname}: expected {expect_code}, got {cli_code}\n{cli_out}"
                    )
                    assert len(cli_out.strip().splitlines()) <= MAX_CHECK_LINES, (
                        f"main(['check']) {cname} exceeded {MAX_CHECK_LINES} lines"
                    )
            finally:
                subprocess.run = orig_run
                subprocess.Popen = orig_popen
                _DEFAULT_QUOTA_CHECKER_OVERRIDE = saved_q_ov
                _DEFAULT_RUNS_ROOT_OVERRIDE = saved_r_ov

            assert code_ok == 0 and not runs_26.exists(), "check_wave created runs_root!"
            assert len(txt_ok.splitlines()) <= MAX_CHECK_LINES
            assert "通过" in txt_ok and pf_ok["agy_mode"] == "allow"
            assert code_no_wf == 1 and len(txt_no_wf.splitlines()) <= MAX_CHECK_LINES
            assert "查不到" in txt_no_wf

            # 2) Conflict + low quota + many conflicts stress test -> still <= 15 lines
            runs_26.mkdir(parents=True, exist_ok=True)
            many_tasks = []
            active_tasks = []
            for i in range(20):
                d = cd / f"conf_d{i:02d}"
                d.mkdir(parents=True, exist_ok=True)
                tf_i = write_task_cfg(cd, f"c{i:02d}", {})
                many_tasks.append(task_spec(f"c{i:02d}", d, tf_i, role="agy", write=True))
                active_tasks.append(
                    {"id": f"o{i:02d}", "dir": str(d), "write": True, "goal": None, "status": "running"}
                )
            act_dir = runs_26 / "20261212_110000_busy"
            act_dir.mkdir(parents=True, exist_ok=True)
            (act_dir / "state.json").write_text(
                json.dumps(
                    {"name": "busy", "pid": 8888, "finished_at": None, "tasks": active_tasks},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            wf_many = write_wave(cd / "many", {"name": "t26_many", "max_parallel": 2, "tasks": many_tasks})
            code_bad, txt_bad, pf_bad = check_wave(
                wf_many,
                runs_root=runs_26,
                quota_checker=lambda: parse_agy_usage(
                    "Gemini Models\tWeekly Limit Remaining\t0%\t2030-01-17T12:00:00Z\n"
                ),
                pid_alive_fn=lambda pid: pid == 8888,
            )
            assert code_bad == 1 and pf_bad["dir_conflict"] is True
            assert len(txt_bad.splitlines()) <= MAX_CHECK_LINES, (
                f"check output exceeded {MAX_CHECK_LINES} lines: {len(txt_bad.splitlines())}"
            )
            assert "拒绝开跑" in txt_bad and "不足" in txt_bad

        def test_27_decision_ready_summary_lifecycle_and_reasons() -> None:
            cd = make_case_dir("t27")
            w_ok = cd / "w_ok"
            w_err = cd / "w_err"
            w_sk = cd / "w_sk"
            tf_ok = write_task_cfg(cd, "s_ok", {"stdout": "OK_HIDDEN_BODY_27"})
            tf_err = write_task_cfg(cd, "s_err", {"exit_code": 2, "stdout": "FATAL_ROOT_CAUSE_27"})
            tf_sk = write_task_cfg(cd, "s_sk", {})
            wf = write_wave(
                cd,
                {
                    "name": "t27_sum",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec("s_ok", w_ok, tf_ok),
                        task_spec("s_err", w_err, tf_err),
                        task_spec("s_sk", w_sk, tf_sk, after=["s_err"]),
                    ],
                },
            )
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1 and st is not None
            for t in st["tasks"]:
                assert t["terminal"] is True and t["will_auto_retry_or_fix"] is False
            assert "终态·不再重试/返工" in summary
            assert "原因:" in summary and "FATAL_ROOT_CAUSE_27" in summary
            assert "前置任务未通过: s_err" in summary
            assert "OK_HIDDEN_BODY_27" not in summary
            assert len(summary.splitlines()) <= MAX_SUMMARY_LINES

            def wait_file(path: Path, timeout: float = 8.0) -> None:
                deadline = time.monotonic() + timeout
                while not path.exists():
                    if time.monotonic() > deadline:
                        raise AssertionError(f"timed out waiting for {path}")
                    time.sleep(0.02)

            def read_live_state(runs_sub: Path) -> Dict[str, Any]:
                deadline = time.monotonic() + 5.0
                while True:
                    if runs_sub.is_dir():
                        dirs = [
                            d
                            for d in runs_sub.iterdir()
                            if d.is_dir() and (d / "state.json").is_file()
                        ]
                        if len(dirs) == 1:
                            try:
                                return json.loads(
                                    (dirs[0] / "state.json").read_text(encoding="utf-8")
                                )
                            except (OSError, json.JSONDecodeError):
                                pass
                    if time.monotonic() > deadline:
                        raise AssertionError(f"failed to read live state.json under {runs_sub}")
                    time.sleep(0.02)

            # Live 1: fix_rounds=2, accept=[], retry=0 -> will_auto_retry_or_fix MUST be False
            cd1 = cd / "live_no_accept"
            runs1 = cd1 / "runs"
            r1_flag = cd1 / "ready.flag"
            g1_flag = cd1 / "gate.flag"
            tf1 = write_task_cfg(cd1, "na1", {"ready_file": str(r1_flag), "gate_file": str(g1_flag)})
            wf1 = write_wave(
                cd1,
                {
                    "name": "t27_live_na",
                    "max_parallel": 1,
                    "tasks": [task_spec("na1", cd1 / "w", tf1, retry=0, fix_rounds=2, accept=[])],
                },
            )
            res1: Dict[str, Any] = {}

            def _run1() -> None:
                res1["out"] = run_wave(wf1, fake_team, runs_root=runs1)

            th1 = threading.Thread(target=_run1)
            th1.start()
            try:
                wait_file(r1_flag)
                snap1 = read_live_state(runs1)
                t1 = snap1["tasks"][0]
                assert t1["status"] == "running" and t1["terminal"] is False
                assert t1["will_auto_retry_or_fix"] is False, (
                    f"fix_rounds>0 without accept should not report auto fix: {t1}"
                )
                s1_txt = format_summary(snap1)
                assert "非终态·进行中(无自动重试/返工)" in s1_txt
                assert "非终态·可自动重试/返工" not in s1_txt
            finally:
                g1_flag.write_text("go", encoding="utf-8")
                th1.join(timeout=10.0)
            assert res1["out"][0] == 0

            # Live 2: retry=1 -> attempt 1 True, attempt 2 False
            cd2 = cd / "live_retry"
            runs2 = cd2 / "runs"
            tf2 = write_task_cfg(
                cd2,
                "rt1",
                {
                    "fail_times": 1,
                    "ready_file": str(cd2 / "ready_{attempt}.flag"),
                    "gate_file": str(cd2 / "gate_{attempt}.flag"),
                },
            )
            wf2 = write_wave(
                cd2,
                {
                    "name": "t27_live_rt",
                    "max_parallel": 1,
                    "tasks": [task_spec("rt1", cd2 / "w", tf2, retry=1)],
                },
            )
            res2: Dict[str, Any] = {}

            def _run2() -> None:
                res2["out"] = run_wave(wf2, fake_team, runs_root=runs2)

            th2 = threading.Thread(target=_run2)
            th2.start()
            try:
                wait_file(cd2 / "ready_1.flag")
                snap2a = read_live_state(runs2)
                t2a = snap2a["tasks"][0]
                assert t2a["status"] == "running" and t2a["current_attempt"] == 1
                assert t2a["will_auto_retry_or_fix"] is True
                assert "非终态·可自动重试/返工" in format_summary(snap2a)

                (cd2 / "gate_1.flag").write_text("go", encoding="utf-8")
                wait_file(cd2 / "ready_2.flag")
                snap2b = read_live_state(runs2)
                t2b = snap2b["tasks"][0]
                assert t2b["status"] == "running" and t2b["current_attempt"] == 2
                assert t2b["will_auto_retry_or_fix"] is False
                assert "非终态·进行中(无自动重试/返工)" in format_summary(snap2b)
                assert "非终态·可自动重试/返工" not in format_summary(snap2b)
            finally:
                (cd2 / "gate_1.flag").write_text("go", encoding="utf-8")
                (cd2 / "gate_2.flag").write_text("go", encoding="utf-8")
                th2.join(timeout=10.0)
            assert res2["out"][0] == 0

            # Live 3: fix_rounds=1 + accept -> formal True, fix1 (last round) False
            cd3 = cd / "live_fix"
            runs3 = cd3 / "runs"
            w3 = cd3 / "w"
            w3.mkdir(parents=True, exist_ok=True)
            (w3 / "fixed.flag").write_text("no", encoding="utf-8")
            r3_main = cd3 / "ready_main.flag"
            g3_main = cd3 / "gate_main.flag"
            r3_fix = cd3 / "ready_fix1.flag"
            g3_fix = cd3 / "gate_fix1.flag"
            tf3 = write_task_cfg(cd3, "fx1", {"ready_file": str(r3_main), "gate_file": str(g3_main)})
            write_helper_cfg(
                w3,
                {
                    "fix": {
                        "1": {
                            "ready_file": str(r3_fix),
                            "gate_file": str(g3_fix),
                            "write_files": {"fixed.flag": "yes"},
                        }
                    }
                },
            )
            acc3 = (
                "import pathlib, sys; "
                "sys.exit(0 if pathlib.Path('fixed.flag').read_text(encoding='utf-8').strip() == 'yes' else 1)"
            )
            wf3 = write_wave(
                cd3,
                {
                    "name": "t27_live_fx",
                    "max_parallel": 1,
                    "tasks": [
                        task_spec(
                            "fx1",
                            w3,
                            tf3,
                            write=True,
                            retry=0,
                            fix_rounds=1,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", acc3],
                                    "cwd": str(w3),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        )
                    ],
                },
            )
            res3: Dict[str, Any] = {}

            def _run3() -> None:
                res3["out"] = run_wave(wf3, fake_team, runs_root=runs3)

            th3 = threading.Thread(target=_run3)
            th3.start()
            try:
                wait_file(r3_main)
                snap3a = read_live_state(runs3)
                t3a = snap3a["tasks"][0]
                assert t3a["status"] == "running" and t3a["fix_rounds_used"] == 0
                assert t3a["will_auto_retry_or_fix"] is True
                assert "非终态·可自动重试/返工" in format_summary(snap3a)

                g3_main.write_text("go", encoding="utf-8")
                wait_file(r3_fix)
                snap3b = read_live_state(runs3)
                t3b = snap3b["tasks"][0]
                assert t3b["status"] == "running" and t3b["fix_rounds_used"] == 1
                assert t3b["phase"] == "fix1"
                assert t3b["will_auto_retry_or_fix"] is False
                assert "非终态·进行中(无自动重试/返工)" in format_summary(snap3b)
                assert "非终态·可自动重试/返工" not in format_summary(snap3b)
            finally:
                g3_main.write_text("go", encoding="utf-8")
                g3_fix.write_text("go", encoding="utf-8")
                th3.join(timeout=10.0)
            assert res3["out"][0] == 0

            # Live 4: billing 402 stop makes another running task with retry+fix report False
            cd4 = cd / "live_402"
            runs4 = cd4 / "runs"
            r4_slow = cd4 / "ready_slow.flag"
            g4_slow = cd4 / "gate_slow.flag"
            tf4_bad = write_task_cfg(cd4, "b402", {"emit_402": True, "exit_code": 1})
            tf4_slow = write_task_cfg(
                cd4, "bslow", {"ready_file": str(r4_slow), "gate_file": str(g4_slow)}
            )
            wf4 = write_wave(
                cd4,
                {
                    "name": "t27_live_402",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec("b402", cd4 / "w1", tf4_bad),
                        task_spec(
                            "bslow",
                            cd4 / "w2",
                            tf4_slow,
                            retry=2,
                            fix_rounds=2,
                            accept=[
                                {
                                    "cmd": [sys.executable, "-c", "print('ok')"],
                                    "cwd": str(cd4 / "w2"),
                                    "timeout": 30,
                                    "expect_exit": 0,
                                }
                            ],
                        ),
                    ],
                },
            )
            res4: Dict[str, Any] = {}

            def _run4() -> None:
                res4["out"] = run_wave(wf4, fake_team, runs_root=runs4)

            th4 = threading.Thread(target=_run4)
            th4.start()
            try:
                wait_file(r4_slow)
                deadline4 = time.monotonic() + 8.0
                snap4 = None
                while time.monotonic() < deadline4:
                    cand = read_live_state(runs4)
                    if cand.get("stopped_by_402"):
                        snap4 = cand
                        break
                    time.sleep(0.03)
                assert snap4 is not None, "stopped_by_402 did not persist to live state.json"
                slow_st = next(t for t in snap4["tasks"] if t["id"] == "bslow")
                assert slow_st["status"] == "running" and slow_st["terminal"] is False
                assert slow_st["will_auto_retry_or_fix"] is False
                s4_txt = format_summary(snap4)
                assert "非终态·欠费已停(不再重试/返工)" in s4_txt
                assert "非终态·可自动重试/返工" not in s4_txt
            finally:
                g4_slow.write_text("go", encoding="utf-8")
                th4.join(timeout=10.0)
            assert res4["out"][0] == 1

            # Goal mode plan failure reports real attempts (not 0)
            cd5 = cd / "goal_fail_attempts"
            w5 = cd5 / "w"
            write_helper_cfg(
                w5,
                {"plan": {"fail_times": 5, "fail_exit_code": 1, "write_auto": False}},
            )
            wf5 = write_wave(
                cd5,
                {
                    "name": "t27_goal_att",
                    "max_parallel": 1,
                    "tasks": [
                        task_spec("gf_err", w5, None, write=True, goal="写任务书失败测 attempts", retry=1)
                    ],
                },
            )
            code5, _sum5, _rd5, st5 = run_wave(wf5, fake_team, runs_root=wave_runs_tmp)
            assert code5 == 1 and st5 is not None
            assert st5["tasks"][0]["attempts"] == 2, (
                f"goal plan failure should report attempts=2, got {st5['tasks'][0]['attempts']}"
            )

            # Stress: 45 tasks (35 failed) & 65 tasks (with skipped after ok) both <= 60 lines
            for total_n, fail_n, skip_n in ((45, 35, 0), (65, 5, 5)):
                big_tasks = []
                ok_n = total_n - fail_n - skip_n
                for i in range(1, total_n + 1):
                    if i <= fail_n:
                        st_s, err_s = "error", f"err_msg_{i:02d}"
                    elif i <= fail_n + ok_n:
                        st_s, err_s = "ok", None
                    else:
                        st_s, err_s = "skipped", f"skip_reason_{i:02d}"
                    big_tasks.append(
                        {
                            "id": f"bt{i:02d}",
                            "role": "codex",
                            "status": st_s,
                            "retry": 0,
                            "attempts": 1 if st_s != "skipped" else 0,
                            "fix_rounds": 0,
                            "fix_rounds_used": 0,
                            "seconds": 1.0 if st_s != "skipped" else None,
                            "tokens": 10 if st_s != "skipped" else None,
                            "error": err_s,
                            "_summary_tail": [f"tail_line_{i:02d}"] if st_s == "error" else [],
                        }
                    )
                big_state = {
                    "name": f"big_{total_n}",
                    "elapsed_seconds": 9.9,
                    "stopped_by_402": False,
                    "total_tokens": (total_n - skip_n) * 10,
                    "counts": {
                        "pending": 0,
                        "running": 0,
                        "ok": ok_n,
                        "accept_fail": 0,
                        "stuck": 0,
                        "error": fail_n,
                        "timeout": 0,
                        "skipped": skip_n,
                    },
                    "tasks": big_tasks,
                }
                big_sum = format_summary(big_state)
                assert len(big_sum.splitlines()) <= MAX_SUMMARY_LINES, (
                    f"big_{total_n} exceeded {MAX_SUMMARY_LINES}: {len(big_sum.splitlines())}"
                )
                assert "原因: err_msg_01" in big_sum, f"big_{total_n} missing inline reason"
                if skip_n:
                    assert f"bt{total_n:02d}" in big_sum, (
                        f"skipped task bt{total_n:02d} should be prioritized over ok in truncation"
                    )
                    assert f"skip_reason_{total_n:02d}" in big_sum

        def test_28_preflight_five_hour_quota_denies_agy() -> None:
            cd = make_case_dir("t28")
            for mode_name, raw_usage in (
                (
                    "fh_zero",
                    "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                    "Gemini Models\tFive Hour Limit Remaining\t0%\t2030-01-12T12:00:00Z\n",
                ),
                (
                    "fh_disabled",
                    "Gemini Models\tWeekly Limit Remaining\t27%\t2030-01-17T12:00:00Z\n"
                    "Gemini Models\tFive Hour Limit Remaining\tdisabled\t\n",
                ),
            ):
                sub_cd = cd / mode_name
                sub_cd.mkdir(parents=True, exist_ok=True)
                ev_dir = sub_cd / "events"
                tf_a = write_task_cfg(sub_cd, "a1", {"event_dir": str(ev_dir)})
                tf_c = write_task_cfg(sub_cd, "c1", {"event_dir": str(ev_dir)})
                wf = write_wave(
                    sub_cd,
                    {
                        "name": f"t28_{mode_name}",
                        "max_parallel": 2,
                        "tasks": [
                            task_spec("a1", sub_cd / "wa1", tf_a, role="agy"),
                            task_spec("c1", sub_cd / "wc1", tf_c, role="codex"),
                        ],
                    },
                )
                qfn = lambda u=raw_usage: parse_agy_usage(u)
                ck_code, ck_txt, ck_pf = check_wave(
                    wf, runs_root=sub_cd / "empty_runs", quota_checker=qfn
                )
                assert ck_code == 1 and ck_pf["agy_mode"] == "deny"
                assert "5 小时" in ck_txt

                code, _summary, _rd, st = run_wave(
                    wf, fake_team, runs_root=wave_runs_tmp, quota_checker=qfn
                )
                assert code == 1 and st is not None
                by_id = {t["id"]: t for t in st["tasks"]}
                assert by_id["a1"]["status"] == "skipped"
                assert "5 小时" in (by_id["a1"]["error"] or "")
                assert by_id["c1"]["status"] == "ok"
                assert {ev["tag"] for ev in _read_events(ev_dir)} == {"c1"}

        def test_29_unknown_quota_limit_1_picks_executable_agy() -> None:
            cd = make_case_dir("t29")
            q_unk = lambda: _unknown_agy_quota("模拟查不到额度")

            # Case 1: [agy_b(after=[agy_a]), agy_a] -> must pick agy_a
            c1 = cd / "case1"
            ev1 = c1 / "events"
            wf1 = write_wave(
                c1,
                {
                    "name": "t29_c1",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "agy_b",
                            c1 / "wb",
                            write_task_cfg(c1, "agy_b", {"event_dir": str(ev1)}),
                            role="agy",
                            after=["agy_a"],
                        ),
                        task_spec(
                            "agy_a",
                            c1 / "wa",
                            write_task_cfg(c1, "agy_a", {"event_dir": str(ev1)}),
                            role="agy",
                        ),
                    ],
                },
            )
            code1, _sum1, _rd1, st1 = run_wave(
                wf1, fake_team, runs_root=wave_runs_tmp, quota_checker=q_unk
            )
            assert code1 == 1 and st1 is not None
            assert st1["preflight"]["allowed_agy_tasks"] == ["agy_a"]
            by1 = {t["id"]: t["status"] for t in st1["tasks"]}
            assert by1 == {"agy_b": "skipped", "agy_a": "ok"}, f"case1 wrong: {by1}"
            assert {ev["tag"] for ev in _read_events(ev1)} == {"agy_a"}

            # Case 2: [agy_c(after=[cx]), cx(after=[agy_a]), agy_a] -> must pick agy_a (transitive)
            c2 = cd / "case2"
            ev2 = c2 / "events"
            wf2 = write_wave(
                c2,
                {
                    "name": "t29_c2",
                    "max_parallel": 2,
                    "tasks": [
                        task_spec(
                            "agy_c",
                            c2 / "wc",
                            write_task_cfg(c2, "agy_c", {"event_dir": str(ev2)}),
                            role="agy",
                            after=["cx"],
                        ),
                        task_spec(
                            "cx",
                            c2 / "wcx",
                            write_task_cfg(c2, "cx", {"event_dir": str(ev2)}),
                            role="codex",
                            after=["agy_a"],
                        ),
                        task_spec(
                            "agy_a",
                            c2 / "wa",
                            write_task_cfg(c2, "agy_a", {"event_dir": str(ev2)}),
                            role="agy",
                        ),
                    ],
                },
            )
            code2, _sum2, _rd2, st2 = run_wave(
                wf2, fake_team, runs_root=wave_runs_tmp, quota_checker=q_unk
            )
            assert code2 == 1 and st2 is not None
            assert st2["preflight"]["allowed_agy_tasks"] == ["agy_a"]
            by2 = {t["id"]: t["status"] for t in st2["tasks"]}
            assert by2 == {"agy_c": "skipped", "cx": "ok", "agy_a": "ok"}, f"case2 wrong: {by2}"
            assert {ev["tag"] for ev in _read_events(ev2)} == {"agy_a", "cx"}

        def test_30_pid_reuse_allowed_unverified_live_pid_blocks() -> None:
            cd = make_case_dir("t30")
            runs_30 = cd / "runs_30"
            shared = cd / "shared"
            shared.mkdir(parents=True, exist_ok=True)
            act_dir = runs_30 / "20261212_120000_stale_reused"
            act_dir.mkdir(parents=True, exist_ok=True)
            saved_ct = 1700000000.0
            (act_dir / "state.json").write_text(
                json.dumps(
                    {
                        "name": "stale_reused",
                        "pid": 55555,
                        "pid_create_time": saved_ct,
                        "finished_at": None,
                        "tasks": [
                            {
                                "id": "old1",
                                "dir": str(shared),
                                "norm_dir": _norm_dir(str(shared)),
                                "write": True,
                                "goal": None,
                                "status": "running",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            tf = write_task_cfg(cd, "n1", {})
            wf = write_wave(
                cd,
                {
                    "name": "t30_new",
                    "max_parallel": 1,
                    "tasks": [task_spec("n1", shared, tf, write=True)],
                },
            )

            # 1) PID reused (create_time mismatch) -> ignored, wave runs ok
            c_reused, _o1, _r1, st1 = run_wave(
                wf,
                fake_team,
                runs_root=runs_30,
                pid_alive_fn=lambda pid: pid == 55555,
                pid_create_time_fn=lambda pid: saved_ct + 9999.0 if pid == 55555 else None,
            )
            assert c_reused == 0 and st1 is not None and st1["counts"]["ok"] == 1
            assert isinstance(st1.get("pid_create_time"), float)

            # 2) Inaccessible creation time -> conflict until death or verified cleanup
            c_none, _o2, _r2, st2 = run_wave(
                wf,
                fake_team,
                runs_root=runs_30,
                pid_alive_fn=lambda pid: pid == 55555,
                pid_create_time_fn=lambda _pid: None,
            )
            assert c_none == 1 and _r2 is None and st2 is None
            assert "进程创建时间无法核实" in _o2 and "stale_reused" in _o2 and "state.json" in _o2
            assert not _scan_active_waves(runs_30, pid_alive_fn=lambda _pid: False)

            # 3) Matching create_time -> genuine conflict, rejected
            c_match, out_match, rd_match, st_match = run_wave(
                wf,
                fake_team,
                runs_root=runs_30,
                pid_alive_fn=lambda pid: pid == 55555,
                pid_create_time_fn=lambda pid: saved_ct + 0.5 if pid == 55555 else None,
            )
            assert c_match == 1 and rd_match is None and st_match is None
            assert "拒绝开跑" in out_match and "stale_reused" in out_match

        def test_31_parent_child_dir_conflict_and_cwd_independence() -> None:
            cd = make_case_dir("t31")
            dir_a = cd / "proj_a"
            dir_sub = dir_a / "sub"
            dir_sub2 = dir_a / "sub2"
            dir_ab = cd / "proj_ab"
            for d in (dir_a, dir_sub, dir_sub2, dir_ab):
                d.mkdir(parents=True, exist_ok=True)

            # 1) Cross-wave parent vs child bidirectional conflict; sibling/prefix no conflict
            runs_p = cd / "runs_parent"
            act_p = runs_p / "20261212_130000_act_parent"
            act_p.mkdir(parents=True, exist_ok=True)
            (act_p / "state.json").write_text(
                json.dumps(
                    {
                        "name": "act_parent",
                        "pid": 61111,
                        "finished_at": None,
                        "tasks": [
                            {
                                "id": "p1",
                                "dir": str(dir_a),
                                "norm_dir": _norm_dir(str(dir_a)),
                                "write": True,
                                "goal": None,
                                "status": "running",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            wf_child = write_wave(
                cd / "w_child",
                {
                    "name": "t31_child",
                    "max_parallel": 1,
                    "tasks": [task_spec("ch1", dir_sub, write_task_cfg(cd, "ch1", {}), write=True)],
                },
            )
            c1, out1, rd1, _ = run_wave(
                wf_child, fake_team, runs_root=runs_p, pid_alive_fn=lambda pid: pid == 61111
            )
            assert c1 == 1 and rd1 is None and "拒绝开跑" in out1 and "<->" in out1

            wf_ab = write_wave(
                cd / "w_ab",
                {
                    "name": "t31_ab",
                    "max_parallel": 1,
                    "tasks": [task_spec("ab1", dir_ab, write_task_cfg(cd, "ab1", {}), write=True)],
                },
            )
            c_ab, _o_ab, _rd_ab, st_ab = run_wave(
                wf_ab, fake_team, runs_root=runs_p, pid_alive_fn=lambda pid: pid == 61111
            )
            assert c_ab == 0 and st_ab is not None and st_ab["counts"]["ok"] == 1

            # Child active -> parent rejected, sibling sub2 allowed
            runs_c = cd / "runs_child"
            act_c = runs_c / "20261212_130001_act_child"
            act_c.mkdir(parents=True, exist_ok=True)
            (act_c / "state.json").write_text(
                json.dumps(
                    {
                        "name": "act_child",
                        "pid": 62222,
                        "finished_at": None,
                        "tasks": [
                            {
                                "id": "c1",
                                "dir": str(dir_sub),
                                "norm_dir": _norm_dir(str(dir_sub)),
                                "write": True,
                                "goal": None,
                                "status": "running",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            wf_parent = write_wave(
                cd / "w_parent",
                {
                    "name": "t31_parent",
                    "max_parallel": 1,
                    "tasks": [task_spec("pa1", dir_a, write_task_cfg(cd, "pa1", {}), write=True)],
                },
            )
            c2, out2, rd2, _ = run_wave(
                wf_parent, fake_team, runs_root=runs_c, pid_alive_fn=lambda pid: pid == 62222
            )
            assert c2 == 1 and rd2 is None and "拒绝开跑" in out2

            wf_sib = write_wave(
                cd / "w_sib",
                {
                    "name": "t31_sib",
                    "max_parallel": 1,
                    "tasks": [task_spec("sb1", dir_sub2, write_task_cfg(cd, "sb1", {}), write=True)],
                },
            )
            c_sib, _o_sib, _rd_sib, st_sib = run_wave(
                wf_sib, fake_team, runs_root=runs_c, pid_alive_fn=lambda pid: pid == 62222
            )
            assert c_sib == 0 and st_sib is not None and st_sib["counts"]["ok"] == 1

            # 2) Intra-wave parent vs child write tasks serialized (peak == 1)
            ev_dir = cd / "events_intra"
            wf_intra = write_wave(
                cd / "w_intra",
                {
                    "name": "t31_intra",
                    "max_parallel": 4,
                    "tasks": [
                        task_spec(
                            "wp",
                            dir_a,
                            write_task_cfg(cd, "wp", {"sleep": 0.35, "event_dir": str(ev_dir)}),
                            write=True,
                        ),
                        task_spec(
                            "wc",
                            dir_sub,
                            write_task_cfg(cd, "wc", {"sleep": 0.35, "event_dir": str(ev_dir)}),
                            write=True,
                        ),
                    ],
                },
            )
            c_in, _o_in, _rd_in, st_in = run_wave(wf_intra, fake_team, runs_root=wave_runs_tmp)
            assert c_in == 0 and st_in is not None and st_in["counts"]["ok"] == 2
            assert _peak_concurrency(_read_events(ev_dir)) == 1

            # 3) Relative dir in active state.json still detected after os.chdir elsewhere
            runs_rel = cd / "runs_rel"
            act_rel = runs_rel / "20261212_130002_act_rel"
            act_rel.mkdir(parents=True, exist_ok=True)
            other_cwd = cd / "elsewhere"
            other_cwd.mkdir(parents=True, exist_ok=True)
            (act_rel / "state.json").write_text(
                json.dumps(
                    {
                        "name": "act_rel",
                        "pid": 63333,
                        "cwd": str(cd),
                        "finished_at": None,
                        "tasks": [
                            {
                                "id": "r1",
                                "dir": "proj_a",
                                "write": True,
                                "goal": None,
                                "status": "running",
                            }
                        ],
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            orig_cwd = os.getcwd()
            os.chdir(str(other_cwd))
            try:
                ck_rel, txt_rel, pf_rel = check_wave(
                    wf_child, runs_root=runs_rel, pid_alive_fn=lambda pid: pid == 63333
                )
            finally:
                os.chdir(orig_cwd)
            assert ck_rel == 1 and pf_rel["dir_conflict"] is True and "act_rel" in txt_rel

        def test_32_billing_402_only_on_real_failure() -> None:
            cd = make_case_dir("t32")

            # 1) Success tasks mentioning HTTP 402 & 欠费 in stdout and log.txt MUST NOT trigger halt
            c1 = cd / "ok_mentions"
            tf_ok1 = write_task_cfg(
                c1,
                "ok_s",
                {
                    "exit_code": 0,
                    "meta_status": "SUCCESS",
                    "stdout": "分析完成: 修复 HTTP 402 Payment Required 与 欠费 误判",
                    "log_txt": "HTTP 402 Payment Required\n讨论欠费与余额不足\n",
                },
            )
            tf_ok2 = write_task_cfg(
                c1,
                "ok_o",
                {
                    "exit_code": 0,
                    "meta_status": "ok",
                    "stdout": "status=402 payment required 欠费",
                    "log_txt": "HTTP/1.1 402 Payment Required\n",
                },
            )
            tf_next = write_task_cfg(c1, "ok_next", {"exit_code": 0, "stdout": "ran fine"})
            wf1 = write_wave(
                c1,
                {
                    "name": "t32_ok_402_text",
                    "max_parallel": 1,
                    "tasks": [
                        task_spec("ok_s", c1 / "w1", tf_ok1),
                        task_spec("ok_o", c1 / "w2", tf_ok2),
                        task_spec("ok_next", c1 / "w3", tf_next, after=["ok_s", "ok_o"]),
                    ],
                },
            )
            code1, sum1, _rd1, st1 = run_wave(wf1, fake_team, runs_root=wave_runs_tmp)
            assert code1 == 0 and st1 is not None, f"success mentioning 402 failed: {sum1}"
            assert st1["stopped_by_402"] is False
            assert "欠费,已停" not in sum1
            assert st1["counts"]["ok"] == 3

            # 2) Real failure (meta.empty=True + HTTP 402 in log.txt tail) MUST halt wave
            c2 = cd / "real_402"
            tf_e1 = write_task_cfg(
                c2,
                "e1",
                {
                    "exit_code": 0,
                    "meta_status": "ok",
                    "meta_empty": True,
                    "stdout": "[没有输出,看留档目录里的 log.txt。402=欠费,请停止派活]",
                    "log_txt": "request failed\nHTTP/1.1 402 Payment Required\n",
                },
            )
            tf_e2 = write_task_cfg(c2, "e2", {"exit_code": 0})
            wf2 = write_wave(
                c2,
                {
                    "name": "t32_real_402",
                    "max_parallel": 1,
                    "tasks": [
                        task_spec("e1", c2 / "w1", tf_e1),
                        task_spec("e2", c2 / "w2", tf_e2),
                    ],
                },
            )
            code2, sum2, _rd2, st2 = run_wave(wf2, fake_team, runs_root=wave_runs_tmp)
            assert code2 == 1 and st2 is not None
            assert st2["stopped_by_402"] is True
            by2 = {t["id"]: t["status"] for t in st2["tasks"]}
            assert by2 == {"e1": "error", "e2": "skipped"}
            assert "欠费,已停" in sum2

            # 3) Ordinary failure mentioning Chinese 欠费/余额不足 only MUST NOT halt wave
            c3 = cd / "plain_fail_cn"
            tf_f1 = write_task_cfg(
                c3,
                "f1",
                {
                    "exit_code": 1,
                    "meta_status": "error",
                    "stdout": "单测断言失败: 欠费文案与余额不足提示不匹配",
                    "log_txt": "AssertionError: 欠费文案不对\n",
                },
            )
            tf_f2 = write_task_cfg(c3, "f2", {"exit_code": 0, "stdout": "second task ok"})
            wf3 = write_wave(
                c3,
                {
                    "name": "t32_plain_fail",
                    "max_parallel": 1,
                    "tasks": [
                        task_spec("f1", c3 / "w1", tf_f1),
                        task_spec("f2", c3 / "w2", tf_f2),
                    ],
                },
            )
            code3, sum3, _rd3, st3 = run_wave(wf3, fake_team, runs_root=wave_runs_tmp)
            assert code3 == 1 and st3 is not None
            assert st3["stopped_by_402"] is False, f"plain failure falsely halted wave: {sum3}"
            by3 = {t["id"]: t["status"] for t in st3["tasks"]}
            assert by3 == {"f1": "error", "f2": "ok"}, f"f2 should still run: {by3}"

        def test_33_meta_status_success_accepted() -> None:
            cd = make_case_dir("t33")
            tasks = []
            for tid, m_st in (("m_upper", "SUCCESS"), ("m_ok_up", "OK"), ("m_lower", "success")):
                tf = write_task_cfg(
                    cd,
                    tid,
                    {"exit_code": 0, "meta_status": m_st, "meta_empty": False, "stdout": f"done {tid}"},
                )
                tasks.append(task_spec(tid, cd / f"w_{tid}", tf))
            wf = write_wave(cd, {"name": "t33_meta_success", "max_parallel": 3, "tasks": tasks})
            code, summary, _rd, st = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 0 and st is not None, f"SUCCESS meta.status should pass: {summary}"
            assert st["counts"]["ok"] == 3
            assert all(t["status"] == "ok" for t in st["tasks"])
            assert "成功=3" in summary.splitlines()[0]

        def test_34_selftest_tmp_isolation() -> None:
            from selftest_tmp import check_cleanup
            assert tmp_root.parent == Path(tempfile.gettempdir()).resolve()
            assert tmp_root.parent != WAVE_HOME
            assert not list(WAVE_HOME.glob(".wave-selftest-*"))
            check_cleanup(".wave-selftest-")
            real_runs = WAVE_HOME / "wave_runs"
            assert not _dirs_overlap(_norm_dir(str(tmp_root)), _norm_dir(str(real_runs))), (
                f"selftest tmp_root {tmp_root} must not be under {real_runs}"
            )

        def test_39_team_ask_wrapper_exit_zero_with_helper_402() -> None:
            cd = make_case_dir("t39")
            bad = write_task_cfg(cd, "bad", {"exit_code": 0, "meta_status": "error",
                "meta_exit": 402, "stdout": "[没有输出,看留档目录里的 log.txt。402=欠费,请停止派活]",
                "log_txt": "wrapper: starting request\nrequest failed\nHTTP/1.1 402 Payment Required\nwrapper: done\n"})
            good = write_task_cfg(cd, "good", {})
            wf = write_wave(cd, {"name": "t39", "max_parallel": 1, "tasks": [
                task_spec("bad", cd, bad), task_spec("good", cd, good),
            ]})
            code, _, _, state = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1 and state and state["stopped_by_402"]
            assert state["tasks"][1]["status"] == "skipped"
            bad = write_task_cfg(cd, "bad", {"exit_code": 0, "meta_status": "error", "meta_exit": 1,
                "meta_tool": "dsh", "stdout": "partial output",
                "log_txt": 'Traceback (most recent call last):\n  File "dsh.py", line 1, in <module>\n'
                           'urllib.error.HTTPError: HTTP Error 402: Payment Required\n'})
            code, _, _, state = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1 and state and state["stopped_by_402"]
            assert state["tasks"][1]["status"] == "skipped"

        def test_35_failed_helper_quotes_billing() -> None:
            cd = make_case_dir("t35")
            bad = write_task_cfg(cd, "bad", {"exit_code": 1,
                "meta_tool": "dsh", "stdout": "ERROR: 网络断开；例如 HTTP 402 Payment Required 不是本次错误",
                "log_txt": "本文讨论 payment required 故障\nHTTP/1.1 402 Payment Required\n"})
            good = write_task_cfg(cd, "good", {})
            wf = write_wave(cd, {"name": "t35", "max_parallel": 1, "tasks": [
                task_spec("bad", cd, bad), task_spec("good", cd, good),
            ]})
            code, _, _, state = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
            assert code == 1 and state
            assert not state["stopped_by_402"] and state["counts"]["ok"] == 1

        def test_36_old_state_relative_dir_unknown() -> None:
            cd = make_case_dir("t36")
            root = cd / "old_runs"
            sf = root / "old" / "state.json"
            sf.parent.mkdir(parents=True)
            sf.write_text(json.dumps({"wave_file": str(cd / "configs" / "w.json"), "tasks": [
                {"id": "old", "dir": "relative", "write": True, "status": "running"},
            ]}), encoding="utf-8")
            tf = write_task_cfg(cd, "job", {})
            wf = write_wave(cd, {"name": "t36", "tasks": [task_spec("new", cd, tf, write=True)]})
            code, text, _ = check_wave(wf, runs_root=root)
            assert code == 1 and "写目录无法确定" in text and "缺少可信启动目录" in text

        def test_37_deep_chain_with_unknown_quota() -> None:
            cd = make_case_dir("t37")
            tf = write_task_cfg(cd, "job", {})
            count = sys.getrecursionlimit() + 20
            tasks = [task_spec(f"t{i}", cd, tf, role="codex", after=[f"t{i-1}"] if i else []) for i in range(count)]
            tasks[-1]["role"] = "agy"
            wf = write_wave(cd, {"name": "t37", "tasks": tasks})
            code, _, pf = check_wave(wf, runs_root=cd / "empty", quota_checker=lambda: _unknown_agy_quota("mock"))
            assert code == 1 and pf and not pf["rejected_tasks"]
            assert pf["allowed_agy_tasks"] == [f"t{count-1}"]
            assert len(compute_batches(load_and_validate_wave(wf)["tasks"])) == count

        def test_38_summary_no_event_stream() -> None:
            state = {"name": "report", "counts": {"error": 1}, "tasks": [{"id": "job", "role": "agy", "status": "error",
                "error": "team.py 退出码 1", "_summary_tail": ["ERROR: 网络断开", '{"type":"step_update"}']}]}
            summary = format_summary(state)
            assert "帮手返回 ERROR: 网络断开" in summary and "step_update" not in summary
            assert len(summary.splitlines()) <= 60 and summary.count("网络断开") == 1

        def test_40_readme_summary_and_test_count() -> None:
            readme = (WAVE_HOME / "WAVE_README.md").read_text(encoding="utf-8")
            assert f"运行离线自测（{len(cases)} 项" in readme
            assert "系统临时目录" in readme and "additionalContext" in readme
            report_path = WAVE_HOME / "REPORT.md"
            if report_path.is_file() and (WAVE_HOME / "hook/selftest.py").is_file():
                report = report_path.read_text(encoding="utf-8")
                assert len(report.splitlines()) <= 60 and f"{len(cases)}/{len(cases)}" in report
                assert "additionalContext" in report and "系统临时目录" in report
            summary_doc = readme.split("汇总格式示例：", 1)[1]
            assert "原因:" in summary_doc and "尾巴区" not in summary_doc and "stuck 尾巴]" not in summary_doc

        def test_41_role_billing() -> None:
            case = make_case_dir("t41")
            sep = "\n===== stdout =====\n"
            http = "HTTP/1.1 402 Payment Required"
            for tool, status, log in (
                ("ds", "error", http), ("dsh", "error", http),
                ("codex", "error", "startup\nERROR: unexpected status 402 Payment Required: api"),
                ("gemini", "ok", sep + json.dumps({"error": {"code": 402}})),
                ("agy", "ok", sep + '{"event":"init"}\n{"event":"result","result":{"error":{"status":402}}}'),
                ("gemini", "error", http + sep + "{}"), ("agy", "error", http + sep + "{}"),
            ):
                cfg = {"exit_code": 0, "meta_status": status, "meta_tool": tool,
                       "meta_exit": int(status == "error"), "meta_empty": tool == "codex", "log_txt": log}
                bad = write_task_cfg(case, "bad", cfg)
                good = write_task_cfg(case, "good", {})
                wf = write_wave(case, {"name": "t41", "max_parallel": 1, "tasks": [
                    task_spec("bad", case, bad, role=tool, retry=1), task_spec("good", case, good)]})
                code, summary, _, state = run_wave(wf, fake_team, runs_root=wave_runs_tmp)
                assert code == 1 and state and state["stopped_by_402"], (tool, summary)
                assert state["tasks"][1]["status"] == "skipped" and state["tasks"][0]["attempts"] == 1
            for tool, log in (("codex", "discussion\n" + http), ("gemini", sep + json.dumps({"response": http})),
                              ("agy", sep + json.dumps({"event": "result", "result": {"response": http}}))):
                (case / "log.txt").write_text(log, encoding="utf-8")
                assert not _billing_from_archive(case, {"tool": tool, "status": "error", "exit": 1, "empty": True})

        def test_42_archive_header() -> None:
            case = make_case_dir("t42")
            other = case / "other"
            other.mkdir()
            text = f"===== ds  1s  status=ok  exit=0  留档 {case} =====\n回答：留档 {other}"
            assert _find_archive_dir(text, fake_team, "ds", "", time.time()) == case.resolve()

        cases = [
            ("1. 三条并行任务提速", test_01_parallel_speedup),
            ("2. max_parallel 上限生效", test_02_max_parallel_limit),
            ("3. 同目录两条写任务串行", test_03_same_dir_write_serial),
            ("4. after 顺序与前置失败 skipped", test_04_after_order_and_skip),
            ("5. 循环依赖与未知 id 启动前报错", test_05_cycle_and_unknown_id),
            ("6. accept 失败状态/退出码/原因与成功不泄露正文", test_06_accept_fail_reason_without_success_body),
            ("7. 派活失败 retry 重派成功", test_07_retry_then_ok),
            ("8. 派活超时处理", test_08_timeout_handling),
            ("9. 出现 402 后不再派新任务", test_09_stop_on_402),
            ("10. 30 条任务 summary 不超过 60 行", test_10_summary_under_60_lines),
            ("11. meta.json token 汇总进总览", test_11_token_aggregation),
            ("12. --dry-run 不产生子进程调用", test_12_dry_run_no_subprocess),
            ("13. 自动返工第一轮不过第二轮过", test_13_fix_round1_fail_round2_pass),
            ("14. 自动返工一直不过到轮数用尽", test_14_fix_exhaust_rounds),
            ("15. 连续两轮相同失败提前停标 stuck", test_15_fix_stuck_early_stop),
            ("16. fix_rounds=0 行为与改前一致", test_16_fix_rounds_zero_legacy),
            ("17. goal 模式先写任务书再派正式任务", test_17_goal_mode_plan_then_run),
            ("18. goal 与 file 同给或都缺报错", test_18_goal_and_file_conflict),
            ("19. 返工任务书含固定规矩/fix_note 与尾部截断", test_19_fix_prompt_rules_and_note),
            ("20. backup_globs 每轮备份生成且不递归", test_20_backup_globs_created),
            ("21. --dry-run 预览写任务书与返工循环", test_21_dry_run_goal_and_fix),
            ("22. 派前检查(a) 跨波次同目录写冲突拒绝开跑", test_22_preflight_cross_wave_dir_conflict),
            ("23. agy usage 模拟样例解析与无 PATH 路径查找", test_23_agy_usage_parse_and_path_lookup),
            ("24. 派前检查(b) 周额度不足拒绝 agy、其他角色照常", test_24_preflight_low_quota_denies_agy_others_run),
            ("25. 派前检查(b) 额度查不到明说且最多放行 1 条 agy", test_25_preflight_unknown_quota_limits_one_agy),
            ("26. check 只检查子命令退出码/CLI/无副作用且 <= 15 行", test_26_check_subcommand_readonly_and_under_15_lines),
            ("27. 真实运行期终态/自动重试状态、原因、goal 次数与截断排序", test_27_decision_ready_summary_lifecycle_and_reasons),
            ("28. 派前检查(b) 5 小时额度为 0/disabled 拒绝 agy", test_28_preflight_five_hour_quota_denies_agy),
            ("29. 额度 unknown limit_1 选取无 agy 前置的可执行任务", test_29_unknown_quota_limit_1_picks_executable_agy),
            ("30. PID 复用放行，存活但无法核实创建时间仍占用", test_30_pid_reuse_allowed_unverified_live_pid_blocks),
            ("31. 跨波次/同波次父子写目录冲突与切 cwd 无关", test_31_parent_child_dir_conflict_and_cwd_independence),
            ("32. 402 欠费仅在真实失败时触发、不误伤成功正文与普通中文词", test_32_billing_402_only_on_real_failure),
            ("33. meta.status=SUCCESS/OK 大小写兼容判为 ok", test_33_meta_status_success_accepted),
            ("34. 自测临时目录隔离不触碰真实 wave_runs", test_34_selftest_tmp_isolation),
            ("35. 普通失败引用欠费不停止后续", test_35_failed_helper_quotes_billing),
            ("36. 旧相对目录无法定位时保守拒绝", test_36_old_state_relative_dir_unknown),
            ("37. 额度未知的长依赖链", test_37_deep_chain_with_unknown_quota),
            ("38. 摘要不输出原始事件", test_38_summary_no_event_stream),
            ("39. team ask 外层退出 0，留档帮手退出 402 仍停波", test_39_team_ask_wrapper_exit_zero_with_helper_402),
            ("40. README 自测数和摘要示例与实现一致", test_40_readme_summary_and_test_count),
            ("41. 五种工具的失败信号与混合日志正文隔离", test_41_role_billing),
            ("42. 回答正文不能覆盖真正留档头", test_42_archive_header),
        ]

        passed = 0
        total = len(cases)
        for label, fn in cases:
            try:
                fn()
                passed += 1
                print(f"PASS  {label}")
            except Exception as exc:
                print(f"FAIL  {label}: {exc}")

        if passed == total:
            print(f"SELFTEST {passed}/{total} PASS")
            return 0
        print(f"({passed}/{total} passed)")
        print("SELFTEST FAIL")
        return 1
    finally:
        _DEFAULT_QUOTA_CHECKER_OVERRIDE = orig_quota_override
        _DEFAULT_RUNS_ROOT_OVERRIDE = orig_runs_root_override


def main(argv: Optional[List[str]] = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="wave.py",
        description="并行任务波次调度与自动验收器",
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="运行内置离线自测(使用临时 fake_team.py,不调用真 team.py)",
    )
    sub = parser.add_subparsers(dest="subcmd")

    p_run = sub.add_parser("run", help="执行一个 wave.json 任务波次")
    p_run.add_argument("wave_json", help="wave.json 文件路径")
    p_run.add_argument("--team", default=None, help="team.py 路径(默认自动查找)")
    p_run.add_argument(
        "--max-parallel",
        type=int,
        default=None,
        dest="max_parallel",
        help="覆盖 wave.json 中的 max_parallel",
    )
    p_run.add_argument(
        "--dry-run",
        action="store_true",
        dest="dry_run",
        help="仅校验 wave.json 并打印将要执行的命令与批次,不派活",
    )

    p_check = sub.add_parser(
        "check", help="仅做派前检查(跨波次同目录写冲突 + 反重力额度),不派活"
    )
    p_check.add_argument(
        "wave_json",
        nargs="?",
        default=None,
        help="可选的 wave.json 文件路径",
    )

    args = parser.parse_args(argv)

    if args.selftest:
        return run_selftest()

    if args.subcmd == "check":
        try:
            code, text, _pf = check_wave(
                Path(args.wave_json) if args.wave_json else None
            )
        except ValueError as exc:
            print(f"[wave 错误] {exc}", file=sys.stderr)
            return 1
        sys.stdout.write(text + "\n")
        return code

    if args.subcmd != "run":
        parser.print_help()
        return 2

    def _emit_preflight(text: str) -> None:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()

    team_path = Path(args.team) if args.team else _default_team_path()
    try:
        code, output, _run_dir, _state = run_wave(
            Path(args.wave_json),
            team_path=team_path,
            max_parallel_override=args.max_parallel,
            dry_run=args.dry_run,
            on_preflight=_emit_preflight,
        )
    except ValueError as exc:
        print(f"[wave 错误] {exc}", file=sys.stderr)
        return 1

    sys.stdout.write(output + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
