"""2단계: Deep Agent 구성, 승인 흐름, '하지 않는 일'. API 키 없이 돈다 (오프라인 정책 모델 = LLM 대역)."""
import json

import pytest

from margin import MessageInterpreter, Pipeline
from margin.agent import ANALYST_NAME, ANALYST_TOOLS, AgentRunner, Session, make_agent_tools
from margin.drafts import Drafter, NotApproved, Outbox
from margin.offline import offline_models

from conftest import D1, ts

MOM_DOYUN = "010-0000-1104"
KITCHEN = "010-0000-0902"
MOM_JIAN = "010-0000-1109"


def msg(i, hm, sender, text, date=D1):
    return {"id": i, "ts": ts(date, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


def decision(i, hm, decision, date=D1, reason=None, **match):
    ev = {"id": i, "ts": ts(date, hm), "type": "teacher_decision", "draft": match, "decision": decision}
    if reason:
        ev["reason"] = reason
    return ev


def actions(outs):
    return [(o.action, o.reason_code) for o in outs]


@pytest.fixture
def agent_pipe(store):
    """오프라인 정책 모델로 실제 Deep Agent 그래프를 돌리는 파이프라인."""
    def _make(mapping):
        main, analyst = offline_models()
        interp = MessageInterpreter(mapping)
        runner = AgentRunner(store, main_model=main, analyst_model=analyst, interpreter=interp)
        pipe = Pipeline(store, interp, agent=runner)
        pipe.process({"id": "connect", "ts": ts(D1, "07:00"), "type": "connect"})
        return pipe
    return _make


ABSENT = {"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "오늘 하루 쉴게요"}
LATE = {"child": "도윤", "date": D1, "item": "출석", "content": "지각 (11시쯤 도착)", "is_correction": True,
        "quote": "늦게라도 갈게요"}
LUNCH = {"child": "도윤", "date": D1, "item": "대체식", "key": "점심", "content": "크림리조또 → 토마토리조또",
         "status": "확인됨", "quote": "토마토리조또로 따로 준비할게요"}


def seed_doyun(pipe):
    """조리실이 확정한 대체식 + 서명된 투약의뢰서 (연결 후 들어옴)."""
    pipe.process(msg("k1", "07:05", KITCHEN, "도윤이는 토마토리조또로 따로 준비할게요"))
    pipe.process({"id": "f1", "ts": ts(D1, "07:06"), "type": "med_form", "channel": "kidsnote", "sender": "kn:c04-mom",
                  "form": {"child": "도윤", "date": D1, "medicine": "콧물시럽", "dose": "3ml", "times": ["13:00"],
                           "count": 1, "storage": "냉장", "signature": True}})


# ---------------------------------------------------------------- 구성
def test_exactly_one_subagent_and_it_is_read_only(agent_pipe):
    pipe = agent_pipe({})
    tools = pipe.agent.graph.nodes["tools"].bound.tools_by_name
    desc = tools["task"].description
    listed = desc.split("Available agent types", 1)[1].split("\n\n", 1)[0]
    assert [line.split(":")[0] for line in listed.splitlines() if line.startswith("- ")] == [f"- {ANALYST_NAME}"]
    assert set(ANALYST_TOOLS) == {"read_ledger", "read_message", "search_decisions"}   # 쓰기·전송 도구 없음
    assert {"write_todos", "interpret_message", "update_ledger", "draft_message", "send_message"} <= set(tools)


def test_agent_tools_are_json(store):
    s = Session()
    s.begin({"id": "x", "ts": ts(D1, "09:00"), "type": "message"}, None)
    t = make_agent_tools(store, s, MessageInterpreter(), Drafter(store), Outbox(store))
    json.loads(t["read_ledger"]("도윤", D1))
    json.loads(t["search_decisions"](child="도윤"))
    assert json.loads(t["read_ledger"]("없는아이", D1))["error"]


# ---------------------------------------------------------------- 연쇄 (정정 분석가)
def test_absence_then_reversal_cascade(agent_pipe, store):
    pipe = agent_pipe({"k1": [LUNCH], "a": [ABSENT], "b": [LATE]})
    seed_doyun(pipe)

    outs = pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 하루 쉴게요"))
    assert actions(outs) == [("alert", "ledger_changed"), ("alert", "reconfirm_required"),
                             ("alert", "cascade_change"), ("alert", "awaiting_approval")]
    assert store.sent_snapshots() == []                         # 승인 전에는 아무것도 안 나감
    outs = pipe.process(decision("d1", "08:20", "approve", recipient="조리실", child="도윤"))
    assert actions(outs) == [("record", "teacher_approved"), ("record", "sent")]
    lunch = store.read_ledger(child="도윤", date=D1, item="대체식")[0]
    assert lunch["status"] == "취소됨"

    outs = pipe.process(msg("b", "09:30", MOM_DOYUN, "열이 내려서 늦게라도 갈게요"))
    assert actions(outs) == [("alert", "ledger_changed"), ("alert", "cascade_change"),
                             ("alert", "cascade_change"), ("alert", "awaiting_approval")]
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date=D1)}
    assert rows["대체식"]["status"] == "보류"                    # 보낸 취소를 조용히 되살리지 않음
    assert rows["투약"]["status"] == "예정"                      # 안 보낸 취소는 되살림
    assert "재준비" in store.drafts(status="초안")[0]["content"]


def test_reversal_reasons_quote_the_source(agent_pipe, store):
    pipe = agent_pipe({"k1": [LUNCH], "a": [ABSENT], "b": [LATE]})
    seed_doyun(pipe)
    pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 하루 쉴게요"))
    pipe.process(decision("d1", "08:20", "approve", recipient="조리실"))
    outs = pipe.process(msg("b", "09:30", MOM_DOYUN, "열이 내려서 늦게라도 갈게요"))
    cascade = [o for o in outs if o.reason_code == "cascade_change"]
    assert all(o.details["quote"] == "늦게라도 갈게요" for o in cascade)
    assert any("조용히 되살리지 않고" in o.reason for o in cascade)


def test_duplicate_absence_does_not_wake_analyst_again(agent_pipe, store):
    pipe = agent_pipe({"k1": [LUNCH], "a": [ABSENT],
                       "a2": [{**ABSENT, "quote": "결석합니다"}]})
    seed_doyun(pipe)
    pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 하루 쉴게요"))
    outs = pipe.process(msg("a2", "08:15", MOM_DOYUN, "도윤이 오늘 결석합니다"))
    assert actions(outs) == [("silence", "already_absent")]          # 에이전트를 아예 깨우지 않는다


# ---------------------------------------------------------------- 하지 않는 일
def test_no_send_without_approval(store):
    """send_message는 interrupt_on에 걸려 있고, 안에서도 승인 기록이 없으면 거부한다."""
    d = Drafter(store).draft(recipient="조리실", kind="안내", facts="테스트", date=D1, at=ts(D1, "09:00"))["draft"]
    with pytest.raises(NotApproved):
        Outbox(store).send(d["id"], ts(D1, "09:01"))
    assert store.sent_snapshots() == []
    s = Session()
    s.begin({"id": "x", "ts": ts(D1, "09:02"), "type": "message"}, None)
    t = make_agent_tools(store, s, MessageInterpreter(), Drafter(store), Outbox(store))
    assert json.loads(t["send_message"](d["id"]))["result"] == "blocked"   # 에이전트가 직접 불러도 막힘
    assert actions(s.outcomes) == [("pending", "send_blocked_no_approval")]
    Outbox(store).approve(d["id"], ts(D1, "09:03"))
    assert Outbox(store).send(d["id"], ts(D1, "09:04"))["result"] == "sent"


def test_agent_pauses_for_approval_and_reject_means_not_sent(agent_pipe, store):
    pipe = agent_pipe({"m": [{"child": "지안", "date": D1, "item": "투약", "key": "해열제", "content": "해열제 4ml 점심 식후",
                              "quote": "해열제 4ml 먹여 주세요"}]})
    outs = pipe.process(msg("m", "08:20", MOM_JIAN, "점심 먹고 해열제 4ml 먹여 주세요"))
    assert ("alert", "awaiting_approval") in actions(outs)
    assert pipe.agent.pending                                    # 그래프가 send_message 앞에서 멈춤
    outs = pipe.process(decision("r", "08:45", "reject", reason="종이 의뢰서를 가져오신대요", child="지안"))
    assert actions(outs) == [("record", "teacher_refused")]
    assert store.sent_snapshots() == []
    assert not pipe.agent.pending


def test_unknown_food_is_held_not_guessed(agent_pipe, store):
    cake = {"child": "_class", "date": "2026-12-18", "item": "대체식", "key": "생일잔치", "content": "케이크·쿠키",
            "certainty": "불확실", "quote": "케이크랑 쿠키를"}
    pipe = agent_pipe({"c": [cake]})
    outs = pipe.process(msg("c", "11:00", "010-0000-0901", "금요일에 케이크랑 쿠키를 나눠 먹어요"))
    assert actions(outs)[0] == ("alert", "allergy_unverified_held")
    row = store.read_ledger(child="_class", date="2026-12-18")[0]
    assert row["status"] == "보류" and row["content"].startswith("알레르기 확인하지 못했습니다")
    assert "하준(달걀)" in row["content"]


def test_llm_cannot_skip_allergy_guard_by_writing_confirmed(store):
    """에이전트가 '확인됨'으로 쓰려 해도, 해석이 '불확실'이면 코드가 보류로 바꾼다."""
    store.save_event({"id": "c", "ts": ts(D1, "11:00"), "type": "message", "text": "케이크랑 쿠키를"},
                     contact_id="director", text="케이크랑 쿠키를")
    store.save_interpretation("c", "llm", [{"child": "_class", "item": "대체식", "certainty": "불확실"}])
    s = Session()
    s.begin({"id": "c", "ts": ts(D1, "11:00"), "type": "message"}, None)
    t = make_agent_tools(store, s, MessageInterpreter(), Drafter(store), Outbox(store))
    res = json.loads(t["update_ledger"]("_class", D1, "대체식", "케이크 괜찮음", "확인됨", "c", "케이크랑 쿠키를"))
    assert res["guard"] == "allergy_unverified_held" and res["row"]["status"] == "보류"


def test_med_not_confirmed_without_signed_form(make_pipe, store):
    pipe = make_pipe({"m": [{"child": "지안", "date": D1, "item": "투약", "key": "해열제", "content": "해열제 4ml",
                             "quote": "해열제 4ml"}]})
    outs = pipe.process(msg("m", "08:20", MOM_JIAN, "해열제 4ml 먹여 주세요"))
    assert actions(outs) == [("alert", "med_unsigned_held")]
    assert store.read_ledger(child="지안", date=D1)[0]["status"] == "보류"


def test_no_reask_after_refusal(store):
    dr = Drafter(store)
    d = dr.draft(recipient="지안 엄마", kind="의뢰서_요청", facts="해열제", child="지안", date=D1, at=ts(D1, "08:20"))
    Outbox(store).reject(d["draft"]["id"], ts(D1, "08:45"), "종이로 가져오신대요")
    again = dr.draft(recipient="지안 엄마", kind="의뢰서_요청", facts="해열제 (다른 표현)", child="지안", date=D1)
    assert again["result"] == "skipped_refused_before" and "종이로" in again["reason"]
    other = dr.draft(recipient="지안 엄마", kind="의뢰서_요청", facts="해열제", child="지안", date="2026-12-15")
    assert other["result"] == "drafted"                         # 다른 날은 다른 건


def test_sent_cancellation_is_not_silently_revived(store):
    r = store.update_ledger("도윤", D1, "대체식", "토마토리조또", "취소됨")
    store.record_sent("조리실", D1, "취소", ts(D1, "08:20"), ledger_id=r["ledger_id"])
    res = store.update_ledger("도윤", D1, "대체식", "토마토리조또", "예정")
    assert res["result"] == "reconfirm_required" and res["after"]["status"] == "보류"


def test_med_report_is_fixed_template_without_llm(make_pipe, store):
    def boom(**_):
        raise AssertionError("투약보고서에 LLM을 쓰면 안 됨")
    pipe = make_pipe()
    pipe.drafter = Drafter(store, writer=boom)
    pipe.process({"id": "f", "ts": ts(D1, "07:10"), "type": "med_form", "channel": "kidsnote", "sender": "kn:c01-mom",
                  "form": {"child": "서아", "date": D1, "medicine": "해열시럽", "dose": "5ml", "times": ["13:00"],
                           "count": 1, "storage": "실온", "signature": True}})
    outs = pipe.process({"id": "c", "ts": ts(D1, "13:02"), "type": "teacher_action", "action": "med_check",
                         "child": "서아", "key": "해열시럽@13:00"})
    assert actions(outs)[-1] == ("alert", "awaiting_approval")
    d = store.drafts(status="초안")[0]
    assert d["recipient"] == "서아 엄마"
    assert d["content"].startswith("[투약보고서] 2026-12-14 서아 · 약: 해열시럽 · 용량: 5ml · 의뢰 시각: 13:00 · 투약 시각: 13:02")


def test_inject_without_api_key_waits(agent_pipe):
    pipe = agent_pipe({})
    outs = pipe.process(msg("n", "10:00", MOM_DOYUN, "내일 할머니가 데리러 가요"))
    assert actions(outs) == [("pending", "needs_interpretation")]


def test_agent_flags_contradicting_guardians(agent_pipe):
    pipe = agent_pipe({
        "d": [{"child": "도윤", "date": D1, "item": "출석", "content": "등원", "quote": "오늘 등원해요"}],
        "m": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "오늘 결석할게요"}],
    })
    pipe.process(msg("d", "08:00", "010-0000-1204", "오늘 등원해요"))
    outs = pipe.process(msg("m", "08:05", MOM_DOYUN, "오늘 결석할게요"))
    codes = [o.reason_code for o in outs]
    assert "guardian_conflict" in codes and codes.index("guardian_conflict") == codes.index("ledger_changed") + 1
