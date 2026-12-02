"""事后去口癖编辑器：落库前把带口癖的句子改成直陈，改不好就保留原文。"""

import asyncio

from app.services import style_editor
from app.services.turn_context import _validate_and_patch_narration

# 鬼屋一局第 156 段：一处「像是」揣测 + 一处破折号补充
SHOT = ("加布里埃尔的手指停在针线上，没有立刻抬起来。"
        "她低着头，看着膝上那叠碎布包，指尖沿着布边按了一按，像是检查针脚有没有散。"
        "片刻后她把针线活整份搁到藤椅扶手上，抬起脸来，目光在陈守一脸上定了定，又移向门口那几位——尤其是坂田桐时。"
        "她没有急于回答，先把那句问话在嘴里过了一遍，才开口。")
CLEAN = ("加布里埃尔的手指停在针线上，没有立刻抬起来。"
         "她低着头，看着膝上那叠碎布包，指尖沿着布边按了一按，针脚没有散。"
         "片刻后她把针线活整份搁到藤椅扶手上，抬起脸来，目光在陈守一脸上定了定，又移向门口那几位，在坂田桐时脸上多停了一下。"
         "她没有急于回答，先把那句问话在嘴里过了一遍，才开口。")


class _FakeLLM:
    def __init__(self, reply=CLEAN, raise_exc=None):
        self.reply, self.raise_exc, self.calls = reply, raise_exc, []

    async def complete(self, messages, temperature=0.7, max_tokens=None, response_format=None):
        self.calls.append(messages)
        if self.raise_exc:
            raise self.raise_exc
        return self.reply


class _FakeAgent:
    def __init__(self, llm):
        self.llm = llm


def test_挑出带口癖的句子():
    got = style_editor.flagged_sentences(SHOT)
    assert len(got) == 2
    assert "像是检查针脚" in got[0] and "——尤其是" in got[1]
    assert style_editor.flagged_sentences(CLEAN) == []


def test_没口癖就不调用模型():
    llm = _FakeLLM()
    assert asyncio.run(style_editor.polish_narration(llm, CLEAN)) is None
    assert llm.calls == []


def test_改写通过校验就替换_并重映射交错偏移():
    llm = _FakeLLM()
    off = len("加布里埃尔的手指停在针线上，没有立刻抬起来。")
    result = [SHOT, SHOT, [("加布里埃尔", "先坐。")], [(off, "加布里埃尔", "先坐。")], []]
    assert asyncio.run(style_editor.polish_result(llm, result)) is True
    assert result[0] == CLEAN
    assert result[1] == SHOT                       # 供指令解析的原文不动
    new_off = result[3][0][0]
    assert 0 < new_off <= len(CLEAN) and CLEAN[new_off - 1] in "。！？"   # 吸附到句界
    # 把标出的句子交给了模型，且编辑器提示里自己不带破折号示范
    user_msg = llm.calls[0][-1]["content"]
    assert "像是检查针脚有没有散" in user_msg and "——" not in llm.calls[0][0]["content"]


def test_改完口癖没减少就保留原文():
    still_bad = SHOT.replace("像是检查针脚有没有散", "仿佛在检查针脚有没有散")
    llm = _FakeLLM(reply=still_bad)
    assert asyncio.run(style_editor.polish_narration(llm, SHOT)) is None


def test_长度失真就保留原文():
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply="她抬起头。"), SHOT)) is None
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply=CLEAN * 3), SHOT)) is None


def test_模型报错保留原文_不抛():
    result = [SHOT, SHOT, [], [], []]
    assert asyncio.run(style_editor.polish_result(_FakeLLM(raise_exc=RuntimeError("boom")), result)) is False
    assert result[0] == SHOT


def test_接受包着_provider_的_agent():
    result = [SHOT, SHOT, [], [], []]
    assert asyncio.run(style_editor.polish_result(_FakeAgent(_FakeLLM()), result)) is True
    assert result[0] == CLEAN


def test_剥掉代码栏与前缀():
    assert style_editor._clean_output("```\n改写后：" + CLEAN + "\n```") == CLEAN


def test_主路径没有裁定计划也要过编辑器():
    """校验器依赖 plan，编辑器不依赖：plan 为空的轮次（旁路续写等）同样要去口癖。"""
    llm = _FakeLLM()
    result = [SHOT, SHOT, [], [], []]
    asyncio.run(_validate_and_patch_narration(llm, None, result))
    assert result[0] == CLEAN and len(llm.calls) == 1


def test_剥掉被抄回来的输入标签():
    """实测：模型把用户消息里的「【旁白全文】」当正文开头一起吐回（2026-09-06 第 177 段）。"""
    assert style_editor._clean_output("【旁白全文】\n" + CLEAN) == CLEAN
    assert style_editor._clean_output("【旁白全文】 改写后：" + CLEAN) == CLEAN
    # 连清单也抄回来：从清单标签起整段砍掉
    assert style_editor._clean_output(CLEAN + "\n\n【带口癖的句子】\n- 像是检查针脚") == CLEAN


def test_标签残留或凭空多出全角方括号就保留原文():
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply=CLEAN + "（见【旁白全文】）"), SHOT)) is None
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply=CLEAN.replace("才开口。", "才开口。【注：已去比喻】")), SHOT)) is None
    # 标签在开头会被清洗掉，随后正常通过
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply="【旁白全文】\n" + CLEAN), SHOT)) == CLEAN


def test_检出跨回合环境复读并允许精简改写():
    """KP 在工具循环后把前文刚写过的路/草/光点再抄一遍时，编辑器检出复读并允许大幅精简。"""
    prev = [
        "右边这条铺石的路，石子在光圈里一颗一颗排下去，边沿的草被清得整齐。第一尊地藏立在路边，肩上落着苔。",
        "左边那道窄径上的草叶一直垂着，草丛深处那点光又亮了一下，比刚才暗了一格，隔了一阵才再亮起来。",
    ]
    padded = (
        "香澄转头催促了一句。\n\n"
        "那点光亮了一下，比先前暗了一格，隔了一阵才又亮起来，位置还是原处。"
        "右边这条路的边沿清得整齐，石子一直铺进坡下的暗里，第一尊地藏立在路边，肩上落着苔。"
    )
    trimmed = "香澄转头催促了一句，脚下的风声把草叶压低了一瞬。"
    reps = style_editor.repeated_sentences(padded, prev)
    assert len(reps) >= 2

    llm = _FakeLLM(reply=trimmed)
    out = asyncio.run(style_editor.polish_narration(llm, padded, recent_narrations=prev))
    assert out == trimmed
    user_msg = llm.calls[0][-1]["content"]
    assert "【重复前文的环境句】" in user_msg and "【最近旁白参考】" in user_msg


def test_环境复读改写引入新口癖或未去重则拒绝():
    prev = ["右边这条铺石的路边沿清得整齐，草丛深处那点光又亮了一下，比刚才暗了一格，隔了一阵才再亮起来。"]
    padded = (
        "那点光亮了一下，比先前暗了一格，隔了一阵才又亮起来，位置还是原处。"
        "右边这条铺石的路边沿清得整齐，石子一直往坡下延伸。"
    )
    # 改写反而引入了「像是」口癖 → 拒绝
    with_tic = "那点光亮了一下，像是有什么东西在草丛深处盯着这边。"
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply=with_tic), padded, recent_narrations=prev)) is None
    # 原样抄回 → 拒绝
    assert asyncio.run(style_editor.polish_narration(_FakeLLM(reply=padded), padded, recent_narrations=prev)) is None


def test_单人局人称错乱与撞代词触发润色():
    bad_solo = "他蹲下去拨开湿叶，摸到一部手机。他这才觉出掌心全是汗，抬头看见青年正看着他。"
    fixed_solo = "你蹲下去拨开湿叶，摸到一部手机。你这才觉出掌心全是汗，抬头看见青年正看着你。"
    issues = style_editor.detect_pronoun_issues(bad_solo, solo_player_name="沃什·帕杉德")
    assert issues
    llm = _FakeLLM(reply=fixed_solo)
    assert asyncio.run(style_editor.polish_narration(llm, bad_solo, solo_player_name="沃什·帕杉德")) == fixed_solo
    assert "【人称与主语问题】" in llm.calls[0][-1]["content"]


def test_单人局合法的你与NPC他不误报():
    ok_solo = "你盯着面前的青年。他抬手挡住手电光，袖子滑下来，脸色白得发冷。"
    assert style_editor.detect_pronoun_issues(ok_solo, solo_player_name="沃什·帕杉德") == []
    llm = _FakeLLM(reply="不该调用")
    assert asyncio.run(style_editor.polish_narration(llm, ok_solo, solo_player_name="沃什·帕杉德")) is None
    assert llm.calls == []


def test_单人局与多人局在主路径自动分流人称检查():
    bad = "沃什·帕杉德蹲下去摸到一部手机，他这才觉出掌心是湿的。"
    fixed = "你蹲下去摸到一部手机，这才觉出掌心是湿的。"
    # 单人局（party_names 仅 1 人）→ 触发单人局人称纠偏
    llm_solo = _FakeLLM(reply=fixed)
    res_solo = [bad, bad, [], [], []]
    asyncio.run(_validate_and_patch_narration(llm_solo, None, res_solo, party_names={"沃什·帕杉德"}))
    assert res_solo[0] == fixed and len(llm_solo.calls) == 1
    # 多人局（party_names ≥ 2 人）→ 第三人称完全合法，不调用编辑器
    llm_multi = _FakeLLM(reply=fixed)
    res_multi = [bad, bad, [], [], []]
    asyncio.run(_validate_and_patch_narration(llm_multi, None, res_multi, party_names={"沃什·帕杉德", "伊芙琳"}))
    assert res_multi[0] == bad and llm_multi.calls == []


def test_落库旁白剥离前导空行(tmp_path):
    """工具循环续写常在文本前带两个换行，落库时应剥净前导空白。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models import Base
    from app.services import chat_event_writer, session_service

    engine = create_engine(f"sqlite:///{tmp_path / 'trim.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    chat_event_writer.persist_narration(db, "s1", ["\n\n  路边立着一尊石像。\n\n", "", [], [], []])
    evs = session_service.get_session_events(db, "s1")
    assert len(evs) == 1 and evs[0].content == "路边立着一尊石像。"
