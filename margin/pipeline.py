"""이벤트 하나를 처리하는 파이프라인.

    관계자 필터 → 중복 판별 → 해석 → 장부 갱신 → (바뀌면) 알림 / (안 바뀌면) 침묵

질문은 하나다: "이 이벤트 때문에 장부가 바뀌나?"
모든 결과(알림, 침묵, 보류, 기준선 기록)는 decisions 테이블에 이유와 함께 남는다.

1단계에서 메시지 '해석'은 녹화본(interpretations.json)에서 읽는다.
2단계에서는 같은 자리에 Deep Agent의 interpret_message 도구가 들어간다 (Interpreter 프로토콜).
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from . import rules
from .store import CLASS_CHILD, EvidenceError, Store

ALERT, SILENCE, BASELINE, RECORD, PENDING = "alert", "silence", "baseline", "record", "pending"


@dataclass
class Outcome:
    event_id: str | None
    ts: str
    action: str          # alert | silence | baseline | record | pending
    reason_code: str
    reason: str
    child_id: str | None = None
    date: str | None = None
    item: str | None = None
    ledger_id: int | None = None
    details: dict = field(default_factory=dict)


class Interpreter(Protocol):
    def interpret(self, event: dict, store: Store) -> list[dict] | None:
        """메시지 → 장부 변경 목록. [] = 장부와 무관한 내용, None = 해석 불가(대기)."""


class RecordedInterpreter:
    """녹화된 해석 결과(카세트)를 돌려준다. 이벤트 파일에는 사실만, 해석은 이 파일에만 있다."""

    def __init__(self, mapping: dict[str, list[dict]] | None = None):
        self.mapping = mapping or {}

    @classmethod
    def from_file(cls, path: str | Path) -> "RecordedInterpreter":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls({k: v for k, v in data.items() if not k.startswith("_")})

    def interpret(self, event: dict, store: Store) -> list[dict] | None:
        return self.mapping.get(event["id"])


def _kdate(ts: str) -> str:
    return ts[:10]


class Pipeline:
    def __init__(self, store: Store, interpreter: Interpreter | None = None):
        self.store = store
        self.interpreter = interpreter or RecordedInterpreter()

    @property
    def connected(self) -> bool:
        return self.store.get_state("connected_at") is not None

    # ------------------------------------------------------------------ 진입점
    def process(self, ev: dict) -> list[Outcome]:
        ts = ev["ts"]
        text = self._event_text(ev)
        contact = self.store.find_contact(ev.get("sender"))
        fp = self.store.save_event(ev, contact_id=contact["id"] if contact else None, text=text)

        handler = {
            "connect": self._on_connect,
            "tick": lambda e, *_: [],
            "message": self._on_incoming,
            "med_form": self._on_incoming,
            "teacher_action": self._on_teacher_action,
            "teacher_sent": self._on_teacher_sent,
        }.get(ev["type"])
        if handler is None:
            outs = [Outcome(ev["id"], ts, SILENCE, "unknown_event_type", f"알 수 없는 이벤트 종류: {ev['type']}")]
        else:
            outs = handler(ev, contact, fp)

        if self.connected:
            outs += self._check_overdue(ev)
        if not outs:
            if ev["type"] == "tick":
                outs = [Outcome(ev["id"], ts, SILENCE, "tick_nothing_due", "시각 경과: 기한이 지난 미완료 항목 없음")]
            else:
                outs = [Outcome(ev["id"], ts, SILENCE, "no_effect", "장부에 영향 없음")]
        for o in outs:
            self.store.log_decision(**asdict(o))
        return outs

    # ------------------------------------------------------------------ 처리기
    def _event_text(self, ev: dict) -> str:
        if ev["type"] == "med_form":
            return rules.render_med_form(ev["form"])
        return ev.get("text") or ""

    def _on_connect(self, ev: dict, *_):
        """첫 연결. 그 전 이력은 기준선(알림 없음). 단 오늘 할 일은 묻히지 않게 올린다."""
        ts = ev["ts"]
        self.store.set_state("connected_at", ts)
        outs = []
        for row in self.store.read_ledger(date=_kdate(ts)):
            if row["status"] in ("완료", "취소됨", "거절됨"):
                continue
            outs.append(Outcome(ev["id"], ts, ALERT, "baseline_due_today",
                                f"연결 전 이력 중 오늘 할 일: {self._label(row)}",
                                row["child_id"], row["date"], row["item"], row["id"],
                                {"content": row["content"], "status": row["status"],
                                 "evidence_event_id": row["evidence_event_id"],
                                 "evidence_quote": row["evidence_quote"]}))
        if not outs:
            outs.append(Outcome(ev["id"], ts, SILENCE, "baseline_nothing_today", "첫 연결: 기준 이력에 오늘 할 일 없음"))
        return outs

    def _on_incoming(self, ev: dict, contact: dict | None, fp: str):
        ts, text = ev["ts"], self._event_text(ev)
        mode = ALERT if self.connected else BASELINE

        # 1) 관계자 필터: 목록에 없는 발신자는 해석기에 보내지 않는다
        if contact is None:
            kids = rules.mentioned_children(text, self.store.children())
            if not kids:
                return [Outcome(ev["id"], ts, SILENCE, "sender_not_contact",
                                f"발신자가 관계자가 아님 ({ev.get('sender')}). 내용을 읽지 않고 무시")]
            outs = []
            for kid in kids:
                res = self.store.update_ledger(
                    kid["id"], _kdate(ts), "하원", f"보호자 확인 필요: 등록되지 않은 발신자 {ev.get('sender')}",
                    "보류", key=f"unverified:{ev.get('sender')}", evidence_event_id=ev["id"],
                    evidence_quote=kid["name"], at=ts)
                outs.append(Outcome(ev["id"], ts, mode, "unknown_sender_mentions_child",
                                    f"모르는 발신자가 우리 반 {kid['name']} 이름을 언급 → 보호자 확인 필요",
                                    kid["id"], _kdate(ts), "하원", res["ledger_id"],
                                    {"sender": ev.get("sender"), "quote": text}))
            return outs

        # 2) 중복: 같은 날 같은 관계자가 같은 내용을 이미 보냄 (채널 무관)
        dup = self.store.earlier_duplicate(ev["id"], fp, ts)
        if dup:
            return [Outcome(ev["id"], ts, SILENCE, "duplicate_message",
                            f"중복: {dup['ts'][11:16]} {dup['channel']} 메시지({dup['id']})와 같은 내용",
                            details={"duplicate_of": dup["id"]})]

        # 3) 해석
        if ev["type"] == "med_form":
            changes = rules.med_form_changes(ev["form"], self.store.setting("med_form_required_fields", []))
            for ch in changes:
                ch["quote"] = text
        else:
            changes = self.interpreter.interpret(ev, self.store)
        if changes is None:
            return [Outcome(ev["id"], ts, PENDING, "needs_interpretation",
                            f"관계자({contact['name']}) 메시지. 해석 결과 없음 → 해석기(2단계 LLM) 대기")]
        if not changes:
            return [Outcome(ev["id"], ts, SILENCE, "no_ledger_content",
                            f"관계자({contact['name']}) 메시지지만 장부와 관련된 내용 없음 (인사·감사 등)")]

        # 4) 장부 갱신
        return [self._apply(ev, contact, ch, mode) for ch in changes]

    def _apply(self, ev: dict, contact: dict, ch: dict, mode: str) -> Outcome:
        ts = ev["ts"]
        if ch.get("item") == "하원" and ch.get("pickup_person"):
            ch = rules.pickup_change(self.store, ch)
        child_id = self.store.child_id(ch["child"])
        try:
            res = self.store.update_ledger(
                child_id, ch["date"], ch["item"], ch["content"], ch.get("status", "예정"),
                key=ch.get("key", "default"), deadline=ch.get("deadline"),
                evidence_event_id=ev["id"], evidence_quote=ch.get("quote"), at=ts)
        except EvidenceError as e:
            return Outcome(ev["id"], ts, PENDING, "evidence_not_verbatim", f"근거 인용 검증 실패 → 반영 보류: {e}",
                           child_id, ch["date"], ch["item"])
        row = res["after"]
        base = (ev["id"], ts)
        where = (child_id, ch["date"], ch["item"], res["ledger_id"])
        details = {"content": row["content"], "status": row["status"], "quote": ch.get("quote"),
                   "before": (res["before"] or {}).get("content"), "from": contact["name"]}
        if res["result"] == "no_change":
            return Outcome(*base, SILENCE, "ledger_unchanged",
                           f"장부 변화 없음: {self._label(row)} 이미 '{row['content']}'", *where, details)
        if res["result"] == "reconfirm_required":
            return Outcome(*base, mode, "reconfirm_required",
                           f"이미 {res['before']['status']}된 작업이 번복됨 → 재준비 확인 요청: {self._label(row)}",
                           *where, details)
        reason_code, reason = "ledger_changed", f"장부 변경: {self._label(row)} → {row['content']}"
        if ch.get("item") == "투약" and ch.get("missing"):
            reason_code = "med_form_incomplete"
            reason = f"투약의뢰서 필수 항목 누락({', '.join(ch['missing'])}) → 투약 리스트 보류, 정식 의뢰서 필요"
        elif ch.get("item") == "하원" and ch.get("registered") is False:
            reason_code = "pickup_unregistered_notified"
            reason = (f"미등록 인계자({ch['pickup_person']})를 등록 보호자({contact['name']})가 알림 "
                      f"→ 하원 전 알림 (전화 확인 불필요)")
        if mode == BASELINE:
            reason_code, reason = "baseline_ingested", f"연결 전 이력 기준선 반영(알림 없음): {self._label(row)} {row['content']}"
        return Outcome(*base, mode, reason_code, reason, *where, details)

    def _on_teacher_action(self, ev: dict, *_):
        ts, child = ev["ts"], ev["child"]
        date = ev.get("date") or _kdate(ts)
        item, key = {"med_check": ("투약", ev.get("key", "default")),
                     "pickup_done": ("하원", ev.get("key", "default"))}[ev["action"]]
        res = self.store.set_status(child, date, item, "완료", key=key, at=ts, event_id=ev["id"])
        if res["result"] == "not_found":
            return [Outcome(ev["id"], ts, SILENCE, "teacher_action_no_row",
                            f"선생님 기록({ev['action']})에 해당하는 장부 줄 없음", item=item)]
        return [Outcome(ev["id"], ts, RECORD, "teacher_marked_done", f"선생님 기록: {child} {item} 완료",
                        res["after"]["child_id"], date, item, res["ledger_id"])]

    def _on_teacher_sent(self, ev: dict, *_):
        ts = ev["ts"]
        diff = self.store.snapshot_diff(ev["recipient"], ev["date"], ev["content"])
        if diff == "no_change":
            return [Outcome(ev["id"], ts, SILENCE, "already_sent_same",
                            f"{ev['recipient']}에게 {ev['date']}분 같은 내용을 이미 보냄")]
        self.store.record_sent(ev["recipient"], ev["date"], ev["content"], ts, ev["id"])
        return [Outcome(ev["id"], ts, RECORD, f"sent_snapshot_{diff}",
                        f"보낸 스냅샷 기록({'처음' if diff == 'new' else '변경분'}): {ev['recipient']} · {ev['date']}",
                        date=ev["date"])]

    def _check_overdue(self, ev: dict) -> list[Outcome]:
        """기한이 지났고 완료되지 않은 줄 → 한 번만 알림."""
        ts, outs = ev["ts"], []
        already = {d["ledger_id"] for d in self.store.decisions(reason_code="overdue")}
        for row in self.store.due_rows(ts):
            if row["id"] in already:
                continue
            outs.append(Outcome(ev["id"], ts, ALERT, "overdue",
                                f"기한 초과: {self._label(row)} ({row['deadline'][11:16]}) 아직 '{row['status']}'",
                                row["child_id"], row["date"], row["item"], row["id"],
                                {"content": row["content"], "deadline": row["deadline"]}))
        return outs

    def _label(self, row: dict) -> str:
        if row["child_id"] == CLASS_CHILD:
            name = "반 전체"
        else:
            ch = self.store.child(row["child_id"])
            name = ch["name"] if ch else row["child_id"]
        return f"{name} {row['date'][5:]} {row['item']}"
