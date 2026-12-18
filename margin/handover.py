"""교사회의 인수인계 (LLM 없음, 장부에서 코드로 만든다).

원장님 공지 "내일 14:00~15:00 교사회의, 옆 반 박선생님이 봐 주실 거예요"는 장부에 반 전체 일반업무 한 줄로 남는다.
그 줄 하나로 다음이 알아서 바뀐다.

  13:45 (회의 15분 전)  인수인계 메모 초안: 회의 시간에 걸린 투약·하원, 알레르기 아이, 결석, 확인 중인 일
                        → 선생님 승인 대기 (승인해야 박선생님께 보낸다)
  14:00~15:00           급한 알림(모르는 사람이 데리러 옴, 투약·하원 시각)은 박선생님 담당으로 표시
                        급하지 않은 알림은 15:00 복귀 요약에 모은다
  15:00                 복귀 요약: 회의 동안 박선생님께 간 일, 처리된 일, 모아 둔 일, 아직 남은 일
                        (아직 남은 일은 인수인계 메모와 같은 함수로 만든다)

투약보고서처럼 고정 양식이다. 선생님에게 보이는 문장에는 내부 id를 쓰지 않는다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from .store import CLASS_CHILD, TERMINAL, Store

MEMO_KIND = "인수인계"
LEAD_MIN = 15   # 회의 몇 분 전에 메모 초안을 만드나
_RANGE = re.compile(r"(\d{1,2}):(\d{2})\s*[~∼\-–]\s*(\d{1,2}):(\d{2})")

# 회의 중에도 바로 알려야 하는 일 (아이 안전, 시각이 정해진 일)
URGENT_CODES = frozenset({"unknown_sender_mentions_child", "guardian_conflict", "overdue",
                          "pickup_unregistered_notified"})
URGENT_ITEMS = frozenset({"투약", "하원", "출석"})


@dataclass
class Meeting:
    date: str
    start: str          # ISO (+09:00)
    end: str
    covering: str       # 연락처 이름 (예: "옆 반 박선생님")
    short: str          # 화면에 쓰는 이름 (예: "박선생님")
    ledger_id: int

    @property
    def span(self) -> str:
        return f"{self.start[11:16]}~{self.end[11:16]}"

    def active(self, ts: str) -> bool:
        return self.date == ts[:10] and self.start <= ts < self.end


def _iso(date: str, h: str, m: str) -> str:
    return f"{date}T{int(h):02d}:{m}:00+09:00"


def _covering(store: Store, text: str) -> tuple[str, str]:
    """공지에 나온 선생님을 연락처에서 찾는다 ("박선생님" → "옆 반 박선생님")."""
    rows = store.conn.execute("SELECT name, role FROM contacts WHERE role LIKE '%교사%'").fetchall()
    for r in rows:
        short = r["name"].split()[-1]
        if short in text:
            return r["name"], short
    m = re.search(r"([가-힣]선생님)", text)
    return (m.group(1), m.group(1)) if m else ("대신 봐 주시는 선생님", "대신 봐 주시는 선생님")


def meetings(store: Store, date: str) -> list[Meeting]:
    """그날 반 전체 일반업무 중 '회의'이고 시각 범위가 있는 줄."""
    out = []
    for r in store.read_ledger(child=CLASS_CHILD, date=date, item="일반업무"):
        text = f"{r['content']} {r.get('evidence_quote') or ''}"
        m = _RANGE.search(r["content"]) or _RANGE.search(r.get("evidence_quote") or "")
        if r["status"] in TERMINAL or not m or "회의" not in f"{r['key']} {text}":
            continue
        covering, short = _covering(store, text)
        out.append(Meeting(date, _iso(date, m.group(1), m.group(2)), _iso(date, m.group(3), m.group(4)),
                           covering, short, r["id"]))
    return out


def unfinished(store: Store, row: dict, now: str) -> Meeting | None:
    """이 장부 줄이 아직 끝나지 않은 교사회의면 그 회의."""
    return next((m for m in meetings(store, row["date"]) if m.ledger_id == row["id"] and now < m.end), None)


def meeting_at(store: Store, ts: str) -> Meeting | None:
    return next((m for m in meetings(store, ts[:10]) if m.active(ts)), None)


# ---------------------------------------------------------------------- 메모 만들기 (인수인계 · 복귀 요약 공용)
def _name(store: Store, child_id: str) -> str:
    ch = store.child(child_id)
    return ch["name"] if ch else child_id


def _absent(store: Store, date: str) -> set[str]:
    return {r["child_id"] for r in store.read_ledger(date=date, item="출석")
            if r["key"] == "default" and "결석" in r["content"] and r["status"] != "취소됨"}


def sections(store: Store, date: str, start: str, end: str, *, with_class_info: bool = True) -> list[tuple[str, list[str]]]:
    """[start, end) 시간에 걸린 일과, 그 시간에 아이를 보는 사람이 알아야 할 것. 빈 칸은 '없음'."""
    rows = [r for r in store.read_ledger(date=date) if r["child_id"] != CLASS_CHILD]
    absent = _absent(store, date)
    timed = lambda r: r["deadline"] and start <= r["deadline"] < end and r["status"] not in TERMINAL   # noqa: E731

    meds = sorted((r for r in rows if r["item"] == "투약" and timed(r) and r["status"] != "보류"),
                  key=lambda r: r["deadline"])
    pickups = sorted((r for r in rows if r["item"] == "하원" and timed(r) and r["status"] != "보류"),
                     key=lambda r: r["deadline"])
    out = [
        ("투약", [f"{r['deadline'][11:16]} {_name(store, r['child_id'])} "
                  + r["content"].replace(f" {r['deadline'][11:16]}", "") for r in meds]),
        ("하원", [f"{r['deadline'][11:16]} {_name(store, r['child_id'])} {r['content']}" for r in pickups]),
    ]
    if with_class_info:
        allergy = []
        for ch in store.children():
            if ch["id"] in absent:
                continue
            al = store.allergies(ch["id"])
            if al:
                allergy.append(f"{ch['name']} " + ", ".join(a["allergen"] + (f"({a['note']})" if a["note"] else "")
                                                            for a in al))
        allergy += [f"{_name(store, r['child_id'])} 대체식: {r['content']}" for r in rows
                    if r["item"] == "대체식" and r["status"] not in TERMINAL and r["child_id"] not in absent]
        out.append(("알레르기·대체식", allergy))
        out.append(("결석", [_name(store, c) for c in sorted(absent)]))
    held = [f"{_name(store, r['child_id'])} {r['item']}: {r['content']}" for r in rows
            if r["status"] == "보류"]
    late = [f"{_name(store, r['child_id'])} {r['content']}" for r in rows
            if r["item"] == "출석" and r["status"] not in TERMINAL and "결석" not in r["content"]
            and r["content"] != "출석"]
    out.append(("확인 중이거나 오늘 바뀐 일", held + late))
    return out


def render(sections_: list[tuple[str, list[str]]]) -> str:
    return "\n".join(f"· {title}: " + (" / ".join(lines) if lines else "없음") for title, lines in sections_)


def memo(store: Store, m: Meeting) -> str:
    body = render(sections(store, m.date, m.start, m.end))
    return (f"[인수인계] {m.date[5:7]}/{m.date[8:10]} {m.span} 교사회의 동안 아이들을 부탁드려요.\n{body}\n"
            f"회의 중 급한 일은 {m.short}께 바로 알려 드릴게요.")


def memo_counts(store: Store, m: Meeting) -> str:
    secs = dict(sections(store, m.date, m.start, m.end))
    parts = [f"{k} {len(v)}건" for k, v in secs.items() if v and k in ("투약", "하원")]
    if secs.get("알레르기·대체식"):
        parts.append(f"알레르기·대체식 {len(secs['알레르기·대체식'])}명")
    if secs.get("확인 중이거나 오늘 바뀐 일"):
        parts.append(f"확인 중 {len(secs['확인 중이거나 오늘 바뀐 일'])}건")
    return ", ".join(parts) or "회의 시간에 걸린 일 없음"


def end_of_day(date: str) -> str:
    return f"{date}T23:59:59+09:00"


def minus(ts: str, minutes: int) -> str:
    return (datetime.fromisoformat(ts) - timedelta(minutes=minutes)).isoformat()


def is_urgent(o) -> bool:
    return (o.reason_code in URGENT_CODES or (o.item in URGENT_ITEMS and o.reason_code != "awaiting_approval")
            or (o.reason_code == "awaiting_approval" and (o.details or {}).get("kind") == "하원_확인"))   # 문 앞에 누가 기다림


def return_summary(store: Store, m: Meeting) -> tuple[str, list[tuple[str, list[str]]]]:
    """회의 동안 있었던 일 + 아직 남은 일 (남은 일은 인수인계 메모와 같은 함수)."""
    during = [d for d in store.decisions(since=m.start) if d["ts"] < m.end]
    sent_to, deferred, done = [], [], []
    for d in during:
        h = (d["details"] or {}).get("handover") or {}
        text = (h.get("original") or d["reason"]).split(" — ")[0]   # 초안 본문은 승인 대기 칸에 있으니 줄인다
        if h.get("urgent"):
            sent_to.append(f"{d['ts'][11:16]} {text}")
        elif h.get("deferred"):
            deferred.append(f"{d['ts'][11:16]} {text}")
        elif d["action"] == "record" and d["reason_code"] == "teacher_marked_done":
            done.append(f"{d['ts'][11:16]} {text}")
    silent = sum(d["action"] == "silence" and (store.read_message(d["event_id"]) or {}).get("type") == "message"
                 for d in during)
    secs = [(f"{m.short}께 바로 알린 일", sent_to), ("회의 중 처리된 일", done), ("모아 둔 일", deferred)]
    rest = sections(store, m.date, m.start, end_of_day(m.date), with_class_info=False)   # 회의 중 못 끝낸 일 포함
    secs += [(f"남은 {k}" if k in ("투약", "하원") else k, v) for k, v in rest]
    head = f"교사회의 끝 · {m.span} 동안 일어난 일" + (f" (조용히 넘긴 메시지 {silent}건)" if silent else "")
    return head, secs
