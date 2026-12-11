"""3단계: 동작 고정. 침묵·연쇄·기준선·하지 않는 일을 오프라인(API 키 없이)으로 잠근다.

리플레이 전체 결정 목록은 tests/golden/replay_decisions.json 과 한 줄씩 같아야 한다.
의도한 변경이면 다시 만든다:  MARGIN_UPDATE_GOLDEN=1 python -m pytest tests/test_locks.py
"""
import json
import os
from unittest.mock import MagicMock

import pytest
from langchain_core.messages import AIMessage

from margin import MessageInterpreter, Pipeline
from margin.agent import AgentRunner, build_agent
from margin.drafts import Drafter, Outbox
from margin.offline import PolicyChatModel, main_policy, offline_models
from margin.pipeline import ALERT, Outcome
from margin.plain import has_internal_terms, teacher_text

from conftest import D1, ROOT, ts

GOLDEN = ROOT / "tests" / "golden" / "replay_decisions.json"
MOM_JIAN = "010-0000-1109"
D3 = "2026-12-16"


def actions(outs):
    return [(o.action, o.reason_code) for o in outs]


def msg(i, hm, sender, text, date=D1):
    return {"id": i, "ts": ts(date, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


# ---------------------------------------------------------------------- 리플레이 전체 고정
def test_replay_matches_golden(full_replay):
    _, outs, _ = full_replay
    got = [[o.event_id, o.action, o.reason_code] for o in outs]
    if os.environ.get("MARGIN_UPDATE_GOLDEN"):
        GOLDEN.write_text(json.dumps(got, ensure_ascii=False, indent=0) + "\n", encoding="utf-8")
    assert got == json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_replay_counts(full_replay):
    _, outs, _ = full_replay
    counts = {a: sum(o.action == a for o in outs) for a in ("alert", "silence", "record", "baseline")}
    assert counts == {"alert": 38, "silence": 19, "record": 24, "baseline": 4}


def test_every_silence_kind_is_kept(full_replay):
    """침묵 이유 종류가 하나라도 빠지면 실패 (live에서 e35a 침묵이 빠졌던 회귀)."""
    _, outs, _ = full_replay
    kinds = {}
    for o in outs:
        if o.action == "silence":
            kinds.setdefault(o.reason_code, []).append(o.event_id)
    assert kinds == {
        "sender_not_contact": ["e02", "e04", "e18", "e24", "e34", "e38"],
        "ledger_unchanged": ["e21"],
        "already_absent": ["e07"],          # 이미 결석인 아이의 결석 연락 → 코드가 거름 (LLM 안 부름)
        "duplicate_message": ["e08"],
        "no_ledger_content": ["e09", "e35"],
        "refused_before": ["e35a"],
        "tick_nothing_due": kinds["tick_nothing_due"],
    }
    assert len(kinds["tick_nothing_due"]) == 7


# ---------------------------------------------------------------------- 기준선 / 아침 요약
def test_morning_summary_is_one_alert(full_replay):
    _, outs, _ = full_replay
    e05 = [o for o in outs if o.event_id == "e05"]
    assert actions(e05) == [("alert", "baseline_due_today")]
    items = e05[0].details["items"]
    assert [(i["child_id"], i["item"]) for i in items] == [
        ("c01", "투약"), ("c04", "투약"), ("c04", "대체식"), ("c05", "대체식")]   # 시각 있는 일 먼저
    assert e05[0].reason.startswith("아침 요약 · 연결 전 이력 중 오늘 할 일 4건: ")


def test_baseline_history_never_alerts(full_replay):
    _, outs, _ = full_replay
    before = [o for o in outs if o.ts < "2026-12-14T07:30"]
    assert before and all(o.action in ("baseline", "silence") for o in before)


# ---------------------------------------------------------------------- 연쇄
def test_reversal_cascade_is_locked(full_replay):
    store, outs, _ = full_replay
    e10 = [(o.action, o.reason_code, o.item) for o in outs if o.event_id == "e10"]
    assert e10 == [("alert", "ledger_changed", "출석"), ("alert", "cascade_change", "대체식"),
                   ("alert", "cascade_change", "투약"), ("alert", "awaiting_approval", None)]
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date=D1)}
    assert rows["투약"]["status"] == "완료"                 # 되살린 투약은 13:01에 체크됨
    assert rows["대체식"]["status"] == "확인됨"             # 조리실이 09:50에 재확정


# ---------------------------------------------------------------------- 거절한 건 다시 묻지 않음 (LLM과 무관)
def _skip_drafts_policy(messages):
    """live에서 본 모습: LLM이 이미 거절된 걸 알고 draft_message를 아예 부르지 않는다."""
    m = main_policy(messages)
    if any(c["name"] == "draft_message" for c in m.tool_calls or []):
        return AIMessage("선생님이 이미 거절한 건이라 다시 묻지 않습니다.")
    return m


@pytest.mark.parametrize("policy", [main_policy, _skip_drafts_policy], ids=["drafts", "skips-drafts"])
def test_refused_request_silence_does_not_depend_on_llm(store, policy):
    _, analyst = offline_models()
    interp = MessageInterpreter({
        "a": [{"child": "지안", "date": D3, "item": "투약", "content": "해열제 4ml 점심 식후", "quote": "해열제 4ml"}],
        "b": [{"child": "지안", "date": D3, "item": "투약", "content": "해열제 4ml 낮잠 전", "quote": "낮잠 자기 전에"}],
    })
    runner = AgentRunner(store, main_model=PolicyChatModel(policy=main_policy), analyst_model=analyst,
                         interpreter=interp)
    pipe = Pipeline(store, interp, agent=runner)
    pipe.process({"id": "c", "ts": ts(D3, "07:00"), "type": "connect"})
    pipe.process(msg("a", "08:20", MOM_JIAN, "점심 먹고 해열제 4ml 먹여 주세요", D3))
    pipe.process({"id": "r", "ts": ts(D3, "08:45"), "type": "teacher_decision", "decision": "reject",
                  "reason": "종이 의뢰서를 가져오신대요", "draft": {"child": "지안", "kind": "의뢰서_요청"}})
    runner.graph = build_agent(   # 거절 이후부터 정책을 바꿔 끼운다
        store, runner.session, main_model=PolicyChatModel(policy=policy), analyst_model=analyst,
        interpreter=interp, drafter=runner.drafter, outbox=runner.outbox)
    outs = pipe.process(msg("b", "09:10", MOM_JIAN, "해열제는 낮잠 자기 전에 먹여 주세요", D3))
    assert actions(outs) == [("alert", "med_unsigned_held"), ("silence", "refused_before")]
    assert "종이 의뢰서" in outs[1].reason
    assert len(store.drafts(status="초안")) == 0             # 새 초안 없음


def test_refusal_matches_same_case_even_if_recipient_is_worded_differently(store):
    row = store.update_ledger("지안", D3, "투약", "해열제 4ml", "보류")
    dr = Drafter(store)
    d = dr.draft(recipient="지안 엄마", kind="의뢰서_요청", facts="해열제", ledger_id=row["ledger_id"])
    Outbox(store).reject(d["draft"]["id"], ts(D3, "08:45"), "종이로")
    again = dr.draft(recipient="지안 어머님", kind="의뢰서_요청", facts="해열제", ledger_id=row["ledger_id"])
    assert again["result"] == "skipped_refused_before"


# ---------------------------------------------------------------------- 선생님 화면에는 쉬운 한국어만
LEAKY = ("e06의 결석 연락으로 대체식이 취소됐고, 이 취소는 08:20에 조리실로 이미 전송됐습니다"
         "(sent_snapshots id 1, ledger_id 4, 초안 1 전송됨). e10에서 결석이 지각으로 바뀌었습니다. 근거: e10.")


def test_teacher_text_drops_internal_ids(full_replay):
    store, _, _ = full_replay
    out = teacher_text(LEAKY, store)
    assert out == ("12/14 08:10 메시지의 결석 연락으로 대체식이 취소됐고, 이 취소는 08:20에 조리실로 이미 "
                   "전송됐습니다. 12/14 09:30 메시지에서 결석이 지각으로 바뀌었습니다.")
    keep = teacher_text("이 취소는 보내지 않았습니다(sent_snapshots에 ledger_id 2 없음, 의뢰한 사람과 알린 사람이 같음).")
    assert keep == "이 취소는 보내지 않았습니다(의뢰한 사람과 알린 사람이 같음)."
    plain = "도윤 12-14 투약 '콧물시럽 3ml 13:00 (냉장)'(예정) → (취소됨) · 결석"
    assert teacher_text(plain, store) == plain                      # 내부 용어가 없으면 그대로


def test_no_internal_ids_reach_the_teacher(full_replay):
    store, outs, _ = full_replay
    for o in outs:
        assert not has_internal_terms(o.reason, store), o.reason
    for d in store.drafts():
        assert not has_internal_terms(d["content"], store), d["content"]


class LeakyAgent:
    """LLM이 이유에 내부 id를 섞어 쓴 경우."""
    def handle(self, ev, contact):
        return [Outcome(ev["id"], ev["ts"], ALERT, "cascade_change", LEAKY)]


def test_leaky_llm_reason_is_cleaned_but_kept_for_traces(store):
    pipe = Pipeline(store, MessageInterpreter(), agent=LeakyAgent())
    pipe.process({"id": "c", "ts": ts(D1, "07:00"), "type": "connect"})
    pipe.store.save_event({"id": "e10", "ts": ts(D1, "09:30"), "type": "message", "text": "x"}, contact_id=None, text="x")
    o = pipe.process(msg("z", "09:31", "010-0000-1104", "늦게라도 갈게요"))[0]
    assert "sent_snapshots" not in o.reason and "ledger_id" not in o.reason and "근거" not in o.reason
    assert o.details["trace_reason"] == LEAKY                      # 원문은 추적용으로 남김
    logged = store.decisions(reason_code="cascade_change")[-1]
    assert "ledger_id" not in logged["reason"]


# ---------------------------------------------------------------------- LangSmith 추적
def _traced_runs(client):
    return [c for c in client.method_calls if c[0] == "create_run"]


def test_langsmith_traces_each_event_including_code_silences(store):
    from langsmith import Client
    from langsmith.run_helpers import tracing_context
    main, analyst = offline_models()
    interp = MessageInterpreter({"g": []})
    pipe = Pipeline(store, interp, agent=AgentRunner(store, main_model=main, analyst_model=analyst, interpreter=interp))
    client = MagicMock(spec=Client)
    client.tracing_queue = None
    with tracing_context(enabled=True, client=client, project_name="margin-test"):
        pipe.process({"id": "c", "ts": ts(D1, "07:00"), "type": "connect"})
        pipe.process(msg("spam", "08:00", "1588-0000", "[광고] 할인"))            # 코드 필터 침묵
        pipe.process(msg("g", "08:40", "010-0000-1103", "선생님 좋은 아침이에요"))  # 에이전트가 깨어남
    runs = _traced_runs(client)
    names = [c.kwargs.get("name") for c in runs]
    assert {"margin:connect:c", "margin:message:spam", "margin:message:g"} <= set(names)
    assert "margin-agent:g" in names                                          # Deep Agent 실행이 붙음
    top = {c.kwargs["name"]: c.kwargs for c in runs if c.kwargs.get("name", "").startswith("margin:")}
    agent = next(c.kwargs for c in runs if c.kwargs.get("name") == "margin-agent:g")
    assert agent.get("parent_run_id") == top["margin:message:g"]["id"]        # 이벤트 추적 아래에 붙음
    md = top["margin:message:spam"]["extra"]["metadata"]
    assert md["event_id"] == "spam" and md["thread_id"] == pipe.trace_session
    ends = {c.kwargs.get("run_id") or c.args[0]: c.kwargs for c in client.method_calls if c[0] == "update_run"}
    spam_out = ends[top["margin:message:spam"]["id"]]["outputs"]["decisions"]
    assert spam_out[0]["reason_code"] == "sender_not_contact"


def test_no_tracing_calls_without_langsmith_env(store, monkeypatch):
    for k in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGSMITH_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from margin import tracing
    assert not tracing.enabled() and tracing.status() == ""
    pipe = Pipeline(store, MessageInterpreter())
    assert actions(pipe.process({"id": "c", "ts": ts(D1, "07:00"), "type": "connect"})) == [
        ("silence", "baseline_nothing_today")]
