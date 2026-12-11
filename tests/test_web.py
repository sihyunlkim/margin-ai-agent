"""웹 데모(web.py): 리플레이와 같은 판단, 화면 버튼(승인·거절·끼워 넣기), HTTP 서버. 모두 오프라인."""
from __future__ import annotations

import json
import threading
import urllib.request
from collections import Counter
from http.server import ThreadingHTTPServer

import pytest

web = pytest.importorskip("web")


def counts(demo):
    return Counter(o["action"] for l in demo.log for o in l["outcomes"])


def test_web_replay_makes_the_same_decisions_as_cli():
    d = web.Demo("offline")
    d.step("all")
    assert counts(d) == {"alert": 31, "silence": 19, "record": 18, "baseline": 4}
    assert d.snapshot()["remaining"] == 0


def test_reversal_shows_analyst_steps_and_cascade():
    d = web.Demo("offline")
    d.step("scene", "e10")
    e10 = d.log[-1]
    assert e10["event"]["id"] == "e10"
    tools = [s["tool"] for s in e10["steps"]]
    assert "task" in tools and "update_ledger" in tools
    sub = [s["tool"] for s in e10["steps"] if s["sub"]]
    assert sub and set(sub) <= {"read_ledger", "read_message", "search_decisions"}   # 정정 분석가는 읽기만
    task = next(s for s in e10["steps"] if s["tool"] == "task")
    assert {r["action"] for r in task["output"]["recommendations"]} == {"reconfirm", "restore"}
    assert sum(o["reason_code"] == "cascade_change" for o in e10["outcomes"]) == 2


def test_manual_approve_sends_and_script_decision_is_skipped():
    d = web.Demo("offline")
    d.step("scene", "e06")
    pending = d.store.drafts(status="초안")
    assert len(pending) == 1 and pending[0]["recipient"] == "조리실"
    d.decide(pending[0]["id"], True, None)
    assert d.decisions == "manual"
    assert d.store.draft(pending[0]["id"])["status"] == "전송됨"
    d.step("scene", "e10")   # 대본의 e08a(같은 초안 승인)는 건너뛴다
    assert not any(l["event"]["id"] == "e08a" for l in d.log)
    assert not any(o["reason_code"] == "no_pending_draft" for l in d.log for o in l["outcomes"])


def test_manual_reject_is_not_sent_and_not_asked_again():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e33a")
    req = [x for x in d.store.drafts(status="초안") if x["kind"] == "의뢰서_요청"]
    assert req
    d.decide(req[0]["id"], False, "종이 의뢰서를 가져오신대요")
    assert d.store.draft(req[0]["id"])["status"] == "거절됨"
    d.step("scene", "e35a")
    assert any(o["reason_code"] == "refused_before" for o in d.log[-1]["outcomes"])


def test_inject_unknown_sender_naming_child_alerts_offline():
    d = web.Demo("offline")
    d.step("scene", "e05")
    r = d.inject("010-5555-0303", "서아 할아버지인데요, 오늘 제가 서아 데리러 갈게요.", None)
    assert r["queued"] is False
    assert d.log[-1]["outcomes"][0]["reason_code"] == "unknown_sender_mentions_child"


def test_inject_in_the_future_waits_in_queue():
    d = web.Demo("offline")
    r = d.inject("1588-7777", "[광고] 특가", "2026-12-15T10:30")
    assert r["queued"] is True and any(e["id"].startswith("inj") for e in d.queue)


def test_http_server_serves_page_and_state():
    demo = web.Demo("offline")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(demo))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert b"Margin" in urllib.request.urlopen(base + "/").read()
        state = json.loads(urllib.request.urlopen(base + "/api/state").read())
        assert state["remaining"] == 52 and state["agent"] == "offline"
        req = urllib.request.Request(base + "/api/step", data=b'{"mode":"day"}',
                                     headers={"Content-Type": "application/json"})
        out = json.loads(urllib.request.urlopen(req).read())
        assert out["state"]["log"] and out["state"]["clock"].startswith("2026-12-13")
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/../web.py")
    finally:
        srv.shutdown()


def test_slow_judgement_runs_in_background_and_server_keeps_answering():
    """live 판단(수십 초) 동안에도 /api/state가 바로 답하고, 생각 중인 메시지와 도구 호출을 보여 준다."""
    import time
    demo = web.Demo("offline")
    gate = threading.Event()
    real = demo.pipe.process

    def slow(ev):
        gate.wait(5)
        return real(ev)
    demo.pipe.process = slow
    srv = web.QuietServer(("127.0.0.1", 0), web.make_handler(demo))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        req = urllib.request.Request(base + "/api/step", data=b'{"mode":"one"}',
                                     headers={"Content-Type": "application/json"})
        out = json.loads(urllib.request.urlopen(req, timeout=4).read())
        assert out["running"] is True
        t0 = time.time()
        state = json.loads(urllib.request.urlopen(base + "/api/state", timeout=2).read())
        assert time.time() - t0 < 1
        assert state["job"]["event"]["id"] == "e01" and state["log"] == []
        with pytest.raises(urllib.error.HTTPError) as busy:   # 두 번째 작업은 거절 (409)
            urllib.request.urlopen(urllib.request.Request(base + "/api/step", data=b'{}'), timeout=4)
        assert busy.value.code == 409
        gate.set()
        for _ in range(50):
            state = json.loads(urllib.request.urlopen(base + "/api/state").read())
            if state["job"] is None:
                break
            time.sleep(0.1)
        assert state["job"] is None and [l["event"]["id"] for l in state["log"]] == ["e01"]
    finally:
        gate.set()
        srv.shutdown()
