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


def test_reply_before_asking_is_not_taken_as_answer(make_pipe, store):
    pipe = make_pipe()
    pipe.process(msg("x1", "11:00", "010-5555-0101", "지우 삼촌인데요, 오늘 지우 데리러 가도 될까요?"))
    assert store.read_ledger(child="지우", date=D1, item="하원")[0]["status"] == "보류"
    # 아직 승인·전송 전이라 '네'는 하원 답으로 보지 않는다
    assert pickup_reply(store, {"child_id": store.child_id("지우")}, "네 괜찮아요", D1) is None


@pytest.mark.parametrize("text", ["네 아니요 잘 모르겠어요", "네, 그리고 내일 결석할게요", "오늘 날씨 춥네요"])
def test_ambiguous_reply_is_left_to_agent(make_pipe, store, text):
    pipe = make_pipe()
    _ask(pipe)
    assert pickup_reply(store, {"child_id": store.child_id("지우")}, text, D1) is None
