"""2026-12-12 live 실행에서 나온 버그 재현: 조건부 답장, 다른 아이 보호자, 미리 체크한 교사회의, 두 번 나간 투약보고서."""
import pytest

import web
from margin import MessageInterpreter, Pipeline
from margin.agent import AgentRunner
from margin.offline import offline_models
from margin.rules import pickup_reply

from conftest import D1, ts

SEOA_MOM, SEOA_DAD, JIAN_MOM = "010-0000-1101", "010-0000-1201", "010-0000-1109"
D2 = "2026-12-15"


def msg(i, hm, sender, text):
    return {"id": i, "ts": ts(D1, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


def approve(i, hm, recipient):
    return {"id": i, "ts": ts(D1, hm), "type": "teacher_decision", "decision": "approve",
            "draft": {"recipient": recipient, "kind": "하원_확인"}}


def codes(outs):
    return [o.reason_code for o in outs]


def pickups(store, child):
    return store.read_ledger(child=child, date=D1, item="하원")


# ------------------------------------------------------------------ 1. 조건부 답장
def _ask_seoa(pipe):
    pipe.process(msg("q1", "13:00", "010-5555-0101", "서아도 제가 같이 데릴러 갈게요"))
    pipe.process(approve("q2", "13:01", "서아 엄마"))


def test_conditional_reply_is_not_permission_and_is_asked_again(make_pipe, store):
    pipe = make_pipe()
    _ask_seoa(pipe)
    outs = pipe.process(msg("q3", "13:05", SEOA_MOM, "혹시 하연이 삼촌분인가요? 하연이 삼촌분이면, 맞아요!"))
    assert codes(outs) == ["pickup_reply_unclear", "awaiting_approval"]
    assert pickups(store, "서아")[0]["status"] == "보류"
    ask = store.drafts(status="초안")[-1]
    assert ask["recipient"] == "서아 엄마" and "010-5555-0101" in ask["content"] and "'아니요'" in ask["content"]
    # 다시 물은 뒤 분명한 답이 오면 그때 정해진다
    pipe.process(approve("q4", "13:06", "서아 엄마"))
    assert codes(pipe.process(msg("q5", "13:08", SEOA_MOM, "아니요, 모르는 사람이에요")))[0] == "pickup_denied_by_guardian"
    assert pickups(store, "서아")[0]["status"] == "거절됨"


@pytest.mark.parametrize("reply,expected", [
    ("하연이 삼촌분이면 맞아요", None), ("삼촌이 맞으면 보내 주세요", None), ("네? 누구요?", None),
    ("네 아마 맞을 거예요", None), ("네 하연이 삼촌 맞아요", None),        # 다른 아이 이야기
    ("네, 오시면 보내 주세요", True), ("네 그러면 보내 주세요", True), ("네 맞아요", True),
    ("아니요, 혹시 누구세요? 보내지 마세요", False),                       # 거절은 되물어도 거절
])
def test_only_a_clear_yes_lets_the_child_go(make_pipe, store, reply, expected):
    pipe = make_pipe()
    _ask_seoa(pipe)
    ans = pickup_reply(store, store.find_contact(SEOA_MOM), reply, D1)
    assert ans is not None and ans[1] is expected


# ------------------------------------------------------------------ 2. 다른 아이 보호자의 하원 요청
PICKUP = {"child": "지안", "date": D1, "item": "하원", "pickup_person": "서아 엄마", "content": "서아 엄마 인계",
          "quote": "지안이도 제가 데릴러 갈게요!"}
TEXT = "지안이도 제가 데릴러 갈게요!"


@pytest.fixture(params=["code", "agent"])
def pipe2(request, make_pipe, store):
    """코드 경로와 에이전트 도구 경로가 같은 결과를 내야 한다."""
    mapping = {"p1": [PICKUP], "p2": [{**PICKUP, "quote": "지안이도 같이"}]}
    if request.param == "code":
        return make_pipe(mapping)
    main, analyst = offline_models()
    interp = MessageInterpreter(mapping)
    pipe = Pipeline(store, interp, agent=AgentRunner(store, main_model=main, analyst_model=analyst, interpreter=interp))
    pipe.process({"id": "connect", "ts": ts(D1, "07:00"), "type": "connect"})
    return pipe


def test_other_childs_guardian_cannot_change_pickup(pipe2, store):
    cid = store.child_id("지안")
    store.update_ledger(cid, D1, "하원", "아빠 인계", "예정", at=ts(D1, "09:00"))
    outs = pipe2.process(msg("p1", "10:00", SEOA_MOM, TEXT))
    assert codes(outs) == ["pickup_other_guardian_held", "awaiting_approval"]
    rows = {r["key"]: r for r in pickups(store, "지안")}
    assert (rows["default"]["content"], rows["default"]["status"]) == ("아빠 인계", "예정")   # 원래 하원은 그대로
    assert [r["status"] for k, r in rows.items() if k != "default"] == ["보류"]
    ask = store.drafts(status="초안")[-1]
    assert ask["recipient"] == "지안 엄마" and "서아 엄마가 지안 하원도 맡겠다고" in ask["content"]
    # 서아 아빠가 같은 말을 해도 같은 건으로 보고 또 묻지 않는다
    assert codes(pipe2.process(msg("p2", "10:05", SEOA_DAD, "서아 엄마가 갈 거예요, 지안이도 같이"))) == ["ledger_unchanged"]
    assert len(store.drafts(status="초안")) == 1


@pytest.mark.parametrize("reply,status,code", [
    ("네 맞아요. 서아 엄마께 보내 주세요", "확인됨", "pickup_confirmed_by_guardian"),   # 부탁한 사람을 부르는 말
    ("네, 보내 주세요", "확인됨", "pickup_confirmed_by_guardian"),
    ("아니요, 제가 갈게요", "거절됨", "pickup_denied_by_guardian"),
])
def test_own_guardian_settles_it(make_pipe, store, reply, status, code):
    pipe = make_pipe({"p1": [PICKUP]})
    pipe.process(msg("p1", "10:00", SEOA_MOM, TEXT))
    pipe.process(approve("a1", "10:01", "지안 엄마"))
    outs = pipe.process(msg("r1", "10:10", JIAN_MOM, reply))
    assert outs[0].reason_code == code
    row = pickups(store, "지안")[0]
    assert row["status"] == status and "서아 엄마" in row["content"] and "()" not in row["content"]


def test_own_guardian_naming_someone_new_still_works(make_pipe, store):
    pipe = make_pipe({"p1": [{**PICKUP, "child": "서아", "pickup_person": "삼촌", "quote": "삼촌이 가요"}]})
    assert codes(pipe.process(msg("p1", "10:00", SEOA_MOM, "오늘 삼촌이 가요"))) == ["pickup_unregistered_notified"]


# ------------------------------------------------------------------ 3. 끝나지 않은 교사회의 체크
def _meeting(d):
    return next(r for r in d.store.read_ledger(child="_class", date=D2, item="일반업무"))


def test_meeting_cannot_be_checked_before_it_ends():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e27")
    mid = _meeting(d)["id"]
    with pytest.raises(ValueError, match="15:00"):
        d.check(mid)
    with pytest.raises(ValueError, match="15:00"):
        d.edit_row({"op": "update", "ledger_id": mid, "content": _meeting(d)["content"], "status": "완료"})
    outs = d.pipe.process({"id": "t1", "ts": d.clock, "type": "teacher_action", "action": "mark_done", "child": "_class",
                           "date": D2, "item": "일반업무", "key": _meeting(d)["key"]})
    assert codes(outs) == ["meeting_not_over"] and _meeting(d)["status"] != "완료"
    d.step("scene", "e30e")
    seen = [o["reason_code"] for l in d.log for o in l["outcomes"]]
    assert "handover_memo_drafted" in seen and "handover_return" in seen
    d.check(mid)   # 끝난 뒤에는 체크된다
    assert _meeting(d)["status"] == "완료"


# ------------------------------------------------------------------ 4. 같은 약을 두 번 체크
def test_med_checked_twice_is_reported_once():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e14a")
    seoa = next(r for r in d.store.read_ledger(child="서아", date=D1, item="투약"))
    d.check(seoa["id"])
    report = next(x for x in d.store.drafts(status="초안") if x["ledger_id"] == seoa["id"])
    d.decide(report["id"], True, None)
    d.step("one")   # 대본의 13:02 서아 투약 체크
    assert d.log[-1]["event"]["id"] == "e14"
    assert [o["reason_code"] for o in d.log[-1]["outcomes"]] == ["already_done"]
    assert len([x for x in d.store.drafts() if x["kind"] == "투약보고서" and x["ledger_id"] == seoa["id"]]) == 1
