"""초안과 전송.

- 투약보고서는 공식 서류라 LLM 없이 고정 양식에 코드로 채운다.
- 나머지 안내 문장은 writer(낮은 등급 LLM, 사실만)로 다듬거나, writer가 없으면 고정 문형을 쓴다.
- 같은 건을 선생님이 거절했으면 다시 초안을 만들지 않는다 (하지 않는 일).
- 전송은 승인 기록이 있는 초안만 가능하다 (하지 않는 일). 에이전트의 interrupt_on과 별개로 여기서 한 번 더 막는다.
"""
from __future__ import annotations

from typing import Callable, Protocol

from .plain import teacher_text
from .store import Store

KINDS = ("투약보고서", "조리실_취소", "조리실_재준비", "의뢰서_요청", "원재료_확인", "안내", "인수인계")
FIXED_KINDS = ("투약보고서", "인수인계")   # LLM 없이 코드가 쓴 문장 그대로

MED_REPORT_TEMPLATE = ("[투약보고서] {date} {child} · 약: {medicine} · 용량: {dose} · 의뢰 시각: {time} · "
                       "투약 시각: {given_at} · 보관: {storage} · 특이사항: {note}")

FALLBACK_TEMPLATES = {
    "조리실_취소": "[조리실] {child} {date} 대체식 취소 요청: {facts}",
    "조리실_재준비": "[조리실] {child} {date} 대체식 재준비 가능 여부 확인 부탁드립니다: {facts}",
    "의뢰서_요청": "{child} 보호자님, 투약을 위해 키즈노트 투약의뢰서(보호자 서명 포함)를 작성해 주세요. ({facts})",
    "원재료_확인": "{date} {facts} 원재료와 알레르기 유발 식품 정보를 알려 주실 수 있을까요?",
    "안내": "{facts}",
}


class NotApproved(PermissionError):
    """선생님 승인 기록이 없는 초안을 보내려 함."""


class Writer(Protocol):
    def __call__(self, *, kind: str, recipient: str, facts: str) -> str: ...


def refusal_key(recipient: str, kind: str, child_id: str | None, date: str | None, ledger_id: int | None) -> str:
    """'같은 건' = 같은 받는 사람 + 같은 종류 + 같은 아이·날짜 + 같은 장부 줄."""
    return f"{recipient}|{kind}|{child_id}|{date}|{ledger_id}"


def med_report(store: Store, row: dict, given_at: str, note: str = "없음") -> tuple[str, str]:
    """(받는 사람, 보고서 본문). 의뢰서 원문에서 그대로 옮긴다. 용량·투약 여부를 판단하지 않는다."""
    ev = store.read_message(row["evidence_event_id"]) if row.get("evidence_event_id") else None
    form = (ev or {}).get("raw", {}).get("form") or {}
    if not form:  # 장부 줄 이력에서 의뢰서 이벤트 찾기
        for h in store.ledger_history(row["id"]):
            e = store.read_message(h["event_id"]) if h["event_id"] else None
            if e and e["type"] == "med_form":
                ev, form = e, e["raw"]["form"]
                break
    contact = store.contact(ev["contact_id"]) if ev and ev.get("contact_id") else None
    recipient = contact["name"] if contact else f"{store.child(row['child_id'])['name']} 보호자"
    time = row["key"].split("@", 1)[1] if "@" in row["key"] else "-"
    content = MED_REPORT_TEMPLATE.format(
        date=row["date"], child=store.child(row["child_id"])["name"], medicine=form.get("medicine", "-"),
        dose=form.get("dose", "-"), time=time, given_at=given_at[11:16] if "T" in given_at else given_at,
        storage=form.get("storage", "-"), note=note or "없음")
    return recipient, content


WRITER_PROMPT = """너는 어린이집 담임 선생님이 보낼 짧은 안내 문장을 다듬는다.
주어진 사실만 쓴다. 새 사실(시간, 양, 이유, 약속)을 덧붙이지 않는다. 존댓말 1~2문장. 인사말과 서명은 넣지 않는다."""


def llm_writer(model) -> Writer:
    """낮은 등급 LLM(Haiku)으로 문장만 다듬는다. 투약보고서에는 쓰지 않는다."""
    def write(*, kind: str, recipient: str, facts: str) -> str:
        msg = model.invoke([("system", WRITER_PROMPT),
                            ("human", f"받는 사람: {recipient}\n종류: {kind}\n사실: {facts}")])
        return (getattr(msg, "text", None) or str(msg.content)).strip()
    return write


def refusal_reason(d: dict) -> str:
    return f"선생님이 같은 건을 이미 거절함({d['decided_at']}): {d['decision_reason'] or '사유 없음'}"


class Drafter:
    def __init__(self, store: Store, writer: Writer | None = None):
        self.store = store
        self.writer = writer

    def refused(self, *, kind: str, ledger_id: int | None = None, key: str | None = None) -> dict | None:
        """선생님이 거절한 '같은 건'. 장부 줄이 있으면 받는 사람 표기(LLM이 '지안 엄마'/'지안 어머님' 등으로 달리 쓸 수 있음)와
        무관하게 같은 종류·같은 장부 줄이면 같은 건이다. 장부 줄이 없으면 refusal_key 전체로 비교한다."""
        if ledger_id:
            hits = [d for d in self.store.drafts(status="거절됨") if d["kind"] == kind and d["ledger_id"] == ledger_id]
        else:
            hits = self.store.drafts(status="거절됨", refusal_key=key) if key else []
        return hits[-1] if hits else None

    def draft(self, *, recipient: str, kind: str, facts: str = "", child: str | None = None,
              date: str | None = None, ledger_id: int | None = None, apply_status: str | None = None,
              event_id: str | None = None, at: str | None = None, given_at: str | None = None) -> dict:
        if kind not in KINDS:
            return {"result": "error", "error": f"알 수 없는 초안 종류: {kind}. 가능한 값: {KINDS}"}
        row = self.store.ledger_row(ledger_id) if ledger_id else None
        child_id = row["child_id"] if row else (self.store.child_id(child) if child else None)
        date = date or (row["date"] if row else None)
        if kind == "투약보고서":
            if row is None:
                return {"result": "error", "error": "투약보고서는 투약 장부 줄(ledger_id)이 필요"}
            recipient, content = med_report(self.store, row, given_at or at or "", facts or "없음")

        key = refusal_key(recipient, kind, child_id, date, ledger_id)
        r = self.refused(kind=kind, ledger_id=ledger_id, key=key)
        if r:
            return {"result": "skipped_refused_before", "refused_draft_id": r["id"], "reason": refusal_reason(r)}
        for d in self.store.drafts(status="초안", refusal_key=key):
            return {"result": "already_drafted", "draft": d}

        if kind == "인수인계":
            content = teacher_text(facts, self.store)   # margin.handover가 장부로 만든 고정 양식
        elif kind != "투약보고서":
            name = self.store.child(child_id)["name"] if child_id and child_id != "_class" else "반 전체"
            if self.writer is not None:
                content = self.writer(kind=kind, recipient=recipient, facts=facts)
            else:
                content = FALLBACK_TEMPLATES[kind].format(child=name, date=date or "", facts=facts)
            content = teacher_text(content, self.store)   # 보내는 문장에 내부 id가 섞이지 않게
        d = self.store.create_draft(recipient=recipient, kind=kind, content=content, created_at=at,
                                    event_id=event_id, child_id=child_id, date=date, ledger_id=ledger_id,
                                    apply_status=apply_status, refusal_key=key)
        return {"result": "drafted", "draft": d}


class Outbox:
    """승인된 초안만 보낸다. 보낸 스냅샷을 남기고, 같은 내용은 다시 보내지 않는다."""

    def __init__(self, store: Store, deliver: Callable[[dict], None] | None = None):
        self.store = store
        self.deliver = deliver or (lambda d: None)   # 실제 채널 연동 자리 (리플레이에서는 기록만)

    def approve(self, draft_id: int, at: str) -> dict:
        return self.store.set_draft(draft_id, status="승인됨", decided_at=at)

    def reject(self, draft_id: int, at: str, reason: str | None) -> dict:
        return self.store.set_draft(draft_id, status="거절됨", decided_at=at, decision_reason=reason)

    def send(self, draft_id: int, at: str) -> dict:
        d = self.store.draft(draft_id)
        if d is None:
            return {"result": "error", "error": f"없는 초안: {draft_id}"}
        if d["status"] == "전송됨":
            return {"result": "already_sent", "draft": d}
        if d["status"] != "승인됨":
            raise NotApproved(f"선생님 승인 없이 보낼 수 없음 (초안 {draft_id}: {d['status']})")
        date = d["date"] or at[:10]
        if self.store.snapshot_diff(d["recipient"], date, d["content"]) == "no_change":
            self.store.set_draft(draft_id, status="전송됨")
            return {"result": "already_sent_same", "draft": self.store.draft(draft_id)}
        self.deliver(d)
        self.store.record_sent(d["recipient"], date, d["content"], at, d["event_id"], d["ledger_id"], d["id"])
        self.store.set_draft(draft_id, status="전송됨")
        applied = None
        if d["apply_status"] and d["ledger_id"]:
            row = self.store.ledger_row(d["ledger_id"])
            res = self.store.update_ledger(row["child_id"], row["date"], row["item"], row["content"],
                                           d["apply_status"], key=row["key"], deadline=row["deadline"], at=at)
            applied = {"result": res["result"], "status": res["after"]["status"]}
        return {"result": "sent", "draft": self.store.draft(draft_id), "ledger": applied}
