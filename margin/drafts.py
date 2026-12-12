"""초안과 전송.

- 투약보고서는 공식 서류라 LLM 없이 고정 양식에 코드로 채운다.
- 나머지 안내 문장은 writer(낮은 등급 LLM, 사실만)로 다듬거나, writer가 없으면 고정 문형을 쓴다.
- 같은 건을 선생님이 거절했으면 다시 초안을 만들지 않는다 (하지 않는 일).
- 전송은 승인 기록이 있는 초안만 가능하다 (하지 않는 일). 에이전트의 interrupt_on과 별개로 여기서 한 번 더 막는다.
"""
from __future__ import annotations

import difflib
import re
from typing import Callable, Protocol

from .plain import teacher_text
from .store import Store

KINDS = ("투약보고서", "조리실_취소", "조리실_재준비", "의뢰서_요청", "원재료_확인", "안내", "인수인계", "하원_확인")
# LLM 없이 코드가 쓴 문장 그대로. 보호자에게 가는 요청(의뢰서·하원 확인)도 같은 상황이면 늘 같은 문장이 되게 코드가 쓴다.
FIXED_KINDS = ("투약보고서", "인수인계", "의뢰서_요청", "하원_확인")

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


class BadDraftText(PermissionError):
    """보내면 안 되는 문장 (모델의 혼잣말, 영어 메모, 같은 문장 반복 등)."""


# ---------------------------------------------------------------------- 초안 문장 검사 (보내기 전에 코드가)
ALLOWED_LATIN = {"ml", "mg", "kg", "cm", "mm", "ok"}
META = re.compile(r"(?i)\b(hmm+|wait|fix|actually|note|draft|revis\w*|correct\w*|let me|i will|i'll)\b|"
                  r"수정\s*:|다시 쓰면|고쳐 쓰|잠깐|초안\s*:|<\s*/?\s*thinking|```|\[\s*(생각|메모|note)")
MAX_DRAFT_CHARS = 400


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?。])\s+|\n+", text)
    return [re.sub(r"\s+", " ", p).strip(" .!?。") for p in parts if p.strip()]


def draft_problems(text: str) -> list[str]:
    """선생님 이름으로 나갈 문장에 섞이면 안 되는 것. 빈 목록이면 통과."""
    problems = []
    if not text or not text.strip():
        return ["빈 문장"]
    latin = [w for w in re.findall(r"[A-Za-z]{2,}", text) if w.lower() not in ALLOWED_LATIN]
    if latin:
        problems.append(f"영어 단어: {', '.join(latin[:5])}")
    if META.search(text):
        problems.append("모델의 혼잣말·수정 메모")
    sents = [s for s in _sentences(text) if len(s) >= 8]
    for i, a in enumerate(sents):
        if any(difflib.SequenceMatcher(None, a, b).ratio() >= 0.8 for b in sents[i + 1:]):
            problems.append(f"같은 문장 반복: {a[:30]}")
            break
    if len(text) > MAX_DRAFT_CHARS:
        problems.append(f"너무 김 ({len(text)}자)")
    return problems


def _josa(word: str, pair: tuple[str, str] = ("이", "가")) -> str:
    """받침이 있으면 앞 글자, 없으면 뒤 글자 (서명이 / 시간이 / 용량이 / 보관 방법이)."""
    ch = (word or " ")[-1]
    if "가" <= ch <= "힣":
        return pair[0] if (ord(ch) - 0xAC00) % 28 else pair[1]
    return pair[0]


def med_request_text(store: Store, row: dict | None, child_name: str) -> str:
    """서명된 투약의뢰서가 없을 때 보호자에게: 무엇이 빠졌고 어떻게 내면 되는지. 같은 상황이면 늘 같은 문장."""
    from .guards import MED_FORM_NEEDED
    content = (row or {}).get("content", "")
    missing = []
    m = re.search(r"누락:\s*([^·]+)", content)
    if m:
        missing = [x.strip() for x in m.group(1).split(",") if x.strip()]
    what = re.sub(r"\s*·\s*(누락:[^·]*|" + re.escape(MED_FORM_NEEDED) + r")", "", content).strip(" ·")
    what = re.sub(r"\s*\((냉장|실온|상온)\)", "", what)
    head = f"{child_name} 보호자님, {what + ' ' if what else ''}투약 요청 잘 받았어요."
    if missing:
        last = missing[-1]
        body = (f"보내 주신 투약의뢰서에 {', '.join(missing)}{_josa(last)} 빠져 있어서 아직 투약할 수 없어요. "
                "키즈노트 투약의뢰서를 다시 열어 빠진 항목을 채우고 보호자 서명까지 해서 보내 주세요.")
    else:
        body = ("투약은 보호자 서명이 있는 투약의뢰서가 있어야 해 드릴 수 있어요. "
                "키즈노트 투약의뢰서에 약 이름, 용량, 투약 시간, 보관 방법을 적고 보호자 서명까지 해서 보내 주세요.")
    return f"{head} {body} 서명된 의뢰서를 받으면 바로 투약 목록에 올릴게요."


def pickup_check_text(child_name: str, caller: str, number: str | None) -> str:
    """모르는 사람의 하원 요청을 등록 보호자에게 확인. 확인 전에는 아이를 보내지 않는다."""
    via = f" {number} 번호로" if number else ""
    return (f"{child_name} 보호자님, 오늘{via} '{caller}'{_josa(caller, ('이라고', '라고'))} 하시는 분이 {child_name}{_josa(child_name, ('이를', '를'))} "
            f"데리러 와도 되는지 물어 오셨어요. 등록된 연락처가 아니라 확인 전까지는 {child_name}{_josa(child_name, ('이를', '를'))} "
            "보내지 않을게요. 보내셔도 되는 분이 맞는지 답장 부탁드려요.")


def other_guardian_check_text(child_name: str, asker: str) -> str:
    """다른 아이 보호자가 이 아이의 하원도 맡겠다고 함 → 이 아이의 등록 보호자에게 확인."""
    obj = f"{child_name}{_josa(child_name, ('이를', '를'))}"
    return (f"{child_name} 보호자님, {asker}{_josa(asker)} {child_name} 하원도 맡겠다고 연락 주셨어요. "
            f"보호자님께 직접 확인하기 전까지는 {obj} 보내지 않을게요. 그렇게 해도 되는지 답장 부탁드려요.")


def pickup_reask_text(child_name: str, who: str) -> str:
    """조건이 붙었거나 되물은 답 → 네/아니요로 다시 확인."""
    obj = f"{child_name}{_josa(child_name, ('이를', '를'))}"
    return (f"{child_name} 보호자님, 답장 감사해요. 아이 안전이 걸린 일이라 한 번만 더 확인할게요. {obj} 데리러 온다는 분은 {who}이에요. "
            f"이분께 {obj} 보내도 되면 '네', 아니면 '아니요'로 답해 주세요. 확인 전까지는 보내지 않을게요.")


def safe_text(kind: str, child: str, date: str | None, row: dict | None) -> str:
    """모델 문장과 모델이 준 facts를 모두 믿을 수 없을 때: 장부 줄만으로 만든 최소 문장."""
    what = (row or {}).get("content") or ""
    d = (date or "")[5:].replace("-", "/")
    return {
        "조리실_취소": f"[조리실] {child} {d} 대체식 취소 부탁드립니다. ({what})",
        "조리실_재준비": f"[조리실] {child} {d} 대체식을 다시 준비해 주실 수 있는지 확인 부탁드립니다. ({what})",
        "원재료_확인": f"{d} {what} 원재료와 알레르기 유발 식품 정보를 알려 주실 수 있을까요?",
    }.get(kind, f"{child} {d} {what}".strip())


class Writer(Protocol):
    def __call__(self, *, kind: str, recipient: str, facts: str) -> str: ...


def refusal_key(recipient: str, kind: str, child_id: str | None, date: str | None, ledger_id: int | None) -> str:
    """'같은 건' = 같은 받는 사람 + 같은 종류 + 같은 아이·날짜 + 같은 장부 줄."""
    return f"{recipient}|{kind}|{child_id}|{date}|{ledger_id}"


def med_report(store: Store, row: dict, given_at: str, note: str = "없음") -> tuple[str, str] | None:
    """(받는 사람, 보고서 본문). 의뢰서 원문에서 그대로 옮긴다. 용량·투약 여부를 판단하지 않는다.
    서명된 의뢰서가 없거나 빈칸이 있으면 None: '약: -' 같은 빈 공식 서류를 만들지 않는다."""
    from .guards import complete_med_form, med_form_time
    hit = complete_med_form(store, row)
    if hit is None:
        return None
    ev, form = hit
    child = store.child(row["child_id"])
    contact = store.contact(ev["contact_id"]) if ev.get("contact_id") else _requesting_guardian(store, row)
    recipient = contact["name"] if contact else f"{child['name']} 보호자"
    content = MED_REPORT_TEMPLATE.format(
        date=row["date"], child=child["name"], medicine=form["medicine"], dose=form["dose"],
        time=med_form_time(row, ev), given_at=given_at[11:16] if "T" in given_at else given_at,
        storage=form["storage"], note=note or "없음")
    return recipient, content


def _requesting_guardian(store: Store, row: dict) -> dict | None:
    """종이 의뢰서를 확인한 투약: 그 약을 부탁한 이 아이의 보호자, 없으면 등록 보호자(엄마 → 아빠 → 그 밖)."""
    from . import rules
    ids = {g["contact_id"] for g in store.guardians(row["child_id"])}
    for h in store.ledger_history(row["id"]):
        e = store.read_message(h["event_id"]) if h["event_id"] else None
        if e and e.get("contact_id") in ids:
            return store.contact(e["contact_id"])
    return rules.primary_guardian(store, row["child_id"])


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
            made = med_report(self.store, row, given_at or at or "", facts or "없음")
            if made is None:
                return {"result": "error", "error": "서명된 투약의뢰서의 약·용량·시각·보관이 없어서 투약보고서를 만들지 않았어요"}
            recipient, content = made

        key = refusal_key(recipient, kind, child_id, date, ledger_id)
        r = self.refused(kind=kind, ledger_id=ledger_id, key=key)
        if r:
            return {"result": "skipped_refused_before", "refused_draft_id": r["id"], "reason": refusal_reason(r)}
        for d in self.store.drafts(status="초안", refusal_key=key):
            return {"result": "already_drafted", "draft": d}

        name = self.store.child(child_id)["name"] if child_id and child_id != "_class" else "반 전체"
        fixed_by = None
        if kind == "인수인계":
            content = teacher_text(facts, self.store)   # margin.handover가 장부로 만든 고정 양식
        elif kind == "의뢰서_요청":
            content = med_request_text(self.store, row, name)
        elif kind == "하원_확인":
            content = facts   # pipeline이 pickup_check_text로 만든 고정 문장
        elif kind != "투약보고서":
            content, fixed_by = self._compose(kind, recipient, facts, name, date, row)
        if kind not in ("투약보고서", "인수인계") and draft_problems(content):
            return {"result": "error", "error": f"초안 문장 검사 실패: {draft_problems(content)}"}
        d = self.store.create_draft(recipient=recipient, kind=kind, content=content, created_at=at,
                                    event_id=event_id, child_id=child_id, date=date, ledger_id=ledger_id,
                                    apply_status=apply_status, refusal_key=key)
        out = {"result": "drafted", "draft": d}
        if fixed_by:
            out["text_fixed"] = fixed_by
        return out

    def _compose(self, kind: str, recipient: str, facts: str, name: str, date: str | None,
                 row: dict | None) -> tuple[str, dict | None]:
        """모델 문장 → 검사 → 걸리면 고정 문형(facts) → 그것도 걸리면 장부 줄만으로 만든 문장.
        모델의 혼잣말·영어 메모·반복 문장이 선생님 승인 대기에 올라가지 않게 한다 (live에서 조리실로 나간 적 있음)."""
        tried = []
        if self.writer is not None:
            text = teacher_text(self.writer(kind=kind, recipient=recipient, facts=facts), self.store)
            probs = draft_problems(text)
            if not probs:
                return text, None
            tried.append({"source": "writer", "problems": probs, "text": text[:300]})
        text = teacher_text(FALLBACK_TEMPLATES[kind].format(child=name, date=date or "", facts=facts), self.store)
        probs = draft_problems(text)
        if not probs:
            return text, ({"used": "template", "rejected": tried} if tried else None)
        tried.append({"source": "template(facts)", "problems": probs, "text": text[:300]})
        return teacher_text(safe_text(kind, name, date, row), self.store), {"used": "ledger_only", "rejected": tried}


MED_NOTE = "특이사항: "


def teacher_edit_problems(d: dict, edited: str) -> list[str]:
    """선생님이 승인하면서 고친 문장 검사. 빈 목록이면 그대로 보낸다.
    - 투약보고서는 공식 서류라 의뢰서에서 옮긴 칸(약·용량·시각·보관)은 그대로 두고 특이사항만 고칠 수 있다.
    - 다른 초안도 보내기 전 문장 검사(영어 메모, 내부 번호, 같은 문장 반복 등)는 똑같이 통과해야 한다."""
    edited = (edited or "").strip()
    if not edited:
        return ["빈 문장"]
    if d["kind"] == "투약보고서":
        head = d["content"].split(MED_NOTE, 1)[0]
        if MED_NOTE not in edited or edited.split(MED_NOTE, 1)[0] != head:
            return ["투약보고서는 약·용량·시각·보관 칸을 바꿀 수 없어요 (특이사항만 고칠 수 있어요)"]
        if not edited.split(MED_NOTE, 1)[1].strip():
            return ["특이사항이 비어 있어요 (없으면 '없음')"]
        return []
    if d["kind"] == "인수인계":
        return [] if len(edited) <= 1200 else ["너무 길어요"]
    return draft_problems(edited)


class Outbox:
    """승인된 초안만 보낸다. 보낸 스냅샷을 남기고, 같은 내용은 다시 보내지 않는다."""

    def __init__(self, store: Store, deliver: Callable[[dict], None] | None = None):
        self.store = store
        self.deliver = deliver or (lambda d: None)   # 실제 채널 연동 자리 (리플레이에서는 기록만)

    def approve(self, draft_id: int, at: str, content: str | None = None) -> dict:
        """승인. content가 있으면 선생님이 고친 문장으로 바꿔서 승인한다 (원문은 edited_from에 남긴다).
        고친 문장이 검사에 걸리면 BadDraftText, 초안은 그대로 승인 대기."""
        d = self.store.draft(draft_id)
        if content is not None and content.strip() != d["content"].strip():
            probs = teacher_edit_problems(d, content)
            if probs:
                raise BadDraftText("고친 문장을 보낼 수 없어요: " + ", ".join(probs))
            self.store.set_draft(draft_id, content=content.strip(), edited_from=d["content"])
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
        if d["kind"] not in ("투약보고서", "인수인계") and draft_problems(d["content"]):   # 마지막 관문
            raise BadDraftText(f"보내면 안 되는 문장이라 보내지 않음: {', '.join(draft_problems(d['content']))}")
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
                                           d["apply_status"], key=row["key"], deadline=row["deadline"], at=at,
                                           source="approved")   # 선생님이 승인한 전송의 결과
            applied = {"result": res["result"], "status": res["after"]["status"]}
        return {"result": "sent", "draft": self.store.draft(draft_id), "ledger": applied}
