# external/ — 可自由编辑区（Agent 的「手脚」）

这里放运行在游戏进程之外的脚本，AI Agent 可以自由修改和扩展；改崩了不影响游戏本体。

| 文件 | 作用 |
|---|---|
| `s4cli.py` | 命令行客户端：`health / sims / state / objects / do / cancel / cheat / say / actions / dialogs / respond`，支持 `--json`、`--base-url`、`--token`、`--sim`、`S4_ACTIVE_SIM`、`S4BRIDGE_URL`；`do` 按 `tuning_map.json` 解析动作并沿 `fallbacks` 重试；`do/cancel` 会写让位锁（`--yield 秒` / `--no-yield`）；`dialogs` 查看/设置弹窗自动应答策略，`respond` 手动应答某个弹窗 |
| `snapshot.py` | **状态快照**：一次抓取「游戏状态 + 人设」写到 `external/state/snapshot.yaml`（给人/Agent 看）和 `snapshot.json`（给程序读）。内容：`meta`（游戏时间、资金、弹窗、告警）、`roster`（roster.yaml + 人设卡全文）、`sims`（每个家人：需求/心情/职业/志向/技能/特质/偏好/关系中文标签/家谱/当前队列/WickedWhims 统计与伴侣）、`zone_others`、`ww`（进行中实例 + 最近/最常播动画）。`--watch 30` 定时刷新、`--no-ww` 跳过 `/exec`、`--full` 不裁剪关系、`--print` 直接打印。Agent 直接读文件即可，不用再一条条查接口 |
| `state/` | 快照输出目录（`snapshot.yaml` / `snapshot.json`，运行产物，不进版本库） |
| `tuning_map.json` | 人类可读动作名 → `affordance` / 默认 `target` / `aliases` / `fallbacks`；带 `verified` 标注哪些来自参考项目、哪些是待验证的猜测。Agent 可随时补充（或通过 MCP 工具 `upsert_tuning_action`） |
| `s4shell.py` | 游戏内 Python 的远程 shell/REPL：把源码 POST 到游戏内桥的 `/exec`，在主线程执行并返回 `result`（表达式 repr）、`stdout`/`stderr`、`error`（traceback）。命名空间跨调用保留，`--reset` / `:reset` 清空；预置 `adapter`（`LiveGameAdapter`）、`services`、`sims4`、`commands`、`shell`。用法：`s4shell.py "1 + 2"`、`-f probe.py`、`-`（stdin）、无参数进交互 REPL（支持多行块）。用来**不重启游戏**实时试新抓取逻辑 |
| `autopilot.py` | 零 Token 生理维持守护进程：轮询需求 → 按 `routines.yaml` 阈值/冷却/作息推交互；支持 `full/semi/manual` 三种托管级别、让位锁、事件钩子（`logs/events.jsonl` + 可选 webhook / 游戏内通知）。`routines.yaml` 的 `decision.enabled` 打开后，多个候选动作会交给 `decision.py` 结合特征/人设/记忆择优（`--once`、`--dry-run`、`--json`、`--sim`） |
| `decision.py` | 决策打分层客户端：把「特征 + 人设 + 需求/情绪 + 人际关系 + 最近记忆」拼成简报，POST 到配置的决策端点（`S4_DECISION_URL` / `GEMINI_DECISION_CUSTOM_URL` / `--url` / `routines.yaml`，代码里不写死；Gemini 风格 `questions`：choice / score / noul），解析 `answers` 并给出推荐动作；自带 UA、429 退避重试；置信度不足时取概率最高的候选，请求失败由 autopilot 记 `decision_error` 并随机兜底（连续失败会熔断一段时间）。可单独 CLI 试跑：`python external/decision.py --sim 720875380115243027 --candidates eat,sleep,toilet,shower` |
| `routines.yaml` | 托管规则：`thresholds`（需求百分比）、`actions`（需求→动作名）、`busy_keywords`、`cooldowns`、`max_queue`、`schedule`，以及 `decision`（决策打分开关/端点/模型/阈值/熔断）与 `memory`（长期记忆开关/总结间隔/召回条数/保留条数） |
| `roster.yaml` | 多角色配置：每个 Sim 的 `operator` / `persona` / `autonomy` / 可选 `needs` 阈值覆盖；`bridge` 与 `autopilot` 全局配置 |
| `personas/*.md` | 角色人设卡（由 `agents/agent_env.py` 注入 Agent 作为 system prompt） |
| `control.py` | 让位锁（`logs/yield.json`，原子写入）：`mark_agent_activity` / `is_yielded` / `clear_yield` / `prune`；也可 `python control.py show|clear|prune` 查看 |
| `simple_yaml.py` | 极简 YAML 子集解析器（嵌套映射、块列表、行内列表/映射、注释、标量；也接受 JSON），不依赖 PyYAML |
| `tools/screengrab.py` | 纯标准库截屏（BMP），用于在游戏外观察画面/验证弹窗是否被点掉；`--small` 可缩小输出 PNG |
| `tools/imgutil.py` | 纯标准库 BMP→PNG 缩放/裁剪工具，配合 `screengrab.py` 使用 |
| `memory.py` | 长期记忆：`logs/memory/<sim_id>.jsonl`（动作/事件/关系变化/每日总结，带重要度与标签）+ `<sim_id>.json`（特征、关系快照、动作计数、每日总结）；按显著度衰减 + 上下文关键词召回。CLI：`show / add / digest / recall / stats / clear` |
| `logs/` | 运行日志：`s4cli.log`、`events.jsonl`、`autopilot_polls.jsonl`、`autopilot_actions.jsonl`、`yield.json`、`memory/`（长期记忆）、`backups/`、`agents/*-briefing.md`（不进版本库） |

常用命令：

```bash
export S4BRIDGE_URL=http://127.0.0.1:8765
python external/s4cli.py state 1001
python external/s4cli.py do 1001 eat --dry-run
python external/s4shell.py "adapter.list_sims()[0]['name']"
python external/snapshot.py            # 刷新 external/state/snapshot.{yaml,json}
python external/snapshot.py --watch 30 # 每 30 秒刷新一次
python external/autopilot.py --once --dry-run --json
python external/control.py show
```

接口契约见 `../docs/API.md`；`../in_game_mod/s4bridge/` 属于锁死区，不要改。
