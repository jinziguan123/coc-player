# Agent Loop 玩家意图理解架构优化实施计划

- **日期**：2026-12-09
- **状态**：待实施（面向 Claude Code 分阶段落地）
- **基线前提**：本计划建立在当前工作区已完成的自定义随机骰（`roll_dice` / `[ROLL_DICE]`）能力与检定门槛校准之上；开始实施前请先确认工作区状态或将其先行提交。
- **相关设计**：
  - `docs/plans/2026-10-22-状态变更单一提议者与回合流水线-design.md`（核心取舍顺序：**叙事质量 > 可维护性 > 回合延迟**；KP 注意力留给叙事，确定性记账交由系统）
  - `CLAUDE.md`（无 emoji 图标、`TID251` 规则边界、前端用 `pnpm --filter web typecheck && pnpm --filter web build`、中文回复与 commit）

---

## 1. 背景与根因诊断

线上实录暴露出 AI KP 频繁误解玩家意图（例：手电照脚下被判侦查、看清晰脚印方向被判追踪、岔路口申请 `1d2` 选路并附条件行动被偷换成「幸运」检定且复读上一轮环境）。根因不是单条提示词漏写，而是当前回合 Agent Loop 的四处架构耦合：

1. **主从倒置（弱模型规划器反向绑死强模型主 KP）**
   - `server/app/ai/turn_planner.py` 运行在 `get_fast_llm()`（快/弱模型，常关思考），且 `_compact_events()` 仅截断最近 8 条事件。
   - 但其产出的 `TurnPlan` 对拥有完整上下文的强模型主 KP 拥有硬否决权：
     - `plan.player_check_request` 非空时，`server/app/services/turn_orchestrator.py`（约 L1242–L1273）直接劫持整轮走 `CHECK_REQUEST_PROMPT` + `requested_check` 强补挂，丢弃完整回合编排；
     - `plan.requires_check=True` 时，`turn_planner.build_turn_plan_message()` 强降温度至 `0.2` 并下达「最高优先级硬约束，不得改动、不得省略」；即使强模型看懂意图故意不发检定，`server/app/services/kp_tool_loop.py` 的 `_plan_check_call` 仍会强制补挂弱模型的错误检定。
2. **单体规划器严重过载**
   - 一次 `turn_planner` JSON 调用同时承担 4 类任务（20+ 字段）：语义意图理解、检定与战斗裁定、世界状态记账（线索/物品/flag/结局）、导演节奏调度（`direction`）。注意力被次要记账字段严重稀释，最关键的玩家意图仅剩一行扁平的 `player_intent: str`。
3. **四套意图解析并行打架**
   - 同一句玩家自由文本同时被四处独立解释：
     - `server/app/domain/movement_language.py`（中文词表 + 正则分句判 `act/discuss/conditional/approach`）
     - `server/app/services/turn_orchestrator.py`（`_looks_like_combat_declaration` 正则、`_mentioned_scene_id` 子串匹配 + `_location_intent_guard`、`player_check_request` 分流）
     - `server/app/ai/turn_planner.py`（`fast_llm` 单次 JSON）
     - `server/app/services/kp_tool_loop.py`（主模型读历史上下文调工具）
   - 复合句、条件句、口语修饰（如「看直觉了」「顺便」「如果……否则……」）极易在不同层产出相互冲突的硬约束。
4. **Agent Loop 缺少两个关键闭环**
   - **缺跨步条件意图状态（`pending_intent`）**：玩家声明的条件行动（「丢 1 走大路，否则走小路」「如果没搜出东西就推门」）未随 `pending_checks` 持久化，投骰续写时 KP 只能重新从历史文本里猜。
   - **缺真歧义澄清出口（`clarify_intent`）**：手册禁问元规则问题，但连带把「行动对象/范围存在真实歧义」的确认出口也堵死，KP 只能瞎猜。

---

## 2. 目标架构与核心原则

### 2.1 必须守住的不变量（Non-Negotiables）
- **保留单一效果通道与确定性安全网**：防剧透（`do_not_reveal` + `sanitize_player_check_text`）、物品权威库存、地图连通性与多人控制权、SAN 同源去重、大失败反噬、分头协调器（`COORDINATED_TOOLS`）、真人 KP 模式均不得退化。
- **不引入外部 Agent 框架**（不引入 LangGraph 等）。
- **守住 Prompt Cache 前缀稳定与 Token 护栏**：`KP_IDENTITY_SECTION + KP_MANUAL_SECTION` 静态段保持前置、总 token 远低于 `MAX_SYSTEM_TOKENS - 6000`（见 `tests/test_kp_rulebook.py`）；改完 `kp_system.py` 必须重生成 `server/tests/fixtures/kp_context_golden.json`。
- **所有工具新增必须同步双路径契约**：`tools.py` `REGISTRY`、`command_protocol.py`、`kp_tool_loop.py` 分发表（`execute._handled_tools`）、`evals/checks.py`、`tests/test_kp_tool_loop.py` 必须严格对齐。
- **零 emoji 图标**：前后端任何展示文案与 JSX 均不得使用 emoji 或符号字符作图标（矢量图标统一用 `react-icons/gi` 或 `lucide-react`）。

### 2.2 目标 Agent Loop 拓扑

```text
玩家输入（含本轮结构化行动/台词、以及 UI 技能页显式点击的 stashed_check）
  │
  ▼
[1] 叙事前轻规划（Intent & Gate Planner — 聚焦 6 个高信噪比字段）
    输入：明确分离的 current_turn + last_kp_narration + recent_events + 模组事实表
    输出：
      - intent: IntentFrame（结构化意图拆解：类型/核心目标/对象/条件分支/歧义度）
      - check: CheckProposal（新增 authority: "mandated" | "advisory"）
      - combat / false_claim / safety.do_not_reveal / rule_query
    （注：线索台账/物品增减/plot_hooks flag/结局/导演方向逐步解耦到后置记账）
  │
  ▼
[2] 主 KP Agent Loop（强模型 + 完整上下文 + 共享 Prompt Cache）
    - 仅 UI 技能页显式点击的 stashed_check 走 CHECK_REQUEST_PROMPT 捷径；
      所有聊天框自由文本一律进入主 KP Loop，绝不半路劫持！
    - check.authority == "mandated"（模组明文机制 / 隐藏线索门控 / 自定义随机骰）
      → 保持硬约束 + 降温 + 兜底补挂；
    - check.authority == "advisory"（快模型对常规行动的软建议）
      → 以「幕后建议（可覆写）」呈现，主 KP 可自主决定改技能、改 roll_dice 或免检直叙，
        kp_tool_loop 不再强行 _plan_check_call 覆盖主 KP！
    - 挂 dice_check / roll_dice 时可附带私有字段 condition_plan（存入 pending_checks），
      投骰落地进入 run_roll_generation 时自动注回续写上下文！
    - 遇行动目标/高危界限真歧义时，可调用 clarify_intent 挂轻量确认卡（不推时间、不触发敌攻）。
  │
  ▼
[3] 叙事后确定性守卫与结构化记账（Post-Turn Bookkeeper & Guards）
    - 基于「主 KP 实际写出的叙事 + 已执行工具」结算：
      线索台账、物品入库/消耗、剧情 flag、结局判定、漏发 SAN / 大失败反噬兜底、
      下一轮导演信号（direction）。
    - 记账对象从「猜测模糊输入」变成「整理已发生事实」，准确率显著提高。
```

---

## 3. 分阶段实施计划

按 **低风险高杠杆 → 闭环补齐 → 清理历史冲突层** 分为 4 个独立可验收的 Phase。每个 Phase 均可单独提交、独立跑通全量测试与离线 eval。

---

### Phase 1：意图控制权归位与 `TurnPlan` 软硬分级（最高优先级）

**目标**：彻底终结「弱模型判错一次 → 锁死强模型主 KP」和「自由文本被 `player_check_request` 半路劫持」两大顽疾。

#### 1.1 结构化意图帧 `IntentFrame` 与 `CheckPlan.authority`
- **改动文件**：`server/app/ai/turn_planner.py`
- **数据结构新增**（保持向后兼容，全部字段有默认值，旧 JSON / 测试构造不破）：
  ```python
  IntentMode = Literal[
      "action",           # 常规角色行动（观察、操作、移动、使用物品）
      "dialogue",         # 纯交谈/询问/表态
      "table_roll",       # 桌面机制申请：自定义随机骰（1d2/1d6/抛硬币）或明确点名的技能/属性检定
      "conditional_plan", # 带前置条件的行动计划（如「丢到1走大路，否则走小路」「如果没异常就开门」）
      "question",         # 玩家确认当前局势/环境细节（无新动作）
      "mixed",            # 复合回合（如边说话边行动）
  ]

  class IntentFrame(BaseModel):
      mode: IntentMode = "mixed"
      goal: str = ""                 # 剥离口语修饰（「看直觉」「顺便」）后的一句话真实目标
      target_refs: StrList = Field(default_factory=list)  # 指向的具体物件/人物/出口
      condition_plan: str = ""       # 若含条件分支，精确摘录「条件 -> 对应行动」；否则 ""
      is_ambiguous: bool = False     # 是否存在会导致不可逆误判的真歧义
      ambiguity_reason: str = ""     # 真歧义具体指什么（空则不歧义）
  ```
- 在 `TurnPlan` 新增 `intent: IntentFrame = Field(default_factory=IntentFrame)`（保留 `player_intent: str = ""` 兼容字段；在 `@model_validator(mode="after")` 里双向回填：`if not self.intent.goal and self.player_intent: self.intent.goal = self.player_intent`，反之亦然）。
- 在 `CheckPlan` 新增：
  ```python
  authority: Literal["mandated", "advisory"] = "advisory"
  condition_plan: str = ""  # 随检定/随机骰挂起、待点数落地后兑现的玩家条件方案
  ```
- **确定性 `authority` 校准器**（放在 `turn_planner.py` 的 `normalize_check_authority(plan, module, session)` 或 `TurnPlan` 校验后处理中）：
  - 以下 4 类才允许 `authority = "mandated"`：
    1. `plan.check.notation` 非空（玩家明确申请 `1d2` 等自定义随机骰）；
    2. 命中当前场景 `current_scene.events` 中的明文 `dice_check` 机制点；
    3. `plan.clue_policy.action_matches_clue` 为真且 `candidate_clue_ids` 非空（隐藏线索门控，防止 KP 跳检定剧透）；
    4. 玩家本轮明确点名申请了某个具体 CoC 技能/属性检定（且不属日常感官免检项）。
  - 其余由 `fast_llm` 自由发挥判出的普通检定一律降级为 `authority = "advisory"`。
  - **兼容护栏**：直接构造 `TurnPlan(requires_check=True, check=CheckPlan(skill="侦查"))` 的既有单测若期望兜底补掷，需仔细核对：建议在 `CheckPlan` 默认值上，若调用方未显式传 `authority` 而在 `run_turn_planner`（真实 LLM 解析路径）里按规则归类，或明确更新对应单测断言（见第 4 节迁移清单），避免静默破坏既有契约。

#### 1.2 给规划器补齐「清晰隔离的本轮输入 + 上一轮 KP 场景」
- **改动文件**：`server/app/ai/turn_planner.py`
- 在 `build_turn_plan_messages()` 的 `payload` 中新增两个顶层字段（保留 `recent_events` 不变）：
  - `current_turn`：仅包含**本轮**玩家与队友的 `action` / `dialogue` 事件原文列表（用 `turn_context._current_turn_events(events)` 提取，避免与上轮事件混在一起）。
  - `last_kp_narration`：最近一条 `event_type == "narration"` 的完整原文（不截断在 8 条以外），确保规划器看清 KP 刚刚抛出的岔路、选项或提问。
- 提示词要求规划器**先填 `intent` 再做其余裁定**（JSON 键顺序把 `intent` 放在最前面），强制先剥离口语修饰词再判断是否需要检定或移动。

#### 1.3 `build_turn_plan_message` 与 `kp_tool_loop` 按 `authority` 分流
- **改动文件**：`server/app/ai/turn_planner.py`、`server/app/services/kp_tool_loop.py`、`server/app/ai/agents/kp_agent.py`
- `build_turn_plan_message(plan)`：
  - 当 `plan.requires_check` 且 `plan.check.authority == "mandated"`：保持现有 `REQUIRES_CHECK_MARKER` 硬约束（不提前泄结果、以指定指令收尾）。
  - 当 `plan.requires_check` 且 `plan.check.authority == "advisory"`：改用软建议段 `【检定参考建议（可由你按上下文覆写）】`：
    - 不包含 `REQUIRES_CHECK_MARKER`（从而 `KPAgent` 不强降温度、不强行补写指令）；
    - 明示主 KP：「规划器初步建议一次 `skill=...` 检定；但你掌握完整对话历史，若判断玩家的真实意图属于日常感官/常识可直接叙述、或更适合换成另一技能 / `roll_dice`，**以你的判断为准**，无需硬凑这次检定」。
- `kp_tool_loop._kp_agent_loop_body`：
  - `hard_requires_check = bool(plan is not None and plan.requires_check and plan.check.authority == "mandated")`
  - 仅在 `hard_requires_check` 时将温度降至 `_CHECK_TURN_TEMPERATURE`（0.2），并在模型未调检定工具时触发 `_plan_check_call(plan)` 兜底；`advisory` 轮次完全尊重主 KP 的自主决策。

#### 1.4 取消自由文本的 `player_check_request` 劫持（仅保留 UI 技能卡 `stashed_check`）
- **改动文件**：`server/app/services/turn_orchestrator.py`、`server/app/ai/turn_planner.py`
- 现状：`turn_orchestrator.py` L1242 用 `stashed_check or plan.player_check_request` 走 `CHECK_REQUEST_PROMPT`，导致聊天框里带复合意图的自由文本被切进剥离了 `plan` 的简版通道（也是 `2026-10-22` 设计稿记录的缺陷 #3）。
- 改造：
  - 仅当 `stashed_check` 非空（玩家在角色卡技能面板显式点击「申请检定」并暂存）时走 `CHECK_REQUEST_PROMPT` 捷径；
  - 聊天框自由文本（即使包含「我用侦查看看书桌暗格」「申请过一个心理学」）统一进入 `_run_generation(plan=generation_plan)` 主 Agent Loop；
  - 若 `plan.player_check_request` 非空（例如玩家在聊天框明确点名「我用侦查看看暗格」），在主循环前将其归一进 `plan.check`（`skill=plan.player_check_request`, `requires_check=True`, `authority="mandated"`，同时仍允许 KP 在确属日常感官无意义时免检说明），**不再丢弃整份 `plan` 与复合行动**！
  - 注：需同步检查并更新 `tests/test_chat_service.py::test_generation_check_intent_detection_forwards_player_text` 等绑定旧分流的单测。

---

### Phase 2：跨步条件意图闭环（`pending_intent`）与前后置规划解耦

**目标**：让「条件分支」跨投骰不丢意图，并把与意图理解无关的记账字段移出叙事前规划器，把事前规划器减重 50%+。

#### 2.1 `pending_intent` / `condition_plan` 跨投骰持久化与回灌
- **改动文件**：
  - `server/app/ai/tools.py`（`dice_check` 与 `roll_dice` 增加可选参数 `condition_plan: string`：「玩家本轮事先声明的条件分支，如『丢到1往大路走，否则往小路走』『没发现异常就直接推门』；仅内部续写使用，不展示在投骰卡上」）
  - `server/app/services/turn_effects.py`：
    - `_PRIVATE_PENDING_KEYS` 新增 `"condition_plan"`（**绝不进公开事件或前端 SSE**，防止剧透或 UI 污染）；
    - `_exec_dice_check` 与 `_exec_roll_dice` 写入 `pending["condition_plan"]`（优先取工具参数 `kv.get("condition_plan")`，缺省可从当前轮 `plan.intent.condition_plan` 透传）；
  - `server/app/services/turn_orchestrator.py` & `server/app/ai/prompts/kp_system.py`：
    - 在 `_settle_rolled_check`（技能检定投骰后）与 `_run_roll_generation` 的 `generic_roll` 分支（自定义骰投骰后），若 `check.get("condition_plan")` 非空，在续写 prompt 中注入独立区块：
      ```text
      【玩家本轮预先声明的条件方案】
      {condition_plan}
      骰子结果既已落定，请直接按对应的条件分支推进（含调用 scene_change 等必要工具），不要反问玩家重复确认。
      ```
    - 在技能检定投骰落地时，若 `check.get("condition_plan")` 非空，也同步调用 `movement.release_conditional_moves(db, game_session, char_id)`，避免「如果侦查没发现陷阱我就走进拱门」投完侦查后仍被 `conditional` 锁住 `scene_change`。

#### 2.2 拆分「事前意图与风控规划」vs「事后结构化记账」
- **改动文件**：`server/app/ai/turn_planner.py`、`server/app/services/turn_orchestrator.py`、`server/app/services/planned_effects.py`、`server/app/services/turn_pipeline.py`
- **拆分方案**（采用渐进式开关/函数拆分，不一次性推翻 `TurnPlan` 模型）：
  1. **事前 `build_pre_turn_plan_messages`（意图与门控专用，聚焦 7 项）**：
     - 保留：`turn_kind`、`intent`（`IntentFrame`）、`requires_check` / `auto_outcome` / `check`（含 `authority`）、`clue_policy`（仅用于判断隐藏线索门控与 `do_not_reveal`）、`scene_policy.moves`、`combat`、`false_claim`、`safety`、`rule_query`。
     - **从事前 prompt 移出**（由后置记账负责）：`items_gained` / `items_lost`、`scene_policy.set_flags` / `clear_flags`、`ending`、`mishap`、`combat_damage`、`direction`（以及 `director_signals` 的重计算）。
     - **直接收益**：事前 planner prompt 体积减少约 45%–55%，`fast_llm` 专注读懂本轮玩家意图、检定与风控，截断/包壳故障率与误判率大幅下降。
  2. **事后 `run_post_turn_bookkeeper`（叙事完成后，基于「玩家输入 + 本轮已发生工具事件 + 本轮实际旁白」运行）**：
     - 输入不再是猜测，而是**已播出的事实**（`turn_events` + 本轮新增 `narration`/`dialogue`/`dice`）；
     - 产出并落实：
       - `clue_ledger` 精确升级（不再出现「规划器提前记了线索、但 KP 根本没写出来」的脱节！）；
       - `items_gained` / `items_lost`（若本轮挂了待投检定，仍按现有 `check_gating` 暂存）；
       - `plot_hooks` 的 `set_flags` / `clear_flags`（经 `plot_progress.sanitize_plan_flags` 白名单校验）；
       - `ending` 终局判定；
       - `sanity` / `mishap` / `combat_damage` 漏判兜底（与既有 `_run_post_effects` 复用同一条 `TurnSpec` 流水线）；
       - 下一轮的 `direction` 节奏建议存入 `world_state.next_direction`，由下一轮直接消费（顺便把 `director_signals` 挪出首字关键路径）。
     - **关键注意点**（呼应 `2026-10-22` 设计稿约束一）：
       - 需要「在叙事前就让 KP 知道」的硬事实（`false_claim`、`combat.should_start`、`do_not_reveal`、`current_scene.events` 机制点）**留在事前**，绝不后移；
       - 真正属于「演完之后登记台账」的（线索已揭示、物品增减、剧情 flag、结局、下一轮导演节奏）**移到事后**。
       - 事后记账在 `done` 之前只执行会影响当前屏幕状态卡的项（物品/SAN/反噬/结局），纯台账与下轮节奏可纳入 `housekeeping` 或轻同步提交，避免与后台 `world_state` 写回冲突。

---

### Phase 3：真歧义澄清闭环（`clarify_intent` 工具 + 前端确认卡）

**目标**：当玩家输入本身存在真歧义时，给主 KP 一个结构化、低打扰的澄清工具，而不是硬猜导致演偏。

#### 3.1 后端协议与工具
- **改动文件**：
  - `server/app/services/command_protocol.py`：新增 `CLARIFY_INTENT_RE` 与 `"CLARIFY_INTENT:"`（支持文本降级）。
  - `server/app/ai/tools.py`：新增 `ToolSpec(name="clarify_intent", tag="CLARIFY_INTENT", kind="clarify", ...)`：
    - 参数：
      - `question`（必填，string）：一句简短、贴合桌面口吻的确认问题（如「眼前有两条通道，你是想先推开左侧铁门，还是顺着楼梯往下？」）。
      - `options`（选填，array[string]，最多 4 项）：可供玩家一键点选的清晰选项（如 `["推开左侧铁门", "顺着楼梯往下", "先留在原地观察"]`）。
      - `scope`（选填，string）：`target`（对象/出口不明）| `commitment`（不确定是试探/口语还是立刻执行高危行动）| `custom_rule`（玩家自定义桌规/条件不完整）。
    - 描述里的**红线约束**：
      - **严禁**用于询问元规则问题（「要不要掷骰」「要我直接说还是检定」——规则裁定由 KP 自己决定）；
      - **严禁**滥用：95% 以上的回合意图明确，直接推进；仅当误判会导致明显背离玩家本意或不可逆高危后果时才调用；
      - 调用后立即 `suspend=True` 收束本轮，不写推进剧情的长旁白。
  - `server/app/services/kp_tool_loop.py` & `server/app/services/turn_effects.py`：
    - `_exec_clarify_intent` 落一条 `system` 事件（metadata 含 `{"clarify_intent": True, "question": ..., "options": [...], "actor_id": ...}`），广播 `clarify_intent` chunk，返回 `ToolOutcome(..., suspend=True)`；
    - 同样开启 `hold_for_check` 语义：若 KP 在调用 `clarify_intent` 前写了过长推进旁白，丢弃多余旁白，只保留确认卡。
  - `server/app/services/turn_orchestrator.py` & `server/app/services/turn_pipeline.py`：
    - 本轮因 `clarify_intent` 挂起时，跳过所有后置状态副作用（不切场景、不触发敌攻、不扣 SAN、不推进疯狂计时、不跑 AI 队友回合），保证「澄清不耗回合」。

#### 3.2 前端轻量确认卡
- **改动文件**：
  - 新增 `apps/web/src/components/game/ClarifyIntentCard.tsx`（复用 `CheckRequestCard.tsx` 的视觉层次与 CSS 变量，图标使用 `react-icons/gi` 如 `GiCompass` 或 `lucide-react` `HelpCircle`，**严禁 emoji**）。
  - 接入 `apps/web/src/stores/sessionStore.ts`、`apps/web/src/features/game-session/` 及 `apps/web/src/pages/GameSessionPage.tsx`：
    - 收到 `clarify_intent` chunk 或历史 `metadata.clarify_intent` 事件时渲染确认卡；
    - 玩家点击某个选项按钮：直接将该选项作为本回合玩家行动发送（或填进输入框一键发送），同时卡片置灰标记「已回复」；玩家也可以不点按钮，直接在输入框里打字补充。
  - 若新增 API 字段或 SSE chunk 元数据，同步更新前端类型定义（如需改 OpenAPI schema 则跑 `pnpm api:spec && pnpm api:types`）。

---

### Phase 4：收缩确定性语言正则越权边界（消除四套解析器冲突）

**目标**：把中文自然语言语义理解统一收口到 LLM（`IntentFrame` + 主 KP 工具调用），让确定性代码回归它最擅长的**物理与权限不变量守卫**。

#### 4.1 移动与位置守卫收权
- **改动文件**：`server/app/services/movement.py`、`server/app/domain/movement_language.py`、`server/app/services/turn_orchestrator.py`
- 具体改造：
  1. `tools.py` 的 `scene_change` 增加可选参数 `evidence: string`（引用玩家本轮表态要移动的原话/已兑现的条件分支）。
  2. `movement.tool_guard` 与 `adjudicate_plan` 收窄拒绝口径：
     - **保留确定性硬拒绝**：目标场景不存在、与出发场景不连通、路径已被 `BLOCK_PATH` 封锁、试图移动未表态的其他真人玩家、存在尚未结算的门控通行检定（`PENDING`）。
     - **降级/移除易误伤的纯词表拦截**：不再仅靠 `movement_language.py` 命中某单个词（如「吧」「看看」「可能」「之后」）就在 `tool_guard` 里把主 KP 显式调用的 `scene_change` 锁死；改为在 `move_note` 里向主 KP 提示「检测到疑似商量/条件语气，请确认玩家已真正行动再调用 `scene_change`」，最终语义由强模型主 KP 裁决。
  3. `_location_intent_guard`（`turn_orchestrator.py` L1342）：
     - 当 `plan.intent.mode in ("action", "conditional_plan")` 且主 KP 拥有完整 `scene_neighbors` 时，不再因为玩家文本中碰巧出现某个已知场景词就一律清空 `scene_change` 并注入最高优先级禁令；只对 `plan.intent.mode in ("dialogue", "question")` 或明确 `stance == "discuss"` 的场景提及生效，减少误拦。
  4. `_looks_like_combat_declaration`（`turn_orchestrator.py` L1057）：随 Phase 1 取消自由文本 `player_check_request` 劫持后自然退场（不再需要用正则抢救被误劫持的战斗宣言）。

---

## 4. 兼容性、测试与评测迁移清单

### 4.1 需要同步更新的既有测试与快照
1. **工具注册表完备性**：
   - `server/tests/test_kp_tool_loop.py::test_registry_covers_all_regex_commands`（Phase 3 新增 `CLARIFY_INTENT` 时同步更新集合与 `required` 断言）。
   - `server/tests/test_kp_dual_path_equivalence.py`（若新增状态变更或文本指令，补等价性用例）。
2. **黄金上下文快照**：
   - 任何修改 `server/app/ai/prompts/kp_system.py` 后，必须运行：
     `cd server && .venv/bin/python -m tests.regen_kp_context_golden`
   - 核验 `server/tests/test_kp_rulebook.py` 静态手册 token 上限（必须保留 ≥ 6000 token 下游余量）与 `server/tests/test_rule_lookup.py` 必含子串（`"裁定时优先遵此执行"` 等）。
3. **自由文本检定分流旧测试**（Phase 1.4）：
   - 检查 `server/tests/test_chat_service.py`（约 L907、L2042）和 `server/tests/test_check_request_turn.py`：保留 UI 技能页 `stashed_check` 走 `CHECK_REQUEST_PROMPT` 的回归测试；将自由文本检定申请测试迁移为验证「经主 KP Loop 保留完整 `plan`、不丢弃复合行动」。

### 4.2 每个 Phase 必补的新增测试
- **Phase 1**：
  - `server/tests/test_intent_control_plane.py`：
    1. `fast_llm` 给出 `authority="advisory"` 的多余侦查检定 → 主 KP 选择直接叙述且不调 `dice_check` → `_plan_check_call` **不会**强行补挂检定；
    2. 命中场景明文机制或隐藏线索门控（`authority="mandated"`）→ 主 KP 漏发检定时仍确定性降温并补挂；
    3. 玩家聊天框输入复合句（「我用侦查看抽屉，顺便问管家钥匙在哪」）→ 不被 `CHECK_REQUEST_PROMPT` 劫持，完整 `plan` 与对话均保留；
    4. `current_turn` 与 `last_kp_narration` 正确隔离进 planner payload。
- **Phase 2**：
  - `server/tests/test_pending_intent_and_bookkeeper.py`：
    1. `dice_check` / `roll_dice` 传入 `condition_plan` → 公开事件与前端 SSE **不含** `condition_plan`（防剧透），投骰续写 prompt **包含**该条件方案；
    2. 技能检定带条件移动（「如果侦查没发现陷阱我就走进拱门」）→ 检定结算后 `conditional` 移动锁释放，KP 可顺利 `scene_change`；
    3. 事后记账器基于 KP 实际旁白更新线索台账与物品，KP 没写到的线索绝不提前标 `known`。
- **Phase 3**：
  - `server/tests/test_clarify_intent.py`：
    1. `clarify_intent` 挂起本轮并跳过敌攻/SAN/队友/疯狂计时；
    2. 文本降级 `[CLARIFY_INTENT: ...]` 与原生工具调用等价；
  - 前端 `apps/web/src/components/game/ClarifyIntentCard.test.tsx`：选项渲染、点击提交、回复后置灰、无 emoji 字符。
- **Phase 4**：
  - `server/tests/test_movement_invariants.py`：复合句（含「先看看门外有没有人，没有我就走进去」「我们回头可能去地下室，但我现在先下楼梯」）不再被纯词表误锁，同时连通性/封路/沉默真人玩家保护 100% 生效。

### 4.3 新增离线评测夹具（`server/evals/fixtures/`）
建议在 `server/evals/fixtures/` 新增 4 条合成用例并跑通 `python -m evals.run --smoke`（以及接入真实模型跑 `evals.run --tag intent` 量化提升）：
1. `synthetic_intent_casual_intuition_no_luck.json`：玩家只说「算了凭直觉往左边走吧」（无随机骰请求）→ 直接按行动走左边，不发 `幸运` 检定。
2. `synthetic_intent_compound_action_and_check.json`：玩家说「我举起手电照着书桌，顺便申请过一个侦查摸摸抽屉底板」→ 识别复合意图，保留完整上下文，合理挂侦查而不丢失对话/环境。
3. `synthetic_intent_conditional_check_followup.json`：玩家说「我先听听门后有没有动静，如果没动静我就直接推门进去」→ 挂聆听且保存 `condition_plan`，续写直接兑现。
4. `synthetic_intent_true_ambiguity_clarify.json`：现场有两扇外观不同的门且均未探索，玩家只说「我直接推门进去」→ 允许触发 `clarify_intent` 简短确认而非替玩家乱选一扇。

---

## 5. 验证与验收标准

每个 Phase 完成后均须执行：

```bash
# 后端全量测试 + 静态边界检查（含 TID251）+ 评测冒烟
cd server
.venv/bin/pytest -q
.venv/bin/ruff check .
.venv/bin/python -m evals.run --smoke
```

若涉及前端改动（Phase 3）：

```bash
# 前端单测 + 类型检查 + 生产构建（禁止单独用 tsc --noEmit）
pnpm --filter web exec vitest run
pnpm --filter web typecheck
pnpm --filter web build
```

**端到端人工验收场景（真实 LLM 对局）**：
1. 「借手电照脚下 / 看清晰脚印方向」→ 免检直接叙述，不发多余侦查/追踪；
2. 「这个时候就看直觉了，我申请过一个 1d2 的骰子，丢到 1 走大路，否则走小路」→ 直接挂 `1d2` 卡片且不复读岔路，点击投骰出 1 后直接走大路并切场景；
3. 「我先看看门后有没有异响，没动静就直接进去」→ 先挂聆听并记录 `condition_plan`，成功且无异响时续写直接进屋；
4. 「如果门里只有两扇未标注的铁门和木门，玩家只打『我开门』」→ 弹出轻量澄清卡，点击选项后顺畅推进，且澄清过程未误触发怪物攻击或消耗回合。
