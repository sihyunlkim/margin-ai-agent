"""interpret_message: 관계자 메시지 하나 → 장부 변경 목록 (구조화 출력 LLM 호출).

출력 한 건 = {아이, 항목, 변경, 확실도, 원문 인용}. 코드가 그 뒤를 맡는다.
- 인용이 원문에 글자 그대로 있는지 (store.update_ledger)
- 하원 인계자가 등록 보호자인지 (rules.pickup_change)
- 음식이 '불확실'이면 보류 (guards)

녹화본(data/interpretations.json)에 있는 이벤트는 녹화본을 쓴다 (재현성). 없는 이벤트(--inject 등)는
LLM을 부르고, API 키가 없으면 None(해석 대기)을 돌려준다.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from . import rules
from .store import CLASS_CHILD, Store

Item = Literal["출석", "투약", "대체식", "하원", "일반업무"]


class Change(BaseModel):
    child: str = Field(description="우리 반 아이 이름(명단 그대로). 반 전체 일이면 '_class'")
    date: str = Field(description="해당 날짜 YYYY-MM-DD. '오늘/내일'은 메시지 시각 기준으로 계산")
    item: Item
    key: str = Field("default", description="같은 아이·날짜·항목 안에서 구분할 이름. 보통 'default'")
    change: str = Field(description="장부에 적을 내용. 원문에 있는 사실만, 짧게 (예: '결석', '지각 (11시쯤 도착)')")
    status: Literal["예정", "확인됨", "취소됨", "보류"] = "예정"
    certainty: Literal["확실", "불확실"] = Field(
        description="원문만으로 확실하면 '확실'. 추측이 섞이면 '불확실'. 원재료·알레르기 표시가 없는 음식은 항상 '불확실'")
    quote: str = Field(description="근거. 원문에서 글자 그대로 복사한 일부")
    is_correction: bool = Field(False, description="앞서 보낸 내용이나 이미 정해진 일을 번복·정정하면 true")
    pickup_person: str | None = Field(None, description="하원 인계자 관계(엄마, 아빠, 할머니, 삼촌 등). 하원 항목만")
    food: list[str] = Field(default_factory=list, description="언급된 음식 이름들 (대체식 항목만)")
    allergen_info: list[str] = Field(default_factory=list, description="원문에 적힌 알레르기 번호·원재료. 없으면 빈 목록")


class Interpretation(BaseModel):
    changes: list[Change] = Field(description="장부를 바꾸는 내용. 인사·감사·단순 공유면 빈 목록")
    note: str = Field(description="한 줄 요약. 빈 목록이면 왜 장부와 무관한지")


INTERPRET_SYSTEM = """너는 어린이집 만 2세반 담임 선생님의 메시지 해석기다.
관계자(보호자, 원장님, 조리실 등)가 보낸 메시지 하나를 읽고, 아이별 하루 장부(출석/투약/대체식/하원/일반업무)가
어떻게 바뀌는지만 뽑는다.

규칙
- 원문에 있는 사실만 쓴다. 용량, 시간, 사람을 추측해서 채우지 않는다.
- quote는 원문에서 글자 그대로 복사한다. 고쳐 쓰면 코드가 거부한다.
- 아이 이름은 명단에 있는 이름으로 쓴다 ("도윤이" → "도윤").
- 결석은 change="결석", 지각은 change="지각 (도착 예정 시각)".
- 하원 인계자가 바뀌면 item="하원", pickup_person에 관계만 쓴다.
- 서명된 투약의뢰서가 아닌 메시지로 온 투약 요청도 item="투약"으로 뽑는다 (확정 여부는 코드가 판단).
- 음식이 나오는데 원재료나 알레르기 번호가 원문에 없으면 certainty="불확실". 알레르기를 추측하지 않는다.
- 앞선 메시지나 이미 정해진 일을 뒤집으면 is_correction=true.
- 인사, 감사, 장부와 무관한 공유는 changes=[]."""


def _prompt(event: dict, store: Store) -> str:
    contact = store.find_contact(event.get("sender")) or {}
    roster = ", ".join(c["name"] for c in store.children())
    return json.dumps({
        "메시지 시각": event["ts"], "채널": event.get("channel"),
        "보낸 사람": {"이름": contact.get("name"), "역할": contact.get("role"),
                   "아이": (store.child(contact["child_id"]) or {}).get("name") if contact.get("child_id") else None},
        "본문": event.get("text"), "우리 반 명단": roster,
    }, ensure_ascii=False, indent=1)


def normalize(store: Store, changes: list[dict]) -> list[dict]:
    """LLM/녹화본 출력 → 장부 변경 형식. 하원 인계자는 등록 보호자 목록과 코드로 대조한다."""
    out = []
    for ch in changes:
        ch = dict(ch)
        if "change" in ch and "content" not in ch:
            ch["content"] = ch.pop("change")
        ch.setdefault("status", "예정")
        ch.setdefault("key", "default")
        ch.setdefault("certainty", "확실")
        ch.setdefault("is_correction", False)
        if ch.get("child") != CLASS_CHILD and store.child(ch.get("child", "")) is None:
            continue   # 우리 반 아이가 아니면 버린다 (LLM이 이름을 지어내도 장부에 안 들어감)
        if ch.get("item") == "하원" and ch.get("pickup_person"):
            ch = rules.pickup_change(store, ch)
        out.append({k: v for k, v in ch.items() if v not in (None, [])})
    return out


def interpret_messages(event: dict, store: Store) -> list:
    """고정 지시문(캐시) + 이번 메시지. 지시문은 이벤트마다 같으므로 cache_control로 다시 읽지 않게 한다
    (최소 캐시 길이보다 짧으면 API가 조용히 캐시하지 않을 뿐, 오류는 없다)."""
    from langchain_core.messages import HumanMessage, SystemMessage
    return [SystemMessage(content=[{"type": "text", "text": INTERPRET_SYSTEM,
                                    "cache_control": {"type": "ephemeral"}}]),
            HumanMessage(_prompt(event, store))]


class MessageInterpreter:
    """녹화본 우선, 없으면 LLM. Pipeline의 Interpreter 프로토콜도 만족한다."""

    def __init__(self, cassette: dict[str, list[dict]] | None = None, llm: Any = None):
        self.cassette = cassette or {}
        self.llm = llm   # Runnable: messages → Interpretation (with_structured_output)

    @classmethod
    def from_file(cls, path: str | Path | None, llm: Any = None) -> "MessageInterpreter":
        data = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
        return cls({k: v for k, v in data.items() if not k.startswith("_")}, llm)

    @staticmethod
    def structured_llm(model):
        """Claude 구조화 출력(json_schema). Opus 5.5는 강제 tool_choice를 받지 않아 function_calling 대신 이 방식."""
        return model.with_structured_output(Interpretation, method="json_schema")

    def interpret(self, event: dict, store: Store) -> list[dict] | None:
        if event["id"] in self.cassette:
            raw, source = self.cassette[event["id"]], "recorded"
        elif self.llm is not None:
            res = self.llm.invoke(interpret_messages(event, store))
            res = res if isinstance(res, Interpretation) else Interpretation.model_validate(res)
            raw, source = [c.model_dump() for c in res.changes], "llm"
        else:
            return None
        changes = normalize(store, raw)
        store.save_interpretation(event["id"], source, changes)
        return changes
