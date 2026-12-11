"""chat_service 流式持久化与 opening 幂等的回归测试。

用临时文件 SQLite + monkeypatch 模拟断流，不依赖真实 LLM。
"""

import asyncio
import logging

from tests.wire import wires

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.models.base import Base
from app.models.character import Character
from app.models.event_log import EventLog  # noqa: F401 — 注册建表
from app.models.module import Module
from app.models.session import GameSession
from app.models.session_participant import SessionParticipant  # noqa: F401 — 注册建表
from app.services import chat_service, session_service, turn_orchestrator
from tests.text_commands import loop_from_stream_fake, run_text_commands


@pytest.fixture
def db_factory(tmp_path):
    engine = create_engine(
        f"sqlite:///{tmp_path / 'test.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


def _seed_session(db) -> str:
    module = Module(title="测试模组", rule_system="coc", npcs=[])
    char = Character(name="测试角色", rule_system="coc")
    db.add(module)
    db.add(char)
    db.flush()
    session = GameSession(
        module_id=module.id,
        player_character_id=char.id,
        status="active",
    )
    db.add(session)
    db.commit()
    return session.id


async def _collect(agen) -> list:
    return wires([chunk async for chunk in agen])


def _narrations(db_factory, session_id) -> list:
    return [
        e
        for e in session_service.get_session_events(db_factory(), session_id)
        if e.event_type == "narration"
    ]


class _FakeKP:
    def __init__(self, text):
        self.text = text

    async def narrate(self, messages):
        for ch in self.text:
            yield ch


def test_player_adjacent_quote_not_extracted():
    """玩家方角色附近的引号文本（KP 误代言/书写内容）不应被抽成对话气泡，
    也不应被错误地归给附近的模组 NPC——整段留在旁白里。"""
    text = (
        "失踪的萨沙·卡纳的帐篷扎在西面。"
        "约翰·卡特似乎想到了这一点，他开口道：“我们先去帐篷找线索吧。”"
    )
    npcs = [{"name": "萨沙·卡纳"}, {"name": "约翰·卡特", "is_player": True}]
    result = ["", "", []]
    chunks = asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == []  # 玩家方引号不抽取
    assert "萨沙·卡纳" not in speakers  # 也不会被错记到 NPC 头上
    assert not any('"npc_dialogue"' in c for c in chunks)


def test_narrative_colon_not_treated_as_speaker():
    """以冒号收尾的叙述句（「他指了指墙上的四个门：」）不能把名词短语当成说话人；
    台词应归给最近行动的 NPC（诺特），而非「墙上的四个门」。"""
    text = (
        "诺特站起身，从口袋里掏出一把小钥匙。"
        "他指了指墙上的四个门：“你们说去图书馆或档案馆——都可以。”"
    )
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert "墙上的四个门" not in speakers  # 名词短语不会被当成名字
    assert speakers == ["史蒂芬·诺特"]     # 归给最近行动的 NPC


def test_dialogue_after_paragraph_break_still_attributed():
    """台词另起一段时，前文主语（诺特）已被 flush 进 narration；说话人解析需基于
    narration+pending，否则会漏判说话人、台词被错留在旁白。"""
    text = (
        "诺特听完了你们的讨论，微微颔首，似乎对你们的谨慎态度表示赞许。"
        "他站起身，从口袋里掏出一把小钥匙，走到房间北墙边，打开柜子，"
        "翻了翻，找出几张纸，走回来递给亨利和约翰。\n\n"
        "“这是我从遗产律师那儿拿到的一些零散文件，里面有科比特当年的遗嘱摘要。”"
    )
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == ["史蒂芬·诺特"]  # 跨段落仍能归到诺特


def test_possessive_mention_not_attributed_as_speaker():
    """前文里「科比特的遗嘱执行人」是所有格（被谈论），其后的台词不能被归给科比特——
    复现：伊芙琳谈到『科比特的…』后，下一句台词被误署名成科比特。"""
    text = (
        "伊芙琳压低声音补充道：“我发现，科比特的遗嘱执行人与那座教堂有关。”她顿了顿。"
        "“真正的答案埋在那面墙的背后。”"
    )
    npcs = [{"name": "沃尔特·科比特"}, {"name": "伊芙琳·哈特", "is_player": True}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert "沃尔特·科比特" not in speakers  # 所有格提及不使其成为说话人


def test_matcher_npcs_includes_registered_improvised():
    """已登记的临场龙套（管理员）进归属名字表，垃圾名（她）与已转正的不重复。"""
    from app.models import GameSession
    module = Module(title="M", rule_system="coc", npcs=[{"id": "n1", "name": "沃尔特·科比特"}], scenes=[])
    gs = GameSession(
        module_id="m", player_character_id="p", status="active",
        world_state={"improvised_npcs": {
            "管理员": {"mentions": 4},
            "她": {"mentions": 1},                       # 垃圾名 → 不进表
            "玛格丽特修女": {"mentions": 2, "card": {"id": "improv_1", "name": "玛格丽特修女"}},  # 已转正
        }},
    )
    names = [n.get("name") for n in chat_service._matcher_npcs(module, [], gs)]
    assert "管理员" in names           # 登记龙套进表 → 其台词可正确归属，不被科比特劫走
    assert "她" not in names           # 垃圾名挡在表外
    assert names.count("玛格丽特修女") == 1  # 已转正的不因 improvised 再并一次


def test_narration_fragment_not_attributed_as_speaker():
    """旁白碎片/结构指称被当泛称说话人（「第七节：…」「但字距稍疏：…」）应被合理性校验挡掉。"""
    text = "他翻到卷宗的第七节：“此案所呈证词数次提及旧礼拜堂的仆人。”"
    npcs = [{"name": "沃尔特·科比特"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert "第七节" not in speakers and "翻到卷宗的第七节" not in speakers


def test_duplicate_dice_check_deduped(db_factory):
    """同 角色+技能+难度 的待投检定只挂一次、只弹一张投骰卡——修复分头行动下同一 plan 注入
    每个分组、多组各吐一条 [DICE_CHECK]、合并处理后重复弹卡的问题。"""
    db = db_factory()
    module = Module(title="M", rule_system="coc", npcs=[], scenes=[])
    pc = Character(
        name="伊芙琳·哈特", rule_system="coc", is_player=True,
        base_attributes={"INT": 75}, skills={}, system_data={},
    )
    db.add_all([module, pc])
    db.flush()
    gs = GameSession(module_id=module.id, player_character_id=pc.id, status="active", world_state={})
    db.add(gs)
    db.commit()

    kv = {"skill": "智力", "difficulty": "normal", "char": ""}  # 空 char → 主角（真人）
    c1, _, p1, _ = asyncio.run(chat_service._exec_dice_check(db, gs.id, gs, module, dict(kv), pc, []))
    c2, _, p2, _ = asyncio.run(chat_service._exec_dice_check(db, gs.id, gs, module, dict(kv), pc, []))

    assert p1 and p2  # 两次都收束本轮（suspend）
    req1 = [c for c in c1 if c.type == "check_request"]
    req2 = [c for c in c2 if c.type == "check_request"]
    assert len(req1) == 1 and len(req2) == 0  # 第一次弹卡；第二次去重、不再弹
    pending = (db.get(GameSession, gs.id).turn_state or {}).get("pending_checks") or {}
    assert len(pending) == 1  # 只挂了一个待投检定


def test_persist_error_notice_rolls_back_failed_transaction(db_factory):
    """上游唯一约束失败后，错误提示仍能回滚并落成 system 事件。"""
    db = db_factory()
    sid = _seed_session(db)
    db.add(EventLog(session_id=sid, sequence_num=1, event_type="action", content="已有事件"))
    db.commit()
    db.add(EventLog(session_id=sid, sequence_num=1, event_type="action", content="重复事件"))
    with pytest.raises(IntegrityError):
        db.commit()

    chat_service._persist_error_notice(db, sid, "（生成失败，请重试）")

    events = session_service.get_session_events(db_factory(), sid)
    assert any(e.event_type == "system" and e.content == "（生成失败，请重试）" for e in events)


def test_finish_generation_detaches_housekeeping(monkeypatch, db_factory):
    """done 先广播（玩家立即可操作），housekeeping（滚动摘要 + 幕后推演）转后台任务；
    下一次生成起步时 _drain_housekeeping 排干未完的收尾——world_state 写不并发。"""
    import app.database as database

    order: list[str] = []

    async def fake_summary(db, sid, llm):
        order.append("summary")

    async def fake_backstage(db, sid, llm):
        order.append("backstage")

    def fake_broadcast(sid, chunk):
        if chunk.type == "done":
            order.append("done")

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(chat_service, "_maybe_roll_story_summary", fake_summary)
    monkeypatch.setattr(chat_service, "_maybe_run_backstage", fake_backstage)
    monkeypatch.setattr(chat_service.room_hub, "broadcast", fake_broadcast)
    # 收尾会去取快模型；本例只验 done 与两项收尾的先后，给个哑对象即可
    # （不打桩就得依赖开发机上真配了可用模型，见 conftest.isolate_ai_settings）。
    monkeypatch.setattr(turn_orchestrator, "get_fast_llm", lambda: object())

    async def main():
        await chat_service._finish_generation(None, "sid", None)
        assert order[0] == "done"          # done 不等收尾、立即广播
        await chat_service._drain_housekeeping("sid")
        assert order == ["done", "summary", "backstage"]  # 排干后收尾已完整执行
        assert "sid" not in chat_service._housekeeping_tasks  # 排干即清位，不泄漏

    asyncio.run(main())


def test_progressive_verb_phrase_not_split_into_speaker():
    """「修女在回答"关闭井"的问题时」——"回答"不能被切成「修女在回」+「答」当说话人；
    "关闭井"是旁白复述的话题词，不是台词，整句留旁白。"""
    text = "当约翰抬眼观察时，修女在回答“关闭井”的问题时，左手几不可见地动了一下。"
    npcs = [{"name": "沃尔特·科比特"}]  # 修女是临场 NPC，不在名字表
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == []                       # 不抽任何台词
    assert "关闭井" in result[0]                 # 话题词留在旁白


def test_talked_about_npc_not_attributed_as_speaker():
    """说话人（临场修女，不在名字表）谈论模组 NPC 科比特时，台词不能被署名成科比特——
    被谈论者≠说话者。宁可留旁白，也不张冠李戴。"""
    text = (
        "科比特的名字在她口中反复出现。她压低声音："
        "“那份手抄本还在那栋房子里，科比特藏得很深，没人动过地下室。”\n她说完便沉默了。"
    )
    npcs = [{"name": "沃尔特·科比特"}, {"name": "伊芙琳·哈特", "is_player": True}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert "沃尔特·科比特" not in speakers        # 被谈论者不当说话人
    assert "科比特藏得很深" in result[0]          # 台词退回旁白，内容不丢


def test_prefix_speaker_label_not_duplicated_in_narration():
    """「史蒂芬·诺特：「台词」」抽成气泡后，前缀「史蒂芬·诺特：」不应再留在旁白里重复显示。"""
    text = "他顿了顿。史蒂芬·诺特：“他们在面包店打工，从不惹事。”"
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == ["史蒂芬·诺特"]          # 台词归到诺特
    assert "史蒂芬·诺特：" not in result[0]      # 前缀已从旁白抹掉，不重复
    assert "他顿了顿。" in result[0]


def test_long_speaker_name_prefix_fully_stripped():
    """长说话人名（超 6 字，如「加布里埃尔·马卡里奥：」）抽成气泡后，前缀应整体抹掉，
    不残留半截名字（「加布里埃」）在旁白里。"""
    text = (
        "她的声音压得极低，仿佛害怕被什么东西听见。\n\n"
        "加布里埃尔·马卡里奥：“不是……不是鬼魂。它古老。”"
    )
    npcs = [{"name": "加布里埃尔·马卡里奥"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert [n for n, _ in result[2]] == ["加布里埃尔·马卡里奥"]   # 全名归属
    assert "加布里埃" not in result[0]                          # 无半截名残留


def test_unnamed_passerby_prefix_gets_own_bubble_not_module_npc():
    """模组没写的路人开口时，必须归到路人自己名下，绝不能挂到最近一个模组 NPC 气泡上。"""
    text = (
        "诺特刚说完，面包房老板娘玛莎笑了笑：“几位要买面包吗？”"
    )
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == ["老板娘玛莎"]
    assert "史蒂芬·诺特" not in speakers
    assert "面包房老板娘玛莎笑了笑：" not in result[0]  # 前缀不重复显示


def test_quantified_generic_speaker_strips_quantifier_and_verb():
    """「一个护工低声说：」应归给「护工」，且旁白不残留「一个」或说话前缀。"""
    text = "一个护工低声说：“请稍等。”"
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result)
    ))
    assert [name for name, _ in result[2]] == ["护工"]
    assert "一个护工低声说：" not in result[0]
    assert "一个" not in result[0]


def test_last_speaker_released_after_paragraph_break():
    """上一位说话人不应跨段把后文（如另一场景读到的报纸短讯）吸成自己的台词。"""
    text = (
        "史蒂芬·诺特压低声音：“她说，特蕾莎在跟不存在的人说话。”\n\n"
        "亨利翻开那叠剪报，《波士顿环球报》上的一则短讯：“北区老宅传响，住户深夜报警”，"
        "配了一张模糊的照片。"
    )
    npcs = [{"name": "史蒂芬·诺特"}, {"name": "亨利·卡特", "is_player": True}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    speakers = [name for name, _ in result[2]]
    assert speakers == ["史蒂芬·诺特"]               # 只有诺特那句是台词
    assert "北区老宅传响" not in " ".join(t for _, t in result[2])  # 报纸短讯不被抽成台词
    assert "北区老宅传响" in result[0]               # 它留在旁白


def test_quoted_label_list_all_stay_in_narration():
    """一串书写标识引号（门牌列表）：首个被「铭牌：」判为书写后，相邻的同串引号一律
    留旁白——即便末项较长、附近又有 NPC 名（诺特），也不会被误抽成台词。"""
    text = (
        "诺特先生清了清嗓子，声音里带着一丝焦虑：他停顿了一下。\n\n"
        "他把信封放在书桌上。房间北墙有四扇门，门上的铭牌："
        "“波士顿环球报社”“中央图书馆”“市立档案馆”“科比特老宅——14号麦瑟街”。"
    )
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == []  # 门牌列表无一被抽成台词
    for label in ("波士顿环球报社", "中央图书馆", "市立档案馆", "科比特老宅——14号麦瑟街"):
        assert label in result[0]


def test_written_text_near_player_stays_in_narration():
    """书写/刻字内容（如笔记封面字母）即便用引号包裹，靠近玩家角色名时也留在旁白。"""
    text = (
        "詹姆斯·卡特弯下腰，从碎石堆里拾起那本手记。"
        "封面正中用烫金压着一行字母——“S. KANA · THEBES · 1915”。"
    )
    npcs = [{"name": "詹姆斯·卡特", "is_player": True}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == []  # 没有对话被抽取
    assert "S. KANA" in result[0]  # 字母留在旁白文本里


def test_fullwidth_bracket_command_tag_not_leaked():
    """模型用全角括号/漏冒号写指令（【SET_FLAG hint_x】）也应被当指令剔除，不泄漏进旁白。"""
    text = "她一字一顿地说完那句话。\n\n【SET_FLAG hint_leviticus_25_10】"
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result)
    ))
    assert "SET_FLAG" not in result[0] and "hint_leviticus" not in result[0]
    assert result[0].strip() == "她一字一顿地说完那句话。"


def test_blind_roll_result_not_leaked_to_narration():
    """暗投/暗骰的裁定结果（仅 KP 可见）若被模型误写进方括号，绝不能回吐进旁白。
    覆盖：半角/全角括号、结尾成败、暗骰 NPC 结果。"""
    text = (
        "你注视着加布里埃尔的双眼，试图捕捉更深的情绪。"
        "[暗投结束 - 伊芙琳·哈特·心理学检定 失败]"
        "她整个人像被掏空后又勉强拼凑起来。\n\n"
        "护士站在门边。【暗骰·护士·潜行 成功】她的脚步没有发出声响。"
    )
    npcs = [{"name": "加布里埃尔·马卡里奥"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    # 泄漏标记整体被丢弃：既无「暗投/暗骰」字样，也无「检定 失败/潜行 成功」成败
    assert "暗投" not in result[0] and "暗骰" not in result[0]
    assert "心理学检定" not in result[0] and "失败" not in result[0]
    assert "潜行" not in result[0] and "成功" not in result[0]
    # 正常叙述文字保留、不被误删
    assert "试图捕捉更深的情绪" in result[0]
    assert "勉强拼凑起来" in result[0]
    assert "脚步没有发出声响" in result[0]


def test_unknown_bracket_is_dropped_not_echoed(caplog):
    """认不出的括号一律丢弃，不能原样回吐给玩家。

    线上真实踩到过：模型给旁白结尾缀了一句 `[隐藏检定：未知]`（它想暗投心理学，
    却没写成 [DICE_CHECK]），玩家屏幕上就多出一行机器话。它既不是已知指令，
    也不含「暗投/暗骰」或「检定+成败」——两道旧闸都不沾，落进兜底分支被塞回旁白。
    错误写法枚举不完，只能反过来放行白名单。
    """
    text = (
        "他说这话时没有回头看你，声音顺着风送过来，听不出是提醒还是警告。\n"
        "[隐藏检定：未知]"
    )
    result = ["", "", [], [], []]
    with caplog.at_level(logging.WARNING):
        asyncio.run(_collect(
            chat_service._stream_narration_filtered(_FakeKP(text), [], result)
        ))
    assert "隐藏检定" not in result[0]
    assert "[" not in result[0] and "]" not in result[0]
    assert "听不出是提醒还是警告" in result[0]      # 正文一个字不少
    assert "认不出的括号" in caplog.text            # 丢了什么要留痕，别静悄悄地吞


def test_model_meta_commentary_bracket_is_dropped():
    """模型对系统说的话（自我修正之类）同样不该出现在玩家眼前。"""
    text = "[此前回应出现技术问题，现补充修正后的内容]\n\n门在身后合上，插销落下。"
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result)
    ))
    assert "技术问题" not in result[0]
    assert "门在身后合上" in result[0]


def test_unclosed_bracket_does_not_eat_narration():
    """只写了半个括号时，剩下的正文要原样还回来——宁可漏出半个括号，
    也不能把这一整段旁白吞掉，那才是玩家真正会察觉的损失。"""
    text = "长廊尽头的烛火忽明忽暗。[没写完的东西"
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result)
    ))
    assert "长廊尽头的烛火忽明忽暗" in result[0]
    assert "没写完的东西" in result[0]


def test_set_flag_regex_tolerant():
    """SET_FLAG 正则容忍漏写 flag=／冒号写成空格（全角括号在解析前已归一）。"""
    assert chat_service.SET_FLAG_RE.findall("[SET_FLAG: flag=basement_flooded]") == ["basement_flooded"]
    assert chat_service.SET_FLAG_RE.findall("[SET_FLAG hint_x]") == ["hint_x"]
    assert chat_service.SET_FLAG_RE.findall("[SET_FLAG:door_open]") == ["door_open"]


def test_resolve_scene_ref_id_or_name():
    """SCENE_CHANGE 的引用按 id 或场景名稳健解析；解析不到返回 None（不乱改当前场景）。"""
    mod = Module(title="t", rule_system="coc", scenes=[
        {"id": "scene_1", "name": "诺特的办公室"},
        {"id": "scene_2", "name": "圣玛丽疗养院"},
    ])
    r = chat_service._resolve_scene_ref
    assert r(mod, "scene_2") == "scene_2"        # 精确 id
    assert r(mod, "圣玛丽疗养院") == "scene_2"     # 精确名
    assert r(mod, "疗养院") == "scene_2"           # 名字互含（KP 写简称）
    assert r(mod, "不存在的地方") is None          # 解析不到 → None
    assert chat_service._scene_name(mod, "scene_1") == "诺特的办公室"


def test_say_marker_extracts_dialogue():
    """显式 [SAY] 标记把 NPC 台词抽成对话（局部名归一到全名）。"""
    text = "托马斯·金博尔露出和蔼的微笑。[SAY: who=托马斯]下午好，年轻人。[/SAY]他望向门口。"
    npcs = [{"name": "托马斯·金博尔"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == [("托马斯·金博尔", "下午好，年轻人。")], result[2]
    assert "[SAY" not in result[0] and "[/SAY]" not in result[0]  # 标记不入旁白
    assert "望向门口" in result[0]


def test_leaked_dialogue_extracted_with_dup_prefix_and_role():
    """漏进旁白的『名字：\\n名字（身份）：「台词」』(重复前缀+身份) → 抽成对话 mark、清掉重复前缀。"""
    narr = "他张了张嘴，声音压得极低。京山人吉：\n京山人吉（乘务员）：“它……是死的吗？”\n\n龙牙没有回答。"
    new_narr, marks = chat_service._extract_leaked_dialogue(narr, [], party_names=set())
    assert "京山人吉：" not in new_narr and "是死的吗" not in new_narr   # 台词与重复前缀都清掉
    assert "声音压得极低。" in new_narr and "龙牙没有回答" in new_narr    # 旁白其余保留
    assert marks == [(marks[0][0], "京山人吉", "它……是死的吗？")]
    assert new_narr[marks[0][0]:marks[0][0] + 2] == "\n\n"              # 插在删除点


def test_leaked_dialogue_sign_label_not_extracted():
    """招牌/标识『牌子：「禁止入内」』无身份、无重复前缀 → 弱信号，不抽、留旁白。"""
    narr = "门上钉着块牌子：“禁止入内”。"
    new_narr, marks = chat_service._extract_leaked_dialogue(narr, [], party_names=set())
    assert new_narr == narr and not marks


def test_leaked_dialogue_role_tag_alone_extracted():
    """仅带身份标注(无重复前缀)也是强信号 → 抽。"""
    narr = "医生（急诊）：“他撑不过今晚。”"
    _, marks = chat_service._extract_leaked_dialogue(narr, [], party_names=set())
    assert marks and marks[0][1] == "医生" and marks[0][2] == "他撑不过今晚。"


def test_leaked_dialogue_party_name_never_extracted():
    """玩家党名即便带身份也绝不抽(不替玩家/队友发声)。"""
    narr = "江户川龙牙（侦探）：“交给我。”"
    new_narr, marks = chat_service._extract_leaked_dialogue(narr, [], party_names={"江户川龙牙"})
    assert new_narr == narr and not marks


def test_leaked_dialogue_known_npc_name_is_dropped_not_extracted():
    """署名是本局 NPC → 旧同步兜底不能把它交给 KP 落库；宁可丢句，也不代言。"""
    narr = "他低头看了看掌心。\n\n香澄澪：“这座山，以前是有人住的。”\n\n风从窗洞钻进来。"
    new_narr, marks = chat_service._extract_leaked_dialogue(
        narr, [], party_names=set(), npc_names={"香澄澪"})
    assert marks == []
    assert "香澄澪：" not in new_narr and "以前是有人住的" not in new_narr
    assert "风从窗洞钻进来" in new_narr


def test_leaked_dialogue_narration_fragment_never_mistaken_for_speaker():
    """『他声音压得很低：「…」』的『声音压得很低』不是 NPC 名 → 不抽（放宽门槛最怕的误伤）。"""
    narr = "他声音压得很低：“别答应它。”"
    new_narr, marks = chat_service._extract_leaked_dialogue(
        narr, [], party_names=set(), npc_names={"香澄澪"})
    assert new_narr == narr and not marks


def test_leaked_dialogue_keeps_nested_inner_quotes_whole():
    """台词里嵌 『…』 时整句抽出，不在内层引号处截断、也不给旁白留残渣。"""
    narr = "香澄澪（学生）：“石板上刻着『愿献，祈愈』。我想了十年。”"
    new_narr, marks = chat_service._extract_leaked_dialogue(
        narr, [], party_names=set(), npc_names=set())
    assert marks[0][2] == "石板上刻着『愿献，祈愈』。我想了十年。"
    assert new_narr.strip() == ""


def test_leaked_dialogue_shifts_existing_marks():
    """抽取删除旁白片段后，既有对话 mark 的偏移随之前移。"""
    narr = "AAAA医生（急诊）：“撑不住了。”BBBB"
    b_off = narr.index("BBBB")
    new_narr, marks = chat_service._extract_leaked_dialogue(
        narr, [(b_off, "护士", "好的")], party_names=set())
    nurse = [m for m in marks if m[1] == "护士"][0]
    assert new_narr[nurse[0]:nurse[0] + 4] == "BBBB"                    # 偏移前移到新旁白 BBBB 处


def test_unnamed_npc_via_say():
    """无名 NPC（护工）用其身份作 who，归到该身份，不混入有名 NPC。"""
    npcs = [{"name": "史蒂芬·诺特"}]
    text = (
        "[SAY: who=史蒂芬·诺特]你们去疗养院吧。[/SAY]\n\n"
        "一位路过的护工迎上来。[SAY: who=护工]您是来找海恩斯院长的吧？[/SAY]"
    )
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert [n for n, _ in result[2]] == ["史蒂芬·诺特", "护工"], result[2]


def test_bare_quotes_never_extracted():
    """普通引号（被提及的词/门牌标识/书写内容）一律留旁白，绝不抽成对话气泡。"""
    npcs = [{"name": "维托里奥·马卡里奥"}, {"name": "史蒂芬·诺特"}]
    text = (
        "前租户——马卡里奥一家——卷入悲剧。诺特先生听到“考古发现”这个词时皱了皱眉。\n\n"
        "门上贴着褪色的字牌——“恢复名誉”、“波士顿环球报社”。照片角落写着“1899年”。"
    )
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == [], result[2]            # 无任何引号被错抽成对话
    for kw in ("考古发现", "恢复名誉", "1899年"):
        assert kw in result[0]                   # 都留在旁白


def test_kp_self_declared_group_is_ignored(db_factory):
    """KP 自己打的 [GROUP] 只剥标记、不采纳分组——分组是确定性状态，轮不到它宣布。

    回归《鬼屋》那一局：全队都在街区，KP 从历史里几句「我们分头吧」推断队伍已分开，
    自行标出一个模组里不存在的「诺特的事务所」组，整轮只演那一组；系统判定的是单场景、
    只跑一次生成，于是同轮另外三人的行动与一次侦查检定再没有下文。
    """
    npcs = [{"name": "护工"}]
    text = (
        "[GROUP: scene=档案馆]亨利在档案馆翻查旧卷宗，灰尘扑面。\n\n"
        "[GROUP: scene=疗养院]莫妮卡走进疗养院走廊。[SAY: who=护工]您找海恩斯院长？[/SAY]"
    )
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    import json as _json
    evs = session_service.get_session_events(db_factory(), session_id)
    groups = [(_json.loads(e.metadata_ or "{}") if isinstance(e.metadata_, str) else (e.metadata_ or {})).get("group") for e in evs]
    # 分组一律不采纳（真分头时由后端按 party_locations 注入，见下一个用例）……
    assert all(g is None for g in groups)
    # ……但标记本身仍要从旁白里剥干净，别漏到玩家眼前
    assert all("[GROUP" not in (e.content or "") for e in evs)
    assert any("亨利在档案馆翻查旧卷宗" in (e.content or "") for e in evs)
    assert any("莫妮卡走进疗养院走廊" in (e.content or "") for e in evs)


def test_group_label_tags_all_output(db_factory):
    """分头行动按组生成：group_label 给定时，整段产物（流式 + 落库）确定性归入该组，
    不依赖模型自觉打 [GROUP]。"""
    import json as _json
    npcs = [{"name": "管理员"}]
    text = "约翰推开图书馆厚重的门，翻查旧报。[SAY: who=管理员]这边请。[/SAY]"
    result = ["", "", [], [], []]
    chunks = asyncio.run(_collect(
        chat_service._stream_narration_filtered(
            _FakeKP(text), [], result, npcs=npcs, group_label="图书馆",
        )
    ))
    payloads = [_json.loads(c[len("data: "):]) for c in chunks]
    assert payloads and all(
        p.get("metadata", {}).get("group") == "图书馆"
        for p in payloads if p["type"] in ("narration", "npc_dialogue")
    )
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    evs = session_service.get_session_events(db_factory(), session_id)
    groups = [
        (_json.loads(e.metadata_) if isinstance(e.metadata_, str) else (e.metadata_ or {})).get("group")
        for e in evs
    ]
    assert groups and all(g == "图书馆" for g in groups)


def test_closing_quote_not_orphaned_into_narration():
    """KP 写『台词……\\n”』（闭引号另起一行）+ 说话人歧义（多个 NPC 主语）时，
    未抽成气泡的引号片段留旁白，闭引号不得孤立成行（用户报的「双引号被分到旁白」）。"""
    raw = (
        "护士催促着离开。维托里奥的身体一颤，一把将册子塞进伊芙琳手里。"
        "“拿去……但也许你……\n”"
        "\n\n他的声音压得极低："
        "“那句话在册子背面。\n”"
        "\n\n维托里奥重新缩回了姿态。"
    )
    npcs = [{"name": "护士"}, {"name": "维托里奥·马卡里奥"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(raw), [], result, npcs=npcs)
    ))
    orphan_lines = [ln for ln in result[0].split("\n") if ln.strip() in ("”", "“")]
    assert orphan_lines == []  # 没有孤立引号行
    # 引号片段仍以「贴合的引号对」形式留在旁白里，可读
    assert "“拿去……但也许你……”" in result[0]
    assert "”\n" not in result[0].replace("”\n\n", "")  # 闭引号后除段落分隔外不单独跟换行


def test_narr_quote_span_strips_adjacent_newlines():
    """_narr_quote_span：剥掉贴着开/闭引号的换行，保留台词内部换行。"""
    assert chat_service._narr_quote_span("“", "台词……\n", "”") == "“台词……”"
    assert chat_service._narr_quote_span("“", "\n台词", "”") == "“台词”"
    assert chat_service._narr_quote_span("“", "第一句\n第二句", "”") == "“第一句\n第二句”"


def test_say_wrapping_quotes_stripped_and_close_not_orphaned(db_factory):
    """[SAY] 内套了引号、闭引号写在 [/SAY] 之外（KP 常见坏习惯）→ 气泡去掉包裹引号，
    落库后旁白里不留孤立的闭引号（用户报的「双引号被分到旁白中」）。"""
    raw = "维托里奥抬起头：[SAY: who=维托里奥·马卡里奥]“拿去……但也许你……[/SAY]\n”\n\n他垂下了目光。"
    npcs = [{"name": "维托里奥·马卡里奥"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(raw), [], result, npcs=npcs)
    ))
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    evs = session_service.get_session_events(db_factory(), session_id)
    dlg = [e for e in evs if e.event_type == "dialogue"]
    assert dlg and dlg[0].content == "拿去……但也许你……"  # 气泡不含包裹引号
    # 旁白里没有孤立引号行
    for e in evs:
        if e.event_type == "narration":
            assert all(ln.strip() not in ("”", "“") for ln in (e.content or "").split("\n"))


def test_orphan_quote_line_stripped_preserves_dialogue_offsets(db_factory):
    """孤立引号行剥除后，其后的对话 mark 偏移同步前移。"""
    narration = "他开口了：\n”\n\n她点了点头。"
    marks = [(len(narration), "护士", "好的")]
    result = ["", "", [], marks, []]
    result[0] = narration
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    evs = session_service.get_session_events(db_factory(), session_id)
    ordered = [(e.event_type, e.content) for e in evs if e.event_type in ("narration", "dialogue")]
    assert not any(ln.strip() == "”" for e in evs for ln in (e.content or "").split("\n"))
    assert ("dialogue", "好的") in ordered


def test_fake_check_result_line_stripped_on_persist(db_factory):
    """KP 把机检结果行误写进旁白（未发 [DICE_CHECK]）→ 落库前剥除，不留伪造结果。"""
    result = ["", "", [], [], []]
    result[0] = (
        "伊芙琳·哈特的话术 检定（normal）：困难成功 (10 ≤ 60)\n"
        "你压低声音说出那番话时，维托里奥的脸微微抬了起来。"
    )
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    narrs = _narrations(db_factory, session_id)
    text = "".join(e.content or "" for e in narrs)
    assert "检定（normal）" not in text and "困难成功" not in text
    assert "你压低声音说出那番话时" in text  # 其余叙事保留


def test_fake_check_strip_keeps_dialogue_offsets(db_factory):
    """剥除机检行后，其后的对话 mark 偏移同步前移，交错顺序不错位。"""
    narration = (
        "X 检定（hard）：失败 (99 > 20)\n"
        "他抬起头，喃喃自语。"
    )
    marks = [(len(narration), "维托里奥·马卡里奥", "容器")]
    result = ["", "", [], marks, []]
    result[0] = narration
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    evs = session_service.get_session_events(db_factory(), session_id)
    # 机检行没了；旁白（他抬起头…）在前、对话（容器）在后，顺序正确
    assert not any("检定（hard）" in (e.content or "") for e in evs)
    ordered = [(e.event_type, e.content) for e in evs if e.event_type in ("narration", "dialogue")]
    assert ordered == [("narration", "他抬起头，喃喃自语。"), ("dialogue", "容器")]


def test_normal_narration_with_check_word_not_stripped(db_factory):
    """正常叙事里出现『检定』但非机检格式（无难度括号+成败连写）→ 不误删。"""
    result = ["", "", [], [], []]
    result[0] = "这是一次艰难的检定：成功与否，全看运气。他深吸一口气。"
    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)
    text = "".join(e.content or "" for e in _narrations(db_factory, session_id))
    assert "这是一次艰难的检定" in text


def test_split_focus_prompt_forbids_acting_for_members():
    """分头聚焦提示词必须禁止 KP 替该场景成员（玩家角色）说话/行动，只叙述场景与 NPC 反应。"""
    p = chat_service.SPLIT_FOCUS_PROMPT.format(label="疗养院", members="莫妮卡")
    assert "绝不替" in p and ("说话" in p and "行动" in p)
    assert "玩家角色" in p


def test_location_groups_by_actual_scene(db_factory):
    """按每人真实所在场景归并：全队同处不分头；有人 travel 到别处则分头，同场景合一列。"""
    db = db_factory()
    module = Module(
        title="M", rule_system="coc", npcs=[],
        scenes=[{"id": "scene_office", "title": "事务所"},
                {"id": "scene_lib", "title": "中央图书馆"}],
    )
    pc = Character(name="莫妮卡·卡佩尔", rule_system="coc")
    t1 = Character(name="亨利·卡特", rule_system="coc")
    t2 = Character(name="约翰·卡特", rule_system="coc")
    db.add_all([module, pc, t1, t2]); db.flush()
    sess = GameSession(module_id=module.id, player_character_id=pc.id, status="active",
                       current_scene_id="scene_office", world_state={})
    db.add(sess); db.commit()

    # 全队默认同处「事务所」→ 不分头（1 组）
    g0 = chat_service._location_groups(sess, module, pc, [t1, t2])
    assert len(g0) == 1 and g0[0]["label"] == "事务所"

    # 亨利 travel 到图书馆 → 2 个场景，分头；约翰仍与玩家同处
    session_service.set_char_location(db, sess.id, t1.id, "scene_lib")
    sess = db.get(GameSession, sess.id)
    g1 = chat_service._location_groups(sess, module, pc, [t1, t2])
    by = {x["label"]: set(x["members"]) for x in g1}
    assert by == {"事务所": {"莫妮卡·卡佩尔", "约翰·卡特"}, "中央图书馆": {"亨利·卡特"}}
    assert g1[0]["label"] == "事务所"  # 玩家所在列在前


def test_tag_turn_events_by_group(db_factory):
    """本回合各角色的行动/对话/掷骰按其所在分组补打 group 标签（玩家行动随场景列同列）。"""
    db = db_factory()
    session_id = _seed_session(db)
    e_player = session_service.add_event(db, session_id, "action", "我走进疗养院", actor_name="莫妮卡·卡佩尔")
    e_henry = session_service.add_event(db, session_id, "dialogue", "亨利问管理员", actor_name="亨利·卡特")
    e_dice = session_service.add_event(db, session_id, "dice", "亨利·卡特｜图书馆使用 检定：失败", actor_name="系统")
    groups = [
        {"label": "疗养院", "members": ["莫妮卡·卡佩尔"]},
        {"label": "档案馆", "members": ["亨利·卡特"]},
    ]
    chat_service._tag_turn_events_by_group(db, [e_player, e_henry, e_dice], groups)
    by_id = {e.id: (e.metadata_ or {}).get("group")
             for e in session_service.get_session_events(db_factory(), session_id)}
    assert by_id[e_player.id] == "疗养院"
    assert by_id[e_henry.id] == "档案馆"
    assert by_id[e_dice.id] == "档案馆"  # 掷骰按内容领头角色名归组


def test_written_card_text_with_markdown_not_extracted():
    """书写内容前夹着 markdown 标记（写着：> **「…」**）时仍判为书写、不抽成台词。"""
    text = "亨利抽出一张卡片，上面写着：> **「特里蒙特地产信托公司——成立于1903年」**"
    npcs = [{"name": "沃尔特·科比特"}]
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == []  # 卡片书写内容不被当成对话


def test_parse_team_decision_accepts_travel():
    """队友决策解析：新增 travel 动作与 target 字段。"""
    d = chat_service._parse_team_decision(
        '{"action":"travel","content":"我去图书馆查查","target":"中央图书馆"}')
    assert d and d["action"] == "travel" and d["target"] == "中央图书馆"
    # 普通动作仍照常
    d2 = chat_service._parse_team_decision('{"action":"speak","content":"我同意"}')
    assert d2["action"] == "speak" and d2["target"] == ""
    # 未知动作仍被拒
    assert chat_service._parse_team_decision('{"action":"fly","content":"x"}') is None


def test_skill_names_from_dict_and_system_data():
    c1 = Character(name="a", rule_system="coc", skills={"心理学": 65})
    assert "心理学" in chat_service._skill_names(c1)
    c2 = Character(name="b", rule_system="coc", system_data={"skills": {"侦查": 60}})
    assert "侦查" in chat_service._skill_names(c2)


def test_combat_declaration_bypasses_check_request_router():
    """截图中的明确攻击宣言必须进入 TurnPlan，不能被普通技能检定分诊提前截走。"""
    assert chat_service._looks_like_combat_declaration("我冲上去捏紧指虎攻击那只循声者")
    assert chat_service._looks_like_combat_declaration("我拔枪向怪物射击")
    assert not chat_service._looks_like_combat_declaration("我用侦查看看书桌暗格")
    assert not chat_service._looks_like_combat_declaration("我警告他不要攻击我们")


def test_check_request_generation_includes_intent(db_factory, monkeypatch):
    """/check 申请检定时，玩家顺带说明的目标要真正进到 KP 的裁定提示词里——否则场景里同时
    有多条线索/多个可疑点时，KP 光看技能名猜不出玩家的具体目标。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_run_kp_turn(db, session_id, game_session, module, player_char, party_others, user_prompt, **kwargs):
        captured["prompt"] = user_prompt
        captured["requested_check"] = kwargs.get("requested_check")

    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_run_kp_turn)

    db = db_factory()
    session_id = _seed_session(db)
    actor_id = db.get(GameSession, session_id).player_character_id

    asyncio.run(chat_service.run_check_request_generation(session_id, actor_id, "侦查", "搜查书桌暗格"))

    assert "搜查书桌暗格" in captured["prompt"]
    assert "侦查" in captured["prompt"]


def test_check_request_generation_without_intent_prompts_kp_to_infer(db_factory, monkeypatch):
    """不带 intent 时（旧客户端未传/未填写），提示词要明确要求 KP 自行结合情境判断，而非留空。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_run_kp_turn(db, session_id, game_session, module, player_char, party_others, user_prompt, **kwargs):
        captured["prompt"] = user_prompt
        captured["requested_check"] = kwargs.get("requested_check")

    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_run_kp_turn)

    db = db_factory()
    session_id = _seed_session(db)
    actor_id = db.get(GameSession, session_id).player_character_id

    asyncio.run(chat_service.run_check_request_generation(session_id, actor_id, "侦查"))

    assert "结合当前情境自行判断意图" in captured["prompt"]


def test_generation_check_intent_detection_forwards_player_text(db_factory, monkeypatch):
    """聊天框自由文本里的检定申请（「我用侦查看看书桌暗格」）不再被 CHECK_REQUEST_PROMPT 劫持：
    整份计划进主 KP Loop，点名的技能并入 plan.check 作硬约束（mandated）。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan(
            player_check_request="侦查", npc_policy={"speakers": ["管家"]},
        )

    async def fake_run_kp_turn(*args, **kw):
        captured["hijacked"] = True

    async def fake_run_generation(db, session_id, game_session, module, player_char, events, **kw):
        captured["plan"] = kw.get("plan")

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_planner)
    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_run_kp_turn)
    monkeypatch.setattr(chat_service, "_run_generation", fake_run_generation)

    db = db_factory()
    session_id = _seed_session(db)
    actor_id = db.get(GameSession, session_id).player_character_id
    session_service.add_event(
        db, session_id, "action", "我用侦查看看书桌暗格，顺便问管家钥匙在哪",
        actor_id=actor_id, actor_name="测试角色",
    )

    asyncio.run(chat_service.run_chat_generation(session_id))

    assert "hijacked" not in captured
    plan = captured["plan"]
    assert plan.requires_check and plan.check.skill == "侦查"
    assert plan.check.authority == "mandated"
    # 复合行动的其余裁定（NPC 接话）原样保留
    assert plan.npc_policy.speakers == ["管家"]


def test_stashed_check_request_routes_without_planner(db_factory, monkeypatch):
    """暂存式申请（技能页点出来的）：planner 没认出检定时，仍要据 check_request 元数据
    确定性走检定裁定——否则玩家点的那一下会被当成普通叙事顺过去。

    同时这一轮里还有玩家的台词，队友要像常规回合那样接话（不能从申请一路哑到投骰之后）。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan()      # planner 没认出这是一次检定申请

    async def fake_run_kp_turn(
        db, session_id, game_session, module, player_char, party_others, user_prompt, **kw,
    ):
        captured["prompt"] = user_prompt
        captured["then_team_turn"] = kw.get("then_team_turn")

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_planner)
    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_run_kp_turn)

    db = db_factory()
    session_id = _seed_session(db)
    actor_id = db.get(GameSession, session_id).player_character_id
    session_service.add_event(
        db, session_id, "dialogue", "这份报纸不对劲。",
        actor_id=actor_id, actor_name="测试角色",
    )
    session_service.add_event(
        db, session_id, "action", "（申请「侦查」检定：报纸的日期）",
        actor_id=actor_id, actor_name="测试角色",
        metadata={"check_request": True, "skill": "侦查", "intent": "报纸的日期"},
    )

    asyncio.run(chat_service.run_chat_generation(session_id))

    assert "侦查" in captured["prompt"]
    assert "这份报纸不对劲" in captured["prompt"]      # 同轮台词一并进裁定上下文
    # 走了「带队友回合」的分支（本用例没有 AI 队友，故取到的是空列表而非 None）
    assert captured["then_team_turn"] is not None


def test_persisted_order_interleaves_narration_and_dialogue(db_factory):
    """落库要保留「旁白/对话交错」的原始顺序（与流式渲染一致），而非旁白全在前、对话全在后。"""
    npcs = [{"name": "史蒂芬·诺特"}]
    text = (
        "诺特先生走上前来。[SAY: who=史蒂芬·诺特]万幸你们来了。[/SAY]"
        "他压低声音，凑近了些。[SAY: who=史蒂芬·诺特]房子就在彻斯特街。[/SAY]"
        "他递来一把铜钥匙。"
    )
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))

    db = db_factory()
    session_id = _seed_session(db)
    chat_service._persist_narration(db, session_id, result)

    evs = session_service.get_session_events(db_factory(), session_id)
    kinds = [e.event_type for e in evs]
    # 交错：旁白 → 对话 → 旁白 → 对话 → 旁白（而非 narration*1 + dialogue*2）
    assert kinds == ["narration", "dialogue", "narration", "dialogue", "narration"]
    assert [e.actor_name for e in evs if e.event_type == "dialogue"] == ["史蒂芬·诺特", "史蒂芬·诺特"]


def test_split_speech_action_quote_convention():
    """引号约定：引号内=台词(dialogue)，引号外=行动(action)，保序；无引号整条按行动。"""
    f = chat_service.split_speech_action
    assert f("我走近向导，“附近有水源吗？”") == [
        ("action", "我走近向导"), ("dialogue", "附近有水源吗？"),
    ]
    assert f("「你好，金博尔先生」") == [("dialogue", "你好，金博尔先生")]
    assert f("我仔细搜索房间") == [("action", "我仔细搜索房间")]
    assert f('"Hello" 然后我后退一步') == [
        ("dialogue", "Hello"), ("action", "然后我后退一步"),
    ]
    assert f("   ") == []


def test_multiparagraph_narration_with_npcs_does_not_crash():
    """旁白含段落分隔 \\n\\n 且模组有 NPC 时，段落缓冲分支会遍历 npc_matchers（3 元组）。
    曾因该分支用 2 元组解包导致 ValueError，让整段生成崩溃、前端收不到开场白。"""
    text = "第一段旁白内容。\n\n第二段旁白内容，继续描述场景。\n\n第三段，收束。"
    npcs = [{"name": "老向导"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert "第一段旁白内容" in result[0]
    assert "第三段" in result[0]


def test_module_intro_card_from_metadata(db_factory):
    """背景导语卡：取模组公开元信息（类型/年代/地区/难度/人数）+ 一句话前提，落成 system 事件。"""
    db = db_factory()
    module = Module(
        title="常暗之箱", rule_system="coc", npcs=[],
        description="在末班电车上醒来，发现身处诡异空间，必须寻找出路。",
        world_setting={"tone": "恐怖、悬疑", "era": "现代", "region": "日本",
                       "difficulty": "普通", "player_count": "2-3"},
    )
    char = Character(name="测试角色", rule_system="coc")
    db.add(module); db.add(char); db.flush()
    session = GameSession(module_id=module.id, player_character_id=char.id, status="active")
    db.add(session); db.commit()

    chunk = chat_service._persist_module_intro(db, session.id, module)
    assert chunk is not None
    evs = session_service.get_session_events(db_factory(), session.id)
    intro = [e for e in evs if (e.metadata_ or {}).get("kind") == "module_intro"]
    assert len(intro) == 1
    md = intro[0].metadata_
    assert md["title"] == "常暗之箱"
    assert md["meta"] == "恐怖、悬疑 · 现代 · 日本 · 难度 普通 · 建议 2-3 人"
    assert "末班电车" in intro[0].content


def _patch_runtime(monkeypatch, db_factory):
    """把 chat_service 的运行期依赖换成测试可控的桩。"""
    import app.database as database
    from app.services.room_hub import room_hub

    monkeypatch.setattr(database, "SessionLocal", db_factory)
    monkeypatch.setattr(chat_service, "get_llm", lambda: None)
    monkeypatch.setattr(chat_service, "get_fast_llm", lambda: None)
    monkeypatch.setattr(room_hub, "broadcast", lambda *a, **k: None)


def test_generation_saves_on_interrupt(db_factory, monkeypatch):
    """流式被取消（硬取消生成 task）时，已生成内容仍应落库。"""
    _patch_runtime(monkeypatch, db_factory)

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        result[0] = "KP 刚说到一半"
        yield chat_service._make_chunk("narration", "KP 刚说到一半", actor_name="KP")
        raise asyncio.CancelledError()

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    session_service.add_event(db, session_id, "dialogue", "我环顾四周", actor_name="玩家")

    # run_chat_generation 内部吞掉 CancelledError，但叙事应已在 finally 落库
    asyncio.run(chat_service.run_chat_generation(session_id))

    narrations = _narrations(db_factory, session_id)
    assert len(narrations) == 1
    assert narrations[0].content == "KP 刚说到一半"


def test_opening_saves_partial_on_stream_error(db_factory, monkeypatch):
    """开场流式中途报错（供应商抖动断流）时，已生成片段应落库，避免客户端 resync 后聊天清空。"""
    _patch_runtime(monkeypatch, db_factory)

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        result[0] = "雾气弥漫的码头，远处传来"
        yield chat_service._make_chunk("narration", "雾气弥漫的码头，远处传来", actor_name="KP")
        raise RuntimeError("provider stream dropped")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    # 不应抛出（run_opening_generation 吞异常并落库提示）
    asyncio.run(chat_service.run_opening_generation(session_id))

    # 已生成的开场片段落库（非空，绝不丢成空历史）
    narrations = _narrations(db_factory, session_id)
    assert len(narrations) == 1
    assert narrations[0].content == "雾气弥漫的码头，远处传来"
    # 同时落了一条系统提示，供 resync 后仍可见
    systems = [e for e in session_service.get_session_events(db_factory(), session_id) if e.event_type == "system"]
    assert any("中断" in (e.content or "") for e in systems)


def test_combat_aftermath_runs_kp_and_clears_result(db_factory, monkeypatch):
    """战斗结束后主动生成余波：读 combat_result 跑一轮 KP（喂余波提示），读一次即清。"""
    _patch_runtime(monkeypatch, db_factory)
    seen = {}

    async def fake_kp_turn(db, session_id, gs, module, pc, party, prompt, **kw):
        seen["prompt"] = prompt

    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_kp_turn)

    db = db_factory()
    session_id = _seed_session(db)
    gs = db.get(GameSession, session_id)
    gs.world_state = {"combat_result": {"outcome": "players_win", "rounds": 2,
                                        "casualties": [{"name": "打手", "status": "dead"}], "hp_after": {}}}
    db.commit()

    asyncio.run(chat_service.run_combat_aftermath_generation(session_id))

    assert seen.get("prompt") == chat_service.COMBAT_AFTERMATH_PROMPT   # 喂了余波提示
    after = (db_factory().get(GameSession, session_id).world_state or {})
    assert "combat_result" not in after                                # 读一次即清


def test_combat_aftermath_noop_without_result(db_factory, monkeypatch):
    """没有 combat_result（未发生战斗/已被消费）→ 不跑 KP，安静收场。"""
    _patch_runtime(monkeypatch, db_factory)
    calls = {"n": 0}

    async def fake_kp_turn(*a, **k):
        calls["n"] += 1

    monkeypatch.setattr(chat_service, "_run_kp_turn", fake_kp_turn)
    db = db_factory()
    session_id = _seed_session(db)   # world_state 无 combat_result
    asyncio.run(chat_service.run_combat_aftermath_generation(session_id))
    assert calls["n"] == 0


def test_schedule_aftermath_detects_combat_and_chase_end(monkeypatch):
    """combat/chase 端点：本次行动使战斗或追逐结束（chunks 含 combat_end/chase_end）→ 调度余波；否则不。"""
    from app.api import combat as combat_api

    scheduled = []

    class _GM:
        def is_generating(self, sid):
            return False

        def start(self, sid, coro, prelude=None):
            coro.close()          # 关掉协程避免「未 await」警告
            scheduled.append(sid)

    monkeypatch.setattr("app.services.generation_manager.generation_manager", _GM())

    combat_api._schedule_aftermath_if_ended(
        "s1", ['data: {"type": "combat_end", "content": "战斗结束"}\n\n'])
    combat_api._schedule_aftermath_if_ended(
        "s2", ['data: {"type": "chase_end", "content": "追逐结束"}\n\n'])   # 追逐也触发
    combat_api._schedule_aftermath_if_ended(
        "s3", ['data: {"type": "dice", "content": "命中"}\n\n'])   # 无结束标记 → 不调度
    assert scheduled == ["s1", "s2"]


def test_generation_saves_once_on_success(db_factory, monkeypatch):
    """正常完成时落库一次且不重复。"""
    _patch_runtime(monkeypatch, db_factory)

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        result[0] = "完整的开场叙事"
        yield chat_service._make_chunk("narration", "完整的开场叙事", actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    asyncio.run(chat_service.run_opening_generation(session_id))

    narrations = _narrations(db_factory, session_id)
    assert len(narrations) == 1
    assert narrations[0].content == "完整的开场叙事"


def test_generation_injects_turn_plan(db_factory, monkeypatch):
    """常规 KP 生成前应先运行回合规划器，并把裁定计划注入 KP 上下文。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_run_turn_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan(
            turn_kind="investigate",
            player_intent="搜查书桌",
            requires_check=True,
            check=chat_service.turn_planner.CheckPlan(skill="侦查"),
            safety=chat_service.turn_planner.SafetyPolicy(do_not_reveal=["管家的秘密"]),
        )

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        captured["messages"] = messages
        result[0] = "你开始检查书桌。"
        yield chat_service._make_chunk("narration", "你开始检查书桌。", actor_name="KP")

    async def fake_process(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_run_turn_planner)
    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)
    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    session_service.add_event(db, session_id, "action", "我搜查书桌", actor_name="测试角色")

    asyncio.run(chat_service.run_chat_generation(session_id))

    text = "\n".join(message["content"] for message in captured["messages"])
    assert "【本轮裁定计划】" in text
    assert "搜查书桌" in text
    assert "管家的秘密" in text


def test_generation_patches_narration_when_validator_flags_violation(db_factory, monkeypatch):
    """回合校验器判定违规时，落库版本换成改写文本（不把汇报体/内部 flag id 永久留在记录里）；
    对话仍保留，且**交错顺序不丢**——偏移按比例重映射到改写文本，气泡仍插在对应旁白之后。"""
    _patch_runtime(monkeypatch, db_factory)

    async def fake_run_turn_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan(
            safety=chat_service.turn_planner.SafetyPolicy(do_not_reveal=["管家的秘密"]),
        )

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        # 首句旁白之后插一句台词，再接一段会泄露的旁白
        result[0] = "管家垂下眼。房间里 flag hint_x 需要调查员获取管家的秘密才会触发。"
        result[1] = result[0]
        result[2] = [("管家", "别问我。")]
        result[3] = [(len("管家垂下眼。"), "管家", "别问我。")]
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    async def fake_validate(llm, plan, narration, seen_context="", **kwargs):
        # **kwargs 容忍签名扩展（如 on_start 等待文案回调）——这里只关心改写结果
        return chat_service.turn_validator.TurnValidation(
            violated=True, reason="泄露", corrected_narration="管家垂下眼。房间陷入了短暂的沉默。",
        )

    async def fake_process(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_run_turn_planner)
    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)
    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))
    monkeypatch.setattr(chat_service.turn_validator, "validate_turn_narration", fake_validate)

    db = db_factory()
    session_id = _seed_session(db)
    session_service.add_event(db, session_id, "action", "我搜查书桌", actor_name="测试角色")

    asyncio.run(chat_service.run_chat_generation(session_id))

    evs = session_service.get_session_events(db_factory(), session_id)
    kp_evs = [(e.event_type, e.content) for e in evs if e.event_type in ("narration", "dialogue")]
    assert "flag hint_x" not in "".join(c for _, c in kp_evs)      # 泄露内容不落库
    assert ("dialogue", "别问我。") in kp_evs                       # 对话仍保留
    # 交错顺序保住：台词夹在两段旁白之间，而非被甩到末尾
    assert kp_evs == [
        ("narration", "管家垂下眼。"),
        ("dialogue", "别问我。"),
        ("narration", "房间陷入了短暂的沉默。"),
    ]


def test_split_generation_injects_turn_plan_into_each_group(db_factory, monkeypatch):
    """分头行动（队伍身处不同场景）不应退化回纯提示词——每个分组也要收到本轮裁定计划。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = []

    async def fake_run_turn_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan(
            turn_kind="mixed",
            player_intent="分头行动",
            safety=chat_service.turn_planner.SafetyPolicy(do_not_reveal=["管家的秘密"]),
        )

    async def fake_stream(kp, messages, result, npcs=None, group_label=None, **kwargs):
        captured.append((group_label, messages))
        result[0] = f"{group_label} 的叙事"
        result[1] = result[0]
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    async def fake_process(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_run_turn_planner)
    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)
    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    module = Module(
        title="M", rule_system="coc", npcs=[],
        scenes=[{"id": "scene_office", "name": "事务所"}, {"id": "scene_lib", "name": "图书馆"}],
    )
    pc = Character(name="莫妮卡", rule_system="coc")
    teammate = Character(name="亨利", rule_system="coc")
    db.add_all([module, pc, teammate])
    db.flush()
    session = GameSession(
        module_id=module.id, player_character_id=pc.id, status="active",
        current_scene_id="scene_office", world_state={},
    )
    db.add(session)
    db.commit()
    session_service.set_char_location(db, session.id, teammate.id, "scene_lib")
    session = db.get(GameSession, session.id)
    session_service.add_event(db, session.id, "action", "我们分头行动", actor_name="莫妮卡")
    events = session_service.get_session_events(db, session.id)

    asyncio.run(chat_service._run_generation(
        db, session.id, session, module, pc, events, teammates=[teammate],
    ))

    assert len(captured) == 2  # 两个分组各生成一次
    for _label, messages in captured:
        text = "\n".join(m["content"] for m in messages)
        assert "【本轮裁定计划】" in text
        assert "管家的秘密" in text


def test_split_narrations_supports_per_group_prompts_and_persists_groups(db_factory, monkeypatch):
    """分头检定/续写旁路：逐组生成时，只有相关组收到检定/续写提示词，其他组收到通用聚焦提示词；
    落库产物全部带 group 标签，前端才能按场景分栏。"""
    db = db_factory()
    module = Module(
        title="M", rule_system="coc", npcs=[],
        scenes=[{"id": "scene_office", "name": "事务所"}, {"id": "scene_lib", "name": "图书馆"}],
    )
    pc = Character(name="莫妮卡", rule_system="coc")
    mate = Character(name="亨利", rule_system="coc")
    db.add_all([module, pc, mate])
    db.flush()
    session = GameSession(
        module_id=module.id, player_character_id=pc.id, status="active",
        current_scene_id="scene_office", world_state={},
    )
    db.add(session)
    db.commit()
    session_service.set_char_location(db, session.id, mate.id, "scene_lib")
    session = db.get(GameSession, session.id)
    session_service.add_event(db, session.id, "action", "（申请「心理学」检定）", actor_name="莫妮卡")
    events = session_service.get_session_events(db, session.id)
    groups = chat_service._location_groups(session, module, pc, [mate])
    assert len(groups) == 2

    captured = []

    async def fake_stream(kp, messages, result, npcs=None, group_label=None, **kwargs):
        captured.append((group_label, messages[-1]["content"]))
        result[0] = f"{group_label} 的叙事"
        result[1] = result[0]
        result[4].append((0, group_label))
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    focus_label = groups[0]["label"]
    custom_prompt = "玩家「莫妮卡」申请用「心理学」检定，请裁定"
    asyncio.run(chat_service._run_split_narrations_tool_loop(
        db, session.id, session, module, pc, events, [mate],
        llm=None, rules_enabled=False, matcher_npcs=[], groups=groups,
        group_prompts={focus_label: custom_prompt},
        default_prompt="DEFAULT_{label}_{members}",
    ))

    assert len(captured) == 2
    by_label = dict(captured)
    assert by_label[focus_label] == custom_prompt
    other_label = next(label for label in by_label if label != focus_label)
    assert by_label[other_label].startswith("DEFAULT_")
    assert set(by_label) == {g["label"] for g in groups}

    evs = session_service.get_session_events(db_factory(), session.id)
    narr_groups = {(e.metadata_ or {}).get("group") for e in evs if e.event_type == "narration"}
    assert narr_groups == {g["label"] for g in groups}


def test_run_kp_turn_split_check_request_generates_each_group(db_factory, monkeypatch):
    """检定申请旁路在分头时也要走逐组生成：触发者那一组收到检定裁定提示词，其他组继续推进本场景。"""
    _patch_runtime(monkeypatch, db_factory)
    db = db_factory()
    module = Module(
        title="M", rule_system="coc", npcs=[],
        scenes=[{"id": "scene_office", "name": "事务所"}, {"id": "scene_lib", "name": "图书馆"}],
    )
    pc = Character(name="莫妮卡", rule_system="coc", is_player=True)
    mate = Character(name="亨利", rule_system="coc", is_player=True)
    db.add_all([module, pc, mate])
    db.flush()
    session = GameSession(
        module_id=module.id, player_character_id=pc.id, status="active",
        current_scene_id="scene_office", world_state={},
    )
    db.add(session)
    db.commit()
    session_service.set_char_location(db, session.id, mate.id, "scene_lib")
    session_service.add_event(db, session.id, "action", "（申请「心理学」检定）", actor_name="莫妮卡")
    session = db.get(GameSession, session.id)
    groups = chat_service._location_groups(session, module, pc, [mate])
    assert len(groups) == 2

    captured = []

    async def fake_stream(kp, messages, result, npcs=None, group_label=None, **kwargs):
        captured.append(group_label)
        result[0] = f"{group_label} 的叙事"
        result[1] = result[0]
        result[4].append((0, group_label))
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    async def fake_process(*args, **kwargs):
        if False:
            yield None

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    asyncio.run(chat_service._run_kp_turn(
        db, session.id, session, module, pc, [mate],
        "玩家「莫妮卡」申请用「心理学」检定，请裁定",
        requested_check=(pc, "心理学"),
        focus_member=pc.name,
        split_aware=True,
    ))

    assert set(captured) == {g["label"] for g in groups}
    evs = session_service.get_session_events(db_factory(), session.id)
    narr_groups = {(e.metadata_ or {}).get("group") for e in evs if e.event_type == "narration"}
    assert narr_groups == {g["label"] for g in groups}


def test_psychology_check_is_always_blind(db_factory, monkeypatch):
    """心理学检定一律强制暗投：不挂「待玩家投骰」、不广播达成等级，结果只回灌 KP。
    其他技能（如侦查）不受影响，仍照常明骰。"""
    # 只关心检定本身产出的 dice chunk（续写属于工具循环，不在本测范围）。

    db = db_factory()
    module = Module(title="M", rule_system="coc", npcs=[], scenes=[])
    hero = Character(
        name="伊芙琳", rule_system="coc", is_player=True,
        skills={"心理学": 70, "侦查": 50},
    )
    db.add_all([module, hero])
    db.commit()
    session = GameSession(module_id=module.id, player_character_id=hero.id, status="active")
    db.add(session)
    db.commit()

    tiers = ("大成功", "极难成功", "困难成功", "普通成功", "普通失败", "大失败")

    # 心理学：即使 KP 没写 visibility，也应强制暗投
    chunks = asyncio.run(_collect(run_text_commands(
        db, session.id, "[DICE_CHECK: skill=心理学, char=伊芙琳]",
        module, hero, session, llm=None,
    )))
    assert not any('"check_request"' in c for c in chunks)   # 不挂待玩家投骰
    dice = [c for c in chunks if '"type": "dice"' in c]
    assert len(dice) == 1
    assert "暗投" in dice[0] and '"blind": true' in dice[0]
    assert not any(t in dice[0] for t in tiers)              # 聊天不含达成等级
    dice_evs = [e for e in session_service.get_session_events(db, session.id) if e.event_type == "dice"]
    assert len(dice_evs) == 1 and "结果仅 KP 可见" in dice_evs[0].content

    # 侦查：不在强制暗投名单，对真人角色仍照常挂「待玩家投骰」（与心理学的强制暗投形成对照）
    chunks2 = asyncio.run(_collect(run_text_commands(
        db, session.id, "[DICE_CHECK: skill=侦查, char=伊芙琳]",
        module, hero, session, llm=None,
    )))
    assert any('"check_request"' in c for c in chunks2)
    assert not any("暗投" in c for c in chunks2)


def test_travel_runs_team_turn_so_teammates_speak(db_factory, monkeypatch):
    """玩家经大地图前往后，应紧接一轮 AI 队友回合——否则这条路（不经 run_chat_generation）
    的队友永远没有发言机会，表现为「一转移地点队友就全程哑火」。"""
    _patch_runtime(monkeypatch, db_factory)

    async def fake_stream(kp, messages, result, npcs=None, group_label=None, **kwargs):
        result[0] = "你推开门，眼前是一排落满灰尘的书架。"
        result[1] = result[0]
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    async def fake_process(*args, **kwargs):
        if False:
            yield None

    decided = {"n": 0}

    async def fake_decide(self, messages):
        decided["n"] += 1
        return '{"action":"speak","content":"这地方不太对劲。"}'

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))
    monkeypatch.setattr(chat_service.TeamAgent, "decide", fake_decide)

    db = db_factory()
    module = Module(
        title="M", rule_system="coc", npcs=[],
        scenes=[{"id": "office", "name": "事务所"}, {"id": "library", "name": "图书馆"}],
    )
    hero = Character(name="莫妮卡", rule_system="coc", is_player=True)
    ai = Character(name="亨利", rule_system="coc", is_player=False)
    db.add_all([module, hero, ai])
    db.commit()
    session = session_service.create_session(
        db, module.id,
        [{"character_id": hero.id, "is_primary": True},
         {"character_id": ai.id, "role": "ai"}],
    )
    session.current_scene_id = "office"
    db.commit()

    asyncio.run(chat_service.run_travel_generation(session.id, hero.id, "library"))

    assert decided["n"] == 1  # 前往后队友确实获得了一次决策机会
    evs = session_service.get_session_events(db_factory(), session.id)
    tm_dialogues = [
        e for e in evs if e.event_type == "dialogue" and e.actor_id == ai.id
    ]
    assert len(tm_dialogues) == 1  # 队友发言落库，不再哑火
    assert tm_dialogues[0].content == "这地方不太对劲。"


def test_opening_generation_skips_turn_planner(db_factory, monkeypatch):
    """开场不是玩家行动回合，不应额外运行回合规划器。"""
    _patch_runtime(monkeypatch, db_factory)
    called = {"planner": False}

    async def fake_run_turn_planner(llm, messages):
        called["planner"] = True
        return None

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        result[0] = "开场叙事"
        yield chat_service._make_chunk("narration", "开场叙事", actor_name="KP")

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_run_turn_planner)
    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)
    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)

    asyncio.run(chat_service.run_opening_generation(session_id))

    assert called["planner"] is False


def test_opening_idempotent(db_factory, monkeypatch):
    """已有事件的会话再次触发 opening 不应重复生成。"""
    _patch_runtime(monkeypatch, db_factory)

    triggered = {"gen": False}

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        triggered["gen"] = True
        result[0] = "不该发生"
        yield chat_service._make_chunk("narration", "不该发生", actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))

    db = db_factory()
    session_id = _seed_session(db)
    session_service.add_event(db, session_id, "narration", "已有开局", actor_name="KP")

    asyncio.run(chat_service.run_opening_generation(session_id))

    assert triggered["gen"] is False
    assert len(_narrations(db_factory, session_id)) == 1


def test_trailing_pronoun_speaker_dialogue_extracted():
    """说话人后置且用代词（"台词，"她说）也要抽成气泡——判不出具名时兜底署名代词，
    好过把台词混进旁白。"""
    text = "她望着你，浅浅一笑。\n\n“你是那位医生吧，”她说，语气温和。她站起身。"
    result = ["", "", [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=[{"name": "霍尔护士长"}])
    ))
    texts = [t for _, t in result[2]]
    speakers = [s for s, _ in result[2]]
    assert any("你是那位医生吧" in t for t in texts)
    assert "她" in speakers


def test_trailing_named_speaker_dialogue_extracted():
    """说话人后置且具名（"台词。"霍尔护士长说道）→ 气泡署名具名 NPC。"""
    text = "门开了。\n\n“请坐。”霍尔护士长说道，指了指椅子。"
    result = ["", "", [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=[{"name": "霍尔护士长"}])
    ))
    assert result[2] and result[2][0][0] == "霍尔护士长"
    assert "请坐" in result[2][0][1]


def test_written_quote_not_deferred_as_dialogue():
    """书写/标识内容（写着「…」）不进后置说话人判定，仍留旁白。"""
    text = "门上写着“禁止入内”。他皱了皱眉。"
    result = ["", "", [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=[{"name": "某人"}])
    ))
    assert result[2] == []
    assert "禁止入内" in result[0]


def test_quote_without_trailing_verb_stays_narration():
    """引号后没有紧邻的说话动词 → 判不出说话人时不硬抽，原样留旁白。"""
    text = "“咚。”门缓缓合上了，走廊恢复了安静，再无人声。"
    result = ["", "", [], []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=[{"name": "某人"}])
    ))
    assert result[2] == []
    assert "咚" in result[0]


def test_multi_npc_ambiguous_quote_stays_in_narration():
    """窗口内出现 ≥2 个 NPC 主语时，弱信号归属≈瞎猜（气泡挂错名比留旁白更伤）——
    不出气泡、整段留旁白；多说话人场景由 KP 的 [SAY] 显式指定。"""
    text = (
        "格雷夫斯端着烛台走进书房，霍尔护士长跟在他身后合上了门。"
        "“老爷生前最后见的人，就是您二位。”"
    )
    npcs = [{"name": "格雷夫斯"}, {"name": "霍尔护士长"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert result[2] == []  # 歧义场景不猜
    assert "老爷生前最后见的人" in result[0]  # 台词原样留在旁白


def test_single_npc_weak_signal_still_attributed():
    """收紧只针对多 NPC 歧义：窗口内唯一 NPC 主语时，弱信号归属照常生效（行为不变）。"""
    text = "格雷夫斯放下烛台。“老爷书房的钥匙，只有我这里有一把。”"
    npcs = [{"name": "格雷夫斯"}, {"name": "霍尔护士长"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert [name for name, _ in result[2]] == ["格雷夫斯"]


def test_multi_npc_with_say_tag_attributed_correctly():
    """多 NPC 场景配合 [SAY] 显式指定 → 正确归属（prompt 已强制该场景必用 SAY）。"""
    text = (
        "格雷夫斯端着烛台走进书房，霍尔护士长跟在他身后。"
        "[SAY: who=霍尔护士长]老爷生前最后见的人，就是您二位。[/SAY]"
    )
    npcs = [{"name": "格雷夫斯"}, {"name": "霍尔护士长"}]
    result = ["", "", []]
    asyncio.run(_collect(
        chat_service._stream_narration_filtered(_FakeKP(text), [], result, npcs=npcs)
    ))
    assert [name for name, _ in result[2]] == ["霍尔护士长"]


async def _one(text: str):
    """把整段文本作为单个 token 增量喂给 _filter_narration_stream。"""
    yield text


def test_guess_off_leaves_bare_quote_in_narration():
    """guess_speakers=False（say() 工具路径）：无 [SAY] 的裸引号一律留旁白、绝不猜说话人。"""
    text = "诺特站起身，走向门口。“交给我吧。”"
    npcs = [{"name": "史蒂芬·诺特"}]
    result = ["", "", [], [], []]
    chunks = asyncio.run(_collect(
        chat_service._filter_narration_stream(_one(text), result, npcs=npcs, guess_speakers=False)
    ))
    assert result[2] == []                                   # 未抽任何台词
    assert result[3] == []                                   # 无对话交错标记
    assert not any('"npc_dialogue"' in c for c in chunks)    # 未产出气泡
    assert "交给我吧" in result[0]                            # 台词留在旁白正文里


def test_shown_player_dialogue_and_restarted_paragraph_are_filtered():
    """复现真实异常：KP 复述玩家气泡，并在同一回复里从相同情节重新起笔。"""
    shown = "怎么，弄丢枪了？回去检讨书怕是少不了了。"
    text = (
        "江户川龙牙把墨镜往鼻梁上推了推，侧过头看着相马直树翻检空枪套时那副失魂落魄的模样，"
        "嘴角勾了起来。\n\n"
        f"“{shown}”\n\n"
        "卫衣帽兜下那张拳手惯于挑衅别人的脸上，笑意介于玩笑和刺探之间。\n\n"
        "江户川龙牙把墨镜往鼻梁上推了推，侧过头看着相马直树翻检空枪套的模样，嘴角勾了起来。\n\n"
        f"“{shown}”\n\n"
        "相马终于抬起眼，声音压得很低。"
    )
    result = ["", "", [], [], []]
    chunks = asyncio.run(_collect(chat_service._filter_narration_stream(
        _one(text), result, guess_speakers=False, shown_dialogues=[shown],
    )))

    assert shown not in result[0]
    assert "翻检空枪套时那副失魂落魄的模样" in result[0]
    assert "翻检空枪套的模样" not in result[0]  # 后写的近重复版本被丢弃
    assert "相马终于抬起眼" in result[0]         # 后续新增内容仍保留
    assert shown not in "".join(chunks)          # 实时广播也没有回显


def test_prior_narration_prevents_tool_continuation_from_restarting():
    """工具续接是新的过滤步骤，也必须与已经广播的前半段做跨步骤去重。"""
    prior = "门外的脚步在第三次经过时停了下来，门把手随即缓慢向下转动。\n\n"
    repeated = "门外脚步第三次经过时停了下来，门把手随即缓慢地向下转动。\n\n"
    result = ["", "", [], [], []]
    asyncio.run(_collect(chat_service._filter_narration_stream(
        _one(repeated + "锁舌发出一声轻响。"), result,
        guess_speakers=False, prior_narration=prior,
    )))
    assert "门外脚步" not in result[0]
    assert "锁舌发出一声轻响" in result[0]


def test_guess_off_still_honors_explicit_say():
    """guess_speakers=False 只关掉裸引号猜测；显式 [SAY] 标记仍确定性抽取为气泡。"""
    text = "门口传来脚步声。[SAY: who=管家]请进。[/SAY]"
    result = ["", "", [], [], []]
    asyncio.run(_collect(
        chat_service._filter_narration_stream(_one(text), result, guess_speakers=False)
    ))
    assert result[2] == [("管家", "请进。")]


def test_say_marker_for_player_or_teammate_produces_no_bubble():
    """守卫：显式 [SAY] 归到玩家/队友名下时绝不生成气泡（KP 不得替玩家党发声）。"""
    text = "伊芙琳皱起眉。[SAY: who=伊芙琳·哈特]我们直接去老房子吧。[/SAY]"
    result = ["", "", [], [], []]
    chunks = asyncio.run(_collect(
        chat_service._filter_narration_stream(
            _one(text), result, party_names={"伊芙琳·哈特", "亨利·卡特"},
        )
    ))
    assert result[2] == []                                   # 玩家台词未抽成气泡
    assert not any('"npc_dialogue"' in c for c in chunks)

    # 对照：NPC 的 [SAY] 仍正常出气泡
    result2 = ["", "", [], [], []]
    asyncio.run(_collect(chat_service._filter_narration_stream(
        _one("[SAY: who=管家]请进。[/SAY]"), result2, party_names={"伊芙琳·哈特"},
    )))
    assert result2[2] == [("管家", "请进。")]


def test_is_party_speaker_matches_full_and_partial_names():
    party = {"伊芙琳·哈特", "亨利·卡特"}
    assert chat_service._is_party_speaker("伊芙琳·哈特", party)   # 全名
    assert chat_service._is_party_speaker("伊芙琳", party)        # 名字片段
    assert chat_service._is_party_speaker("亨利", party)
    assert not chat_service._is_party_speaker("史蒂芬·诺特", party)  # NPC 不误伤
    assert not chat_service._is_party_speaker("", party)
    assert not chat_service._is_party_speaker("管家", None)       # 无名单时不挡


def test_inline_say_text_not_synthesized_as_tool_call():
    """内联 [SAY] 文本由台词过滤器处理，_tool_call_from_text 绝不再合成 say() 调用（防重复气泡）。"""
    assert chat_service._tool_call_from_text("[SAY: who=管家]请进。[/SAY]") is None
    # 但真正的终止型指令仍会被合成
    tc = chat_service._tool_call_from_text("[SET_FLAG: door_open]")
    assert tc is not None and tc.name == "set_flag"


# ── 收场：模组结束后的尾声 + 真相揭晓 + 幕间 ────────────────────────────

def _seed_ended_session(db) -> str:
    """一局已经演过内容、刚被投票结束的会话（收场生成需要有事件可承接）。"""
    session_id = _seed_session(db)
    session_service.add_event(
        db, session_id, "narration", "电车冲进黑暗，一切归于寂静。", actor_name="KP",
    )
    return session_id


def test_epilogue_writes_closing_narration(db_factory, monkeypatch):
    """结束模组要真的把故事讲完：收场叙述落成旁白进历史，而不是只剩一句「已结束」。"""
    _patch_runtime(monkeypatch, db_factory)
    prompts: list[str] = []

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        prompts.append(messages[-1]["content"])
        result[0] = "晨光照进车厢，活下来的人各自散去。"
        yield chat_service._make_chunk("narration", result[0], actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))
    db = db_factory()
    session_id = _seed_ended_session(db)
    asyncio.run(chat_service.run_epilogue_generation(session_id))

    contents = [e.content for e in _narrations(db_factory, session_id)]
    assert "晨光照进车厢，活下来的人各自散去。" in contents
    # 收场提示词三段俱全：尾声 / 真相揭晓 / 幕间
    assert "尾声" in prompts[0] and "真相揭晓" in prompts[0] and "幕间休息" in prompts[0]
    assert "守密约束，到这一刻正式解除" in prompts[0]   # 收场要讲真相，不能还捂着
    assert "不要输出任何指令" in prompts[0]   # 收场只是一段叙述：不掷骰、不开战、不切场景


def test_epilogue_is_idempotent(db_factory, monkeypatch):
    """一局只收一次场：重复触发不再生成第二段收尾。"""
    _patch_runtime(monkeypatch, db_factory)
    calls = []

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        calls.append(1)
        result[0] = "收场"
        yield chat_service._make_chunk("narration", "收场", actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))
    db = db_factory()
    session_id = _seed_ended_session(db)
    asyncio.run(chat_service.run_epilogue_generation(session_id))
    asyncio.run(chat_service.run_epilogue_generation(session_id))
    assert len(calls) == 1


def test_epilogue_mentions_reached_ending(db_factory, monkeypatch):
    """抵达过结局的局，收场必须落在那个结局上，不能另写一个收尾。"""
    _patch_runtime(monkeypatch, db_factory)
    prompts: list[str] = []

    async def fake_stream(kp, messages, result, npcs=None, **kwargs):
        prompts.append(messages[-1]["content"])
        result[0] = "收场"
        yield chat_service._make_chunk("narration", "收场", actor_name="KP")

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", fake_stream)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(fake_stream))
    db = db_factory()
    session_id = _seed_ended_session(db)
    session = db.get(GameSession, session_id)
    module = db.get(Module, session.module_id)
    module.endings = [{"id": "ending_a", "name": "结局A：冲出隧道", "description": "电车撞碎黑暗"}]
    session.world_state = {"ending_reached": {"id": "ending_a", "name": "结局A：冲出隧道"}}
    db.commit()
    asyncio.run(chat_service.run_epilogue_generation(session_id))
    assert "结局A：冲出隧道" in prompts[0] and "电车撞碎黑暗" in prompts[0]


def test_epilogue_survives_generation_failure(db_factory, monkeypatch):
    """收场生成失败不能影响「已结束」这件事，只落一句提示。"""
    _patch_runtime(monkeypatch, db_factory)

    async def boom(kp, messages, result, npcs=None, **kwargs):
        raise RuntimeError("provider down")
        yield  # pragma: no cover — 让它是异步生成器

    monkeypatch.setattr(chat_service, "_stream_narration_filtered", boom)

    monkeypatch.setattr(chat_service, "_run_kp_agent_loop", loop_from_stream_fake(boom))
    db = db_factory()
    session_id = _seed_ended_session(db)
    asyncio.run(chat_service.run_epilogue_generation(session_id))   # 不抛
    texts = [e.content for e in session_service.get_session_events(db_factory(), session_id)]
    assert any("收场叙述生成失败" in t for t in texts)


# ── 玩家申请的检定必须有归宿 ──────────────────────────────────────────

def _seed_check_request(db):
    """一局里玩家刚点了「申请格斗检定」，KP 还没答复。返回 (session_id, 角色, 基线 seq)。"""
    session_id = _seed_session(db)
    session = db.get(GameSession, session_id)
    actor = db.get(Character, session.player_character_id)
    session_service.add_event(
        db, session_id, "action", "（申请「格斗(斗殴)」检定）",
        actor_id=actor.id, actor_name=actor.name,
        metadata={"check_request": True, "skill": "格斗(斗殴)", "intent": ""},
    )
    return session_id, actor, session_service.get_next_sequence_num(db, session_id) - 1


def test_requested_check_swallowed_by_narration_is_reissued(db_factory):
    """KP 把检定申请写成叙事顺过去 → 确定性补挂。

    实测那一局：玩家申请「格斗(斗殴)」，KP 回了一整段叙事（还顺手把拳头砸中的手感也写了），
    没发 [DICE_CHECK]；随后 SAN 守卫补了个理智检定，看起来「挂了检定」，玩家申请的那个
    却从头到尾没掷过。玩家点的那一下等于没发生。
    """
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "narration", "那只手在你腕上收得更紧，你挥起另一只手砸向它。",
        actor_name="KP",
    )
    cmd = planned_effects.requested_check_fallback_command(
        db, session_id, actor, "格斗(斗殴)", pre,
    )
    assert "[DICE_CHECK:" in cmd and "格斗(斗殴)" in cmd and actor.name in cmd


def test_requested_check_not_reissued_when_kp_hung_one(db_factory):
    """KP 照办了（哪怕换成更贴切的技能）→ 不重复补挂。"""
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "system", "请 测试角色 进行一次「聆听」检定", actor_name="系统",
        metadata={"check_request": True, "skill": "聆听", "char_id": actor.id},
    )
    assert not planned_effects.requested_check_fallback_command(
        db, session_id, actor, "格斗(斗殴)", pre,
    )


def test_san_guard_check_does_not_count_as_answer(db_factory):
    """系统守卫补的 SAN 检定不算对这次申请的答复——那是恐怖裁定，不是玩家申请的那个。"""
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "system", "请 测试角色 进行一次「理智」检定", actor_name="系统",
        metadata={"check_request": True, "kind": "san_check", "skill": "SAN",
                  "char_id": actor.id},
    )
    cmd = planned_effects.requested_check_fallback_command(
        db, session_id, actor, "格斗(斗殴)", pre,
    )
    assert "[DICE_CHECK:" in cmd


def test_暗投也算答复不再补挂(db_factory):
    """KP 直接暗投掉了 → 申请已有归宿，不能再补一次。

    实测事故：玩家申请心理学，KP 挂了一次暗投（[dice] + blind），守卫只认
    check_request，把这条看成没发生，于是补挂第二次——界面上并排出现两条
    「进行了一次暗投·心理学」。暗投一步投完，元数据里没有 char_id，只有角色名。
    """
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "dice", f"{actor.name} 进行了一次暗投·心理学（结果仅 KP 可见）",
        actor_name="系统",
        metadata={"skill": "心理学", "actor": actor.name, "blind": True},
    )
    assert not planned_effects.requested_check_fallback_command(
        db, session_id, actor, "心理学", pre,
    )


def test_别人的暗投不顶替我的申请(db_factory):
    """暗投按角色名认人：队友掷的那次不能算作对我这次申请的答复。"""
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "dice", "别的角色 进行了一次暗投·心理学（结果仅 KP 可见）",
        actor_name="系统",
        metadata={"skill": "心理学", "actor": "别的角色", "blind": True},
    )
    assert "[DICE_CHECK:" in planned_effects.requested_check_fallback_command(
        db, session_id, actor, "心理学", pre,
    )


def test_掷出的SAN骰不算对技能申请的答复(db_factory):
    """与 check_request 那条同理，只是标记不同：请求看 kind，掷出的骰看 skill='SAN'。"""
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "dice", f"{actor.name}｜理智检定：失败", actor_name="系统",
        metadata={"skill": "SAN", "actor": actor.name, "roll": 93, "san_loss": 13},
    )
    assert "[DICE_CHECK:" in planned_effects.requested_check_fallback_command(
        db, session_id, actor, "格斗(斗殴)", pre,
    )


def test_explicit_no_check_verdict_is_respected(db_factory):
    """KP 明说这次不用掷 → 尊重它的裁定权，不补挂。"""
    from app.services import planned_effects

    db = db_factory()
    session_id, actor, pre = _seed_check_request(db)
    session_service.add_event(
        db, session_id, "narration", "这无需检定，你一眼便看清那扇门根本没有锁。",
        actor_name="KP",
    )
    assert not planned_effects.requested_check_fallback_command(
        db, session_id, actor, "格斗(斗殴)", pre,
    )


def test_planner_识别检定申请时不丢弃计划_门控物品先暂存(db_factory, monkeypatch):
    """计划里被这次检定门控的收获要等骰子：自由文本申请进主 Loop 后计划完整保留，
    且本轮按 requires_check 处理（收获交给后置守卫暂存，不在叙事前发货）。"""
    _patch_runtime(monkeypatch, db_factory)
    captured = {}

    async def fake_planner(llm, messages):
        return chat_service.turn_planner.TurnPlan(
            player_check_request="侦查",
            items_gained=[{"name": "黄铜钥匙", "who": "测试角色"}],
        )

    async def fake_run_generation(db, session_id, game_session, module, player_char, events, **kw):
        captured["plan"] = kw.get("plan")

    monkeypatch.setattr(chat_service.turn_planner, "run_turn_planner", fake_planner)
    monkeypatch.setattr(chat_service, "_run_generation", fake_run_generation)

    db = db_factory()
    session_id = _seed_session(db)
    actor_id = db.get(GameSession, session_id).player_character_id
    session_service.add_event(
        db, session_id, "action", "我用侦查看看书桌暗格", actor_id=actor_id, actor_name="测试角色",
    )
    asyncio.run(chat_service.run_chat_generation(session_id))
    plan = captured["plan"]
    assert plan.requires_check and plan.check.skill == "侦查"
    assert [it.name for it in plan.items_gained] == ["黄铜钥匙"]
    # 物品尚未入库：骰子落地前不发货
    events = session_service.get_session_events(db_factory(), session_id)
    assert not [e for e in events if (e.metadata_ or {}).get("item_gain")]
