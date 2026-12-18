"""2단계 Deep Agent에 그대로 넘길 도구 함수들.

    tools = make_tools(store)
    create_deep_agent(tools=[tools.read_ledger, tools.update_ledger, ...])

모두 JSON으로 직렬화되는 dict/list만 돌려준다.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .store import Store


@dataclass
class Tools:
    read_ledger: Callable[..., list[dict]]
    update_ledger: Callable[..., dict]
    search_decisions: Callable[..., dict]
    read_message: Callable[..., dict]


def make_tools(store: Store) -> Tools:
    def read_ledger(child: str, date: str) -> list[dict]:
        """아이(이름 또는 id)의 그날 장부 줄(출석/투약/대체식/하원/일반업무)을 돌려준다.
        반 전체 항목은 child='_class'."""
        return store.read_ledger(child=child, date=date)

    def update_ledger(child: str, date: str, item: str, content: str, status: str,
                      evidence_event_id: str, evidence_quote: str, key: str = "default",
                      deadline: str | None = None) -> dict:
        """장부 한 줄을 고친다. 근거 인용은 원문에 글자 그대로 있어야 한다.
        result: created | updated | no_change(= 침묵) | reconfirm_required(이미 전송/확인된 작업 번복)."""
        ev = store.read_message(evidence_event_id)
        res = store.update_ledger(child, date, item, content, status, key=key, deadline=deadline,
                                  evidence_event_id=evidence_event_id, evidence_quote=evidence_quote,
                                  at=ev["ts"] if ev else None)
        return {"result": res["result"], "ledger_id": res["ledger_id"], "row": res["after"],
                "before": res["before"]}

    def search_decisions(child: str | None = None, since: str | None = None, item: str | None = None) -> dict:
        """이전 결정(알림·침묵·보류 기록)과 장부 변경 이력, 보낸 스냅샷, 초안(승인·거절 기록)을 찾는다. 읽기 전용."""
        decisions = store.decisions(child=child, since=since, item=item)
        rows = store.read_ledger(child=child, item=item)
        if since:
            rows = [r for r in rows if r["date"] >= since[:10]]
        history = {r["id"]: store.ledger_history(r["id"]) for r in rows}
        row_ids = {r["id"] for r in rows}
        cid = store.child_id(child) if child else None
        name = (store.child(cid) or {}).get("name", "") if cid else ""
        snaps = [s for s in store.sent_snapshots(since)
                 if child is None or s["ledger_id"] in row_ids or (name and name in s["recipient"])]
        drafts = [d for d in store.drafts() if cid is None or d["child_id"] == cid]
        return {"decisions": decisions, "ledger_rows": rows, "ledger_history": history, "sent_snapshots": snaps,
                "drafts": drafts}

    def read_message(event_id: str) -> dict:
        """원문 이벤트(채널, 보낸 사람, 시각, 본문)를 그대로 돌려준다."""
        ev = store.read_message(event_id)
        return ev or {"error": f"없는 이벤트: {event_id}"}

    return Tools(read_ledger, update_ledger, search_decisions, read_message)
