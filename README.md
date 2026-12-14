# ai-dispatch-desk

[中文](#中文) · [English](#english) · [波次参考](WAVE_README.md) · [MIT](LICENSE)

## 中文

让 Claude Code 负责拆解任务、选择帮手、核对结果。它可以通过 Bash 调用这里的 Python 脚本，把单个任务交给 Codex、Antigravity、Gemini 或 DeepSeek，也可以并行派出一整波。你也可以直接在终端执行同样的命令。

- `team.py` 记录每次任务、回答、耗时和可用的 token 用量。人工核对后可以打分，按角色、模型和任务类型汇总。
- `wave.py` 按依赖和并发上限调度，执行本地验收，失败时按配置返工。识别到明确的欠费信号后停止新派活、重试和返工，等待在跑任务结束。
- 可选的 Claude Code 钩子按轮统计主会话工具调用，达到上限后仍可派发波次。

### 先试一遍

建议使用 Python 3.10 或更高版本，确保能从终端调用 `python`。调度脚本只用标准库。以下命令都从仓库根目录执行。预览不需要模型账号，不会启动帮手。

```bash
python team.py roles
python wave.py run wave_example.json --dry-run
```

要真正派活，先安装并登录 Codex CLI，确保 `codex` 可从 PATH 启动（Windows 使用 `codex.cmd`）。要从 Claude Code 调度，还需安装并登录 Claude Code，允许它在仓库根目录执行以下命令。真实调用可能计费。

```bash
python team.py ask codex --dir bench/files -f examples/sum.md --type research --tag first
python wave.py run wave_example.json
```

第一条任务要求读 CSV 并求和，正确结果是 **126**。第二条命令按 [示例配置](wave_example.json) 并行派出两项只读任务。另一项检查 `motor.c` 的数组边界。示例的 `accept` 只验证 CSV 输入数据，回答是否正确需要你核对。示例中的 C 文件故意保留错误，供评测使用。

查看 `runs/<留档名>/` 里的 `task.md`、`out.md`、`log.txt` 和 `meta.json`。单次调用还要看 `status`、`exit` 和 `empty`。整波看 `wave_runs/<波次>/state.json` 和 `summary.md`。若第一条任务的结论正确，且 `first` 只匹配一次留档，可这样记分。

```bash
python team.py grade first --ok 1 --wrong 0 --fab 0
python team.py stats
```

### 配自己的帮手

默认读取 [roles.example.json](roles.example.json)。复制为 `roles.json` 后，本地文件会完整替代示例。保留需要的角色，将模型占位符换成所装 CLI 支持的模型 ID。外层键是派活时用的角色名，`tool` 选择适配器。登录凭据由各 CLI 自行管理，切勿放入角色文件，`roles` 会打印其内容。

| tool | 前置条件与配置 | 默认 / 加 `--write` |
| --- | --- | --- |
| `codex` | Codex CLI，可选 `model`、`effort`，留空沿用 CLI 配置 | `read-only` / `workspace-write` |
| `agy` | Antigravity CLI，填写 `model`。用 PATH 或 `DISPATCH_AGY_BIN` 指定可执行文件的绝对路径。角色名用 `agy` 或 `agy-` 开头以启用额度检查 | `plan` / `accept-edits` |
| `gemini` | Gemini CLI，填写 `model`，Windows 使用 `gemini.cmd` | `plan` / `auto_edit` |
| `dsh` | 另备兼容的 DeepSeek 脚本 `dsh.py`，须接收 `--dir`、`--timeout`、`-f` | 省略 / 传入 `--write` |
| `ds` | 另备支持 `ds.py chat <文本>` 的脚本 | 仅文本对话 |

DeepSeek 脚本未随仓库分发。默认从仓库下的 `ds/` 查找，可设置 `DISPATCH_DS_DIR`。下面是 Bash 示例，路径按自己的安装位置调整。

```bash
export DISPATCH_DS_DIR="$HOME/tools/deepseek"
export DISPATCH_AGY_BIN="$HOME/tools/agy"
export DISPATCH_PROTECTED="original"
```

- 写任务默认拒绝路径中含 `protected` 目录的目标。`DISPATCH_PROTECTED` 可追加目录名，多个名字用系统路径列表分隔符分开（Windows 用分号，其他系统通常用冒号）。`agy` 另拒绝写用户主目录及其子目录、Windows 系统盘。
- 先在可丢弃的副本上写入。读写权限由对应 CLI 执行。子进程过滤主会话的 Claude 认证及钩子回执变量，其他环境变量仍可能传入。任务、日志和本地配置应留在本地。
- 将自己的波次保存为 `wave.json`。用 `after` 指定依赖，`accept` 列出本地命令，`retry` 控制派活失败重试，`fix_rounds` 控制验收失败返工。要让帮手修改代码，显式设置 `write: true`。`goal` 会先申请写权限生成任务书，返工也会写出诊断文件。验收命令以本机权限执行，即使帮手只读也一样，只运行可信配置。
- `check` 和正式运行会尝试查询 agy 额度。查不到时 `check` 返回 1，正式运行仍可派出 Codex 任务。详情见 [波次参考](WAVE_README.md)。

### 离线自测和可选钩子

钩子测试需要 PATH 中的 Bash（Windows 使用 Git Bash），第三条测试需要 pytest，可用 `python -m pip install pytest` 安装。自测使用可写的系统临时目录。无本地 `samples/` 日志时，一项可选测试会跳过。

```bash
python wave.py --selftest
python hook/selftest.py
python -m pytest -q
```

如需启用，运行 `python hook/install.py`。它会更新 Claude Code 用户设置（默认 `~/.claude/settings.json`，可用 `CLAUDE_CONFIG_DIR` 指定配置目录），改写前备份已有文件。卸载用 `python hook/install.py --uninstall`。每次新用户提示重置计数，主会话默认每轮 5 次，超出后仍允许可信波次命令和指定的项目记忆操作。提示中含“亲自”或“你自己做”可解除当轮限制。该钩子用于控制调用次数，遇到内部错误会放行。

## English

Claude Code coordinates work through its Bash tool. It can delegate a single task with `team.py`, launch a parallel batch with `wave.py`, and review archived results. You can run the same commands directly in a terminal. The optional hook limits tool calls in the main Claude Code session.

### First task and first wave

Use Python 3.10+ with `python` on PATH. The dispatcher uses the standard library. Run these commands from the repository root. Listing roles and previewing a wave work offline.

```bash
python team.py roles
python wave.py run wave_example.json --dry-run
```

Install and sign in to Codex CLI first. Make `codex` available on PATH (`codex.cmd` on Windows). For Claude-led dispatch, install and sign in to Claude Code and allow it to run these commands. Live calls may incur charges.

```bash
python team.py ask codex --dir bench/files -f examples/sum.md --type research --tag first
python wave.py run wave_example.json
```

The first task asks for the sum of the CSV's second column. Expect **126**. The [example wave](wave_example.json) runs that task alongside a read-only review of a deliberately flawed C fixture. Its local acceptance command checks the CSV fixture. Review the helpers' answers yourself.

Inspect `runs/<run>/out.md`, `log.txt`, and `meta.json` for each task, including the helper status, exit code, and empty-output flag. Watch `wave_runs/<wave>/state.json` and read `summary.md` at completion. If the sum is correct and `first` uniquely identifies the run, record the grade and view results grouped by role, model, and task type.

```bash
python team.py grade first --ok 1 --wrong 0 --fab 0
python team.py stats
```

### Configure helpers and safeguards

Copy [roles.example.json](roles.example.json) to the ignored `roles.json` to replace the defaults. Keep the roles you use. Each key names a role and `tool` selects the adapter. Configure credentials in the helper CLI. The `roles` command prints the entire file.

- **Codex** uses its CLI defaults unless you set `model` or `effort`. Adding `--write` switches from `read-only` to `workspace-write`.
- **Antigravity and Gemini** require their own signed-in CLIs and valid `model` IDs in place of the placeholders. Both start in `plan` mode. Write mode selects `accept-edits` for agy and `auto_edit` for Gemini. Use `agy` or an `agy-` prefix for quota checks. Set `DISPATCH_AGY_BIN` to an absolute executable path if agy is outside PATH.
- **DeepSeek** requires external scripts in `ds/` or `DISPATCH_DS_DIR`, for example `$HOME/tools/deepseek`. Supply `dsh.py` accepting `--dir`, `--timeout`, `-f` and optional `--write`, or a text-only `ds.py chat <text>` adapter. These scripts are not bundled.

Write requests reject directories named `protected` and their descendants. Set `DISPATCH_PROTECTED` to additional directory names such as `original`, separated by the platform's PATH separator. Antigravity also refuses writes under the home directory or on the Windows system drive. Use disposable working copies. Each CLI enforces its own permissions. Claude session credentials and hook receipts are filtered from child environments. Other variables can still reach helpers. Keep archives and local configuration private.

Save a local wave as `wave.json`. Use `after` for dependencies, `accept` for local checks, `retry` for dispatch failures, and `fix_rounds` for automatic rework after a failed check. Set `write` to true for edits. The `goal` planning step requests write access and rework writes diagnostic files. Only run trusted wave files. Acceptance commands run with your local privileges even for read-only helpers.

Both `check` and live waves attempt an agy quota query. Unknown quota makes `check` exit 1 but still allows Codex dispatch. On a confirmed billing failure, the wave stops launching tasks, retries, and repairs. Running tasks finish. See the [Chinese wave reference](WAVE_README.md) for details.

### Offline tests and optional hook

Put Bash on PATH (Git Bash on Windows) and install pytest with `python -m pip install pytest`. Tests need a writable system temporary directory. One optional test skips when local sample logs are absent.

```bash
python wave.py --selftest
python hook/selftest.py
python -m pytest -q
```

Opt in with `python hook/install.py`. It backs up existing settings before updating `~/.claude/settings.json` or the file under `CLAUDE_CONFIG_DIR`. Remove the hook with `python hook/install.py --uninstall`. Each new user prompt resets the five-call budget. Trusted wave commands and certain project memory operations remain available after the limit. The phrases `亲自` and `你自己做` lift it for one turn. Internal hook errors allow the call through.

[MIT License](LICENSE) © 2026 486LJW
