# `deliver-tickets` 5 小时限额自动拉起设计方案

- **状态**：待评审（Draft for Review）
- **基线提交**：`main` (`ccc0218`)
- **适用范围**：宿主机夜间/无人值守执行 `deliver-tickets` 单票或连续多票交付；不改变白天手动触发交互式使用的行为。

---

## 1. 背景、目标与非目标

### 1.1 背景
当前 `deliver-tickets` 通过双模型（Codex CLI + Antigravity `agy` CLI）完成“实现 → 验收 → 对立模型独立只读评审 → 门禁收口”的闭环，并已具备 `handoff.json` 持久化状态机与 `scripts/check-acceptance.py` 确定性门禁。

但在实际使用中（尤其是夜间启动的长任务），Codex 与 AGY 均存在 **5 小时滑动配额窗口**。任务通常执行 1 小时左右即可能因其中一方触达限额而中断，目前只能等次日人工重新拉起，打断交付流畅性。

### 1.2 设计目标
1. **自动渡过 5 小时限额**：无需精确到分钟唤醒；限额解除后晚 15～30 分钟自动拉起继续执行即可，确保夜间启动后可无人值守跑到授权边界。
2. **完整保留 `deliver-tickets` 既有能力**：保留双向角色分工、`$tdd`、`handoff.json`、聚焦评审、P0/P1 两轮熔断与 `scripts/check-acceptance.py`，不换流程、不重写状态机。
3. **极简、零外部依赖**：仅使用 Python 3 标准库（与现有 `scripts/codex-job.py`、`scripts/check-acceptance.py` 风格一致），易读、易测、易维护。

### 1.3 明确的非目标（防过度设计边界）
为避免把一个轻型看护问题做成重型平台，以下能力**明确不做**：
- **不做**精确重置时间/时区字符串解析（各家报错文案变动频繁，固定 20～30 分钟轮询等待已完全满足需求）。
- **不做**外部数据库、任务队列服务、常驻系统守护进程（`launchd` 编排平台）或 Web UI 监控面板。
- **不做**多账号自动轮换、代理池或绕过配额机制。
- **不做**通知网关集成（如 Telegram/Slack SDK）；仅输出清晰退出码与终端/本地状态摘要，用户如需推送可自行在命令后拼接外部脚本。
- **不重构**核心 `SKILL.md` 5 步交付协议，**不改动** `scripts/check-acceptance.py` 与现有 19 项单测。

---

## 2. 遇到的问题与根因拆解

把现有仓库的实现约束与夜间无人值守场景对照后，共有 **6 个具体问题**需要同时解决：

| 编号 | 遇到的问题 | 根因分析 |
| --- | --- | --- |
| **P1** | **双断电点：主控与子执行器都可能撞 5 小时限额** | 按 `SKILL.md`，触发 Skill 的 Codex/AGY 会话本身是主控（Coordinator），且会调用对立 CLI 作为实现/评审方。两家各自维护独立 5 小时窗口，**任何一方**撞限额都会让整条流程停摆。 |
| **P2** | **子执行器撞限额时，不能在主控工具调用内死等数小时** | 5 小时窗口可能需要等 1～4.5 小时。若在主控调起的子进程脚本内 `sleep` 数小时，会触发主控工具超时或 `yield`（参见 `references/cli-operation.md` 的 `--timeout 1800` 与 `yield` 约束），反而被掐断。 |
| **P3** | **停机意图歧义：无法仅凭退出码区分“该睡醒重试”还是“该停机等人”** | `deliver-tickets` 有多类刻意停机：全部完成、P0/P1 连续两轮未收敛、需改 Spec、以及子执行器撞限额后主控按规保存现场并 `exit 0` 停机。若外层只看退出码，会把“子执行器限额停机”误判为完成，或把“人工裁定”误判为失败死循环重试。 |
| **P4** | **AGY 沙箱内无法直启本机 Codex，无人值守物理链路断裂** | `tests/VALIDATION.md` 已验证：AGY 沙箱环境直调本机 Codex 会报配置访问受限/代理错误，当前依赖人工另开宿主机终端跑 `scripts/codex-job.py run`。夜间无人值守时没人能敲第二条命令。 |
| **P5** | **周限额死等、瞬态过载误等、macOS 休眠漂移** | ① 两家均有周上限，撞周限额若无限盲等会空转数天；② 502/503/504/529/`capacity` 等瞬态错误不应白等半小时；③ macOS 夜间空闲休眠会使 `time.monotonic()` 或睡眠计时失效。 |
| **P6** | **多票交付时缺少统一的运行级状态指针** | `handoff.json` 按票存放在各自 task worktree 的忽略目录内（建 worktree 前尚不存在）。一次跑连续多票（如 TICKET-04~06）时，外层脚本需要唯一确定位置来读取当次运行的停机原因与断点指针。 |

---

## 3. 开源成熟方案调研与借鉴取舍

设计前调研了 4 类代表性开源方案，结论是**不直接替换现有流程，只吸收其中经实战验证的最小模式**：

| 开源项目 | 成熟亮点 | 未直接采用的原因 | 本方案借鉴的部分 |
| --- | --- | --- | --- |
| **`umputun/ralphex`** | Go 外层进程、`wait_on_limit` 固定间隔盲等、三层错误/限额/瞬态模式匹配、运行 `agy` 前清理 `ANTIGRAVITY_*` 环境变量防递归死锁 | 强绑定自家 `docs/plans/*.md` 循环，不识别 `handoff.json`/`check-acceptance.py`、不保留原 `session_id`、不支持单次按票双向路由；内置 `agy-as-claude.sh` 仅适配 AGY 1.0.2 且硬编码 `--dangerously-skip-permissions` | **三层模式匹配优先级**（瞬态 → 限额 → 硬错）、**固定间隔盲等策略**、**`ANTIGRAVITY_*` 环境隔离** |
| **`saaranshM/unsnooze`** | 跨多 CLI 监控（含 Codex 与实验性 AGY）、墙钟时间戳轮询抗休眠、优先以原 `session_id` 复活会话 | 面向交互式 TUI pane 抓取，管不到后台 `codex exec` / `agy stream-json` 子进程（子进程限额退出后主控主动停机，会漏唤）；精确时间解析对本需求过重 | **墙钟时间（`time.time()`）轮询**、**优先原地 `resume` 原会话 ID** |
| **`openai/symphony`** | 外置状态机、按票隔离、Proof of Work 门禁 | Elixir/OTP 服务端架构过重且强绑定 Codex 单引擎与 Linear | **外层进程只负责调度与恢复，不侵入业务代码** |
| **`mikeyobrien/ralph-orchestrator`** | Hat 多角色事件流编排 | 无原生 AGY 与 5h 限额等待机制 | 无额外引入 |

---

## 4. 总体方案设计

### 4.1 核心思路：宿主机薄看护外壳 + 限额冒泡

在宿主机终端启动一个薄 Python 看护脚本 `scripts/deliver-loop.py`，由它拉起主控 CLI。**任何一方（主控或子执行器）撞 5 小时限额时，都不在 CLI 工具调用内死等，而是统一冒泡到最外层的宿主机进程中睡眠 20～30 分钟，再拉起主控续跑。**

```mermaid
flowchart TD
    Start["宿主机终端启动 deliver-loop.py (tmux + caffeinate -i)"] --> Prep["清理上一轮 stop.json 并记录 state.json"]
    Prep --> Launch["拉起主控 CLI (新会话 或 resume 原 session_id)"]
    Launch --> Exit["主控进程退出，收集 exit_code / events.jsonl / stderr / stop.json"]

    Exit --> CheckStop{"是否存在 stop.json?"}
    CheckStop -- "outcome = done" --> Done["全部授权票据完成，退出码 0"]
    CheckStop -- "outcome = human_decision" --> Human["需人工裁定，立刻停机，退出码 2"]
    CheckStop -- "outcome = handoff_continue" --> Fresh["清理 session_id，按 handoff.json 立即开新会话继续"]
    CheckStop -- "outcome = quota_wait" --> QuotaGate{"累计限额等待 < 上限 (默认 6h)?"}

    CheckStop -- "无 stop.json (崩溃/异常/漏写)" --> Classify["三层模式分类 (events.jsonl + stderr + summary)"]
    Classify -- "瞬态错误 (502/503/529/capacity)" --> TransGate{"连续瞬态重试 < 3 次?"}
    TransGate -- "是" --> ShortSleep["短退避 30s / 60s / 120s 后 resume"]
    TransGate -- "否" --> Fail["硬失败停机，退出码 1"]

    Classify -- "配额限额关键词命中" --> QuotaGate
    Classify -- "非限额错误 / 无原因退出" --> Fail

    QuotaGate -- "是" --> LongSleep["宿主机墙钟睡眠 20m (可配)，保留 session_id"]
    QuotaGate -- "否 (疑似周限额)" --> WeeklyStop["触达最大等待上限，停机报人工，退出码 3"]

    LongSleep --> ResumeCheck{"连续 resume 失败?"}
    ShortSleep --> ResumeCheck
    ResumeCheck -- "否" --> Prep
    ResumeCheck -- "是 (会话失效)" --> Fresh
    Fresh --> Prep
```

### 4.2 逐项对应解决方案

#### 解决方案 A（解决 P1 + P2 + P5）：外层看护脚本 `scripts/deliver-loop.py`
定位：约 180～220 行纯 Python 3 标准库脚本，与 `scripts/codex-job.py` 保持同等克制与风格。

1. **推荐启动命令（典型过夜用法）**：
   ```sh
   # 在 tmux 内运行，用 caffeinate -i 防止 macOS 空闲休眠
   caffeinate -i python3 scripts/deliver-loop.py \
     --coordinator codex \
     --repo /abs/path/to/target-repo \
     --prompt-file /abs/path/to/task-brief.md \
     --wait 20m \
     --max-quota-waits 18
   ```
   常用参数（全部有合理默认值，不做多余配置项）：
   - `--coordinator codex|agy`：主控 CLI（**过夜默认推荐 `codex`**，见 4.2 解决方案 C）。
   - `--repo <path>`：目标项目仓库路径（主控启动的 `cwd`）。
   - `--prompt-file <path>`：初始交付指令（包含 `$deliver-tickets`、批准的票据清单、授权边界等）。
   - `--run-dir <path>`：私有运行目录（省略时自动创建 `0700` 目录，如 `~/.local/state/deliver-tickets/runs/<timestamp>-<pid>/`；绝不写入目标仓库工作树）。
   - `--wait <duration>`：每次限额盲等时长，默认 `20m`（支持 `90s`、`20m`、`30m`、`1h` 简单格式）。
   - `--max-quota-waits <n>`：最大连续限额等待次数，默认 `18`（`18 × 20m = 6h`，超过即判定疑似周限额，安全停机返回退出码 `3`）。
   - `--resume-run <run_dir>`：若终端或机器意外重启，直接指向原运行目录从 `state.json` 接续，无需人工拼参数。
   - `-- <extra_cli_flags>`：透传给主控 CLI 的模型与权限参数（遵循 `references/cli-operation.md` 的角色配置）。

2. **运行目录结构（`0700` 权限，位于仓库外）**：
   ```text
   <run-dir>/
   ├── state.json            # 外层脚本原子更新：coordinator、session_id、attempt、consecutive_quota_waits、active_handoff、last_outcome
   ├── stop.json             # 主控主动停机前写入的 4 字段信号（每轮启动前归档/清理）
   ├── prompt.txt            # 初始提示词 + 外层追加的 stop.json 路径约定
   └── attempts/
       ├── 001-events.jsonl  # 原生事件流（Codex JSONL / AGY stream-json）
       ├── 001-stderr.log    # 诊断日志
       ├── 001-summary.txt   # 末轮摘要（Codex -o / AGY 末条结果提取）
       └── 001-stop.json     # 归档的当轮停机信号（若存在）
   ```

3. **CLI 调用与环境细节（严格对齐 `references/cli-operation.md`）**：
   - **Codex 新跑**：`codex exec --json -o <summary> <flags...> -`（stdin 读 prompt）；从 `thread.started` 提取 `thread_id`；检查 terminal event 为 `turn.completed`。
   - **Codex 续跑**：`codex exec resume --json -o <summary> <resume_flags...> <session_id> -`（自动将 `-s <mode>` 转换为 `-c 'sandbox_mode="<mode>"'`，避免 `exec resume` 参数报错）。
   - **AGY 新跑 / 续跑**：以单行 JSON `{"event":"user","message":{"content": ...}}` 通过 stdin 传入，使用 `--input-format stream-json --output-format stream-json`（不加裸 `--print`）；续跑追加 `--conversation <session_id>`；启动子进程前剥离环境中所有 `ANTIGRAVITY_*` 变量，避免嵌套调用死锁。

4. **三层输出分类（借鉴 `ralphex`，优先级严格递增）**：
   当无有效 `stop.json` 或进程异常退出时，检查有界尾部输出（最近诊断行 + `stderr.log` + `summary.txt` 尾部，避免被代码评审正文里偶然出现的 `"rate limit"` 误触发）：
   - **第 1 层：瞬态错误（Transient）**
     - 关键词：`API Error: 529`、`502 Bad Gateway`、`503 Service Unavailable`、`504 Gateway Timeout`、`MODEL_CAPACITY_EXHAUSTED`、`Selected model is at capacity`、`overloaded_error`、`ECONNRESET`、`stream disconnected`。
     - 动作：短退避重试（`30s → 60s → 120s`，最多连续 3 次），不计入限额等待次数。
   - **第 2 层：配额限额（Quota）**
     - 关键词（大小写不敏感）：
       - Codex：`usage_limit_exceeded`、`You've hit your usage limit`、`rate limit reached`、`Rate limit exceeded`、`429 Too Many Requests`、`insufficient_quota`、`quota exceeded`；
       - AGY：`Individual quota reached`、`Model quota limit exceeded`、`RESOURCE_EXHAUSTED`、`429 Resource Exhausted`、`quota limit exceeded`。
     - 动作：进入盲等 `sleep`（`--wait`，默认 `20m`），累计计数器 `+1`；一旦有一轮成功推进（非限额退出或 `handoff_continue`），连续限额计数器清零。
   - **第 3 层：硬错误 / 未知停机（Hard Error）**
     - 动作：立即停机，退出码 `1`，打印最近日志路径供排查，绝不盲目循环。

5. **抗 macOS 休眠等待（借鉴 `unsnooze`）**：
   - 不用单次长 `time.sleep(1200)` + `time.monotonic()`，改为计算目标墙钟时间戳 `deadline = time.time() + wait_seconds`，以 `30s` 为步长循环比对 `time.time() >= deadline`；
   - 即使 Mac 发生短暂休眠，唤醒后若已越过 `deadline` 会立刻继续，不会倒计时冻结；同时响应 `SIGINT`/`SIGTERM` 优雅退出。

6. **续跑与会话降级策略**：
   - **默认优先原地 `resume`**：限额恢复后带着原 `session_id` 发送简短续跑指令（例如：“配额等待已结束。请核对当前工作树与 `handoff.json`，从上次中断点继续推进授权任务，勿重复已完成步骤。”）。
   - **自动降级新会话**：满足以下任一条件时清空 `session_id`，以新会话重启并把初始任务书 + `state.json` 中记录的 `active_handoff` 路径一并传入：
     1. 主控主动写入 `stop.json` 且 `outcome == "handoff_continue"`（如票据边界切新会话、上下文已膨胀）；
     2. 同一 `session_id` 的 `resume` 连续失败 2 次（如 provider 回收过期会话或会话损坏）。

---

#### 解决方案 B（解决 P3 + P6）：极简停机信号 `stop.json`
在 `deliver-loop.py` 启动主控时，仅在提示词末尾追加一段 8 行左右的“外层看护约定”，告知主控停机前原子写入外层指定的 `<run-dir>/stop.json`（仅 4 个字段）：

```json
{
  "outcome": "quota_wait",
  "provider": "agy",
  "handoff": "/abs/path/to/task-worktree/.deliver-tickets/TICKET-42/handoff.json",
  "summary": "AGY reviewer hit 5-hour quota during final review; worktree and review session saved in handoff.json."
}
```

字段语义固定且极简：

| `outcome` 取值 | 含义 | 外层脚本动作 | 退出码 |
| --- | --- | --- | --- |
| `done` | 所有授权票据已完成并停在授权边界 | 正常结束并输出汇总 | `0` |
| `quota_wait` | 子执行器（或主控自检）遇配额耗尽，现场已落盘 `handoff.json` | 墙钟等待 `--wait`（默认 20m）后自动拉起续跑 | 继续循环（超 6h 退出 `3`） |
| `handoff_continue` | 票据边界切换新会话 / 上下文换新 / 后台任务挂起待续 | 清空 `session_id`，带 `handoff` 路径立即开新会话继续（设保护上限防死循环，如最多连续 3 次无进展即停） | 继续循环 |
| `human_decision` | P0/P1 两轮未收敛、需改 Spec、需求歧义、授权不足等 | **立刻停机**，打印 `summary` 与 `handoff` 路径 | `2` |

**防呆保护（应对 LLM 偶发漏写 `stop.json`）**：
- 每轮重启主控前，外层先将上一轮 `stop.json` 归档至 `attempts/NNN-stop.json` 并删除原文件，杜绝读取旧状态；
- 若主控 `exit 0` 却未写 `stop.json`：先用三层模式扫描摘要与日志，若命中限额仍按 `quota_wait` 处理；否则**安全停机返回退出码 `1`**（宁停不瞎跑），绝不误判为成功或死循环。

---

#### 解决方案 C（解决 P4）：双 CLI 互调的物理链路（按需分层，拒绝过度设计）

遵循“**先走最短路径，实测确实受阻再补桥接**”原则：

1. **一期首选（零额外组件）**：过夜无人值守默认以 **宿主机 `codex exec`（`danger-full-access`）为主控**。
   - 在宿主机模式下，验证 Codex 主控是否能直接执行本机 `agy` CLI（只读评审或 UI 实现）。
   - 如果可以直接调用，**不需要任何额外守护或队列进程**，`deliver-loop.py` 单脚本即可全自动跑通双向任务（逻辑票 Codex 实现 + AGY 评审；UI 票 AGY 实现 + Codex 评审）。
2. **条件触发二期（仅当一期前置验证失败，或明确需要 AGY 当夜间主控时才做）**：
   - 在现有 `scripts/codex-job.py` 上增加一个极薄的 `serve <queue_dir>` 子命令（约 35 行）：宿主机启动一次，轮询 `<queue_dir>/*/request.json`，自动拉起本机 `codex` 并原子写出 `result.json`。
   - 原有 `codex-job.py run` / `wait` 接口与 7 项测试完全不动。
   - **如果一期验证宿主机 Codex 能直调本机 AGY，则完全不实现此子命令。**

---

## 5. 对现有仓库的最小改动范围

| 文件 | 变更类型 | 说明 |
| --- | --- | --- |
| `scripts/deliver-loop.py` | **新增**（~200 行） | 宿主机盲等续跑外层脚本（纯 Python 3 标准库） |
| `tests/test_deliver_loop.py` | **新增**（~150 行） | 本地 mock 单测，覆盖三层分类、盲等、resume/降级、4 种 `stop.json`、周限额熔断、漏写兜底 |
| `references/cli-operation.md` | **小幅增补**（~25 行） | 补充过夜自动续跑章节（`deliver-loop.py` 用法与 `stop.json` 约定） |
| `SKILL.md` | **保持不动（或至多 1 句引用）** | 保持 29 行极简，不增加日常手动交互时的上下文负担 |
| `scripts/check-acceptance.py` | **零改动** | 保持现有验收门禁与 12 项单测完全不变 |
| `scripts/codex-job.py` | **一期零改动** | 仅当宿主机双 CLI 互调验证失败时才按需加 `serve` |
| `agents/openai.yaml` | **零改动** | 保持显式触发策略不变 |

---

## 6. 典型夜间故障场景推演

| 夜间真实场景 | 触发信号 | 系统行为 | 预期结果 |
| --- | --- | --- | --- |
| **1. 主控跑 1h 自己撞 5h 限额** | 主控非 0 退出，无 `stop.json`，`events.jsonl`/`stderr` 命中限额词 | 记下 `session_id`，墙钟睡 20m，执行 `resume` 拉起；未解封则再睡 20m | 限额重置后 20m 内自动恢复并继续完成 |
| **2. 对立模型评审方撞 5h 限额** | 子执行器失败返回 → 主控保存 `handoff.json` 写 `stop.json (quota_wait)` 后 `exit 0` | 外层读到 `quota_wait`，在宿主机睡 20m，拉起主控继续复跑该子阶段 | 不触发主控工具超时，解封后自动续跑评审 |
| **3. 服务端瞬态 503 / capacity** | 输出命中瞬态错误词 | 退避 `30s → 60s → 120s` 立即 `resume`，不白等 20m | 1～2 分钟内自动自愈 |
| **4. 同一 P0/P1 两轮未收敛** | 主控写 `stop.json (human_decision)` 后退出 | 外层立刻停机，退出码 `2`，输出摘要与 `handoff.json` 路径 | 守住安全边界，等次日人工拍板 |
| **5. 撞到周限额** | 连续限额等待达到 `--max-quota-waits 18`（约 6h） | 熔断停机，退出码 `3`，保留 `state.json` 与 `handoff.json` | 绝不空转数天，额度恢复后可 `--resume-run` 接续 |
| **6. macOS 夜间短时休眠** | `caffeinate -i` 防空闲休眠；若手动合盖唤醒后 `time.time() >= deadline` | 醒来立即进入下一轮 `resume` | 计时不漂移、状态不丢失 |
| **7. 主控异常 `exit 0` 但漏写 `stop.json`** | 无 `stop.json` 且非限额词 | 判定异常停机，退出码 `1`，打印 `summary.txt` 路径 | 宁可安全停机，绝不误判完成或死循环 |

---

## 7. 实施前前置验证与测试计划

### 7.1 实施前 2 分钟本机实测（先验证再动代码）
1. **宿主机互调验证**：在宿主机终端用 `codex exec -s danger-full-access` 执行一条只读探测指令，确认 Codex 主控可直接调用本机 `agy --version` 与一次极小只读 `agy` 请求（决定是否跳过 `codex-job.py serve`）。
2. **真实限额日志核对**：核对本机近期 Codex / AGY 撞 5 小时限额时的真实报错文本（如有保留日志），确保默认 `QUOTA_PATTERNS` 100% 命中，并确认不会误命中正常输出。

### 7.2 自动化测试（纯本地 mock，零真实配额消耗）
沿用仓库现有 `python3 -B -m unittest discover -s tests -v`，为 `scripts/deliver-loop.py` 补齐单元测试：
- Codex / AGY 新跑与 `resume` 参数构造（含 Codex `-s` 自动转 `-c sandbox_mode=...`、AGY stdin JSON 包装与 `ANTIGRAVITY_*` 环境变量剥离）；
- 三层分类优先级与误报防护（评审正文提及 `"rate limit"` 且成功返回 `done` 时不误触发等待）；
- 4 种 `stop.json` 行为 + 每轮自动清理旧 `stop.json` + 漏写 `stop.json` 安全停机；
- 限额盲等重试、连续 `resume` 失败降级新会话、周限额熔断上限（退出码 `3`）、瞬态错误短退避上限；
- `--resume-run` 从已落盘 `state.json` 断点接续。

### 7.3 最小端到端演练
在临时合成 Git 仓库中，用一个 mock CLI 包装脚本模拟“第 1 次执行返回限额错误 → 等待 2 秒 → 第 2 次 `resume` 写入 `stop.json (done)`”，验证全链路跑通后再接入真实夜间票据。

---

## 8. 待评审确认的 3 个问题

请在评审本文档后确认以下 3 项，确认后即可进入实现：

1. **过夜主控选择**：是否同意过夜无人值守默认以 **宿主机 Codex** 当主控（需先做 7.1 的 2 分钟实测确认其可直调本机 AGY）？还是你强烈希望夜间也用 **AGY 当主控**（若是，则同期补上 `codex-job.py serve` 宿主机队列监听）？
2. **默认等待与熔断参数**：默认每轮盲等 `20m`、连续限额最多等 `18` 次（累计 `6h` 触发周限额熔断），是否符合你的习惯（或更偏好 `30m × 12 = 6h`）？
3. **落盘位置与合并方式**：本设计文档评审通过后，是否直接在当前 worktree（分支 `docs/quota-auto-resume-design` 或新建功能分支）按第 5 节改动范围实现 `scripts/deliver-loop.py` 及单测？
