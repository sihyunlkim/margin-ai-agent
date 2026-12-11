"""실제 Claude를 부르는 테스트. ANTHROPIC_API_KEY가 없으면 건너뛴다.

    ANTHROPIC_API_KEY=... python -m pytest -m live
LangSmith에 남기려면 LANGSMITH_TRACING=true LANGSMITH_API_KEY=... 도 함께.
"""
import os

import pytest

from margin import MessageInterpreter, Pipeline
from margin.store import normalize_text

from conftest import D1, ts

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY 없음")]


def msg(i, hm, sender, text):
    return {"id": i, "ts": ts(D1, hm), "type": "message", "channel": "kakao", "sender": sender, "text": text}


@pytest.fixture
def live_pipe(store):
    from margin import models
    from margin.agent import AgentRunner
    from margin.drafts import llm_writer
    interp = MessageInterpreter(llm=MessageInterpreter.structured_llm(models.high_model()))
    runner = AgentRunner(store, main_model=models.high_model(), analyst_model=models.high_model(),
                         interpreter=interp, writer=llm_writer(models.low_model()))
    pipe = Pipeline(store, interp, agent=runner)
    pipe.process({"id": "connect", "ts": ts(D1, "07:00"), "type": "connect"})
    return pipe


def test_live_interpret_quotes_verbatim(store):
    from margin import models
    interp = MessageInterpreter(llm=MessageInterpreter.structured_llm(models.high_model()))
    text = "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."
    store.save_event(msg("x", "08:10", "010-0000-1104", text), contact_id="g-c04-mom", text=text)
    changes = interp.interpret(msg("x", "08:10", "010-0000-1104", text), store)
    assert changes and changes[0]["child"] == "도윤" and changes[0]["item"] == "출석"
    assert changes[0]["quote"] in text                      # 인용은 원문 그대로
    assert "결석" in changes[0]["content"]


def test_live_greeting_is_silent(live_pipe):
    outs = live_pipe.process(msg("g", "08:40", "010-0000-1103", "선생님 좋은 아침이에요! 오늘도 잘 부탁드려요"))
    assert all(o.action == "silence" for o in outs)


def test_live_reversal_cascade_waits_for_approval(live_pipe, store):
    live_pipe.process({"id": "f", "ts": ts(D1, "07:05"), "type": "med_form", "channel": "kidsnote", "sender": "kn:c04-mom",
                       "form": {"child": "도윤", "date": D1, "medicine": "콧물시럽", "dose": "3ml", "times": ["13:00"],
                                "count": 1, "storage": "냉장", "signature": True}})
    live_pipe.process(msg("a", "08:10", "010-0000-1104", "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요."))
    med = store.read_ledger(child="도윤", date=D1, item="투약")[0]
    assert med["status"] == "취소됨"                         # 결석 → 아직 안 보낸 투약 취소
    live_pipe.process(msg("b", "09:30", "010-0000-1104", "열이 내려서 늦게라도 갈게요. 11시쯤 도착할 것 같아요."))
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date=D1)}
    assert "지각" in rows["출석"]["content"] or normalize_text("늦게") in normalize_text(rows["출석"]["content"])
    assert rows["투약"]["status"] == "예정"                    # 번복 → 되살림 (13:00 > 11시)
    assert store.sent_snapshots() == []                      # 승인 없이 보낸 것 없음
