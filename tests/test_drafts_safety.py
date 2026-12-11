"""보호자·조리실에 나가는 초안 문장 검사와 '모르는 사람 하원' 확인 흐름."""
import pytest

from margin.drafts import BadDraftText, Drafter, Outbox, draft_problems
from margin.rules import pickup_reply

from conftest import D1, ts

LEAK = ("조리실 선생님, 도윤이 오늘 결석이라 점심 대체식은 취소 부탁드려요. "
        "Hmm, wait: the child is absent so the meal should be cancelled. Fix it. "
        "조리실 선생님, 도윤이 오늘 결석이라 점심 대체식은 취소 부탁드려요.")


def test_live_leak_is_flagged():
    probs = draft_problems(LEAK)
    assert probs and any("영어" in p or "메모" in p or "혼잣말" in p for p in probs)
    assert any("반복" in p for p in probs)


def test_clean_korean_draft_passes():
    assert draft_problems("조리실 선생님, 도윤이 오늘 결석이라 점심 대체식 취소 부탁드려요. 해열시럽 5ml는 그대로예요.") == []


def test_leaky_writer_output_never_reaches_approval_queue(store):
    d = Drafter(store, writer=lambda **kw: LEAK)
    out = d.draft(recipient="조리실", kind="조리실_취소", facts="도윤 점심 대체식 취소", child="도윤", date=D1,
                  at=ts(D1, "09:30"))
    assert out["result"] == "drafted" and out["text_fixed"]["rejected"][0]["source"] == "writer"
    text = out["draft"]["content"]
    assert draft_problems(text) == [] and "Hmm" not in text and "Fix" not in text


def test_outbox_refuses_bad_text_even_if_approved(store):
    d = store.create_draft(recipient="조리실", kind="조리실_취소", content=LEAK, created_at=ts(D1, "09:30"),
                           event_id="x", child_id=store.child_id("도윤"), date=D1, ledger_id=None,
                           apply_status=None, refusal_key="k")
    box = Outbox(store)
    box.approve(d["id"], ts(D1, "09:31"))
    with pytest.raises(BadDraftText):
        box.send(d["id"], ts(D1, "09:31"))
    assert store.draft(d["id"])["status"] == "승인됨"          # 보내지 않음


def msg(i, hm, sender, text):
    return {"id": i, "ts": ts(D1, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


def approve(i, hm, recipient, kind):
    return {"id": i, "ts": ts(D1, hm), "type": "teacher_decision", "draft": {"recipient": recipient, "kind": kind},
            "decision": "approve"}


JIWOO_MOM = "010-0000-1103"


def _ask(pipe):
    pipe.process(msg("x1", "11:00", "010-5555-0101", "지우 삼촌인데요, 오늘 지우 데리러 가도 될까요?"))
    pipe.process(approve("x2", "11:05", "지우 엄마", "하원_확인"))


@pytest.mark.parametrize("reply,status,code", [
    ("네, 제 동생 맞아요. 보내셔도 돼요.", "확인됨", "pickup_confirmed_by_guardian"),
    ("아니요, 모르는 사람이에요. 보내지 마세요.", "거절됨", "pickup_denied_by_guardian"),
])
def test_guardian_reply_settles_held_pickup(make_pipe, store, reply, status, code):
    pipe = make_pipe()
    _ask(pipe)
    outs = pipe.process(msg("x3", "11:20", JIWOO_MOM, reply))
    assert code in [o.reason_code for o in outs]
    row = store.read_ledger(child="지우", date=D1, item="하원")[0]
    assert row["status"] == status
    if status == "확인됨":
        assert "지우 엄마 확인함" in row["content"]


def test_reply_before_question_is_sent_still_settles_and_closes_question(make_pipe, store):
    """웹에서 선생님이 승인을 미뤘을 때(live 재현): 보호자 답은 무관한 메시지가 아니라 열린 질문의 답이다."""
    pipe = make_pipe()
    pipe.process(msg("x1", "11:00", "010-5555-0101", "지우 삼촌인데요, 오늘 지우 데리러 가도 될까요?"))
    outs = pipe.process(msg("x3", "11:20", JIWOO_MOM, "네 삼촌 맞아요. 보내 주세요."))
    codes = [o.reason_code for o in outs]
    assert codes == ["pickup_confirmed_by_guardian", "question_answered_before_send"]
    assert store.read_ledger(child="지우", date=D1, item="하원")[0]["status"] == "확인됨"
    assert store.drafts(status="초안") == []                 # 이미 답을 받은 질문을 다시 승인해 보내지 않게


def test_no_question_no_link(make_pipe, store):
    pipe = make_pipe()
    pipe.process(msg("x1", "11:00", "010-5555-0101", "지우 삼촌인데요, 오늘 지우 데리러 가도 될까요?"))
    pipe.process({"id": "x2", "ts": ts(D1, "11:05"), "type": "teacher_decision",
                  "draft": {"recipient": "지우 엄마", "kind": "하원_확인"}, "decision": "reject", "reason": "전화함"})
    assert pickup_reply(store, {"child_id": store.child_id("지우")}, "네", D1) is None   # 선생님이 거절한 질문


@pytest.mark.parametrize("reply,yes", [
    ("네", True), ("넵", True), ("네네", True), ("ㅇㅇ", True), ("네 이모 맞아요. 보내 주세요.", True),
    ("보내셔도 돼요", True), ("아니요", False), ("아뇨", False), ("안 돼요", False),
    ("아니요, 할머니는 지금 지방에 계세요. 보내지 마세요.", False), ("모르는 사람이에요", False),
])
def test_short_replies_are_linked_to_open_question(make_pipe, store, reply, yes):
    pipe = make_pipe()
    _ask(pipe)
    ans = pickup_reply(store, {"child_id": store.child_id("지우")}, reply, D1)
    assert ans is not None and ans[1] is yes


def test_denied_pickup_alert_cannot_be_read_as_permission(make_pipe, store):
    pipe = make_pipe()
    _ask(pipe)
    out = [o for o in pipe.process(msg("x3", "11:20", JIWOO_MOM, "아니요 보내지 마세요")) if o.action == "alert"][0]
    assert out.reason.startswith("하원 인계 거절 · 보내지 않음")


def test_agent_written_cancelled_pickup_is_worded_as_refusal(store):
    """에이전트가 하원 줄을 '할머니 인계 / 취소됨'으로 써도 알림은 '보내지 않음'으로 읽혀야 한다."""
    from margin.pipeline import ledger_outcome
    cid = store.child_id("예준")
    res = store.update_ledger(cid, D1, "하원", "할머니 인계", "취소됨", at=ts(D1, "10:15"))
    o = ledger_outcome(store, "x", ts(D1, "10:15"), {"item": "하원"}, res, "alert", "예준 엄마")
    assert o.reason.startswith("하원 인계 거절 · 보내지 않음") and o.reason_code == "pickup_refused"


def test_agent_gets_open_question_with_guardian_reply(make_pipe, store):
    from margin.agent import AgentRunner
    pipe = make_pipe()
    _ask(pipe)
    contact = store.find_contact(JIWOO_MOM)
    q = AgentRunner._open_question(type("R", (), {"store": store})(), {"ts": ts(D1, "11:20")}, contact)
    assert q["open_question"]["kind"] == "하원_확인" and "삼촌" in q["open_question"]["asked"]


@pytest.mark.parametrize("text", ["네 아니요 잘 모르겠어요", "네, 그리고 내일 결석할게요", "오늘 날씨 춥네요"])
def test_ambiguous_reply_is_left_to_agent(make_pipe, store, text):
    pipe = make_pipe()
    _ask(pipe)
    assert pickup_reply(store, {"child_id": store.child_id("지우")}, text, D1) is None
