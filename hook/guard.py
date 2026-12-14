"""Synchronous Claude Code budget hook; stdin and stderr are UTF-8."""

import hashlib
import json
import ntpath
import os
import re
import shlex
import sys
import tempfile
import time
import uuid
from contextlib import closing
from pathlib import Path

LIMIT = 5
OVERRIDES = ("亲自", "你自己做")
WRITE_TOOLS = ("Write", "Edit")
MEMORY_SEARCH_TOOLS = ("Glob", "Grep")
MESSAGE = f"本轮已用 {LIMIT} 次工具调用,这是中间活,停下写任务书用 wave.py 派出去"
REMIND_MESSAGE = (
    "已派过 wave.py run 波次，尚未更新项目记忆。请用 Read 查看当前项目 memory/MEMORY.md，"
    "用 Edit 或 Write 记录值得保留的结论和下一步；无需更新或无权写入就直接结束，不要重试。"
)

_SYS_REMINDER_BLOCK_RE = re.compile(
    r"\s*<system-reminder\b[^>]*>.*?</system-reminder>",
    re.DOTALL | re.IGNORECASE,
)
_BG_NOTIF_BLOCK_RE = re.compile(
    r"\s*<((?:background-)?task-notification)\b[^>]*>.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
_BG_FOOTER_LINE_RE = re.compile(
    r"^(?:"
    r"read\s+(?:the\s+)?output\s+file\b[^\n]*\.?"
    r"|full\s+(?:output|transcript)\s+(?:is\s+)?available\b[^\n]*\.?"
    r")$",
    re.IGNORECASE,
)

_GIT_BASH_DRIVE_RE = re.compile(r"^/([a-zA-Z])(?:/(.*))?$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*")
_REDIR_NEEDS_TARGET_RE = re.compile(r"^(?:\d*|&)(?:>>|<>|>&|<&|[<>])$")
_REDIR_SELF_CONTAINED_RE = re.compile(r"^(?:\d*)(?:>&|<&)(?:\d+|-)$")
_PYTHON_EXE_RE = re.compile(
    r"^(?:python(?:\d+(?:\.\d+)*)?|py(?:\d+(?:\.\d+)*)?)(?:\.exe)?$",
    re.IGNORECASE,
)
_PY_VERSION_FLAG_RE = re.compile(r"^-\d+(?:\.\d+)?(?:-\d+)?$")
_PY_SHORT_FLAGS_RE = re.compile(r"^-[IBuEsSOvqdbP]+$")

_ROOT = Path(__file__).resolve().parents[1]
_TRUSTED_TEAM = ntpath.normcase(str(_ROOT / "team.py"))
_TRUSTED_SCRIPTS = {ntpath.normcase(str(_ROOT / "wave.py")): "wave"}
_cost_script = os.environ.get("DISPATCH_COST_SCRIPT")
if _cost_script and Path(_cost_script).is_absolute():
    _TRUSTED_SCRIPTS[ntpath.normcase(str(Path(_cost_script).resolve()))] = "cc_cost"
_WAVE_SUMMARY_RE = re.compile(r"^(?:【欠费,已停】 )?wave=.+ 成功=\d+ (?:验收不过=\d+ 卡住=\d+ )?失败=\d+ .*?总耗时=", re.MULTILINE)


def _normalize_shell_path(path_str):
    m = _GIT_BASH_DRIVE_RE.match(path_str)
    if m and os.name == "nt":
        rest = m.group(2) or ""
        return f"{m.group(1)}:/{rest}"
    return path_str


def _claude_projects_roots():
    roots = []
    seen = set()

    def add(p):
        if not isinstance(p, str) or not p.strip():
            return
        norm = ntpath.normcase(ntpath.normpath(_normalize_shell_path(p.strip())))
        if norm not in seen:
            seen.add(norm)
            roots.append(norm)

    cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if cfg_dir and cfg_dir.strip():
        add(ntpath.join(_normalize_shell_path(cfg_dir.strip()), "projects"))
    for env_key in ("USERPROFILE", "HOME"):
        home_val = os.environ.get(env_key)
        if home_val and home_val.strip():
            add(ntpath.join(_normalize_shell_path(home_val.strip()), ".claude", "projects"))
    try:
        add(ntpath.join(str(Path.home()), ".claude", "projects"))
    except Exception:
        pass
    return roots


def _is_memory_path(path_str, *, cwd=None, allow_dir_itself=False):
    if not isinstance(path_str, str) or not path_str.strip():
        return False
    raw = _normalize_shell_path(path_str.strip())
    if cwd and isinstance(cwd, str) and cwd.strip() and not ntpath.isabs(raw):
        raw = ntpath.join(_normalize_shell_path(cwd.strip()), raw)
    target = ntpath.normcase(ntpath.normpath(raw))
    for root in _claude_projects_roots():
        prefix = root.rstrip("\\") + "\\"
        if not target.startswith(prefix):
            continue
        rel = target[len(prefix):]
        if not rel:
            continue
        parts = [p for p in rel.split("\\") if p]
        if len(parts) < 2:
            continue
        slug = parts[0]
        if not slug or slug in (".", ".."):
            continue
        if parts[1] != "memory":
            continue
        if allow_dir_itself:
            return True
        if len(parts) >= 3:
            return True
    return False


def _is_memory_write(name, inputs, cwd=None):
    if name not in WRITE_TOOLS:
        return False
    return _is_memory_path(inputs.get("file_path"), cwd=cwd, allow_dir_itself=False)


def _is_memory_read(name, inputs, cwd=None):
    if name == "Read":
        return _is_memory_path(inputs.get("file_path"), cwd=cwd, allow_dir_itself=False)
    if name in MEMORY_SEARCH_TOOLS:
        explicit_path = inputs.get("path")
        if not isinstance(explicit_path, str) or not explicit_path.strip():
            return False
        return _is_memory_path(explicit_path, cwd=cwd, allow_dir_itself=True)
    return False


def _is_background_notification(event):
    if event.get("is_system") is True:
        return True
    src = event.get("source")
    if isinstance(src, str) and src.strip().lower() in (
        "task_notification",
        "background_task_notification",
    ):
        return True
    prompt = event.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return False

    pos = 0
    saw_bg = False
    n = len(prompt)
    while pos < n:
        m_bg = _BG_NOTIF_BLOCK_RE.match(prompt, pos)
        if m_bg:
            saw_bg = True
            pos = m_bg.end()
            continue
        m_sys = _SYS_REMINDER_BLOCK_RE.match(prompt, pos)
        if m_sys:
            pos = m_sys.end()
            continue
        break

    if not saw_bg:
        return False

    remainder = _SYS_REMINDER_BLOCK_RE.sub("", prompt[pos:]).strip()
    if not remainder:
        return True
    lines = [ln.strip() for ln in remainder.splitlines() if ln.strip()]
    return bool(lines) and all(_BG_FOOTER_LINE_RE.match(ln) for ln in lines)


def _tokenize_bash(raw_cmd):
    """Split shell command string into simple commands of (token, quoted) pairs.

    Preserves Windows backslashes outside quotes and inside quotes (except \" in "...").
    Returns (commands, has_unsafe_syntax).
    """
    commands = []
    cur_cmd = []
    cur_tok = []
    in_tok = False
    tok_quoted = False
    quote = None
    has_unsafe = False

    def flush_tok():
        nonlocal in_tok, tok_quoted
        if in_tok:
            cur_cmd.append(("".join(cur_tok), tok_quoted))
            cur_tok.clear()
            in_tok = False
            tok_quoted = False

    def flush_cmd():
        flush_tok()
        if cur_cmd:
            commands.append(list(cur_cmd))
            cur_cmd.clear()

    i = 0
    n = len(raw_cmd)
    while i < n:
        ch = raw_cmd[i]
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                cur_tok.append(ch)
            i += 1
            continue

        if quote == '"':
            if ch == '"':
                quote = None
                i += 1
            elif ch == "\\" and i + 1 < n and raw_cmd[i + 1] == '"':
                cur_tok.append('"')
                i += 2
            else:
                if ch in "`$":
                    has_unsafe = True
                cur_tok.append(ch)
                i += 1
            continue

        if ch in ("\r", "\n"):
            if in_tok or cur_cmd:
                has_unsafe = True
            flush_cmd()
            i += 1
            continue
        if ch in (" ", "\t"):
            flush_tok()
            i += 1
            continue
        if ch == "#" and not in_tok:
            while i < n and raw_cmd[i] != "\n":
                i += 1
            continue
        if ch == "'":
            quote = "'"
            in_tok = True
            tok_quoted |= "=" not in cur_tok
            i += 1
            continue
        if ch == '"':
            quote = '"'
            in_tok = True
            tok_quoted |= "=" not in cur_tok
            i += 1
            continue
        if ch in "`$*?[~(){}":
            has_unsafe = True
        if ch == "\\" and i + 1 < n and raw_cmd[i + 1] in " \t\r\n'\";|&<>":
            has_unsafe = True
        if i + 1 < n and raw_cmd[i : i + 2] in ("&&", "||", "|&", ";;"):
            if raw_cmd[i:i + 2] != "&&" or not (in_tok or cur_cmd):
                has_unsafe = True
            flush_cmd()
            i += 2
            continue
        if ch in (";", "|"):
            has_unsafe = True
            flush_cmd()
            i += 1
            continue
        if ch in (">", "<"):
            if in_tok:
                prefix_s = "".join(cur_tok)
                if tok_quoted or (not prefix_s.isdigit() and prefix_s != "&"):
                    flush_tok()
            in_tok = True
            cur_tok.append(ch)
            i += 1
            if i < n and (
                (ch == ">" and raw_cmd[i] in (">", "&"))
                or (ch == "<" and raw_cmd[i] in (">", "&"))
            ):
                cur_tok.append(raw_cmd[i])
                i += 1
                if cur_tok[-1] == "&":
                    if i < n and raw_cmd[i] == "-":
                        cur_tok.append("-")
                        i += 1
                    else:
                        while i < n and raw_cmd[i].isdigit():
                            cur_tok.append(raw_cmd[i])
                            i += 1
            flush_tok()
            continue
        if ch == "&":
            if i + 1 < n and raw_cmd[i + 1] == ">":
                flush_tok()
                in_tok = True
                cur_tok.append("&")
                i += 1
                continue
            has_unsafe = True
            flush_cmd()
            i += 1
            continue

        in_tok = True
        cur_tok.append(ch)
        i += 1

    if quote is not None:
        return [], True
    flush_cmd()
    return commands, has_unsafe


def _strip_redirections(cmd_tokens):
    out = []
    i = 0
    n = len(cmd_tokens)
    while i < n:
        tok, quoted = cmd_tokens[i]
        if not quoted:
            if _REDIR_SELF_CONTAINED_RE.match(tok):
                i += 1
                continue
            if _REDIR_NEEDS_TARGET_RE.match(tok):
                if (not re.fullmatch(r"(?:[12]|&)?>>?", tok) or i + 1 >= n
                        or not re.fullmatch(r"[A-Za-z0-9_./:\\ -]+", cmd_tokens[i + 1][0])):
                    return []
                i += 2
                continue
        out.append((tok, quoted))
        i += 1
    return out


def _strip_env_and_wrappers(tokens):
    via_env = bool(tokens and tokens[0][0] == "env")
    start = int(via_env)
    while start < len(tokens) and _ENV_ASSIGN_RE.fullmatch(tokens[start][0]):
        assignment, quoted_name = tokens[start]
        name = assignment.split("=", 1)[0].upper()
        if (quoted_name and not via_env) or name.startswith("DISPATCH_") or name in {
            "PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONINSPECT", "BASH_ENV", "CDPATH",
            "WAVE_HOOK_RECEIPT", "WAVE_HOOK_TEMP", "LD_PRELOAD", "LD_LIBRARY_PATH",
        }:
            return []
        start += 1
    return [token for token, _ in tokens[start:]]


def _is_python_exe(tok):
    norm = _normalize_shell_path(tok).replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    if "/" in norm and ntpath.normcase(ntpath.normpath(norm)) != ntpath.normcase(ntpath.normpath(sys.executable)):
        return False
    return bool(_PYTHON_EXE_RE.fullmatch(base))


def _extract_script_and_args(args):
    if not args:
        return None, []
    if not _is_python_exe(args[0]):
        return args[0], args[1:]

    i = 1
    n = len(args)
    while i < n:
        arg = args[i]
        if arg == "--":
            return None, []
        if not arg.startswith("-") or arg == "-":
            return arg, args[i + 1 :]
        if arg in (
            "-h",
            "--help",
            "-V",
            "--version",
            "--help-env",
            "--help-xoptions",
            "--help-all",
        ):
            return None, []
        if arg in ("-c", "-m") or arg.startswith("-c") or arg.startswith("-m"):
            return None, []
        if arg in ("-X", "-W", "--check-hash-based-pycs"):
            i += 2
            continue
        if (
            arg.startswith("-X")
            or arg.startswith("-W")
            or arg.startswith("--check-hash-based-pycs=")
        ):
            i += 1
            continue
        if _PY_VERSION_FLAG_RE.match(arg) or _PY_SHORT_FLAGS_RE.match(arg):
            i += 1
            continue
        if not arg.startswith("--") and ("c" in arg[1:] or "m" in arg[1:]):
            return None, []
        i += 1
    return None, []


def _classify_script(script, eff_cwd):
    if not script:
        return None
    norm_s = _normalize_shell_path(script)
    is_abs = ntpath.isabs(norm_s) or norm_s.startswith("/")
    if not is_abs and eff_cwd is not None:
        resolved = ntpath.join(_normalize_shell_path(eff_cwd), norm_s)
    else:
        resolved = norm_s
    return _TRUSTED_SCRIPTS.get(ntpath.normcase(ntpath.normpath(resolved)))


def _update_cwd_from_cd(args, eff_cwd):
    target = None
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--":
            if i + 1 < len(args):
                target = args[i + 1]
            break
        if a.lower() in ("/d", "-p", "-l"):
            i += 1
            continue
        target = a
        break
    if not target:
        return None
    norm_t = _normalize_shell_path(target)
    if ntpath.isabs(norm_t) or norm_t.startswith("/"):
        return ntpath.normpath(norm_t)
    if eff_cwd is not None:
        return ntpath.normpath(ntpath.join(_normalize_shell_path(eff_cwd), norm_t))
    return ntpath.normpath(norm_t)


def _analyze_bash(raw_cmd, cwd=None):
    """Analyze a Bash command string into classified simple commands."""
    commands, has_unsafe = _tokenize_bash(raw_cmd)
    eff_cwd = _normalize_shell_path(cwd.strip()) if isinstance(cwd, str) and cwd.strip() else None
    parsed = []
    for index, raw_tokens in enumerate(commands):
        clean_tokens = _strip_redirections(raw_tokens)
        args = _strip_env_and_wrappers(clean_tokens)
        if not args:
            has_unsafe = True
            continue
        if (args[0] == "sleep" and len(args) == 2
                and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?[smhd]?", args[1]) and raw_tokens == clean_tokens):
            parsed.append(("sleep", args))
            continue
        if (args[0] == "cd" and index < len(commands) - 1 and raw_tokens == clean_tokens
                and (len(args) == 2 or (len(args) == 3 and args[1] in ("--", "-P", "-L", "/d")))):
            eff_cwd = _update_cwd_from_cd(args, eff_cwd)
            parsed.append(("cd", args))
            continue
        script, script_args = _extract_script_and_args(args)
        kind = _classify_script(script, eff_cwd)
        if kind == "wave" and not _trusted_team_options(script_args, eff_cwd):
            has_unsafe = True
        if kind is not None:
            parsed.append((kind, script_args))
        else:
            parsed.append(("other", args))
    return parsed, has_unsafe


def _is_wave_run_args(script_args):
    subcmd = None
    seen_dd = False
    for arg in script_args:
        if not seen_dd:
            if arg == "--":
                seen_dd = True
                continue
            if arg in ("-h", "--help", "--selftest"):
                return False
            if arg.startswith("--he") and "--help".startswith(arg):
                return False
            if arg.startswith("--se") and "--selftest".startswith(arg):
                return False
            if arg.startswith("--d") and "--dry-run".startswith(arg):
                return False
            if arg.startswith("-"):
                continue
        if subcmd is None:
            subcmd = arg
    return subcmd == "run"


def _is_wave_run_command(name, inputs, cwd=None):
    if name != "Bash":
        return False
    raw_cmd = inputs.get("command")
    if not isinstance(raw_cmd, str) or not raw_cmd.strip():
        return False
    parsed, unsafe = _analyze_bash(raw_cmd, cwd=cwd)
    if unsafe or not _one_terminal_script(parsed):
        return False
    for kind, script_args in parsed:
        if kind == "wave" and _is_wave_run_args(script_args):
            return True
    return False


def _trusted_team_options(args, cwd):
    for index, arg in enumerate(args):
        if arg == "--":
            break
        flag, equals, value = arg.partition("=")
        if len(flag) < 3 or not "--team".startswith(flag):
            continue
        if not equals:
            value = args[index + 1] if index + 1 < len(args) else ""
        target = ntpath.join(cwd or "", _normalize_shell_path(value))
        if ntpath.normcase(ntpath.normpath(target)) != _TRUSTED_TEAM:
            return False
    return True


def _one_terminal_script(parsed):
    return bool(parsed and parsed[-1][0] in ("wave", "cc_cost")
                and all(kind in ("cd", "sleep") for kind, _ in parsed[:-1]))


def exempt(name, inputs, cwd=None):
    if name == "Bash":
        raw_cmd = inputs.get("command")
        if not isinstance(raw_cmd, str) or not raw_cmd.strip():
            return False
        parsed, has_unsafe = _analyze_bash(raw_cmd, cwd=cwd)
        return not has_unsafe and _one_terminal_script(parsed)
    return _is_memory_write(name, inputs, cwd=cwd) or _is_memory_read(name, inputs, cwd=cwd)


def _has_wave_summary(event):
    response = event.get("tool_response")
    if isinstance(response, dict):
        response = response.get("stdout")
    if not isinstance(response, str):
        response = event.get("error") if event.get("hook_event_name") == "PostToolUseFailure" else None
    match = _WAVE_SUMMARY_RE.search(response) if isinstance(response, str) else None
    return bool(match and re.search(r" (?:成功|验收不过|卡住|失败)=[1-9]", match.group()))


def _db_path(session):
    key = hashlib.sha256(session.encode("utf-8")).hexdigest()
    return Path(tempfile.gettempdir()) / f"cc-cost-guard-{key}.sqlite3"


def _init_tables(db):
    db.execute("CREATE TABLE IF NOT EXISTS budget (calls INTEGER, unlimited INTEGER)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS turn_flags "
        "(wave_dispatched INTEGER, memory_written INTEGER, reminded INTEGER)"
    )

    db.execute("CREATE TABLE IF NOT EXISTS background_wave "
               "(token TEXT PRIMARY KEY, created REAL, dispatched INTEGER DEFAULT 0)")


def track_background_wave(session, inputs):
    import sqlite3

    path = _db_path(session)
    token = uuid.uuid4().hex
    now = time.time()
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _init_tables(db)
        db.execute("DELETE FROM background_wave WHERE dispatched < 2 AND created < ?", (now - 7 * 86400,))
        db.execute("INSERT INTO background_wave (token, created) VALUES (?, ?)", (token, now))
    return {**inputs, "command": _receipt_prefix(path, token) + inputs["command"]}


def _receipt_prefix(path, token):
    key = path.stem.removeprefix("cc-cost-guard-")
    return f"export WAVE_HOOK_RECEIPT={key}:{token} WAVE_HOOK_TEMP={shlex.quote(path.parent.as_posix())} && "


def _pending_reissue(session, name, inputs, cwd):
    command = inputs.get("command")
    if name != "Bash" or not isinstance(command, str):
        return False
    match = re.match(r"export WAVE_HOOK_RECEIPT=[a-f0-9]{64}:([a-f0-9]{32}) ", command)
    if not match:
        return False
    path = _db_path(session)
    token = match[1]
    prefix = _receipt_prefix(path, token)
    if not command.startswith(prefix) or not path.is_file():
        return False
    if not _is_wave_run_command(name, {"command": command[len(prefix):]}, cwd=cwd):
        return False
    import sqlite3
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            return bool(db.execute("SELECT 1 FROM background_wave WHERE token=? AND dispatched=0",
                                   (token,)).fetchone())
    except sqlite3.Error:
        return False


def update(session, reset_to=None, *, mark_memory=False, exempt_call=False, count=True):
    import sqlite3

    path = _db_path(session)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _init_tables(db)
        if reset_to is not None:
            db.execute("DELETE FROM budget")
            db.execute("INSERT INTO budget VALUES (0, ?)", (int(bool(reset_to)),))
            db.execute("DELETE FROM turn_flags")
            db.execute("INSERT INTO turn_flags VALUES (0, 0, 0)")
            return False
        if count and not db.execute("UPDATE budget SET calls = calls + 1").rowcount:
            db.execute("INSERT INTO budget VALUES (1, 0)")
        calls, unlimited = db.execute("SELECT calls, unlimited FROM budget").fetchone() or (0, 0)
        blocked = count and calls > LIMIT and not unlimited and not exempt_call
        if not blocked and mark_memory:
            if not db.execute("UPDATE turn_flags SET memory_written = 1").rowcount:
                db.execute("INSERT INTO turn_flags VALUES (0, 1, 0)")
        return blocked


def confirm_wave_dispatch(session):
    import sqlite3

    path = _db_path(session)
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _init_tables(db)
        if not db.execute("UPDATE turn_flags SET wave_dispatched = 2").rowcount:
            db.execute("INSERT INTO turn_flags VALUES (2, 0, 0)")


def check_stop_reminder(session):
    import sqlite3

    path = _db_path(session)
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        _init_tables(db)
        row = db.execute(
            "SELECT wave_dispatched, memory_written, reminded FROM turn_flags"
        ).fetchone()
        background = db.execute("DELETE FROM background_wave WHERE dispatched = 2").rowcount
        if row is None:
            db.execute("INSERT INTO turn_flags VALUES (0, 0, ?)", (int(bool(background)),))
            return bool(background)
        wave_dispatched, memory_written, reminded = row
        if not memory_written and not reminded and (background or wave_dispatched == 2):
            db.execute("UPDATE turn_flags SET reminded = 1")
            return True
        return False


def evaluate(event):
    if not isinstance(event, dict):
        return 0, ""
    session = event.get("session_id")
    if not isinstance(session, str) or not session.strip():
        return 0, ""
    kind = event.get("hook_event_name")
    if kind == "UserPromptSubmit":
        if _is_background_notification(event):
            return 0, ""
        prompt = event.get("prompt")
        if isinstance(prompt, str):
            update(session, any(word in prompt for word in OVERRIDES))
        return 0, ""
    if kind == "Stop":
        if event.get("agent_id") or event.get("stop_hook_active"):
            return 0, ""
        if check_stop_reminder(session):
            return 0, {"hookSpecificOutput": {"hookEventName": "Stop", "additionalContext": REMIND_MESSAGE}}
        return 0, ""
    if kind in ("PostToolUse", "PostToolUseFailure"):
        if event.get("agent_id"):
            return 0, ""
        name, inputs = event.get("tool_name"), event.get("tool_input")
        if not isinstance(name, str) or not name or not isinstance(inputs, dict):
            return 0, ""
        cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None
        if kind == "PostToolUse" and _is_memory_write(name, inputs, cwd=cwd):
            update(session, mark_memory=True, count=False)
        if (inputs.get("run_in_background") is not True
                and _is_wave_run_command(name, inputs, cwd=cwd) and _has_wave_summary(event)):
            confirm_wave_dispatch(session)
        return 0, ""
    if kind != "PreToolUse" or event.get("agent_id"):
        return 0, ""
    name, inputs = event.get("tool_name"), event.get("tool_input")
    if not isinstance(name, str) or not name or not isinstance(inputs, dict):
        return 0, ""
    cwd = event.get("cwd") if isinstance(event.get("cwd"), str) else None
    reissued = _pending_reissue(session, name, inputs, cwd)
    exception = reissued or exempt(name, inputs, cwd=cwd)
    blocked = update(
        session,
        mark_memory=not event.get("tool_use_id") and _is_memory_write(name, inputs, cwd=cwd),
        exempt_call=exception,
    )
    if blocked:
        return 2, MESSAGE
    if (not reissued and (inputs.get("run_in_background") is True or event.get("tool_use_id"))
            and _is_wave_run_command(name, inputs, cwd=cwd)):
        return 0, {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                         "updatedInput": track_background_wave(session, inputs)}}
    return 0, ""


def should_block(event):
    code, _ = evaluate(event)
    return code == 2


def main():
    try:
        event = json.load(sys.stdin.buffer)
        code, msg = evaluate(event)
        if isinstance(msg, dict):
            sys.stdout.buffer.write((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
            sys.stdout.buffer.flush()
            return 0
        if code == 2 and msg:
            sys.stderr.buffer.write((msg + "\n").encode("utf-8"))
            sys.stderr.buffer.flush()
            return 42 if sys.argv[1:] == ["--installed-hook"] else 2
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
