# s4bridge HTTP API（v0.1.0 / api 1）

默认地址 `http://127.0.0.1:8765`。请求与响应均为 UTF-8 JSON。

## 信封

成功（HTTP 200）：

```json
{"ok": true, "data": { }, "error": null}
```

失败（HTTP 4xx/5xx）：

```json
{"ok": false, "data": null, "error": {"code": "sim_not_found", "message": "...", "details": null}}
```

`details` 仅在部分错误里出现（如 405 的 `{"allow": ["GET"]}`）。

## 错误码与状态码

| HTTP | code | 触发场景 |
|---|---|---|
| 400 | `bad_request` | JSON 非法、不是对象、字段缺失/类型不对 |
| 401 | `unauthorized` | 服务端设了 `S4BRIDGE_TOKEN` 但请求没带/带错 `Authorization: Bearer <token>` |
| 404 | `not_found` | 路径不存在 |
| 404 | `sim_not_found` | 当前地段找不到该 `sim_id` 或姓名 |
| 404 | `affordance_not_found` | `interact` 的 affordance / tuning 名匹配不到任何交互（可用 `GET /objects` 看物件提供的 `super_affordances`） |
| 404 | `target_not_found` | `interact` 的 `target_id` 既不是物件 id、Sim id，也不是地段内可匹配的名字 |
| 404 | `interaction_not_found` | `cancel` 指定了 `interaction_id`，但该动作不在运行/队列里（或拒绝取消） |
| 404 | `dialog_not_found` | `/dialogs/{id}/respond` 指定的弹窗已不在屏幕上；`details.open` 是当前还开着的 id 列表 |
| 422 | `dialog_respond_failed` | 游戏拒绝了这次应答（按钮 id 不存在或弹窗已关）；`details.responses` 是可选项 |
| 503 | `dialogs_unavailable` | 对话框服务尚未就绪（主菜单 / 加载中） |
| 405 | `method_not_allowed` | 路径存在但方法不对 |
| 409 | `sim_not_instanced` | 目标 Sim 在当前地段没有实例化（不在场 / 正在换区） |
| 413 | `payload_too_large` | 请求体超过 `max_body_bytes`（默认 1 MB） |
| 422 | `interact_failed` | 游戏拒绝了这个交互（条件不满足/目标不对），`details` 带 `affordance`、`match`、`reasons` |
| 500 | `cheat_failed` / `notify_failed` / `internal_error` | 游戏内 API 抛错 |
| 503 | `game_not_ready` | 游戏在主菜单/加载中，没有已加载的地段 |
| 503 | `queue_full` | 主线程队列满（默认 256），稍后重试 |
| 503 | `unavailable` | 桥接正在关闭 |
| 504 | `timeout` | 主线程在 `timeout_seconds`（默认 8s）内没消费命令：游戏暂停在主菜单、或 Alarm 没装成功 |

---

## GET /

服务自述。`data`：

```json
{
  "service": "s4bridge", "version": "0.1.0", "api": 1,
  "endpoints": [{"method": "GET", "path": "/health", "description": "..."}]
}
```

## GET /health

**不走队列**，读主线程最近一次 tick 写入的快照，因此游戏卡在主菜单也能立刻回答。

```bash
curl -s http://127.0.0.1:8765/health
```

```json
{
  "ok": true,
  "data": {
    "service": "s4bridge", "version": "0.1.0", "api": 1,
    "started_at": 1798572777.45, "uptime_s": 12.3,
    "listening": {"host": "127.0.0.1", "port": 8765},
    "game": {
      "ready": true, "zone_id": 9001, "lot_id": 4001, "sim_count": 3,
      "ticks": 49, "last_tick_at": 1798572789.6, "last_tick_age_s": 0.12,
      "tick_seconds": 0.25, "stalled": false
    },
    "queue": {"depth": 0, "stats": {"submitted": 3, "completed": 3, "failed": 0, "timeouts": 0, "rejected": 0}},
    "auth_required": false
  },
  "error": null
}
```

- `game.ready`：地段已加载且 Sim 管理器可用。
- `game.stalled`：`last_tick_age_s` 超过 `max(4 × tick_seconds, 2s)` 或从未 tick 过 → 主循环没在跑，写接口会 504。
- `queue.depth`：等待主线程执行的命令数。

## GET /sims

当前地段（zone）内所有 Sim，按「家庭成员优先、姓名」排序。走队列。

```bash
curl -s http://127.0.0.1:8765/sims
```

```json
{
  "ok": true,
  "data": {
    "zone_id": 9001,
    "count": 2,
    "sims": [
      {
        "sim_id": "1001", "name": "林小满", "first_name": "林小满", "last_name": "",
        "gender": "FEMALE", "age": "ADULT", "species": "HUMAN", "occult": null,
        "household_name": "林家",
        "is_household": true, "is_selectable": true, "household_id": "h-1",
        "position": [4.0, 6.0, 0.0], "level": 0, "current_interaction": null
      }
    ]
  },
  "error": null
}
```

| 字段 | 说明 |
|---|---|
| `sim_id` | 游戏内 `sim_info.sim_id`（跨存档稳定），字符串化 |
| `name` | `first_name + " " + last_name`，去首尾空格 |
| `gender` | `MALE` / `FEMALE`（`Gender` 位标志：`0x1000` 男、`0x2000` 女；兼容枚举名） |
| `age` | `BABY` / `TODDLER` / `CHILD` / `TEEN` / `YOUNGADULT` / `ADULT` / `ELDER`（`Age` 位标志：1/2/4/8/16/32/64，取不到枚举名时按位回退） |
| `species` | `HUMAN` / `DOG` / `CAT` / `FOX` / `HORSE` 等 |
| `occult` | 超自然类型（`WEREWOLF` / `VAMPIRE` / `WITCH` / `MERMAID` / `ALIEN` / `FAIRY`，可多个用 `+` 连接），普通人为 `null`；优先读 `sim_info.current_occult_types`（`OccultType` 位标志：HUMAN=1 / ALIEN=2 / VAMPIRE=4 / MERMAID=8 / WITCH=16 / WEREWOLF=32 / FAIRY=64，忽略 HUMAN），回退到 `OccultWerewolf` 这类超自然特质（忽略 `Occult_NoOccult` 与 `OccultWerewolf_Temperaments_*` 等衍生特质）与 `is_ghost` |
| `household_name` | 家庭名（取不到为 `null`） |
| `is_household` | 是否属于当前激活家庭（`services.active_household()`） |
| `is_selectable` | 是否可操控 |
| `position` / `level` | 地段内坐标 `[x, y, z]` 与楼层 |
| `current_interaction` | 动作队列里第一个正在执行的交互名，空闲为 `null` |

## GET /sim/{sim_id}/state

精细状态。`sim_id` 可以是 id，也可以是姓名（URL 编码，如 `/sim/%E6%9E%97%E5%B0%8F%E6%BB%A1/state`）。走队列。

```bash
curl -s http://127.0.0.1:8765/sim/1001/state
```

`data` 字段：

| 字段 | 类型 | 说明 |
|---|---|---|
| `sim` | object | 同 `/sims` 里的单条摘要（含 `gender` / `age` / `species` / `occult` / `household_name`） |
| `needs` | array | 6 项生理需求，按游戏返回顺序：`[{id, name, value, min, max, percent}]`；数据来自 `sim_info.commodity_tracker`（按名字含 `motive` 过滤），`id` 形如 `commodity_motive_hunger`，`name` 去掉前缀为 `hunger` / `bladder` / `hygiene` / `energy` / `social` / `fun`；`value` 为原始值（−100..100），`percent` 为 0–100 |
| `buffs` | array | `[{id, name, time_left, count, mood?}]`，`id` 形如 `buff_happy`；`mood` 为该 buff 关联的情绪类型（取得到时才有） |
| `mood` | object | `{id, name, intensity}`，无则 `id`/`name` 为 `null`，`intensity` 来自 `get_mood_intensity()` |
| `funds` | object | `{household_id, money}`（家庭资金） |
| `interaction_queue` | array | `[{id, name, target, target_id, is_running, user_directed}]`，按队列顺序；`user_directed=true` 表示玩家或外部 Agent 推的（autopilot 会因此让位） |
| `career` | array | `[{name, level, level_name, at_work}]`，可多份职业 |
| `traits` | array | 人格 / 奖励特质名（去掉 `trait_` 前缀），已过滤隐藏、性别、年龄、性取向、职业、WickedWhims 等管道特质；如 `["Creative", "Lazy", "Cheerful"]` |
| `traits_raw` | array | 全部已装备特质的原始名（含隐藏/性别选项/取向/超自然/WickedWhims 等管道特质），用于排查与偏好解析 |
| `relationships` | array | 重要人际关系，按 `|friendship| + |romance|` 降序，最多 15 条：`{sim_id, name, gender, age, species, friendship, romance, depth, is_household, compatibility?, bits?, labels?}`；分数来自 `relationship_tracker.get_relationship_score(sim_id)`（默认友谊轨道）与 `track=RelationshipTrack.ROMANCE_TRACK`（浪漫轨道），`depth` 来自 `get_relationship_depth`，`compatibility` 为 `{level, score}`（`get_compatibility_level/score`，如 `NEUTRAL`），`bits` 为 `get_all_bits` 的原始关系位（最多 16 条，如 `family_Target_IsBrotherSisterOf_Actor`、`TURBODRIVER:WickedWhims_RelBit_Attractiveness_Visual_High`），`labels` 为归类后的可读标签：`{family: [...], friendship: str|null, romance: [...], attraction: str|null, milestones: [...]}`（如 `family: ["brother_sister"]`、`friendship: "disliked"`、`romance: ["acquaintances"]`、`attraction: "high"`、`milestones: ["no_longer_friends", "woohoo"]`；`family` 是对方相对本人的亲属关系，`attraction` 来自 WickedWhims 的视觉吸引位） |
| `family` | object | 家谱亲属（来自 `sim_info.genealogy`，比 `relationships` 的 `family_*` 位更全：没见过的亲属、甚至已无 sim_info 的亲属也能列出）：`{parents?, children?, siblings?, grandparents?, other?}`，每组为 `[{sim_id, name, relation, gender, age, species, is_household}]`；`relation` 取 `get_family_relationship_bit(sim_id)` 归一化后的值（如 `parent`、`brother_sister`、`halfsibling`、`niece_nephew`、`son_or_daughter`、`stepchild`、`stepparent`、`grandchild`），取不到时回退为组名（`parent`/`child`/`sibling`/`grandparent`/`relative`）；`other` 是家谱里除父母/子女/兄弟姐妹/祖辈外的其余亲属（侄甥、孙辈、继亲等）；`name` 为 `null` 表示该亲属当前没有 sim_info |
| `nearby_objects` | array | 同地段可交互物件，按与小人距离升序，最多 30：`{object_id, name, position, distance}`；`position` 未知时 `distance` 为 `null` |
| `nearby_sims` | array | 15 米内其他小人，最多 20：`{sim_id, name, distance, friendship, romance}`（关系分数取不到时为 `null`） |
| `age` / `gender` | string | 可读值：`YOUNGADULT` / `MALE` 等（不再输出 `16` / `4096` 这类原始位标志） |
| `species` / `occult` | string | 种族与超自然类型，同 `/sims` 摘要 |
| `aspiration` | object | `{primary, satisfaction_points}`：人生志向的调优名（如 `Track_Food_B`）与满足点数（`sim_info.get_satisfaction_points()`，回退 `get_whim_bucks`） |
| `skills` | array | 已学技能（等级 > 0），按等级降序，最多 30：`[{name, level, value, max_level?}]`；已过滤 `Hidden_*`（及 `stat_type.is_hidden`）隐藏技能，`name` 去掉 `AdultMajor_` / `AdultMinor_` / `ChildMajor_` 等年龄前缀（如 `AdultMajor_HomestyleCooking` → `HomestyleCooking`） |
| `preferences` | object | 取向与 WickedWhims 偏好（从特质解析）：`{orientation, attracted_to: {male, female}, woohoo_interests: {male, female}, exploring_sexuality, gender_options, wickedwhims_traits, attraction: {turn_ons, turn_offs}, orientation_traits}`。`orientation` 由 `GenderOptions_AttractedTo*` 与本性别推导：`HETEROSEXUAL` / `HOMOSEXUAL` / `BISEXUAL` / `NONE`；`attracted_to` 与 `woohoo_interests` 保留原始布尔（`true`=被吸引，`false`=明确不被吸引，`null`=未知）；`gender_options` 汇总 `GenderOptions_*`（如 `frame: masculine`、`clothing: menswear`、`pregnancy: canbeimpregnated`、`toilet: standing`）；`wickedwhims_traits` 为 `TURBODRIVER:` / `WickedWhims` / `WW_*` 前缀特质；`attraction.turn_ons` / `turn_offs` 按类别归并 `ATTRACTION_*_TURN_ON/OFF`（如 `hair_color: [black]`、`fashion: [rocker]`） |
| `outfit` | object | 当前服饰：`{category, index, parts: [{body_type, part_id, name}]}`；`category` 如 `EVERYDAY`（`get_current_outfit()` 返回原始整数，按 `OutfitCategory` 枚举/内置表转名），`parts` 来自 `sim_info.get_outfit(category, index)` 的 `part_ids`/`body_types`，`body_type` 如 `UPPER_BODY` / `LOWER_BODY` / `SHOES` / `HAIR` / `EYEBROWS` / `SKINDETAIL_*` / `BODYHAIR_*`（同时包含服装与身体特征部件），`name` 由 `sims.outfits.outfit_utils.get_cas_part_name(part_id)` 解析；注意正式版游戏里该函数被调试开关关掉（namemap 为空，只会返回 `str(part_id)`），所以拿不到可读名时统一为 `null`（不会把数字 id 当成名字），部件身份请用 `part_id` + `body_type` 判断（`part_id` 可能是大于 2^63 的 uint64，游戏 `_cas.get_caspart_bodytype(part_id)` 同样接受） |
| `appearance` | object | 外貌与身体特征：`{skin_tone, skin_tone_shift?, physique?, body_modifiers?, face_modifiers?, aged_body_modifiers?, aged_face_modifiers?, sculpts?, height?, voice?}`。`physique` 来自 `sim_info.physique`（逗号分隔的 `BodyBlendTypes` 数值，仅输出非零项：`HEAVY` / `FIT` / `LEAN` / `BONY` / `PREGNANT` / `HIPS_WIDE` / `HIPS_NARROW` / `WAIST_WIDE` / `WAIST_NARROW`）；`body_modifiers` / `face_modifiers` / `aged_*` / `sculpts` 来自 `sim_info.facial_attributes`（`PersistenceBlobs_pb2.BlobSimFacialCustomizationData` 序列化字节），为非零滑条 `{key: amount}`（键为 uint64 滑条键，身高滑条等模组滑条也在其中）；`height` 仅在存在 `sim_info.height` / `get_height()` 时出现（原版游戏没有身高属性，身高只能由滑条模组写入 `body_modifiers` / `face_modifiers`）；`voice` 为 `{pitch, actor, effect}` |
| `pregnancy` | object | `{pregnant, progress?}`；取不到 `is_pregnant` 时为 `null` |
| `zone_id` / `timestamp` | number | 当前地段 id 与服务器时间戳（秒） |

游戏里取不到的字段会退化为 `null` 或 `[]`，不会报错。

## GET /objects

当前地段可交互物件（排除 Sim 本身），供 `interact` 选目标。走队列。

```bash
curl -s "http://127.0.0.1:8765/objects?query=fridge"
curl -s "http://127.0.0.1:8765/objects?near_sim_id=1001&radius=6&limit=20"
```

查询参数：

| 参数 | 默认 | 说明 |
|---|---|---|
| `query` | 无 | 对物件类型名/定义名做不区分大小写的子串过滤（如 `fridge`、`bed`） |
| `near_sim_id` | 无 | Sim id 或姓名；只返回以该 Sim 为中心、`radius` 米内的物件，并按距离升序 |
| `radius` | `10` | 配合 `near_sim_id` 使用（0–1000） |
| `limit` | `80` | 最多返回多少条（1–500），`total_matching` 仍是过滤后的总数 |

`data`：

```json
{
  "count": 1,
  "total_matching": 1,
  "objects": [
    {
      "object_id": 201, "name": "fridge", "type": "object_Fridge",
      "def_id": 13000, "position": [4.5, 6.5, 0.0], "level": 0, "room": 1,
      "distance": 0.707,
      "super_affordances": ["fridge_CookAutonomously", "fridge_QuickMeal"]
    }
  ]
}
```

- `name`：优先取 `definition.name`（去掉 `object_` 前缀），否则用类名。
- `type`：游戏对象的类名（`type(obj).__name__`）。
- `distance`：仅当传了 `near_sim_id` 时为数字，否则 `null`。
- `super_affordances`：物件 `_super_affordances` 的 tuning 名（最多 40 个），可以直接拿去 `interact`。
- 只返回 `is_on_active_lot()` 为真的物件。

## POST /sim/{sim_id}/interact

向指定 Sim 推送（排队）一个交互。走队列。

```bash
# 用 tuning 名（推荐，GET /objects 的 super_affordances 里能直接看到）
curl -s -X POST http://127.0.0.1:8765/sim/1001/interact \
  -H "Content-Type: application/json" \
  -d '{"affordance":"fridge_CookAutonomously","target_id":"fridge","priority":"high","insert":"next"}'

# 用 tuning guid / 名字片段 / 别名（CLI 会先用 tuning_map.json 把 eat 解析成上面的名字）
curl -s -X POST http://127.0.0.1:8765/sim/1001/interact -d '{"affordance":"fridge"}'
```

请求体字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `affordance` / `tuning_id` / `name` / `action` | 四选一 | 交互名或 tuning guid（整数或数字字符串）；名字先精确匹配（区分大小写→不区分），再按「最短子串」模糊匹配 |
| `target_id` | 否 | 物件 id、Sim id（`sim_info.sim_id` 或实例 id）、Sim 姓名或物件名子串；`"self"`/`"me"`/省略 = 自动选：优先最近一个 `_super_affordances` 包含该交互的物件，否则用 Sim 自己（社交/自身交互） |
| `priority` | 否 | `low` / `high`（默认）/ `critical` |
| `insert` | 否 | `next`（默认，插在当前运行动作之后）/ `first`（队列最前）/ `last`（队尾） |

推送策略（多路回退，依次尝试，全部失败才报 422）：

1. `sim.push_super_affordance(affordance, target, context)`（参考 TS4-MCP 验证过的路径）；
2. `AffordanceObjectPair(affordance, target, affordance, None).test(ctx)` → `test_and_execute(ctx)`；
3. 枚举 `target.potential_interactions(ctx)`，找同一个 affordance 的 AOP 再 `test_and_execute(ctx)`。

`context` 是真实的 `InteractionContext(sim, SOURCE_SCRIPT_WITH_USER_INTENT, priority, insert_strategy=..., pick=PickInfo(...))`（客户端提供 `create_interaction_context` 时优先用它）。

成功 `data`：

```json
{
  "queued": true,
  "affordance": "fridge_CookAutonomously",
  "affordance_id": 10001,
  "match": "exact",
  "target_id": 201,
  "via": "push_super_affordance",
  "queue": [{"id": 123, "name": "fridge_CookAutonomously", "target": "object_Fridge", "target_id": 201, "is_running": true, "user_directed": true}]
}
```

- `match`：`guid` / `exact` / `exact_ci` / `fuzzy`。
- `via`：`push_super_affordance` / `aop.test_and_execute` / `mixer_aop`。
- 422 `interact_failed` 时 `details` 形如 `{"affordance": "...", "match": "exact", "reasons": ["push_super_affordance returned falsy", "aop test failed: ..."]}`。

## POST /sim/{sim_id}/cancel

清空动作队列，或只取消其中一个交互。走队列。

```bash
curl -s -X POST http://127.0.0.1:8765/sim/1001/cancel -d '{}'                       # 清空
curl -s -X POST http://127.0.0.1:8765/sim/1001/cancel -d '{"interaction_id": 123}'  # 只取消一个
```

- 请求体可为空 `{}`；`interaction_id` 可选（数字或字符串，对应队列里的 `id`）；`reason` 可选字符串（默认 `s4bridge cancel`）。
- 取消调用 `interaction.cancel(FinishingType.USER_CANCEL, reason)`。
- 成功 `data`：`{"cancelled": [<被取消的交互摘要>], "queue": [<取消后的队列>]}`。
- 指定了 `interaction_id` 但没有动作被成功取消 → 404 `interaction_not_found`。
- 注意：真实游戏里 `cancel()` 后动作可能要到下一帧才从队列消失，`queue` 里可能短暂残留。

## POST /cheat

执行任意作弊码或控制台命令（MCCC、WickedWhims 等 mod 命令同样走这里）。走队列，在主线程调用 `sims4.commands.execute()`。

```bash
curl -s -X POST http://127.0.0.1:8765/cheat \
  -H "Content-Type: application/json" \
  -d '{"command":"motherlode"}'
```

```json
{"ok": true, "data": {"command": "motherlode", "accepted": true, "output": "Motherlode! 50000 added to household funds."}, "error": null}
```

- 请求体：`{"command": "<非空字符串>"}`，否则 400。
- 非 `testingcheats` 开头的命令会自动先执行一次 `testingcheats true`（大多数作弊码不开测试作弊会被静默忽略）。
- `accepted`：`execute()` 的返回值（拿不到时为 `true`）。
- `output`：临时替换 `sims4.commands.output` / `cheat_output` 收集到的控制台文本，最多 4000 字符。
- 游戏内执行抛错 → 500 `cheat_failed`。

## POST /exec

在**游戏进程内**执行一段 Python 源码（游戏内嵌 Python 3.7，主线程执行），用来实时抓取任意信息/试新解析逻辑，**不用重启游戏**。走队列。

```bash
curl -s -X POST http://127.0.0.1:8765/exec \
  -H "Content-Type: application/json" \
  -d '{"code":"import services; print(services.active_sim_info())"}'
```

```json
{"ok": true, "data": {"ok": true, "result": null, "stdout": "...\n", "stderr": "", "error": null, "duration_ms": 1.2}, "error": null}
```

- 请求体：`{"code": "<非空字符串>", "reset": false, "timeout": 8}`（`code` 必填，空/非字符串 400；`reset=true` 清空命名空间；`timeout` 1–25 秒，默认 `S4BRIDGE_TIMEOUT`）。
- 先按表达式 `eval`（返回值的 `repr` 放到 `data.result`，返回 `None` 时不输出，像 REPL 一样）；不是表达式则按语句 `exec`。
- 命名空间**跨请求保留**（定义一次函数/变量后面可继续用），`reset=true` 或 `external/s4shell.py` 的 `:reset` 清空。
- 预置名字：`adapter`（`LiveGameAdapter` 实例）、`services`、`sims4`、`commands`（`sims4.commands`）、`shell`。
- `stdout` / `stderr` 在执行期间被重定向捕获（各截断到 20000 字符）；异常不抛出，写进 `data.error`（traceback 文本），`data.ok=false`，HTTP 仍是 200。
- **注意**：代码同步跑在游戏主线程上，执行期间模拟会停顿，且无法安全中断——只写短小的探测/取数代码，别写死循环或 `sleep`。
- 外部客户端：`python external/s4shell.py "1 + 2"`、`-f script.py`、`-`（stdin）、无参数进交互 REPL（支持 `def/if/for` 多行块、`:reset`、`:quit`）。

## POST /notify

在游戏右上角弹一条通知（可用来显示 AI 的内心独白/状态播报）。走队列，在主线程构造 `UiDialogNotification`。

```bash
curl -s -X POST http://127.0.0.1:8765/notify \
  -H "Content-Type: application/json" \
  -d '{"title":"小满","text":"我饿了，谁去开个火"}'
```

```json
{"ok": true, "data": {"shown": true, "title": "小满", "text": "我饿了，谁去开个火"}, "error": null}
```

- 请求体：`{"text": "<非空字符串>", "title": "<可选字符串，默认 S4 Bridge>"}`；类型不对 400。
- 弹窗失败 → 500 `notify_failed`。

---

## GET /dialogs

列出当前等待点击的模态弹窗（来电 / 邀请 / 剧情提示 / 选择器），以及桥接的自动应答策略。

- 弹窗文本是游戏本地化 protobuf 字符串，脚本层拿不到译文，统一返回 `{"hash": <int>, "tokens": [...]}`（token 里指向小人的会带上 `sim_id` 与 `name`）。
- `status`：`{hooked, unsupported, ring_hooked, settings, stats, events}`，`hooked=true` 表示 `UiDialogService` 钩子已装上。

```json
{
  "ok": true,
  "data": {
    "count": 1,
    "dialogs": [{
      "dialog_id": 7001,
      "type": "UiDialogPhoneCall",
      "phone_call": true,
      "title": {"hash": 1234567},
      "text": {"hash": 2345678, "tokens": [{"sim_id": 1002, "name": "陈阿野"}]},
      "owner_sim_id": 1002, "owner": "陈阿野",
      "responses": [
        {"response_id": 1, "text": {"hash": 3456789}, "ui_request": "DIALOG_RESPONSE_ACCEPT"},
        {"response_id": 2, "text": {"hash": 4567890}, "ui_request": "DIALOG_RESPONSE_DECLINE"}
      ],
      "is_picker": false,
      "text_input": false,
      "age_s": 1.4
    }],
    "status": {"hooked": true, "ring_hooked": true,
               "settings": {"auto": "all", "calls_as_popups": true, "delay": 0.8},
               "stats": {"shown": 3, "auto_answered": 2, "manual_answered": 0, "closed": 3, "errors": 0}}
  },
  "error": null
}
```

## POST /dialogs/{dialog_id}/respond

像玩家点按钮一样应答弹窗（`UiDialogService.dialog_respond(dialog_id, response_id, client)`）。

| 字段 | 必填 | 说明 |
|---|---|---|
| `response_id` | 否 | `"auto"`（默认：优先选拒绝/取消类按钮，其次唯一按钮，最后走游戏自带的「关闭对话框」）、`ok` / `cancel` / `close` / `accept` / `decline` 别名，或某个 `response_id` 数字 |
| `picked` | 否 | 选择器弹窗要选的行：`option_id` / `sim_id` / 名字的数组（先 `dialog_pick_result` 再确认） |
| `text` | 否 | 文本输入弹窗的回答 |

```bash
curl -s -X POST http://127.0.0.1:8765/dialogs/7001/respond -H "Content-Type: application/json" -d '{"response_id": "auto"}'
```

返回 `{dialog_id, type, response_id, ok, still_open, responses}`。

## POST /dialogs/settings

运行时改自动应答策略（等价于启动前的环境变量）：

| 字段 | 说明 |
|---|---|
| `auto` | `off`（只记录不应答）/ `calls`（只自动应答电话类弹窗）/ `all`（默认：所有非选择器弹窗都自动应答，挂机必备） |
| `calls_as_popups` | `true`（默认）：把响铃中的来电直接变成弹窗，这样应答后屏幕上的电话也会消失；`false` 则来电保持响铃 |
| `delay` | 弹窗出现后等待多少秒再自动应答（默认 0.8，0–10） |

---

## 行为约定

1. **只有 `/` 和 `/health` 不走队列**；其余接口一律进 `queue.Queue`，由主线程 `Bridge.tick()`（Alarm 驱动，默认 0.25s）消费，HTTP 线程最多等 `S4BRIDGE_TIMEOUT` 秒。
2. **超时不取消**：504 之后命令仍在队列中，主线程恢复后会继续执行。写操作超时请视为「结果未知」。
3. **鉴权**：若设了 `S4BRIDGE_TOKEN`，所有请求（含 `/health`）都要带 `Authorization: Bearer <token>`，否则 401 `unauthorized`。
4. **请求体**上限 1 MB，必须是 JSON 对象；超限返回 413（服务端会先把客户端正在发的数据读掉再回，避免连接被重置）。
5. 响应头 `Connection: close`，每个请求一条连接，避免长连接在游戏线程卡住时堆积。
6. `interact` 的默认目标：没传 `target_id` 时，优先选 `_super_affordances` 里包含该交互的最近物件；没有物件提供就用 Sim 自己。
7. 游戏内代码只做「推送/取消」，不直接改钱、改职业；这类操作只能通过 `/cheat`（`s4cli cheat` / MCP `run_cheat`）。
8. **弹窗自动应答**（默认开启，挂机必备）：`Bridge.tick()` 每 0.25s 检查 `services.ui_dialog_service()._active_dialogs`，对满足策略的弹窗（默认 `auto=all`，所有非选择器弹窗）在 `delay` 秒后调用 `dialog_respond` 关掉，避免模态弹窗把游戏暂停。策略可用 `S4BRIDGE_AUTO_DIALOGS=off|calls|all`、`S4BRIDGE_CALLS_AS_POPUPS=0|1`、`S4BRIDGE_DIALOG_DELAY` 或 `/dialogs/settings` 调整；`/health` 的 `dialogs` 字段能看到钩子是否装上、已自动应答多少次。
9. **AFK 一次性作弊**（默认开启）：地段就绪后 `Bridge.tick()` 在主线程自动执行 `ui.dialog.auto_respond`（游戏自带的全弹窗自动应答，连桥没接到的弹窗也自动点掉、不暂停）和 `Household.autopay_bills true`（自动缴账单）。可用 `S4BRIDGE_AFK_CHEATS='cmd1;cmd2'` 覆盖，`off` 关闭；执行结果写进桥日志（`afk cheat ... -> ...`）。
10. **`/exec` 游戏内 Python**：等价于在游戏里开了一个持久化 REPL，任何新增取数/调试逻辑都可以先通过它实时验证，确认后再固化进 `game_api.py` 并随下次构建生效；`/exec` 本身在桥已加载的情况下无需重启游戏。

## Mock 服务

`python mock/mock_server.py --port 8765` 提供**完全相同**的契约（`/`、`/health`、`/sims`、`/sim/{id}/state`、`/objects`、`/sim/{id}/interact`、`/sim/{id}/cancel`、`/cheat`、`/notify`、`/dialogs`、`/dialogs/{id}/respond`、`/dialogs/settings`），额外带两个不属于游戏契约的调试端点：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/mock/notifications` | 返回 `{count, notifications: [{title, text, ts}]}` |
| POST | `/mock/mode` | `{"ready": false}` 切换就绪状态，用于测试 503 分支 |

Mock 世界：3 个 Sim（1001 林小满、1002 陈阿野属家庭 `h-1`，1003 王阿姨是邻居）、6 件物件（fridge / toilet / shower / bed / computer / stove，各自带 `super_affordances`）、6 项需求按 `--decay` 系数随时间下降；`motherlode` +50000、`kaching` +1000、`testingcheats true` 有专门响应，其余命令回显 `Cheat executed: ...`。

Mock 的 `interact` 只接受物件 `super_affordances` 里的名字、`sim_affordances`（`nap/chat/talk/joke/hug/kiss/compliment`）或其子串（如 `eat`、`nap`）；队列语义：`insert=first` 插到队首但不抢占正在运行的动作，运行中的动作被取消后由队首接替运行。

Mock 预置了两个弹窗：7001（`UiDialogPhoneCall`，含 ACCEPT/DECLINE 两个按钮）和 7002（`UiDialogNotification`，单个 OK 按钮），`/dialogs/{id}/respond` 应答后该弹窗从列表消失；Mock 不会自己定时自动应答（自动应答逻辑在游戏内桥里）。`/exec` 只存在于游戏内桥（Mock 没有游戏内 Python 环境，不实现）。
