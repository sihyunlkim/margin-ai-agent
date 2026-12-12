"""결정론적 코드 규칙 (LLM 없음)."""
from __future__ import annotations

import re

from .store import CLASS_CHILD, Store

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


def med_content(form: dict, time: str) -> str:
    """의뢰서 → 투약 장부 줄의 내용."""
    return f"{form.get('medicine')} {form.get('dose')} {time} ({form.get('storage')})"


def med_hint(content: str, key: str = "default", deadline: str | None = None, form: dict | None = None) -> dict:
    """의뢰서 확인 화면의 빈칸을 미리 채울 값. 원문에 있는 것만 옮기고, 없으면 비워 둔다 (선생님이 종이를 보고 채운다)."""
    form = form or {}
    text = re.split(r"\s*·\s*", content or "")[0]
    dose = re.search(r"\d+(?:\.\d+)?\s*(?:ml|mL|ML|cc|mg|g|알|정|포|스푼|방울)", text)
    time = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?!\d)", text)
    storage = re.search(r"냉장|실온", text)
    name = re.search(r"[가-힣A-Za-z]*(?:시럽|해열제|항생제|연고|안약|제|약)(?=[\s을를은는이가도,.]|$)", text)
    return {"medicine": form.get("medicine") or (key.split("@", 1)[0] if "@" in key else name.group(0) if name else ""),
            "dose": form.get("dose") or (dose.group(0) if dose else ""),
            "time": (deadline[11:16] if deadline else f"{int(time.group(1)):02d}:{time.group(2)}" if time
                     else (form.get("times") or [""])[0]),
            "storage": form.get("storage") or (storage.group(0) if storage else "")}


def med_form_changes(form: dict, required: list[str]) -> list[dict]:
    """투약의뢰서 → 투약 시각마다 장부 변경 한 건. 필수 항목이 빠지면 '보류'.

    약은 의뢰서 내용만 옮긴다. 용량이나 투약 여부를 판단하지 않는다.
    """
    missing = missing_form_fields(form, required)
    changes = []
    for t in form.get("times") or ["시간 미기재"]:
        content = med_content(form, t)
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


# ---------------------------------------------------------------------- 코드로 먼저 거르기 (LLM 전에)
# 결석 연락으로 보이는 말
ABSENCE_WORDS = re.compile(r"결석|쉴게|쉬겠|쉬어요|쉴께|못\s*가요|못\s*가겠|안\s*보낼|못\s*보낼|안\s*보내요|못\s*보내요")
# 하나라도 있으면 '같은 결석 소식'이라고 단정하지 않는다 (번복, 시각, 다른 날, 다른 일). 보수적으로 넓게 잡는다.
CHANGE_WORDS = re.compile(
    r"늦|지각|등원|도착|갈게|갈께|갈 수|보낼게|보낼께|데리러|하원|약|투약|간식|점심|식사|알레르|원재료|"
    r"내일|모레|다음|주말|월요일|화요일|수요일|목요일|금요일|\d+\s*시|\d+:\d+|오전|오후|"
    r"취소|번복|정정|아니|대신|그런데|근데|혹시|괜찮아|나아|내려서|좋아져|\?")


def known_absence(store: Store, contact: dict | None, text: str, date: str) -> dict | None:
    """이미 장부에 '결석'인 아이에 대해 보호자가 다시 보낸 결석 연락이면 그 출석 줄을 돌려준다.

    이 경우 장부가 바뀔 수 없으므로 LLM(메인 에이전트·해석기)을 부르지 않고 침묵한다.
    판단이 애매하면(번복·시각·다른 날·다른 아이·다른 일 단어) None → 원래대로 에이전트가 본다.
    """
    if not contact or not contact.get("child_id") or not text:
        return None
    if not ABSENCE_WORDS.search(text) or CHANGE_WORDS.search(text):
        return None
    names = {c["id"] for c in mentioned_children(text, store.children())}
    if names - {contact["child_id"]}:
        return None   # 다른 아이 이름이 섞이면 코드가 단정하지 않는다
    rows = [r for r in store.read_ledger(child=contact["child_id"], date=date, item="출석")
            if r["key"] == "default"]
    if not rows or rows[0]["status"] == "취소됨" or "결석" not in rows[0]["content"]:
        return None
    return rows[0]


# ---------------------------------------------------------------------- 모르는 사람 하원: 등록 보호자에게 묻고 답으로 정한다
RELATIONS = ("외할머니", "외할아버지", "할머니", "할아버지", "외삼촌", "삼촌", "이모부", "이모", "고모부", "고모",
             "숙모", "큰엄마", "큰아빠", "작은엄마", "작은아빠", "언니", "오빠", "누나", "형", "엄마", "아빠")
REPLY_NO = re.compile(r"아니|아뇨|안\s*돼|안되|모르는|보내지\s*마|보내지\s*말|절대|그런\s*연락|못\s*가세요|아닙니다|"
                      r"아닌데|싫어|^\s*(노|ㄴㄴ)(?![가-힣])")
REPLY_YES = re.compile(r"^\s*(네+|넵|넹|예|응|ㅇㅇ|ㅇㅋ|오케이|ok|okay)(?![가-힣])|맞아요|맞습니다|맞아|보내\s*주세요|보내주세요|"
                       r"괜찮아요|괜찮습니다|가도\s*돼|데려가도|데려가셔도|부탁드려요|그래\s*주세요|보내셔도",
                       re.IGNORECASE)
# 허락처럼 보여도 확정하면 안 되는 말: 조건("하연이 삼촌분이면 맞아요"), 되물음, 짐작. 아이를 보내는 일이라 다시 묻는다.
# "오시면/가면/그러면 보내 주세요"는 조건이 아니라 때를 말하는 허락이라 뺀다.
REPLY_UNSURE = re.compile(r"(?<!오시)(?<!오)(?<!가시)(?<!가)(?<!하시)(?<!도착하)(?<!그러)(?<!그렇다)면(?![가-힣])|"
                          r"\?|혹시|인가요|누구|누군|아마|같아요|같은데|같습니다|확인해\s*볼|물어볼")
OPEN_ASK = ("초안", "승인됨", "전송됨")   # 아직 보내기 전이어도 보호자가 먼저 답할 수 있다 (선생님이 전화로 물었거나 승인이 늦음)


def claimed_relation(text: str) -> str | None:
    """'지우 삼촌인데요' → '삼촌'. 긴 이름부터 찾는다 (외할머니 > 할머니)."""
    return next((r for r in RELATIONS if r in (text or "")), None)


def primary_guardian(store: Store, child_id: str, exclude: str | None = None) -> dict | None:
    """확인을 물을 등록 보호자: 엄마 → 아빠 → 그 밖. 연락이 왔다고 주장된 관계(예: 할머니)는 빼고 고른다."""
    order = {"엄마": 0, "아빠": 1}
    gs = [g for g in store.guardians(child_id) if g["relation"] != exclude]
    gs.sort(key=lambda g: order.get(g["relation"], 9))
    for g in gs:
        c = store.contact(g["contact_id"])
        if c:
            return c
    return None


def other_childs_guardian(store: Store, contact: dict | None, child_id: str) -> bool:
    """우리 반 보호자이지만 이 아이의 등록 보호자는 아닌 사람 (예: 지안이 하원을 말하는 서아 엄마)."""
    if not contact or contact.get("role") != "보호자" or child_id == CLASS_CHILD or contact.get("child_id") == child_id:
        return False
    return contact["id"] not in {g["contact_id"] for g in store.guardians(child_id)}


def open_pickup_question(store: Store, contact: dict | None, date: str) -> tuple[dict, dict] | None:
    """이 보호자에게 열려 있는 '하원 확인' 질문: (보류 중인 하원 줄, 그 확인 요청 초안).
    초안이 아직 승인 전이어도 열린 질문으로 본다. 선생님이 거절한 질문은 열린 질문이 아니다."""
    if not contact or not contact.get("child_id"):
        return None
    rows = [r for r in store.read_ledger(child=contact["child_id"], date=date, item="하원")
            if r["key"].startswith("unverified:") and r["status"] == "보류"]
    asks = [(r, d) for d in store.drafts() for r in rows
            if d["kind"] == "하원_확인" and d["ledger_id"] == r["id"] and d["status"] in OPEN_ASK]
    return asks[-1] if asks else None


def pickup_reply(store: Store, contact: dict | None, text: str, date: str) -> tuple[dict, bool | None, dict] | None:
    """등록 보호자가 열려 있는 '하원 확인' 질문에 답한 것이면 (보류 중인 하원 줄, 허락 여부, 질문 초안).
    허락 여부가 None이면 조건이 붙었거나 되물은 답이다 ("하연이 삼촌분이면, 맞아요!") → 보류한 채 다시 묻는다.
    "네", "아니요", "네 이모 맞아요. 보내 주세요." 같은 짧은 답도 질문과 이어서 본다.
    답이 분명하지 않으면(네·아니요가 없거나 둘 다 있거나 다른 이야기가 섞임) None → 에이전트가 질문을 함께 받아서 본다."""
    if not text:
        return None
    ask = open_pickup_question(store, contact, date)
    if ask is None:
        return None   # 보호자에게 물은 적이 없으면 이 메시지를 답으로 보지 않는다
    no, yes = bool(REPLY_NO.search(text)), bool(REPLY_YES.search(text))
    if re.search(r"약|투약|결석|간식|점심|내일", text):
        return None   # 다른 일이 섞이면 코드가 단정하지 않는다
    row, draft = ask
    others = {c["id"] for c in mentioned_children(text, store.children())} - {
        row["child_id"], row["key"].removeprefix("unverified:guardian:")}   # 부탁한 보호자를 '서아 엄마'로 부르는 것은 괜찮다
    if yes and (REPLY_UNSURE.search(text) or (others and not no)):
        return row, None, draft   # 조건·되물음, 또는 다른 아이 이야기 → 이 아이를 보내도 된다는 답으로 보지 않는다
    if no == yes:
        return None
    return row, yes, draft