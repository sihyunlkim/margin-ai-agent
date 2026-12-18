"""보류된 약(서명된 의뢰서 없음)은 두 번 확인한다: 의뢰서 받음 → 할 일, 먹인 뒤 체크 → 완료.

2026-12-12 live 실행에서 지안의 보류된 해열제가 바로 체크되고 '약: - · 용량: -' 보고서가 나간 버그."""
import json
import threading
import urllib.error
import urllib.request

import pytest

import web
from margin.drafts import med_report

D1, D2 = "2026-12-14", "2026-12-15"
FORM = {"medicine": "해열제", "dose": "4ml", "time": "13:00", "storage": "실온"}


@pytest.fixture
def held():
    """의뢰서 없이 선생님이 적어 둔 지안 해열제 (보류)."""
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e14a")   # 12/14 13:01
    d.edit_row({"op": "add", "child": "지안", "date": D1, "item": "투약", "content": "해열제 4ml 점심 식후"})
    return d, med(d, "지안")["id"]


def med(d, child, date=D1):
    return next(r for r in d.store.read_ledger(child=child, date=date, item="투약"))


def last_codes(d):
    return [o["reason_code"] for o in d.log[-1]["outcomes"]]


def reports(d, lid):
    return [x for x in d.store.drafts() if x["kind"] == "투약보고서" and x["ledger_id"] == lid]


def test_held_med_cannot_be_checked(held):
    d, lid = held
    assert med(d, "지안")["status"] == "보류"
    with pytest.raises(ValueError, match="서명된 의뢰서"):
        d.check(lid)
    # 화면을 거치지 않은 체크(대본, 다른 화면)도 막힌다
    outs = d.pipe.process({"id": "t1", "ts": d.clock, "type": "teacher_action", "action": "med_check", "child": "지안",
                           "date": D1, "key": med(d, "지안")["key"]})
    assert outs[0].reason_code == "med_check_blocked"
    assert med(d, "지안")["status"] == "보류" and not reports(d, lid)


def test_held_med_cannot_be_edited_to_done(held):
    d, lid = held
    for content in (med(d, "지안")["content"], "해열제 4ml"):
        d.edit_row({"op": "update", "ledger_id": lid, "content": content, "status": "완료"})
        assert last_codes(d)[0] == "med_check_blocked" and med(d, "지안")["status"] == "보류"
    d.edit_row({"op": "add", "child": "하연", "date": D1, "item": "투약", "content": "감기약", "status": "완료"})
    assert last_codes(d)[0] == "med_check_blocked" and not d.store.read_ledger(child="하연", date=D1, item="투약")


def test_confirm_then_check_makes_a_full_report_that_waits_for_approval(held):
    d, lid = held
    d.confirm_med_form({"ledger_id": lid, **FORM})
    row = med(d, "지안")
    assert last_codes(d)[0] == "med_form_confirmed"
    assert (row["status"], row["content"], row["deadline"][11:16]) == ("예정", "해열제 4ml 13:00 (실온)", "13:00")
    assert not reports(d, lid)               # 의뢰서 확인은 투약 완료가 아니다
    d.check(lid)
    assert med(d, "지안")["status"] == "완료"
    rep, = reports(d, lid)
    assert rep["status"] == "초안" and rep["recipient"] == "지안 엄마"
    assert "약: 해열제 · 용량: 4ml · 의뢰 시각: 13:00" in rep["content"] and "실온" in rep["content"]
    assert ": - " not in rep["content"]


def test_unsigned_form_uses_the_confirmed_one_and_pulls_back_the_request():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e19")   # 은우: 서명 없는 의뢰서
    row = med(d, "은우", D2)
    req = next(x for x in d.store.drafts(status="초안") if x["kind"] == "의뢰서_요청" and x["ledger_id"] == row["id"])
    hint = next(r for r in d.snapshot()["ledger"] if r["id"] == row["id"])["needs_form"]
    assert hint == {"medicine": "기침시럽", "dose": "3ml", "time": "12:30", "storage": "냉장"}
    d.confirm_med_form({"ledger_id": row["id"], **hint, "time": "12:40"})
    confirm = d.log[-1]["event"]["id"]
    assert d.store.draft(req["id"])["status"] == "취소됨"
    _, content = med_report(d.store, med(d, "은우", D2), f"{D2}T12:41:00+09:00")
    assert "의뢰 시각: 12:40" in content
    d.undo(event_id=confirm)
    assert med(d, "은우", D2)["status"] == "보류" and d.store.draft(req["id"])["status"] == "초안"
    with pytest.raises(ValueError):          # 되돌린 확인은 근거가 되지 않는다
        d.check(row["id"])


def test_undo_goes_back_one_step_at_a_time(held):
    d, lid = held
    d.confirm_med_form({"ledger_id": lid, **FORM})
    d.check(lid)
    d.undo(ledger_id=lid)
    assert med(d, "지안")["status"] == "예정" and reports(d, lid)[0]["status"] == "취소됨"
    d.undo(ledger_id=lid)
    assert med(d, "지안")["status"] == "보류"


def test_blank_fields_are_refused(held):
    d, lid = held
    for k in FORM:
        with pytest.raises(ValueError):
            d.confirm_med_form({"ledger_id": lid, **FORM, k: " "})
    with pytest.raises(ValueError):
        d.confirm_med_form({"ledger_id": lid, **FORM, "time": "25:00"})
    assert med(d, "지안")["status"] == "보류"


def test_saving_a_confirmed_med_unchanged_keeps_it_but_a_new_dose_is_held(held):
    d, lid = held
    d.confirm_med_form({"ledger_id": lid, **FORM})
    d.edit_row({"op": "update", "ledger_id": lid, "content": "해열제 4ml 13:00 (실온)", "time": "13:00", "status": "예정"})
    assert med(d, "지안")["status"] == "예정"
    d.edit_row({"op": "update", "ledger_id": lid, "content": "해열제 8ml 13:00 (실온)", "time": "13:00", "status": "예정"})
    assert med(d, "지안")["status"] == "보류"


def test_same_medicine_at_the_same_time_is_not_listed_twice():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e14a")
    d.edit_row({"op": "add", "child": "서아", "date": D1, "item": "투약", "content": "해열시럽 5ml", "status": "보류"})
    new = next(r for r in d.store.read_ledger(child="서아", date=D1, item="투약") if r["status"] == "보류")
    d.confirm_med_form({"ledger_id": new["id"], "medicine": "해열시럽", "dose": "5ml", "time": "13:00", "storage": "실온"})
    assert last_codes(d)[0] == "med_form_duplicate" and d.store.ledger_row(new["id"])["status"] == "보류"


def test_report_is_never_made_without_a_form(held):
    d, lid = held
    r = d.pipe.drafter.draft(recipient="", kind="투약보고서", ledger_id=lid, at=d.clock)
    assert r["result"] == "error" and not reports(d, lid)


def test_signed_med_is_still_one_tap():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e14a")
    seoa = med(d, "서아")
    assert "needs_form" not in next(r for r in d.snapshot()["ledger"] if r["id"] == seoa["id"])
    d.check(seoa["id"])
    assert med(d, "서아")["status"] == "완료" and len(reports(d, seoa["id"])) == 1


def test_http_route(held):
    d, lid = held
    srv = web.QuietServer(("127.0.0.1", 0), web.make_handler(d))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{srv.server_port}/api/med_form",
                                     json.dumps({"ledger_id": lid, **FORM}).encode(), {"Content-Type": "application/json"})
        assert urllib.request.urlopen(req).status == 200
        for _ in range(100):
            if d.job is None:
                break
            threading.Event().wait(0.05)
        assert med(d, "지안")["status"] == "예정"
    finally:
        srv.shutdown()


# ------------------------------------------------------------------ 이미 먹인 약
def _form_event(i, child, sender, **form):
    return {"id": i, "ts": f"{D1}T13:30:00+09:00", "type": "med_form", "channel": "kidsnote", "sender": sender,
            "form": {"child": child, "date": D1, "times": ["13:00"], "count": 1, "signature": True, **form}}


def test_a_form_sent_again_never_reopens_a_given_med():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e14")   # 13:02 서아 해열시럽 먹임
    again = _form_event("r1", "서아", "kn:c01-mom", medicine="해열시럽", dose="5ml", storage="실온", count=2)
    assert [o.reason_code for o in d.pipe.process(again)] == ["ledger_unchanged"]
    assert med(d, "서아")["status"] == "완료"
    other = _form_event("r2", "서아", "kn:c01-mom", medicine="해열시럽", dose="7ml", storage="실온")
    out = d.pipe.process(other)[0]   # 용량이 다르면 조용히 넘기지도, 덮어쓰지도 않는다
    assert out.reason_code == "teacher_edit_conflict" and "이미 먹인 약" in out.reason
    assert (med(d, "서아")["status"], med(d, "서아")["content"]) == ("완료", "해열시럽 5ml 13:00 (실온)")


def test_signed_form_arriving_after_paper_one_was_used_is_quiet():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e19")
    lid = med(d, "은우", D2)["id"]
    d.confirm_med_form({"ledger_id": lid, "medicine": "기침시럽", "dose": "3ml", "time": "12:30", "storage": "냉장"})
    d.check(lid, confirmed=True)
    d.step("scene", "e22")   # 같은 내용의 서명된 키즈노트 의뢰서
    assert last_codes(d) == ["ledger_unchanged"] and med(d, "은우", D2)["status"] == "완료"


def test_no_form_request_for_a_med_the_teacher_already_gave():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e33a")
    row = med(d, "지안", "2026-12-16")
    d.confirm_med_form({"ledger_id": row["id"], **FORM})
    d.check(row["id"], confirmed=True)
    d.step("scene", "e35a")   # "해열제는 낮잠 자기 전에 먹여 주세요"
    assert last_codes(d) == ["teacher_edit_conflict"] and med(d, "지안", "2026-12-16")["status"] == "완료"
