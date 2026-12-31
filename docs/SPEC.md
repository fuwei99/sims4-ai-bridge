# 项目需求规格说明书：Sims 4 AI Agent 控制框架（HTTP/CLI 驱动 + 分层自治）

> 本文件是项目的唯一需求来源（source of truth），原文照录自需求方，**不要改写第 1–4 节**。
> 进度、实现备注、参考项目追加在文末「附录」里，可滚动更新。
> 最后更新：2026-12-30

---

## 1. 项目背景与核心目标
开发一套面向《模拟人生 4》（The Sims 4）的外部控制与自治框架，实现以下目标：
1. **底层 HTTP 桥接**：在游戏内通过极简、稳定的 `.ts4script` 插件暴露本地 HTTP API（支持直接 `curl` 或任意 CLI 调用）。
2. **双层控制架构（省 Token）**：
   - **底层自动托管（外部 Python 脚本）**：零 Token 消耗，自动处理生理需求（吃饭、上厕所、洗澡、睡觉、上班等基础维持）。
   - **上层精细决策（AI Agent + CLI）**：AI 通过调用本地 CLI 或 `curl` 执行社交、长期规划、短期突发事件回应、作弊码调控等高阶行为。
3. **Agent 自我进化**：允许 AI Agent 自由编辑、扩展**外部 Python 自动化脚本和 CLI 工具**，不断优化自己的操作能力（但严禁直接修改游戏内 `.ts4script` 源码）。
4. **多角色独立托管**：支持同时指定多个 Sim，分别绑定给不同的 AI Agent 或人工操作，每个 Sim 可独立注入不同的人设（Persona）和记忆上下文。
5. **跨平台与 MCP 扩展**：基于标准 HTTP / CLI 解耦，原生兼容 Claude Code、Codex、Antigravity 等各类本地 Agent 平台；并预留将 HTTP 接口二次封装为 MCP Server 的能力，供远程 Agent 调用。

---

## 2. 系统三层架构设计

### 第一层：游戏内桥接插件（`in_game_mod/` -> 编译为 `.ts4script`）
**定位**：极薄、只做原子能力暴露、稳定后锁死不动。
- **运行环境**：兼容 Sims 4 内置 Python 3.7 环境，不依赖第三方非标准库（仅使用 Python 标准库如 `http.server` / `threading` / `queue` / `json`）。
- **线程安全机制（强制要求）**：
  - 后台守护线程启动本地 HTTP Server（默认监听 `127.0.0.1:8765`，端口可配置）。
  - 所有来自 HTTP 的写操作必须推入线程安全的 `queue.Queue()`，严禁在网络线程直接调用游戏内部 API。
  - 在游戏主循环（如 Zone 更新或定时 Alarm）中消费队列指令，并将执行结果回传给等待的 HTTP 请求（带超时保护，防死锁）。
- **核心 RESTful API 规范（支持 `curl` 直接调用）**：
  - `GET /health`：检测游戏加载状态、当前存档/地段（Zone）是否就绪。
  - `GET /sims`：列出当前地段所有 Sim（包含 `sim_id`、姓名、是否家庭成员、当前位置、简要状态）。
  - `GET /sim/{sim_id}/state`：获取指定 Sim 的精细状态（6 项生理需求数值、情绪/Buff 列表、资金、当前动作队列、职业/上班状态、附近可交互对象及周围 NPC 列表）。
  - `POST /sim/{sim_id}/interact`：向指定 Sim 推送交互动作（支持传入 `tuning_id`、`target_id` 或交互名称模糊匹配）。
  - `POST /sim/{sim_id}/cancel`：清空或取消指定 Sim 当前动作队列。
  - `POST /cheat`：调用游戏底层 `sims4.commands.execute()` 执行任意作弊码或第三方 Mod 控制台命令（如 MCCC、WickedWhims 命令）。
  - `POST /notify`：在游戏右上角弹出自定义通知（用于显示 AI 角色的内心独白、吐槽或状态播报）。
  - `GET /objects`：查询当前地段可交互物品列表（名称、object_id、房间位置），供交互目标定位。

### 第二层：外部 CLI 与自动托管层（`external/` — 允许 Agent 自由编辑）
**定位**：AI Agent 的“手脚”与“肌肉记忆”，完全在游戏进程外运行，改崩了不影响游戏本体。
- **CLI 工具（`s4cli.py` 或可执行脚本）**：
  - 封装上述所有 `curl` / HTTP 接口，提供对人类和 Agent 都友好的命令行子命令（如 `s4 sims`、`s4 state <sim_id>`、`s4 do <sim_id> eat`、`s4 cheat "motherlode"`、`s4 say <sim_id> "文本"`）。
  - 支持 `--json` 输出模式，方便 Agent 程序化解析。
- **日常自动托管守护进程（`autopilot.py`）**：
  - 轮询被托管 Sim 的需求状态，按规则文件（如 `routines.yaml` 或 `behaviors/` 目录下的脚本）自动触发吃饭、睡觉、上厕所、洗澡、上班等基础宏动作。
  - 支持**优先级让位机制**：当 Agent 通过 CLI 下发精细指令时，自动托管脚本临时让出控制权（带冷却时间或锁机制），避免脚本和 Agent 抢动作队列。
  - 支持**事件钩子（Event Triggers）**：当检测到异常事件（如火灾、情绪崩溃、NPC 主动搭话、资金不足）时，输出结构化日志或触发外部回调唤醒对应 Agent。
- **交互字典（`tuning_map.json`）**：
  - 维护常用人类可读动作名（如 `eat`, `sleep`, `shower`, `chat`, `flirt`）到 Sims 4 底层 `tuning_id` 的映射表，允许 Agent 在探索过程中自行补充完善。

### 第三层：多角色路由与 MCP 封装层（`agents/` & `mcp_server/`）
- **多 Sim 角色配置（`roster.yaml`）**：
  - 定义 `sim_id`（或 Sim 姓名）与操作者（特定 Agent 实例 / 人类）、人设文件（`personas/*.md`）、托管级别（全自动 / 半自动 / 纯手动）的映射关系。
  - 每个 Agent 仅操作绑定给自己的 `sim_id`（CLI 支持通过环境变量如 `S4_ACTIVE_SIM` 指定默认操作目标，实现多 Agent 隔离并发）。
- **MCP 适配层（`mcp_server.py`，可选独立模块）**：
  - 基于 FastMCP / 官方 Python MCP SDK，将底层的 HTTP/CLI 能力封装为标准 MCP Tools（如 `get_sim_state`, `push_sim_action`, `run_cheat`, `update_routine_script`），方便接入远程或仅支持 MCP 的 Agent 平台。

---

## 3. 工程约束与安全红线
1. **严格隔离**：明确划分只读稳定的游戏插件代码与可自由修改的外部脚本目录；外部脚本提供日志记录（`logs/`）和基础异常处理，防止 Agent 改坏脚本后无从排查。
2. **构建脚本**：提供一个一键打包脚本（`build_mod.py`），自动将 `in_game_mod/` 编译并打包成 `.ts4script`（zip 格式，含 `.pyc` 或 `.py`），并支持复制到 Sims 4 的 `Mods` 目录。
3. **测试与 Mock 模式**：外部 CLI 和 `autopilot.py` 需附带一个本地 Mock Server（`mock_server.py`），在不开 Sims 4 游戏的情况下也能跑通全套 `curl`、CLI、多角色路由和 MCP 接口测试。

---

## 4. 建议开发阶段（请按阶段逐步实现并验证）
- **Phase 1（最小闭环 MVP）**：完成游戏内线程安全 HTTP 桥接插件（`health` / `sims` / `state` / `cheat` / `notify`）+ 一键打包脚本 + Mock Server。
- **Phase 2（交互与 CLI）**：补全 `objects` 查询与 `interact` 动作推送 + `s4cli.py` 命令行工具 + 基础 `tuning_map.json`。
- **Phase 3（自动托管与多角色）**：实现 `autopilot.py`（带控制权让位锁）+ `roster.yaml` 多 Sim 人设隔离机制。
- **Phase 4（MCP 封装）**：基于现有 HTTP 接口封装轻量级 `mcp_server.py`。

---

# 附录（滚动更新，非需求原文）

## A. 当前进度

| 阶段 | 状态 | 交付物 |
|---|---|---|
| Phase 1 | ✅ 已完成（33 项测试） | `in_game_mod/s4bridge/`（9 个模块）、`scripts/build_mod.py`、`mock/mock_server.py`、`tests/test_phase1.py`、`docs/API.md`、`dist/s4bridge.ts4script` |
| Phase 2 | ✅ 已完成（16 项测试） | `/objects`、`/sim/{id}/interact`、`/sim/{id}/cancel`（游戏内 + Mock + 契约一致性）、`external/s4cli.py`、`external/tuning_map.json`、`tests/test_phase2.py` |
| Phase 3 | ✅ 已完成（36 项测试） | `external/autopilot.py`、`external/control.py`、`external/simple_yaml.py`、`external/roster.yaml`、`external/routines.yaml`、`external/personas/*.md`、`agents/agent_env.py`、`agents/README.md`、`tests/test_phase3.py` |
| Phase 4 | ✅ 已完成（18 项测试） | `mcp_server/mcp_server.py`（纯标准库 stdio JSON-RPC 2.0，14 个工具）、`tests/test_phase4.py` |

**全部测试**：`python -m unittest discover -s tests` → 103 项通过（约 17s）。
**最新构建**：`dist/s4bridge.ts4script`，9 个文件、22321 字节，sha256 `b01e1e7b7eb52fd1ca7221ef8f9a8cb5812dd7c450b9a5c60bee2a714829a01b`（**未安装进游戏**，等用户在游戏内验证后再 `--install`）。

### Phase 1 已落地约定（Phase 2–4 必须沿用）
- 响应信封：`{"ok": true, "data": ..., "error": null}` / `{"ok": false, "data": null, "error": {"code", "message", "details"?}}`。
- 路由表在 `in_game_mod/s4bridge/http_server.py` 的 `ROUTES`，新增端点加一行 + `ENDPOINTS` 描述 + `bridge.handle()` 分支 + `_execute()` op；query string 会被解析并合并进 `params`（路径参数优先）。
- 读请求也走队列（比规格更严）；`/` 和 `/health` 走快照。
- 适配器契约（`game_api.LiveGameAdapter`）：`health() / list_sims() / get_sim_state(sim_id) / list_objects(query, near_sim_id, radius, limit) / push_interaction(sim_id, affordance_spec, target_id, priority, insert) / cancel_queue(sim_id, interaction_id, reason) / run_cheat(command) / notify(text, title)`，全部主线程调用、抛 `BridgeError`；Mock 的 `MockGame` 实现同一组方法（`tests/test_phase1.py::TestMockServer::test_contract_matches_bridge` 与 `tests/test_phase2.py::TestContractPhase2` 逐字段比对）。
- 超时的命令不会取消，仍在队列里。
- 游戏内代码必须 Python 3.7 语法（`build_mod.py` 用 `ast.parse(feature_version=(3,7))` 卡）；只打 `.py` 源码，不编 `.pyc`。
- 本机依赖：Python 3.13，**没有** `pyyaml`、**没有** `mcp` 包 → 外部脚本全部纯 stdlib（`external/simple_yaml.py` 自带 YAML 子集解析器；MCP 用 stdlib 实现 stdio JSON-RPC 2.0）。

### Phase 2–4 已落地约定
- **交互推送**（`game_api.push_interaction`）：`resolve_affordance` 支持 guid（int/数字串）、精确名、不区分大小写、最短子串模糊；`target_id` 省略/`self`/`me` 时自动选「最近一个 `_super_affordances` 含该交互的物件」，没有则 Sim 自己；`_make_context` 优先 `client.create_interaction_context`，否则 `InteractionContext(sim, SOURCE_SCRIPT_WITH_USER_INTENT, priority, insert_strategy, pick=PickInfo)`；三条路径依次 `push_super_affordance` → `AffordanceObjectPair.test/test_and_execute` → `target.potential_interactions` 枚举；全失败 422 `interact_failed` 带 `reasons`。`_make_pick` 的 pick 类型按 `is_sim/is_terrain` 区分 `PICK_SIM/PICK_TERRAIN/PICK_OBJECT`。
- **取消**：`interaction.cancel(FinishingType.USER_CANCEL, reason)`；`sim.queue` + `sim.si_state` 合并去重；指定 `interaction_id` 未命中/拒绝 → 404 `interaction_not_found`。
- **作弊**：`run_cheat` 自动先执行 `testingcheats true`（除非命令本身以 testingcheats 开头）；临时包裹 `sims4.commands.output` / `cheat_output` 收集输出；`connection_id` 取 `services.client_manager().get_first_client().id`。
- **状态读取**：需求来自 `sim_info.commodity_tracker.get_all_commodities()`（名字含 `motive`、`is_visible` 不为 False），`needs_manager` 仅作回退；buffs 用 `sim_info.Buffs`；mood 用 `get_mood()` + `get_mood_intensity()`；zone 就绪看 `zone._zone_state.name == 'RUNNING'`（`is_zone_loaded` 回退）。
- **tuning_map.json**：`actions[name] = {affordance, target, aliases, fallbacks, need?, verified, note?}`；`fridge_CookAutonomously` / `bed_sleep` / `toilet-use-sitting` / `shower_TakeShower` 来自 TS4-MCP 的 `ops/autopilot.py`，其余标注 `guess - verify in game`。`s4cli do` 与 `push_sim_action` 在 `affordance_not_found` / `interact_failed` 时沿 `fallbacks` 重试。
- **CLI**：`s4cli.py` 的全局参数（`--base-url/--token/--json/--sim/--timeout`）在主命令前后都能用（不要用共享 `parents` 解析器，argparse 的 `set_defaults` 会污染子解析器）；`do` 支持 `do <sim> <action> [target]`、`do <action> [target]`（配 `--sim`/`S4_ACTIVE_SIM`）、`--dry-run`、`--no-fallback`、`--yield`、`--no-yield`；退出码 0/1/2。
- **让位锁**（`external/control.py`）：`external/logs/yield.json`（`S4BRIDGE_YIELD_FILE` 可改），结构 `{"sims": {"<sim_id 或姓名>": {"until", "at", "reason", "source"}}}`，原子写（tmp + `os.replace`），写时顺带清理过期项。`s4cli do/cancel` 与 MCP `push_sim_action/cancel_sim_actions` 都会写锁（默认 45s，`S4BRIDGE_YIELD_SECONDS`/`--yield` 调整）。autopilot 在锁未过期、或队列里存在 `user_directed` 动作时让位。
- **autopilot**：`roster.yaml` 的 `sims[].autonomy` 为 `full`（队列 < `max_queue` 就可补）/ `semi`（队列非空完全不推）/ `manual`（只观察事件）；每次轮询每个 Sim 最多推 1 条，按需求百分比升序（作息 `schedule` 命中窗口时优先级最高）；`busy_keywords` 缺省由动作名 + tuning_map 别名 + affordance 词根（长度≥4 且非停用词）自动补全；冷却键为 `(sim_id, action)`；sim_id 匹配不到时按姓名回退；事件类型 `fire` / `emotional_breakdown` / `npc_approached` / `low_funds` / `critical_need`，写 `logs/events.jsonl`，可 webhook（失败只记 `webhook_failed` 不致命）与 `notify_in_game`；`--dry-run` 不发请求、不写任何日志/锁。
- **YAML**：`external/simple_yaml.py` 支持嵌套映射（2 空格缩进）、块列表（`- x` 与 `- key: value` 续行键）、行内 `[a, b]` / `{k: v}`、引号字符串、`#` 注释、`true/yes/on/false/no/off/null/~`、int/float；`{`/`[` 开头先试 `json.loads`；锚点/块标量/标签抛带行号的 `YamlError`。
- **多 Agent**：`agents/agent_env.py` 输出 `S4_ACTIVE_SIM` / `S4_AGENT_NAME` / `S4BRIDGE_URL` / `S4BRIDGE_TOKEN` / `S4_AGENT_PERSONA` / `S4BRIDGE_YIELD_SECONDS`（`--format briefing|shell|cmd|json`），生成 `logs/agents/<operator>-briefing.md`（人设 + 状态快照 + 同伴 operator + CLI 速查），`--exec -- <cmd>` 带着环境变量启动 Agent CLI（`--exec` 在 argparse 之前手动切分，因为 `REMAINDER` 在可选参数上跨版本不可靠）。
- **MCP**（`mcp_server/mcp_server.py`）：`McpServer.handle(dict)` 纯函数式处理 JSON-RPC，`serve_stdio` 换行分隔读写；支持 `initialize`（回显客户端 `protocolVersion`，缺省 `2024-11-05`）、`notifications/*`（无响应）、`ping`、`tools/list`、`tools/call`、`resources/list`、`prompts/list`、`logging/setLevel`、批量数组；`tools/call` 结果 `{content:[{type:'text', text: JSON 信封}], isError}`；参数校验（未知参数/缺必填 → `bad_request`）；14 个工具见 `README.md`；`run_cheat` 金钱类需 `confirm=true`；`update_routine_script` 仅限 `--allow-dir`（默认 `external/`）内、先写临时 `.yaml` 经 `autopilot.load_routines` 校验、旧文件备份到 `logs/backups/` 再 `os.replace`；`upsert_tuning_action` 仅允许配置的 `tuning_map.json` 且必须在 `--allow-dir` 内。
- **测试组织**：`test_phase2/3/4.py` 复用 `test_phase1.py` 的 `http()`、`make_fake_sims4()`、`patched_modules()`；`test_phase1.RecordingAdapter` 已代理 Phase 2 的三个新适配器方法；`python -m unittest discover -s tests` 全绿。

## B. 参考项目（研究用，写代码前先看）

| 项目 | 值得借鉴的点 |
|---|---|
| **TS4-MCP**（GitHub: Critical-Reynolds/TS4-MCP） | 同为「游戏内 ts4script 桥 + 外部 MCP」架构：游戏内 `ts4_bridge`（Python 3.7）用**长度前缀 JSON over TCP 127.0.0.1:47831 + token**；MCP 侧 `ts4_mcp`（Python 3.12, mcp 2.x, stdio）；动作走 `list_interactions` / `do_interaction`；仓库有 `docs/api-findings.md`、`protocol/PROTOCOL.md`、`reference/` 反编译游戏脚本。**Phase 2 的 interact 实现重点参考它的 `mod/ts4_bridge/ops/interactions.py`** |
| **Sims4AI**（GitHub: BruzWJ/sims4ai） | 动态动作空间：每回合读小人周围每个物件的 `_super_affordances`，用 Sim 校验后让 LLM 选一个动作执行；对 affordance 做 denylist（debug/cheat/mod-admin 交互在给模型看之前就丢掉，命名了也再丢一次）；"one action at a time"；内存只留最近 24 条事件。参考 `sims4_ai_mod/ai_sim_mod/available_actions.py`、`tool_executor.py`、`docs/AUTONOMY-api-verified.md` |
| **SimAI**（GitHub: dnavaria/sims4ai） | 五级自主权限（默认 `suggest`，玩家操作即抢占）；硬编码禁用的工具列表（`kill/add_to_household/set_money/motherlode/set_skill_level/shell/exec/http_*`）；`ai.autonomy` 控制台命令。**autopilot 的"让位锁"可参考其 autonomy 分级** |
| **Agentic Sims**（starmoose） | 说出口的话能变成真实交互（调用游戏与其他 mod 的 affordance）；v0.3 后本地推理 |
| **Llamafone**（CurseForge / Nexus 7232） | 纯外部 AI mod 的工程做法（cfg 文件、本地 Ollama 回退、`llama.testconnection` 自检命令） |
| **AutoLife**（melty.gg/m/autolife） | 无 LLM 的自动巡航思路：F9 开关、按性格/职业/抱负把空闲小人导向目标、Household AI、每日生活流水账 → 可借鉴到 `routines.yaml` 的规则设计 |

**已知坑（来自参考项目）**：
- 游戏只加载 Python 3.7 的 `.pyc`；用别的版本编出来的 pyc 不认（我们只发 `.py` 源码规避）。
- OneDrive 接管的「文档」文件夹会静默让脚本 mod 不加载（reparse point）。
- 游戏更新改 UI / 改 tuning 名会让写死的坐标或 id 失效 → `tuning_map.json` 必须支持模糊匹配 + 别名 + Agent 运行时补充。
- 多 mod 同时 hook 同一入口会互相打架（用户机器上还有 25GB / 6700 个 Mod 文件，且游戏版本是 1.125.59，比多数新 mod 旧）。

## C. 给下一轮对话的提醒（上下文被压缩时看这里）
1. 先读本文件 + `README.md` + `docs/API.md`；跑 `python -m unittest discover -s tests` 确认 103 项基线（约 17s）。
2. **Phase 1–4 已全部实现**，接下来是「游戏内实测与校准」：
   - 用 `python scripts/build_mod.py --install --mods-dir "E:\Electronic Arts\The Sims 4\Mods"` 安装新构建（用户确认后再装），进存档后按 `README.md` 末尾的清单依次验证 `/health` → `/sims` → `/sim/<id>/state` → `/objects` → `/sim/<id>/interact` → `/sim/<id>/cancel` → `/cheat` → `/notify`。
   - 重点核对真实 TS4 的字段：需求是否来自 `commodity_tracker` 且名字含 `motive`、`sim.queue` 是否能枚举、`push_super_affordance` 返回真假、`InteractionContext`/`PickInfo` 构造参数、`FinishingType.USER_CANCEL`、`sims4.commands.output` 捕获是否生效、`alarms.add_alarm_real_time` 回调签名。差异只改 `in_game_mod/s4bridge/game_api.py`（必要时 `bridge.py`），改完重跑测试 + 重打包。
   - 在真实游戏里跑 `s4cli objects` / `s4cli do <sim> eat --dry-run` / `s4cli do <sim> eat`，把实际 tuning 名回填到 `external/tuning_map.json`（把 `verified` 从 `guess - verify in game` 改成实测结论，必要时补 `fallbacks`）。
   - 观察 `autopilot.py --once` 在真实需求下的行为（阈值、冷却、让位锁、事件），按体感调 `external/routines.yaml` / `roster.yaml`。
3. 已知限制（非 bug）：超时命令不取消；`cancel()` 后真实游戏队列可能下一帧才清空；`autopilot.py` 的 `schedule` 用的是宿主本地时间而不是游戏内时间（`state` 暂无游戏时钟字段，若要改可在 `get_sim_state` 加 `time` 字段后调整）；`mcp_server.py` 用纯 stdlib 实现 stdio MCP（没有用官方 `mcp` SDK / FastMCP），协议版本回显客户端值、缺省 `2024-11-05`。
4. 每个阶段/改动做完：更新本文件 A 节进度 + `README.md` 对应说明 + 加/改 `tests/test_phaseN.py`，并重跑 `python scripts/build_mod.py`。
