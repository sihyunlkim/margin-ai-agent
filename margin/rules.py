"""결정론적 코드 규칙 (LLM 없음)."""
from __future__ import annotations

import re

from .store import Store

FORM_FIELD_LABELS = {
    "medicine": "약 이름", "dose": "용량", "times": "시간", "count": "횟수",
    "storage": "보관 방법", "signature": "보호자 서명",
}


def mentioned_children(text: str, children: list[dict]) -> list[dict]:
    """본문에 우리 반 아이 이름이 나오면 그 아이들. 이름 앞이 한글이면 다른 단어의 일부로 보고 제외."""
    found = []
    for ch in children:
        if re.search(rf"(?<![가-힣]){re.escape(ch['name'])}", text or ""):
            found.append(ch)
    return found


def render_med_form(form: dict) -> str:
    """정형 투약의뢰서를 원문 텍스트로 옮긴다 (근거 인용의 원문이 된다)."""
    times = ", ".join(form.get("times") or []) or "(없음)"
    sig = "서명 있음" if form.get("signature") else "서명 없음"
    return (f"[투약의뢰서] 아이: {form.get('child', '')} / 날짜: {form.get('date', '')} / "
            f"약: {form.get('medicine') or '(없음)'} / 용량: {form.get('dose') or '(없음)'} / 시간: {times} / "
            f"횟수: {form.get('count') or '(없음)'} / 보관: {form.get('storage') or '(없음)'} / {sig}")


def missing_form_fields(form: dict, required: list[str]) -> list[str]:
    return [FORM_FIELD_LABELS.get(f, f) for f in required if not form.get(f)]


def med_form_changes(form: dict, required: list[str]) -> list[dict]:
    """투약의뢰서 → 투약 시각마다 장부 변경 한 건. 필수 항목이 빠지면 '보류'.

    약은 의뢰서 내용만 옮긴다. 용량이나 투약 여부를 판단하지 않는다.
    """
    missing = missing_form_fields(form, required)
    changes = []
    for t in form.get("times") or ["시간 미기재"]:
        content = f"{form.get('medicine')} {form.get('dose')} {t} ({form.get('storage')})"
        if missing:
            content += f" · 누락: {', '.join(missing)}"
        deadline = f"{form['date']}T{t}:00+09:00" if re.fullmatch(r"\d{2}:\d{2}", t) else None
        changes.append({
            "child": form["child"], "date": form["date"], "item": "투약",
            "key": f"{form.get('medicine')}@{t}", "content": content,
            "status": "보류" if missing else "예정", "deadline": deadline,
            "missing": missing,
        })
    return changes


def pickup_change(store: Store, change: dict) -> dict:
    """하원 인계자 해석 결과를 등록 보호자 목록과 대조해 장부 내용으로 만든다."""
    child = store.child(change["child"])
    person = change["pickup_person"]
    registered = {g["relation"] for g in store.guardians(child["id"]) if g["can_pickup"]}
    is_registered = person in registered
    out = dict(change)
    out["content"] = f"{person} 인계" + ("" if is_registered else " (미등록 보호자)")
    out.setdefault("status", "예정")
    out.setdefault("deadline", f"{change['date']}T{child['pickup_time']}:00+09:00")
    out["registered"] = is_registered
    return out
