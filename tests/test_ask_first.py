"""2026-12-12 live 실행(PR 18)에서 나온 것: 옛 화면, 회의 중 교사회의 삭제, 세 시간 이른 투약 체크."""
import pytest

import web

D2 = "2026-12-15"


def at(event_id):
    d = web.Demo("offline", decisions="manual")
    d.step("scene", event_id)
    return d


def row(d, child, item):
    return next(r for r in d.snapshot()["ledger"] if (r["child_id"], r["date"], r["item"]) == (d.store.child_id(child), D2, item))


# ------------------------------------------------------------------ 이른 투약 체크
def test_early_med_check_asks_first():
    d = at("e22")   # 09:10, 은우 기침시럽은 12:30
    r = row(d, "은우", "투약")
    assert "12:30" in r["ask"]["done"] and "09:10" in r["ask"]["done"]
    with pytest.raises(ValueError, match="벌써 먹였나요"):
        d.check(r["id"])
    with pytest.raises(ValueError, match="벌써 먹였나요"):   # 세부사항에서 '완료'로 바꿔도 같다
        d.edit_row({"op": "update", "ledger_id": r["id"], "content": r["content"], "time": "12:30", "status": "완료"})
    assert row(d, "은우", "투약")["status"] == "예정"
    d.check(r["id"], confirmed=True)
    assert row(d, "은우", "투약")["status"] == "완료"
    assert "예정보다 이른 시각임을 확인" in d.log[-1]["outcomes"][0]["reason"]


def test_med_check_near_its_time_is_one_tap():
    d = at("e25")   # 12:30
    r = row(d, "은우", "투약")
    assert "ask" not in r
    d.check(r["id"])
    assert row(d, "은우", "투약")["status"] == "완료"


@pytest.mark.parametrize("clock,asks", [("11:59", True), ("12:00", False), ("12:20", False), ("13:10", False)])
def test_thirty_minutes_is_the_line(clock, asks):
    d = at("e22")
    d.clock = f"{D2}T{clock}:00+09:00"
    assert ("ask" in row(d, "은우", "투약")) is asks


# ------------------------------------------------------------------ 끝나지 않은 교사회의 삭제
def test_deleting_an_unfinished_meeting_asks_first():
    d = at("e30c")   # 14:31, 회의 중
    r = row(d, "_class", "일반업무")
    assert "15:00 복귀 요약" in r["ask"]["delete"]
    with pytest.raises(ValueError, match="복귀 요약"):
        d.edit_row({"op": "delete", "ledger_id": r["id"]})
    with pytest.raises(ValueError, match="복귀 요약"):
        d.edit_row({"op": "update", "ledger_id": r["id"], "content": r["content"], "status": "취소됨"})
    assert row(d, "_class", "일반업무")["status"] == "예정"
    d.step("scene", "e30e")
    assert "handover_return" in [o["reason_code"] for l in d.log for o in l["outcomes"]]
    d.edit_row({"op": "delete", "ledger_id": r["id"]})   # 끝난 뒤에는 그냥 지운다
    assert row(d, "_class", "일반업무")["status"] == "취소됨"


def test_teacher_can_still_delete_a_cancelled_meeting():
    d = at("e30c")
    d.edit_row({"op": "delete", "ledger_id": row(d, "_class", "일반업무")["id"], "confirmed": True})
    assert row(d, "_class", "일반업무")["status"] == "취소됨"


# ------------------------------------------------------------------ 화면
def test_screens_get_the_build_and_plain_messages():
    d = web.Demo("offline")
    assert d.state()["build"] == web.BUILD == web.build_id()
    assert web.error_text(ValueError("그날이 되면 체크할 수 있어요")) == "그날이 되면 체크할 수 있어요"
    assert web.error_text(KeyError("x")).startswith("KeyError")


def test_build_changes_when_a_screen_file_changes(tmp_path, monkeypatch):
    (tmp_path / "web").mkdir(), (tmp_path / "margin").mkdir()
    (tmp_path / "web.py").write_text("1"), (tmp_path / "web" / "teacher.js").write_text("old")
    monkeypatch.setattr(web, "ROOT", tmp_path), monkeypatch.setattr(web, "STATIC", tmp_path / "web")
    old = web.build_id()
    (tmp_path / "web" / "teacher.js").write_text("new")
    assert web.build_id() != old


def test_state_never_calls_an_old_snapshot_finished():
    """작업이 state()를 읽는 도중에 끝나도 '작업 전 장부 + 끝남'을 보내지 않는다."""
    d = web.Demo("offline")
    d.job, d._cached = {"label": "x", "started_at": 0}, {"version": "old"}
    real = d.job_info

    def finishes_meanwhile():
        d.job = None
        return real()
    d.job_info = finishes_meanwhile
    s = d.state()
    assert not (s["version"] == "old" and s["job"] is None)
