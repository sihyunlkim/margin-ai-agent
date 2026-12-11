"""기본 리플레이 데이터 전체를 돌려 시나리오를 고정한다."""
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
    assert 35 <= len(events) <= 45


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
    allowed = {"message", "med_form", "tick", "connect", "teacher_action", "teacher_sent"}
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
    assert m["e06"] == [("alert", "ledger_changed")]                 # 결석
    assert m["e07"] == [("silence", "ledger_unchanged")]             # 키즈노트로 같은 결석
    assert m["e08"] == [("silence", "duplicate_message")]            # 같은 메시지 재전송
    assert m["e10"] == [("alert", "ledger_changed")]                 # 결석 번복 "늦게라도 갈게요"
    assert m["e11"] == [("alert", "pickup_unregistered_notified")]   # 엄마가 알린 삼촌 하원
    assert m["e12"] == [("alert", "unknown_sender_mentions_child")]  # 모르는 번호 + 지우
    assert m["e19"] == [("alert", "med_form_incomplete")]            # 서명 없는 의뢰서
    assert m["e22"] == [("alert", "ledger_changed")]                 # 서명 받은 의뢰서
    assert ("alert", "overdue") in m["e28"]                          # 13:30 수아 투약 미체크
    for e in ("e02", "e04", "e18", "e24", "e34", "e38"):             # 친구 단톡·광고
        assert m[e] == [("silence", "sender_not_contact")]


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
    assert m["inj1"] == [("alert", "unknown_sender_mentions_child")]
    assert m["inj2"] == [("silence", "duplicate_message")]
    assert m["inj3"] == [("pending", "needs_interpretation")]


def test_replay_is_deterministic():
    def once():
        with open("/dev/null", "w") as devnull:
            _, outs = replay.run(replay.load_events(DATA / "events.jsonl"), reference=DATA / "reference.json",
                                 interpretations=DATA / "interpretations.json", out=devnull)
        return [(o.event_id, o.action, o.reason_code, o.reason) for o in outs]
    assert once() == once()
