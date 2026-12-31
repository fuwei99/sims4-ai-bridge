# Sims 4 AI Agent 控制框架（s4bridge）

把《模拟人生 4》变成一个能被本地 Agent（Claude Code / Codex / Antigravity / 自己写的脚本）通过 **HTTP、CLI 或 MCP** 驱动的环境。

- **游戏内**：一个极薄的 `.ts4script` 桥接插件，把「读状态 / 推交互 / 取消动作 / 跑作弊码 / 弹通知」暴露成 `127.0.0.1:8765` 上的 JSON 接口。
- **游戏外**：CLI、自动托管守护进程（零 Token 维持生理需求）、多角色隔离启动器、MCP 封装，全部运行在普通 Python（仅标准库）里，改崩了不影响游戏本体。
- **线程安全**：HTTP 跑在后台守护线程；所有对游戏状态的读写都被塞进 `queue.Queue`，由游戏主线程的实时 Alarm 消费（`s4bridge.tick`），HTTP 线程带超时等待结果。

当前进度：**Phase 1–9 全部完成，205 项自动化测试通过**（见下方「阶段状态」）。

> 需求原文、进度表、参考项目与「下一轮对话提醒」都在 **[docs/SPEC.md](docs/SPEC.md)**；上下文丢失时先读它。接口字段细节在 **[docs/API.md](docs/API.md)**。

---

## 目录结构

```
sims4-ai-bridge/
├── README.md
├── docs/
│   ├── API.md                     # HTTP 接口契约（端点、信封、错误码、字段）
│   └── SPEC.md                    # 需求规格书（唯一需求来源）+ 进度附录
├── in_game_mod/                   # ★ 锁死区：只暴露原子能力，稳定后不动
│   └── s4bridge/                  #   打包成 dist/s4bridge.ts4script
│       ├── __init__.py            #   入口：导入即自启（仅当在游戏内）、注册控制台命令
│       ├── bridge.py              #   生命周期 + 主线程 tick + 路由（含 objects/interact/cancel）
│       ├── dispatch.py            #   BridgeError / Command / Dispatcher（队列 + 超时）
│       ├── game_api.py            #   LiveGameAdapter：唯一碰游戏 API 的地方（全防御式）
│       ├── http_server.py         #   ThreadingHTTPServer + 路由 + JSON 信封 + 鉴权
│       ├── shell.py               #   游戏内 Python shell（/exec：主线程 eval/exec + 捕获输出）
│       ├── commands.py            #   控制台命令 s4bridge.start / stop / status
│       ├── config.py              #   环境变量配置
│       ├── protocol.py            #   版本号 / 错误码 / ok() error() 信封
│       └── util.py                #   日志、to_jsonable、vec3、safe_get/safe_call
├── external/                      # ★ 可自由编辑区（Agent 的「手脚」）
│   ├── s4cli.py                   #   CLI：sims/state/objects/do/cancel/cheat/say/actions，--json
│   ├── s4shell.py                 #   游戏内 Python 远程 shell/REPL（POST /exec，不重启游戏实时取数）
│   ├── snapshot.py                #   状态快照：桥 + /exec + 人设 → state/snapshot.{yaml,json}
│   ├── state/                     #   生成的快照文件（不进版本库，随时重生成）
│   ├── tuning_map.json            #   动作名 -> affordance / target / fallbacks（Agent 可补充）
│   ├── autopilot.py               #   生理需求自动托管 + 让位锁 + 事件钩子（零 Token）
│   ├── routines.yaml              #   托管规则：阈值、动作映射、冷却、作息
│   ├── roster.yaml                #   sim -> operator / persona / autonomy
│   ├── personas/                  #   每个角色的人设卡（林小满/陈阿野/王阿姨 + 吃藕男孩一家五口）
│   ├── control.py                 #   让位锁读写（s4cli 写、autopilot 读）
│   ├── simple_yaml.py             #   极简 YAML 子集解析器（不依赖 PyYAML）
│   └── logs/                      #   运行日志（events.jsonl / autopilot_*.jsonl / yield.json / backups/）
├── agents/                        # 多 Agent 隔离：agent_env.py（环境变量 + 人设简报）+ README
├── mcp_server/
│   └── mcp_server.py              # stdio MCP Server（JSON-RPC 2.0，纯标准库，14 个工具）
├── mock/
│   └── mock_server.py             # 不开游戏也能跑通全套接口的 Mock 服务（独立实现同一契约）
├── scripts/
│   └── build_mod.py               # 一键打包 .ts4script + Python 3.7 语法门禁 + 安装
├── tests/
│   ├── test_phase1.py             # 33 项：HTTP/队列/超时/鉴权/适配器/契约/构建
│   ├── test_phase2.py             # 16 项：objects/interact/cancel、交互回退、CLI、tuning_map
│   ├── test_phase3.py             # 36 项：YAML、让位锁、autopilot、事件、roster、agent_env
│   └── test_phase4.py             # 18 项：MCP 协议、工具、文件安全、stdio 子进程
├── reference/                     # 参考项目浅克隆（TS4-MCP / sims4ai-bruz / sims4ai-dnavaria）
└── dist/                          # 构建产物（s4bridge.ts4script、build_info.json）
```

---

## 阶段状态

| 阶段 | 内容 | 状态 |
|---|---|---|
| Phase 1 | 线程安全 HTTP 桥（`/health` `/sims` `/sim/{id}/state` `/cheat` `/notify`）+ 打包脚本 + Mock Server | ✅ 已完成（36 项测试） |
| Phase 2 | `/objects`、`/sim/{id}/interact`、`/sim/{id}/cancel`、`s4cli.py`、`tuning_map.json` | ✅ 已完成（16 项测试） |
| Phase 3 | `autopilot.py`（让位锁 + 事件钩子）、`roster.yaml`、`personas/`、`routines.yaml`、`agents/agent_env.py` | ✅ 已完成（36 项测试） |
| Phase 4 | `mcp_server/mcp_server.py`（stdio JSON-RPC 2.0，17 个 MCP Tools） | ✅ 已完成（18 项测试） |
| Phase 5 | 模态弹窗钩子（`dialogs.py`：捕获 + 自动应答电话/弹窗，避免暂停游戏）、`/dialogs*` 端点、CLI `dialogs`/`respond`、MCP 3 个工具 | ✅ 已完成（30 项测试） |
| Phase 6 | 特征/人际关系进状态、`external/decision.py` 决策打分 API 客户端、autopilot 多候选择优 | ✅ 已完成（28 项测试） |
| Phase 7 | 长期记忆（`external/memory.py`：经历/画像/关系变化/每日总结/显著度召回），接入 autopilot、决策简报与 agent 简报 | ✅ 已完成（16 项测试） |
| Phase 8 | 游戏内 Python shell（`/exec` + `in_game_mod/s4bridge/shell.py` + `external/s4shell.py`）：不重启游戏实时执行/取数，命名空间持久化 | ✅ 已完成（13 项测试） |
| Phase 9 | 状态快照（`external/snapshot.py`）：一次抓取游戏状态 + 人设写入 `external/state/snapshot.yaml` / `.json`，Agent 读文件即可了解全局 | ✅ 已完成（12 项测试） |

---

## 快速开始（不需要开游戏）

```bash
cd sims4-ai-bridge

# 1) 全部测试（纯标准库，无需 pip install）
python -m unittest discover -s tests
# 或单个阶段：python tests/test_phase1.py / test_phase2.py / test_phase3.py / test_phase4.py

# 2) 起 Mock 服务（3 个 Sim、6 件物件、需求随时间衰减；--decay 0 冻结需求）
python mock/mock_server.py --port 8765

# 3) curl 直连
curl -s http://127.0.0.1:8765/health
curl -s http://127.0.0.1:8765/sims
curl -s http://127.0.0.1:8765/sim/1001/state
curl -s "http://127.0.0.1:8765/objects?near_sim_id=1001&radius=6"
curl -s -X POST http://127.0.0.1:8765/sim/1001/interact -d '{"affordance":"eat","target_id":"fridge"}'
curl -s -X POST http://127.0.0.1:8765/sim/1001/cancel -d '{}'
curl -s -X POST http://127.0.0.1:8765/cheat -d '{"command":"motherlode"}'
curl -s -X POST http://127.0.0.1:8765/notify -d '{"title":"小满","text":"我饿了，谁去开个火"}'
```

Mock 专用调试端点：`GET /mock/notifications`、`POST /mock/mode {"ready": false}`。

### CLI（`external/s4cli.py`）

```bash
export S4BRIDGE_URL=http://127.0.0.1:8765       # 默认就是它，可省
python external/s4cli.py health
python external/s4cli.py sims
python external/s4cli.py state 1001
python external/s4cli.py objects --near 1001 --radius 6
python external/s4cli.py do 1001 eat            # eat -> tuning_map -> 多路回退，打印命中的 affordance
python external/s4cli.py do 1001 chat 1002      # 动作 + 目标
S4_ACTIVE_SIM=1001 python external/s4cli.py do sleep   # 默认目标 Sim 来自环境变量
python external/s4cli.py do 1001 eat --dry-run  # 只打印将要发送的请求
python external/s4cli.py cancel 1001
python external/s4cli.py cheat "motherlode"
python external/s4cli.py say 1001 "今晚吃火锅"
python external/s4cli.py actions                # 查看 tuning_map 里的动作与别名
python external/s4cli.py --json state 1001      # 原始 {ok,data,error} 信封，退出码 0/1/2
```

- 退出码：`0` 成功；`1` 桥返回 `ok:false`（错误详情打到 stderr / JSON）；`2` 用法或连接失败。
- `do` 会自动按 `tuning_map.json` 的 `fallbacks` 重试 `affordance_not_found` / `interact_failed`；`--no-fallback` 只试第一个。
- 每次 `do` / `cancel` 默认写让位锁 45 秒（`--yield 秒数` 调整，`--no-yield` 关闭，环境变量 `S4BRIDGE_YIELD_SECONDS`），让 autopilot 让出该 Sim。
- 所有调用追加到 `external/logs/s4cli.log`（`S4BRIDGE_NO_LOG=1` 关闭）。

### 自动托管（`external/autopilot.py`）

```bash
python external/autopilot.py --once --dry-run --json   # 只看会做什么，不发请求、不写日志
python external/autopilot.py --once                    # 轮询一次
python external/autopilot.py                           # 守护循环（间隔看 roster.yaml）
python external/autopilot.py --sim 1001                # 只托管一个 Sim
```

- 读 `roster.yaml`（每个 Sim 的 `autonomy`：`full` / `semi` / `manual`）和 `routines.yaml`（需求阈值 → 动作、冷却、`max_queue`、作息窗口）。
- **让位锁**：`s4cli do/cancel` 写的锁未过期，或队列里有 `user_directed` 动作时，autopilot 不碰这个 Sim。
- **事件钩子**：`fire` / `emotional_breakdown` / `npc_approached` / `low_funds` / `critical_need` 写入 `logs/events.jsonl`（每行一条 JSON，带 `operator`、`persona`），可再 POST 到 `autopilot.events.webhook`（或 `S4BRIDGE_EVENT_WEBHOOK`），`notify_in_game: true` 时还会弹游戏通知。
- 日志：`logs/autopilot_polls.jsonl`、`logs/autopilot_actions.jsonl`、`logs/events.jsonl`。

### 弹窗自动应答（不让模态弹窗暂停游戏）

电话邀请、剧情提示、选择器这类模态弹窗会暂停游戏。桥接默认在 `Bridge.tick()` 里检查 `UiDialogService._active_dialogs`，对电话类弹窗延迟 0.8 秒后自动点「拒绝/关闭」，并把响铃中的来电直接变成可应答的弹窗（应答后屏幕上的电话一起消失）：

```bash
python external/s4cli.py dialogs                       # 当前还开着的弹窗 + 自动应答策略
python external/s4cli.py respond 7001                  # 自动应答（默认 decline / 唯一按钮）
python external/s4cli.py respond 7002 --response ok    # 指定按钮
python external/s4cli.py dialogs --auto all            # 改成所有非选择器弹窗都自动应答
python external/s4cli.py dialogs --auto off            # 只记录不应答
```

策略也可用游戏内环境变量 `S4BRIDGE_AUTO_DIALOGS=off|calls|all`、`S4BRIDGE_CALLS_AS_POPUPS=0|1`、`S4BRIDGE_DIALOG_DELAY=秒`，或 `POST /dialogs/settings`、MCP 的 `list_dialogs` / `respond_dialog` / `set_dialog_policy`。选择器弹窗永远不会被自动应答（需要选哪一行由人或 Agent 决定）。

### 决策打分层（`external/decision.py`，让特征和人际关系起作用）

阈值只能回答「饿了就吃」，回答不了「懒散 + 美食家 + 刚被王阿姨骂过，现在该做什么」。开启后，autopilot 在**多个动作同时越过阈值**时，把小人特征、需求、情绪、人际关系、人设文件、最近记忆拼成简报，交给决策 API 在候选动作里挑一个：

```bash
# 单跑：拿当前游戏状态问模型下一步
S4_DECISION_URL='https://<你的决策端点>/v1beta/decisions' S4_DECISION_KEY='...' \
  python external/decision.py --sim 720875380115243027 --candidates eat,sleep,toilet,shower
# routines.yaml 里默认 decision.enabled: true；地址优先级 decision.url > S4_DECISION_URL / GEMINI_DECISION_CUSTOM_URL > external/.decision_url（已 gitignore）；
# 密钥优先级 S4_DECISION_KEY > external/.decision_key（已 gitignore）
```

- 接口：`POST <决策端点>`（地址不写死在代码里：用环境变量 `S4_DECISION_URL`（别名 `GEMINI_DECISION_CUSTOM_URL`）、`--url`、`routines.yaml` 的 `decision.url` 或本地 `external/.decision_url` 配置；`x-goog-api-key` 头，key 放 `S4_DECISION_KEY` 或本地 `external/.decision_key`，都不要写进仓库）。
- 三类问题：`choice`（从候选动作里选）、`score`（紧急度 低/中/高）、`noul`（现在要不要执行）。
- 挂机安全（永不停机）：
  - 置信度 ≥ `min_confidence`（默认 0.4）且 `should_act` 不为假 → 采用模型选项；选 `idle` 就跳过本轮；
  - **置信度不足** → 采用概率最高的那个候选动作（忽略 `idle`，避免模型犹豫时小人一直不动），日志 `decision` 里带 `low_confidence: true`；
  - **请求失败/超时/没给出选项** → 记一条 `decision_error`（含 `reason`、`error`、随机选中的 `action`），**随机选一个候选动作照常执行**；
  - **连续失败 `max_failures`（默认 2）次** → 熔断 `failure_cooldown`（默认 60）秒，期间直接随机选、不再等超时，到期自动重试；
  - 单次轮询里任何异常（含 `_due_actions` / `_execute_action` 崩溃）都被吞掉并记日志，守护进程循环永不退出。
- 特征会先过滤掉隐藏/性别/年龄/性取向/WickedWhims 等管道特质（`Creative、Lazy、Cheerful…`）；`/sim/{id}/state` 新增 `relationships`（按 `|友谊|+|浪漫|` 排序）与 `nearby_sims` 的关系分数。
- 客户端会带浏览器 UA（Cloudflare 会拦截默认的 `Python-urllib`，报 `403 error code: 1010`），429/5xx 按 `retries` 指数退避重试；`timeout` 默认 12 秒。

### 长期记忆（`external/memory.py`）

`events.jsonl` / `autopilot_actions.jsonl` 只是滚动窗口，重启或轮转就没了。`memory.py` 把每轮的动作、事件、关系变化沉淀成跨重启保留的记忆，每次决策再按「稳定画像 + 往日总结 + 显著/相关经历」召回给模型：

```bash
python external/memory.py --sim 720875380115243027 show          # 画像 + 每日总结 + 最近经历
python external/memory.py --sim 720875380115243027 recall --query 陈阿野
python external/memory.py --sim 720875380115243027 add "第一次自己做了饭"
python external/memory.py --sim 720875380115243027 digest        # 手动压缩今天
```

- **两层存储**（`external/logs/memory/`，每个 Sim 一份，跨重启保留）：
  - `<sim_id>.jsonl` 追加式经历：`action`（做成了什么）、`event`（着火/情绪崩溃/被搭话/需求告急，按严重度 0.25–0.95 赋重要度）、`relationship`（新认识的人、友谊/浪漫一次变动 ≥5 分）、`digest`（每日总结）、`note`（手动记的事）。默认保留最近 1000 条（超出 1.5 倍时裁到 1000）。
  - `<sim_id>.json` 画像：姓名、特征、关系快照（首次/最近时间与分数）、动作计数、每日桶（动作/事件计数 + 总结）、最近压缩时间。
- **每日总结**：每 6 小时（`memory.digest_interval`，换日时自动总结前一天）把当天压成一行，如 `2026-12-31：做了 14 件事（eat×5、sleep×3…）；发生 critical_need×1、fire×1`。原始经历被裁剪后总结仍在。
- **显著度衰减**：召回时每条经历得分 = `重要度 × 0.5^(天数/7)`，再按当前上下文（附近的人、重要关系、低于 40 的需求、查询词）加 0.6 命中加成；24 小时内的事走「最近的经历」，更早的按得分取。
- **接入点**：autopilot 每次轮询 `observe_state`（关系变化自动记一条）、每个动作/事件自动入记忆；决策简报里变成「长期记忆（性格、重要的人、习惯、往日总结）」+「最近的经历」；`agents/agent_env.py` 的简报多一节「长期记忆」；`--dry-run` 不写任何记忆。
- 配置在 `routines.yaml` 的 `memory:` 块（`enabled` / `digest_interval` / `recall_lines` / `max_episodes`）。

### 多角色隔离（`agents/agent_env.py`）

```bash
# 给 agent-a 加载环境：之后不带 sim 参数的 s4cli 命令都只作用于 1001
eval "$(python agents/agent_env.py --operator agent-a --format shell)"
python agents/agent_env.py --operator agent-a            # 打印并写出人设 + 当前状态简报
python agents/agent_env.py --operator agent-a --check    # 检查绑定的 Sim 是否在当前地段
python agents/agent_env.py --operator agent-b --exec -- <你的 Agent CLI 命令...>
```

详见 [agents/README.md](agents/README.md)。

### MCP Server（`mcp_server/mcp_server.py`）

纯标准库实现的 MCP stdio 服务（换行分隔的 JSON-RPC 2.0），不装 `mcp` 包也能用：

```bash
python mcp_server/mcp_server.py --selftest --base-url http://127.0.0.1:8765
python mcp_server/mcp_server.py --base-url http://127.0.0.1:8765   # 供 MCP 客户端以 stdio 拉起
```

客户端配置示例：

```json
{"mcpServers": {"sims4": {"command": "python",
                          "args": ["<绝对路径>/mcp_server/mcp_server.py"],
                          "env": {"S4BRIDGE_URL": "http://127.0.0.1:8765"}}}}
```

工具：`get_health`、`list_sims`、`get_sim_state`、`list_objects`、`push_sim_action`、`cancel_sim_actions`、`run_cheat`、`say`、`list_actions`、`get_routine_script`、`update_routine_script`、`upsert_tuning_action`、`get_roster`、`get_recent_events`。

- `push_sim_action` 同样走 tuning_map 解析 + 回退链，并写让位锁。
- `run_cheat` 对 `motherlode` / `kaching` / `rosebud` / `freerealestate` 要求 `confirm=true`。
- `update_routine_script` / `upsert_tuning_action` 只允许改 `--allow-dir`（默认 `external/`）内的文件；routines 先校验再原子替换并备份到 `logs/backups/`。

---

## 构建与安装

```bash
# 只构建到 dist/（默认行为，不会碰你的游戏目录）
python scripts/build_mod.py

# 构建 + 安装到 Mods（显式确认后执行）
python scripts/build_mod.py --install --mods-dir "E:\Electronic Arts\The Sims 4\Mods"
```

- 归档是普通 zip：根目录下是 `s4bridge/` 包，文件名 `s4bridge.ts4script`（游戏把归档加进 `sys.path` 后 `import s4bridge`）。
- **只打包 `.py` 源码**：游戏内嵌 Python 3.7，用本机 3.13 编译出的 `.pyc` 会因 magic number 不匹配而无法加载，让游戏自己编译最稳。
- 构建前会做 **Python 3.7 语法门禁**（`ast.parse(feature_version=(3, 7))`）。
- `--install` 会覆盖旧 `s4bridge.ts4script` 并清理 `Mods/__pycache__` 里的残留。
- 当前产物：`dist/s4bridge.ts4script`（9 个文件，22321 字节，sha256 `b01e1e7b…a01b`，见 `dist/build_info.json`）。

## 游戏内启用

1. 把 `s4bridge.ts4script` 放进 `Mods` 文件夹（本机：`E:\Electronic Arts\The Sims 4\Mods`）。
2. 游戏选项 → 其他 → 勾选「启用自定义内容和模组」和「允许脚本模组」，重启游戏。
3. 进存档后 `GET /health` 应显示 `"ready": true`；控制台（Ctrl+Shift+C）可用：
   - `s4bridge.status` 看监听地址、ready、tick 次数、队列深度
   - `s4bridge.stop` / `s4bridge.start` 停启桥接
4. 日志：`%TEMP%\s4bridge.log`（或 `S4BRIDGE_LOG` 指定路径）。

### 游戏内环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `S4BRIDGE_HOST` | `127.0.0.1` | 监听地址（只绑回环，不要改成 0.0.0.0） |
| `S4BRIDGE_PORT` | `8765` | 监听端口 |
| `S4BRIDGE_TICK` | `0.25` | 主线程 Alarm 周期（秒） |
| `S4BRIDGE_TIMEOUT` | `8.0` | 单个请求等待主线程的超时（秒） |
| `S4BRIDGE_TOKEN` | 空 | 设了就要求 `Authorization: Bearer <token>` |
| `S4BRIDGE_DISABLE` | 空 | 设为 `1` 跳过导入时自启（仍可用控制台 `s4bridge.start`） |
| `S4BRIDGE_LOG` | `%TEMP%/s4bridge.log` | 日志文件 |
| `S4BRIDGE_AUTO_DIALOGS` | `calls` | 弹窗自动应答策略：`off` / `calls`（只应答电话类）/ `all`（所有非选择器弹窗） |
| `S4BRIDGE_CALLS_AS_POPUPS` | `1` | 响铃中的来电直接变成弹窗（应答后屏幕上的电话一起消失） |
| `S4BRIDGE_DIALOG_DELAY` | `0.8` | 弹窗出现后等待多少秒再自动应答 |

### 外部工具环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `S4BRIDGE_URL` | `http://127.0.0.1:8765` | CLI / autopilot / MCP 连接的桥地址 |
| `S4BRIDGE_TOKEN` | 空 | 桥设了 token 时使用 |
| `S4_ACTIVE_SIM` | 空 | CLI 默认操作的 Sim（多 Agent 隔离核心） |
| `S4BRIDGE_YIELD_SECONDS` | `45` | CLI `do/cancel` 写让位锁的默认时长 |
| `S4BRIDGE_YIELD_FILE` | `external/logs/yield.json` | 让位锁文件路径 |
| `S4BRIDGE_EVENT_WEBHOOK` | 空 | autopilot 事件回调 URL（覆盖 roster 配置） |
| `S4BRIDGE_NO_LOG` | 空 | 设 `1` 关闭 `s4cli.log` |
| `S4_ROSTER_PATH` / `S4_TUNING_MAP_PATH` / `S4_MCP_ALLOWED_DIR` | `external/...` | MCP 服务的路径配置 |
| `S4_DECISION_KEY` | 空 | 决策打分 API 的 key（`routines.yaml` 的 `decision.api_key_env` 可改名） |
| `S4_DECISION_URL` / `GEMINI_DECISION_CUSTOM_URL` | 空（未配置则拒绝发请求） | 决策打分 API 的地址；也可用 `--url`、`routines.yaml` 的 `decision.url` 或本地 `external/.decision_url` |
| `S4_DECISION_MODEL` / `S4_DECISION_TIMEOUT` | `gemini-decision-1` / `60` | 决策打分 API 的模型与超时 |

---

## 线程模型（为什么不会卡死游戏）

```
HTTP 线程 (s4bridge-http)            游戏主线程 (Alarm -> Bridge.tick)
──────────────────────────           ──────────────────────────────────
解析请求、校验参数
dispatcher.submit(op, payload)  ──►  queue.Queue
  阻塞等待 Command.event                pump() 取出，调 adapter
  最多 timeout 秒                       adapter 返回 / 抛 BridgeError
  ◄── 唤醒，写 HTTP 响应            ◄── event.set()
/health、/ 不走队列，直接读快照
```

- 任何来自 HTTP 的读写都不会在 HTTP 线程里碰游戏 API（测试断言了执行线程名）。
- 游戏暂停在实时模式不影响：Alarm 是实时时钟。主菜单/加载界面时 Alarm 不跳，`/health` 仍返回 200 但 `game.stalled = true`，其余接口在超时后返回 `504 timeout`。
- **注意**：超时的命令并没有被取消，仍留在队列里，主线程恢复后会继续执行。写操作请把超时当作「结果未知」。

## 安全说明

- 默认只监听 `127.0.0.1`，单机本地使用；需要时设 `S4BRIDGE_TOKEN`。
- `POST /cheat` 等于把游戏控制台开放给本机任意进程（`testingcheats true` 会被自动打开）；请勿在多人/直播环境开放端口。
- 外部脚本（`external/`、`agents/`、`mcp_server/`）可自由修改；`in_game_mod/` 是锁死区，Agent 不应改。
- MCP 的文件编辑工具限制在 `external/` 内（`--allow-dir` 可改），路径逃逸（`../`、绝对路径越界）一律拒绝；routines 修改前先校验并备份。
- 桥接插件内部所有游戏 API 调用都包了 `try/except`，字段缺失只会降级为 `null`/`[]`，不会把异常抛进游戏主循环。

## 已验证 / 待游戏内验证

**已通过自动化测试（205 项）**：
- Phase 1（36）：HTTP 路由与信封、参数校验（400/405/413）、鉴权 401、未知 Sim 404、未就绪 503、无 tick 时 504、队列满/停机、主线程执行断言、`LiveGameAdapter` 读写、Mock 与真实桥接契约字段一致性、`build_mod.py` 打包/导入/安装/3.7 语法门禁。
- Phase 2（16）：`/objects` 过滤/半径/limit、`interact` 队列语义（`next/first/last`、运行标记、取消后接替）、全部错误码、新端点契约一致性、交互推送三条路径（`push_super_affordance` → `aop.test_and_execute` → `mixer_aop`）与 422 拒绝原因、取消队列、CLI 各子命令/回退链/退出码/token。
- Phase 3（36）：YAML 子集解析器、让位锁读写/过期/清理、autopilot 阈值/优先级/冷却/忙碌关键词/`max_queue`/作息窗口/`full|semi|manual`/事件检测与 webhook/日志、CLI 写锁、roster/personas 一致性校验、`agent_env.py`。
- Phase 4（18）：MCP `initialize`/通知/`ping`/`tools/list`/`tools/call`/批量/错误码/stdio 传输、14 个工具行为、`run_cheat` 确认门、文件工具路径逃逸拒绝与备份、子进程 stdio 往返。
- Phase 5（30）：弹窗钩子安装与捕获、电话弹窗自动拒绝（`calls` 模式）/`all` 模式/`off` 模式、延迟、响铃转弹窗、按钮别名与数字 id、选择器应答、策略校验、无 `ui` 模块时安全、`/dialogs*` 端点与 `dialog_not_found`/`dialog_respond_failed`/`bad_request`、Mock 弹窗、CLI `dialogs`/`respond`、MCP 3 个工具。
- Phase 7（16）：记忆存储（画像/动作计数/关系新识与 ≥5 分变动/事件重要度）、每日总结幂等与 `maybe_digest` 间隔、显著度+关键词召回与 24h 近期切分、损坏文件容错、经历裁剪、清理与统计、`render_context` 长短期记忆渲染、autopilot 动作/关系变化落盘与长记忆进决策简报、dry-run 不写记忆、agent 简报含长期记忆、CLI。
- Phase 6（28）：决策客户端参数校验、`x-goog-api-key`/UA、429 退避重试与 4xx 不重试、简报渲染（特征过滤/关系/人设/记忆/跳过 occult 需求）、`choice`/`score`/`noul` 摘要、置信度与 `idle`/`should_act` 判定、autopilot 多候选择优/低置信取最高概率/请求失败随机兜底并记 decision_error/连续失败熔断/轮询异常不致命/单候选不调 API/默认关闭、游戏内 `relationships` 与 `traits` 过滤、决策端点只从环境变量/参数/本地文件读取（源码不写死）。
- Phase 8（13）：游戏内 Python shell（`/exec`）表达式结果与 stdout 捕获、命名空间持久与 `reset`、语法错误/`SystemExit` 报告、stderr 捕获与 `sys.stdout` 恢复、输出截断、`/exec` 端点校验与往返、`s4shell.py` CLI。
- Phase 9（12）：YAML 输出器（与 `simple_yaml` 往返一致、多行块标量、超长回退块风格、特殊字符串加引号）、快照采集（household 识别、需求告警只算六项核心动机、关系标签/中文解码与裁剪、`--full`、家谱/WW 统计/进行中实例/最近动画、`/exec` 失败降级、`--no-ww` 不调 `/exec`、双文件落盘、桥不可达返回 2）。

**只能在游戏里验证**：`LiveGameAdapter` 依赖的真实 TS4 API 名称与行为（`sim_info.commodity_tracker.get_all_commodities()`、`sim_info.Buffs`、`sim.get_mood()/get_mood_intensity()`、`sim.queue`/`sim.si_state`、`sim.push_super_affordance`、`interactions.context.InteractionContext`、`interactions.aop.AffordanceObjectPair`、`interaction.cancel(FinishingType.USER_CANCEL, reason)`、`services.get_instance_manager(sims4.resources.Types.INTERACTION)`、`server.pick_info.PickInfo`、`sims4.commands.output` 捕获、`alarms.add_alarm_real_time`、`sim_info.trait_tracker.equipped_traits`、`sim_info.relationship_tracker`/`get_relationship_score(tid, 0|1)`、`services.ui_dialog_service()._active_dialogs`/`dialog_respond(id, rid, client)`/`UiDialogService.dialog_show` 的 `phone_ring_type`）是按 `reference/` 里的 TS4-MCP / Sims4AI 源码交叉核对后写的，不同游戏版本可能有差异。弹窗钩子和 `relationships` 是本轮新加的，**需要重启游戏加载新构建**后验证。进游戏后先看 `%TEMP%\s4bridge.log`，再依次验证 `curl /health`、`curl /sims`、`curl /sim/<id>/state`、`curl /objects`、`curl -X POST /sim/<id>/interact -d '{"affordance":"eat"}'`；有字段为 `null`、缺项或 422 `reasons` 时把日志/返回发我，通常只需要改 `game_api.py` 或 `external/tuning_map.json`。
