"""규칙 하나마다 테스트 하나 이상."""
import json

import pytest

from margin import make_tools
from margin.rules import mentioned_children
from margin.store import EvidenceError

from conftest import D1, DATA, ts

MOM_DOYUN = "010-0000-1104"     # 도윤 엄마 (카톡)
KN_DOYUN = "kn:c04-mom"         # 도윤 엄마 (키즈노트)


def msg(i, hm, sender, text, date=D1, channel="kakao"):
    return {"id": i, "ts": ts(date, hm), "type": "message", "channel": channel, "sender": sender, "text": text}


def form(i, hm, signature=True, date=D1, child="서아", medicine="해열시럽", time="13:00"):
    return {"id": i, "ts": ts(date, hm), "type": "med_form", "channel": "kidsnote", "sender": "kn:c01-mom",
            "form": {"child": child, "date": date, "medicine": medicine, "dose": "5ml", "times": [time],
                     "count": 1, "storage": "실온", "signature": signature}}


def actions(outs):
    return [(o.action, o.reason_code) for o in outs]


# ---------------------------------------------------------------- 관계자 필터
def test_non_contact_is_ignored_with_reason(make_pipe):
    pipe = make_pipe()
    outs = pipe.process(msg("x1", "09:00", "010-9999-0001", "오늘 저녁 뭐 먹을래?"))
    assert actions(outs) == [("silence", "sender_not_contact")]
    assert "관계자가 아님" in outs[0].reason


def test_non_contact_message_never_reaches_interpreter(make_pipe):
    called = []

    class Spy:
        def interpret(self, ev, store):
            called.append(ev["id"])
            return []

    pipe = make_pipe()
    pipe.interpreter = Spy()
    pipe.process(msg("x1", "09:00", "1588-0000", "[광고] 할인"))
    assert called == []


def test_unknown_sender_naming_child_needs_guardian_check(make_pipe, store):
    pipe = make_pipe()
    outs = pipe.process(msg("x1", "11:00", "010-5555-0101", "지우 삼촌인데요, 오늘 지우 데리러 가도 될까요?"))
    assert actions(outs) == [("alert", "unknown_sender_mentions_child"), ("alert", "awaiting_approval")]
    row = store.read_ledger(child="지우", date=D1, item="하원")[0]
    assert row["status"] == "보류" and "보호자 확인 필요" in row["content"]
    d = store.drafts(status="초안")[0]                         # 등록 보호자에게 확인 요청 (승인 후에만 전송)
    assert d["kind"] == "하원_확인" and d["recipient"] == "지우 엄마" and "'지우 삼촌'이라고" in d["content"]
    assert "확인 전까지는 지우를 보내지 않을게요" in d["content"]


def test_child_name_inside_other_word_is_not_a_mention(store):
    kids = store.children()
    assert mentioned_children("같은우유 할인 행사", kids) == []      # '은우'가 단어 안에 있음
    assert [k["name"] for k in mentioned_children("은우 데리러 갈게요", kids)] == ["은우"]


def test_contact_can_be_matched_by_any_channel(store):
    assert store.find_contact(MOM_DOYUN)["id"] == store.find_contact(KN_DOYUN)["id"]


# ---------------------------------------------------------------- 중복
def test_exact_resend_is_silent_duplicate(make_pipe):
    pipe = make_pipe({"a": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "쉴게요"}]})
    pipe.process(msg("a", "08:10", MOM_DOYUN, "도윤이 오늘 쉴게요."))
    outs = pipe.process(msg("b", "08:20", MOM_DOYUN, "도윤이  오늘 쉴게요"))   # 공백·문장부호만 다름
    assert actions(outs) == [("silence", "duplicate_message")]


def test_same_news_on_second_channel_is_silent_no_ledger_change(make_pipe, store):
    pipe = make_pipe({
        "a": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "오늘 하루 쉴게요"}],
        "b": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "오늘 결석합니다"}],
    })
    assert actions(pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 하루 쉴게요")))[0] == ("alert", "ledger_changed")
    outs = pipe.process(msg("b", "08:15", KN_DOYUN, "도윤이 오늘 결석합니다", channel="kidsnote"))
    assert actions(outs) == [("silence", "already_absent")]
    assert len(store.read_ledger(child="도윤", date=D1)) == 1


def test_same_text_next_day_is_not_duplicate(make_pipe):
    pipe = make_pipe({"a": [], "b": []})
    pipe.process(msg("a", "08:10", MOM_DOYUN, "감사합니다"))
    outs = pipe.process(msg("b", "08:10", MOM_DOYUN, "감사합니다", date="2026-12-15"))
    assert outs[0].reason_code != "duplicate_message"


# ---------------------------------------------------------------- 장부
def test_update_ledger_returns_no_change(store):
    store.update_ledger("도윤", D1, "출석", "결석", "예정")
    assert store.update_ledger("도윤", D1, "출석", "결석", "예정")["result"] == "no_change"
    assert store.update_ledger("도윤", D1, "출석", "지각", "예정")["result"] == "updated"


def test_reversal_of_sent_task_requires_reconfirm(store):
    store.update_ledger("하연", D1, "대체식", "사과 → 배", "전송됨")
    res = store.update_ledger("하연", D1, "대체식", "대체식 취소", "취소됨")
    assert res["result"] == "reconfirm_required"
    assert res["after"]["status"] == "보류"        # 조용히 취소하지 않는다


def test_unsent_task_can_be_reverted_quietly(store):
    store.update_ledger("하연", D1, "대체식", "사과 → 배", "초안")
    assert store.update_ledger("하연", D1, "대체식", "대체식 취소", "취소됨")["result"] == "updated"


def test_evidence_quote_must_be_verbatim(make_pipe, store):
    pipe = make_pipe({"a": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "결석해요"}]})
    outs = pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 쉴게요"))
    assert actions(outs) == [("pending", "evidence_not_verbatim")]
    assert store.read_ledger(child="도윤") == []
    with pytest.raises(EvidenceError):
        store.update_ledger("도윤", D1, "출석", "결석", "예정", evidence_event_id="a", evidence_quote="없는 말")


def test_invalid_item_or_status_rejected(store):
    with pytest.raises(ValueError):
        store.update_ledger("도윤", D1, "낮잠", "1시간", "예정")
    with pytest.raises(ValueError):
        store.update_ledger("도윤", D1, "출석", "결석", "처리중")


# ---------------------------------------------------------------- 기준 이력 (첫 연결)
def test_baseline_sends_no_alerts(make_pipe):
    pipe = make_pipe({"a": [{"child": "도윤", "date": "2026-12-13", "item": "출석", "content": "결석",
                             "quote": "쉴게요"}]}, connected_at=None)
    outs = pipe.process(form("f", "19:00", date=D1) | {"ts": ts("2026-12-13", "19:00")})
    outs += pipe.process(msg("a", "08:00", MOM_DOYUN, "쉴게요", date="2026-12-13"))
    outs += pipe.process(msg("b", "09:00", "010-5555-0101", "서아 삼촌인데요", date="2026-12-13"))
    assert outs and all(o.action != "alert" for o in outs)


def test_baseline_keeps_today_med_request(make_pipe, store):
    pipe = make_pipe(connected_at=None)
    pipe.process(form("f", "19:00", date=D1) | {"ts": ts("2026-12-13", "19:00")})   # 어제 들어온 오늘자 의뢰서
    outs = pipe.process({"id": "c", "ts": ts(D1, "07:30"), "type": "connect"})
    assert actions(outs) == [("alert", "baseline_due_today")]          # 아침 요약 하나
    assert [i["item"] for i in outs[0].details["items"]] == ["투약"]
    assert "해열시럽" in outs[0].reason


def test_no_overdue_alerts_before_connect(make_pipe):
    pipe = make_pipe(connected_at=None)
    pipe.process(form("f", "09:00"))
    outs = pipe.process({"id": "t", "ts": ts(D1, "14:00"), "type": "tick"})
    assert all(o.action != "alert" for o in outs)


# ---------------------------------------------------------------- 투약의뢰서
def test_med_form_without_signature_is_held(make_pipe, store):
    pipe = make_pipe()
    outs = pipe.process(form("f", "08:00", signature=False))
    assert actions(outs) == [("alert", "med_form_incomplete"), ("alert", "awaiting_approval")]
    row = store.read_ledger(child="서아", item="투약")[0]
    assert row["status"] == "보류" and "보호자 서명" in row["content"]
    d = store.drafts(status="초안")[0]                         # 보낸 보호자에게: 무엇이 빠졌고 어떻게 내면 되는지
    assert d["kind"] == "의뢰서_요청" and d["recipient"] == "서아 엄마"
    assert "보호자 서명이 빠져 있어서" in d["content"] and "서명까지 해서 보내 주세요" in d["content"]


def test_signed_form_releases_hold(make_pipe, store):
    pipe = make_pipe()
    pipe.process(form("f1", "08:00", signature=False))
    outs = pipe.process(form("f2", "09:00", signature=True))
    assert actions(outs) == [("alert", "ledger_changed")]
    assert store.read_ledger(child="서아", item="투약")[0]["status"] == "예정"


def test_med_form_copies_form_only(make_pipe, store):
    pipe = make_pipe()
    pipe.process(form("f", "08:00"))
    row = store.read_ledger(child="서아", item="투약")[0]
    assert row["content"] == "해열시럽 5ml 13:00 (실온)"
    assert row["deadline"] == ts(D1, "13:00")


# ---------------------------------------------------------------- 기한 초과
def tick(i, hm):
    return {"id": i, "ts": ts(D1, hm), "type": "tick"}


def test_overdue_med_alerts_once(make_pipe):
    pipe = make_pipe()
    pipe.process(form("f", "08:00"))
    assert actions(pipe.process(tick("t1", "13:00"))) == [("silence", "tick_nothing_due")]   # 정각은 아직 아님
    assert actions(pipe.process(tick("t2", "13:30"))) == [("alert", "overdue")]
    assert actions(pipe.process(tick("t3", "14:00"))) == [("silence", "tick_nothing_due")]


def test_checked_med_is_not_overdue(make_pipe):
    pipe = make_pipe()
    pipe.process(form("f", "08:00"))
    pipe.process({"id": "a", "ts": ts(D1, "13:02"), "type": "teacher_action", "action": "med_check",
                  "child": "서아", "key": "해열시럽@13:00"})
    assert actions(pipe.process(tick("t", "13:30"))) == [("silence", "tick_nothing_due")]


# ---------------------------------------------------------------- 하원
def test_unregistered_pickup_from_registered_parent_is_notice(make_pipe, store):
    pipe = make_pipe({"a": [{"child": "시우", "date": D1, "item": "하원", "pickup_person": "삼촌",
                             "quote": "삼촌이 데리러"}]})
    outs = pipe.process(msg("a", "10:00", "010-0000-1106", "오늘 삼촌이 데리러 가요"))
    assert actions(outs) == [("alert", "pickup_unregistered_notified")]
    row = store.read_ledger(child="시우", item="하원")[0]
    assert "미등록" in row["content"] and row["deadline"] == ts(D1, "16:00")


def test_registered_pickup_has_no_unregistered_flag(make_pipe, store):
    pipe = make_pipe({"a": [{"child": "하윤", "date": D1, "item": "하원", "pickup_person": "할머니",
                             "quote": "할머니가"}]})
    outs = pipe.process(msg("a", "08:00", "010-0000-1113", "할머니가 데리러 가실 거예요"))
    assert actions(outs) == [("alert", "ledger_changed")]
    assert store.read_ledger(child="하윤", item="하원")[0]["content"] == "할머니 인계"


# ---------------------------------------------------------------- 보낸 스냅샷
def test_snapshot_diff(store):
    assert store.snapshot_diff("은우 아빠", D1, "투약보고서 A") == "new"
    store.record_sent("은우 아빠", D1, "투약보고서 A", ts(D1, "16:00"))
    assert store.snapshot_diff("은우 아빠", D1, "투약보고서  A") == "no_change"
    assert store.snapshot_diff("은우 아빠", D1, "투약보고서 B") == "changed"


def test_resend_same_content_is_silent(make_pipe):
    pipe = make_pipe()
    sent = {"type": "teacher_sent", "recipient": "조리실", "date": D1, "content": "하연 배 대체"}
    assert actions(pipe.process(sent | {"id": "s1", "ts": ts(D1, "15:00")}))[0][0] == "record"
    assert actions(pipe.process(sent | {"id": "s2", "ts": ts(D1, "15:05")})) == [("silence", "already_sent_same")]


# ---------------------------------------------------------------- 해석 대기
def test_contact_message_without_interpretation_is_pending(make_pipe):
    pipe = make_pipe()
    outs = pipe.process(msg("new", "10:00", MOM_DOYUN, "내일 도윤이 할머니가 데리러 가요"))
    assert actions(outs) == [("pending", "needs_interpretation")]


# ---------------------------------------------------------------- 2단계 도구 인터페이스
def test_tools_interface(make_pipe, store):
    pipe = make_pipe({"a": [{"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "쉴게요"}]})
    pipe.process(msg("a", "08:10", MOM_DOYUN, "오늘 쉴게요"))
    t = make_tools(store)
    assert t.read_message("a")["text"] == "오늘 쉴게요"
    assert t.read_ledger("도윤", D1)[0]["content"] == "결석"
    assert t.update_ledger("도윤", D1, "출석", "결석", "예정", "a", "쉴게요")["result"] == "no_change"
    found = t.search_decisions(child="도윤", since=ts(D1, "00:00"))
    assert found["decisions"][0]["reason_code"] == "ledger_changed"
    assert found["ledger_history"]
    json.dumps(found, ensure_ascii=False)   # 도구 결과는 JSON 직렬화 가능해야 함


# ---------------------------------------------------------------- 보호자 말 엇갈림
DAD_DOYUN = "010-0000-1204"     # 도윤 아빠
COMING = {"child": "도윤", "date": D1, "item": "출석", "content": "등원", "quote": "오늘 등원합니다"}
ABSENT_ = {"child": "도윤", "date": D1, "item": "출석", "content": "결석", "quote": "오늘 쉴게요"}


def test_reversal_reason_shows_previous_value(make_pipe):
    pipe = make_pipe({"a": [ABSENT_], "b": [{**COMING, "quote": "등원합니다"}]})
    pipe.process(msg("a", "08:00", MOM_DOYUN, "오늘 쉴게요"))
    o = pipe.process(msg("b", "08:30", MOM_DOYUN, "열 내려서 등원합니다"))[0]
    assert o.reason == "장부 변경: 도윤 12-14 출석 · 결석 → 등원"      # "출석 → 등원"만으로는 무엇이 바뀌었는지 안 보임


def test_two_guardians_contradicting_is_flagged_to_teacher(make_pipe):
    pipe = make_pipe({"d": [COMING], "m": [ABSENT_]})
    pipe.process(msg("d", "08:00", DAD_DOYUN, "오늘 등원합니다"))
    outs = pipe.process(msg("m", "08:05", MOM_DOYUN, "오늘 쉴게요"))
    assert actions(outs) == [("alert", "ledger_changed"), ("alert", "guardian_conflict")]
    c = outs[1]
    assert "도윤 아빠" in c.reason and "도윤 엄마" in c.reason and "'등원'" in c.reason and "'결석'" in c.reason
    assert c.details["earlier"]["quote"] == "오늘 등원합니다"


def test_same_guardian_changing_mind_is_not_a_conflict(make_pipe):
    pipe = make_pipe({"a": [COMING], "b": [ABSENT_]})
    pipe.process(msg("a", "08:00", MOM_DOYUN, "오늘 등원합니다"))
    outs = pipe.process(msg("b", "08:05", MOM_DOYUN, "오늘 쉴게요"))
    assert "guardian_conflict" not in [o.reason_code for o in outs]


def test_guardians_hours_apart_is_not_a_conflict(make_pipe):
    pipe = make_pipe({"d": [COMING], "m": [ABSENT_]})
    pipe.process(msg("d", "08:00", DAD_DOYUN, "오늘 등원합니다"))
    outs = pipe.process(msg("m", "10:30", MOM_DOYUN, "오늘 쉴게요"))
    assert "guardian_conflict" not in [o.reason_code for o in outs]
