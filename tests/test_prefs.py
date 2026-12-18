"""선생님 개인 설정(알림 시점)과 반 기본값. 설정은 알림의 '때'만 바꾸고, 장부·보류·승인 규칙은 그대로여야 한다."""
from __future__ import annotations

import pytest

import replay
from margin import Store, prefs
from conftest import DATA, D1, ts

FOCUS = {"med_pickup": "now", "low": "lunch", "class_time": {"start": "10:00", "end": "12:00"}, "onboarded": True}
CALM = {"med_pickup": "hourly", "low": "log", "class_time": {"start": "10:00", "end": "12:00"}, "onboarded": True}


def run_replay(p: dict | None = None, setup=None):
    store = Store(":memory:")
    store.load_reference(DATA / "reference.json")
    if p:
        prefs.save(store, p)
    if setup:
        setup(store)
    pipe = replay.make_pipeline(store, DATA / "interpretations.json", "offline")
    outs = []
    for ev in sorted(replay.load_events(DATA / "events.jsonl"), key=lambda e: e["ts"]):
        outs += pipe.process(ev)
    return store, outs, pipe


def by_event(outs):
    m = {}
    for o in outs:
        m.setdefault(o.event_id, []).append(o)
    return m


def route(o):
    return (o.details or {}).get("route")


# ---------------------------------------------------------------------- 기본값은 지금과 똑같이
def test_default_prefs_route_nothing():
    store, outs, _ = run_replay()
    assert prefs.load(store) == prefs.DEFAULTS
    assert not any(route(o) for o in outs)
    assert not any(o.reason_code == "digest" for o in outs)


# ---------------------------------------------------------------------- 같은 장면, 다른 설정 → 다른 알림
def test_class_time_holds_routine_alerts_but_not_child_safety():
    _, outs, _ = run_replay(FOCUS)
    ev = by_event(outs)
    e11 = next(o for o in ev["e11"] if o.action == "alert")          # 10:05 시우 삼촌 하원 (등록 보호자가 알려 줌)
    assert route(e11)["mode"] == "digest" and route(e11)["deliver_at"] == ts(D1, "12:00")
    e12 = next(o for o in ev["e12"] if o.reason_code == "unknown_sender_mentions_child")   # 11:00 모르는 번호
    assert route(e12)["mode"] == "now" and "아이 안전" in route(e12)["why"]
    e10b = next(o for o in ev["e10b"] if o.action == "alert")        # 09:50 대체식 확정 (급하지 않은 일)
    assert route(e10b)["mode"] == "digest" and route(e10b)["deliver_at"] == ts(D1, "12:30")
    # 수업 전 도윤 결석·번복 연쇄는 설정과 무관하게 바로 (투약·하원 = 바로)
    assert not any(route(o) for o in ev["e06"] + ev["e10"])


def test_digest_delivers_held_alerts_once_at_first_event_after_slot():
    _, outs, _ = run_replay(FOCUS)
    digests = [o for o in outs if o.reason_code == "digest"]
    first = digests[0]
    assert first.event_id == "e13" and first.action == "alert"      # 12:00·12:30 뒤 첫 이벤트 (13:00 시각 확인)
    assert any("시우 하원" in line for line in first.details["lines"])
    assert any("도윤 대체식" in line for line in first.details["lines"])
    ids = [i for d in digests for i in d.details["decision_ids"]]
    assert len(ids) == len(set(ids))   # 한 번만


def test_hourly_batches_morning_med_forms_into_one_digest():
    _, outs, _ = run_replay(CALM)
    ev = by_event(outs)
    for eid in ("e22", "e22a", "e23"):   # 12/15 09:10·09:20·09:40 투약의뢰서
        r = route(next(o for o in ev[eid] if o.action == "alert" and o.reason_code != "digest"))
        assert r["mode"] == "digest" and r["deliver_at"] == ts("2026-12-15", "10:00")
    d = next(o for o in ev["e24"] if o.reason_code == "digest")
    assert len(d.details["items"]) == 3


def test_log_only_low_items_never_alert():
    store, outs, _ = run_replay(CALM)
    e10b = next(o for o in by_event(outs)["e10b"] if o.item == "대체식")
    assert route(e10b)["mode"] == "log"
    logged = {d["id"] for d in store.decisions() if ((d["details"] or {}).get("route") or {}).get("mode") == "log"}
    digested = {i for d in store.decisions(reason_code="digest") for i in d["details"]["decision_ids"]}
    assert logged and not logged & digested
    assert prefs.logged_only(store, D1)


def test_timed_item_is_not_held_past_its_deadline(make_pipe, store):
    """1시간마다 모아도 30분 안에 할 일은 바로 (설정이 안전보다 앞서지 않게)."""
    pipe = make_pipe()
    prefs.save(store, {"med_pickup": "hourly"})
    form = {"child": "서아", "date": D1, "medicine": "해열시럽", "dose": "5ml", "times": ["10:40"], "count": 1,
            "storage": "실온", "signature": True}
    outs = pipe.process({"id": "m1", "ts": ts(D1, "10:20"), "type": "med_form", "channel": "kidsnote",
                         "sender": "kn:c01-mom", "form": form})
    r = route(next(o for o in outs if o.action == "alert"))
    assert r["mode"] == "now" and "10:40" in r["why"]


def test_cascade_follows_its_parent_alert():
    _, outs, _ = run_replay(CALM)
    e06 = [o for o in by_event(outs)["e06"] if o.action == "alert" and o.reason_code != "awaiting_approval"]
    assert {route(o)["deliver_at"] for o in e06} == {ts(D1, "09:00")}


# ---------------------------------------------------------------------- 설정은 때만 바꾼다 (안전 규칙 그대로)
@pytest.mark.parametrize("p", [FOCUS, CALM])
def test_prefs_change_only_timing_never_ledger_drafts_or_sends(p):
    base_store, base_outs, _ = run_replay()
    store, outs, _ = run_replay(p)
    strip = lambda rows, cols: [tuple(r[c] for c in cols) for r in rows]   # noqa: E731
    cols = ("child_id", "date", "item", "key", "content", "status", "deadline")
    assert strip(store.read_ledger(), cols) == strip(base_store.read_ledger(), cols)
    dcols = ("recipient", "kind", "content", "status")
    assert strip(store.drafts(), dcols) == strip(base_store.drafts(), dcols)
    assert strip(store.sent_snapshots(), ("recipient", "content_summary")) == \
        strip(base_store.sent_snapshots(), ("recipient", "content_summary"))
    # 같은 판단 (알림·보류·침묵 이유 코드), 모아 보기만 더해진다
    # (모아 보기가 나간 시각 확인 이벤트는 '할 일 없음' 침묵 대신 모아 보기만 남는다)
    key = lambda xs: [(o.event_id, o.action, o.reason_code) for o in xs   # noqa: E731
                      if o.reason_code not in ("digest", "tick_nothing_due", "no_effect")]
    assert key(outs) == key(base_outs)
    for code in ("med_unsigned_held", "med_form_incomplete", "unknown_sender_mentions_child", "awaiting_approval"):
        assert sum(o.reason_code == code for o in outs) == sum(o.reason_code == code for o in base_outs)


def test_safety_alerts_are_never_routed_away():
    _, outs, _ = run_replay(CALM)
    for o in outs:
        if o.action == "alert" and o.reason_code in prefs.SAFETY_CODES:
            assert (route(o) or {"mode": "now"})["mode"] == "now", o.reason


# ---------------------------------------------------------------------- 설정 바꾸기는 장부 기록에 남는다
def test_pref_change_is_logged_with_before_and_after(make_pipe, store):
    pipe = make_pipe()
    out = pipe.process({"id": "p1", "ts": ts(D1, "07:10"), "type": "teacher_prefs", "prefs": FOCUS})
    rec = next(o for o in out if o.reason_code == "prefs_changed")
    assert rec.action == "record" and "수업 시간" in rec.reason and "승인" in rec.reason
    assert rec.details["before"]["low"] == "now" and rec.details["after"]["low"] == "lunch"
    out = pipe.process({"id": "p2", "ts": ts(D1, "07:11"), "type": "teacher_prefs", "prefs": {"low": "pickup"}})
    rec = next(o for o in out if o.reason_code == "prefs_changed")
    assert rec.details["changes"] == ["대체식·공지 같은 급하지 않은 일: 점심 12:30에 모아서 → 하원 전 15:30에 모아서"]
    assert store.decisions(reason_code="prefs_changed")[-1]["details"]["after"]["low"] == "pickup"
    out = pipe.process({"id": "p3", "ts": ts(D1, "07:12"), "type": "teacher_prefs", "prefs": {"low": "pickup"}})
    assert out[0].reason_code == "prefs_unchanged"


def test_bad_prefs_are_refused(store):
    with pytest.raises(ValueError):
        prefs.save(store, {"low": "midnight"})
    with pytest.raises(ValueError):
        prefs.save(store, {"class_time": {"start": "12:00", "end": "10:00"}})


# ---------------------------------------------------------------------- 반 기본값
def test_baseline_is_seeded_from_reference(store):
    b = store.baseline("지안")
    assert b["pickup_time"] == "16:00"
    assert {g["relation"] for g in b["guardians"]} == {"엄마", "아빠"}
    assert b["allergies"][0]["allergen"] == "땅콩"
    assert b["regular_meds"][0]["medicine"] == "에피펜"
    assert store.baseline("윤서")["pickup_time"] == "17:30"


def test_baseline_change_is_logged_and_changes_pickup_judgement():
    """시우 삼촌을 등록 보호자로 넣으면 같은 메시지(e11)가 '미등록 보호자'가 아니게 된다."""
    _, base, _ = run_replay()
    assert next(o for o in by_event(base)["e11"] if o.action == "alert").reason_code == "pickup_unregistered_notified"

    def add_uncle(store):
        pipe = replay.make_pipeline(store, DATA / "interpretations.json", "none")
        out = pipe.process({"id": "b1", "ts": "2026-12-13T18:00:00+09:00", "type": "teacher_baseline", "child": "c06",
                            "guardians": [{"relation": "엄마"}, {"relation": "아빠"}, {"relation": "삼촌", "can_pickup": True}]})
        assert out[0].reason_code == "baseline_changed" and "보호자 추가: 삼촌" in out[0].reason

    store, outs, _ = run_replay(setup=add_uncle)
    e11 = next(o for o in by_event(outs)["e11"] if o.action == "alert")
    assert e11.reason_code == "ledger_changed" and "미등록" not in e11.reason
    # 연락처는 그대로 이어진다 (엄마·아빠 연락처가 지워지지 않음)
    assert {g["relation"]: g["contact_id"] for g in store.guardians("c06")}["엄마"] == "g-c06-mom"


def test_baseline_pickup_time_and_allergy_edit(make_pipe, store):
    pipe = make_pipe()
    out = pipe.process({"id": "b2", "ts": ts(D1, "07:20"), "type": "teacher_baseline", "child": "서아",
                        "pickup_time": "17:00", "allergies": [{"allergen": "키위", "note": "입 주변 발진"}]})
    rec = out[0]
    assert rec.reason_code == "baseline_changed"
    assert rec.details["changes"] == ["하원 시각 16:00 → 17:00", "알레르기 추가: 키위(입 주변 발진)"]
    assert store.child("서아")["pickup_time"] == "17:00"
    assert store.allergies("c01")[0]["allergen"] == "키위"
    out = pipe.process({"id": "b3", "ts": ts(D1, "07:21"), "type": "teacher_baseline", "confirm": True})
    assert out[0].reason_code == "baseline_confirmed" and "아이 18명" in out[0].reason
    with pytest.raises(ValueError):
        store.set_baseline("서아", pickup_time="5시")
