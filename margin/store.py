"""SQLite 장부 저장소.

핵심 테이블 3개
  1. ledger          아이별·날짜별 장부 한 줄 (아이 / 날짜 / 항목 / 내용 / 상태 / 기한 / 근거)
  2. sent_snapshots  누구에게, 어느 날짜분, 무슨 내용을, 언제 보냈는지 (변경분 비교용)
  3. 기준 정보       children, guardians, contacts(+contact_identifiers), allergies, settings

보조 테이블
  events          들어온 원문 이벤트 (read_message)
  ledger_history  장부 변경 이력 (search_decisions)
  decisions       행동/침묵/보류 기록. 모든 침묵에는 이유가 남는다.
  state           연결 시각 등 실행 상태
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
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    child_id TEXT NOT NULL, date TEXT NOT NULL, item TEXT NOT NULL, key TEXT NOT NULL DEFAULT 'default',
    content TEXT NOT NULL, status TEXT NOT NULL, deadline TEXT,
    evidence_event_id TEXT, evidence_quote TEXT,
    created_at TEXT, updated_at TEXT,
    UNIQUE (child_id, date, item, key)
);
CREATE TABLE IF NOT EXISTS sent_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL, date TEXT NOT NULL, content_summary TEXT NOT NULL, content_hash TEXT NOT NULL,
    sent_at TEXT NOT NULL, event_id TEXT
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
        self.conn = sqlite3.connect(str(path))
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
                      at: str | None = None) -> dict:
        """장부 한 줄을 만들거나 고친다.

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
        if before is None:
            result = "created"
        elif (before["content"], before["status"], before["deadline"]) == (content, status, deadline):
            return {"result": "no_change", "ledger_id": before["id"], "before": before, "after": before}
        elif before["status"] in SENT_LIKE and (content != before["content"] or status == "취소됨"):
            result, status = "reconfirm_required", "보류"
        else:
            result = "updated"

        if before is None:
            cur = self.conn.execute(
                "INSERT INTO ledger (child_id,date,item,key,content,status,deadline,evidence_event_id,evidence_quote,"
                "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (child_id, date, item, key, content, status, deadline, evidence_event_id, evidence_quote, at, at))
            ledger_id = cur.lastrowid
        else:
            ledger_id = before["id"]
            self.conn.execute(
                "UPDATE ledger SET content=?, status=?, deadline=?, evidence_event_id=COALESCE(?,evidence_event_id),"
                " evidence_quote=COALESCE(?,evidence_quote), updated_at=? WHERE id=?",
                (content, status, deadline, evidence_event_id, evidence_quote, at, ledger_id))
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
                                  deadline=row["deadline"], at=at, evidence_event_id=event_id)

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
                    event_id: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO sent_snapshots (recipient,date,content_summary,content_hash,sent_at,event_id) VALUES (?,?,?,?,?,?)",
            (recipient, date, content_summary, fingerprint(recipient, content_summary), sent_at, event_id))
        self.conn.commit()
        return cur.lastrowid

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

    def ledger_history(self, ledger_id: int) -> list[dict]:
        rows = [dict(r) for r in self.conn.execute("SELECT * FROM ledger_history WHERE ledger_id=? ORDER BY id",
                                                   (ledger_id,))]
        for r in rows:
            r["before"] = json.loads(r.pop("before_json")) if r["before_json"] else None
            r["after"] = json.loads(r.pop("after_json")) if r["after_json"] else None
        return rows
