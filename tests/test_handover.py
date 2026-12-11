"""교사회의 인수인계: 원장님 공지 한 줄로 메모 초안(13:45) → 승인 후 전송, 회의 중 알림 담당, 15:00 복귀 요약. LLM 없음."""
import pytest

from margin import handover
from margin.drafts import NotApproved
from margin.plain import has_internal_terms

from conftest import ts

D = "2026-12-15"
NOTICE = "내일 14:00~15:00 교사회의가 있어요. 그 시간 동안 옆 반 박선생님이 아이들을 봐 주실 거예요."
MEETING = [{"child": "_class", "date": D, "item": "일반업무", "key": "교사회의",
            "content": "14:00~15:00 교사회의, 그동안 옆 반 박선생님이 아이들을 봄", "status": "예정", "quote": NOTICE}]


def msg(eid, date, hm, sender, text):
    return {"id": eid, "ts": ts(date, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


def med(eid, hm, child, t, sender="kn:c10-mom"):
    return {"id": eid, "ts": ts(D, hm), "type": "med_form", "channel": "kidsnote", "sender": sender,
            "form": {"child": child, "date": D, "medicine": "감기시럽", "dose": "2ml", "times": [t], "count": 1,
                     "storage": "실온", "signature": True}}


def tick(eid, hm):
    return {"id": eid, "ts": ts(D, hm), "type": "tick"}


@pytest.fixture
def day(make_pipe):
    """12/14 원장님 공지 → 12/15 이준 14:30 투약, 윤서 14:30 하원."""
    pipe = make_pipe({"n": MEETING, "p": [{"child": "윤서", "date": D, "item": "하원", "pickup_person": "아빠",
                                          "deadline": ts(D, "14:30"), "quote": "2시 반에 아빠가 일찍 데리러 갈게요"}]})
    notice = pipe.process(msg("n", "2026-12-14", "15:00", "010-0000-0901", NOTICE))
    pipe.process(med("m", "09:20", "이준", "14:30"))
    pipe.process(msg("p", D, "11:20", "010-0000-1111", "오늘 윤서 2시 반에 아빠가 일찍 데리러 갈게요."))
    return pipe, notice


def codes(outs):
    return [o.reason_code for o in outs]


def test_notice_says_what_will_happen(day):
    _, notice = day
    assert "13:45에 박선생님께 드릴 인수인계 메모 초안" in notice[0].reason


def test_no_memo_before_1345(day):
    pipe, _ = day
    assert "handover_memo_drafted" not in codes(pipe.process(tick("t1", "13:30")))
    assert not [d for d in pipe.store.drafts() if d["kind"] == "인수인계"]


def test_memo_at_1345_lists_only_the_meeting_window_and_needs_approval(day):
    pipe, _ = day
    pipe.process(med("m2", "09:30", "서아", "16:30", sender="kn:c01-mom"))   # 회의 뒤 투약 → 메모에 없음
    out = pipe.process(tick("t", "13:45"))
    memo = next(o for o in out if o.reason_code == "handover_memo_drafted")
    d = pipe.store.draft(memo.details["draft_id"])
    assert d["recipient"] == "옆 반 박선생님" and d["status"] == "초안"
    assert "14:30 이준 감기시럽 2ml (실온)" in d["content"]
    assert "14:30 윤서 아빠 인계" in d["content"]
    assert "도윤 우유" in d["content"]                  # 알레르기 아이
    assert "서아" not in d["content"].split("알레르기")[0]   # 16:30 투약은 회의 시간이 아님
    assert not has_internal_terms(d["content"], pipe.store)
    with pytest.raises(NotApproved):                    # 승인 없이 보내지 않는다
        pipe.outbox.send(d["id"], ts(D, "13:46"))
    # 한 번만 만든다
    assert "handover_memo_drafted" not in codes(pipe.process(tick("t2", "13:50")))


def test_memo_is_sent_only_after_teacher_approval(day):
    pipe, _ = day
    pipe.process(tick("t", "13:45"))
    out = pipe.process({"id": "a", "ts": ts(D, "13:50"), "type": "teacher_decision",
                        "draft": {"kind": "인수인계"}, "decision": "approve"})
    assert codes(out) == ["teacher_approved", "sent"]
    assert pipe.store.last_snapshot("옆 반 박선생님", D)["content_summary"].startswith("[인수인계]")


def test_absent_child_is_listed_and_left_out_of_allergies(make_pipe):
    pipe = make_pipe({"n": MEETING, "a": [{"child": "도윤", "date": D, "item": "출석", "content": "결석",
                                          "status": "예정", "quote": "도윤이 오늘 결석합니다"}]},
                     connected_at=ts(D, "07:00"))
    pipe.process(msg("n", "2026-12-14", "15:00", "010-0000-0901", NOTICE))
    pipe.process(msg("a", D, "08:00", "kn:c04-mom", "도윤이 오늘 결석합니다"))
    m = handover.meetings(pipe.store, D)[0]
    secs = dict(handover.sections(pipe.store, D, m.start, m.end))
    assert secs["결석"] == ["도윤"]
    assert not any(x.startswith("도윤") for x in secs["알레르기·대체식"])


def test_during_meeting_urgent_goes_to_covering_teacher_and_rest_waits(day):
    pipe, _ = day
    pipe.process(tick("t", "13:45"))
    unknown = pipe.process({"id": "u", "ts": ts(D, "14:20"), "type": "message", "channel": "sms",
                            "sender": "010-5555-0303", "text": "예준이 이모인데요. 지금 예준이 데리고 가도 될까요?"})
    assert unknown[0].reason.startswith("박선생님께 바로 알림")
    assert unknown[0].details["handover"]["to"] == "옆 반 박선생님"
    due = pipe.process(tick("t3", "14:31"))
    assert [o.reason_code for o in due if o.details.get("handover", {}).get("urgent")] == ["overdue", "overdue"]
    done = pipe.process({"id": "c", "ts": ts(D, "14:38"), "type": "teacher_action", "action": "med_check",
                         "child": "이준", "key": "감기시럽@14:30", "by": "박선생님"})
    assert done[0].reason == "박선생님 기록: 이준 투약 완료"
    report = next(o for o in done if o.reason_code == "awaiting_approval")
    assert report.details["handover"]["deferred"] and "15:00 복귀 요약에 모아" in report.reason


def test_outside_meeting_alerts_are_unchanged(day):
    pipe, _ = day
    out = pipe.process(tick("t", "13:30"))
    assert all("handover" not in (o.details or {}) for o in out)


def test_return_summary_at_1500_once(day):
    pipe, _ = day
    pipe.process(tick("t", "13:45"))
    pipe.process({"id": "w", "ts": ts(D, "14:28"), "type": "teacher_action", "action": "pickup_done",
                  "child": "윤서", "by": "박선생님"})
    pipe.process(tick("t3", "14:31"))
    out = pipe.process(tick("t4", "15:00"))
    ret = next(o for o in out if o.reason_code == "handover_return")
    secs = dict(ret.details["sections"])
    assert any("이준" in x for x in secs["박선생님께 바로 알린 일"])
    assert secs["회의 중 처리된 일"] == ["14:28 박선생님 기록: 윤서 하원 완료"]
    assert secs["남은 투약"] == ["14:30 이준 감기시럽 2ml (실온)"]   # 회의 중 못 끝낸 투약은 담임께 남은 일로
    assert secs["남은 하원"] == []                                    # 박선생님이 끝낸 하원은 빠진다
    assert not has_internal_terms(ret.reason, pipe.store)
    assert "handover_return" not in codes(pipe.process(tick("t5", "15:30")))


def test_no_meeting_no_handover(make_pipe):
    pipe = make_pipe(connected_at=ts(D, "07:00"))
    pipe.process(med("m", "09:20", "이준", "14:30"))
    for hm in ("13:45", "14:31", "15:00"):
        assert all(not o.reason_code.startswith("handover") and "handover" not in o.details
                   for o in pipe.process(tick(f"t{hm}", hm)))


def test_full_replay_handover_scene(full_replay):
    store, outs, _ = full_replay
    m = {}
    for o in outs:
        m.setdefault(o.event_id, []).append(o)
    assert [o.reason_code for o in m["e29t"]] == ["handover_memo_drafted"]   # 13:45 시각 확인에서
    assert [o.reason_code for o in m["e29a"]] == ["teacher_approved", "sent"]
    assert m["e30a"][0].details["handover"]["urgent"]
    assert m["e30e"][0].reason_code == "handover_return"
    assert [d for d in store.drafts() if d["kind"] == "인수인계"][0]["status"] == "전송됨"
