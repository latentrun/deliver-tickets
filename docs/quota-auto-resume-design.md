# `deliver-tickets` 5 小时限额自动拉起设计方案

- **状态**：已定稿（v4，已纳入 7.1 本机实测结论与评审决策，进入一期实现）
- **基线提交**：`main` (`ccc0218`)
- **适用范围**：宿主机夜间/无人值守执行 `deliver-tickets` 单票或连续多票交付；不改变白天手动触发交互式使用的行为。

---

## 1. 背景、目标与非目标

### 1.1 背景
当前 `deliver-tickets` 通过双模型（Codex CLI + Antigravity `agy` CLI）完成“实现 → 验收 → 对立模型独立只读评审 → 门禁收口”的闭环，并已具备 `handoff.json` 持久化状态机与 `scripts/check-acceptance.py` 确定性门禁。

在夜间启动的长任务中，Codex 与 AGY 均存在 **5 小时滑动配额窗口**。任务通常执行 1 小时左右即可能因其中一方触达限额而中断，目前只能等次日人工重新拉起。

### 1.2 设计目标
1. **自动渡过 5 小时限额**：无需精确到分钟唤醒；限额解除后晚 15～30 分钟自动拉起原主控继续执行，确保夜间启动后可无人值守跑到授权边界。
2. **严格遵守既有交付与安全协议**：完整保留双向角色分工（Codex/AGY 实现与对立模型只读评审）、`$tdd`、`handoff.json`、聚焦评审、P0/P1 两轮熔断、后台 job 单派工约束与 `scripts/check-acceptance.py`。
3. **一期极简收敛、零外部依赖**：仅使用 Python 3 标准库；**一期只支持宿主机 Codex 单主控、单 `session_id` 贯穿全程**（保留 AGY 作为实现方和独立只读评审方）。

### 1.3 明确的非目标（一期刻意砍掉的范围）
以下能力**一期明确不做**，避免引入状态复杂性与并发隐患：
- **不做**精确重置时间/时区字符串解析（固定 20 分钟探测间隔已满足需求）。
- **不做**一期 AGY 夜间主控（不加 `--coordinator codex|agy`）、`codex-job.py serve` 队列守护进程，以及一期 AGY 结果发布器（`agy-job.py`；一期 `wait_job` 仅覆盖已有结果发布方的 job，AGY 仍由 Codex 主控同步调用）。
- **不做** `handoff_continue` 自动换新会话与会话失效后自动重建（沿用同一主控即可推进多票；会话失效直接停机交人，避免新主控丢失原授权边界或读到陈旧交接指针）。
- **不做** `--resume-run` 宿主机重启自动接管（避免引入运行目录互斥锁及重启后恢复 `wait_job` 导致重复派工的复杂度；`state.json` 仅作只读现场记录，宿主机重启由人工接手）。
- **不做**外部数据库、常驻守护框架、Web UI 面板、多账号轮换或通知网关 SDK。
- **不改动** `SKILL.md`、`scripts/check-acceptance.py`、`scripts/codex-job.py`、`agents/openai.yaml` 与现有 19 项单测。

---

## 2. 遇到的问题与根因拆解

把现有仓库的实现约束与夜间无人值守场景对照后，共有 **6 个具体问题**需要解决：

| 编号 | 遇到的问题 | 根因分析 |
| --- | --- | --- |
| **P1** | **双断电点：主控与子执行器都可能撞 5 小时限额** | 主控（Codex 会话）与对立子执行器（AGY 实现/只读评审）各自维护独立 5 小时窗口，**任何一方**撞限额都会导致整条流程停摆。 |
| **P2** | **子执行器撞限额或长耗时运行，不能在主控工具调用内死等，且 AGY 缺少结果发布方** | ① 5 小时等待远超主控工具超时；② 后台 worker 等待超时后可能仍在运行（见 `references/cli-operation.md`），盲目重派会导致同一票并发冲突；③ 现有 `codex-job.py` 仅为 Codex 原子发布 `result.json`，直调 AGY 只输出事件流，若原主控退出后无独立本地进程收取 AGY 终态并原子发布，宿主机等待方将一直等到超时。 |
| **P3** | **停机信号、退出码、终态与错误源的判定存在误判风险** | 仅看 `stop.json` 会把“写完 `done` 后被中断”误报完成；仅看退出码会把“子执行器限额后主控体面停机”误判完成；扫摘要/评审正文会把接口 `429` 误当限额；首次启动未产生 `session_id` 或同一轮中途 503 后最终报会话失效时，错误归因会导致无效盲等或错误重试。 |
| **P4** | **主控权限边界与 `codex-cli 0.174.0` 参数不对称（已实测定位）** | 本机实测（`codex-cli 0.174.0` + `agy 1.5.24`）证实：① `workspace-write` 下 `.git/` 只读导致 `git worktree add` 失败，且 AGY 写 `~/.gemini/antigravity-cli/conversations/` 被拒导致会话无法持久化续跑，夜间主控需显式授权 `danger-full-access`；② `codex exec resume` 缺少 `-s`/`--add-dir`/`-C`/`-p`/`--approve-for-me`，若启动时不校验转换会在半夜首次 `resume` 崩溃。 |
| **P5** | **6 小时预算封顶、503 穿插计数与 macOS 休眠漂移** | ① 预算若只在睡前检查，临近截止点遇 `503` 或睡满剩余秒数后仍会超时启动主控；② 穿插在限额间的 `503` 不应刷新 6 小时预算，但明确限额后应清零连续 `503` 计数；③ macOS 夜间休眠可能使单调时钟漂移或唤醒晚于截止点。 |
| **P6** | **多票连续交付缺少统一的运行级停机信号位置** | `handoff.json` 按票位于各自 task worktree 的忽略目录内（建 worktree 前尚不存在）。外层脚本需要仓库外固定位置读写当次运行的状态与停机信号。 |

---

## 3. 开源成熟方案调研与借鉴取舍

| 开源项目 | 成熟亮点 | 未直接采用的原因 | 本方案借鉴的部分 |
| --- | --- | --- | --- |
| **`umputun/ralphex`** | Go 外层进程、`wait_on_limit` 固定间隔盲等、三层错误/限额/瞬态模式匹配 | 强绑定自家 `docs/plans/*.md` 循环，不识别 `handoff.json`/`check-acceptance.py`、不保留原 `session_id`、不支持单次按票双向路由；内置 `agy-as-claude.sh` 为 AGY 1.0.2 旧版且写死 `--dangerously-skip-permissions` | **固定间隔盲等策略**、**分层错误/限额分类思想** |
| **`saaranshM/unsnooze`** | 跨多 CLI 监控、墙钟时间戳轮询抗休眠、优先以原 `session_id` 复活会话 | 面向交互式 TUI pane 抓取，管不到后台非交互子进程；精确重置时间解析对本需求过重 | **墙钟时间（`time.time()`）检查**、**单 `session_id` 原地 `resume`** |
| **`openai/symphony`** | 外置调度、按票隔离、Proof of Work 门禁 | Elixir/OTP 服务端架构过重且强绑定单引擎与 Linear | **外层进程只负责看护与恢复，不侵入既有交付协议** |
| **`mikeyobrien/ralph-orchestrator`** | Hat 多角色事件流编排 | 无原生 AGY 与 5h 限额挂起恢复机制 | 无额外引入 |

---

## 4. 总体方案设计

### 4.1 核心思路：宿主机薄看护外壳 + 严格判定 + 预算双重门禁

在宿主机终端启动 `scripts/deliver-loop.py` 看护唯一的 Codex 主控会话（单 `session_id` 贯穿全程）：
- **任何一方撞 5 小时限额** → 冒泡到外层宿主机进程，先确认持有确切 `session_id` 且在 6 小时墙钟预算内，睡 20 分钟、醒来再查一次预算后**恢复原 `session_id`**；
- **具备结果发布方的后台 job 超时仍在运行** → 主控上报 `wait_job` 与本轮专属的 `result_path`（已登记在本票 `handoff.json`），外层保留原 `session_id`，**由本地进程等该结果文件就绪（零模型调用）**后恢复原主控先读结果；
- **无确切 `session_id`、证据不足、会话失效、人工裁定或预算耗尽** → 立即安全停机并输出日志与现场路径。

```mermaid
flowchart TD
    Start["宿主机终端启动 deliver-loop.py (tmux + caffeinate -i)"] --> Prep["归档并清除上一轮 stop.json，落盘 state.json"]
    Prep --> Launch["拉起 Codex 主控 (首次 exec 或 resume 原 session_id)"]
    Launch --> Collect["收集 exit_code / session_id / terminal_event / 最终失败事件 / stderr / stop.json"]

    Collect --> R1{"有效 stop.json 且 outcome = human_decision?"}
    R1 -- "是" --> StopHuman["立刻停机等人裁定，退出码 2"]

    R1 -- "否" --> R2{"有效 stop.json 且 outcome = done?"}
    R2 -- "是，且 cli_ok (exit=0 且 turn.completed)" --> Done["全部授权票据完成，退出码 0"]
    R2 -- "是，但 !cli_ok" --> Fail["异常停机，退出码 1 (绝不报完成)"]

    R2 -- "否" --> R3{"有效 stop.json 且 cli_ok?"}
    R3 -- "outcome = quota_wait" --> HasSidQ{"已持有确切 session_id?"}
    R3 -- "outcome = wait_job (专属 result_path 且有发布方)" --> HasSidJ{"已持有确切 session_id?"}

    R3 -- "否 (无有效 stop.json 或 !cli_ok)" --> CheckCliOk{"cli_ok 为真但漏写/写坏 stop.json?"}
    CheckCliOk -- "是" --> Fail
    CheckCliOk -- "否 (!cli_ok)" --> HasSidE{"已持有确切 session_id?"}

    HasSidQ -- "否" --> Fail
    HasSidQ -- "是" --> EnterQuota["清零 503 连击数；初始化/沿用 6h 墙钟截止时间"]

    HasSidJ -- "否" --> Fail
    HasSidJ -- "是" --> WaitJob["宿主机本地等专属 result_path 就绪 (保留 session_id)"]

    HasSidE -- "否 (首次即失败)" --> Fail
    HasSidE -- "是" --> Classify["仅按最终失败事件判定 (次选 CLI stderr，禁扫摘要/正文)"]

    Classify -- "明确硬错 / 会话失效 / 证据不足" --> Fail
    Classify -- "明确配额限额" --> EnterQuota
    Classify -- "最终原因为瞬态错误 (502/503/529/capacity)" --> TransGate{"连续瞬态数 < 3?"}
    TransGate -- "否" --> Fail
    TransGate -- "是" --> SleepGate["预算门禁 (若预算激活: now + 计划等待 < deadline?)"]

    EnterQuota --> SleepGate
    SleepGate -- "超预算" --> BudgetStop["限额等待预算耗尽 (6h)，停机退出码 3"]
    SleepGate -- "未超预算" --> Sleep["墙钟轮询睡眠 (限额 20m / 瞬态 30s,60s,120s)"]
    Sleep --> WakeGate{"醒来再查墙钟 (若预算激活: now < deadline?)"}
    WakeGate -- "已到/超截止点" --> BudgetStop
    WakeGate -- "未超预算" --> Prep

    WaitJob -- "结果就绪" --> Prep
    WaitJob -- "本地等待超时" --> Fail
```

---

### 4.2 严格判定优先级与分类规则（核心正确性约束）

沿用 `scripts/codex-job.py` 的成功标准，先计算：
- `cli_ok = (exit_code == 0 and terminal_event == "turn.completed")`
- `session_id`：仅在首次启动时由 `thread.started` 确立；后续 `resume` 若返回不同 `thread_id` 则立刻停机（退出码 `1`），绝不静默覆盖原会话。
- `stop = parse_valid_stop_json()`（要求文件存在、JSON 合法、`outcome` 在 4 项白名单内、必填字段合法；否则视为无效）

按以下 **5 条严格规则**判定：

1. **规则 1（人工裁定最高优先）**：存在有效 `stop.json` 且 `outcome == "human_decision"` → **无条件立刻停机（退出码 `2`）**。
2. **规则 2（完成必须终态与信号同时成立）**：存在有效 `stop.json` 且 `outcome == "done"` → **仅当 `cli_ok` 为真**时成功结束（退出码 `0`）；若 `exit_code != 0` 或缺 `turn.completed`，立刻判异常停机（退出码 `1`），**绝不报完成**。
3. **规则 3（主动交接需同时满足 `cli_ok` 与持有 `session_id`）**：存在有效 `stop.json` 且 `cli_ok` 为真、且已持有确切 `session_id`：
   - `outcome == "quota_wait"` → 清零连续瞬态错误计数，进入/沿用 6 小时墙钟预算，睡 20 分钟后 `resume` 原 `session_id`；
   - `outcome == "wait_job"` → 校验 `handoff` 与 `result_path` 均为绝对路径，并只读核对 `handoff.json` 中登记的 `pending_job` 未完成且 `pending_job.result_path` 与之精确匹配；**保留已激活的 6 小时预算不变**，宿主机本地等待结果文件出现（等待与启动前均检查同一预算），就绪后恢复原 `session_id` 先读取结果；若读取该结果的首次 `resume` 遇 `503`/限额，重试时继续保留“先读该 `result_path`”指令直至主控成功完成该轮；校验失败或超时则停机（退出码 `1`）。
   - 若缺失 `session_id`，直接停机（退出码 `1`）。
4. **规则 4（漏写/写坏信号安全停机）**：若 `cli_ok` 为真但无有效 `stop.json` → **不扫描摘要或正文**，直接停机（退出码 `1`）并输出 `summary.txt` 与日志路径交由人工核查。
5. **规则 5（主控异常退出：先查 `session_id`，再按最终失败原因判定）**：若 `cli_ok` 为假：
   - **前置检查**：若尚未持有确切 `session_id`（例如首次 `exec` 在 `thread.started` 前即失败）→ **立刻停机（退出码 `1`）**，绝不进入盲等；
   - **诊断来源限定**：保留事件先后顺序——若中途 `error` 之后又出现推进事件（`item.*`/`turn.started`/`turn.completed`）则清空该过时错误，优先读取末条 `turn.failed` 自带错误（若无则仅取其前尚未被推进事件清空的 `error`）；仅当 JSONL 无 `turn.failed` 且无末尾未恢复错误时，才回退读取 `stderr.log` 的最后一条 `Error:` 诊断块（或末条非噪声行）。**严禁扫描** `summary.txt`、assistant 文本、工具输出、评审正文或历史多行 `stderr`。
   - **最终失败原因优先级**：
     1. **硬错 / 明确会话失效优先停机**：若最终失败原因命中明确不可恢复错误（如 `no rollout found for thread id`、`thread/resume failed`、`session not found`、`thread not found`、`invalid_api_key`、`unexpected argument` / 参数错）→ **无条件立即停机（退出码 `1`）**，即使该轮中途日志曾出现过 `503`；
     2. **明确配额限额**：命中 Codex 配额错误（`usage_limit_exceeded`、`You've hit your usage limit`、`rate limit reached`、`Rate limit exceeded`、`429 Too Many Requests`、`insufficient_quota`、`quota exceeded`）→ 清零连续瞬态错误计数，进入/沿用 6 小时墙钟预算；
     3. **明确瞬态错误**：仅当**最终失败原因**本身为瞬态错误（`API Error: 529`、`502`、`503`、`504`、`MODEL_CAPACITY_EXHAUSTED`、`Selected model is at capacity`、`overloaded_error`、`ECONNRESET`、`stream disconnected`）→ 连续瞬态退避重试最多 3 次（`30s → 60s → 120s`），第 4 次连续失败停机（退出码 `1`），**且受当前 6 小时墙钟预算约束**；
     4. **其他 / 证据不足** → 立即停机（退出码 `1`）。

---

### 4.3 6 小时墙钟预算与 `scripts/deliver-loop.py` 接口

定位：约 130～160 行纯 Python 3 标准库脚本，一期仅看护宿主机 Codex 单主控。

1. **启动命令示例**：
   ```sh
   # 在 tmux 中运行；-- 之后显式透传已授权的主控模型与权限参数（实测夜间主控需 danger-full-access）
   caffeinate -i python3 scripts/deliver-loop.py \
     --repo /abs/path/to/target-repo \
     --prompt-file /abs/path/to/task-brief.md \
     --wait 20m \
     --max-wait 6h \
     -- -m gpt-6.2-sol -c 'model_reasoning_effort="high"' -s danger-full-access -c 'approval_policy="never"'
   ```
   最小参数集合（已移除 `--coordinator` 与 `--resume-run`）：
   - `--repo <path>`：目标项目仓库路径（始终经 `subprocess.run(..., cwd=repo)` 传入，不依赖 `exec resume` 缺失的 `-C`）。
   - `--prompt-file <path>`：初始交付指令（含 `$deliver-tickets`、授权票据清单与边界）。
   - `--run-dir <path>`：全新私有运行目录（默认 `~/.local/state/deliver-tickets/runs/<timestamp>-<pid>/`，权限 `0700`，**必须位于目标仓库及 Git 工作树之外**，否则创建前即报错拒绝；且**独占创建**，若目录已存在则在任何 `chmod`/写/删操作之前立即报错退出，绝不破坏上次运行现场；`state.json` 仅作只读现场记录）。
   - `--wait <duration>`：限额探测间隔，默认 `20m`（支持 `s`/`m`/`h`）。
   - `--max-wait <duration>`：**本次运行自首次限额起，允许自动续跑的墙钟窗口**，默认 `6h`（首次限额确立截止时间后沿用到本次运行结束；例如 00:00 首次限额、00:20 恢复并正常工作到 06:05 再次遇限额，将直接退出 `3`）。
   - `--job-wait-timeout <duration>`：`wait_job` 本地等待结果文件的严格时限，默认 `2h`（到达或超过该时限即停机报 `1`，不再采信超时后才出现的结果文件）。
   - `--codex-bin <path>`：Codex 可执行文件路径，默认 `codex`（便于无副作用本地演练与测试）。
   - `-- <codex_flags>`：透传给 Codex 主控的模型与权限参数。**启动时即完成 `resume` 兼容性校验与映射（含紧凑短参数写法如 `-sworkspace-write`、`-C/tmp`、`-pwork`、`-oout.txt`）**：`-s`/`--sandbox` 映射为 `-c sandbox_mode="..."`，`--add-dir` 映射为 `-c sandbox_workspace_write.writable_roots=[...]`；对 `exec resume` 不支持或破坏续跑的参数（`-C`/`--cd`、`-p`/`--profile`、`--approve-for-me`、`--color`、`--ephemeral`、`--oss`、`--local-provider`、`--last`、`--all`）以及脚本自管参数（`--json`、`-o`、`--output-last-message`、`-h`/`--help`、`-V`/`--version`）**启动瞬间报错退出**，避免首轮正常、半夜首次 `resume` 才崩溃。

2. **6 小时墙钟预算的双重门禁与连击数隔离**：
   - **预算启动**：本轮运行首次触发明确限额时记录 `budget_deadline = time.time() + max_wait`（默认 `6h`）。
   - **长等、短退避与 `wait_job` 统一受同一截止时间封顶**：只要 `budget_deadline` 已激活，无论是限额长等（`20m`）、瞬态短退避（`30s/60s/120s`）还是 `wait_job` 本地等待，均保留同一 `budget_deadline` 不清空，并过两道门禁：
     1. **睡前门禁**：若 `time.time() + planned_sleep >= budget_deadline`，说明按计划等待后已触及或越过 6 小时上限，**不进入必然超时的睡眠，立即停机返回退出码 `3`**（提示“限额等待预算已耗尽”）；
     2. **醒后/结果就绪启动前门禁**：睡眠或 `wait_job` 等待结束、**真正执行自动 `resume` 之前**，再读一次 `time.time()`；若 `time.time() >= budget_deadline`，**立即停机返回退出码 `3`**，绝不在原截止点之后额外拉起主控。
   - **连击数与预算解耦**：
     - 遇到明确限额或 `wait_job` 正常交接时：**清零 `consecutive_transient_errors`**，**保留 `budget_deadline` 不变**（防止被限额隔开的 4 次偶发 503 累加触发硬错，也防止 `wait_job` 延长预算）；
     - 遇到瞬态错误时：依次退避 `30s → 60s → 120s` 重试，**第 4 次连续瞬态失败停机（退出码 `1`）**，且**不刷新 `budget_deadline`**。

---

### 4.4 `stop.json` 规范与 `wait_job` 结果发布前提

`deliver-loop.py` 在初始提示词末尾追加简短约定，要求主控主动停机前原子写入 `<run-dir>/stop.json`（每轮启动前由外层归档到 `attempts/NNN-stop.json` 并删除旧文件）：

| `outcome` | 允许前提 | 必填附加字段 | 外层动作 | 退出码 |
| --- | --- | --- | --- | --- |
| `done` | `cli_ok == true` | `summary` | 正常结束并输出汇总（`!cli_ok` 报 `1`） | `0` |
| `human_decision` | 任意（最高优先） | `summary` | 立刻停机等待人工拍板 | `2` |
| `quota_wait` | `cli_ok == true` 且持有 `session_id` | `summary`（可选 `provider` / `handoff`） | 清零 503 连击数，按 6h 墙钟预算睡 20m 后 `resume` 原 `session_id` | 循环（超预算 `3`） |
| `wait_job` | `cli_ok == true`、持有 `session_id`、且 `handoff.json` 登记了匹配的未完成 `pending_job` | `handoff`（绝对路径）、`result_path`（本轮专属绝对路径）、`summary` | 保留原 `session_id` 与已激活预算，宿主机本地轮询等待 `result_path` 出现后再 `resume` 原主控先读取原结果（校验失败/超时报 `1`，超预算报 `3`） | 循环（超时 `1` / 超预算 `3`） |

**`wait_job` 的严格准入约束（解决 P2）**：
1. **必须有结果发布方（一期选项 1）**：仅对已有结果发布器、会在完成/失败后原子落盘 `result_path` 的后台 job 启用 `wait_job`（如经 `codex-job.py` 发布的 Codex job）。一期**不新增 AGY 结果发布器**，AGY 评审/实现仍由 Codex 主控同步调用（若未来扩展 AGY 发布器，需注意本机实测 `agy 1.5.24` 终态状态位于嵌套字段 `ev["result"]["status"] == "SUCCESS"`）。
2. **必须核对本票 `handoff.json` 的 `pending_job` 防脏读**：外层进入等待前只读校验 `handoff.json` 未处于 `done`、存在未完成的 `pending_job` 对象、且其 `result_path` 与 `stop.json` 一致；缺失或不匹配直接停机（退出码 `1`）。匹配时允许接收已发布的结果文件或等待其落盘；若结果就绪后的首次 `resume` 遇 `503`/限额，重试时持续携带“先读该 `result_path`”指令直至消费完成。

---

## 5. 对现有仓库的最小改动范围

| 文件 | 变更类型 | 说明 |
| --- | --- | --- |
| `scripts/deliver-loop.py` | **新增**（~150 行） | 宿主机 Codex 单主控看护脚本（纯 Python 3 标准库） |
| `tests/test_deliver_loop.py` | **新增**（~180 行） | 本地 mock 单测，重点覆盖严格判定、预算边界与全部反例 |
| `references/cli-operation.md` | **小幅增补**（~25 行） | 补充过夜自动续跑章节（`deliver-loop.py` 用法、`stop.json` 与 `wait_job` 准入约束） |
| `SKILL.md` / `scripts/check-acceptance.py` / `scripts/codex-job.py` / `agents/openai.yaml` | **一期零改动** | 保持现有协议、门禁与 19 项单测完全不变（若 7.1 实测确认需要 AGY 结果发布器，再单独评审是否增补极薄 helper） |

---

## 6. 典型夜间故障场景推演

| 夜间真实场景 | 信号与状态 | 系统行为 | 预期结果 |
| --- | --- | --- | --- |
| **1. Codex 主控运行中撞 5h 限额** | `!cli_ok`，已持有 `session_id`，最终 `turn.failed` 为限额 | 清零 503 连击数，按 6h 墙钟预算睡 20m，醒后复查预算再 `resume` 原 ID | 限额解除后 20m 内自动恢复 |
| **2. 首次启动即撞限额（无 `session_id`）** | `!cli_ok`，`thread.started` 未出现，`session_id` 为空 | 规则 5 前置检查拦截，立刻停机退出 `1` | 不白等 20m，不拼出非法 `resume` 命令 |
| **3. 同轮中途 503，最终报会话失效** | `!cli_ok`，中途日志有 503，但最终 `turn.failed` 明确为会话不存在 | 规则 5 以最终失败原因判定 + 硬错优先，立刻停机退出 `1` | 不被中途 503 误导重试 |
| **4. 临近 6h 截止点遇 503 或限额** | `budget_deadline` 剩余 10s，收到 503（退避 30s）或限额（睡 20m） | 睡前门禁发现 `now + planned_sleep >= deadline`，直接停机退出 `3` | 严守 6h 上限，绝不超时拉起主控 |
| **5. 限额期间隔开出现多次偶发 503** | 限额 → 20m → 503 → 30s → 限额 → 20m → 503 | 每次明确限额清零 503 连击数、保留原 6h 截止时间 | 不误判连续 503 失败，也不刷新 6h 预算 |
| **6. 写完 `done` 后进程异常中断** | `stop.json (done)` 存在，但 `!cli_ok` | 规则 2 拦截：判定异常停机，退出码 `1` | 绝不把半截失败误报为完成 |
| **7. 漏写信号，摘要/正文含 `429`** | `cli_ok` 无 `stop.json`（或 `!cli_ok` 且无 CLI 失败诊断） | 规则 4/5 拦截：禁扫摘要与正文，立刻停机退出 `1` | 绝不越过人工检查点误触发重试 |
| **8. 具备发布方的后台 job 超时仍在运行** | `cli_ok`，`stop.json (wait_job, result_path=专属路径)` | 保留原 `session_id`，本地等该文件落盘后 `resume` 原主控先读结果 | 零模型轮询，杜绝重复派工 |

---

## 7. 实施前前置验证与测试计划

### 7.1 本机前置实测结论（已于 2026-12-05 完成验证）
在独立合成测试目录 `/Users/ocean/code/tmp/cross-model-delivery.0zV5MlCz/quota-resume-probe/` 使用 `codex-cli 0.174.0` 与 `agy 1.5.24` 完成实测，关键结论如下：
1. **主控权限边界**：`workspace-write`（即便开启 `network_access=true`）仍会阻止 `git worktree add`（`.git/` 写保护）与 AGY 持久化会话文件（`~/.gemini/antigravity-cli/conversations/*.db` 写入被拒）。夜间宿主机 Codex 主控需显式授权 `-s danger-full-access -c 'approval_policy="never"'`（已获用户确认）；独立只读评审仍按原协议通过子进程约束与前后 Git 干净检查保障。
2. **跨主控后台进程存活与 AGY 格式**：`danger-full-access` 下 Codex 建 worktree、写 `stop.json` 并用 `start_new_session=True` 拉起的本地 AGY 发布进程在 Codex 提前退出 12 秒后仍成功存活、持久化 `.db` 并原子发布 `result.json`，原 Codex 会话随后 `resume` 成功读回 `conversation_id` 并写出 `stop.json (done)`。实测 `agy 1.5.24` 终态状态位于 `ev["result"]["status"] == "SUCCESS"`；经评审确认一期采用最克制选项 1，不新增 AGY 发布器。
3. **`codex-cli 0.174.0` 参数与报错实测**：确认 `exec resume` 缺少 `-s`/`--add-dir`/`-C`/`-p`/`--approve-for-me`；无效会话 ID 时 JSONL 为空、`stderr` 输出 `Error: thread/resume: thread/resume failed: no rollout found for thread id <uuid> (code -32600)`。以上均已并入 4.2 / 4.3 规则。

### 7.2 自动化单元测试（纯本地 mock，零真实配额消耗）
沿用 `python3 -B -m unittest discover -s tests -v`，为 `scripts/deliver-loop.py` 优先覆盖以下 **6 类核心反例与边界**：
1. **`done` 后异常退出反例**：写 `stop.json (done)` 但进程非 0 或缺失 `turn.completed` → 必须退出 `1`；
2. **摘要/正文含 `429` 反例**：漏写 `stop.json`（或异常退出），`summary.txt` / assistant 正文 / 工具输出含 `"429 Too Many Requests"` 但无 CLI 失败诊断 → 必须退出 `1`，不触发等待；
3. **首次启动无 `session_id` 反例**：首次 `exec` 在 `thread.started` 之前报限额或 503 → 立刻退出 `1`，不进入睡眠；
4. **中途 503 + 最终会话失效反例**：同轮日志中途有 `503` 但最终 `turn.failed` 明确报会话不存在 → 以最终失败原因判定，立刻退出 `1`；
5. **6 小时墙钟预算双门禁与连击数隔离**：
   - 临近截止点遇 `503` 或限额（`now + planned_sleep >= deadline`）→ 立刻退出 `3`，不超时启动；
   - 睡眠醒来后墙钟已越过截止点（模拟休眠唤醒延迟）→ `Launch` 前立刻退出 `3`；
   - 限额与偶发 `503` 交替出现：每次明确限额清零 `503` 连击数且保留原截止时间，累计超过 3 次（但非连续）`503` 不误报硬错，到 6h 严格退出 `3`；
6. **`wait_job` 防重复派工反例**：收到 `wait_job` + 本轮专属 `result_path` → 保留原 `session_id`、宿主机本地等该文件出现后 `resume` 原主控先读结果；超时未出现安全退出 `1`。

其余必测用例：Codex 新跑与 `resume` 参数构造（`-s`/`--sandbox` 转 `-c sandbox_mode=...`）、`human_decision` 最高优先停机（退出 `2`）、旧 `stop.json` 归档清理。

### 7.3 最小端到端演练
在临时合成 Git 仓库中，使用 mock 脚本演练：
1. 限额触发 → 缩短等待后 `resume` 原 `session_id` → 正常写 `stop.json (done)` 成功收口；
2. 结合 7.1 实测结论，仅对具备真实发布方的路径演练 `wait_job`：后台异步延迟落盘专属 `result.json` → 外层等齐后 `resume` 原主控读取并收口。

---

## 8. 定稿结论

本 v4 方案已结合 7.1 本机实测与两轮评审决策定稿：
- 夜间宿主机 Codex 主控经用户显式授权使用 `-s danger-full-access -c 'approval_policy="never"'`（透传参数，脚本启动时即完成 `exec resume` 兼容性校验与转换）；
- 一期采用最克制选项 1，不新增 AGY 结果发布器，`wait_job` 仅覆盖已有结果发布方的 job；
- 严格执行 5 条判定优先级、6 小时墙钟预算双门禁、独立 `503` 连击计数与真实 `codex-cli 0.174.0` 会话失效错误识别。
