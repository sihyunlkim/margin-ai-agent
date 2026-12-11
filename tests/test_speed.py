"""속도 개선(모델 나눠 쓰기, 프롬프트 캐싱, 생각 스트리밍)이 판단과 '하지 않는 일'을 바꾸지 않는지. API 키 없이 돈다.

- 모델 배치: 정정 분석가는 어느 프리셋에서도 Opus
- 실제 Anthropic 요청 모양: 시스템 프롬프트 캐시 중단점, 스트리밍, 생각 요약 (전송 직전에 가로채서 확인)
- 연쇄 안전망: 메인 모델이 정정 분석가를 건너뛰어도 코드가 다시 시켜서 도윤 결석 → 번복 연쇄가 그대로 나온다
"""
import pytest
from langchain_core.messages import AIMessage

from margin import MessageInterpreter, Pipeline, models
from margin.agent import ANALYST_NAME, AgentRunner
from margin.offline import PolicyChatModel, analyst_policy, main_policy, offline_models

from conftest import D1, ts
from test_agent import ABSENT, LATE, LUNCH, MOM_DOYUN, msg, seed_doyun

ENV = ("MARGIN_MODELS", "MARGIN_HIGH_MODEL", "MARGIN_LOW_MODEL", "MARGIN_SHOW_THINKING",
       *(f"MARGIN_{r.upper()}_{k}" for r in models.ROLES for k in ("MODEL", "EFFORT")))


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)


# ---------------------------------------------------------------------- 모델 배치
def test_default_routing_keeps_opus_on_correction_analyst():
    assert models.config("main").model == models.SONNET
    assert models.config("interpret").model == models.SONNET
    assert models.config("analyst") == models.RoleConfig("analyst", models.OPUS, "high")
    assert models.config("writer").model == models.HAIKU


def test_opus_preset_restores_previous_setup(monkeypatch):
    monkeypatch.setenv("MARGIN_MODELS", "opus")
    for role in ("main", "interpret", "analyst"):
        assert models.config(role) == models.RoleConfig(role, models.OPUS, "high")
    assert models.config("writer").model == models.HAIKU


def test_per_role_env_overrides(monkeypatch):
    monkeypatch.setenv("MARGIN_MAIN_MODEL", models.OPUS)
    monkeypatch.setenv("MARGIN_MAIN_EFFORT", "low")
    assert models.config("main") == models.RoleConfig("main", models.OPUS, "low")
    monkeypatch.setenv("MARGIN_ANALYST_EFFORT", "nope")
    with pytest.raises(ValueError):
        models.config("analyst")
    with pytest.raises(ValueError):
        models.config("main", "turbo")


OMITTED = {"type": "adaptive", "display": "omitted"}


def test_streaming_and_thinking_summary_only_on_agent_roles(monkeypatch):
    main, interp = models.request_kwargs("main"), models.request_kwargs("interpret")
    assert main["streaming"] and main["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "streaming" not in interp and interp["thinking"] == OMITTED     # 구조화 출력은 한 번에 받는다
    analyst = models.request_kwargs("analyst")
    assert analyst["streaming"] and analyst["thinking"] == OMITTED          # 분석가 생각은 요청하지 않음 (reasoning_extraction 거절)
    assert analyst["betas"] == [models.FALLBACK_BETA] and analyst["model_kwargs"] == {"fallbacks": "default"}
    monkeypatch.setenv("MARGIN_SHOW_THINKING", "0")
    assert models.request_kwargs("main")["thinking"] == OMITTED
    monkeypatch.setenv("MARGIN_REFUSAL_FALLBACK", "0")
    assert "betas" not in models.request_kwargs("analyst")


# ---------------------------------------------------------------------- 실제 요청 모양 (전송 직전 가로채기)
class Captured(Exception):
    pass


@pytest.fixture
def capture(monkeypatch):
    """ChatAnthropic이 API로 보내기 직전의 요청을 잡고 멈춘다 (네트워크 없음)."""
    from langchain_anthropic import ChatAnthropic
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-not-used")
    seen: list[dict] = []

    def fake_create(self, payload):
        seen.append(payload)
        raise Captured(payload["model"])

    monkeypatch.setattr(ChatAnthropic, "_create", fake_create)
    return seen


def _breakpoints(payload) -> int:
    n = 1 if payload.get("cache_control") else 0
    for part in (payload.get("system") or [], payload.get("tools") or []):
        n += sum(1 for b in part if isinstance(b, dict) and b.get("cache_control"))
    for m in payload.get("messages", []):
        if isinstance(m.get("content"), list):
            n += sum(1 for b in m["content"] if isinstance(b, dict) and b.get("cache_control"))
    return n


def _runner(store, main, analyst, mapping):
    interp = MessageInterpreter(mapping)
    runner = AgentRunner(store, main_model=main, analyst_model=analyst, interpreter=interp)
    pipe = Pipeline(store, interp, agent=runner)
    pipe.process({"id": "connect", "ts": ts(D1, "07:00"), "type": "connect"})
    return pipe


def test_main_agent_request_caches_static_prompt_and_streams_thinking(store, capture):
    pipe = _runner(store, models.build("main"), offline_models()[1], {"a": [ABSENT]})
    outs = pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    assert any(o.reason_code == "agent_error" for o in outs)          # 실패해도 파이프라인은 멈추지 않는다
    p = capture[0]
    assert p["model"] == models.SONNET and p["stream"] is True
    assert p["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert p["output_config"]["effort"] == "medium"
    assert p["system"][-1]["cache_control"]["type"] == "ephemeral"     # 도구 + 시스템 프롬프트 (이벤트 간 재사용)
    assert p["tools"][-1].get("cache_control")
    assert p.get("cache_control")                                         # 대화 앞부분 (한 이벤트 안 도구 반복)
    assert "Margin" in "".join(b["text"] for b in p["system"])          # 우리 프롬프트가 캐시 구간 안에 있다
    assert 1 <= _breakpoints(p) <= 4                                      # API 한도


def test_correction_analyst_request_is_opus_with_cached_prompt(store, capture):
    """메인은 오프라인 정책, 정정 분석가만 실제 ChatAnthropic → 분석가 요청을 잡는다."""
    pipe = _runner(store, offline_models()[0], models.build("analyst"), {"k1": [LUNCH], "a": [ABSENT]})
    seed_doyun(pipe)
    outs = pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    p = capture[-1]
    assert p["thinking"] == OMITTED and p["fallbacks"] == "default" and p["betas"] == [models.FALLBACK_BETA]
    # 정정 분석가 호출이 실패해도(여기서는 전송 직전에 끊음) 코드 규칙으로 연쇄가 처리된다
    codes = [o.reason_code for o in outs]
    assert "cascade_fallback" in codes and "awaiting_approval" in codes
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date=D1)}
    assert rows["투약"]["status"] == "취소됨" and rows["대체식"]["status"] == "보류"
    assert p["model"] == models.OPUS and p["output_config"]["effort"] == "high"
    assert p["system"][-1].get("cache_control") and p.get("cache_control")
    assert "정정 분석가" in "".join(b["text"] for b in p["system"])
    assert 1 <= _breakpoints(p) <= 4


def test_interpreter_request_caches_instructions(store, capture):
    interp = MessageInterpreter(llm=MessageInterpreter.structured_llm(models.build("interpret")))
    text = "오늘은 도윤이 할머니가 4시에 데리러 가요."
    ev = msg("x", "10:00", MOM_DOYUN, text)
    store.save_event(ev, contact_id="g-c04-mom", text=text)
    with pytest.raises(Captured):
        interp.interpret(ev, store)
    p = capture[0]
    assert p["model"] == models.SONNET
    assert p["system"][0]["cache_control"] == {"type": "ephemeral"}


# ---------------------------------------------------------------------- 연쇄 안전망
def forgetful_main_policy():
    """정정 분석가 부르기를 '잊는' 메인 모델 (빠른 모델이 절차를 건너뛰는 경우를 흉내). 코드가 다시 시키면 따른다."""
    calls = {"skipped": 0}

    def policy(messages):
        nudged = any(getattr(m, "type", "") == "human" and "연쇄 분석을 하지 않고" in str(m.content) for m in messages)
        if nudged:   # 안전망 메시지를 받은 뒤: 원래 절차대로 (안전망 메시지는 이벤트가 아니므로 빼고 본다)
            return main_policy([m for m in messages if "연쇄 분석을 하지 않고" not in str(m.content)])
        out = main_policy(messages)
        if any(c["name"] == "task" for c in out.tool_calls or []):
            calls["skipped"] += 1
            return AIMessage("출석만 바꾸고 끝냅니다.")
        return out

    return PolicyChatModel(policy=policy), calls


def test_missed_correction_analyst_is_called_by_code(store):
    """도윤 결석 → 번복. 메인 모델이 두 번 다 정정 분석가를 건너뛰어도 연쇄 결과가 오프라인 기준과 같다."""
    main, calls = forgetful_main_policy()
    pipe = _runner(store, main, PolicyChatModel(policy=analyst_policy), {"k1": [LUNCH], "a": [ABSENT], "b": [LATE]})
    seed_doyun(pipe)
    outs = pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    assert calls["skipped"] == 1
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date=D1)}
    assert rows["출석"]["content"] == "결석"
    assert rows["투약"]["status"] == "취소됨"                 # 아직 안 보낸 투약 → 취소
    assert rows["대체식"]["status"] == "보류"                 # 조리실이 확정한 대체식 → 조용히 안 바꿈
    assert any(o.reason_code == "awaiting_approval" for o in outs)
    assert store.sent_snapshots() == []                       # 승인 없이 보낸 것 없음


def test_safety_net_does_not_fire_when_attendance_unchanged(store):
    main, calls = forgetful_main_policy()
    pipe = _runner(store, main, PolicyChatModel(policy=analyst_policy), {"a": [ABSENT], "a2": [ABSENT]})
    pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    before = calls["skipped"]
    outs = pipe.process(msg("a2", "08:15", MOM_DOYUN, "도윤이는 오늘 하루 쉴게요. 감기 기운이 있어서요."))
    assert calls["skipped"] == before                          # 다시 시키지 않음 (장부 변화 없음 = 침묵)
    assert all(o.action == "silence" for o in outs)


def test_safety_net_reuses_analyst_name():
    assert ANALYST_NAME == "correction-analyst"


# ---------------------------------------------------------------------- 측정 스크립트 (live 회귀 검사의 기준이 맞는지)
def test_bench_checks_pass_on_offline_reference():
    import bench
    from replay import DATA, load_events
    events = sorted(load_events(DATA / "events.jsonl"), key=lambda e: e["ts"])
    events = events[: [e["id"] for e in events].index("e10b") + 1]
    store, rows = bench.run("offline", events, bench.Usage())
    assert all(ok for _, ok in bench.doyun_checks(store))
    _, again = bench.run("offline", events)
    assert [bench.decisions(o) for _, o, _, _ in rows] == [bench.decisions(o) for _, o, _, _ in again]


# ---------------------------------------------------------------------- 코드로 먼저 거르기: 이미 결석인 아이의 결석 연락
def _no_llm():
    def boom(messages):
        raise AssertionError("LLM이 불리면 안 됨")
    return PolicyChatModel(policy=boom)


def _absent_pipe(store, extra=None):
    """도윤 결석을 오프라인 정책으로 반영한 뒤, 메인 모델을 '불리면 실패'로 바꾼 파이프라인."""
    pipe = _runner(store, offline_models()[0], offline_models()[1], {"a": [ABSENT], **(extra or {})})
    pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    return pipe


@pytest.mark.parametrize("text", ["도윤이 오늘 결석합니다. 감기 기운이 있어서요.", "오늘은 쉴게요~", "도윤이 오늘 못 가요 ㅠㅠ"])
def test_repeat_absence_is_silenced_in_code_without_llm(store, text):
    pipe = _absent_pipe(store)
    pipe.agent.graph = None   # 에이전트가 깨어나면 AttributeError
    outs = pipe.process(msg("z", "08:15", MOM_DOYUN, text))
    assert [(o.action, o.reason_code) for o in outs] == [("silence", "already_absent")]
    o = outs[0]
    assert o.item == "출석" and o.details["llm_skipped"]
    assert "08:10" in o.reason and "Claude를 부르지 않고 침묵" in o.reason      # 선생님이 읽는 이유: 언제 이미 결석이 됐는지


@pytest.mark.parametrize("text", [
    "결석한다고 했는데 열이 내려서 늦게라도 갈게요.",     # 번복
    "내일도 쉴게요.",                                    # 다른 날
    "오늘 결석이고 약은 안 챙겨도 돼요",                   # 다른 일
    "도윤이랑 서아 둘 다 오늘 결석해요",                  # 다른 아이
    "오늘 쉬는 거 맞죠?",                                 # 질문
])
def test_anything_beyond_plain_repeat_still_goes_to_agent(store, text):
    called = []
    pipe = _absent_pipe(store)
    orig = pipe.agent.handle
    pipe.agent.handle = lambda ev, c: called.append(ev["id"]) or orig(ev, c)
    pipe.process(msg("z", "08:20", MOM_DOYUN, text))
    assert called == ["z"]


def test_first_absence_and_other_guardian_child_are_not_filtered(store):
    from margin import rules
    contact = store.find_contact(MOM_DOYUN)
    assert rules.known_absence(store, contact, "오늘 하루 쉴게요", D1) is None       # 아직 결석이 아님 → 에이전트
    _absent_pipe(store)
    assert rules.known_absence(store, contact, "오늘 하루 쉴게요", D1)               # 이제 결석
    assert rules.known_absence(store, contact, "오늘 하루 쉴게요", "2026-12-15") is None   # 다른 날
    assert rules.known_absence(store, None, "오늘 하루 쉴게요", D1) is None          # 관계자 아님


# ---------------------------------------------------------------------- 반영 안전망: 해석된 변경을 모델이 건너뛰어도 장부에 반영
def lazy_main_policy(skip_interpret: bool = False):
    """해석까지 하고(또는 해석도 안 하고) 장부 반영 없이 '침묵'으로 끝내는 메인 모델.
    live에서 Sonnet이 조리실의 "다시 준비할게요"(e10b)를 이렇게 끝낸 적이 있다. 출석 변경은 그대로 둔다."""
    def policy(messages):
        out = main_policy(messages)
        calls = out.tool_calls or []
        if skip_interpret and any(c["name"] == "interpret_message" for c in calls):
            return AIMessage("장부와 관련 없어 보여 침묵합니다.")
        ups = [c for c in calls if c["name"] == "update_ledger" and not c["args"].get("cascade")]
        if ups and all(c["args"]["item"] != "출석" for c in ups):
            return AIMessage("확인 회신이라 따로 할 일이 없어 침묵합니다.")
        return out
    return PolicyChatModel(policy=policy)


def test_kitchen_reply_updates_held_item_even_if_model_stops_early(store):
    """도윤 장면 전체(e10b까지)를 게으른 메인 모델로 돌려도 결정이 오프라인 기준과 같다.
    특히 e10b: 조리실 재준비 확인 → 대체식 '확인됨' (보류 풀림)."""
    import bench
    from margin.agent import AgentRunner
    from replay import DATA, load_events
    events = sorted(load_events(DATA / "events.jsonl"), key=lambda e: e["ts"])
    events = events[: [e["id"] for e in events].index("e10b") + 1]
    _, base = bench.run("offline", events)

    interp = MessageInterpreter.from_file(DATA / "interpretations.json")
    runner = AgentRunner(store, main_model=lazy_main_policy(), analyst_model=offline_models()[1],
                         interpreter=interp)
    pipe = Pipeline(store, interp, agent=runner)
    got = [(ev["id"], bench.decisions(pipe.process(ev))) for ev in events]
    assert got == [(ev["id"], bench.decisions(o)) for ev, o, _, _ in base]
    lunch = next(r for r in store.read_ledger(child="도윤", date=D1, item="대체식"))
    assert lunch["status"] == "확인됨" and "토마토리조또" in lunch["content"]
    assert all(ok for _, ok in bench.doyun_checks(store))


@pytest.mark.parametrize("skip_interpret", [False, True])
def test_safety_net_marks_code_applied_outcome(store, skip_interpret):
    """해석 뒤에 멈춘 경우와 해석조차 안 한 경우 모두 코드가 반영한다."""
    pipe = _runner(store, lazy_main_policy(skip_interpret), offline_models()[1], {"k1": [LUNCH]})
    outs = pipe.process(msg("k1", "07:05", "010-0000-0902", "도윤이는 토마토리조또로 따로 준비할게요"))
    assert [(o.action, o.reason_code) for o in outs] == [("alert", "ledger_changed")]
    assert outs[0].details["applied_by"] == "code_safety_net"


# ---------------------------------------------------------------------- 정정 분석가 실패해도 연쇄는 빠지지 않음
def refusing_analyst():
    def policy(messages):
        raise RuntimeError("stop_reason=refusal (reasoning_extraction)")
    return PolicyChatModel(policy=policy, model_name="refusing-analyst")


def test_reversal_cascade_survives_analyst_refusal(store):
    """live 09:30 장면: 정정 분석가가 API에서 거절돼도 결석 연쇄와 번복 연쇄가 그대로 나온다 (코드 규칙)."""
    import bench
    from margin.agent import AgentRunner
    from replay import DATA, load_events
    events = sorted(load_events(DATA / "events.jsonl"), key=lambda e: e["ts"])
    events = events[: [e["id"] for e in events].index("e10b") + 1]
    _, base = bench.run("offline", events)

    interp = MessageInterpreter.from_file(DATA / "interpretations.json")
    runner = AgentRunner(store, main_model=offline_models()[0], analyst_model=refusing_analyst(), interpreter=interp)
    pipe = Pipeline(store, interp, agent=runner)
    got = {ev["id"]: pipe.process(ev) for ev in events}
    for ev_id in ("e06", "e10"):
        assert any(o.reason_code == "cascade_fallback" for o in got[ev_id])       # 선생님께 이유가 보인다
        want = [d for d in bench.decisions(next(o for e, o, _, _ in base if e["id"] == ev_id))]
        have = [d for d in bench.decisions(got[ev_id]) if d[1] not in ("cascade_fallback", "agent_error")]
        assert have == want
    assert all(ok for _, ok in bench.doyun_checks(store))
