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
    assert counts(d) == {"alert": 45, "silence": 19, "record": 32, "baseline": 4}
    assert d.snapshot()["remaining"] == 0


def test_reversal_shows_analyst_steps_and_cascade():
    d = web.Demo("offline")
    d.step("scene", "e10")
    e10 = d.log[-1]
    assert e10["event"]["id"] == "e10"
    tools = [s["tool"] for s in e10["steps"]]
    assert "task" in tools and "update_ledger" in tools
    sub = [s["tool"] for s in e10["steps"] if s["sub"] and s["tool"] != web.THOUGHT]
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
    req = [x for x in d.store.drafts(status="초안") if x["kind"] == "의뢰서_요청" and x["child_id"] == "c09"]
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
        assert state["remaining"] == 69 and state["agent"] == "offline"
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


# ---------------------------------------------------------------------- 생각 스트리밍
def test_thoughts_are_recorded_between_tool_calls_and_inside_analyst():
    d = web.Demo("offline")
    d.step("scene", "e10")
    steps = d.log[-1]["steps"]
    thoughts = [s for s in steps if s["tool"] == web.THOUGHT]
    assert thoughts and all(s["output"] == "done" and s["text"] for s in thoughts)
    assert any("정정 분석가" in s["text"] and not s["sub"] for s in thoughts)     # 메인: 왜 맡기는지
    assert any(s["sub"] for s in thoughts)                                         # 정정 분석가 안의 생각
    i = next(i for i, s in enumerate(steps) if s["tool"] == "task")
    assert steps[i - 1]["tool"] == web.THOUGHT                                     # 도구를 부르기 직전에 이유


def test_streamed_thinking_tokens_grow_one_live_entry():
    """live: 토큰마다 on_llm_new_token이 온다. 생각 요약과 말이 각각 한 칸에서 자라고, 끝나면 done."""
    from uuid import uuid4
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    rec = web.TraceRecorder()
    rec.reset()
    run = uuid4()
    rec.on_chat_model_start({}, [], run_id=run, parent_run_id=None)
    for part in ("도윤이 결석", "이 번복됐다. ", "보낸 취소가 있는지 본다."):
        chunk = ChatGenerationChunk(message=AIMessageChunk(content=[{"type": "thinking", "thinking": part, "index": 0}]))
        rec.on_llm_new_token("", chunk=chunk, run_id=run)
    live = web.live_step(rec.steps[0])
    assert live["kind"] == "thinking" and live["text"].startswith("도윤이 결석이 번복") and not live["done"]
    rec.on_llm_new_token("정정 분석가에게 맡길게요.", chunk=ChatGenerationChunk(
        message=AIMessageChunk(content=[{"type": "text", "text": "정정 분석가에게 맡길게요.", "index": 1}])), run_id=run)
    rec.on_llm_end(None, run_id=run)
    assert [(s["kind"], s["output"]) for s in rec.steps] == [("thinking", "done"), ("say", "done")]
    assert len(rec.steps) == 2                                                     # 끝난 뒤 중복으로 다시 넣지 않음


def test_live_job_steps_carry_args_for_summaries():
    s = web.live_step({"tool": "update_ledger", "sub": False, "args": {"item": "출석"}, "output": {"result": "updated"}})
    assert s["args"]["item"] == "출석" and s["done"]
    long = web.live_step({"tool": web.THOUGHT, "kind": "thinking", "sub": False, "text": "가" * 2000, "output": None})
    assert len(long["text"]) <= 701 and long["text"].startswith("…")


def test_teacher_phone_split_and_pwa_files_are_served():
    """선생님 폰(/teacher), 영상용 나란히 보기(/split), 홈 화면 추가에 필요한 파일."""
    demo = web.Demo("offline")
    srv = web.QuietServer(("127.0.0.1", 0), web.make_handler(demo))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        teacher = urllib.request.urlopen(base + "/teacher").read().decode()
        assert 'rel="manifest"' in teacher and "teacher.js" in teacher and "apple-touch-icon" in teacher
        assert "/teacher?frame=1" in urllib.request.urlopen(base + "/split").read().decode()
        r = urllib.request.urlopen(base + "/manifest.webmanifest")
        assert r.headers["Content-Type"].startswith("application/manifest+json")
        manifest = json.loads(r.read())
        assert manifest["start_url"] == "/teacher" and manifest["display"] == "standalone"
        for icon in manifest["icons"]:
            assert urllib.request.urlopen(base + icon["src"]).status == 200
        assert b"/api/" in urllib.request.urlopen(base + "/sw.js").read()   # 서비스 워커: 화면은 캐시, 상태는 항상 서버
    finally:
        srv.shutdown()


def test_state_version_lets_other_screens_follow():
    """공책과 폰이 같은 장부를 보도록: 판단·리셋마다 version이 바뀐다."""
    d = web.Demo("offline")
    v0 = d.state()["version"]
    d.step("one")
    v1 = d.state()["version"]
    assert v1 != v0
    d.reset()
    assert d.state()["version"] not in (v0, v1)


# ---------------------------------------------------------------- 카드에서 바로 고쳐서 보내기
def _med_report_draft(d):
    d.step("scene", "e14a")          # 13:01 도윤 투약 체크 → 투약보고서 초안
    return next(x for x in d.store.drafts(status="초안") if x["kind"] == "투약보고서")


def test_teacher_can_edit_med_report_note_and_send_it():
    d = web.Demo("offline", decisions="manual")
    dr = _med_report_draft(d)
    edited = dr["content"].replace("특이사항: 없음", "특이사항: 반만 먹었어요")
    d.decide(dr["id"], True, None, edited)
    after = d.store.draft(dr["id"])
    assert after["status"] == "전송됨" and after["content"] == edited and after["edited_from"] == dr["content"]
    sent = d.store.sent_snapshots()[-1]
    assert sent["content_summary"] == edited                          # 보낸 기록도 고친 문장
    codes = [o["reason_code"] for o in d.log[-1]["outcomes"]]
    assert codes[:2] == ["teacher_edited", "teacher_approved"] and "sent" in codes
    ed = d.log[-1]["outcomes"][0]["details"]
    assert ed["original"] == dr["content"] and ed["edited"] == edited  # 공책에 원문과 수정본


def test_med_report_fields_other_than_note_cannot_be_edited():
    d = web.Demo("offline", decisions="manual")
    dr = _med_report_draft(d)
    d.decide(dr["id"], True, None, dr["content"].replace("3ml", "5ml"))
    assert d.store.draft(dr["id"])["status"] == "초안"                # 승인하지 않고 그대로 대기
    assert d.log[-1]["outcomes"][0]["reason_code"] == "teacher_edit_blocked"


def test_edited_text_still_goes_through_draft_checks():
    d = web.Demo("offline", decisions="manual")
    d.step("scene", "e06")
    dr = d.store.drafts(status="초안")[0]
    d.decide(dr["id"], True, None, "Hmm wait, let me fix this. 도윤이 오늘 결석이에요.")
    assert d.store.draft(dr["id"])["status"] == "초안"
    assert d.log[-1]["outcomes"][0]["reason_code"] == "teacher_edit_blocked"
    ok = "도윤이가 오늘 결석해서 점심 토마토리조또는 준비하지 않으셔도 됩니다."
    d.decide(dr["id"], True, None, ok)
    assert d.store.draft(dr["id"])["status"] == "전송됨" and d.store.draft(dr["id"])["content"] == ok


def test_unchanged_text_is_a_plain_approval():
    d = web.Demo("offline", decisions="manual")
    dr = _med_report_draft(d)
    d.decide(dr["id"], True, None, dr["content"] + "  ")
    assert d.store.draft(dr["id"])["edited_from"] is None
    assert "teacher_edited" not in [o["reason_code"] for o in d.log[-1]["outcomes"]]
