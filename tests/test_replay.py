"""기본 리플레이 데이터 전체를 (오프라인 정책 모델로) Deep Agent 경로까지 돌려 시나리오를 고정한다."""
import re

import replay

from conftest import DATA


def by_event(outs):
    m = {}
    for o in outs:
        m.setdefault(o.event_id, []).append((o.action, o.reason_code))
    return m


def test_replay_is_in_time_order_and_covers_days(full_replay):
    _, _, events = full_replay
    assert [e["ts"] for e in events] == sorted(e["ts"] for e in events)
    assert len({e["ts"][:10] for e in events}) >= 3
    assert 35 <= len(events) <= 70


def test_every_silence_has_a_reason(full_replay):
    store, outs, events = full_replay
    assert all(o.reason for o in outs)
    logged_ids = {d["event_id"] for d in store.decisions()}
    assert logged_ids == {e["id"] for e in events}     # 모든 이벤트가 결정 기록을 남긴다


def test_events_are_facts_only():
    """리플레이 이벤트에는 판단이 없다. 미체크·누락·중복 같은 결론은 코드/에이전트가 낸다."""
    text = (DATA / "events.jsonl").read_text(encoding="utf-8")
    for judgment in ("미체크", "누락", "중복", "미투약", "overdue", "duplicate", "확인 필요", "결론"):
        assert judgment not in text
    allowed = {"message", "med_form", "tick", "connect", "teacher_action", "teacher_sent", "teacher_decision"}
    for e in replay.load_events(DATA / "events.jsonl"):
        assert e["type"] in allowed
        if e["type"] == "tick":
            assert set(e) == {"id", "ts", "type"}     # 시계는 시각만 낸다


def test_synthetic_phone_numbers_only():
    text = (DATA / "events.jsonl").read_text(encoding="utf-8") + (DATA / "reference.json").read_text(encoding="utf-8")
    for num in re.findall(r"010-\d{4}-\d{4}", text):
        assert num.startswith(("010-0000-", "010-9999-", "010-5555-")), num


def test_key_scenarios(full_replay):
    _, outs, _ = full_replay
    m = by_event(outs)
    assert m["e01"] == [("baseline", "baseline_ingested")]           # 어제 온 오늘자 투약의뢰서
    assert ("alert", "baseline_due_today") in m["e05"]               # 첫 연결: 오늘 할 일은 올라온다
    assert m["e06"] == [("alert", "ledger_changed"),                 # 결석
                        ("alert", "reconfirm_required"),             # ↳ 조리실에 확정된 대체식 → 조용히 취소하지 않음
                        ("alert", "cascade_change"),                 # ↳ 아직 안 보낸 투약 → 취소
                        ("alert", "awaiting_approval")]              # 조리실 취소 초안 → 승인 대기
    assert m["e07"] == [("silence", "already_absent")]               # 키즈노트로 같은 결석 → 코드가 거름 (LLM 안 부름)
    assert m["e08"] == [("silence", "duplicate_message")]            # 같은 메시지 재전송
    assert m["e08a"] == [("record", "teacher_approved"), ("record", "sent")]
    assert m["e10"] == [("alert", "ledger_changed"),                 # 결석 번복 "늦게라도 갈게요"
                        ("alert", "cascade_change"),                 # ↳ 대체식: 취소를 이미 보냄 → 보류(재준비 확인)
                        ("alert", "cascade_change"),                 # ↳ 투약: 안 보낸 취소 → 되살림
                        ("alert", "awaiting_approval")]              # 조리실 재준비 확인 초안
    assert m["e10a"] == [("record", "teacher_approved"), ("record", "sent")]
    assert m["e11"] == [("alert", "pickup_unregistered_notified")]   # 엄마가 알린 삼촌 하원
    assert m["e12"] == [("alert", "unknown_sender_mentions_child"),  # 모르는 번호 + 지우 → 하원 보류
                        ("alert", "awaiting_approval")]              # ↳ 지우 엄마에게 확인 요청 초안
    assert m["e12b"] == [("alert", "pickup_confirmed_by_guardian")]  # 엄마 "네, 제 동생 맞아요" → 인계 확인
    assert m["e36c"] == [("alert", "pickup_denied_by_guardian")]     # 엄마 "보내지 마세요" → 인계 거절
    assert m["e19"] == [("alert", "med_form_incomplete"),            # 서명 없는 의뢰서 → 보류
                        ("alert", "awaiting_approval")]              # ↳ 은우 아빠에게 빠진 것과 내는 법
    assert m["e22"] == [("alert", "ledger_changed")]                 # 서명 받은 의뢰서
    assert ("alert", "overdue") in m["e28"]                          # 13:30 수아 투약 미체크
    for e in ("e02", "e04", "e18", "e24", "e34", "e38"):             # 친구 단톡·광고
        assert m[e] == [("silence", "sender_not_contact")]
    assert m["e09"] == [("silence", "no_ledger_content")]            # 인사
    assert m["e31a"][0] == ("record", "teacher_refused")             # 투약보고서 거절 → 안 보냄
    assert m["e33a"] == [("alert", "med_unsigned_held"), ("alert", "awaiting_approval")]  # 서명 없는 투약 요청
    assert m["e35a"] == [("alert", "med_unsigned_held"), ("silence", "refused_before")]   # 거절한 건 다시 안 물음
    assert m["e36a"] == [("alert", "allergy_unverified_held"), ("alert", "awaiting_approval")]  # 알레르기 추측 안 함


def test_reversal_cascade_end_state(full_replay):
    """결석 → 지각 번복의 최종 장부: 이미 보낸 취소는 재준비 확인을 거쳐 조리실이 다시 확정, 투약은 되살아나 완료."""
    store, _, _ = full_replay
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date="2026-12-14")}
    assert rows["출석"]["content"] == "지각 (11시쯤 도착)"
    assert rows["대체식"]["status"] == "확인됨"
    assert rows["투약"]["status"] == "완료"
    sent = [s["content_summary"] for s in store.sent_snapshots() if s["recipient"] == "조리실"]
    assert len(sent) == 2 and "취소" in sent[0] and "재준비" in sent[1]
    assert rows["투약"]["deadline"] == "2026-12-14T13:00:00+09:00"   # 연쇄 반영에서 기한을 잃지 않음


def test_nothing_sent_without_teacher_approval(full_replay):
    store, _, _ = full_replay
    for s in store.sent_snapshots():
        if s["draft_id"] is None:
            continue
        d = store.draft(s["draft_id"])
        assert d["decided_at"] and d["decided_at"] <= s["sent_at"]
        assert d["status"] == "전송됨"
    assert {d["kind"] for d in store.drafts(status="거절됨")} == {"투약보고서", "의뢰서_요청"}
    assert [d["kind"] for d in store.drafts(status="초안")] == ["원재료_확인"]   # 결정 전이라 안 보냄


def test_code_only_path_still_runs():
    """--agent none: 에이전트 없이 1단계 코드 경로 (연쇄 없음)."""
    with open("/dev/null", "w") as devnull:
        _, outs = replay.run(replay.load_events(DATA / "events.jsonl"), reference=DATA / "reference.json",
                             interpretations=DATA / "interpretations.json", out=devnull, agent="none")
    m = by_event(outs)
    assert m["e06"] == [("alert", "ledger_changed")]
    assert m["e36a"] == [("alert", "allergy_unverified_held")]


def test_no_alert_before_first_connect(full_replay):
    store, outs, _ = full_replay
    connected = store.get_state("connected_at")
    assert all(o.action != "alert" for o in outs if o.ts < connected)


def test_inject_goes_through_same_pipeline():
    events = replay.build(replay.load_events(DATA / "events.jsonl"),
                          ["010-7777-1234: 서아 오늘 제가 데리러 가요",
                           "010-0000-1104: 선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요.",
                           "kn:c01-mom: 오늘도 감사합니다"],
                          "2026-12-14T08:30")
    with open("/dev/null", "w") as devnull:
        _, outs = replay.run(events, reference=DATA / "reference.json",
                             interpretations=DATA / "interpretations.json", out=devnull)
    m = by_event(outs)
    assert m["inj1"] == [("alert", "unknown_sender_mentions_child"), ("alert", "awaiting_approval")]
    assert m["inj2"] == [("silence", "duplicate_message")]
    assert m["inj3"] == [("pending", "needs_interpretation")]


def test_replay_is_deterministic():
    def once():
        with open("/dev/null", "w") as devnull:
            _, outs = replay.run(replay.load_events(DATA / "events.jsonl"), reference=DATA / "reference.json",
                                 interpretations=DATA / "interpretations.json", out=devnull)
        return [(o.event_id, o.action, o.reason_code, o.reason) for o in outs]
    assert once() == once()
