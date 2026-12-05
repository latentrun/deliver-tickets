# `deliver-tickets` 5 小时限额自动拉起设计方案

- **状态**：修订稿（v2，已吸收首轮评审意见，待复审确认）
- **基线提交**：`main` (`ccc0218`)
- **适用范围**：宿主机夜间/无人值守执行 `deliver-tickets` 单票或连续多票交付；不改变白天手动触发交互式使用的行为。

---

## 1. 背景、目标与非目标

### 1.1 背景
当前 `deliver-tickets` 通过双模型（Codex CLI + Antigravity `agy` CLI）完成“实现 → 验收 → 对立模型独立只读评审 → 门禁收口”的闭环，并已具备 `handoff.json` 持久化状态机与 `scripts/check-acceptance.py` 确定性门禁。

在夜间启动的长任务中，Codex 与 AGY 均存在 **5 小时滑动配额窗口**。任务通常执行 1 小时左右即可能因其中一方触达限额而中断，目前只能等次日人工重新拉起。

### 1.2 设计目标
1. **自动渡过 5 小时限额**：无需精确到分钟唤醒；限额解除后晚 15～30 分钟自动拉起继续执行即可，确保夜间启动后可无人值守跑到授权边界。
2. **严格遵守既有交付与安全协议**：完整保留双向角色分工（Codex/AGY 实现与对立模型只读评审）、`$tdd`、`handoff.json`、聚焦评审、P0/P1 两轮熔断、后台 job 单派工约束与 `scripts/check-acceptance.py`。
3. **一期范围克制、零外部依赖**：仅使用 Python 3 标准库；**一期只支持宿主机 Codex 作为夜间主控**（保留 AGY 作为实现方和独立只读评审方），不引入复杂多宿主抽象。

### 1.3 明确的非目标（防过度设计边界）
以下能力**明确不做**：
- **不做**精确重置时间/时区字符串解析（固定 20 分钟探测间隔已满足需求）。
- **不做**一期 AGY 夜间主控支持（不加 `--coordinator codex|agy`）与 `codex-job.py serve` 队列守护进程。
- **不做**会话失效后的自动跨票重建（一期会话失效直接安全停机，避免引入低频跨票恢复状态机与陈旧指针风险）。
- **不做**外部数据库、常驻系统服务框架、Web UI 监控面板、多账号轮换或通知网关 SDK。
- **不改动** `scripts/check-acceptance.py`、`scripts/codex-job.py`、`agents/openai.yaml` 与现有 19 项单测。

---

## 2. 遇到的问题与根因拆解

把现有仓库的实现约束与夜间无人值守场景对照后，共有 **6 个具体问题**需要解决：

| 编号 | 遇到的问题 | 根因分析 |
| --- | --- | --- |
| **P1** | **双断电点：主控与子执行器都可能撞 5 小时限额** | 主控（Codex 会话）与对立子执行器（AGY 实现/只读评审）各自维护独立 5 小时窗口，**任何一方**撞限额都会导致整条流程停摆。 |
| **P2** | **子执行器撞限额或长耗时运行，不能在主控工具调用内死等数小时** | 5 小时限额等待可能长达 1～4.5 小时，远超主控单次工具超时阈值；另外后台 worker 等待超时后可能仍在运行（参见 `references/cli-operation.md`），若盲目清空会话重开主控，会导致同一票被重复派工。 |
| **P3** | **停机意图与进程状态判定存在歧义风险** | 仅看 `stop.json` 可能把“写完 `done` 后被异常中断”误报为完成；仅看退出码会把“子执行器撞限额后主控体面停机”误判为完成；若扫描普通摘要/评审正文，又会把被测接口的 `429` 文案误判为限额并越过人工裁定点。 |
| **P4** | **主控权限边界与宿主机调用受限 AGY 的实测待确认** | 现有协议规定全权限仅限获授权的实现调用，独立评审必须只读；主控不应默认获得 `danger-full-access`。夜间宿主机 Codex 主控在预期权限下能否同时写运行目录并调用受限 AGY，需要在实现前实测确认。 |
| **P5** | **长时间盲等封顶、瞬态过载误等与 macOS 休眠漂移** | ① 若长期无恢复（如触达更长周期限制或账号异常），不能无限盲等；② 502/503/504/529/`capacity` 等瞬态错误不应白等 20 分钟，且偶发 503 不应刷新限额等待预算；③ macOS 夜间空闲休眠会使 `time.monotonic()` 或单次长睡眠漂移。 |
| **P6** | **多票连续交付缺少统一的运行级停机信号位置** | `handoff.json` 按票存放在各票自己的 task worktree 忽略目录内（建 worktree 前尚不存在）。外层脚本需要一个仓库外的固定位置来读取当次运行的停机信号与元数据。 |

---

## 3. 开源成熟方案调研与借鉴取舍

| 开源项目 | 成熟亮点 | 未直接采用的原因 | 本方案借鉴的部分 |
| --- | --- | --- | --- |
| **`umputun/ralphex`** | Go 外层进程、`wait_on_limit` 固定间隔盲等、三层错误/限额/瞬态模式匹配 | 强绑定自家 `docs/plans/*.md` 循环，不识别 `handoff.json`/`check-acceptance.py`、不保留原 `session_id`、不支持单次按票双向路由；内置 `agy-as-claude.sh` 为 AGY 1.0.2 旧版且写死 `--dangerously-skip-permissions` | **三层模式匹配优先级**（瞬态 → 限额 → 硬错）、**固定间隔盲等策略** |
| **`saaranshM/unsnooze`** | 跨多 CLI 监控、墙钟时间戳轮询抗休眠、优先以原 `session_id` 复活会话 | 面向交互式 TUI pane 抓取，管不到后台非交互子进程；精确重置时间解析对本需求过重 | **墙钟时间（`time.time()`）轮询**、**始终优先原地 `resume` 原会话 ID** |
| **`openai/symphony`** | 外置调度、按票隔离、Proof of Work 门禁 | Elixir/OTP 服务端架构过重且强绑定单引擎与 Linear | **外层进程只负责看护与恢复，不侵入既有交付协议** |
| **`mikeyobrien/ralph-orchestrator`** | Hat 多角色事件流编排 | 无原生 AGY 与 5h 限额挂起恢复机制 | 无额外引入 |

---

## 4. 总体方案设计

### 4.1 核心思路：宿主机薄看护外壳 + 严格判定优先级 + 本地等待原 job

在宿主机终端启动 `scripts/deliver-loop.py` 看护 Codex 主控：
- **任何一方撞 5 小时限额** → 冒泡到外层宿主机进程，按墙钟预算（默认 20 分钟探测一次、6 小时封顶）等待并**恢复原 `session_id`**；
- **后台 worker 仍在运行（工具等待超时）** → 主控上报 `wait_job` 与结果路径，外层保留原 `session_id`，**由本地进程等待该结果文件（零模型轮询）**，就绪后恢复原主控读取结果，杜绝重复派工；
- **票据边界主动换会话** → 仅在确认无运行中后台任务时通过 `handoff_continue` 清空会话并开启下一票新主控；
- **证据不足、人工裁定或会话失效** → 立即安全停机并输出日志路径，绝不猜测重试。

```mermaid
flowchart TD
    Start["宿主机终端启动 deliver-loop.py (tmux + caffeinate -i)"] --> Prep["归档并清除上一轮 stop.json，落盘 state.json"]
    Prep --> Launch["拉起 Codex 主控 (首次 exec 或 resume 原 session_id)"]
    Launch --> Collect["收集 exit_code / terminal_event / CLI 失败事件 / stderr / stop.json"]

    Collect --> R1{"有效 stop.json 且 outcome = human_decision?"}
    R1 -- "是" --> StopHuman["立刻停机等人裁定，退出码 2"]

    R1 -- "否" --> R2{"有效 stop.json 且 outcome = done?"}
    R2 -- "是，且 cli_ok (exit=0 且 turn.completed)" --> Done["全部授权票据完成，退出码 0"]
    R2 -- "是，但 !cli_ok (写完 done 后异常退出)" --> Fail["异常停机，退出码 1 (绝不报完成)"]

    R2 -- "否" --> R3{"有效 stop.json 且 cli_ok?"}
    R3 -- "outcome = quota_wait" --> QuotaBudget{"墙钟限额预算未耗尽 (<= 6h)?"}
    R3 -- "outcome = wait_job (含有效 result_path)" --> WaitJob["宿主机本地等待 result_path 就绪 (保留 session_id)"]
    R3 -- "outcome = handoff_continue (确认无运行中 job)" --> Fresh["清空 session_id，立即开新主控推进下一票"]

    R3 -- "否 (无有效 stop.json 或 !cli_ok)" --> CheckCliOk{"cli_ok 为真但漏写/写坏 stop.json?"}
    CheckCliOk -- "是" --> Fail
    CheckCliOk -- "否 (!cli_ok，主控异常退出)" --> Classify["仅扫描 CLI 失败事件与 CLI stderr 诊断 (不扫摘要/评审正文)"]

    Classify -- "瞬态错误 (502/503/529/capacity)" --> TransGate{"连续瞬态重试 < 3?"}
    TransGate -- "是" --> ShortSleep["短退避 30s/60s/120s 后 resume 原 ID (不刷新 6h 预算)"]
    TransGate -- "否" --> Fail

    Classify -- "明确配额限额" --> QuotaBudget
    Classify -- "会话失效 / 其他错误 / 证据不足" --> Fail

    QuotaBudget -- "是" --> LongSleep["墙钟睡眠 min(20m, 剩余预算)，保留原 session_id"]
    QuotaBudget -- "否" --> BudgetStop["限额等待预算耗尽 (6h)，停机退出码 3"]

    WaitJob -- "结果就绪" --> Prep
    WaitJob -- "本地等待超时" --> Fail
    LongSleep --> Prep
    ShortSleep --> Prep
    Fresh --> Prep
```

---

### 4.2 严格判定优先级规则（核心正确性约束）

沿用 `scripts/codex-job.py` 的成功标准，先计算两个确定性输入：
- `cli_ok = (exit_code == 0 and terminal_event == "turn.completed")`
- `stop = parse_valid_stop_json()`（要求文件存在、JSON 合法、且 `outcome` 属于约定白名单，字段类型合法；否则视为无效）

外层脚本**严格按以下 4 条优先级顺序**判定，禁止越级或隐式推断：

1. **规则 1（人工裁定最高优先）**：若存在有效 `stop.json` 且 `outcome == "human_decision"` → **无条件立即停机（退出码 `2`）**，绝不因其他信号覆盖重试。
2. **规则 2（完成必须同时满足终态与信号）**：若存在有效 `stop.json` 且 `outcome == "done"` → **仅当 `cli_ok` 为真**时才判定成功（退出码 `0`）；若 `exit_code != 0` 或缺失 `turn.completed`（例如写完 `done` 后进程被终止或异常退出），直接判异常停机（退出码 `1`），**绝不报完成**。
3. **规则 3（主动交接必须建立在 `cli_ok` 之上）**：若存在有效 `stop.json` 且 `cli_ok` 为真：
   - `outcome == "quota_wait"` → 进入 6 小时墙钟限额等待预算，保持原 `session_id` 等待并 `resume`；
   - `outcome == "wait_job"` → 校验 `result_path` 为合法绝对路径，由宿主机本地等待该结果文件出现后（零模型调用），恢复原 `session_id` 先读取结果；若 `result_path` 缺失/非法或等待超限则停机（退出码 `1`）；
   - `outcome == "handoff_continue"` → 仅用于**确认无运行中后台任务**的票据边界/上下文换新，清空 `session_id` 并以主控提供的交接上下文开新会话（设连续无进展保护上限，默认最多 3 次）。
4. **规则 4（无有效信号或主控异常退出）**：
   - 若 `cli_ok` 为真但无有效 `stop.json`（主控正常退出但漏写或写坏信号）→ **不扫描 `summary.txt`、assistant 消息或工具输出**，直接停机（退出码 `1`）并输出 `summary.txt` 与日志路径交由人工核查；
   - 若 `cli_ok` 为假（主控非 0 退出或 `turn.failed` / 缺失终态）→ **仅检查可归因于 CLI 本身的失败诊断源**：
     - Codex JSONL 中的结构化失败/错误事件（`type == "error"`、`type == "turn.failed"` 里的 `error` 字段）；
     - `stderr.log` 中由 `codex` CLI 自身输出的错误诊断行；
     - **严禁扫描** `summary.txt`、assistant 文本输出、命令工具输出或评审正文（避免被测代码/接口文档里偶然提及的 `429 Too Many Requests` 触发误重试）。
     - 按 `瞬态错误 → 配额限额 → 硬错误/证据不足` 判定；凡证据不足或明确“会话不存在/失效”，**立即停机（退出码 `1`）**。

---

### 4.3 `scripts/deliver-loop.py` 接口与关键机制

定位：约 150～180 行纯 Python 3 标准库脚本，一期仅看护宿主机 Codex 主控。

1. **启动命令示例**：
   ```sh
   # 在 tmux 中运行；-- 之后透传实际获授权的主控模型与权限参数（不默认写死 danger-full-access）
   caffeinate -i python3 scripts/deliver-loop.py \
     --repo /abs/path/to/target-repo \
     --prompt-file /abs/path/to/task-brief.md \
     --wait 20m \
     --max-wait 6h \
     -- -m gpt-6.2-sol -c 'model_reasoning_effort="high"' <authorized_coordinator_flags>
   ```
   参数列表（最小集合）：
   - `--repo <path>`：目标项目仓库路径（主控启动的 `cwd`）。
   - `--prompt-file <path>`：初始交付指令（含 `$deliver-tickets`、授权票据清单与边界）。
   - `--run-dir <path>`：私有运行目录（默认 `~/.local/state/deliver-tickets/runs/<timestamp>-<pid>/`，权限 `0700`，位于仓库外）。
   - `--wait <duration>`：限额探测间隔，默认 `20m`（支持 `s`/`m`/`h`）。
   - `--max-wait <duration>`：单次连续限额等待的墙钟预算上限，默认 `6h`。
   - `--job-wait-timeout <duration>`：`wait_job` 模式下宿主机本地等待后台任务结果文件的最长时限，默认 `2h`。
   - `--resume-run <run_dir>`：终端或机器重启后指向原运行目录接续（手动重新拉起时重置本轮 6h 墙钟预算）。
   - `-- <codex_flags>`：透传给 Codex 主控的模型与权限参数。

2. **Codex 新跑与续跑参数处理（严格对齐 `references/cli-operation.md`）**：
   - 新跑：`codex exec --json -o <summary> <codex_flags...> -`（stdin 读 prompt）；从 `thread.started` 提取 `thread_id`；提取末条 `turn.completed` / `turn.failed` 及错误事件。
   - 续跑：`codex exec resume --json -o <summary> <resume_flags...> <session_id> -`（自动把 `-s <mode>` / `--sandbox <mode>` 转为 `-c 'sandbox_mode="<mode>"'`，兼容 Codex CLI 0.173.0 `exec resume` 参数规则）。

3. **墙钟等待预算与防休眠策略**：
   - **墙钟预算（从首次明确限额开始计时）**：当本轮连续受阻首次触发限额（`stop.json (quota_wait)` 或 CLI 限额错误）时记录 `first_quota_at = time.time()`，截止时间 `budget_deadline = first_quota_at + max_wait`（默认 `6h`）。
   - **偶发瞬态错误不刷新预算**：在 `budget_deadline` 生效期间，若某次恢复探测恰好遇到 `503` / `capacity` 等瞬态错误并走短退避（`30s → 60s → 120s`，连续最多 3 次），**保留原有 `first_quota_at` 与 `budget_deadline` 不变**。
   - **何时清零预算**：仅当主控某轮运行满足 `cli_ok` 且结果不是 `quota_wait`（即真实取得进展：`done` / `wait_job` / `handoff_continue`）时，清空 `first_quota_at` 与瞬态重试计数。
   - **精确封顶**：每次限额睡眠前计算 `remaining = budget_deadline - time.time()`；若 `remaining <= 0`，立即停机返回退出码 `3` 并明确提示“**限额等待预算已耗尽（已等待满 6h）**”（不做“必为周限额”的推断）；否则睡眠 `min(wait_seconds, remaining)`，以 `30s` 步长比对墙钟 `time.time()` 抗 macOS 休眠漂移。

4. **会话恢复策略（一期严格单路径）**：
   - 限额等待与瞬态退避期间**始终恢复原 `session_id`**，绝不因连续失败次数自动清空会话开新主控。
   - 若遇到明确的“会话不存在/已失效”或其他无法归因于限额/瞬态的失败，直接停机（退出码 `1`）并打印 `state.json` 与日志路径由人工接手。

---

### 4.4 停机信号 `stop.json` 规范

`deliver-loop.py` 在初始提示词末尾追加简短约定，要求主控在主动停机前原子写入外层指定的 `<run-dir>/stop.json`（每轮拉起前由外层归档到 `attempts/NNN-stop.json` 并删除旧文件）：

```json
{
  "outcome": "quota_wait",
  "provider": "agy",
  "handoff": "/abs/path/to/task-worktree/.deliver-tickets/TICKET-42/handoff.json",
  "result_path": null,
  "summary": "AGY reviewer hit quota during final review; worktree and review session saved in handoff.json."
}
```

| `outcome` | 允许前提 | 必填附加字段 | 外层动作 | 退出码 |
| --- | --- | --- | --- | --- |
| `done` | `cli_ok == true` | `summary` | 正常结束并输出汇总（`!cli_ok` 则报 `1`） | `0` |
| `human_decision` | 任意（最高优先） | `summary` | 立刻停机等待人工拍板 | `2` |
| `quota_wait` | `cli_ok == true` | `summary`（可选 `provider` / `handoff`） | 计入 6h 墙钟预算，睡 20m 后 `resume` 原 `session_id` | 循环（超预算 `3`） |
| `wait_job` | `cli_ok == true` | `result_path`（绝对路径）、`summary` | **保留原 `session_id`**，本地轮询等待 `result_path` 出现后 `resume` 原主控先读结果（超时报 `1`） | 循环（超时 `1`） |
| `handoff_continue` | `cli_ok == true` 且**无运行中后台任务** | `summary`（可选 `handoff`） | 仅用于票据边界/上下文换新：清空 `session_id`，带交接摘要与 `handoff` 路径开新主控（连续上限 3 次） | 循环 |

---

### 4.5 主控权限与双 CLI 互调前置条件（解决 P4）

- **不预设 `danger-full-access`**：`deliver-loop.py` 不默认注入全权限参数，遵循 `references/cli-operation.md` 的最小权限原则。
- **实施前必须先做真实权限探测**（见 7.1）：用准备实际部署的 Codex 主控权限，分别验证：
  1. 能否向仓库外的 `<run-dir>/stop.json` 和目标 worktree 的 `handoff.json` 写入；
  2. 能否直接调用受限只读的 `agy` 完成一次极小只读请求；
  3. 能否按既有规则拉起获授权的实现 CLI（Codex 或 AGY）。
- **若探测受阻**：先定位具体失败的调用方向和权限原因；如果只有放开主控权限才能跑通，明确将其列为**人工审批的显式授权前提**，而不是静默默认开启。

---

## 5. 对现有仓库的最小改动范围

| 文件 | 变更类型 | 说明 |
| --- | --- | --- |
| `scripts/deliver-loop.py` | **新增**（~160 行） | 宿主机 Codex 主控看护脚本（纯 Python 3 标准库） |
| `tests/test_deliver_loop.py` | **新增**（~160 行） | 本地 mock 单测，覆盖严格判定优先级、反例与预算边界 |
| `references/cli-operation.md` | **小幅增补**（~25 行） | 补充过夜自动续跑章节（`deliver-loop.py` 用法、`stop.json` 与 `wait_job` 约定） |
| `SKILL.md` | **保持不动** | 保持 29 行极简，不影响日常交互式使用 |
| `scripts/check-acceptance.py` | **零改动** | 现有验收门禁与 12 项单测完全不变 |
| `scripts/codex-job.py` | **零改动** | 一期不新增 `serve`，7 项单测完全不变 |
| `agents/openai.yaml` | **零改动** | 保持显式触发策略不变 |

---

## 6. 典型夜间故障场景推演

| 夜间真实场景 | 信号与状态 | 系统行为 | 预期结果 |
| --- | --- | --- | --- |
| **1. Codex 主控自己撞 5h 限额** | `!cli_ok`，无 `stop.json`，JSONL `error`/`turn.failed` 或 CLI `stderr` 命中限额词 | 启动 6h 墙钟预算，睡 20m，**恢复原 `session_id`** | 限额解除后 20m 内自动续跑 |
| **2. AGY 评审方撞 5h 限额** | AGY 失败返回 → 主控保存 `handoff.json` 写 `stop.json (quota_wait)` 且 `cli_ok` | 计入 6h 墙钟预算，睡 20m，恢复原 `session_id` 复跑评审 | 不触发工具超时，解封后自动完成评审 |
| **3. 后台 worker 超时仍在运行** | 主控写 `stop.json (wait_job, result_path=...)` 且 `cli_ok` | **保留原 `session_id`**，宿主机本地等 `result_path` 出现后再 `resume` | 零模型轮询，杜绝重复派工 |
| **4. 限额等待期间穿插一次 503** | `!cli_ok`，CLI 失败事件命中瞬态错误词 | 短退避 30s/60s/120s 后 `resume`，**不刷新 6h 墙钟预算** | 瞬态抖动快速自愈，总等待仍严格封顶 6h |
| **5. 写完 `done` 后进程异常中断** | `stop.json (done)` 存在，但 `exit_code != 0` 或缺 `turn.completed` | 规则 2 拦截：判定异常停机，退出码 `1` | 绝不把半截失败误报为完成 |
| **6. 漏写 `stop.json`，摘要含 `429`** | `cli_ok` 但无有效 `stop.json`，`summary.txt` 含 `"429 Too Many Requests"` | 规则 4 拦截：不扫摘要，直接停机，退出码 `1` | 绝不越过人工检查点误触发重试 |
| **7. 会话失效 / 人工裁定 / 预算耗尽** | 会话不存在 / `human_decision` / 超出 6h 墙钟预算 | 分别安全停机，退出码 `1` / `2` / `3`，保留 `state.json` | 不盲开新会话污染跨票状态，不无限空转 |

---

## 7. 实施前前置验证与测试计划

### 7.1 实施前本机实测（先验证再动代码）
1. **预期权限下的三项连通性探测**：使用计划实际部署的主控权限运行 `codex exec`，实测确认：① 可写入 `<run-dir>/stop.json` 与 worktree 忽略目录中的 `handoff.json`；② 可拉起受限只读 `agy` 完成一次极小只读请求；③ 可按既有规则拉起获授权的实现 CLI。若任一项失败，先定位失败方向与权限原因再定夺。
2. **真实限额事件核对**：核对本机 Codex CLI 0.173.0 撞限额时的 JSONL `error` / `turn.failed` 与 `stderr` 字段格式，确认 `QUOTA_PATTERNS` 与解析字段准确。

### 7.2 自动化单元测试（纯本地 mock，优先覆盖关键反例）
沿用 `python3 -B -m unittest discover -s tests -v`，为 `scripts/deliver-loop.py` 补齐测试，**优先覆盖以下 3 个核心反例**：
1. **`done` 后异常退出反例**：写入 `stop.json (done)` 但进程返回非 0 或缺少 `turn.completed` → 必须返回退出码 `1`，绝不报成功；
2. **摘要提及 `429` 反例**：主控漏写 `stop.json`（或非 0 退出），`summary.txt` / assistant 正文 / 工具输出含 `"429 Too Many Requests"` 但 CLI 失败诊断中无配额错误 → 必须停机返回退出码 `1`，绝不触发限额等待；
3. **后台任务仍在运行反例**：主控写入 `stop.json (wait_job, result_path=...)` → 外层保留原 `session_id`、本地等待结果文件出现后再 `resume` 原主控，期间不清空会话、不触发新主控重复派工；若结果文件超限未出现则安全停机返回 `1`。

其余必测用例：
- Codex 新跑与 `resume` 参数构造（含 `-s` / `--sandbox` 转 `-c sandbox_mode=...`）；
- `human_decision` 无条件优先停机（退出码 `2`）；
- `quota_wait` 与主控自身限额的 6 小时墙钟预算控制：穿插瞬态 `503` 重试不刷新预算，到达 6h 严格停机（退出码 `3`），真实推进后清零预算；
- 会话失效直接停机（退出码 `1`），不自动降级开新会话；
- `handoff_continue` 票据边界换新会话及连续无进展保护上限；
- `--resume-run` 从 `state.json` 接续且重置新 6h 预算。

### 7.3 最小端到端演练
在临时合成 Git 仓库中，使用 mock `codex` 脚本演练：
1. 限额触发 → 缩短为 2 秒等待 → `resume` 原会话 → 正常写入 `stop.json (done)` 成功收口；
2. `wait_job` 触发 → 后台异步延迟 2 秒落盘 `result.json` → 外层本地等齐后 `resume` 原会话读取结果并收口。

---

## 8. 评审结论汇总与下一步

本修订版已按首轮评审意见收窄一期范围并修正 4 项正确性与协议冲突问题：
- 一期锁定 **宿主机 Codex 主控**，不默认 `danger-full-access`，删去 AGY 主控分支与 `codex-job.py serve`；
- 拆分 `wait_job`（保留原会话 + 本地等结果文件）与 `handoff_continue`（仅票据边界换会话）；
- 确立 4 条严格判定优先级，杜绝 `done` 后中断误报完成及摘要 `429` 误触发重试；
- 删除连续 `resume` 失败自动开新会话（一期会话失效即停机），改用 6 小时墙钟预算封顶且 503 不刷新预算。

**下一步建议**：
1. 复审确认本修订稿；
2. 执行 7.1 节的本机预期权限探测（验证 Codex 主控直调受限 AGY 与写运行目录）；
3. 探测通过后，在当前 worktree（`docs/quota-auto-resume-design`）进入 `scripts/deliver-loop.py` 与单元测试实现。
