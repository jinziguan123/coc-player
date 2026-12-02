"""KP 沉浸感增强的回归测试。

Phase 1：场景 danger/atmosphere 注入与叙事调制指令。
Phase 2：模组 world_setting.intro 作为开场世界观导入。
均不依赖真实 LLM，只验证提示词/上下文的组装边界。
"""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.ai import context as ctx
from app.models import (  # noqa: F401 — 注册全部表
    Base,
    Character,
    EventLog,
    GameSession,
    Module,
)


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed(db, *, scenes, world_setting=None):
    module = Module(
        title="氛围测试", rule_system="coc",
        scenes=scenes, npcs=[], clues=[],
        world_setting=world_setting or {},
    )
    hero = Character(name="调查员", rule_system="coc", is_player=True)
    db.add_all([module, hero])
    db.commit()
    session = GameSession(
        module_id=module.id, player_character_id=hero.id,
        status="active", current_scene_id=scenes[0]["id"],
    )
    db.add(session)
    db.commit()
    return module, hero, session


# ---------- Phase 1：场景 danger/atmosphere ----------

def test_current_scene_carries_danger_and_atmosphere(db_factory):
    """当前场景的 danger/atmosphere 应整块进入 KP 系统提示。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[
        {"id": "crypt", "name": "墓室", "description": "潮湿的地下墓室",
         "danger": "deadly", "atmosphere": "腐臭、低压、随时塌方"},
    ])
    sys = ctx.build_kp_context(session, module, hero, [])[0]["content"]
    assert "deadly" in sys
    assert "腐臭、低压、随时塌方" in sys


def test_kp_prompt_has_atmosphere_modulation_instruction(db_factory):
    """系统提示应包含「依 danger/atmosphere 调制叙事」的通用指令，且要求不直白点明危险。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[
        {"id": "hall", "name": "门厅", "description": "昏暗门厅", "danger": "uneasy", "atmosphere": "霉味"},
    ])
    sys = ctx.build_kp_context(session, module, hero, [])[0]["content"]
    assert "danger" in sys and "atmosphere" in sys
    # 危险靠氛围传达、绝不直白点明
    assert "绝不直白点明" in sys


def test_scene_without_danger_still_builds(db_factory):
    """缺省 danger/atmosphere 的旧模组场景仍能正常组装上下文（向后兼容）。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[
        {"id": "room", "name": "房间", "description": "一个房间"},
    ])
    sys = ctx.build_kp_context(session, module, hero, [])[0]["content"]
    assert "房间" in sys


# ---------- Phase 2：world_setting.intro 开场世界观导入 ----------

def _opening_text(msgs):
    return "\n".join(m["content"] for m in msgs if m["role"] == "user")


def test_intro_injected_into_opening(db_factory):
    """有 intro 时，开场白第一拍注入世界观导入原文。"""
    db = db_factory()
    intro = "1923 年的新英格兰，雾季漫长，这是一个体面人家背后腐烂之物的缓燃恐怖故事。"
    module, hero, session = _seed(
        db,
        scenes=[{"id": "hall", "name": "门厅", "description": "昏暗门厅"}],
        world_setting={"intro": intro},
    )
    opening = _opening_text(ctx.build_kp_context(session, module, hero, []))
    assert intro in opening
    assert "世界观与基调" in opening          # 作为世界观铺陈的引子注入
    # 要求 KP 融成连贯一段、且明确禁止编号/小标题（避免「第一拍/第二拍」泄进叙述）
    assert "连贯自然" in opening
    assert "不要分点" in opening


def test_no_intro_no_induction(db_factory):
    """无 intro 时不强加世界观导入拍，开场退回纯场景钩子。"""
    db = db_factory()
    module, hero, session = _seed(
        db,
        scenes=[{"id": "hall", "name": "门厅", "description": "昏暗门厅"}],
        world_setting={},
    )
    opening = _opening_text(ctx.build_kp_context(session, module, hero, []))
    assert "世界观导入" not in opening
    assert "把玩家带入起始场景" in opening


def test_intro_not_leaked_during_play(db_factory):
    """游戏开始后（已有事件）不再重复世界观导入拍。"""
    db = db_factory()
    module, hero, session = _seed(
        db,
        scenes=[{"id": "hall", "name": "门厅", "description": "昏暗门厅"}],
        world_setting={"intro": "某段世界观铺陈"},
    )
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="开场已生成", actor_name="KP")
    opening = _opening_text(ctx.build_kp_context(session, module, hero, [ev]))
    assert "世界观导入" not in opening


def test_create_module_persists_intro(db_factory):
    """create_module 把顶层 intro 落进 world_setting（与 player_brief 同处）。"""
    from app.services.module_service import create_module
    db = db_factory()
    module = create_module(db, {
        "title": "导入测试", "rule_system": "coc",
        "intro": "一段世界观铺陈", "player_brief": "你受托前来",
        "scenes": [], "npcs": [], "clues": [],
    })
    assert module.world_setting["intro"] == "一段世界观铺陈"
    assert module.world_setting["player_brief"] == "你受托前来"


# ---------- 剧情状态机（方案 A）：flags + 场景/NPC 状态变体 ----------

def _seed_stateful(db, *, scenes, npcs, flags=None):
    module = Module(title="状态测试", rule_system="coc", scenes=scenes, npcs=npcs, clues=[])
    hero = Character(name="调查员", rule_system="coc", is_player=True)
    db.add_all([module, hero])
    db.commit()
    session = GameSession(
        module_id=module.id, player_character_id=hero.id,
        status="active", current_scene_id=scenes[0]["id"],
        world_state={"flags": flags or {}, "visited_scenes": [scenes[0]["id"]]},
    )
    db.add(session)
    db.commit()
    return module, hero, session


def test_scene_variant_overrides_when_flag_active(db_factory):
    """flag 激活后，当前场景采用命中变体的 danger/atmosphere。"""
    db = db_factory()
    scene = {
        "id": "basement", "name": "地下室", "description": "干燥的地下室",
        "danger": "calm", "atmosphere": "霉味",
        "states": [{"when": ["basement_flooded"], "danger": "deadly",
                    "atmosphere": "齐腰黑水、电线垂落", "description": "灌满黑水的地下室"}],
    }
    module, hero, session = _seed_stateful(
        db, scenes=[scene], npcs=[], flags={"basement_flooded": True},
    )
    # 已有事件 -> 走运行时分支（当前场景整块进提示）
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="进行中", actor_name="KP")
    sys = ctx.build_kp_context(session, module, hero, [ev])[0]["content"]
    assert "deadly" in sys and "齐腰黑水" in sys
    assert "灌满黑水的地下室" in sys


def test_scene_default_when_flag_inactive(db_factory):
    """flag 未激活时，场景回到默认状态（向后兼容）。"""
    db = db_factory()
    scene = {
        "id": "basement", "name": "地下室", "description": "干燥的地下室",
        "danger": "calm", "atmosphere": "霉味",
        "states": [{"when": ["basement_flooded"], "danger": "deadly", "atmosphere": "齐腰黑水"}],
    }
    module, hero, session = _seed_stateful(db, scenes=[scene], npcs=[], flags={})
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="进行中", actor_name="KP")
    sys = ctx.build_kp_context(session, module, hero, [ev])[0]["content"]
    assert "霉味" in sys
    assert "齐腰黑水" not in sys


def test_npc_variant_and_plot_state_block(db_factory):
    """NPC 死亡变体被标注；剧情状态区列出已激活标志。"""
    db = db_factory()
    npc = {
        "id": "butler", "name": "管家", "description": "恭顺的老管家",
        "personality": "谦卑", "initial_location": "basement",
        "states": [{"when": ["butler_dead"], "alive": False}],
    }
    scene = {"id": "basement", "name": "地下室", "description": "地下室"}
    module, hero, session = _seed_stateful(
        db, scenes=[scene], npcs=[npc], flags={"butler_dead": True},
    )
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="进行中", actor_name="KP")
    sys = ctx.build_kp_context(session, module, hero, [ev])[0]["content"]
    assert "已死亡" in sys              # NPC 变体生效
    assert "butler_dead" in sys         # 剧情状态区列出激活标志


def test_no_flags_plot_state_is_neutral(db_factory):
    """无任何 flag 时剧情状态区给中性占位，不污染叙事。"""
    db = db_factory()
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "room", "name": "房间", "description": "房间"}], npcs=[], flags={},
    )
    sys = ctx.build_kp_context(session, module, hero, [])[0]["content"]
    assert "暂无特殊剧情标志" in sys


# ---------- 剧情状态机第 2 步：[SET_FLAG]/[CLEAR_FLAG] 标签管线 ----------

def test_set_and_clear_flag_service(db_factory):
    """session_service.set_flag 置/清 world_state.flags。"""
    from app.services import session_service
    db = db_factory()
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "a", "name": "甲", "description": "甲"}], npcs=[], flags={},
    )
    session_service.set_flag(db, session.id, "basement_flooded", True)
    db.refresh(session)
    assert session.world_state["flags"]["basement_flooded"] is True
    session_service.set_flag(db, session.id, "basement_flooded", False)
    db.refresh(session)
    assert "basement_flooded" not in session.world_state["flags"]


# ---------- 反 tic 反馈环：文风纠偏 nudge ----------


def _tic_narration_events(session_id, count_marker: str):
    """构造历史事件：若干带否定对比 tic 的 KP 旁白 + 一条玩家行动收尾（使末条为 user 消息）。"""
    narr = {
        "heavy": "他撞开门。不是推，是砸。空气不是冷，而是黏。那东西不是站着，是悬着。",  # 3 处 tic
        "light": "他撞开门。空气黏得发闷。那东西悬在半空，缓缓转过头来。不是推，是砸。",       # 1 处 tic
    }[count_marker]
    return [
        EventLog(session_id=session_id, sequence_num=1, event_type="narration",
                 content=narr, actor_name="KP"),
        EventLog(session_id=session_id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]


def _has_style_nudge(msgs) -> bool:
    return any(m.get("role") == "system" and "文风纠偏" in (m.get("content") or "") for m in msgs)


def test_antithesis_nudge_injected_when_history_tic_dense(db_factory):
    """历史旁白里否定对比句累计超阈值 → 下一轮上下文在玩家输入前插入「文风纠偏」强指令。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    events = _tic_narration_events(session.id, "heavy")
    msgs = ctx.build_kp_context(session, module, hero, events)
    assert _has_style_nudge(msgs)
    # 纠偏指令须紧贴最终玩家输入之前（位置靠后=分量重）
    assert msgs[-1]["role"] == "user"
    assert "文风纠偏" in msgs[-2]["content"]


def test_antithesis_nudge_absent_when_history_clean(db_factory):
    """历史里该句式很少（未超阈值）→ 不注入，行为不变、不打扰。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    events = _tic_narration_events(session.id, "light")
    msgs = ctx.build_kp_context(session, module, hero, events)
    assert not _has_style_nudge(msgs)


def _dash_narration_events(session_id, density: str):
    """构造历史旁白：破折号密度分别在阈值之上/之下。

    密度按每千字算，且要过 800 字的样本下限——短文本里一个破折号就能算出 2.0/千字，
    那不作数。
    """
    # 一段约 100 字的底子，重复到四百字以上；heavy 每段带 1 个破折号（≈10/千字）。
    unit_heavy = "他扣住拉杆，指腹压上冰凉的金属——那是他刚才没看清的那一根。烟从脚边翻上来，热浪贴着小腿爬。"
    unit_light = "他扣住拉杆，指腹压上冰凉的金属，那是他刚才没看清的那一根。烟从脚边翻上来，热浪贴着小腿爬。"
    unit = unit_heavy if density == "heavy" else unit_light
    return [
        EventLog(session_id=session_id, sequence_num=1, event_type="narration",
                 content=unit * 20, actor_name="KP"),      # ×20 才过 800 字的密度下限
        EventLog(session_id=session_id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]


def test_破折号用滥了同样会被纠偏(db_factory):
    """量过本机 400 段真实旁白：中位 6.3/千字、54% 的段落 ≥6、最高 12.6——几乎全是
    「追加一句解释」的用法。否定对比那条治不到它，得单独按密度看。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _dash_narration_events(session.id, "heavy"))
    assert _has_style_nudge(msgs)
    assert "破折号" in msgs[-2]["content"]
    assert msgs[-1]["role"] == "user"          # 纠偏紧贴玩家输入之前


def test_破折号用得不多就不打扰(db_factory):
    """它在中文里是合法修辞（语气中断、插入语），按次数卡会误伤，所以判据是密度。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _dash_narration_events(session.id, "light"))
    assert not _has_style_nudge(msgs)


def test_两种_tic_都超标时合并成一条纠偏(db_factory):
    """别插两条 system——分量会互相稀释，也白占位置。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    mixed = ("他撞开门。不是推，是砸。空气不是冷，而是黏。那东西不是站着，是悬着。"
             "他扣住拉杆——那是他刚才没看清的那一根。烟翻上来——热浪贴着小腿爬。" * 12)
    events = [
        EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                 content=mixed, actor_name="KP"),
        EventLog(session_id=session.id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]
    msgs = ctx.build_kp_context(session, module, hero, events)
    nudges = [m for m in msgs if m.get("role") == "system" and "文风纠偏" in (m.get("content") or "")]
    assert len(nudges) == 1
    assert "否定对比" in nudges[0]["content"] and "破折号" in nudges[0]["content"]


def test_短文本不按密度判(db_factory):
    """五百字里出现一个破折号是 2.0/千字，看着超标，其实很正常：不满八百字不算。"""
    from app.ai.turn_validator import em_dash_density, simile_density
    assert em_dash_density("他停下——回头。" * 3) == 0.0
    assert simile_density("门后有声音，像是有人在哭。" * 3) == 0.0
    seven_hundred = "他扣住拉杆，指腹压上冰凉的金属，那是他刚才没看清的那一根。" * 24   # ≈700 字
    assert em_dash_density(seven_hundred + "他停下——回头。") == 0.0


def _simile_narration_events(session_id, density: str):
    """构造历史旁白：比喻密度分别在阈值（2.0/千字，人写参照的两倍）之上/之下。

    heavy 每约 110 字带 1 处「像是」≈9/千字；light 把揣测删掉只留现象。
    """
    unit_heavy = ("门缝里的呼吸声压低了半度，像是有什么东西正侧耳听着这边的动静。"
                  "走廊深处又传来一声短促的叫喊，尾音断在砖墙里，像是有人把话咽了回去。"
                  "地板下的震动一下，又一下，规律得像是某种催促。")
    unit_light = ("门缝里的呼吸声压低了半度。隔了两息，又起来，比刚才更近。"
                  "走廊深处又传来一声短促的叫喊，尾音断在砖墙里。"
                  "地板下的震动一下，又一下，间隔越来越短。")
    unit = unit_heavy if density == "heavy" else unit_light
    return [
        EventLog(session_id=session_id, sequence_num=1, event_type="narration",
                 content=unit * 10, actor_name="KP"),      # ×10 才过 800 字的密度下限
        EventLog(session_id=session_id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]


def test_像是式比喻用滥了同样会被纠偏(db_factory):
    """否定对比被压下去之后，「像是」成了头号口头禅（本机 281 处比喻词里占 202），
    用法几乎全是「给完一处观察，再替玩家猜一层」。判据同破折号：密度，不是次数。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _simile_narration_events(session.id, "heavy"))
    assert _has_style_nudge(msgs)
    assert "像是/仿佛" in msgs[-2]["content"]
    assert msgs[-1]["role"] == "user"


def test_比喻用得不多就不打扰(db_factory):
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _simile_narration_events(session.id, "light"))
    assert not _has_style_nudge(msgs)


def _vague_narration_events(session_id, count_marker: str):
    narr = {
        "heavy": "空气里有某种甜腻的气味。水面上有什么东西在动。角落里传来某种低沉的响声。",   # 3 处
        "light": "空气里有一股甜腻的、像烂苹果的气味。水面被什么撑起一道弧，又落下去。",         # 0 处
    }[count_marker]
    return [
        EventLog(session_id=session_id, sequence_num=1, event_type="narration",
                 content=narr, actor_name="KP"),
        EventLog(session_id=session_id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]


def test_含混指代用多了会被纠偏(db_factory):
    """「某种」「有什么东西」是不肯写实的偷懒：人写模组原文 0.11/千字，KP 旁白 0.97。
    按次数不按密度，与否定对比同一口径（阈值 3）。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _vague_narration_events(session.id, "heavy"))
    assert _has_style_nudge(msgs)
    assert "含混指代" in msgs[-2]["content"]


def test_写实了就不打扰(db_factory):
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _vague_narration_events(session.id, "light"))
    assert not _has_style_nudge(msgs)


def _npc_dialogue_dash_events(session_id, speaker_actor_id):
    """旁白干净，破折号全在台词里；台词归谁由 actor_id 决定（NPC 为空、队友是角色 id）。"""
    clean_narr = "他扣住拉杆，指腹压上冰凉的金属，那是他刚才没看清的那一根。烟从脚边翻上来，热浪贴着小腿爬。" * 10
    dashy_line = "别碰那根——我说别碰——你听见没有。" * 30       # ≈600 字，60 个破折号
    return [
        EventLog(session_id=session_id, sequence_num=1, event_type="narration",
                 content=clean_narr, actor_name="KP"),
        EventLog(session_id=session_id, sequence_num=2, event_type="dialogue",
                 content=dashy_line, actor_name="乘务员", actor_id=speaker_actor_id),
        EventLog(session_id=session_id, sequence_num=3, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]


def test_NPC台词里的破折号也计入密度(db_factory):
    """台词是 KP 写的，单独落成 dialogue 事件；本机台词里破折号 10.8/千字，比旁白还密，只量旁白会漏掉一半。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _npc_dialogue_dash_events(session.id, None))
    assert _has_style_nudge(msgs) and "破折号" in msgs[-2]["content"]


def test_队友或玩家自己的台词不算_KP_的(db_factory):
    """同一段带破折号的台词，若 actor_id 是队伍里的角色，就不是 KP 写的，不该拿来纠 KP。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    msgs = ctx.build_kp_context(session, module, hero, _npc_dialogue_dash_events(session.id, hero.id))
    assert not _has_style_nudge(msgs)


# ---------- 口癖目录（预防性：不看语料里有没有出现过） ----------

_CATALOG_SAMPLES = {
    "you_think": "你以为你在跟土地打交道？不，你是在跟气候赛跑。",
    "while_still": "当德国的工程师还在验证传统底盘调校时，中国的工程师已经在做整车迭代。",
    "if_say": "如果说德国工程师擅长把机器做到极致，那么中国工程师更擅长换掉这台机器。",
    "means": "这意味着旧的秩序已经结束。",
    "usually": "在市场下行周期，企业通常会收缩成本。",
    "verdict_words": "这个结论很硬。给你一个更残酷的结论。",
    "dang_parallel": "当算法捕捉意图，当大模型展现温度，当生成式AI延伸到代码，我们正站在门槛上。",
    "last_second": "上一秒还在为需求文档绞尽脑汁，下一秒AI已经将草图转成了原型。",
    "essence": "商业的本质上是一场关于熵减的长期对抗。",
}


def test_口癖目录逐条命中():
    from app.ai.turn_validator import TIC_CATALOG, catalog_hits
    assert {t.key for t in TIC_CATALOG} >= set(_CATALOG_SAMPLES)
    for key, text in _CATALOG_SAMPLES.items():
        assert key in {t.key for t, _ in catalog_hits(text)}, key


def test_口癖目录不误伤平实叙事():
    from app.ai.turn_validator import catalog_hits
    clean = ("他把杯子放回桌上，没有再拿起来。窗外的雨停了，屋檐还在滴水。"
             "她说「别碰那个」，声音不大。门牌上写着「三号」。" * 8)
    assert catalog_hits(clean) == []


def test_引号与顿号按密度_短文本不作数():
    from app.ai.turn_validator import catalog_hits
    piled = "数据、算法、模型、算力、场景、生态、闭环、护城河、飞轮。" * 40      # ≈1000 字，顿号 8/千字级
    assert "comma_pile" in {t.key for t, _ in catalog_hits(piled)}
    assert catalog_hits("数据、算法、模型、算力。") == []                         # 不满 800 字不算密度


def test_议论文腔出现即纠偏(db_factory):
    """目录里的句式没有正当叙事用法，历史里出现一次就在下一轮点名。"""
    db = db_factory()
    module, hero, session = _seed(db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}])
    events = [
        EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                 content="你以为那只是风声？不，那是有人在墙里走。这意味着他们早就进来了。", actor_name="KP"),
        EventLog(session_id=session.id, sequence_num=2, event_type="action",
                 content="我举起半截伞柄", actor_name="调查员"),
    ]
    msgs = ctx.build_kp_context(session, module, hero, events)
    assert _has_style_nudge(msgs)
    note = msgs[-2]["content"]
    assert "你以为" in note and "这意味着" in note and "一律不用" in note


def test_vague_regex():
    from app.ai.turn_validator import count_vague
    assert count_vague("某种声音。有什么东西在动。水里有东西。") == 3
    assert count_vague("一阵低沉的嗡鸣。水面被什么撑起一道弧。") == 0


def test_simile_regex_只抓比喻不抓语气词():
    from app.ai.turn_validator import _SIMILE_RE
    hits = lambda s: len(_SIMILE_RE.findall(s))
    assert hits("像是有人把话咽了回去") == 1
    assert hits("规律得像某种催促一样") == 1
    assert hits("仿佛隔着一层水") == 1
    assert hits("针脚细密，像在缝住什么不该漏出来的东西") == 1   # 裸「像」：鬼屋那局漏抓的形式
    assert hits("像窗外那棵秃枝在风里摆一下") == 1
    assert hits("好像有东西在门后") == 0      # 拿不准的语气，不是比喻
    assert hits("他的画像挂在墙上") == 0      # 名词里的「像」
    assert hits("墙上挂着一张录像截图，像素很低") == 0
    assert hits("这话说得不像话") == 0


def test_flag_tag_regexes():
    """[SET_FLAG]/[CLEAR_FLAG] 正则正确抽取标志名。"""
    from app.services.chat_service import SET_FLAG_RE, CLEAR_FLAG_RE
    txt = "黑水漫上脚踝。[SET_FLAG: flag=basement_flooded]"
    assert SET_FLAG_RE.findall(txt) == ["basement_flooded"]
    assert CLEAR_FLAG_RE.findall("水退去了。[CLEAR_FLAG: flag=basement_flooded]") == ["basement_flooded"]


def test_flag_tags_are_command_prefixes():
    """SET_FLAG/CLEAR_FLAG 已登记为控制标签前缀，流式叙事不会把它们当正文展示。"""
    from app.services.chat_service import CMD_TAG_PREFIXES
    assert "SET_FLAG:" in CMD_TAG_PREFIXES
    assert "CLEAR_FLAG:" in CMD_TAG_PREFIXES


def test_plot_flag_instruction_appended_only_when_relevant(db_factory):
    """有 states/triggers 且非开场时才广告 [SET_FLAG] 能力，并给出触发指引。"""
    db = db_factory()
    scene = {"id": "basement", "name": "地下室", "description": "地下室",
             "states": [{"when": ["basement_flooded"], "danger": "deadly"}]}
    module, hero, session = _seed_stateful(db, scenes=[scene], npcs=[], flags={})
    module.triggers = [{"when": "玩家弄塌水管", "set_flags": ["basement_flooded"]}]
    db.commit()
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="进行中", actor_name="KP")
    sys = ctx.build_kp_context(session, module, hero, [ev])[0]["content"]
    assert "[SET_FLAG]" in sys or "SET_FLAG" in sys
    assert "玩家弄塌水管" in sys           # 触发指引渲染
    assert "basement_flooded" in sys

    # 无 states/triggers 的普通模组：不广告该能力
    plain_scene = {"id": "x", "name": "X", "description": "X"}
    plain, hero2, sess2 = _seed_stateful(db, scenes=[plain_scene], npcs=[], flags={})
    sys2 = ctx.build_kp_context(sess2, plain, hero2, [ev])[0]["content"]
    assert "[SET_FLAG]" not in sys2


def test_plot_flag_instruction_absent_at_opening(db_factory):
    """开场不广告剧情推进能力（开场不该改剧情状态）。"""
    db = db_factory()
    scene = {"id": "basement", "name": "地下室", "description": "地下室",
             "states": [{"when": ["x"], "danger": "deadly"}]}
    module, hero, session = _seed_stateful(db, scenes=[scene], npcs=[], flags={})
    sys = ctx.build_kp_context(session, module, hero, [])[0]["content"]  # 无事件=开场
    assert "[SET_FLAG]" not in sys


# ---------- 剧情状态机第 3 步：解析 prompt + NPC 九维属性/生平 ----------

def test_parse_template_covers_new_fields():
    """解析模板要求 AI 产出 states/triggers/attributes/background。"""
    from app.services.module_service import PARSE_PROMPT_TEMPLATE as T
    for marker in ("states", "triggers", "attributes", "background", "九维"):
        assert marker in T, f"解析模板缺少：{marker}"


def test_create_and_update_module_merges_triggers_into_events(db_factory):
    """v3 起 triggers 不再单独持久化：create/update 都会把它并入 events（置标志即效果）。"""
    from app.services import module_service
    db = db_factory()
    triggers = [{"id": "t1", "when": "水管被弄塌", "set_flags": ["basement_flooded"]}]
    npc = {"id": "n1", "name": "管家", "attributes": {"STR": 50, "INT": 70},
           "background": "侍奉宅邸三十年", "states": []}
    m = module_service.create_module(db, {
        "title": "状态模组", "rule_system": "coc",
        "scenes": [], "npcs": [npc], "clues": [], "triggers": triggers,
    })
    assert m.triggers == []
    event = next(e for e in m.events if e["id"] == "t1")
    assert any(
        eff.get("type") == "set_flag" and eff.get("flag") == "basement_flooded"
        for eff in event["effects"]
    )
    assert m.npcs[0]["attributes"]["INT"] == 70
    assert m.npcs[0]["background"] == "侍奉宅邸三十年"

    m2 = module_service.update_module(db, m.id, {
        "triggers": [{"id": "t2", "when": "另一条件", "set_flags": ["flag_x"]}],
    })
    assert m2.triggers == []
    assert any(e["id"] == "t2" for e in m2.events)


def test_npc_context_uses_background_and_resolved_state(db_factory):
    """NPC 自演上下文带生平，并按当前 flags 解析到当前样貌（暴露后敌对）。"""
    db = db_factory()
    npc = {
        "id": "butler", "name": "管家", "description": "老管家",
        "background": "侍奉宅邸三十年", "personality": "谦卑恭顺",
        "secrets": ["地下室的尸体是他埋的"], "initial_location": "hall",
        "states": [{"when": ["butler_exposed"], "personality": "撕下伪装，敌意毕露"}],
    }
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}],
        npcs=[npc], flags={"butler_exposed": True},
    )
    sysmsg = ctx.build_npc_context("butler", session, module, [])[0]["content"]
    assert "侍奉宅邸三十年" in sysmsg          # 生平进入 NPC 自演上下文
    assert "敌意毕露" in sysmsg                # 按 flag 解析到暴露后的态度
    assert "谦卑恭顺" not in sysmsg            # 旧态度被变体覆盖


# ---------- 附带缺口②：NPC 信息隔离 ----------

def test_add_event_stamps_current_scene(db_factory):
    """add_event 自动给事件打上当前场景戳。"""
    from app.services import session_service
    db = db_factory()
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}], npcs=[], flags={},
    )
    ev = session_service.add_event(db, session.id, "narration", "门厅里风声呜咽")
    assert ev.metadata_["scene_id"] == "hall"


def test_npc_only_sees_own_scene_events(db_factory):
    """NPC 只看到自己所在场景的事件，看不到别处场景发生的事；未打戳事件兼容放行。"""
    db = db_factory()
    npc = {"id": "butler", "name": "管家", "description": "管家", "personality": "谦卑",
           "initial_location": "hall"}
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"},
                    {"id": "basement", "name": "地下室", "description": "地下室"}],
        npcs=[npc], flags={},
    )
    here = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                    content="门厅事件A", actor_name="KP", metadata_={"scene_id": "hall"})
    elsewhere = EventLog(session_id=session.id, sequence_num=2, event_type="narration",
                         content="地下室秘闻B", actor_name="KP", metadata_={"scene_id": "basement"})
    untagged = EventLog(session_id=session.id, sequence_num=3, event_type="narration",
                        content="远古旁白C", actor_name="KP", metadata_={})
    msgs = ctx.build_npc_context("butler", session, module, [here, elsewhere, untagged])
    body = "\n".join(m["content"] for m in msgs if m["role"] != "system")
    assert "门厅事件A" in body          # 同场景可见
    assert "地下室秘闻B" not in body     # 别处场景被隔离
    assert "远古旁白C" in body          # 未打戳兼容放行


def test_kp_sees_npc_attributes_and_background(db_factory):
    """KP 的 NPC 列表带九维属性与生平（生平仅运行时给、开场剥离）。"""
    npc = {"id": "butler", "name": "管家", "description": "老管家", "personality": "谦卑",
           "background": "侍奉宅邸三十年", "attributes": {"STR": 50, "INT": 70},
           "initial_location": "hall"}
    # 运行时：能看到属性与生平
    db = db_factory()
    module, hero, session = _seed_stateful(
        db, scenes=[{"id": "hall", "name": "门厅", "description": "门厅"}], npcs=[npc], flags={},
    )
    ev = EventLog(session_id=session.id, sequence_num=1, event_type="narration",
                  content="进行中", actor_name="KP")
    sys_play = ctx.build_kp_context(session, module, hero, [ev])[0]["content"]
    assert "侍奉宅邸三十年" in sys_play         # 生平可见
    assert "STR" in sys_play and "70" in sys_play  # 九维属性可见
    # 开场：生平随 secrets 一同剥离，属性仍可给
    sys_open = ctx.build_kp_context(session, module, hero, [])[0]["content"]
    assert "侍奉宅邸三十年" not in sys_open


# ── NPC 性别（叙事这条路）─────────────────────────────────────
#
# 实测事故：「加布里埃尔·马卡里奥」在模组里写着「维托里奥的妻子」，KP 却把马卡里奥家的
# 姐妹一路叙述成了兄弟。出图那条路早就把 gender 递进去了
# （module_image_service.npc_portrait_material），叙事这条一直没有——_compact_npcs
# 只挑 id/name/description/personality 四个字段，性别根本没进上下文，模型只剩名字可猜。


def test_npc性别进上下文():
    out = ctx._compact_npcs([
        {"id": "npc_1", "name": "加布里埃尔·马卡里奥",
         "description": "维托里奥的妻子", "gender": "female"},
    ])
    assert "female" in out and "gender" in out


def test_没填性别就不注入这个键():
    """空值不占 token，也不给模型一个「未知」去发挥。"""
    out = ctx._compact_npcs([
        {"id": "npc_1", "name": "佐利先生", "description": "街角小贩"},
    ])
    assert "gender" not in out


def test_prompt交代性别缺失时怎么读():
    """存量模组的 gender 全是空的，只能靠 description 里的身份称谓——得说清楚，
    否则模型会去猜名字，而外文译名在中文里根本看不出性别。"""
    from app.ai.prompts.kp_system import KP_MODULE_DATA_SECTION

    head = KP_MODULE_DATA_SECTION[
        KP_MODULE_DATA_SECTION.index("### NPC 列表"):
        KP_MODULE_DATA_SECTION.index("{npcs_info}")
    ]
    assert "gender" in head
    assert "身份称谓" in head or "称谓" in head
    assert "不要按名字猜" in head


def test_解析schema按称呼判性别而不是按外观():
    """原措辞是「外观辨不出性别就留空」，把判据引向了长相——可「妻子」「小女儿」是身份
    关系，不是外观。整份鬼屋模组的 gender 因此全空。"""
    from app.services.module_service import PARSE_PROMPT_TEMPLATE as hint

    line = next(ln for ln in hint.splitlines() if '"gender"' in ln)
    assert "称呼" in line or "身份关系" in line
    assert "妻子" in line          # 给出具体判据，别只说「判断一下」
    assert "外文译名" in line or "别按" in line


def test_kp提示词强调先立画面与单人局统一用你():
    from app.ai.prompts.kp_system import KP_DICE_CONTINUATION_PROMPT, KP_SYSTEM_PROMPT

    assert "先立画面" in KP_SYSTEM_PROMPT
    assert "只写本轮的新变化" in KP_SYSTEM_PROMPT
    assert "单人局" in KP_SYSTEM_PROMPT and "绝不中途切换成「他/她」" in KP_SYSTEM_PROMPT
    assert "单人局" in KP_DICE_CONTINUATION_PROMPT and "绝不把玩家改称「他/她」" in KP_DICE_CONTINUATION_PROMPT
