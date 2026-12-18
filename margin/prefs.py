"""선생님 개인 설정: 알림을 언제, 어떻게 받을지 (LLM 없음).

설정은 알림의 '때'만 바꾼다. 무엇이 장부에 들어가고, 무엇을 보류하고, 무엇을 보내기 전에 승인받는지는 바꾸지 않는다.

  med_pickup   투약·하원·출석이 바뀌면          now(바로) | hourly(1시간마다 모아서)
  low          대체식·공지처럼 급하지 않은 일     now(바로) | lunch(12:30) | pickup(하원 전 15:30) | log(알림 없이 기록만)
  class_time   수업 시간 {"start","end"}         그 시간에는 아이 안전 일만 바로, 나머지는 수업이 끝나면 모아서

바뀌지 않는 것 (설정과 무관, 코드 가드 그대로)
  - 아이 안전 알림(모르는 사람 하원, 보호자 말 엇갈림, 시각 초과, 하원 확인·거절, 원재료 모르는 음식)은 언제나 바로
  - 시각이 정해진 일은 그 시각 30분 전을 넘겨 미루지 않는다. 그날 일은 다음 날로 미루지 않는다
  - 서명 없는 약은 보류, 모르는 사람은 보호자 확인, 보내는 것은 선생님 승인 (설정이 건드리지 않음)
  - 승인 요청 카드, 아침 요약, 교사회의 인수인계는 원래대로

미룬 알림은 결정 기록(details.route)에 남고, 그 시각이 지난 첫 이벤트에서 '모아 보기' 알림 하나로 나온다.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from .store import Store

KEY = "teacher_prefs"
DEFAULTS = {"med_pickup": "now", "low": "now", "class_time": None, "onboarded": False}

MED_PICKUP = {"now": "바로", "hourly": "1시간마다 모아서"}
LOW = {"now": "바로", "lunch": "점심 12:30에 모아서", "pickup": "하원 전 15:30에 모아서", "log": "알림 없이 기록만"}
LOW_SLOT = {"lunch": "12:30", "pickup": "15:30"}
CAP_MIN = 30   # 시각이 정해진 일은 이 시각 전을 넘겨 미루지 않는다

# 설정과 무관하게 언제나 바로 (아이 안전)
SAFETY_CODES = frozenset({
    "unknown_sender_mentions_child", "guardian_conflict", "teacher_edit_conflict", "overdue",
    "pickup_confirmed_by_guardian", "pickup_denied_by_guardian", "pickup_reply_unclear",
    "pickup_other_guardian_held", "pickup_other_guardian_ignored", "pickup_refused",
    "allergy_unverified_held", "cascade_fallback", "undo_after_sent",
})
# 이 길로 보내지 않는 알림 (자기 시각이 따로 있거나, 결정 카드로 보이는 것)
UNROUTED_CODES = frozenset({"baseline_due_today", "handover_memo_drafted", "handover_return", "digest",
                            "awaiting_approval"})
MED_PICKUP_ITEMS = frozenset({"투약", "하원", "출석"})
FOLLOWERS = frozenset({"cascade_change", "reconfirm_required"})   # 같은 메시지의 앞 알림을 따라간다


# ---------------------------------------------------------------------- 읽기 / 쓰기
def normalize(p: dict | None) -> dict:
    out = dict(DEFAULTS)
    for k, v in (p or {}).items():
        if k in DEFAULTS:
            out[k] = v
    if out["med_pickup"] not in MED_PICKUP:
        raise ValueError(f"알 수 없는 투약·하원 설정: {out['med_pickup']}")
    if out["low"] not in LOW:
        raise ValueError(f"알 수 없는 급하지 않은 일 설정: {out['low']}")
    ct = out["class_time"]
    if ct:
        s, e = str(ct.get("start", "")), str(ct.get("end", ""))
        if not (_hm(s) and _hm(e)) or s >= e:
            raise ValueError("수업 시간은 시작이 끝보다 앞이어야 해요 (예: 10:00~12:00)")
        out["class_time"] = {"start": s, "end": e}
    else:
        out["class_time"] = None
    out["onboarded"] = bool(out["onboarded"])
    return out


def _hm(s: str) -> bool:
    return len(s) == 5 and s[2] == ":" and s[:2].isdigit() and s[3:].isdigit() and int(s[:2]) < 24 and int(s[3:]) < 60


def load(store: Store) -> dict:
    return normalize(store.setting(KEY))


def save(store: Store, p: dict) -> dict:
    p = normalize(p)
    store.conn.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (KEY, json.dumps(p, ensure_ascii=False)))
    store.conn.commit()
    return p


def routing_on(p: dict) -> bool:
    return p["med_pickup"] != "now" or p["low"] != "now" or bool(p["class_time"])


def describe(p: dict) -> list[str]:
    """선생님이 읽는 설정 요약 (기록·화면 공용)."""
    ct = p.get("class_time")
    return [f"투약·하원·출석 변경: {MED_PICKUP[p['med_pickup']]}",
            f"대체식·공지 같은 급하지 않은 일: {LOW[p['low']]}",
            f"수업 시간: {ct['start']}~{ct['end']} 급한 일만 바로" if ct else "수업 시간: 따로 정하지 않음"]


def changes(before: dict, after: dict) -> list[str]:
    a, b = describe(before), describe(after)
    return [f"{x.split(': ')[0]}: {x.split(': ', 1)[1]} → {y.split(': ', 1)[1]}" for x, y in zip(a, b) if x != y]


# ---------------------------------------------------------------------- 시각
def _iso(date: str, hm: str) -> str:
    return f"{date}T{hm}:00+09:00"


def _dt(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def _next_day(date: str) -> str:
    return (datetime.fromisoformat(date) + timedelta(days=1)).date().isoformat()


def next_hour(ts: str) -> str:
    d = _dt(ts).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return d.isoformat()


def next_slot(ts: str, hm: str) -> str:
    today = _iso(ts[:10], hm)
    return today if ts < today else _iso(_next_day(ts[:10]), hm)


def in_class(p: dict, ts: str) -> bool:
    ct = p.get("class_time")
    return bool(ct) and _iso(ts[:10], ct["start"]) <= ts < _iso(ts[:10], ct["end"])


def class_span(p: dict) -> str:
    ct = p.get("class_time") or {}
    return f"{ct.get('start')}~{ct.get('end')}"


# ---------------------------------------------------------------------- 알림 하나의 길
def category(o) -> str:
    """safety (언제나 바로) | med_pickup | low | skip (이 길로 보내지 않음)."""
    if o.reason_code in UNROUTED_CODES:
        return "skip"
    if o.reason_code in SAFETY_CODES:
        return "safety"
    if o.item in MED_PICKUP_ITEMS:
        return "med_pickup"
    return "low"


def route(store: Store, o, p: dict, ts: str) -> dict | None:
    """알림 하나 → {"mode": now|digest|log, "deliver_at", "why"}. None = 원래대로 (바로, 설명 없음)."""
    cat = category(o)
    if cat == "skip":
        return None
    if cat == "safety":
        if in_class(p, ts):
            return {"mode": "now", "category": cat,
                    "why": f"수업 시간({class_span(p)})이지만 아이 안전 일이라 바로 알려요"}
        return None
    deliver, why = None, None
    if cat == "med_pickup" and p["med_pickup"] == "hourly":
        deliver = next_hour(ts)
        why = f"투약·하원 변경은 1시간마다 모아서 ({deliver[11:16]})"
    elif cat == "low" and p["low"] == "log":
        return {"mode": "log", "category": cat, "why": "급하지 않은 일은 알림 없이 기록만 (선생님 설정)"}
    elif cat == "low" and p["low"] in LOW_SLOT:
        deliver = next_slot(ts, LOW_SLOT[p["low"]])
        why = f"급하지 않은 일은 {deliver[11:16]}에 모아서"
    if in_class(p, ts):
        end = _iso(ts[:10], p["class_time"]["end"])
        if deliver is None or deliver < end:
            deliver, why = end, f"수업 시간({class_span(p)})이라 {end[11:16]}에 모아서"
    if deliver is None:
        return None
    # 시각이 정해진 일은 기다리지 않는다 (설정이 안전보다 앞서지 않게)
    row = store.ledger_row(o.ledger_id) if o.ledger_id else None
    due = row and row.get("deadline")
    if due and deliver > (_dt(due) - timedelta(minutes=CAP_MIN)).isoformat():
        return {"mode": "now", "category": cat, "why": f"{due[11:16]}에 할 일이라 미루지 않고 바로 알려요"}
    if o.date and deliver[:10] > o.date:
        return {"mode": "now", "category": cat, "why": "그날 일이라 다음 날로 미루지 않고 바로 알려요"}
    return {"mode": "digest", "category": cat, "deliver_at": deliver, "why": why}


def apply(store: Store, outs: list, ts: str, alert: str = "alert") -> None:
    """한 이벤트의 알림들에 길을 정해 details.route에 적는다. 이유 문장(reason)은 바꾸지 않는다."""
    p = load(store)
    if not routing_on(p):
        return
    routes: dict[int, dict | None] = {}
    parent = None
    for i, o in enumerate(outs):
        if o.action != alert or (o.details or {}).get("handover"):
            continue
        if o.reason_code in FOLLOWERS and parent is not None:
            routes[i] = routes.get(parent)   # 연쇄는 앞 알림과 같은 때 (폰에서도 한 카드)
            continue
        routes[i] = route(store, o, p, ts)
        if o.reason_code not in UNROUTED_CODES and o.reason_code != "overdue":
            parent = i if parent is None else parent
    # 안전 때문에 바로 가는 알림과 같은 장부 줄이면 같이 바로
    now_rows = {outs[i].ledger_id for i, r in routes.items()
                if outs[i].ledger_id and category(outs[i]) == "safety"}
    for i, r in routes.items():
        if r and r["mode"] != "now" and outs[i].ledger_id in now_rows:
            r = {"mode": "now", "category": r["category"], "why": "같은 일의 급한 알림과 함께 바로 알려요"}
        if r:
            outs[i].details = {**(outs[i].details or {}), "route": r}


# ---------------------------------------------------------------------- 모아 보기
def _routed(store: Store) -> list[dict]:
    rows = store.conn.execute(
        "SELECT * FROM decisions WHERE details_json LIKE '%\"route\"%' ORDER BY id").fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["details"] = json.loads(d.pop("details_json")) if d["details_json"] else {}
        out.append(d)
    return out


def pending(store: Store) -> list[dict]:
    """아직 모아 보기로 나가지 않은, 미룬 알림."""
    done = {i for r in store.decisions(reason_code="digest") for i in ((r["details"] or {}).get("decision_ids") or [])}
    return [r for r in _routed(store) if (r["details"].get("route") or {}).get("mode") == "digest" and r["id"] not in done]


def next_due(store: Store) -> str | None:
    p = pending(store)
    return min((r["details"]["route"]["deliver_at"] for r in p), default=None)


def due(store: Store, ts: str) -> list[dict]:
    return [r for r in pending(store) if r["details"]["route"]["deliver_at"] <= ts]


def logged_only(store: Store, date: str) -> list[dict]:
    return [r for r in _routed(store) if (r["details"].get("route") or {}).get("mode") == "log" and r["ts"][:10] == date]


def item_line(store: Store, d: dict) -> str:
    """모아 보기 한 줄: '09:10 은우 투약 · 기침시럽 3ml 12:30 (냉장)'."""
    det = d["details"] or {}
    who = ""
    if d.get("child_id"):
        ch = store.child(d["child_id"]) if d["child_id"] != "_class" else None
        who = ch["name"] if ch else "반 전체"
    head = f"{who} {d.get('item') or ''}".strip()
    body = det.get("content") or d["reason"].split(": ", 1)[-1]
    if det.get("before") and det.get("before") != det.get("content") and det.get("content"):
        body = f"{det['before']} → {det['content']}"
    return f"{d['ts'][11:16]} {head} · {body}" if head else f"{d['ts'][11:16]} {body}"


# ---------------------------------------------------------------------- 반 기본값 바뀐 것
def baseline_changes(before: dict, after: dict) -> list[str]:
    out = []
    if before["pickup_time"] != after["pickup_time"]:
        out.append(f"하원 시각 {before['pickup_time']} → {after['pickup_time']}")
    bg = {g["relation"]: g["can_pickup"] for g in before["guardians"]}
    ag = {g["relation"]: g["can_pickup"] for g in after["guardians"]}
    for rel in ag.keys() - bg.keys():
        out.append(f"보호자 추가: {rel}" + ("" if ag[rel] else " (하원 불가)"))
    for rel in bg.keys() - ag.keys():
        out.append(f"보호자 뺌: {rel}")
    for rel in ag.keys() & bg.keys():
        if ag[rel] != bg[rel]:
            out.append(f"{rel} 하원 {'가능' if ag[rel] else '불가'}")
    ba = {a["allergen"]: a["note"] for a in before["allergies"]}
    aa = {a["allergen"]: a["note"] for a in after["allergies"]}
    for k in aa.keys() - ba.keys():
        out.append(f"알레르기 추가: {k}" + (f"({aa[k]})" if aa[k] else ""))
    for k in ba.keys() - aa.keys():
        out.append(f"알레르기 뺌: {k}")
    for k in aa.keys() & ba.keys():
        if aa[k] != ba[k]:
            out.append(f"알레르기 메모: {k} {aa[k] or '(없음)'}")
    fmt = lambda m: " ".join(x for x in (m["medicine"], m["dose"], m["time"]) if x) + (f" ({m['note']})" if m["note"] else "")  # noqa: E731
    bm, am = {fmt(m) for m in before["regular_meds"]}, {fmt(m) for m in after["regular_meds"]}
    out += [f"정기 투약 추가: {m}" for m in sorted(am - bm)] + [f"정기 투약 뺌: {m}" for m in sorted(bm - am)]
    return out
