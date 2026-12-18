"""LangSmith 추적.

켜는 법 (코드 수정 없음):
    export LANGSMITH_TRACING=true
    export LANGSMITH_API_KEY=lsv2_...
    export LANGSMITH_PROJECT=margin          # 선택, 기본 "default"

- 이벤트 하나 = 추적 하나 (`margin:<type>:<event_id>`). 코드 필터에서 끝난 침묵(관계자 아님, 중복)도 남는다.
  출력에 결정(알림·침묵·기록)과 이유가 붙는다. 선생님 화면용 이유와 원문 이유(trace_reason)를 같이 남긴다.
- 그 안에 Deep Agent 실행(메인 에이전트 → 도구 → `correction-analyst` 서브에이전트)이 자식으로 붙는다.
- 한 번의 리플레이는 metadata.thread_id(= session_id)로 묶여 LangSmith Threads 화면에서 하루 흐름으로 보인다.
- 짧게 끝나는 CLI라서 끝날 때 flush()로 남은 추적을 보낸다.

키가 없으면 traceable은 아무것도 하지 않는다 (오프라인 테스트·리플레이 그대로).
"""
from __future__ import annotations

import os
import uuid
from dataclasses import asdict
from typing import Any, Callable


def enabled() -> bool:
    try:
        from langsmith.utils import tracing_is_enabled
        return bool(tracing_is_enabled())
    except Exception:   # pragma: no cover - langsmith 없음
        return False


def status() -> str:
    """리플레이 첫 줄에 찍을 한 줄 상태."""
    if not enabled():
        return ""
    if not (os.environ.get("LANGSMITH_API_KEY") or os.environ.get("LANGCHAIN_API_KEY")):
        return "LangSmith: LANGSMITH_TRACING은 켜졌지만 LANGSMITH_API_KEY가 없음 → 전송 실패할 수 있음"
    project = os.environ.get("LANGSMITH_PROJECT") or os.environ.get("LANGCHAIN_PROJECT") or "default"
    return f"LangSmith 추적 켜짐 · 프로젝트: {project}"


def new_session_id() -> str:
    return str(uuid.uuid4())


def _inputs(inputs: dict) -> dict:
    ev = inputs.get("ev") or {}
    return {"event": ev}


def _outputs(outs: Any) -> dict:
    rows = []
    for o in outs or []:
        d = asdict(o) if hasattr(o, "__dataclass_fields__") else dict(o)
        rows.append({k: d.get(k) for k in ("action", "reason_code", "reason", "child_id", "date", "item", "ledger_id")}
                    | {"trace_reason": (d.get("details") or {}).get("trace_reason")})
    return {"decisions": rows}


def traced_event(fn: Callable) -> Callable:
    """Pipeline._process 같은 (self, ev) → list[Outcome] 함수를 LangSmith chain 실행으로 감싼다."""
    try:
        from langsmith import traceable
    except Exception:   # pragma: no cover
        return fn
    return traceable(run_type="chain", name="margin.event", process_inputs=_inputs, process_outputs=_outputs)(fn)


def event_extra(ev: dict, session_id: str | None, sender: str | None) -> dict:
    """호출마다 바뀌는 이름·태그·메타데이터 (traceable의 langsmith_extra)."""
    md = {"event_id": ev.get("id"), "event_type": ev.get("type"), "ts": ev.get("ts"),
          "channel": ev.get("channel"), "sender": sender}
    if session_id:
        md |= {"thread_id": session_id, "session_id": session_id}
    return {"name": f"margin:{ev.get('type')}:{ev.get('id')}", "tags": ["margin", str(ev.get("type"))],
            "metadata": md}


def flush() -> None:
    """남은 추적을 보낸다. 꺼져 있으면 아무것도 하지 않는다."""
    if not enabled():
        return
    try:
        from langchain_core.tracers.langchain import wait_for_all_tracers
        wait_for_all_tracers()
    except Exception:   # pragma: no cover
        pass
    try:
        from langsmith.run_trees import get_cached_client
        get_cached_client().flush()
    except Exception:   # pragma: no cover
        pass
