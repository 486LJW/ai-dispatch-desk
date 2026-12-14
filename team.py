"""调度台:Claude 给 Codex / DeepSeek(dsh, ds) / Gemini 派活,统一留档。
用法:
  python team.py ask <角色> --dir <目录> -f 任务.md [--write] [--tag 名字]    # 角色:codex dsh ds gemini
  python team.py ask <角色> --dir <目录> "一句话任务"
  python team.py both --dir <目录> -f 任务.md      # codex 和 dsh 同时各做一版,互相看不到
  python team.py review --dir <git仓库> [--adversarial] ["重点看什么"]   # 走官方插件 codex-plugin-cc 审未提交的改动,只读;--adversarial=挑方案的刺
  python team.py bench                              # 体检:模型更新后跑一遍,看谁变好变差
  python team.py copy <原工程> <名字>               # 跳过常见敏感文件并扫描副本,输出到 work/<名字>,给帮手看
  python team.py grade <留档目录名> --ok 5 --wrong 1 --fab 0 [--note 话]   # 我核对完,记这次它说对几条/错几条/编了几条
  python team.py stats                              # 战绩:按 角色+模型+活的类型 汇总,分配活时看这个
ask/both 加 --type review|research|code|critic|other,战绩按类型分开算。
  python team.py roles                              # 看角色表
角色在 roles.json 里配(默认读取 roles.example.json)。每次调用留档到 runs/<时间>_<角色>_<tag>/:task.md out.md meta.json
默认只读。--write 请求帮手在 --dir 内写入,而且 --dir 不能是受保护的原工程。
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dispatch_paths import is_protected

HERE = Path(__file__).resolve().parent
DS_DIR = Path(os.environ.get("DISPATCH_DS_DIR") or HERE / "ds").expanduser().resolve()
ROLES_FILE = HERE / "roles.json"
if not ROLES_FILE.exists():
    ROLES_FILE = HERE / "roles.example.json"
ROLES = json.loads(ROLES_FILE.read_text(encoding="utf-8-sig"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

USAGE_KEYS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
_AGY_USAGE_MAP = {
    "input_tokens": ("input_tokens", "inputTokens", "prompt_tokens", "promptTokens", "prompt_token_count", "promptTokenCount", "input_token_count", "inputTokenCount"),
    "output_tokens": ("output_tokens", "outputTokens", "completion_tokens", "completionTokens", "candidates_token_count", "candidatesTokenCount", "output_token_count", "outputTokenCount"),
    "thinking_tokens": ("thinking_tokens", "thinkingTokens", "thought_tokens", "thoughtTokens", "thoughts_tokens", "thoughtsTokens", "thoughts_token_count", "thoughtsTokenCount", "thinking_token_count", "thinkingTokenCount", "thought_token_count", "thoughtTokenCount", "reasoning_tokens", "reasoningTokens"),
    "cache_read_tokens": ("cache_read_tokens", "cacheReadTokens", "cache_read_input_tokens", "cacheReadInputTokens", "cached_tokens", "cachedTokens", "cached_input_tokens", "cachedInputTokens", "cached_content_token_count", "cachedContentTokenCount", "cached_read_tokens", "cache_read_token_count", "cacheReadTokenCount"),
    "total_tokens": ("total_tokens", "totalTokens", "total_token_count", "totalTokenCount"),
}
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_CODEX_TOK_RE = re.compile(r"(?im)^\s*tokens\s+used\s*(?:[:：]\s*|\s+)((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+))(?![0-9,A-Za-z_])")
_CODEX_TOK_INLINE_RE = re.compile(r"(?i)\btokens\s+used\s*[:：]\s*((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+))(?![0-9,A-Za-z_])")


_INT_STR_RE = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)")


def empty_usage():
    return {k: None for k in USAGE_KEYS}


def _to_int(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        if _INT_STR_RE.fullmatch(s):
            return int(s.replace(",", ""))
    return None


def _to_bytes(x):
    if not x:
        return b""
    return x if isinstance(x, bytes) else x.encode("utf-8", errors="replace")


def parse_usage(tool, log_text):
    """从各家日志文本提取统一格式的 token 用量;取不到或解析失败返回全 None,绝不抛错。"""
    u = empty_usage()
    if not log_text or not isinstance(log_text, str):
        return u
    try:
        if tool == "agy":
            raw_u = None
            for ln in log_text.splitlines():
                s = ln.strip()
                if not s.startswith("{"):
                    continue
                try:
                    ev = json.loads(s)
                except ValueError:
                    continue
                if isinstance(ev, dict) and (ev.get("event") == "result" or ev.get("type") == "result"):
                    res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
                    cand = res.get("usage")
                    if not isinstance(cand, dict):
                        cand = ev.get("usage")
                    if isinstance(cand, dict):
                        raw_u = cand
            if not raw_u:
                return u
            for std_k, aliases in _AGY_USAGE_MAP.items():
                for ak in aliases:
                    if ak in raw_u:
                        val = _to_int(raw_u[ak])
                        if val is not None:
                            u[std_k] = val
                            break
            if u["cache_read_tokens"] is None:
                for dk in ("input_tokens_details", "prompt_tokens_details"):
                    det = raw_u.get(dk)
                    if isinstance(det, dict):
                        for ak in _AGY_USAGE_MAP["cache_read_tokens"]:
                            if ak in det:
                                val = _to_int(det[ak])
                                if val is not None:
                                    u["cache_read_tokens"] = val
                                    break
                    if u["cache_read_tokens"] is not None:
                        break
            if u["thinking_tokens"] is None:
                for dk in ("output_tokens_details", "completion_tokens_details"):
                    det = raw_u.get(dk)
                    if isinstance(det, dict):
                        for ak in _AGY_USAGE_MAP["thinking_tokens"]:
                            if ak in det:
                                val = _to_int(det[ak])
                                if val is not None:
                                    u["thinking_tokens"] = val
                                    break
                    if u["thinking_tokens"] is not None:
                        break
            return u
        if tool == "codex" or (isinstance(tool, str) and tool.startswith("codex")):
            clean = _ANSI_RE.sub("", log_text)
            matches = _CODEX_TOK_RE.findall(clean) or _CODEX_TOK_INLINE_RE.findall(clean)
            if matches:
                u["total_tokens"] = _to_int(matches[-1])
            return u
    except Exception:
        return empty_usage()
    return u


def _exec_cmd(cmd, *, input=None, cwd=None, env=None, timeout=None, merge_stderr=False):
    """执行子进程并统一归类状态(ok / error / timeout);KeyboardInterrupt 向上传递。"""
    stderr_target = subprocess.STDOUT if merge_stderr else subprocess.PIPE
    try:
        r = subprocess.run(cmd, input=input, cwd=cwd, env=env, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=stderr_target)
        status = "ok" if r.returncode == 0 else "error"
        return status, r.returncode, _to_bytes(r.stdout), _to_bytes(r.stderr), ""
    except subprocess.TimeoutExpired as e:
        return "timeout", None, _to_bytes(e.stdout), _to_bytes(e.stderr), f"timeout after {timeout}s"
    except OSError as e:
        return "error", None, b"", b"", str(e)


def _write_meta(rd, role, tool, cfg, kind, workdir, write, t0, status, exit_code, out, log_bytes):
    log_text = log_bytes.decode("utf-8", errors="replace") if log_bytes else ""
    if not log_text and (rd / "log.txt").exists():
        try:
            log_text = (rd / "log.txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            log_text = ""
    meta = {"role": role, "tool": tool, "model": detect_model(tool, cfg, rd), "type": kind,
            "date": time.strftime("%Y-%m-%d"), "dir": workdir, "write": write,
            "seconds": round(time.time() - t0, 1), "exit": exit_code, "status": status,
            "empty": not out.strip(), "usage": parse_usage(tool, log_text)}
    (rd / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return meta


def clean_env():
    # 不把 Claude Code 自己的认证/会话变量传给别的程序
    return {k: v for k, v in os.environ.items()
            if not k.upper().startswith(("ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "WAVE_HOOK_"))}


def run_role(role, workdir, task, write=False, tag="", timeout=1800, kind="other"):
    if role not in ROLES or not isinstance(ROLES[role], dict):
        sys.exit(f"未知角色 {role!r},请用 python team.py roles 检查配置")
    cfg = ROLES[role]
    workdir = str(Path(workdir).resolve())
    wp = Path(workdir)
    if write and is_protected(wp):
        sys.exit(f"拒绝:{workdir} 是受保护的目录,请使用独立副本。")
    tool = cfg["tool"]
    if tool == "agy" and write:
        sysdrv = os.environ.get("SystemDrive") or Path(sys.executable).drive
        home = Path.home().resolve()
        if (os.name == "nt" and wp.drive.upper() == sysdrv.upper()) or wp == home or home in wp.parents:
            sys.exit(f"拒绝:{workdir} 位于系统盘或用户目录,请使用其他位置的副本。")
    if tool not in ("codex", "dsh", "ds", "gemini", "agy"):
        sys.exit(f"roles.json 里 {role} 的 tool 不认识: {tool}")
    rd = HERE / "runs" / f"{time.strftime('%Y%m%d_%H%M%S')}_{role}{'_' + tag if tag else ''}"
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "task.md").write_text(task, encoding="utf-8")
    out_file = rd / "out.md"
    t0 = time.time()
    status, exit_code, out, log_bytes = "error", None, "", b""
    try:
        if tool == "codex":
            cmd = ["codex.cmd" if os.name == "nt" else "codex", "exec",
                   "-s", "workspace-write" if write else "read-only",
                   "--skip-git-repo-check", "-C", workdir, "-o", str(out_file)]
            if cfg.get("model"):
                cmd += ["-m", cfg["model"]]
            if cfg.get("effort"):
                cmd += ["-c", f'model_reasoning_effort="{cfg["effort"]}"']
            cmd += ["-"]
            status, exit_code, stdout_b, _, err = _exec_cmd(
                cmd, input=task.encode("utf-8"), env=clean_env(), timeout=timeout, merge_stderr=True)
            log_bytes = stdout_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
            (rd / "log.txt").write_bytes(log_bytes)
            out = out_file.read_text(encoding="utf-8", errors="replace") if out_file.exists() else ""
        elif tool == "dsh":
            cmd = [sys.executable, str(DS_DIR / "dsh.py"), "--dir", workdir, "--timeout", str(timeout)]
            if write:
                cmd.append("--write")
            tf = rd / "task.md"
            cmd += ["-f", str(tf)]
            status, exit_code, stdout_b, stderr_b, err = _exec_cmd(
                cmd, env=clean_env(), timeout=timeout + 60)
            out = stdout_b.decode("utf-8", errors="replace")
            log_bytes = stderr_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
            (rd / "log.txt").write_bytes(log_bytes)
            out_file.write_text(out, encoding="utf-8")
        elif tool == "ds":
            cmd = [sys.executable, str(DS_DIR / "ds.py"), "chat", task]
            status, exit_code, stdout_b, stderr_b, err = _exec_cmd(
                cmd, env=clean_env(), timeout=timeout)
            out = stdout_b.decode("utf-8", errors="replace")
            log_bytes = stderr_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
            (rd / "log.txt").write_bytes(log_bytes)
            out_file.write_text(out, encoding="utf-8")
        elif tool == "gemini":
            # 只读=plan 模式(不能改工程文件、不能跑命令);写=auto_edit(只自动批改文件,跑命令在无人值守下仍被拒)。永远不用 yolo。
            cmd = ["gemini.cmd" if os.name == "nt" else "gemini", "-m", cfg["model"],
                   "--approval-mode", "auto_edit" if write else "plan", "--skip-trust", "-o", "json",
                   "-p", "Do the task given above."]
            status, exit_code, stdout_b, stderr_b, err = _exec_cmd(
                cmd, input=task.encode("utf-8"), cwd=workdir, env=clean_env(), timeout=timeout)
            raw = stdout_b.decode("utf-8", errors="replace")
            log_bytes = stderr_b + b"\n===== stdout =====\n" + stdout_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
            (rd / "log.txt").write_bytes(log_bytes)
            out, served = "", []
            try:
                d = json.loads(raw[raw.index("{"):])
                out = d.get("response") or ""
                served = list(d.get("stats", {}).get("models", {}))  # 接口返回里自报的模型名
                if d.get("error"):
                    out += f"\n[gemini 报错] {d['error'].get('message', '')}"
            except ValueError:
                out = raw
            cfg = dict(cfg, model=cfg["model"] + ("→自报 " + "/".join(served) if served and served != [cfg["model"]] else ""))
            out_file.write_text(out, encoding="utf-8")
        elif tool == "agy":
            # 反重力官方命令行(无人值守)。只读=plan;写=accept-edits(只自动批工作目录内的文件改动)。
            # 跑命令、写工作目录以外的文件在无人值守下会被自动拒绝,而且一被拒这一轮就结束、没有回答,
            # 所以在任务前面加规矩,让它不要去碰。永远不用 --dangerously-skip-permissions。
            exe = os.environ.get("DISPATCH_AGY_BIN") or "agy"
            rules = ("【规矩】你在无人值守模式下运行。不要运行任何终端命令;不要在工作目录外写入;"
                     + ("只允许在当前工作目录内新建和修改文件,不要碰目录以外的任何文件。" if write
                        else "只读:不要新建或修改任何文件。")
                     + "一旦尝试被禁止的操作,整轮会被中止且没有任何输出。需要运行或测试的地方,写出命令让调用方去跑。"
                       "最后用文字给出完整回答。\n\n【任务】\n")
            cmd = [exe, "--mode", "accept-edits" if write else "plan", "--model", cfg["model"],
                   "--input-format", "stream-json", "--output-format", "stream-json",
                   "--print-timeout", f"{timeout}s"]
            line = json.dumps({"event": "user", "message": {"content": rules + task}}, ensure_ascii=False) + "\n"
            status, exit_code, stdout_b, stderr_b, err = _exec_cmd(
                cmd, input=line.encode("utf-8"), cwd=workdir, env=clean_env(), timeout=timeout + 60)
            log_bytes = stderr_b + b"\n===== stdout =====\n" + stdout_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
            (rd / "log.txt").write_bytes(log_bytes)
            out, res, served = "", {}, ""
            for ln in stdout_b.decode("utf-8", errors="replace").splitlines():
                try:
                    ev = json.loads(ln)
                except ValueError:
                    continue
                if isinstance(ev, dict) and ev.get("event") == "init":
                    init_obj = ev.get("init") if isinstance(ev.get("init"), dict) else ev
                    served = init_obj.get("model") or ""
                elif isinstance(ev, dict) and ev.get("event") == "result":
                    res = ev.get("result") if isinstance(ev.get("result"), dict) else ev
            out = res.get("response") or ""
            if res.get("denied_actions"):
                out += f"\n[agy 有操作被自动拒绝] {json.dumps(res['denied_actions'], ensure_ascii=False)}"
            if res.get("status") not in (None, "SUCCESS") or res.get("error"):
                out += f"\n[agy 状态] {res.get('status')} {res.get('error', '')}"
            if not res:
                out += "\n[agy 没有返回结果事件,看 log.txt] " + stderr_b.decode("utf-8", errors="replace")[-500:]
            if served and served != cfg["model"]:
                cfg = dict(cfg, model=cfg["model"] + "→自报 " + served)
            (rd / "usage.json").write_text(json.dumps(res.get("usage") or {}, ensure_ascii=False), encoding="utf-8")
            out_file.write_text(out, encoding="utf-8")
    except KeyboardInterrupt:
        status, exit_code = "interrupted", None
        if not (rd / "log.txt").exists():
            log_bytes = b"[interrupted]\n"
            (rd / "log.txt").write_bytes(log_bytes)
        _write_meta(rd, role, tool, cfg, kind, workdir, write, t0, status, exit_code, out, log_bytes)
        raise
    except Exception as e:
        status, exit_code = "error", None
        if not (rd / "log.txt").exists():
            log_bytes = f"[error] {e}\n".encode("utf-8")
            (rd / "log.txt").write_bytes(log_bytes)
    meta = _write_meta(rd, role, tool, cfg, kind, workdir, write, t0, status, exit_code, out, log_bytes)
    return out, meta, rd


def detect_model(tool, cfg, rd):
    """记下这次实际用的模型,战绩才能按模型版本分开看。拿不到就写 unknown,不猜。"""
    if cfg.get("model"):
        return cfg["model"]
    if tool == "codex":
        try:
            for line in (rd / "log.txt").read_text(encoding="utf-8", errors="ignore").splitlines()[:15]:
                if line.startswith("model:"):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
    return cfg.get("model_note", "unknown")


SKIP = {".git", "deploy", "dist", "logs", "__pycache__", "models", ".pytest_cache", "node_modules", ".venv", "venv"}
SKIP_FILES = ("config.local.yaml", ".env", ".env.*", "roles.json", "auth.json", "*.whl", "*.exe", "*.zip", "*.npy", "*.pem", "*.key")
SECRET = r"sk-[A-Za-z0-9_-]{20,}|(api_?secret|api_?key|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_-]{16,}"


def safe_copy(src, name):
    src, dst = Path(src).resolve(), HERE / "work" / name
    if dst.resolve().parent != (HERE / "work").resolve() or dst.resolve().is_relative_to(src):
        sys.exit("请使用单个目录名,且副本不能位于源目录内。")
    if dst.exists():
        sys.exit(f"{dst} 已存在,换个名字或先确认旧副本是否还需要")
    skipped = []
    try:
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns(*SKIP, *SKIP_FILES))
    except shutil.Error as e:
        for s, _d, msg in e.args[0]:
            try:
                rel = str(Path(s).relative_to(src))
            except ValueError:
                rel = str(s)
            skipped.append(f"{rel} ({msg})")
    hits = []
    for p in dst.rglob("*"):
        try:
            if p.is_file() and p.stat().st_size < 2_000_000:
                if re.search(SECRET, p.read_text(encoding="utf-8", errors="ignore"), re.I):
                    hits.append(str(p.relative_to(dst)))
        except OSError as e:
            skipped.append(f"{p.relative_to(dst)} ({e})")
    print(f"副本 {dst}")
    if skipped:
        print("跳过的不可读条目:", skipped)
    print("疑似密钥(逐个打开看,是真的就删掉再派活):", hits if hits else "没扫到")


def find_run(name):
    hits = [d for d in (HERE / "runs").iterdir() if name in d.name]
    if len(hits) != 1:
        sys.exit(f"匹配到 {len(hits)} 个留档,名字写全一点: {[d.name for d in hits][:8]}")
    return hits[0]


def grade(name, ok, wrong, fab, note):
    rd = find_run(name)
    mf = rd / "meta.json"
    if not mf.exists():
        sys.exit(f"留档 {rd.name} 里没有 meta.json(可能是旧版超时或中断留下的残档),没法打分。")
    meta = json.loads(mf.read_text(encoding="utf-8"))
    meta["grade"] = {"ok": ok, "wrong": wrong, "fab": fab, "note": note, "graded": time.strftime("%Y-%m-%d")}
    mf.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    print("记下了", rd.name, meta["grade"])


def stats():
    agg = {}
    ungraded = 0
    runs_dir = HERE / "runs"
    if runs_dir.exists():
        for d in sorted(runs_dir.iterdir()):
            mf = d / "meta.json"
            if not d.is_dir() or not mf.exists() or "_bench_" in d.name or d.name.endswith("_probe"):
                continue
            m = json.loads(mf.read_text(encoding="utf-8"))
            k = (m["role"], m.get("model") or "unknown", m.get("type", "other"))
            a = agg.setdefault(k, {"runs": 0, "timeout": 0, "error": 0,
                                   "ok": 0, "wrong": 0, "fab": 0,
                                   "sec": 0.0, "sec_n": 0, "tok": 0, "tok_n": 0})
            a["runs"] += 1
            st = m.get("status")
            if st == "timeout":
                a["timeout"] += 1
            elif st == "error" or (st is None and m.get("exit") not in (0, None)):
                a["error"] += 1
            sec = m.get("seconds")
            if isinstance(sec, (int, float)) and not isinstance(sec, bool):
                a["sec"] += sec
                a["sec_n"] += 1
            u = m.get("usage")
            if isinstance(u, dict):
                tot = _to_int(u.get("total_tokens"))
                if tot is not None:
                    a["tok"] += tot
                    a["tok_n"] += 1
            g = m.get("grade")
            if not g:
                ungraded += 1
            else:
                for x in ("ok", "wrong", "fab"):
                    a[x] += g[x]
    print(f"{'角色':8} {'模型':22} {'类型':8} {'次数':>4} {'超/错':>6} {'核对条数':>8} {'对':>4} {'错':>4} {'编':>4} {'总tok':>10} {'均tok':>9} {'均秒':>6}")
    for (r, mdl, t), a in sorted(agg.items()):
        n = a["ok"] + a["wrong"] + a["fab"]
        tot_s = f"{a['tok']:,}" if a["tok_n"] else "-"
        avg_tok = f"{a['tok'] / a['tok_n']:,.0f}" if a["tok_n"] else "-"
        avg_sec = f"{a['sec'] / a['sec_n']:.0f}" if a["sec_n"] else "-"
        err_s = f"{a['timeout']}/{a['error']}"
        print(f"{r:8} {mdl:22} {t:8} {a['runs']:>4} {err_s:>6} {n:>8} {a['ok']:>4} {a['wrong']:>4} {a['fab']:>4} {tot_s:>10} {avg_tok:>9} {avg_sec:>6}")
    print(f"还有 {ungraded} 次没打分。样本少的时候这张表只是线索,别当结论。")


def run_review(workdir, adversarial, focus, tag):
    """用官方插件的审查模式审 git 仓库里未提交的改动。只读。留档,能 grade。"""
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    cands = sorted((claude_dir / "plugins/cache/openai-codex/codex").glob("*/scripts/codex-companion.mjs"))
    if not cands:
        sys.exit("没找到 codex 插件。请先安装 Claude Code 的 Codex 插件")
    workdir = str(Path(workdir).resolve())
    kind = "adversarial-review" if adversarial else "review"
    rd = HERE / "runs" / f"{time.strftime('%Y%m%d_%H%M%S')}_codex_{kind}{'_' + tag if tag else ''}"
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "task.md").write_text(kind + " " + workdir + chr(10) + focus, encoding="utf-8")
    cmd = ["node", str(cands[-1]), kind, "--wait", "--scope", "working-tree"] + ([focus] if adversarial and focus else [])
    t0 = time.time()
    model = "unknown"
    try:  # 插件用本机 codex 的同一份配置;模型名从那里读,读不到就 unknown
        for line in (Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml").read_text(encoding="utf-8").splitlines():
            if line.startswith("model ="):
                model = line.split("=", 1)[1].strip().strip('"')
                break
    except OSError:
        pass
    tool = "codex-plugin " + cands[-1].parts[-3]
    status, exit_code, out, log_bytes = "error", None, "", b""
    try:
        status, exit_code, stdout_b, stderr_b, err = _exec_cmd(cmd, cwd=workdir, env=clean_env(), timeout=1800)
        out = stdout_b.decode("utf-8", errors="replace")
        log_bytes = stderr_b + (f"\n[{status}] {err}\n".encode("utf-8") if err else b"")
        (rd / "log.txt").write_bytes(log_bytes)
        (rd / "out.md").write_text(out, encoding="utf-8")
    except KeyboardInterrupt:
        status, exit_code = "interrupted", None
        if not (rd / "log.txt").exists():
            log_bytes = b"[interrupted]\n"
            (rd / "log.txt").write_bytes(log_bytes)
        meta = {"role": "codex", "tool": tool, "model": model, "type": "critic" if adversarial else "review",
                "date": time.strftime("%Y-%m-%d"), "dir": workdir, "write": False,
                "seconds": round(time.time() - t0, 1), "exit": exit_code, "status": status,
                "empty": not out.strip(), "usage": parse_usage("codex", log_bytes.decode("utf-8", errors="replace"))}
        (rd / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        raise
    except Exception as e:
        status, exit_code = "error", None
        if not (rd / "log.txt").exists():
            log_bytes = f"[error] {e}\n".encode("utf-8")
            (rd / "log.txt").write_bytes(log_bytes)
    meta = {"role": "codex", "tool": tool, "model": model, "type": "critic" if adversarial else "review",
            "date": time.strftime("%Y-%m-%d"), "dir": workdir, "write": False,
            "seconds": round(time.time() - t0, 1), "exit": exit_code, "status": status,
            "empty": not out.strip(), "usage": parse_usage("codex", log_bytes.decode("utf-8", errors="replace"))}
    (rd / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    return out, meta, rd


def show(out, meta, rd):
    st = meta.get("status")
    st_s = f"  status={st}" if st else ""
    print(f"===== {meta['role']}  {meta['seconds']}s{st_s}  exit={meta['exit']}  留档 {rd} =====")
    print(out if out.strip() else "[没有输出,看留档目录里的 log.txt。402=欠费,请停止派活]")


def bench():
    """体检:固定几道有标准答案的题。重点看两件事:读得准不准、会不会编。"""
    bd = HERE / "bench"
    qs = json.loads((bd / "questions.json").read_text(encoding="utf-8"))
    rows = []
    for role in [k for k in ROLES if not k.startswith("_")]:
        if ROLES[role]["tool"] == "ds":
            continue  # ds 没有读文件能力,不做这套题
        for q in qs:
            out, meta, rd = run_role(role, bd / "files", q["task"], tag="bench_" + q["id"], timeout=600)
            ok = all(k in out for k in q["must"]) and not any(k in out for k in q.get("must_not", []))
            rows.append((role, q["id"], "过" if ok else "不过", meta["seconds"], str(rd)))
            print(f"{role:6} {q['id']:14} {'过' if ok else '不过':3} {meta['seconds']}s")
    res = bd / f"result_{time.strftime('%Y%m%d_%H%M%S')}.json"
    res.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("结果存到", res, "\n自动判分只是粗筛,不过的那几条要打开留档看原文。")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["ask", "both", "bench", "roles", "copy", "grade", "stats", "review"])
    ap.add_argument("role", nargs="?")
    ap.add_argument("--dir")
    ap.add_argument("-f", "--file")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--tag", default="")
    ap.add_argument("--type", default="other", choices=["review", "research", "code", "critic", "other"])
    ap.add_argument("--adversarial", action="store_true")
    ap.add_argument("--ok", type=int, default=0)
    ap.add_argument("--wrong", type=int, default=0)
    ap.add_argument("--fab", type=int, default=0)
    ap.add_argument("--note", default="")
    ap.add_argument("--timeout", type=int, default=1800)
    ap.add_argument("task", nargs="*")
    a = ap.parse_intermixed_args()
    if a.cmd == "roles":
        print(json.dumps(ROLES, ensure_ascii=False, indent=1))
    elif a.cmd == "bench":
        bench()
    elif a.cmd == "review":
        if not a.dir:
            sys.exit("要给 --dir <git仓库>")
        show(*run_review(a.dir, a.adversarial, " ".join(([a.role] if a.role else []) + a.task), a.tag))
    elif a.cmd == "stats":
        stats()
    elif a.cmd == "copy":
        if not a.role or not a.task:
            sys.exit("用法: team.py copy <原工程> <名字>")
        safe_copy(a.role, a.task[0])
    elif a.cmd == "grade":
        grade(a.role, a.ok, a.wrong, a.fab, a.note)
    else:
        if a.cmd == "both" and a.role:  # both 不带角色,位置参数其实是任务
            a.task, a.role = [a.role] + a.task, None
        task = Path(a.file).read_text(encoding="utf-8") if a.file else " ".join(a.task)
        if not task.strip() or not a.dir:
            sys.exit("要给 --dir 和任务")
        if a.cmd == "ask":
            show(*run_role(a.role, a.dir, task, a.write, a.tag, a.timeout, a.type))
        else:
            with ThreadPoolExecutor(2) as ex:
                fs = [ex.submit(run_role, r, a.dir, task, False, a.tag, a.timeout, a.type) for r in ("codex", "dsh")]
            for f in fs:
                show(*f.result())
