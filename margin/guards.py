"""하지 않는 일 — 프롬프트에만 적지 않고 코드로 강제한다.

| 하지 않는 일                      | 코드 위치                                  |
| 선생님 승인 없이 보내지 않는다     | drafts.Outbox.send (승인 기록 없으면 NotApproved) + 에이전트 interrupt_on |
| 알레르기를 추측하지 않는다         | guard_change: 음식 해석이 '불확실'이면 "확인하지 못했습니다" + 보류 |
| 거절한 건을 다시 묻지 않는다       | drafts.Drafter.draft: 같은 건 거절 기록이 있으면 초안을 만들지 않음 |
| 서명된 의뢰서 없이 투약을 확정하지 않는다 | guard_change: 서명된 투약의뢰서가 없으면 보류 |
| 다른 아이 보호자 말로 하원을 바꾸지 않는다 | pipeline.hold_other_guardian_pickup: 보류 + 등록 보호자 확인 |
| 조건부 답으로 아이를 보내지 않는다 | rules.pickup_reply: 조건·되물음이면 보류한 채 다시 확인 |
| 이미 보낸 취소를 조용히 되살리지 않는다 | store.update_ledger: reconfirm_required |

에이전트(LLM)가 무엇을 요청하든 장부에 쓰기 직전에 이 검사를 지난다.
"""
from __future__ import annotations

from dataclasses import dataclass

from .store import CLASS_CHILD, Store

FOOD_ITEMS = frozenset({"대체식"})
MED_CONFIRMED = frozenset({"예정", "확인됨", "전송됨", "완료"})
ALLERGY_UNVERIFIED = "알레르기 확인하지 못했습니다"
MED_FORM_NEEDED = "정식 투약의뢰서(서명) 필요"


@dataclass
class GuardResult:
    content: str
    status: str
    code: str | None = None      # 가드가 바꿨으면 이유 코드
    reason: str | None = None


def signed_med_form(store: Store, child_id: str, date: str) -> dict | None:
    """그 아이·날짜의 서명된 투약의뢰서 이벤트."""
    for ev in store.events_of("med_form"):
        form = ev["raw"].get("form") or {}
        ch = store.child(form.get("child", ""))
        if ch and ch["id"] == child_id and form.get("date") == date and form.get("signature"):
            return ev
    return None


def allergic_children(store: Store, child_id: str) -> list[str]:
    ids = [c["id"] for c in store.children()] if child_id == CLASS_CHILD else [child_id]
    out = []
    for cid in ids:
        for al in store.allergies(cid):
            out.append(f"{store.child(cid)['name']}({al['allergen']})")
    return out


def _uncertain_food(store: Store, item: str, evidence_event_id: str | None, certainty: str | None) -> bool:
    if item not in FOOD_ITEMS:
        return False
    if certainty is not None:
        return certainty != "확실"
    interp = store.interpretation(evidence_event_id) if evidence_event_id else None
    if not interp:
        return False
    return any(c.get("item") == item and c.get("certainty") == "불확실" for c in interp["changes"] or [])


def guard_change(store: Store, *, child_id: str, date: str, item: str, content: str, status: str,
                 evidence_event_id: str | None, certainty: str | None = None) -> GuardResult:
    # 1) 서명된 의뢰서 없이 투약을 확정하지 않는다
    if item == "투약" and status in MED_CONFIRMED and not signed_med_form(store, child_id, date):
        if MED_FORM_NEEDED not in content:
            content = f"{content} · {MED_FORM_NEEDED}"
        return GuardResult(content, "보류", "med_unsigned_held",
                           "서명된 투약의뢰서가 없어 투약을 확정하지 않음 → 보류, 정식 의뢰서 필요")

    # 2) 알레르기를 추측하지 않는다
    if status != "취소됨" and _uncertain_food(store, item, evidence_event_id, certainty):
        if not content.startswith(ALLERGY_UNVERIFIED):
            who = allergic_children(store, child_id)
            content = f"{ALLERGY_UNVERIFIED}: {content} (원재료·알레르기 정보 없음)"
            if who:
                content += f" · 주의: {', '.join(who)}"
        return GuardResult(content, "보류", "allergy_unverified_held",
                           "원재료·알레르기 정보가 없는 음식 → 추측하지 않고 보류, 확인 요청")

    return GuardResult(content, status)
