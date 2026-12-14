# wave.py 使用说明

`wave.py` 通过 `team.py` 并行派出一整波任务、串行执行每个任务的本地验收命令，并支持**验收不过自动返工**与**帮手自己写任务书（`goal` 模式）**；正式派前打印检查结果，运行期间静默（实时进度写入 `state.json`），结束时仅输出一页不超过 60 行的汇总。仅依赖 Python 标准库，支持 Windows (Git Bash) UTF-8 输出。

## 1. 怎么写 `wave.json`

参考 [wave_example.json](wave_example.json)。从仓库根目录运行，所有相对路径以启动目录为基准。

顶层字段：

| 字段 | 说明 | 默认值 |
| --- | --- | --- |
| `name` | 波次名称（用于生成留档目录名） | 文件名去掉后缀 |
| `max_parallel` | 最大并行任务数（可被命令行 `--max-parallel` 覆盖） | `4` |
| `fix_tail_lines` | 波次级默认：写入 `ACCEPT_FAIL_<轮次>.txt` 的验收输出尾部行数（可被任务级覆盖） | `200` |
| `tasks` | 任务数组（非空） | 必填 |

每条任务字段：

| 字段 | 说明 | 默认值 |
| --- | --- | --- |
| `id` | 唯一任务标识（不可重复，不含路径分隔符） | 必填 |
| `role` | `team.py` 角色名（如 `agy` / `codex` / `dsh`） | 必填 |
| `dir` | 工作目录，传给 `team.py --dir` | 必填 |
| `file` | 任务书路径，传给 `team.py -f`（与 `goal` 二选一，同时提供时报配置错误） | 与 `goal` 二选一 |
| `goal` | 几句话的任务目标（与 `file` 二选一）；工具先派一步写 `<dir>/TASK_AUTO.md`，再用它派正式任务 | 与 `file` 二选一 |
| `context_files` | `goal` 模式下让帮手先阅读的文件路径列表 | `[]` |
| `rules` | `goal` 模式下必须原样写入 `TASK_AUTO.md`「硬规矩」的红线列表，不得改弱 | `[]` |
| `write` | 正式任务是否带 `--write`（不加任何放宽权限参数；`goal` 模式写任务书步骤固定带 `--write`） | `false` |
| `type` | `review` / `research` / `code` / `critic` / `other` | `"other"` |
| `tag` | 传给 `team.py --tag`（同时作为 `runs/` 兜底检索标签） | 同 `id` |
| `timeout` | 派活超时秒数，传给 `team.py --timeout` | `1800` |
| `after` | 前置任务 `id` 列表；前置任一未通过（含 `accept_fail` / `stuck` / `error` / `timeout` / `skipped`）则本任务标记 `skipped` | `[]` |
| `accept` | 验收命令列表：`{"cmd": [...], "cwd": "...", "timeout": 900, "expect_exit": 0}`，不经 shell | `[]` |
| `retry` | 仅派活失败（退出码非 0、`meta.status` 非 `ok`/`success` 或 `meta.empty == true`）时重派次数；验收不过不触发 `retry` | `0` |
| `fix_rounds` | 验收不过时的最大自动返工轮数；为 `0` 时与改前行为完全一致（只报 `accept_fail`，不重派） | `0` |
| `fix_tail_lines` | 验收不过时写入 `<dir>/ACCEPT_FAIL_<轮次>.txt` 的输出尾部最大行数 | `200`（或顶层默认值） |
| `fix_note` | 任务特有红线说明（一段文字），原样附在每轮自动生成的返工任务书末尾 | `""` |
| `backup_globs` | 任务目录内的相对通配列表；每轮返工前将匹配文件复制到 `<dir>/_fix_bak/round<轮次>/` 便于回退 | `[]` |

### 最小示例（`goal` 模式 + 自动返工）

```json
{
  "name": "mini_autofix",
  "max_parallel": 2,
  "tasks": [
    {
      "id": "fix_parser",
      "role": "codex",
      "dir": "work/example",
      "goal": "修复解析器对空输入的异常，并补充对应单测。",
      "context_files": ["README.md", "src/parser.py", "tests/test_parser.py"],
      "rules": ["不改动已有公开函数签名", "不运行任何终端命令"],
      "write": true,
      "type": "code",
      "accept": [
        {
          "cmd": ["python", "-m", "pytest", "-q", "tests"],
          "cwd": "work/example",
          "timeout": 300,
          "expect_exit": 0
        }
      ],
      "fix_rounds": 2,
      "fix_note": "严禁删除或跳过已有测试用例。",
      "backup_globs": ["src/*.py", "tests/*.py"]
    }
  ]
}
```

### 调度、派前检查与返工规则
- 启动前自动检查未知 `after` id、循环依赖、`file`/`goal` 互斥冲突以及 `backup_globs` 相对路径合法性，有错直接报错退出（不派活）。
- **派前检查（`wave.py run` 开跑前自动执行并在输出开头打印；`--dry-run` 不触发）**：
  - **检查 (a) 跨波次目录写冲突**：扫描 `wave_runs/*/state.json` 中 `finished_at` 为空、进程存活且 `pid_create_time` 匹配的在跑波次（使用 `norm_dir`/`cwd` 解析，不受当前工作目录影响）；若与本波需要写目录（`write: true` 或 `goal` 模式）的任务目录相同或互为父子目录，直接拒绝开跑（不建留档目录、不派活），返回退出码 `1`。已死进程、PID 复用、高权限无关进程残留或本波全只读不误拒。
  - **检查 (b) 反重力（`agy`）额度门控**：查找 `agy.exe`（优先使用环境变量 `DISPATCH_AGY_BIN` 指定的可执行文件，否则查找 `PATH`）并执行 `agy.exe usage`，校验 `Gemini Models` 周剩余额度（阈值 `>= 5%`）与已返回的 5 小时剩余额度（需 `> 0%` 且非 `disabled`；为兼容旧格式，缺该行时仅按周额度）：均充足时全放行；任一不足或 `disabled` 时拒绝本波全部 `agy` 任务（标 `skipped`），其他角色照常；查不到时明说原因且本波最多放行 1 条无 `agy` 传递前置的可执行 `agy` 任务，其余 `agy` 标 `skipped`。
- 同一 `dir` 或互为父子目录（路径规范化后重叠）且需要写目录（`write: true` 或 `goal` 模式）的任务自动串行，避免互相覆盖；任务在整个执行期（含写任务书与全部返工轮次）持有目录写互斥。
- **帮手自己写任务书（`goal` 模式）**：先以 `--write` 和 `--tag <tag>_plan` 派一步「写任务书」，要求帮手阅读 `context_files`，将 `goal` 展开成含「背景、硬规矩、要做的、交付物、自检方式」五部分的 `<dir>/TASK_AUTO.md`（`rules` 原样写入），随后用 `TASK_AUTO.md` 派正式任务。
- **自动返工循环（`fix_rounds > 0`）**：
  - 每次验收不过时，将失败验收输出的尾部（默认 200 行）写入任务目录 `<dir>/ACCEPT_FAIL_<轮次>.txt`。
  - 若配置了 `backup_globs`，每轮开始前将匹配文件备份至 `<dir>/_fix_bak/round<轮次>/`（自动跳过 `_fix_bak/` 自身，不会递归备份）。
  - 自动生成返工任务书（保存在运行目录 `<id>.fix<轮次>.md`），固定包含：原任务书路径、失败输出文件路径、当前轮次、固定规矩（不许删或放宽已有检查与测试；区分产品代码错还是测试错并分别处理；拿不准的写进 `NOTES_FIX_<轮次>.md`；不运行任何命令），末尾原样附加 `fix_note`。
  - 派给同一角色、同一目录（`--tag <tag>_fix<轮次>`），交回后重新运行 `accept`。
  - **防死循环（`stuck`）**：连续两轮验收输出的失败摘要（忽略耗时秒数与时间戳差异）完全相同时立刻提前停止，标记 `stuck`，不再烧额度。
- **欠费停波**：外层或失败留档的明确欠费码、严格的旧诊断、ds/dsh 失败 stderr、Gemini 顶层或 agy 最后一个 result 的结构化 `error`、Codex 失败且空回答时末行明确的 `ERROR:` HTTP 诊断可触发。Gemini/agy 即便进程返回成功也检查结构化错误。新日志解析限 2 MiB；不凭回答正文、空回答通用提示或中文关键词推断。信号不足按原状态处理，可能漏停。触发后不再派新任务、重试或返工，等待在跑任务结束，剩余标 `skipped`，总览标 `【欠费,已停】`。

## 2. 怎么跑

```bash
# 只做派前检查（跨波次目录写冲突 + 反重力额度，不派活、不建留档目录，输出 <= 15 行）
python wave.py check wave_example.json
python wave.py check

# 先校验配置并预览批次、写任务书步骤、返工循环与命令（不产生任何子进程调用）
python wave.py run wave_example.json --team team.py --dry-run

# 正式运行一整波任务（输出开头先打印派前检查结果，结束后输出 <= 60 行汇总）
python wave.py run wave_example.json --team team.py --max-parallel 4

# 运行离线自测（42 项，使用系统临时目录、fake_team.py 和离线额度 mock，不运行真 team.py、不写真实 wave_runs/、不联网）
python wave.py --selftest
```

不传 `--team` 时会自动在 `wave.py` 同目录及上两级目录查找 `team.py`。

两套自测共用 `wave.py` 旁的 `selftest_tmp.py`，建议用 `-B`。由独立进程管理临时子目录，父进程中断后收到 EOF 清理；同时杀死整个进程树或断电不能保证清理。请事先将系统临时目录指向获准的可写位置。

配套钩子满额后仍放行上面的命令（在仓库根目录运行）。只信任正式脚本路径；可组合 `cd`、数字 `sleep` 与 `&&`，允许多个普通字面量变量赋值、重定向；解释器/搜索路径、调度台配置及回执控制变量、动态展开、混跑和替换 `--team` 不豁免。只有实际 `run` 才应触发记忆提醒，不含 `check`、自测和预览。
真实派活完成后，未成功更新项目记忆时，普通 Stop 通过 `additionalContext` 提醒 Claude 至多一次。只有任务号不算完成；未再触发 Stop、宿主拒绝命令改写或失败日志缺失时可能收不到。提醒不保证落笔。

## 3. 汇总怎么读

运行产物保存在 `wave.py` 同目录下的 `wave_runs/<时间>_<name>/`（详细过程全在运行目录中，不进汇总）：
- `state.json`：完整状态快照（含 `pid`、`pid_create_time`、`cwd`、`preflight` 派前检查结果、每条任务的 `norm_dir`/`phase`/`current_attempt`/`terminal`/`will_auto_retry_or_fix`、`plan_result`、`fix_rounds_used`、`fix_history` 与每轮 token），每次阶段或状态变化即原子重写。
- `<id>.plan.md` / `<id>.plan.log`：`goal` 模式写任务书的提示词与调用日志。
- `<id>.log` / `<id>.accept<N>.log`：正式派活与初次验收的完整输出。
- `<id>.fix<R>.md` / `<id>.fix<R>.log` / `<id>.fix<R>.accept<N>.log`：第 `R` 轮返工的任务书、派活日志与验收输出。
- `summary.md`：与标准输出末尾一致、不含派前检查的精简汇总（严格不超过 60 行）。

汇总格式示例：

```text
wave=example 成功=1 验收不过=0 卡住=1 失败=0 跳过=0 总耗时=23.0s 总token=2,300
- review | codex | ok | 终态·不再重试/返工 | fix=0 | 8.0s | 800 | - | 20300101_120000_codex_review
- parser | codex | stuck | 终态·不再重试/返工 | fix=1/2 | 15.0s | 1,500 | FAILED test_parser.py::test_empty | 20300101_120010_codex_parser_fix1
  原因: fix1: 连续两轮验收失败摘要相同 (accept1 exit=1) | FAILED test_parser.py::test_empty
```

- **第 1 行（总览）**：依次为（如触发则前置 `【欠费,已停】`）、波次名、成功/验收不过/卡住/失败（含超时）/跳过计数（若存在非终态任务附 `进行中=`/`排队=`）、总耗时、各轮汇总总 token。
- **任务行**：`id | 角色 | 状态 | 终态与自动重试/返工标注 | 返工轮次 | 耗时 | 各轮token合计 | 验收最后非空行(≤80字) | 留档目录名`；每条失败（及预算允许时的跳过）任务紧跟一行 `原因: ...`（任务过多时自动内联至行尾，确保总长严格不超过 60 行）。
- **原始输出**：只在相应的派活、验收或返工日志中查看。汇总只给每个失败的一条原因，不附输出正文；`ok` 任务不附原因。
- **退出码**：`run` 全部任务为 `ok` 且派前无冲突时返回 `0`，否则返回 `1`；`check`（无论是否传入 `wave.json`）仅在无配置错误、无目录冲突、无任务被拒且反重力额度正常放行（`allow`）时返回 `0`，额度不足/`disabled`/查不到或有冲突均返回 `1`。
