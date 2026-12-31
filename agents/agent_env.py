#!/usr/bin/env python3
"""agent_env.py - per-agent environment + persona briefing (multi-sim isolation).

Given an operator name (or a sim id/name), it looks the sim up in
``external/roster.yaml`` and:

* prints environment variables that pin the CLI to that sim (``S4_ACTIVE_SIM``),
  so two agents can run side by side without touching each other's sim;
* writes (and prints) a briefing markdown file that combines the persona card,
  the sim's current state snapshot and a CLI cheat sheet - ready to be used as
  the agent's system prompt / context;
* optionally runs a command (an agent CLI) with those environment variables.

Examples:
    python agents/agent_env.py --operator agent-a                 # human briefing + env
    python agents/agent_env.py --operator agent-a --format shell  # eval "$(python agents/agent_env.py ...)"
    python agents/agent_env.py --sim 1002 --format json
    python agents/agent_env.py --operator agent-a --exec -- some-agent-cli --flag
    python agents/agent_env.py --operator agent-b --check         # is the sim in the current zone?
"""

import argparse
import json
import os
import shlex
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXTERNAL = os.path.join(ROOT, 'external')
if EXTERNAL not in sys.path:
    sys.path.insert(0, EXTERNAL)

import autopilot  # noqa: E402
import s4cli  # noqa: E402


def find_entry(roster, operator=None, sim=None):
    entries = roster.get('sims') or []
    if sim:
        needle = str(sim).strip().lower()
        for entry in entries:
            if entry['sim_id'].lower() == needle or entry['name'].lower() == needle:
                return entry
        return None
    if operator:
        for entry in entries:
            if str(entry.get('operator') or '').lower() == str(operator).lower():
                return entry
        return None
    return entries[0] if entries else None


def persona_text(roster, entry):
    rel = entry.get('persona')
    if not rel:
        return ''
    path = rel if os.path.isabs(rel) else os.path.join(os.path.dirname(roster['path']), rel)
    try:
        with open(path, 'r', encoding='utf-8') as fh:
            return fh.read().strip()
    except OSError:
        return '(persona file not found: %s)' % path


def build_env(roster, entry):
    bridge = roster.get('bridge') or {}
    sim_id = entry.get('sim_id') or entry.get('name')
    env = {
        'S4_ACTIVE_SIM': str(sim_id),
        'S4_AGENT_NAME': str(entry.get('operator') or ''),
        'S4BRIDGE_URL': str(bridge.get('url') or os.environ.get('S4BRIDGE_URL') or s4cli.DEFAULT_URL),
        'S4BRIDGE_TOKEN': str(bridge.get('token') or os.environ.get('S4BRIDGE_TOKEN') or ''),
        'S4BRIDGE_YIELD_SECONDS': ('%g' % float(entry.get('yield_seconds') or 45)),
    }
    rel = entry.get('persona')
    if rel:
        env['S4_AGENT_PERSONA'] = rel if os.path.isabs(rel) else os.path.join(os.path.dirname(roster['path']), rel)
    return env


def fetch_state(env, sim_id):
    client = s4cli.Client(env['S4BRIDGE_URL'], token=env.get('S4BRIDGE_TOKEN'), timeout=3.0)
    try:
        _status, envl = client.request('GET', '/sim/%s/state' % sim_id)
    except s4cli.CliError as exc:
        return None, str(exc)
    if not envl.get('ok'):
        err = envl.get('error') or {}
        return None, '%s: %s' % (err.get('code'), err.get('message'))
    return envl.get('data') or {}, None


def render_state(state):
    sim = state.get('sim') or {}
    lines = ['- **%s** (`%s`)  位置 %s' % (sim.get('name'), sim.get('sim_id'), sim.get('position'))]
    funds = state.get('funds') or {}
    mood = state.get('mood') or {}
    lines.append('- 资金：%s ｜ 情绪：%s' % (funds.get('money'), mood.get('name')))
    needs = state.get('needs') or []
    if needs:
        lines.append('- 需求：' + '，'.join('%s %s%%' % (n.get('name'), n.get('percent')) for n in needs))
    queue = state.get('interaction_queue') or []
    if queue:
        lines.append('- 队列：' + '，'.join(('*%s*' % q.get('name')) if q.get('is_running') else q.get('name')
                                         for q in queue))
    else:
        lines.append('- 队列：（空）')
    buffs = state.get('buffs') or []
    if buffs:
        lines.append('- Buff：' + '，'.join(str(b.get('name')) for b in buffs))
    return '\n'.join(lines)


def _memory_lines(roster, entry, state, limit=8):
    """Long-term memory lines for the briefing (empty when nothing is stored yet)."""
    try:
        import memory as memory_mod
    except Exception:
        return []
    log_dir = (roster.get('autopilot') or {}).get('log_dir') or 'logs'
    if not os.path.isabs(log_dir):
        base = os.path.dirname(roster.get('path') or '') or ROOT
        log_dir = os.path.join(base, log_dir)
    sim_id = str(entry.get('sim_id') or ((state or {}).get('sim') or {}).get('sim_id') or '')
    if not sim_id:
        return []
    try:
        store = memory_mod.MemoryStore(os.path.join(log_dir, 'memory'))
        if not os.path.exists(store.episodes_path(sim_id)) and not os.path.exists(store.profile_path(sim_id)):
            return []
        return store.recall(sim_id, limit=limit, include_recent=True)
    except Exception:
        return []


def build_briefing(roster, entry, env, state=None, state_error=None):
    lines = []
    lines.append('# Agent 简报：%s → %s（%s）' % (env['S4_AGENT_NAME'] or 'agent', entry.get('name') or entry.get('sim_id'),
                                              entry.get('sim_id')))
    lines.append('')
    lines.append('- 操作者（operator）：`%s`' % (entry.get('operator') or '-'))
    lines.append('- 托管级别（autonomy）：`%s`' % entry.get('autonomy'))
    lines.append('- 绑定目标：`S4_ACTIVE_SIM=%s`（只允许操作这个 Sim）' % env['S4_ACTIVE_SIM'])
    lines.append('- 桥地址：`%s`' % env['S4BRIDGE_URL'])
    lines.append('')
    lines.append('## 人设')
    lines.append('')
    lines.append(persona_text(roster, entry) or '（未配置 persona 文件）')
    lines.append('')
    lines.append('## 当前状态快照')
    lines.append('')
    if state is not None:
        lines.append(render_state(state))
    else:
        lines.append('（暂时拿不到状态：%s）' % (state_error or 'bridge unreachable'))
    lines.append('')
    memory_lines = _memory_lines(roster, entry, state)
    if memory_lines:
        lines.append('## 长期记忆（memory.py 持久化：特征 / 重要的人 / 习惯 / 往日总结 / 显著经历）')
        lines.append('')
        for item in memory_lines:
            lines.append('- ' + item)
        lines.append('')
    others = [e for e in roster.get('sims') or [] if e is not entry]
    if others:
        lines.append('## 其他角色（只能通过社交动作互动，不能替他们做决定）')
        lines.append('')
        for other in others:
            lines.append('- %s（`%s`）：operator=`%s`，autonomy=`%s`'
                         % (other.get('name'), other.get('sim_id'), other.get('operator'), other.get('autonomy')))
        lines.append('')
    lines.append('## CLI 速查')
    lines.append('')
    lines.append('```bash')
    lines.append('s4cli.py state                      # 查看绑定 Sim 的状态')
    lines.append('s4cli.py objects --near $S4_ACTIVE_SIM --radius 8')
    lines.append('s4cli.py do eat                     # 动作名走 tuning_map.json，可加 --dry-run 先看请求')
    lines.append('s4cli.py do chat <sim_id>           # 社交动作需要目标')
    lines.append('s4cli.py cancel                     # 清空队列（会自动让 autopilot 让位 %s 秒）' % env.get('S4BRIDGE_YIELD_SECONDS'))
    lines.append('s4cli.py say "一句话"               # 游戏内通知，展示角色内心独白')
    lines.append('s4cli.py cheat "motherlode"         # 仅在人类明确要求时使用')
    lines.append('```')
    lines.append('')
    lines.append('> 每次 `do` / `cancel` 都会写让位锁（默认 %s 秒），期间 autopilot 不会抢动作队列。'
                 % env.get('S4BRIDGE_YIELD_SECONDS'))
    return '\n'.join(lines)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    # ``--exec -- cmd args...`` is split off before argparse: REMAINDER on an
    # optional flag is unreliable across Python versions, a manual split is not.
    exec_cmd = None
    if '--exec' in argv:
        index = argv.index('--exec')
        exec_cmd = argv[index + 1:]
        argv = argv[:index]
        if exec_cmd and exec_cmd[0] == '--':
            exec_cmd = exec_cmd[1:]
    parser = argparse.ArgumentParser(
        description='Prepare env vars + persona briefing for one agent/sim',
        epilog='--exec -- <cmd ...>   run a command with S4_ACTIVE_SIM / S4BRIDGE_URL / S4_AGENT_* set')
    parser.add_argument('--operator', help='operator name from roster.yaml (e.g. agent-a)')
    parser.add_argument('--sim', help='sim id or name (alternative to --operator)')
    parser.add_argument('--roster', default=os.path.join(EXTERNAL, 'roster.yaml'))
    parser.add_argument('--format', default='briefing', choices=('briefing', 'shell', 'cmd', 'json'),
                        help='briefing = human text; shell/cmd = env lines; json = env object')
    parser.add_argument('--out', default=None, help='write the briefing markdown to this path '
                                                     '(default logs/agents/<operator>-briefing.md)')
    parser.add_argument('--no-state', action='store_true', help='do not query the bridge for a state snapshot')
    parser.add_argument('--check', action='store_true', help='only verify the sim exists in the loaded zone')
    args = parser.parse_args(argv)
    if not args.operator and not args.sim:
        parser.error('give --operator or --sim')
    roster = autopilot.load_roster(args.roster)
    entry = find_entry(roster, operator=args.operator, sim=args.sim)
    if entry is None:
        print('error: no roster entry matches operator=%r sim=%r' % (args.operator, args.sim), file=sys.stderr)
        return 2
    env_vars = build_env(roster, entry)

    if args.format == 'json':
        print(json.dumps(env_vars, ensure_ascii=False, indent=2))
    elif args.format == 'shell':
        for key, value in env_vars.items():
            print('export %s=%s' % (key, shlex.quote(value)))
    elif args.format == 'cmd':
        for key, value in env_vars.items():
            print('set %s=%s' % (key, value))
    else:
        state, state_error = (None, None)
        if not args.no_state:
            state, state_error = fetch_state(env_vars, env_vars['S4_ACTIVE_SIM'])
        if args.check:
            if state is not None:
                print('ok: %s (%s) is in the loaded zone' % (entry.get('name'), entry.get('sim_id')))
                return 0
            print('not ready: %s' % state_error, file=sys.stderr)
            return 1
        briefing = build_briefing(roster, entry, env_vars, state=state, state_error=state_error)
        out_path = args.out
        if out_path is None:
            log_dir = (roster.get('autopilot') or {}).get('log_dir') or 'logs'
            if not os.path.isabs(log_dir):
                log_dir = os.path.join(os.path.dirname(roster['path']), log_dir)
            out_path = os.path.join(log_dir, 'agents', '%s-briefing.md' % (entry.get('operator') or entry.get('sim_id')))
        try:
            os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
            with open(out_path, 'w', encoding='utf-8') as fh:
                fh.write(briefing + '\n')
            print(briefing)
            print('\n[briefing written to %s]' % out_path, file=sys.stderr)
        except OSError as exc:
            print(briefing)
            print('[could not write briefing: %s]' % exc, file=sys.stderr)

    if exec_cmd is not None:
        if not exec_cmd:
            print('error: --exec needs a command after --', file=sys.stderr)
            return 2
        full_env = dict(os.environ)
        full_env.update(env_vars)
        try:
            return subprocess.call(exec_cmd, env=full_env)
        except OSError as exc:
            print('error: could not run %r: %s' % (exec_cmd[0], exc), file=sys.stderr)
            return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
