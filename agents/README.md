# agents/ — 多角色隔离启动层

一个 Agent 实例 = 一个 `operator` = 一个被绑定的 `S4_ACTIVE_SIM`。
`roster.yaml` 是唯一配置源；`agent_env.py` 负责把「人设 + 当前状态 + CLI 速查」打包成简报，并把环境变量固定到那个 Sim 上。

## 工作流

1. 在 `external/roster.yaml` 里给每个 Sim 配好 `operator`、`persona`、`autonomy`。
2. 每个 Agent 开一个自己的终端，先加载环境（二选一）：

   ```bash
   # bash / Git Bash / macOS / Linux
   eval "$(python agents/agent_env.py --operator agent-a --format shell)"

   # Windows cmd / PowerShell（逐行执行输出）
   python agents/agent_env.py --operator agent-a --format cmd
   ```

   加载后 `S4_ACTIVE_SIM=1001`、`S4_AGENT_NAME=agent-a`、`S4_AGENT_PERSONA=...`，
   之后所有 `s4cli.py do / state / cancel / say` 不带 sim 参数也只会作用于这个 Sim。
3. 生成简报并交给 Agent（或直接用 `--exec` 启动你的 Agent CLI）：

   ```bash
   python agents/agent_env.py --operator agent-a --out logs/agents/agent-a.md
   python agents/agent_env.py --operator agent-a --exec -- claude --print "先看看你现在状态"
   ```

   简报包含：人设卡正文、当前需求/资金/队列快照、其他角色与各自 operator、CLI 速查。
4. 另开一个终端跑自动托管（可只托管部分 Sim）：

   ```bash
   python external/autopilot.py                 # 读 roster.yaml 全部 sims
   python external/autopilot.py --sim 1001      # 只托管林小满
   ```
5. Agent 一旦执行 `s4cli.py do` / `cancel`，会在 `external/logs/yield.json` 写入让位锁（默认 45 秒），
   autopilot 在锁过期前不会碰这个 Sim；其他 Sim 不受影响，两个 Agent 可以并行。

## 多 Agent 并发隔离要点

| 隔离维度 | 机制 |
|---|---|
| 目标 Sim | `S4_ACTIVE_SIM`（CLI 默认目标）+ `--sim` 显式覆盖 |
| 人设/记忆 | 每个 operator 一份 `personas/*.md`，由 `agent_env.py` 注入；上下文互不共享 |
| 动作队列 | 各 Sim 队列独立；autopilot 只补自己负责的 Sim |
| 控制权让位 | `external/logs/yield.json` 按 sim 记录，key 同时兼容 sim_id 与姓名 |
| 事件路由 | `logs/events.jsonl` 每条事件带 `operator` 与 `persona` 字段，webhook 可直接按 operator 分发 |
| 日志 | `logs/s4cli.log`（每次 CLI 调用）、`logs/autopilot_actions.jsonl`、`logs/autopilot_polls.jsonl` |

## 常用参数

- `--format briefing|shell|cmd|json`
- `--check`：只检查该 Sim 是否在当前已加载的地段（游戏没进存档会返回 1）
- `--no-state`：不访问桥，只输出静态简报（离线准备 prompt 时用）
- `--exec -- <cmd...>`：带着 `S4_ACTIVE_SIM` 等环境变量执行任意 Agent CLI
