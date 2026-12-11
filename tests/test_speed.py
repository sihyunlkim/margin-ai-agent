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


def test_streaming_and_thinking_summary_only_on_agent_roles(monkeypatch):
    main, interp = models.request_kwargs("main"), models.request_kwargs("interpret")
    assert main["streaming"] and main["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "streaming" not in interp and "thinking" not in interp     # 구조화 출력은 한 번에 받는다
    monkeypatch.setenv("MARGIN_SHOW_THINKING", "0")
    assert "thinking" not in models.request_kwargs("analyst")
    assert models.request_kwargs("analyst")["streaming"]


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
    with pytest.raises(Captured):
        pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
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
    with pytest.raises(Captured):
        pipe.process(msg("a", "08:10", MOM_DOYUN, "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    p = capture[-1]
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
