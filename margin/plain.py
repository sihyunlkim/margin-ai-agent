"""선생님이 보는 문장에서 내부 용어를 뺀다.

LLM(정정 분석가 등)이 쓴 이유에는 'sent_snapshots id 1, ledger_id 4', '근거: e10', 'e03a에서' 같은
내부 id가 섞여 나온다. 추적(LangSmith)·로그에는 원문을 남기고, 선생님 화면과 초안에는 쉬운 한국어만 보낸다.

- 이벤트 id(e03a 등, 장부에 실제로 있는 것만) → "12/13 20:35 메시지"
- 'sent_snapshots', 'ledger_id', 'draft_id' 같은 내부 이름이 들어간 괄호 → 통째로 뺌
- '근거: e10.' 같은 꼬리 → 뺌 (근거 인용은 details에 따로 있다)
"""
from __future__ import annotations

import re

from .store import Store

# 내부 이름: 영문 snake_case, 또는 테이블·칸 이름
_INTERNAL = re.compile(
    r"\b(?:sent_snapshots?|ledger(?:_id|_history)?|draft(?:_id|s)?|decisions?|reason_code|event_id|"
    r"thread(?:_id)?|refusal_key|evidence_\w+|[a-z]+_[a-z_]+)\b(?:\s*(?:id\s*)?[#=:]?\s*\d+)?", re.I)
_EVENT_ID = re.compile(r"(?<![A-Za-z0-9_])(e\d+[a-z]?|inj\d+)(?![A-Za-z0-9_])")
_PAREN = re.compile(r"\s*[(（]([^()（）]*)[)）]")
_EVIDENCE_TAIL = re.compile(r"\s*근거\s*[:：]\s*(?:(?:e\d+[a-z]?|inj\d+)\s*[,·/와및]?\s*)+\.?")
_DRAFT_NO = re.compile(r"\s*초안\s*\d+\s*(?:전송됨|승인됨|거절됨)?")


def _event_label(store: Store | None, eid: str) -> str | None:
    if store is None:
        return None
    ev = store.read_message(eid)
    if not ev:
        return None
    ts = ev.get("ts") or ""
    return f"{ts[5:7]}/{ts[8:10]} {ts[11:16]} 메시지" if len(ts) >= 16 else "이전 메시지"


def teacher_text(text: str | None, store: Store | None = None) -> str:
    """선생님에게 보이는 문장으로 바꾼다. 내부 id가 없으면 그대로 돌려준다."""
    if not text:
        return text or ""
    out = _EVIDENCE_TAIL.sub("", text)

    def paren(m: re.Match) -> str:
        inner = m.group(1)
        if _INTERNAL.search(inner) or _DRAFT_NO.search(inner):
            keep = [p for p in re.split(r"\s*[,;]\s*", inner)
                    if p and not (_INTERNAL.search(p) or _DRAFT_NO.search(p) or _EVENT_ID.fullmatch(p.strip()))]
            return f"({', '.join(keep)})" if keep else ""
        if _EVENT_ID.fullmatch(inner.strip()) and store is not None and store.read_message(inner.strip()):
            return ""          # "메시지(e06)" → "메시지"
        return m.group(0)

    out = _PAREN.sub(paren, out)

    def event(m: re.Match) -> str:
        lb = _event_label(store, m.group(1))
        return lb if lb else m.group(0)

    out = _EVENT_ID.sub(event, out)
    out = _INTERNAL.sub("", out)
    out = re.sub(r"([가-힣])_([가-힣])", r"\1 \2", out)   # 초안 종류 이름 (조리실_취소 → 조리실 취소)
    out = re.sub(r"\s+([,.)])", r"\1", out)
    out = re.sub(r"\(\s*\)", "", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    out = re.sub(r"(?:\s*,\s*)+([.)]|$)", r"\1", out)
    return out.strip()


def has_internal_terms(text: str, store: Store | None = None) -> bool:
    """테스트용: 선생님 문장에 내부 이름이나 장부에 있는 이벤트 id가 남았나."""
    if _INTERNAL.search(text):
        return True
    return any(store is None or store.read_message(m) for m in _EVENT_ID.findall(text))
