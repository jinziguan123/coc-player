"""KP 工具注册表：方括号指令体系的标准工具调用（function calling）形态。

这是 **agent loop 路径**（kp_tool_loop._run_kp_agent_loop）的单一事实来源：
每条注册项 = 一条现有方括号指令的 {工具名, OpenAI function schema, loop 行为}。
schema 的中文 description 从 prompts/kp_system.py 的指令说明提炼、保留其行为约束语义；
必填参数与旧正则路径解析的必填一致（如 dice_check 必填 skill、npc_act 必填 npc_id+trigger）。

设计取舍（相对设计稿方案二的「双轨渲染」）：**不重写手写 KP prompt 的指令说明段**——
那会伤筋动骨且需全量评估回归。旧正则路径与其手写 prompt 原样保留为降级开关；
注册表只服务 loop 路径。未来删除旧路径时，指令说明段一并改由本注册表渲染。

**不收编 SAY 与 GROUP**：SAY 是叙事文本内的台词标注、GROUP 是后端确定性归组标记，
均非「动作」，保留文本形式（loop 路径的文本流照旧由台词过滤器处理它们）。

loop 行为（kind 字段）：
- "check"  ：执行掷骰，结果 + 简短续写指引作为 tool result 回注，继续生成
  （天然取代 KP_DICE_CONTINUATION_PROMPT 的「续写」模式）；真人明骰挂「待玩家投骰」
  时中止本轮生成（suspend）。
- "lookup" ：RAG 检索，top-k 段落 + 续写指引回注（取代两套 CONTINUATION prompt）；
  rule_lookup 与 module_lookup 合计受每轮配额限制，超限由执行器返回拒绝文本。
- "npc"    ：触发 NPCAgent 生成台词、落库并广播，台词回注（KP 续写时不再复述）。
- "state"  ：fire-and-continue 的状态变更，执行后返回 "ok"。
- "clarify"：真歧义澄清——挂一张确认卡并立即收束本轮（suspend），本轮后置副作用全部跳过。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass
class ToolOutcome:
    """一次工具执行的产物：回注给模型的结果文本 + 需广播的 SSE chunk + 是否中止本轮。"""

    result_text: str
    chunks: list[str] = field(default_factory=list)
    suspend: bool = False  # True＝本轮生成就此收束（如已挂「待玩家投骰」）


@dataclass(frozen=True)
class ToolSpec:
    """一条指令的注册项：工具名 / 对应方括号指令名 / OpenAI schema / loop 行为类别。"""

    name: str        # 工具名（snake_case，即 OpenAI function name）
    tag: str         # 对应的方括号指令名（文本降级形态，如 DICE_CHECK）
    description: str
    parameters: dict  # JSON Schema（OpenAI function.parameters）
    kind: str        # "check" | "lookup" | "npc" | "state" | "clarify"（loop 行为，见模块 docstring）


def _params(properties: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": properties, "required": required}


REGISTRY: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="dice_check",
        tag="DICE_CHECK",
        description=(
            "发起一次**普通技能/属性**检定。只在存在真实阻力、结果不确定、且失败有合理后果时使用；"
            "普通人凭正常感官、基本常识或手头工具就能直接看清/办到的事（如手电照脚下地面、看清晰脚印的鞋尖来去方向、"
            "读眼前单页文字、听明显声响）直接叙述，不要调用本工具。只有在搜寻隐藏/伪装/细微易漏的线索，"
            "或面对需要专业技能/体能克服的阻力时，才先发起对应检定；调用前只描写角色「正在尝试」的过程动作，"
            "绝不预测、暗示或写出检定结果（不写「找到/发现/听到了什么」），结果回注后再按达成等级分层给信息。"
            "\n\n**下列情形有专用工具，一律不要用本工具凑**（专用工具会连带处理损失、"
            "胜负判定、状态机切换等本工具做不到的结算）："
            "\n- 理智 / SAN → san_check（本工具无法扣 SAN、不会判疯狂）"
            "\n- 玩家申请自定义/随机决定骰（1d2、1d3、1d6、抛硬币选路/抽签等）或纯随机骰池 → roll_dice"
            "（绝不要拿 dice_check(skill=\"幸运\") 或其他技能检定偷换）"
            "\n- 双方比拼胜负（潜行 vs 侦查、话术 vs 意志、擒抱等）→ opposed_check"
            "\n- 进入你死我活的交战 → start_combat；有人逃跑/被追 → start_chase"
            "\n- 变更所在场景 → scene_change；查规则细则 → rule_lookup；查模组原文 → module_lookup"
        ),
        parameters=_params({
            "skill": {
                "type": "string",
                "description": (
                    "技能名（如 侦查/聆听/图书馆使用/母语），也可为九维属性中文名"
                    "（力量/体质/体型/敏捷/外貌/智力/意志/教育/幸运；灵感=智力、知识=教育），"
                    "系统自动按属性值判定。"
                    "**不要填「理智」/「SAN」**——理智检定请改用 san_check 工具。"
                ),
            },
            "difficulty": {
                "type": "string",
                "enum": ["normal", "hard", "extreme"],
                "description": "难度，默认 normal；条件明显不利用 hard，近乎极限用 extreme",
            },
            "char": {
                "type": "string",
                "description": (
                    "对谁投：缺省=主角；也可填队友名（队友行动需检定）或 NPC 名（用其数值卡）。"
                    "公共/被动感知（一声响、可触发灵感的线索——在场人人都可能注意到）填「在场」，"
                    "则在场每个玩家角色各自检定。"
                ),
            },
            "chars": {
                "type": "string",
                "description": "群检名单（多人用 / 分隔），或「在场」＝在场全体；用于公共/被动感知",
            },
            "visibility": {
                "type": "string",
                "enum": ["open", "blind"],
                "description": (
                    "默认 open 明骰（知识/语言/调查类都明骰）。仅两类用 blind："
                    "① 暗投＝角色无法自我判断对错的检定（心理学/潜意识/克苏鲁神话及暗中侦查聆听）；"
                    "② 暗骰＝NPC 背着玩家的检定（潜行/说谎，char=NPC 名）。"
                    "blind 的结果只回注给你，绝不可把成败直接告诉玩家。"
                ),
            },
            "source": {
                "type": "string",
                "description": "检定针对的具体对象/目标（如「书桌暗格」「管家的说辞」），便于结果归属",
            },
            "reason": {
                "type": "string",
                "description": (
                    "**必填**：一句话告诉玩家为什么要投这个骰（如「屋里那阵抓挠声太轻，"
                    "得静下心才分辨得出方向」「你想从他躲闪的语气里判断真伪」）。"
                    "系统会把它写在投骰按钮旁边——玩家只看到「请投个骰」而不知为何，"
                    "就成了纯粹的机器指令。"
                    "**只用玩家此刻已经知道的感官现象或自身行动表述**：绝不能写出未揭示的 NPC/怪物名、"
                    "作者视角的剧情事件标题（如「伏行之影」）、尚未发现的暗格/尸体/线索名"
                    "或检定成功后才该揭晓的内容（那等于用检定提示提前剧透）。"
                ),
            },
            "target": {
                "type": "string",
                "description": (
                    "仅治疗类检定（急救/医学）填：被治疗者（主角或队友名）。检定成功后由系统"
                    "确定性回血（急救回 1 点、濒死则稳住；医学回 1D3），你无需再发 HP_CHANGE。"
                ),
            },
            "bonus": {
                "type": "integer",
                "description": (
                    "奖励骰数量（缺省 0）。情境明显有利（充足时间/合适工具/队友协助等）时填 1，"
                    "系统多掷一个十位取更优。极有利可 2，但慎用。"
                ),
            },
            "penalty": {
                "type": "integer",
                "description": (
                    "惩罚骰数量（缺省 0）。情境明显不利（黑暗/受伤/干扰/时间紧迫等）时填 1，"
                    "系统多掷一个十位取更差。奖励骰与惩罚骰互相抵消。同一个不利因素只选 difficulty 或 penalty 其一；"
                    "临时疯狂的惩罚骰系统会自动加，不要再给。difficulty 已升档又给 penalty 时，"
                    "不写 modifier_reason 说明另一件事，系统会丢掉惩罚骰。"
                ),
            },
            "modifier_reason": {
                "type": "string",
                "description": (
                    "**填了 bonus 或 penalty 就必须填**：一句话说明凭什么加这个奖励/惩罚骰"
                    "（如「手电筒照明充足」「肩上的伤在流血」「桌子挡住了大半视野」）。"
                    "系统会把它连同骰子一起摆给玩家看——奖惩骰改的是成败概率，"
                    "玩家有权知道凭什么。只写理由本身，不要写「奖励骰」「+1」这些字样，"
                    "且同样只用玩家此刻已知信息、绝不剧透未揭示实体或秘密。"
                ),
            },
            "condition_plan": {
                "type": "string",
                "description": (
                    "可选：玩家本轮事先声明的条件分支（如「丢到1往大路走，否则往小路走」"
                    "「没发现异常就直接推门」）。系统随待投卡私存，点数落地后回灌给你按分支续写；"
                    "**仅内部续写使用，不展示在投骰卡上**。没有条件分支就不填。"
                ),
            },
        }, ["skill", "reason"]),
        kind="check",
    ),
    ToolSpec(
        name="roll_dice",
        tag="ROLL_DICE",
        description=(
            "发起一次**自定义/随机决定骰**（如 1d2、1d3、1d6、2d6+1、抛硬币、抽签决定选哪条路或随机数量）。"
            "这是纯随机点数，**没有**技能值与成功/失败等级——当玩家明确申请投一颗自定义骰（例如「申请过一个 1d2，丢到 1 走大路否则走小路」）"
            "或需要纯随机决定时，**必须调用本工具**，绝不要偷换成 dice_check(skill=\"幸运\") 或其他技能检定。"
            "为玩家挂出随机决定骰时直接调用本工具即可，**不要复读上一轮已经描写过的环境**（可不写旁白，或最多一句简短过渡），"
            "也绝不要在点数落地前替玩家执行分支或预测结果。"
        ),
        parameters=_params({
            "notation": {
                "type": "string",
                "description": "标准骰式，如 1d2、1d3、1d6、2d6+1（数量 1–20，面数 2–1000）",
            },
            "reason": {
                "type": "string",
                "description": (
                    "**必填**：一句话写明这次掷骰的用途或点数对应方案（如「1 往大路走，2 往小路走」）。"
                    "只用玩家此刻已知的信息，绝不剧透未揭示的 NPC/怪物名、剧情事件标题或未发现线索。"
                ),
            },
            "char": {
                "type": "string",
                "description": "由谁掷：缺省=主角（真人玩家会亲自点击投骰）；也可填队友名或「KP」（由守秘人立即掷出）",
            },
            "visibility": {
                "type": "string",
                "enum": ["open", "blind"],
                "description": "默认 open 明骰；仅守秘人暗中随机裁定且不公开点数时用 blind",
            },
            "condition_plan": {
                "type": "string",
                "description": (
                    "可选：玩家本轮事先声明的条件分支（如「丢到1往大路走，否则往小路走」"
                    "「没发现异常就直接推门」）。系统随待投卡私存，点数落地后回灌给你按分支续写；"
                    "**仅内部续写使用，不展示在投骰卡上**。没有条件分支就不填。"
                ),
            },
        }, ["notation", "reason"]),
        kind="check",
    ),
    ToolSpec(
        name="opposed_check",
        tag="OPPOSED_CHECK",
        description=(
            "对抗检定：双方各掷一次、比成功等级，同级比技能值高者胜（擒抱、追逐、潜行 vs 侦查、"
            "话术 vs 意志等双方比拼时用）。结果回注后你再据胜负续写，绝不提前写出结果。"
        ),
        parameters=_params({
            "a": {"type": "string", "description": "甲方角色名（主角/队友/NPC）"},
            "b": {"type": "string", "description": "乙方角色名（主角/队友/NPC）"},
            "skill": {"type": "string", "description": "双方共用的技能名（双方技能不同则改用 a_skill/b_skill）"},
            "a_skill": {"type": "string", "description": "甲方技能名（与 skill 二选一）"},
            "b_skill": {"type": "string", "description": "乙方技能名（缺省取 a_skill/skill）"},
        }, ["skill"]),
        kind="check",
    ),
    ToolSpec(
        name="san_check",
        tag="SAN_CHECK",
        description=(
            "理智检定（SAN）：目睹恐怖之物时对目睹者各自结算（无主角特权）。强度参考：尸体 0/1d3，"
            "血腥惨状 1/1d6，遇怪物 1/1d6，强大神话生物 1d6/1d20。真人玩家亲自投骰，"
            "AI 角色由系统自动掷；结果出来前勿预测损失。"
            "务必带 source（恐怖源标识）：系统据此保证同一角色对同一恐怖只检定一次。"
        ),
        parameters=_params({
            "success_loss": {"type": "string", "description": "成功时的 SAN 损失（骰式或数字，如 0、1d3）"},
            "failure_loss": {"type": "string", "description": "失败时的 SAN 损失（骰式或数字，如 1d6），缺省 1d6"},
            "chars": {
                "type": "string",
                "description": (
                    "**必填：真正看见了这东西的人**（多人用 / 分隔）。"
                    "**在场不等于目睹**——同一间屋里，甲掀开床单看见尸体、乙背对着在翻抽屉，"
                    "就只写甲；等乙也凑过来看（他自己做出这个动作）时你再对乙发一次。"
                    "只有这东西**所有人都躲不开**（怪物破门而入、天光下的尸堆）才写「在场」＝在场全体。"
                    "队伍分头时，另一处场景的人绝不写进来。"
                ),
            },
            "source": {"type": "string", "description": "恐怖源标识（如「墓室腐尸」），用于同源去重"},
            "reason": {
                "type": "string",
                "description": (
                    "**必填**：一句话告诉玩家因何而检（如「床底那截露出来的手指」）。"
                    "系统会把它写在投骰按钮旁边；只写玩家此刻亲眼所见的表象，绝不写出尚未揭示的"
                    "怪物真名、神话身份或剧情事件标题。缺省时退回经过防剧透清洗的恐怖源文本。"
                ),
            },
        }, ["chars"]),
        kind="check",
    ),
    ToolSpec(
        name="hp_change",
        tag="HP_CHANGE",
        description=(
            "结算 HP 变化（命中伤害或治疗恢复）。伤害 = 武器骰 + 伤害加值(DB)，随叙述结果一同发出即可。"
        ),
        parameters=_params({
            "target": {"type": "string", "description": "受伤/恢复的对象：player（主角）或队友名；NPC 不结算"},
            "delta": {"type": "integer", "description": "变化量：负数为受伤，正数为恢复"},
            "reason": {"type": "string", "description": "原因（可为空字符串）"},
        }, ["target", "delta", "reason"]),
        kind="state",
    ),
    ToolSpec(
        name="say",
        tag="SAY",
        description=(
            "让一个**没有正式 NPC 卡**的临场龙套说一句环境性台词（对话气泡）。"
            "**有名有姓的模组 NPC、已转正 NPC 一律改用 npc_act(npc_id, trigger)**，由该 NPC 的"
            "人格代理基于自己的记忆与知识边界生成台词——不要用 say() 替他们代言，否则会把 KP"
            "上下文里的秘密/线索混进 NPC 嘴里。"
            "who 填说话人姓名，text 只填这句话本身（不要带引号、不要带「谁说」等描述）。"
            "严格限制：① 绝不能替玩家角色或 AI 队友说话或行动；② 只用于当前在场的临场龙套；"
            "③ text 必须是真正说出口的话，不要拿文书/旁白/动作描述来调本工具。"
        ),
        parameters=_params({
            "who": {"type": "string", "description": "说话人完整姓名（NPC 或临场龙套）"},
            "text": {"type": "string", "description": "台词内容本身，不含引号与「谁说」等描述"},
        }, ["who", "text"]),
        kind="npc",
    ),
    ToolSpec(
        name="start_combat",
        tag="START_COMBAT",
        description=(
            "开打时调用：把当前场景切入**结构化战斗轮**（先攻队列、逐轮结算、引擎掷伤害）。"
            "enemies 填参战的敌方名字（模组 NPC 名或临场敌，逗号分隔）；trigger 一句话说明因何开打。"
            "调用后战斗由系统按先攻推进（真人轮到时前端提示其操作），你**本轮就此收束、不要再叙述战斗过程**——"
            "战斗结束后系统会把结果摘要回灌给你，你再续写余波。仅在真正进入你死我活的交战时用。"
        ),
        parameters=_params({
            "enemies": {"type": "string", "description": "参战敌方名字，逗号分隔（模组 NPC 名或临场敌）"},
            "trigger": {"type": "string", "description": "因何开打的一句话"},
        }, ["enemies"]),
        kind="state",
    ),
    ToolSpec(
        name="start_chase",
        tag="START_CHASE",
        description=(
            "有人开始逃跑/被追时调用：切入**抽象距离轨追逐**。pursuer 填追方名字（模组 NPC 或临场），"
            "玩家默认作逃方。调用后追逐由系统逐轮推进（真人点『奔逃』推进一轮，越阈值判脱身/被追上），"
            "你**本轮就此收束**，追逐结束后系统回灌结果摘要，你再续写。"
        ),
        parameters=_params({
            "pursuer": {"type": "string", "description": "追方名字（模组 NPC 名或临场追兵）"},
            "trigger": {"type": "string", "description": "因何开始追逐的一句话"},
        }, ["pursuer"]),
        kind="state",
    ),
    ToolSpec(
        name="npc_act",
        tag="NPC_ACT",
        description=(
            "让某个**有名 NPC** 按自己的视角行动/开口：由 NpcRuntime 基于该 NPC 的人设、私有记忆、"
            "最近可见事件生成台词并直接展示给玩家。玩家点名问话、NPC 需要回应、或场景触发其反应时"
            "都用本工具。trigger 描述「为什么此刻开口/行动」，不要替 NPC 写台词。"
            "台词会回注给你——续写时不要复述它，保持 NPC 言行符合其知识范围。"
        ),
        parameters=_params({
            "npc_id": {"type": "string", "description": "NPC 的内部 id（见 NPC 列表）"},
            "trigger": {"type": "string", "description": "触发情境（该 NPC 为何此刻行动/开口）"},
            "target": {"type": "string", "description": "若此次是明确的物理动作，填作用对象（门/钥匙/某人）；纯发言留空"},
            "verb": {"type": "string", "description": "物理动作短动词 open/block/lock/take/give/attack；纯发言留空"},
        }, ["npc_id", "trigger"]),
        kind="npc",
    ),
    ToolSpec(
        name="scene_change",
        tag="SCENE_CHANGE",
        description=(
            "切换场景：仅当玩家明确移动、真到了别处（进屋/穿过拱门/前往某地）时调用；"
            "别因其讨论/打算/条件句/走近观察就搬人（「该先去X」只是商量）。"
            "只有部分人走（「我抛下队友独自钻进去」）时用 movers 点名移动者，其余人留在原处；"
            "系统已在本轮移动裁定里落位或拒绝的移动，不必也不能再调。"
        ),
        parameters=_params({
            "scene_id": {"type": "string", "description": "目标场景的 id（或场景名，系统会解析）"},
            "movers": {
                "type": "string",
                "description": "移动的角色名，多人用「、」分隔；留空=主角带上默认跟随的队友",
            },
            "evidence": {
                "type": "string",
                "description": (
                    "可选：引用玩家本轮表态要移动的原话，或已兑现的条件分支（如「掷出 1，按约定走大路」）。"
                    "系统把这句话判成商量/条件/走近、而你从上下文确认玩家已真正行动时，必须带上它；"
                    "不连通、受阻、检定失败或待检定的移动，带了也不会放行。"
                ),
            },
        }, ["scene_id"]),
        kind="state",
    ),
    ToolSpec(
        name="travel_suggest",
        tag="TRAVEL_SUGGEST",
        description=(
            "建议前往某地：**不搬人**，只给玩家一张「要不要去」的卡片，点了才会进他自己的暂存动作。"
            "用在你已经把某处的存在与通路描述清楚、而玩家没表态要不要去的时候——尤其是他们明显"
            "卡住、在原地打转、或刚拿到指向某处的线索时。与 scene_change 互补：玩家**已经动了**"
            "用 scene_change 把人搬过去，还**没表态**才用本工具问一句。"
            "克制使用：一轮至多一次，同一个地方被拒绝过就别再问；也绝不用它替玩家决定路线"
            "（问是可以的，催不行）。玩家已明确说要去某处时不要用——那是 scene_change 的活。"
        ),
        parameters=_params({
            "scene_id": {"type": "string", "description": "建议前往的场景 id（或场景名，系统会解析）"},
            "reason": {
                "type": "string",
                "description": "一句话理由，直接展示给玩家，如「铁门后传来水声」。可省略",
            },
        }, ["scene_id"]),
        kind="state",
    ),
    ToolSpec(
        name="block_path",
        tag="BLOCK_PATH",
        description=(
            "标记某个场景**此刻过不去**：怪物堵着门、舱门锁死、通道塌方等。"
            "系统据此让玩家的『前往』**绕开**这个场景——但仍允许他们把它本身当目的地"
            "（走进危险是玩家的自由，被拦住的只是借道穿过去）。"
            "只在叙事中确实出现了这种阻碍时调用；玩家清掉威胁/打开门之后，"
            "**记得用 unblock_path 解除**，否则那条路会一直断着。"
        ),
        parameters=_params({
            "scene_id": {"type": "string", "description": "过不去的场景 id（或场景名）"},
            "reason": {
                "type": "string",
                "description": "一句话原因，会原样告诉玩家，如「那东西还堵在车厢里」",
            },
        }, ["scene_id"]),
        kind="state",
    ),
    ToolSpec(
        name="unblock_path",
        tag="UNBLOCK_PATH",
        description=(
            "解除某个场景的阻断：威胁被清除、门被打开、路被挖通。与 block_path 相对，"
            "同样只在剧情确实发生时调用。"
        ),
        parameters=_params({
            "scene_id": {"type": "string", "description": "恢复通行的场景 id（或场景名）"},
        }, ["scene_id"]),
        kind="state",
    ),
    ToolSpec(
        name="rule_lookup",
        tag="RULE_LOOKUP",
        description=(
            "查阅规则书原文：对某条具体规则的精确裁定没把握时（伤害结算、特殊检定、战斗细则、"
            "技能用法、法术/神话生物效果）调用，系统返回最相关的原文片段供你裁定。"
            "拿不准就查——要引用具体数值/流程而上文规则要点没写明的，应当查阅，不要凭印象编；这是内部动作，"
            "不要把「我去翻书」讲给玩家听，更不要借机透露线索。"
        ),
        parameters=_params({
            "query": {"type": "string", "description": "要查的规则关键词或问题"},
        }, ["query"]),
        kind="lookup",
    ),
    ToolSpec(
        name="module_lookup",
        tag="MODULE_LOOKUP",
        description=(
            "查阅模组原文：需要模组原文的确切细节时（场景描写的原有笔力、NPC 台词或信件/铭文原文、"
            "作者的具体设定）调用，系统返回最相关的原文片段。需要确切资料时应当查阅；"
            "查到的原文可能含玩家尚未触及的内容，泄密约束照常适用。"
        ),
        parameters=_params({
            "query": {"type": "string", "description": "要查的场景/人物/细节关键词"},
        }, ["query"]),
        kind="lookup",
    ),
    ToolSpec(
        name="recall_history",
        tag="RECALL_HISTORY",
        description=(
            "回想本局早前发生的事：当玩家提起你记不清的往事（某个 NPC 说过的原话、某处发现的"
            "细节、某个已经做过的承诺），或你要引用早期剧情却只剩梗概时调用，系统按语义"
            "把当时的原文片段找回来。**你对早期剧情的记忆是压缩过的**，凭印象编造往事会与"
            "玩家的记录冲突——拿不准就查。只查已经发生过的事，不能用它预知未发展的剧情；"
            "这是内部动作，不要把「我回想一下」讲给玩家听。"
        ),
        parameters=_params({
            "query": {
                "type": "string",
                "description": "要回想的人/事/物关键词，如「当铺老板提过的暗号」",
            },
        }, ["query"]),
        kind="lookup",
    ),
    ToolSpec(
        name="beat",
        tag="BEAT",
        description=(
            "触发一个模组剧情事件：「剧情事件」小节列出的可触发事件，在叙述它发生的那一轮调用。"
            "系统会按事件声明的效果确定性结算（传送、置标志、揭示线索、结局等），你只需按结算结果"
            "继续叙述；不要自己把传送/扣数值/置标志写进旁白。"
        ),
        parameters=_params({
            "id": {"type": "string", "description": "事件 id（见剧情事件小节）"},
            "reason": {
                "type": "string",
                "description": (
                    "选填：若该事件会触发技能检定，写一句玩家视角的检定缘由（只写玩家此刻"
                    "已感知到的动静或处境，如「背后泥地里传来越来越近的拖拽声」；绝不要填"
                    "事件标题、未揭示的怪物/NPC 名或线索名）。拿不准如何不剧透地表述就留空。"
                ),
            },
        }, ["id"]),
        kind="state",
    ),
    ToolSpec(
        name="set_flag",
        tag="SET_FLAG",
        description=(
            "置剧情标志：叙事中确实发生了「剧情推进指引」所述的关键转折时调用，系统据此把相关"
            "场景/NPC 切到新样貌，你后续叙述必须与之一致。这是内部控制、玩家不可见；"
            "只在剧情真的推进到该节点时发，绝不无中生有、不滥用。"
        ),
        parameters=_params({
            "flag": {"type": "string", "description": "标志名（见剧情推进指引）"},
        }, ["flag"]),
        kind="state",
    ),
    ToolSpec(
        name="clear_flag",
        tag="CLEAR_FLAG",
        description="清剧情标志：某状态/危险确实消退时调用（与 set_flag 相对，同样的克制约束）。",
        parameters=_params({
            "flag": {"type": "string", "description": "标志名"},
        }, ["flag"]),
        kind="state",
    ),
    ToolSpec(
        name="handout",
        tag="HANDOUT",
        description=(
            "发放手书（信件/报纸/日记/便条等实体文书）：剧情确实达成某份手书的发放条件（玩家搜到、"
            "被交予、读到）时调用，系统把原文以卡片发给全桌。只发可发放清单里列出的 id；"
            "每份只发一次；不要在叙述里替玩家朗读、转述或改写正文——你只描述玩家如何拿到它。"
        ),
        parameters=_params({
            "id": {"type": "string", "description": "手书 id（见可发放清单）"},
        }, ["id"]),
        kind="state",
    ),
    ToolSpec(
        name="mark_seen",
        tag="MARK_SEEN",
        description=(
            "记账：你这一轮确实把某条线索交到了玩家手里、或演完了某个场景机制点时调用，"
            "系统据此在台账上划掉它，下次就不会再让你重复安排同一个发现桥段。"
            "只标真正给出去的——玩家没看到、没听懂、只是路过，都不算。"
        ),
        parameters=_params({
            "clue": {
                "type": "string",
                "description": "线索 id（照「线索台账」里印的写，如 clue_5）",
            },
            "event": {
                "type": "string",
                "description": "机制点原文（照「本场景机制点进度」里印的那行写，别用编号）",
            },
            "level": {
                "type": "string",
                "enum": ["direct", "hint"],
                "description": "线索给到什么程度：完整交出=direct（默认），只透了个边角=hint",
            },
        }, []),
        kind="state",
    ),
    ToolSpec(
        name="set_mood",
        tag="SET_MOOD",
        description=(
            "改变当前场景的配乐氛围。系统已按场景自动配乐、战斗/追逐也会自动换曲，**通常不用调用**；"
            "只在此刻气氛与场景默认明显不符时用（平静处突现神话造物、得知噩耗、危机解除终于喘口气）。"
            "只对当前场景生效，换场景自动复原。一个场景至多换一两次，叙述里不要提到音乐本身。"
        ),
        parameters=_params({
            "mood": {
                "type": "string",
                "enum": ["calm", "explore", "tense", "horror", "mythos", "sorrow", "auto"],
                "description": (
                    "calm 安宁 / explore 调查 / tense 不安 / horror 恐怖 / mythos 神话显现 / "
                    "sorrow 悲伤；auto＝撤销覆盖、回到场景默认"
                ),
            },
        }, ["mood"]),
        kind="state",
    ),
    ToolSpec(
        name="clarify_intent",
        tag="CLARIFY_INTENT",
        description=(
            "玩家这句话的**行动对象或是否立刻执行**存在真歧义、且猜错会明显背离玩家本意或造成不可逆"
            "后果时，挂一张轻量确认卡问一句（如现场两扇都没探索过的门，玩家只说「我推门进去」）。"
            "调用后本轮立即收束：不推进剧情、不推时间、不触发敌人行动，等玩家回答后再演。"
            "\n\n红线："
            "\n- **严禁**询问元规则问题（「要不要掷骰」「要我直接说还是检定」）——规则裁定由你自己决定；"
            "\n- **严禁**滥用：95% 以上的回合意图明确，直接推进；能按常理读懂的口语、修饰、复合句都不算歧义；"
            "\n- 调用前不要写推进剧情的长旁白，最多一句承接。"
        ),
        parameters=_params({
            "question": {
                "type": "string",
                "description": (
                    "一句简短、贴合桌面口吻的确认问题（如「眼前有两条通道，你是想先推开左侧铁门，"
                    "还是顺着楼梯往下？」）。不暴露未揭示的信息。"
                ),
            },
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "可选：最多 4 个可一键点选的清晰选项（如 [\"推开左侧铁门\", \"顺着楼梯往下\"]）。"
                    "文本指令模式用 | 分隔。"
                ),
            },
            "scope": {
                "type": "string",
                "enum": ["target", "commitment", "custom_rule"],
                "description": (
                    "歧义类型：target=对象/出口不明；commitment=不确定是试探/口语还是立刻执行高危行动；"
                    "custom_rule=玩家自定义的桌规或条件不完整"
                ),
            },
        }, ["question"]),
        kind="clarify",
    ),
)

TOOLS_BY_NAME: dict[str, ToolSpec] = {spec.name: spec for spec in REGISTRY}
TAG_TO_TOOL: dict[str, str] = {spec.tag: spec.name for spec in REGISTRY}


def validate_tool_arguments(
    parameters: dict | None,
    arguments: dict | None,
    *,
    enforce_required: bool = False,
) -> tuple[dict, str | None]:
    """按 JSON Schema（ToolSpec.parameters）校验并轻度归一工具参数。

    返回 ``(normalized_args, error_message)``：
    - 校验通过时 ``error_message`` 为 ``None``；
    - 校验失败时返回清晰中文原因，供执行器直接回注给模型自纠错，避免脏类型穿透到领域服务。

    为兼容文本指令适配层（所有参数起初都是字符串），对 ``integer`` / ``number`` / ``boolean``
    做确定性字符串转换；不接受 ``bool`` 冒充 ``integer``。
    """
    raw = dict(arguments) if isinstance(arguments, dict) else {}
    schema = parameters if isinstance(parameters, dict) else {}
    props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
    normalized: dict = {}

    for key, val in raw.items():
        if val is None:
            continue
        prop = props.get(key) if isinstance(props.get(key), dict) else None
        if prop is None:
            normalized[key] = val
            continue
        ptype = prop.get("type")
        if ptype == "integer":
            if isinstance(val, bool):
                return raw, f"参数 {key} 必须是整数，不能是布尔值。"
            if isinstance(val, int):
                coerced = val
            elif isinstance(val, float) and val.is_integer():
                coerced = int(val)
            elif isinstance(val, str):
                s = val.strip()
                if not s:
                    continue
                try:
                    coerced = int(s)
                except ValueError:
                    return raw, f"参数 {key} 必须是整数，收到无效值：{val!r}。"
            else:
                return raw, f"参数 {key} 必须是整数，收到无效值：{val!r}。"
            val = coerced
        elif ptype == "number":
            if isinstance(val, bool):
                return raw, f"参数 {key} 必须是数字，不能是布尔值。"
            if isinstance(val, (int, float)):
                val = float(val)
            elif isinstance(val, str):
                s = val.strip()
                if not s:
                    continue
                try:
                    val = float(s)
                except ValueError:
                    return raw, f"参数 {key} 必须是数字，收到无效值：{val!r}。"
            else:
                return raw, f"参数 {key} 必须是数字，收到无效值：{val!r}。"
        elif ptype == "boolean":
            if isinstance(val, bool):
                pass
            elif isinstance(val, str):
                low = val.strip().lower()
                if low in ("true", "1", "yes"):
                    val = True
                elif low in ("false", "0", "no"):
                    val = False
                else:
                    return raw, f"参数 {key} 必须是布尔值，收到无效值：{val!r}。"
            else:
                return raw, f"参数 {key} 必须是布尔值，收到无效值：{val!r}。"
        elif ptype == "array":
            # 文本指令适配层只给得出字符串：按 | / ；/ 、 切成列表
            if isinstance(val, str):
                val = [x.strip() for x in re.split(r"[|｜;；、/]", val) if x.strip()]
            elif isinstance(val, (list, tuple)):
                val = [str(x).strip() for x in val if str(x).strip()]
            else:
                return raw, f"参数 {key} 必须是字符串列表，收到无效值：{val!r}。"
        elif ptype == "string":
            if isinstance(val, (dict, list)):
                return raw, f"参数 {key} 必须是字符串，不能是对象或列表。"
            val = str(val).strip()
            if not val:
                normalized[key] = ""
                continue

        allowed = prop.get("enum")
        if isinstance(allowed, list) and allowed:
            if val not in allowed:
                opts = " / ".join(str(x) for x in allowed)
                return raw, f"参数 {key} 只能是 {opts}，收到无效值：{val!r}。"

        normalized[key] = val

    if enforce_required:
        missing = [
            req for req in (schema.get("required") or [])
            if req not in normalized or normalized[req] == ""
        ]
        if missing:
            return normalized, f"参数缺失：{'、'.join(missing)} 为必填。"

    return normalized, None


def openai_schema(spec: ToolSpec) -> dict:
    """单条注册项 → OpenAI function schema。"""
    return {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters,
        },
    }


def openai_tool_schemas(exclude: set[str] | None = None, extra: Iterable = ()) -> list[dict]:
    """全部（或剔除 exclude 后的）注册项渲染成 stream_chat 的 tools 列表。

    exclude 用于按运行时能力裁剪：未挂规则书时剔除 rule_lookup、模组原文索引
    未就绪时剔除 module_lookup（镜像旧路径「不广告该能力」的门槛）。
    ``extra`` 是本局启用的组件（含插件）声明的 KP 工具（``app.rules.kp_tools.KpTool``，
    取 name/description/parameters 三项），排在内置工具之后。
    """
    exclude = exclude or set()
    return [openai_schema(spec) for spec in REGISTRY if spec.name not in exclude] + [
        openai_schema(t) for t in _plugin_only(extra)
    ]


def _plugin_only(extra: Iterable) -> list:
    """剔除与内置工具重名的插件工具（加载时已拒绝；这里兜底，免得 tools 列表里出现重名）。"""
    return [t for t in extra if t.name not in TOOLS_BY_NAME]


def render_tag(spec: ToolSpec, arguments: dict | None) -> str:
    """把一次工具调用还原成方括号指令文本（评估序列化 / 日志用）。"""
    args = {k: v for k, v in (arguments or {}).items() if v is not None and str(v) != ""}
    if not args:
        return f"[{spec.tag}]"
    inner = ", ".join(f"{k}={v}" for k, v in args.items())
    return f"[{spec.tag}: {inner}]"


def tool_mode_message(extra: Iterable = ()) -> dict:
    """loop 路径追加的系统消息：把手写 prompt 里的方括号指令映射到工具调用。

    不重写手写指令说明段（各指令的时机与约束照旧生效），只声明表达形式的切换；
    对话改用 say() 工具（结构化出口，从根上取消台词的启发式解析）；GROUP 仍是文本标注。
    ``extra``（本局插件工具）非空时末尾追加一段清单；为空时消息逐字不变。
    """
    msg = _tool_mode_base()
    extra = _plugin_only(extra)
    if extra:
        lines = "\n".join(f"- {t.name}：{_first_line(t.description)}" for t in extra)
        msg["content"] += (
            "\n\n【本桌规则插件提供的工具】房主为本局启用了以下额外工具（完整说明见工具定义），"
            "按说明在合适时机调用；它们不替代上面的任何内置工具：\n" + lines
        )
    return msg


def _first_line(text: str) -> str:
    return (text or "").strip().splitlines()[0] if (text or "").strip() else ""


def _tool_mode_base() -> dict:
    return {
        "role": "system",
        "content": (
            "【工具调用模式】本会话已启用标准工具调用：上文提到的方括号指令"
            "（[DICE_CHECK]、[ROLL_DICE]、[OPPOSED_CHECK]、[SAN_CHECK]、[HP_CHANGE]、[NPC_ACT]、"
            "[SCENE_CHANGE]、[RULE_LOOKUP]、[MODULE_LOOKUP]、[SET_FLAG]、[CLEAR_FLAG]、"
            "[HANDOUT]、[MARK_SEEN]、[SET_MOOD]、[BEAT]）一律改为调用对应的同名工具（dice_check、roll_dice、opposed_check、"
            "san_check、hp_change、npc_act、scene_change、rule_lookup、module_lookup、"
            "set_flag、clear_flag、handout、mark_seen、set_mood、beat），不要把这些指令写成文本。"
            "**有名 NPC 开口/行动一律调用 npc_act(npc_id, trigger)**，由 NPC 人格代理"
            "基于该 NPC 自己的记忆与知识边界生成台词；**只有没有正式 NPC 卡的临场龙套**才用"
            " say(who, text) 写一句环境台词。不要再把台词或 [SAY] 写进叙述文本。"
            "旁白（环境/动作/神态）仍照常写在叙述文本里。"
            "严禁在叙述文本里写形如命名台词，那属于漏调工具。"
            "**绝不用 say() 替玩家角色或 AI 队友说话/行动**（系统会拒绝）；"
            "**绝不拿非台词内容（印章、卷宗/文档文字、旁白、动作描述）去调 say()**。"
            "各指令的使用时机与行为约束（何时检定、何时暗投、不预测结果、不泄密等）完全不变。"
            "工具执行结果会回注给你，你据此继续叙述。发起检定或掷骰（dice_check/roll_dice/opposed_check）后"
            "请立即结束本段输出，等待结果回注。例外：[GROUP: scene=…] 仍是文本标注、照旧写在叙述里。"
        ),
    }
