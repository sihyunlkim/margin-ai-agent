"""SQLite 장부 저장소.

핵심 테이블 3개
  1. ledger          아이별·날짜별 장부 한 줄 (아이 / 날짜 / 항목 / 내용 / 상태 / 기한 / 근거)
  2. sent_snapshots  누구에게, 어느 날짜분, 무슨 내용을, 언제 보냈는지 (변경분 비교용)
  3. 기준 정보       children, guardians, contacts(+contact_identifiers), allergies, regular_meds, settings
                     (반 기본값: 선생님이 온보딩에서 확인하고 고친다. 고친 내용은 decisions에 기록)

보조 테이블
  events          들어온 원문 이벤트 (read_message)
  ledger_history  장부 변경 이력 (search_decisions)
  decisions       행동/침묵/보류 기록. 모든 침묵에는 이유가 남는다.
  state           연결 시각 등 실행 상태
  interpretations 메시지 해석 결과 (LLM 또는 녹화본). 코드 가드가 확실도를 여기서 읽는다
  drafts          보낼 문장 초안과 선생님 결정(승인/거절). 승인 없이는 전송 불가
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

ITEMS = ("출석", "투약", "대체식", "하원", "일반업무")
STATUSES = ("초안", "예정", "전송됨", "확인됨", "완료", "취소됨", "보류", "거절됨")
TERMINAL = frozenset({"완료", "취소됨", "거절됨"})
SENT_LIKE = frozenset({"전송됨", "확인됨"})
CLASS_CHILD = "_class"  # 반 전체에 해당하는 줄 (원장님 공지 등)

SCHEMA = """
CREATE TABLE IF NOT EXISTS children (
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, birth_month TEXT, pickup_time TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, child_id TEXT
);
CREATE TABLE IF NOT EXISTS contact_identifiers (
    identifier TEXT PRIMARY KEY, contact_id TEXT NOT NULL REFERENCES contacts(id), channel TEXT
);
CREATE TABLE IF NOT EXISTS guardians (
    child_id TEXT NOT NULL, relation TEXT NOT NULL, contact_id TEXT, can_pickup INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (child_id, relation)
);
CREATE TABLE IF NOT EXISTS allergies (
    child_id TEXT NOT NULL, allergen TEXT NOT NULL, note TEXT, PRIMARY KEY (child_id, allergen)
);
CREATE TABLE IF NOT EXISTS regular_meds (
    child_id TEXT NOT NULL, medicine TEXT NOT NULL, dose TEXT, time TEXT, note TEXT, PRIMARY KEY (child_id, medicine)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    child_id TEXT NOT NULL, date TEXT NOT NULL, item TEXT NOT NULL, key TEXT NOT NULL DEFAULT 'default',
    content TEXT NOT NULL, status TEXT NOT NULL, deadline TEXT,
    evidence_event_id TEXT, evidence_quote TEXT,
    created_at TEXT, updated_at TEXT,
    source TEXT,                      -- 'teacher' = 선생님 수동 수정 (에이전트가 조용히 덮어쓰지 않는다)
    UNIQUE (child_id, date, item, key)
);
CREATE TABLE IF NOT EXISTS sent_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL, date TEXT NOT NULL, content_summary TEXT NOT NULL, content_hash TEXT NOT NULL,
    sent_at TEXT NOT NULL, event_id TEXT, ledger_id INTEGER, draft_id INTEGER
);
CREATE TABLE IF NOT EXISTS interpretations (
    event_id TEXT PRIMARY KEY, source TEXT NOT NULL, changes_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT, event_id TEXT, thread_id TEXT,
    recipient TEXT NOT NULL, child_id TEXT, date TEXT, kind TEXT NOT NULL, content TEXT NOT NULL,
    ledger_id INTEGER, apply_status TEXT, status TEXT NOT NULL DEFAULT '초안',
    decided_at TEXT, decision_reason TEXT, refusal_key TEXT, edited_from TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, ts TEXT NOT NULL, type TEXT NOT NULL, channel TEXT, sender TEXT,
    contact_id TEXT, text TEXT, fingerprint TEXT, raw_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT, ledger_id INTEGER NOT NULL, at TEXT, event_id TEXT,
    result TEXT NOT NULL, before_json TEXT, after_json TEXT
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT, ts TEXT NOT NULL,
    action TEXT NOT NULL, reason_code TEXT NOT NULL, reason TEXT NOT NULL,
    child_id TEXT, date TEXT, item TEXT, ledger_id INTEGER, details_json TEXT
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
"""

_PUNCT = re.compile(r"[\s\.,!?~·…\"'“”‘’()\[\]-]+")


def normalize_text(text: str) -> str:
    return _PUNCT.sub("", text or "").lower()


def fingerprint(contact_id: str | None, text: str) -> str:
    return hashlib.sha256(f"{contact_id}|{normalize_text(text)}".encode()).hexdigest()[:16]


class EvidenceError(ValueError):
    """근거 인용이 원문에 글자 그대로 없을 때."""


class Store:
    def __init__(self, path: str | Path = ":memory:"):
        # 에이전트 도구는 LangGraph 작업 스레드에서 불린다 (리플레이는 max_concurrency=1로 순서를 고정)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------------ 기준 정보
    def load_reference(self, path: str | Path) -> None:
        ref = json.loads(Path(path).read_text(encoding="utf-8"))
        c = self.conn
        for ch in ref["children"]:
            c.execute("INSERT OR REPLACE INTO children VALUES (?,?,?,?)",
                      (ch["id"], ch["name"], ch.get("birth_month"), ch.get("pickup_time", ref["defaults"]["pickup_time"])))
            for al in ch.get("allergies", []):
                c.execute("INSERT OR REPLACE INTO allergies VALUES (?,?,?)", (ch["id"], al["allergen"], al.get("note")))
            for m in ch.get("regular_meds", []):
                c.execute("INSERT OR REPLACE INTO regular_meds VALUES (?,?,?,?,?)",
                          (ch["id"], m["medicine"], m.get("dose"), m.get("time"), m.get("note")))
            for g in ch.get("guardians", []):
                c.execute("INSERT OR REPLACE INTO guardians VALUES (?,?,?,?)",
                          (ch["id"], g["relation"], g.get("contact_id"), int(g.get("can_pickup", True))))
        for ct in ref["contacts"]:
            c.execute("INSERT OR REPLACE INTO contacts VALUES (?,?,?,?)",
                      (ct["id"], ct["name"], ct["role"], ct.get("child_id")))
            for ident in ct["identifiers"]:
                c.execute("INSERT OR REPLACE INTO contact_identifiers VALUES (?,?,?)",
                          (ident["id"], ct["id"], ident.get("channel")))
        for k, v in ref["settings"].items():
            c.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (k, json.dumps(v, ensure_ascii=False)))
        c.commit()

    def setting(self, key: str, default: Any = None) -> Any:
        row = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def children(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM children ORDER BY id")]

    def child(self, ref: str) -> dict | None:
        """아이 id 또는 이름으로 찾는다."""
        row = self.conn.execute("SELECT * FROM children WHERE id=? OR name=?", (ref, ref)).fetchone()
        return dict(row) if row else None

    def child_id(self, ref: str) -> str:
        if ref == CLASS_CHILD:
            return ref
        ch = self.child(ref)
        if ch is None:
            raise KeyError(f"우리 반 아이가 아님: {ref}")
        return ch["id"]

    def guardians(self, child_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM guardians WHERE child_id=?", (child_id,))]

    def allergies(self, child_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM allergies WHERE child_id=?", (child_id,))]

    def regular_meds(self, child_id: str) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM regular_meds WHERE child_id=? ORDER BY medicine",
                                                   (child_id,))]

    def baseline(self, child_id: str) -> dict:
        """반 기본값 한 아이분: 하원 시각, 등록 보호자, 알레르기, 정기 투약."""
        ch = self.child(child_id)
        return {"child_id": ch["id"], "name": ch["name"], "pickup_time": ch["pickup_time"],
                "guardians": [{"relation": g["relation"], "can_pickup": bool(g["can_pickup"]),
                               "contact_id": g["contact_id"]} for g in self.guardians(ch["id"])],
                "allergies": [{"allergen": a["allergen"], "note": a["note"] or ""} for a in self.allergies(ch["id"])],
                "regular_meds": [{k: m[k] or "" for k in ("medicine", "dose", "time", "note")}
                                 for m in self.regular_meds(ch["id"])]}

    def set_baseline(self, child_id: str, *, pickup_time: str | None = None, guardians: list[dict] | None = None,
                     allergies: list[dict] | None = None, regular_meds: list[dict] | None = None) -> dict:
        """선생님이 반 기본값을 고친다. 준 칸만 통째로 바꾼다. 연락처가 있던 보호자는 연락처를 그대로 잇는다."""
        cid = self.child_id(child_id)
        c = self.conn
        if pickup_time is not None:
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", pickup_time):
                raise ValueError(f"하원 시각은 16:00 처럼 적어 주세요: {pickup_time}")
            c.execute("UPDATE children SET pickup_time=? WHERE id=?", (pickup_time, cid))
        if guardians is not None:
            old = {g["relation"]: g["contact_id"] for g in self.guardians(cid)}
            c.execute("DELETE FROM guardians WHERE child_id=?", (cid,))
            for g in guardians:
                rel = (g.get("relation") or "").strip()
                if rel:
                    c.execute("INSERT OR REPLACE INTO guardians VALUES (?,?,?,?)",
                              (cid, rel, g.get("contact_id") or old.get(rel), int(bool(g.get("can_pickup", True)))))
        if allergies is not None:
            c.execute("DELETE FROM allergies WHERE child_id=?", (cid,))
            for a in allergies:
                if (a.get("allergen") or "").strip():
                    c.execute("INSERT OR REPLACE INTO allergies VALUES (?,?,?)",
                              (cid, a["allergen"].strip(), (a.get("note") or "").strip()))
        if regular_meds is not None:
            c.execute("DELETE FROM regular_meds WHERE child_id=?", (cid,))
            for m in regular_meds:
                if (m.get("medicine") or "").strip():
                    c.execute("INSERT OR REPLACE INTO regular_meds VALUES (?,?,?,?,?)",
                              (cid, m["medicine"].strip(), m.get("dose") or "", m.get("time") or "", m.get("note") or ""))
        c.commit()
        return self.baseline(cid)

    def find_contact(self, sender: str | None) -> dict | None:
        """발신 식별자(전화번호, 키즈노트 id) 또는 연락처 이름으로 관계자를 찾는다."""
        if not sender:
            return None
        row = self.conn.execute(
            "SELECT c.* FROM contact_identifiers i JOIN contacts c ON c.id=i.contact_id WHERE i.identifier=?",
            (sender,)).fetchone()
        if row is None:
            row = self.conn.execute("SELECT * FROM contacts WHERE id=? OR name=?", (sender, sender)).fetchone()
        return dict(row) if row else None

    def contact(self, contact_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM contacts WHERE id=?", (contact_id,)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ 상태
    def get_state(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))
        self.conn.commit()

    # ------------------------------------------------------------------ 이벤트
    def save_event(self, ev: dict, *, contact_id: str | None, text: str) -> str:
        fp = fingerprint(contact_id or ev.get("sender"), text) if text else None
        self.conn.execute(
            "INSERT OR REPLACE INTO events VALUES (?,?,?,?,?,?,?,?,?)",
            (ev["id"], ev["ts"], ev["type"], ev.get("channel"), ev.get("sender"), contact_id, text, fp,
             json.dumps(ev, ensure_ascii=False)))
        self.conn.commit()
        return fp

    def read_message(self, event_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM events WHERE id=?", (event_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["raw"] = json.loads(out.pop("raw_json"))
        return out

    def earlier_duplicate(self, event_id: str, fp: str, ts: str) -> dict | None:
        """같은 날, 같은 관계자가 같은 내용을 이미 보냈으면 그 이벤트를 돌려준다 (채널 무관)."""
        row = self.conn.execute(
            "SELECT * FROM events WHERE fingerprint=? AND id<>? AND substr(ts,1,10)=? AND ts<=? ORDER BY ts LIMIT 1",
            (fp, event_id, ts[:10], ts)).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------ 장부
    def _row(self, child_id: str, date: str, item: str, key: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM ledger WHERE child_id=? AND date=? AND item=? AND key=?",
                                (child_id, date, item, key)).fetchone()
        return dict(row) if row else None

    def ledger_row(self, ledger_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM ledger WHERE id=?", (int(ledger_id),)).fetchone()
        return dict(row) if row else None

    def read_ledger(self, child: str | None = None, date: str | None = None, item: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM ledger WHERE 1=1", []
        if child:
            q += " AND child_id=?"; args.append(self.child_id(child))
        if date:
            q += " AND date=?"; args.append(date)
        if item:
            q += " AND item=?"; args.append(item)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY date, child_id, item, key", args)]

    def update_ledger(self, child: str, date: str, item: str, content: str, status: str, *,
                      key: str = "default", deadline: str | None = None,
                      evidence_event_id: str | None = None, evidence_quote: str | None = None,
                      at: str | None = None, source: str | None = None) -> dict:
        """장부 한 줄을 만들거나 고친다.

        source: None = 메시지·에이전트, 'teacher' = 선생님 수동 수정, 'teacher_check'/'approved' = 선생님 체크·승인한 전송.
        선생님이 직접 고친 줄('teacher')과 이미 먹인 약(투약 완료)은 메시지·에이전트가 바꾸지 못한다 → teacher_conflict (줄은 그대로, 확인 요청).

        result:
          created            새 줄
          updated            바뀜
          no_change          내용·상태·기한이 그대로 (= 침묵할 이유)
          reconfirm_required 이미 전송/확인된 작업이 번복됨. 조용히 되살리지 않고 '보류'로 두고 재준비 확인을 요청
        """
        if item not in ITEMS:
            raise ValueError(f"알 수 없는 항목: {item}")
        if status not in STATUSES:
            raise ValueError(f"알 수 없는 상태: {status}")
        child_id = self.child_id(child)
        if evidence_event_id and evidence_quote:
            ev = self.read_message(evidence_event_id)
            if ev is None or evidence_quote not in (ev["text"] or ""):
                raise EvidenceError(f"근거 인용이 원문 {evidence_event_id}에 글자 그대로 없음: {evidence_quote!r}")

        before = self._row(child_id, date, item, key)
        given = item == "투약" and before is not None and before["status"] == "완료"
        if before is None:
            result = "created"
        elif source is None and given and status != "취소됨" and (before["content"], before["deadline"]) == (content, deadline):
            # 이미 먹인 약의 의뢰서가 다시 옴 → 할 일로 되살리지 않는다 (두 번 먹이지 않게)
            return {"result": "no_change", "ledger_id": before["id"], "before": before, "after": before}
        elif source is None and (given or before.get("source") == "teacher") and \
                (before["content"], before["status"], before["deadline"]) != (content, status, deadline):
            return {"result": "teacher_conflict", "ledger_id": before["id"], "before": before, "after": before,
                    "proposed": {"content": content, "status": status, "deadline": deadline}}
        elif source == "teacher":
            result = "teacher_edited" if (before["content"], before["status"], before["deadline"]) != \
                (content, status, deadline) else "no_change"
            if result == "no_change":
                return {"result": "no_change", "ledger_id": before["id"], "before": before, "after": before}
        elif (before["content"], before["status"], before["deadline"]) == (content, status, deadline):
            return {"result": "no_change", "ledger_id": before["id"], "before": before, "after": before}
        elif before["status"] in SENT_LIKE and (content != before["content"] or status == "취소됨"):
            result, status = "reconfirm_required", "보류"
        elif (before["status"] == "취소됨" and status not in ("취소됨", "보류")
              and self.sent_for_ledger(before["id"])):
            # 취소를 이미 상대(조리실 등)에게 보냈다 → 조용히 되살리지 않는다
            result, status = "reconfirm_required", "보류"
        else:
            result = "updated"

        if before is None:
            cur = self.conn.execute(
                "INSERT INTO ledger (child_id,date,item,key,content,status,deadline,evidence_event_id,evidence_quote,"
                "created_at,updated_at,source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (child_id, date, item, key, content, status, deadline, evidence_event_id, evidence_quote, at, at,
                 "teacher" if source == "teacher" else None))
            ledger_id = cur.lastrowid
        else:
            ledger_id = before["id"]
            self.conn.execute(
                "UPDATE ledger SET content=?, status=?, deadline=?, evidence_event_id=COALESCE(?,evidence_event_id),"
                " evidence_quote=COALESCE(?,evidence_quote), updated_at=?,"
                " source=CASE WHEN ?='teacher' THEN 'teacher' ELSE source END WHERE id=?",
                (content, status, deadline, evidence_event_id, evidence_quote, at, source, ledger_id))
        after = dict(self.conn.execute("SELECT * FROM ledger WHERE id=?", (ledger_id,)).fetchone())
        self.conn.execute(
            "INSERT INTO ledger_history (ledger_id,at,event_id,result,before_json,after_json) VALUES (?,?,?,?,?,?)",
            (ledger_id, at, evidence_event_id, result, json.dumps(before, ensure_ascii=False) if before else None,
             json.dumps(after, ensure_ascii=False)))
        self.conn.commit()
        return {"result": result, "ledger_id": ledger_id, "before": before, "after": after}

    def set_status(self, child: str, date: str, item: str, status: str, *, key: str = "default",
                   at: str | None = None, event_id: str | None = None) -> dict:
        """내용은 그대로 두고 상태만 바꾼다 (선생님 체크 등)."""
        row = self._row(self.child_id(child), date, item, key)
        if row is None:
            return {"result": "not_found"}
        return self.update_ledger(row["child_id"], date, item, row["content"], status, key=key,
                                  deadline=row["deadline"], at=at, evidence_event_id=event_id, source="teacher_check")

    def due_rows(self, now: str) -> list[dict]:
        """기한이 지났는데 끝나지 않은 줄."""
        return [dict(r) for r in self.conn.execute(
            f"SELECT * FROM ledger WHERE deadline IS NOT NULL AND deadline < ? "
            f"AND status NOT IN ({','.join('?' * len(TERMINAL))}) ORDER BY deadline",
            (now, *sorted(TERMINAL)))]

    # ------------------------------------------------------------------ 보낸 스냅샷
    def last_snapshot(self, recipient: str, date: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM sent_snapshots WHERE recipient=? AND date=? ORDER BY id DESC LIMIT 1",
                                (recipient, date)).fetchone()
        return dict(row) if row else None

    def snapshot_diff(self, recipient: str, date: str, content_summary: str) -> str:
        """'new' (처음) / 'no_change' (같은 내용 이미 보냄) / 'changed' (변경분 있음)."""
        last = self.last_snapshot(recipient, date)
        if last is None:
            return "new"
        return "no_change" if last["content_hash"] == fingerprint(recipient, content_summary) else "changed"

    def record_sent(self, recipient: str, date: str, content_summary: str, sent_at: str,
                    event_id: str | None = None, ledger_id: int | None = None, draft_id: int | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO sent_snapshots (recipient,date,content_summary,content_hash,sent_at,event_id,ledger_id,draft_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (recipient, date, content_summary, fingerprint(recipient, content_summary), sent_at, event_id,
             ledger_id, draft_id))
        self.conn.commit()
        return cur.lastrowid

    def sent_snapshots(self, since: str | None = None) -> list[dict]:
        return [dict(s) for s in self.conn.execute(
            "SELECT * FROM sent_snapshots WHERE (? IS NULL OR sent_at>=?) ORDER BY id", (since, since))]

    def sent_for_ledger(self, ledger_id: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM sent_snapshots WHERE ledger_id=? ORDER BY id", (ledger_id,))]

    # ------------------------------------------------------------------ 해석 기록
    def save_interpretation(self, event_id: str, source: str, changes: list[dict] | None) -> None:
        self.conn.execute("INSERT OR REPLACE INTO interpretations VALUES (?,?,?)",
                          (event_id, source, json.dumps(changes, ensure_ascii=False)))
        self.conn.commit()

    def interpretation(self, event_id: str) -> dict | None:
        row = self.conn.execute("SELECT * FROM interpretations WHERE event_id=?", (event_id,)).fetchone()
        if row is None:
            return None
        return {"event_id": event_id, "source": row["source"], "changes": json.loads(row["changes_json"])}

    def events_of(self, type_: str) -> list[dict]:
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM events WHERE type=? ORDER BY ts", (type_,))]
        for r in rows:
            r["raw"] = json.loads(r.pop("raw_json"))
        return rows

    # ------------------------------------------------------------------ 초안 / 승인
    def create_draft(self, *, recipient: str, kind: str, content: str, created_at: str | None,
                     event_id: str | None = None, child_id: str | None = None, date: str | None = None,
                     ledger_id: int | None = None, apply_status: str | None = None,
                     refusal_key: str | None = None) -> dict:
        cur = self.conn.execute(
            "INSERT INTO drafts (created_at,event_id,recipient,child_id,date,kind,content,ledger_id,apply_status,"
            "refusal_key) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (created_at, event_id, recipient, child_id, date, kind, content, ledger_id, apply_status, refusal_key))
        self.conn.commit()
        return self.draft(cur.lastrowid)

    def draft(self, draft_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM drafts WHERE id=?", (int(draft_id),)).fetchone()
        return dict(row) if row else None

    def drafts(self, *, status: str | None = None, refusal_key: str | None = None,
               thread_id: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM drafts WHERE 1=1", []
        for col, val in (("status", status), ("refusal_key", refusal_key), ("thread_id", thread_id)):
            if val is not None:
                q += f" AND {col}=?"; args.append(val)
        return [dict(r) for r in self.conn.execute(q + " ORDER BY id", args)]

    def set_draft(self, draft_id: int, **fields) -> dict:
        allowed = {"status", "thread_id", "decided_at", "decision_reason", "content", "edited_from"}
        if not set(fields) <= allowed:
            raise ValueError(f"초안에서 바꿀 수 없는 칸: {set(fields) - allowed}")
        sets = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE drafts SET {sets} WHERE id=?", (*fields.values(), int(draft_id)))
        self.conn.commit()
        return self.draft(draft_id)

    # ------------------------------------------------------------------ 결정 기록
    def log_decision(self, *, event_id: str | None, ts: str, action: str, reason_code: str, reason: str,
                     child_id: str | None = None, date: str | None = None, item: str | None = None,
                     ledger_id: int | None = None, details: dict | None = None) -> int:
        if not reason:
            raise ValueError("모든 결정(특히 침묵)에는 이유가 있어야 함")
        cur = self.conn.execute(
            "INSERT INTO decisions (event_id,ts,action,reason_code,reason,child_id,date,item,ledger_id,details_json)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event_id, ts, action, reason_code, reason, child_id, date, item, ledger_id,
             json.dumps(details, ensure_ascii=False) if details else None))
        self.conn.commit()
        return cur.lastrowid

    def decisions(self, *, child: str | None = None, since: str | None = None, item: str | None = None,
                  action: str | None = None, reason_code: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM decisions WHERE 1=1", []
        if child:
            q += " AND child_id=?"; args.append(self.child_id(child))
        if since:
            q += " AND ts>=?"; args.append(since)
        if item:
            q += " AND item=?"; args.append(item)
        if action:
            q += " AND action=?"; args.append(action)
        if reason_code:
            q += " AND reason_code=?"; args.append(reason_code)
        rows = [dict(r) for r in self.conn.execute(q + " ORDER BY id", args)]
        for r in rows:
            r["details"] = json.loads(r.pop("details_json")) if r["details_json"] else None
        return rows

    def history_of_event(self, event_id: str) -> list[dict]:
        """한 이벤트가 장부에 남긴 변경 (되돌리기용), 오래된 것부터."""
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM ledger_history WHERE event_id=? ORDER BY id",
                                                   (event_id,))]
        for r in rows:
            r["before"] = json.loads(r.pop("before_json")) if r["before_json"] else None
            r["after"] = json.loads(r.pop("after_json")) if r["after_json"] else None
        return rows

    def restore_ledger(self, ledger_id: int, before: dict | None, *, at: str | None, event_id: str) -> dict:
        """선생님 되돌림: 장부 줄을 이벤트 전 모습으로. 그 이벤트가 만든 줄이면 지운다. 이력은 남긴다."""
        cur = self.ledger_row(ledger_id)
        if before is None:
            self.conn.execute("DELETE FROM ledger WHERE id=?", (ledger_id,))
            after = None
        else:
            self.conn.execute("UPDATE ledger SET content=?, status=?, deadline=?, source=?, updated_at=? WHERE id=?",
                              (before["content"], before["status"], before["deadline"], before.get("source"), at,
                               ledger_id))
            after = self.ledger_row(ledger_id)
        self.conn.execute(
            "INSERT INTO ledger_history (ledger_id,at,event_id,result,before_json,after_json) VALUES (?,?,?,?,?,?)",
            (ledger_id, at, event_id, "undone", json.dumps(cur, ensure_ascii=False) if cur else None,
             json.dumps(after, ensure_ascii=False) if after else None))
        self.conn.commit()
        return {"ledger_id": ledger_id, "before": cur, "after": after}

    def ledger_history(self, ledger_id: int) -> list[dict]:
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM ledger_history WHERE ledger_id=? ORDER BY id",
                                                   (ledger_id,))]
        for r in rows:
            r["before"] = json.loads(r.pop("before_json")) if r["before_json"] else None
            r["after"] = json.loads(r.pop("after_json")) if r["after_json"] else None
        return rows
