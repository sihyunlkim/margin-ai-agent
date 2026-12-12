"""이벤트 하나를 처리하는 파이프라인.

    관계자 필터 → 중복 판별 → 해석 → 장부 갱신 → (바뀌면) 알림 / (안 바뀌면) 침묵

질문은 하나다: "이 이벤트 때문에 장부가 바뀌나?"
모든 결과(알림, 침묵, 보류, 기준선 기록)는 decisions 테이블에 이유와 함께 남는다.

2단계: 연결 후 관계자 메시지는 코드 필터(관계자, 중복)를 지나면 Deep Agent(margin.agent)가 깨어나 처리한다.
에이전트가 없으면(또는 연결 전 기준 이력이면) 해석기 + 코드 반영 경로를 쓴다.
선생님 결정(teacher_decision)은 승인 대기 중인 초안을 승인/거절하고, 에이전트를 이어서 실행한다.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

from . import handover, prefs, rules
from .drafts import BadDraftText, Drafter, NotApproved, Outbox
from .guards import (MED_CHECK_BLOCKED, MED_REPORT_FIELDS, complete_med_form, guard_change, med_form_time,
                     med_matches_form, med_needs_form)
from .plain import teacher_text
from . import tracing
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


def _obj(name: str) -> str:
    """아이 이름 뒤 목적격: 예준 → 예준이를, 지우 → 지우를."""
    from .drafts import _josa
    return _josa(name, ("이를", "를"))


def _kdate(ts: str) -> str:
    return ts[:10]


def label(store: Store, row: dict) -> str:
    if row["child_id"] == CLASS_CHILD:
        name = "반 전체"
    else:
        ch = store.child(row["child_id"])
        name = ch["name"] if ch else row["child_id"]
    return f"{name} {row['date'][5:]} {row['item']}"


def ledger_outcome(store: Store, event_id: str, ts: str, ch: dict, res: dict, mode: str, sender: str | None,
                   guard_code: str | None = None, guard_reason: str | None = None,
                   cascade_why: str | None = None) -> Outcome:
    """update_ledger 결과 → 알림/침묵 결정. 코드 경로와 에이전트 도구가 같이 쓴다."""
    row = res["after"]
    where = (row["child_id"], row["date"], row["item"], res["ledger_id"])
    before = res["before"] or {}
    details = {"content": row["content"], "status": row["status"], "quote": ch.get("quote"),
               "before": before.get("content"), "before_status": before.get("status"), "from": sender}
    if cascade_why:
        details["cascade"] = cascade_why
    lb = label(store, row)
    if res["result"] == "teacher_conflict":
        # 선생님이 직접 고친 줄: 메시지·에이전트가 덮어쓰지 않고, 엇갈린 내용을 선생님께 묻는다
        p = res["proposed"]
        details.update({"proposed": p["content"], "proposed_status": p["status"], "teacher": row["content"]})
        return Outcome(event_id, ts, ALERT if mode != BASELINE else mode, "teacher_edit_conflict",
                       f"{'선생님이 직접 고친 내용과' if row.get('source') == 'teacher' else '이미 먹인 약과'} "
                       f"새 메시지가 달라요 → 덮어쓰지 않고 확인 요청: {lb} · "
                       f"선생님: {row['content']} ({row['status']}) / 새 메시지: {p['content']} ({p['status']})",
                       *where, details)
    if res["result"] == "no_change":
        return Outcome(event_id, ts, SILENCE, "ledger_unchanged", f"장부 변화 없음: {lb} 이미 '{row['content']}'",
                       *where, details)
    if mode == BASELINE:
        return Outcome(event_id, ts, BASELINE, "baseline_ingested",
                       f"연결 전 이력 기준선 반영(알림 없음): {lb} {row['content']}", *where, details)
    if res["result"] == "reconfirm_required":
        if before.get("status") == "취소됨":
            why = f"이미 상대에게 보낸 취소를 조용히 되살리지 않음 → 보류, 재준비 확인 요청: {lb}"
        else:
            why = f"이미 '{before.get('status')}' 상태인 일이 바뀜 → 조용히 바꾸지 않고 보류, 상대 확인 요청: {lb}"
        if cascade_why:
            why += f" · {cascade_why}"
        return Outcome(event_id, ts, mode, "reconfirm_required", why, *where, details)
    if guard_code:
        return Outcome(event_id, ts, mode, guard_code, f"{guard_reason}: {lb}", *where, details)
    if ch.get("item") == "투약" and ch.get("missing"):
        return Outcome(event_id, ts, mode, "med_form_incomplete",
                       f"투약의뢰서 필수 항목 누락({', '.join(ch['missing'])}) → 투약 리스트 보류, 정식 의뢰서 필요",
                       *where, details)
    if ch.get("item") == "하원" and ch.get("registered") is False:
        return Outcome(event_id, ts, mode, "pickup_unregistered_notified",
                       f"미등록 인계자({ch['pickup_person']})를 등록 보호자({sender})가 알림 → 하원 전 알림 (전화 확인 불필요)",
                       *where, details)
    if cascade_why:
        return Outcome(event_id, ts, mode, "cascade_change",
                       f"연쇄 반영: {lb} '{before.get('content')}'({before.get('status')}) → "
                       f"'{row['content']}'({row['status']}) · {cascade_why}", *where, details)
    if ch.get("item") == "하원" and row["status"] in ("취소됨", "거절됨"):
        # "하원 → 할머니 인계"처럼 보내도 된다는 뜻으로 읽히지 않게 (안전 문제)
        return Outcome(event_id, ts, mode, "pickup_refused",
                       f"하원 인계 거절 · 보내지 않음: {lb} · {row['content']} ({row['status']})", *where, details)
    prev = before.get("content")
    if prev and prev != row["content"]:   # 번복: "출석 → 출석"처럼 보이지 않게 이전 값을 함께 쓴다
        return Outcome(event_id, ts, mode, "ledger_changed", f"장부 변경: {lb} · {prev} → {row['content']}",
                       *where, details)
    return Outcome(event_id, ts, mode, "ledger_changed", f"장부 변경: {lb} → {row['content']}", *where, details)


def hold_other_guardian_pickup(store: Store, drafter: Drafter, ev: dict, contact: dict, child_id: str, date: str,
                               status: str = "예정") -> list[Outcome]:
    """다른 아이의 보호자가 이 아이 하원을 말함 ("지안이도 제가 데리러 갈게요") → 그 말만으로 장부를 바꾸지 않는다.

    이 아이의 원래 하원 줄은 그대로 두고 따로 '보류' 줄을 만들어, 이 아이의 등록 보호자에게 확인을 부탁한다 (승인 후 전송).
    모르는 번호의 하원 요청과 같은 길이라 보호자 답장도 같은 코드가 처리한다. 코드 경로와 에이전트 도구가 같이 쓴다."""
    from .drafts import _josa, other_guardian_check_text
    ts, kid, asker = ev["ts"], store.child(child_id)["name"], contact["name"]
    key = f"unverified:guardian:{contact.get('child_id') or contact['id']}"   # 엄마·아빠가 각각 말해도 한 건
    old = next((r for r in store.read_ledger(child=child_id, date=date, item="하원") if r["key"] == key), None)
    details = {"from": asker, "quote": ev.get("text"), "other_guardian": True}
    if status == "취소됨":
        return [Outcome(ev["id"], ts, ALERT, "pickup_other_guardian_ignored",
                        f"{asker}{_josa(asker, ('은', '는'))} {kid}의 등록 보호자가 아니라서 {kid} 하원을 바꾸지 않음 → 확인해 주세요",
                        child_id, date, "하원", old and old["id"], details)]
    if old and old["status"] == "거절됨":
        return [Outcome(ev["id"], ts, ALERT, "pickup_refused",
                        f"하원 인계 거절 · 보내지 않음: {kid} 보호자가 이미 거절한 일을 {asker}{_josa(asker)} 다시 말함",
                        child_id, date, "하원", old["id"], details)]
    if old and old["status"] != "취소됨":
        return [Outcome(ev["id"], ts, SILENCE, "ledger_unchanged", f"장부 변화 없음: {label(store, old)} 이미 '{old['content']}'",
                        child_id, date, "하원", old["id"], details)]
    res = store.update_ledger(child_id, date, "하원", f"보호자 확인 필요: {asker}{_josa(asker)} 데려간다고 함", "보류", key=key,
                              evidence_event_id=ev["id"], at=ts)
    details |= {"content": res["after"]["content"], "status": "보류"}
    outs = [Outcome(ev["id"], ts, ALERT, "pickup_other_guardian_held",
                    f"{asker}{_josa(asker, ('은', '는'))} {kid}의 등록 보호자가 아님 → 하원 보류, {kid} 보호자 확인 필요",
                    child_id, date, "하원", res["ledger_id"], details)]
    g = rules.primary_guardian(store, child_id)
    if g:
        outs.append(draft_outcome(ev, drafter.draft(
            recipient=g["name"], kind="하원_확인", facts=other_guardian_check_text(kid, asker), child=kid, date=date,
            ledger_id=res["ledger_id"], event_id=ev["id"], at=ts)))
    return outs


CONFLICT_ITEMS = ("출석", "하원")
CONFLICT_WINDOW_MIN = 60


def _minutes(a: str, b: str) -> float:
    from datetime import datetime
    return abs((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()) / 60


def guardian_conflict(store: Store, event_id: str, ts: str, res: dict) -> Outcome | None:
    """다른 보호자가 짧은 시간 안에 같은 일(출석·하원)을 다르게 말함 → 최신 말을 반영하되 선생님께 엇갈림을 알린다.
    같은 보호자가 스스로 번복한 것은 엇갈림이 아니다 (연쇄 분석으로 처리)."""
    before, row = res.get("before") or {}, res.get("after") or {}
    if res.get("result") not in ("updated", "reconfirm_required") or row.get("item") not in CONFLICT_ITEMS:
        return None
    if not before.get("evidence_event_id") or before.get("content") == row.get("content"):
        return None
    prev, cur = store.read_message(before["evidence_event_id"]), store.read_message(event_id)
    if not prev or not cur or not prev["contact_id"] or not cur["contact_id"] or prev["contact_id"] == cur["contact_id"]:
        return None
    if prev["ts"][:10] != ts[:10] or _minutes(prev["ts"], ts) > CONFLICT_WINDOW_MIN:
        return None
    a, b = store.contact(prev["contact_id"]), store.contact(cur["contact_id"])
    if not a or not b or a.get("child_id") != row["child_id"] or b.get("child_id") != row["child_id"]:
        return None   # 그 아이의 보호자 둘 사이에서만
    lb = label(store, row)
    return Outcome(event_id, ts, ALERT, "guardian_conflict",
                   f"보호자 말이 엇갈림: {lb} · {prev['ts'][11:16]} {a['name']} '{before['content']}' / "
                   f"{ts[11:16]} {b['name']} '{row['content']}' → 최신 말로 반영했지만 보호자께 직접 확인이 필요합니다",
                   row["child_id"], row["date"], row["item"], res.get("ledger_id"),
                   {"earlier": {"from": a["name"], "ts": prev["ts"], "content": before["content"], "quote": prev["text"]},
                    "later": {"from": b["name"], "ts": ts, "content": row["content"], "quote": cur["text"]}})


def draft_outcome(ev: dict, d: dict) -> Outcome:
    """draft_message 결과 → 결정 기록."""
    ts = ev["ts"]
    if d["result"] == "skipped_refused_before":
        return Outcome(ev["id"], ts, SILENCE, "refused_before", f"다시 묻지 않음: {d['reason']}")
    if d["result"] == "already_drafted":
        return Outcome(ev["id"], ts, SILENCE, "already_drafted", f"같은 초안이 이미 승인 대기 중 (초안 {d['draft']['id']})")
    if d["result"] != "drafted":
        return Outcome(ev["id"], ts, PENDING, "draft_error", d.get("error", "초안 실패"))
    dr = d["draft"]
    return Outcome(ev["id"], ts, ALERT, "awaiting_approval",
                   f"승인 대기: {dr['recipient']}에게 보낼 {dr['kind']} 초안 — {dr['content']}",
                   dr["child_id"], dr["date"], None, dr["ledger_id"], {"draft_id": dr["id"], "kind": dr["kind"]})


class Pipeline:
    def __init__(self, store: Store, interpreter: Interpreter | None = None, agent=None,
                 drafter: Drafter | None = None, outbox: Outbox | None = None):
        self.store = store
        self.interpreter = interpreter or RecordedInterpreter()
        self.agent = agent   # margin.agent.AgentRunner (선택)
        self.drafter = drafter or getattr(agent, "drafter", None) or Drafter(store)
        self.outbox = outbox or getattr(agent, "outbox", None) or Outbox(store)
        self.trace_session = tracing.new_session_id()   # LangSmith에서 한 번의 실행(리플레이)을 한 thread로 묶음

    @property
    def connected(self) -> bool:
        return self.store.get_state("connected_at") is not None

    # ------------------------------------------------------------------ 진입점
    def process(self, ev: dict) -> list[Outcome]:
        """이벤트 하나 처리. LangSmith가 켜져 있으면 이벤트마다 추적 하나 (코드 필터 침묵 포함)."""
        if not tracing.enabled():
            return self._process(ev)
        contact = self.store.find_contact(ev.get("sender"))
        return self._process_traced(ev, langsmith_extra=tracing.event_extra(
            ev, self.trace_session, contact["name"] if contact else ev.get("sender")))

    @tracing.traced_event
    def _process_traced(self, ev: dict) -> list[Outcome]:
        return self._process(ev)

    def _process(self, ev: dict) -> list[Outcome]:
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
            "teacher_decision": self._on_teacher_decision,
            "teacher_edit": self._on_teacher_edit,
            "teacher_undo": self._on_teacher_undo,
            "teacher_med_form": self._on_teacher_med_form,
            "teacher_prefs": self._on_teacher_prefs,
            "teacher_baseline": self._on_teacher_baseline,
        }.get(ev["type"])
        if handler is None:
            outs = [Outcome(ev["id"], ts, SILENCE, "unknown_event_type", f"알 수 없는 이벤트 종류: {ev['type']}")]
        else:
            outs = handler(ev, contact, fp)

        if self.connected:
            outs += self._check_overdue(ev)
            outs = self._handover(ev, outs)
            prefs.apply(self.store, outs, ts, ALERT)   # 선생님 설정: 바로 / 모아 보기 / 기록만 (알림의 때만 바꾼다)
            outs += self._digest(ev)
        if not outs:
            if ev["type"] == "tick":
                outs = [Outcome(ev["id"], ts, SILENCE, "tick_nothing_due", "시각 경과: 기한이 지난 미완료 항목 없음")]
            else:
                outs = [Outcome(ev["id"], ts, SILENCE, "no_effect", "장부에 영향 없음")]
        for o in outs:
            self._plain(o)
            self.store.log_decision(**asdict(o))
        return outs

    def _plain(self, o: Outcome) -> None:
        """선생님에게 보이는 이유에서 내부 id를 뺀다. 원문은 details.trace_reason에 남긴다 (추적·로그용)."""
        plain = teacher_text(o.reason, self.store)
        if plain != o.reason:
            o.details = {**(o.details or {}), "trace_reason": o.reason}
            o.reason = plain

    # ------------------------------------------------------------------ 처리기
    def _event_text(self, ev: dict) -> str:
        if ev["type"] in ("med_form", "teacher_med_form"):
            return rules.render_med_form(ev["form"])
        return ev.get("text") or ""

    def _on_connect(self, ev: dict, *_):
        """첫 연결. 그 전 이력은 기준선(알림 없음). 단 오늘 할 일은 묻히지 않게 아침 요약 알림 하나로 올린다."""
        ts = ev["ts"]
        self.store.set_state("connected_at", ts)
        rows = [r for r in self.store.read_ledger(date=_kdate(ts)) if r["status"] not in ("완료", "취소됨", "거절됨")]
        rows.sort(key=lambda r: (r["deadline"] or "~", r["child_id"], r["item"]))   # 시각 있는 일 먼저
        if not rows:
            return [Outcome(ev["id"], ts, SILENCE, "baseline_nothing_today", "첫 연결: 기준 이력에 오늘 할 일 없음")]
        lines = [f"{self._label(r)} {r['content']}" for r in rows]
        items = [{"ledger_id": r["id"], "child_id": r["child_id"], "item": r["item"], "content": r["content"],
                  "status": r["status"], "deadline": r["deadline"], "evidence_event_id": r["evidence_event_id"],
                  "evidence_quote": r["evidence_quote"]} for r in rows]
        return [Outcome(ev["id"], ts, ALERT, "baseline_due_today",
                        f"아침 요약 · 연결 전 이력 중 오늘 할 일 {len(rows)}건: " + " / ".join(lines),
                        date=_kdate(ts), details={"items": items})]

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
                                    f"모르는 발신자가 우리 반 {kid['name']} 이름을 언급 → 하원 보류, 보호자 확인 필요",
                                    kid["id"], _kdate(ts), "하원", res["ledger_id"],
                                    {"sender": ev.get("sender"), "quote": text}))
                if mode == ALERT and res["result"] != "no_change":
                    outs += self._ask_guardian_about_pickup(ev, kid, text, res["ledger_id"])
            return outs

        # 2) 중복: 같은 날 같은 관계자가 같은 내용을 이미 보냄 (채널 무관)
        dup = self.store.earlier_duplicate(ev["id"], fp, ts)
        if dup:
            return [Outcome(ev["id"], ts, SILENCE, "duplicate_message",
                            f"중복: {dup['ts'][11:16]} {dup['channel']} 메시지({dup['id']})와 같은 내용",
                            details={"duplicate_of": dup["id"]})]

        # 2'') 모르는 사람 하원 확인 요청에 대한 등록 보호자의 답 (네/아니요가 분명할 때만, LLM 없이)
        if mode == ALERT and ev["type"] == "message":
            ans = rules.pickup_reply(self.store, contact, text, _kdate(ts))
            if ans:
                return self._apply_pickup_reply(ev, contact, text, *ans)

        # 2') 이미 결석인 아이의 결석 연락: 장부가 바뀔 수 없으므로 LLM을 부르지 않고 침묵 (속도 + 이유가 분명한 침묵)
        if mode == ALERT and ev["type"] == "message":
            row = rules.known_absence(self.store, contact, text, _kdate(ts))
            if row:
                ch = self.store.child(row["child_id"])
                src = self.store.read_message(row["evidence_event_id"]) if row.get("evidence_event_id") else None
                when = f"{src['ts'][11:16]}부터" if src else "이미"
                return [Outcome(ev["id"], ts, SILENCE, "already_absent",
                                f"이미 결석으로 적힌 아이의 결석 연락: {ch['name']} {row['date'][5:]} 출석은 {when} "
                                f"'{row['content']}' → 장부가 바뀌지 않으니 Claude를 부르지 않고 침묵",
                                row["child_id"], row["date"], "출석", row["id"],
                                {"quote": text, "known_from": row.get("evidence_event_id"), "llm_skipped": True})]

        # 3) 연결 후 관계자 메시지 → Deep Agent가 깨어난다 (해석 → 장부 → 연쇄 → 초안 → 승인 요청)
        if ev["type"] == "message" and mode == ALERT and self.agent is not None:
            return self.agent.handle(ev, contact)

        # 3') 해석 (투약의뢰서는 정형 양식이라 코드가 읽는다)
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
        return [o for ch in changes for o in self._apply(ev, contact, ch, mode)]

    def _apply(self, ev: dict, contact: dict, ch: dict, mode: str) -> list[Outcome]:
        ts = ev["ts"]
        if ch.get("item") == "하원" and ch.get("pickup_person") and "registered" not in ch:
            ch = rules.pickup_change(self.store, ch)
        child_id = self.store.child_id(ch["child"])
        if mode == ALERT and ch["item"] == "하원" and rules.other_childs_guardian(self.store, contact, child_id):
            return hold_other_guardian_pickup(self.store, self.drafter, ev, contact, child_id, ch["date"],
                                              ch.get("status", "예정"))
        g = guard_change(self.store, child_id=child_id, date=ch["date"], item=ch["item"], content=ch["content"],
                         status=ch.get("status", "예정"), evidence_event_id=ev["id"], certainty=ch.get("certainty"))
        try:
            res = self.store.update_ledger(
                child_id, ch["date"], ch["item"], g.content, g.status,
                key=ch.get("key", "default"), deadline=ch.get("deadline"),
                evidence_event_id=ev["id"], evidence_quote=ch.get("quote"), at=ts)
        except EvidenceError as e:
            return [Outcome(ev["id"], ts, PENDING, "evidence_not_verbatim", f"근거 인용 검증 실패 → 반영 보류: {e}",
                            child_id, ch["date"], ch["item"])]
        out = ledger_outcome(self.store, ev["id"], ts, ch, res, mode, contact["name"], g.code, g.reason)
        conflict = guardian_conflict(self.store, ev["id"], ts, res) if mode == ALERT else None
        outs = [out, conflict] if conflict else [out]
        # 서명 없는(필수 항목이 빠진) 투약의뢰서: 보류만 하지 않고 보낸 보호자에게 무엇이 빠졌고 어떻게 내면 되는지 (승인 후 전송)
        if (mode == ALERT and ev["type"] == "med_form" and ch.get("missing") and res["result"] != "no_change"):
            d = self.drafter.draft(recipient=contact["name"], kind="의뢰서_요청", child=child_id, date=ch["date"],
                                   ledger_id=res["ledger_id"], event_id=ev["id"], at=ts)
            outs.append(draft_outcome(ev, d))
        return outs

    # ------------------------------------------------------------------ 모르는 사람 하원
    def _ask_guardian_about_pickup(self, ev: dict, kid: dict, text: str, ledger_id: int) -> list[Outcome]:
        """등록 보호자(엄마 → 아빠 → 그 밖) 한 명에게 확인 요청 초안. 선생님 승인 후에만 보낸다."""
        from .drafts import pickup_check_text
        g = rules.primary_guardian(self.store, kid["id"], exclude=rules.claimed_relation(text))
        if g is None:
            return []
        caller = rules.claimed_relation(text)
        content = pickup_check_text(kid["name"], f"{kid['name']} {caller}" if caller else "보호자", ev.get("sender"))
        d = self.drafter.draft(recipient=g["name"], kind="하원_확인", facts=content, child=kid["id"],
                               date=_kdate(ev["ts"]), ledger_id=ledger_id, event_id=ev["id"], at=ev["ts"])
        return [draft_outcome(ev, d)]

    def _apply_pickup_reply(self, ev: dict, contact: dict, text: str, row: dict, yes: bool | None,
                            ask: dict) -> list[Outcome]:
        ts = ev["ts"]
        asked = self.store.read_message(row["evidence_event_id"]) if row.get("evidence_event_id") else None
        other = self.store.contact(asked["contact_id"]) if asked and asked.get("contact_id") else None
        if other:   # 다른 아이의 보호자 (연락처에 있는 사람)
            caller, who = "", other["name"]
        else:
            caller = row["content"].split("등록되지 않은 발신자", 1)[-1].strip()
            who = rules.claimed_relation(asked["text"] if asked else "") or "모르는 분"
        num = f"({caller})" if caller else ""
        kid = self.store.child(row["child_id"])["name"]
        if yes is None:
            return self._reask_pickup(ev, contact, text, row, f"{caller} 번호의 {who}" if caller else who)
        if yes:
            content = f"{who} 인계{' ' + num if num else ''} · {contact['name']} 확인함"
            status, code = "확인됨", "pickup_confirmed_by_guardian"
            why = (f"하원 인계 확인 · 보내도 됨: {kid}{_obj(kid)} {who}{num}에게 — "
                   f"{contact['name']} 답장 \"{text.strip()}\"")
        elif other:
            content, status, code = f"인계 안 함: {who} · {contact['name']}가 거절", "거절됨", "pickup_denied_by_guardian"
            why = (f"하원 인계 거절 · 보내지 않음: {kid}{_obj(kid)} {who}에게 보내지 마세요 — "
                   f"{contact['name']} 답장 \"{text.strip()}\"")
        else:
            content, status, code = f"인계 안 함: {who}라고 한 분({caller}) · {contact['name']}가 거절", "거절됨", \
                "pickup_denied_by_guardian"
            why = (f"하원 인계 거절 · 보내지 않음: {kid}{_obj(kid)} {who}라고 한 분({caller})에게 보내지 마세요 — "
                   f"{contact['name']} 답장 \"{text.strip()}\"")
        res = self.store.update_ledger(row["child_id"], row["date"], "하원", content, status, key=row["key"],
                                       deadline=row["deadline"], evidence_event_id=ev["id"], evidence_quote=text.strip(),
                                       at=ts)
        details = {"quote": text, "from": contact["name"], "before": row["content"], "content": content,
                   "status": status, "question_draft_id": ask["id"]}
        outs = [Outcome(ev["id"], ts, ALERT, code, why, row["child_id"], row["date"], "하원", res["ledger_id"], details)]
        if ask["status"] != "전송됨":
            # 질문을 보내기 전에 보호자가 먼저 답함 → 이미 답을 받은 질문을 선생님이 승인해 보내지 않게 닫는다
            self.store.set_draft(ask["id"], status="취소됨", decided_at=ts,
                                 decision_reason=f"보호자가 먼저 답함 ({ev['id']})")
            outs.append(Outcome(ev["id"], ts, RECORD, "question_answered_before_send",
                                f"확인 요청 초안 {ask['id']}은 보내지 않고 닫음: {contact['name']}가 먼저 답함",
                                row["child_id"], row["date"], "하원", res["ledger_id"], {"draft_id": ask["id"]}))
        return outs

    def _reask_pickup(self, ev: dict, contact: dict, text: str, row: dict, who: str) -> list[Outcome]:
        """조건이 붙었거나 되물은 답은 허락이 아니다: 하원은 보류한 채 네/아니요로 다시 묻는다 (승인 후 전송)."""
        from .drafts import pickup_reask_text
        kid = self.store.child(row["child_id"])["name"]
        outs = [Outcome(ev["id"], ev["ts"], ALERT, "pickup_reply_unclear",
                        f"보호자 답이 분명하지 않음 → {kid} 하원은 계속 보류, 다시 확인 필요 — {contact['name']} 답장 \"{text.strip()}\"",
                        row["child_id"], row["date"], "하원", row["id"],
                        {"quote": text, "from": contact["name"], "content": row["content"], "status": row["status"]})]
        d = self.drafter.draft(recipient=contact["name"], kind="하원_확인", facts=pickup_reask_text(kid, who), child=kid,
                               date=row["date"], ledger_id=row["id"], event_id=ev["id"], at=ev["ts"])
        return outs + [draft_outcome(ev, d)]

    def _meeting_not_over(self, ev: dict, child: str, date: str, item: str, key: str) -> list[Outcome] | None:
        """끝나지 않은 교사회의를 '완료'로 바꾸면 인수인계 메모·회의 중 알림·복귀 요약이 모두 사라진다 → 바꾸지 않는다."""
        if item != "일반업무" or self.store.child_id(child) != CLASS_CHILD:
            return None
        row = next((r for r in self.store.read_ledger(child=CLASS_CHILD, date=date, item=item) if r["key"] == key), None)
        m = row and handover.unfinished(self.store, row, ev["ts"])
        if not m:
            return None
        return [Outcome(ev["id"], ev["ts"], SILENCE, "meeting_not_over",
                        f"교사회의({m.span})가 아직 끝나지 않아 완료로 바꾸지 않음 → 인수인계는 그대로 준비",
                        CLASS_CHILD, date, item, m.ledger_id)]

    def _on_teacher_action(self, ev: dict, *_):
        ts, child = ev["ts"], ev["child"]
        date = ev.get("date") or _kdate(ts)
        if ev["action"] == "mark_done":   # 화면의 체크 동그라미: 장부 줄 하나를 완료로 (출석·대체식·일반업무 등)
            item, key = ev["item"], ev.get("key", "default")
        else:
            item, key = {"med_check": ("투약", ev.get("key", "default")),
                         "pickup_done": ("하원", ev.get("key", "default"))}[ev["action"]]
        early = self._meeting_not_over(ev, child, date, item, key)
        if early:
            return early
        if item == "투약":
            row = next((r for r in self.store.read_ledger(child=child, date=date, item=item) if r["key"] == key), None)
            if row and med_needs_form(self.store, row):
                return [self._med_check_blocked(ev, row)]
        res = self.store.set_status(child, date, item, "완료", key=key, at=ts, event_id=ev["id"])
        if res["result"] == "not_found":
            return [Outcome(ev["id"], ts, SILENCE, "teacher_action_no_row",
                            f"선생님 기록({ev['action']})에 해당하는 장부 줄 없음", item=item)]
        if res["result"] == "no_change":   # 두 번 체크해도 투약 기록과 투약보고서는 한 번만
            return [Outcome(ev["id"], ts, SILENCE, "already_done", f"이미 완료로 기록된 일: {child} {item}",
                            res["after"]["child_id"], date, item, res["ledger_id"])]
        who = f"{ev['by']} 기록" if ev.get("by") else "선생님 기록"
        outs = [Outcome(ev["id"], ts, RECORD, "teacher_marked_done", f"{who}: {child} {item} 완료"
                        + (" (예정보다 이른 시각임을 확인하고 체크)" if ev.get("early_confirmed") else ""),
                        res["after"]["child_id"], date, item, res["ledger_id"])]
        if item == "투약" and self.connected:
            # 체크 = 투약 완료 기록 → 투약보고서 초안 (고정 양식, LLM 없음) → 선생님 승인 후 전송
            d = self.drafter.draft(recipient="", kind="투약보고서", ledger_id=res["ledger_id"], facts=ev.get("note", ""),
                                   event_id=ev["id"], at=ts, given_at=ts)
            outs.append(self._draft_outcome(ev, d))
        return outs

    def _med_check_blocked(self, ev: dict, row: dict) -> Outcome:
        """서명된 의뢰서를 확인하지 않은 약은 선생님이 체크해도 완료로 적지 않는다 (투약보고서도 만들지 않음)."""
        return Outcome(ev["id"], ev["ts"], PENDING, "med_check_blocked", f"{MED_CHECK_BLOCKED}: {label(self.store, row)}",
                       row["child_id"], row["date"], row["item"], row["id"], {"content": row["content"]})

    def _on_teacher_med_form(self, ev: dict, *_):
        """보류된 약의 첫 번째 확인: 선생님이 서명된 (종이) 의뢰서를 받았다고 적는다 → 보류에서 할 일(예정)로.

        의뢰서의 약·용량·시각·보관을 함께 적어 장부와 투약보고서의 근거로 쓴다. 완료 체크는 그다음에 따로 한다.
        아직 승인 대기인 의뢰서 요청 초안은 필요 없어졌으니 거둔다 (되돌리면 다시 승인 대기)."""
        ts, form = ev["ts"], ev["form"]
        row = self.store.ledger_row(ev["ledger_id"])
        if not row or not med_needs_form(self.store, row):
            return [Outcome(ev["id"], ts, SILENCE, "med_form_not_needed", "의뢰서 확인이 필요한 투약 줄이 아님")]
        cid, date = row["child_id"], row["date"]
        missing = rules.missing_form_fields(form, MED_REPORT_FIELDS)
        if missing:
            return [Outcome(ev["id"], ts, PENDING, "med_form_incomplete", f"의뢰서에 빠진 항목이 있어요: {', '.join(missing)}",
                            cid, date, "투약", row["id"])]
        time = form["times"][0]
        for other in self.store.read_ledger(child=cid, date=date, item="투약"):   # 같은 약이 두 줄이 되면 두 번 먹일 수 있다
            hit = None if other["id"] == row["id"] or other["status"] in ("보류", "취소됨", "거절됨") else \
                complete_med_form(self.store, other)
            if hit and (hit[1]["medicine"], med_form_time(other, hit[0])) == (form["medicine"], time):
                return [Outcome(ev["id"], ts, PENDING, "med_form_duplicate",
                                f"같은 약이 같은 시각에 이미 적혀 있어요: {label(self.store, other)}", cid, date, "투약", row["id"])]
        res = self.store.update_ledger(cid, date, "투약", rules.med_content(form, time), "예정", key=row["key"],
                                       deadline=f"{date}T{time}:00+09:00", evidence_event_id=ev["id"],
                                       evidence_quote=self._event_text(ev), at=ts, source="teacher")
        withdrawn = [d for d in self.store.drafts(status="초안")
                     if d["kind"] == "의뢰서_요청" and d["ledger_id"] == row["id"]]
        for d in withdrawn:
            self.store.set_draft(d["id"], status="취소됨", decided_at=ts, decision_reason=f"서명된 의뢰서를 받음 ({ev['id']})")
        after = res["after"]
        return [Outcome(ev["id"], ts, RECORD, "med_form_confirmed",
                        f"선생님이 서명된 의뢰서 확인: {label(self.store, after)} · {row['content']} ({row['status']}) → "
                        f"{after['content']} (예정)", cid, date, "투약", row["id"],
                        {"source": "선생님 의뢰서 확인", "content": after["content"], "status": after["status"],
                         "deadline": after["deadline"], "before": row["content"], "before_status": row["status"],
                         "withdrawn": [d["id"] for d in withdrawn]})]

    def _on_teacher_edit(self, ev: dict, *_):
        """선생님 수동 수정 (폰의 할 일 목록에서 줄을 고치기·추가·삭제).

        선생님 말이 기준이다: 줄에 source='teacher'를 남기고, 나중에 메시지·에이전트가 다르게 바꾸려 하면
        덮어쓰지 않고 teacher_edit_conflict로 묻는다. 그래도 하지 않는 일은 그대로다:
        투약은 서명된 의뢰서 없이 확정하지 않고(guard_change), 의뢰서에서 옮긴 투약 내용을 바꾸면 보류한다."""
        ts, op = ev["ts"], ev.get("op", "update")
        child, date, item, key = ev["child"], ev["date"], ev["item"], ev.get("key", "default")
        cid = self.store.child_id(child)
        before = next((r for r in self.store.read_ledger(child=cid, date=date, item=item) if r["key"] == key), None)
        if op in ("update", "delete") and before is None:
            return [Outcome(ev["id"], ts, SILENCE, "teacher_action_no_row", "선생님 수정에 해당하는 장부 줄 없음", cid, date, item)]
        if op == "delete":
            content, status, deadline = before["content"], "취소됨", before["deadline"]
        else:
            content = (ev.get("content") or (before or {}).get("content") or "").strip()
            status = ev.get("status") or (before or {}).get("status") or "예정"
            deadline = ev["deadline"] if "deadline" in ev else (before or {}).get("deadline")
        if not content:
            return [Outcome(ev["id"], ts, PENDING, "teacher_edit_invalid", "내용이 비어 있어 장부에 쓰지 않았어요", cid, date, item)]
        if status == "완료":
            early = self._meeting_not_over(ev, cid, date, item, key)
            if early:
                return early
        code = why = None
        already_given = before is not None and before["status"] == status == "완료"
        if (item == "투약" and status != "취소됨" and not already_given
                and not (before and med_matches_form(self.store, before, content, deadline))):
            if status == "완료":   # 수정으로도 의뢰서 확인을 건너뛸 수 없다
                if before:
                    return [self._med_check_blocked(ev, before)]
                return [Outcome(ev["id"], ts, PENDING, "med_check_blocked", MED_CHECK_BLOCKED, cid, date, item)]
            changed = (before is None or before["status"] == "보류"
                       or (content, deadline) != (before["content"], before["deadline"]))
            g = guard_change(self.store, child_id=cid, date=date, item=item, content=content, status=status,
                             evidence_event_id=None)
            if g.code:
                content, status, code, why = g.content, g.status, g.code, g.reason
            elif changed and before is not None:
                # 서명된 의뢰서와 다른 약·용량·시각 → 선생님이 고쳐도 확정하지 않는다
                status, code = "보류", "med_manual_change_held"
                why = "투약 내용이 서명된 의뢰서와 달라져서 확정하지 않음 → 보류, 보호자에게 새 의뢰서 필요"
        res = self.store.update_ledger(cid, date, item, content, status, key=key, deadline=deadline,
                                       evidence_event_id=ev["id"], at=ts, source="teacher")
        row = res["after"]
        lb = label(self.store, row)
        b = res["before"] or {}
        details = {"source": "선생님 수동 수정", "op": op, "content": row["content"], "status": row["status"],
                   "deadline": row["deadline"], "before": b.get("content"), "before_status": b.get("status"),
                   "before_deadline": b.get("deadline")}
        if res["result"] == "no_change":
            if code and ev.get("status") not in (None, "보류"):   # 확정하려 했지만 그대로 보류
                return [Outcome(ev["id"], ts, PENDING, code, f"{why}: {lb}", cid, date, item, res["ledger_id"], details)]
            return [Outcome(ev["id"], ts, SILENCE, "ledger_unchanged", f"선생님 수정이지만 바뀐 것 없음: {lb}",
                            cid, date, item, res["ledger_id"], details)]
        verb = {"add": "추가", "delete": "삭제(취소)"}.get(op, "수정")
        change = (f"{row['content']} ({row['status']})" if not b else
                  f"{b.get('content')} ({b.get('status')}) → {row['content']} ({row['status']})")
        outs = [Outcome(ev["id"], ts, RECORD, f"teacher_manual_{'edit' if op == 'update' else op}",
                        f"선생님 수동 {verb}: {lb} · {change}", cid, date, item, res["ledger_id"], details)]
        if code:
            outs.append(Outcome(ev["id"], ts, PENDING, code, f"{why}: {lb}", cid, date, item, res["ledger_id"], details))
        return outs

    def _on_teacher_undo(self, ev: dict, *_):
        """선생님 되돌림 (실행 취소): 선생님이 한 체크·수정·삭제·승인·거절 하나를 그 전으로.

        - 장부 줄은 그 일 전 모습으로 돌린다 (그 일이 만든 줄이면 지운다). 그 뒤에 다른 일로 또 바뀐 줄이면
          조용히 덮어쓰지 않고 되돌리지 않는다 (undo_blocked).
        - 그 일로 생긴 초안이 아직 승인 대기면 회수한다 (예: 투약 체크 → 투약보고서 초안).
        - 거절은 되돌리면 다시 승인 대기로 돌아온다 ('다시 묻지 않음'도 풀린다).
        - 이미 보낸 것은 되돌릴 수 없다: 그렇다고 알리고, 받은 사람에게 보낼 정정 초안을 만든다 (승인 후 전송)."""
        ts, tgt = ev["ts"], ev["target"]
        tid, ttype = tgt["id"], tgt["type"]
        hist = self.store.history_of_event(tid)
        rows: dict[int, dict] = {}
        for h in hist:
            r = rows.setdefault(h["ledger_id"], {"before": h["before"], "after": h["after"]})
            r["after"] = h["after"]
        for lid, r in rows.items():   # 그 뒤로 또 바뀐 줄은 되돌리지 않는다
            cur = self.store.ledger_row(lid)
            want = r["after"]
            same = (cur is None and want is None) or (cur and want and all(
                cur[k] == want[k] for k in ("content", "status", "deadline")))
            if not same:
                lb = label(self.store, cur or want or r["before"])
                return [Outcome(ev["id"], ts, PENDING, "undo_blocked",
                                f"그 뒤로 또 바뀐 일이라 되돌리지 않았어요: {lb} (지금: {(cur or {}).get('content')})",
                                (cur or want)["child_id"], (cur or want)["date"], (cur or want)["item"], lid,
                                {"target": tid})]
        outs, restored, withdrawn, reopened, sent = [], [], [], [], []
        for lid, r in rows.items():
            res = self.store.restore_ledger(lid, r["before"], at=ts, event_id=ev["id"])
            row = res["before"] or {}
            restored.append({"ledger_id": lid, "label": label(self.store, row), "from": row.get("content"),
                             "from_status": row.get("status"),
                             "to": (r["before"] or {}).get("content"), "to_status": (r["before"] or {}).get("status")})
        for d in self.store.drafts():
            if d["event_id"] != tid:
                continue
            if d["status"] == "초안":
                self.store.set_draft(d["id"], status="취소됨", decided_at=ts, decision_reason=f"선생님 되돌림 ({ev['id']})")
                withdrawn.append(d)
            elif d["status"] in ("승인됨", "전송됨"):
                sent.append(d)
        if ttype == "teacher_med_form":   # 의뢰서를 받아서 거뒀던 요청 초안은 다시 승인 대기로
            for d in self.store.drafts(status="취소됨"):
                if d["kind"] == "의뢰서_요청" and (d["decision_reason"] or "").endswith(f"({tid})"):
                    self.store.set_draft(d["id"], status="초안", decided_at=None, decision_reason=None)
                    reopened.append(d)
        if ttype == "teacher_decision":
            d = self.store.draft(tgt["draft"]["id"])
            if d and d["status"] == "거절됨":
                self.store.set_draft(d["id"], status="초안", decided_at=None, decision_reason=None)
                reopened.append(d)
            elif d and d["status"] in ("승인됨", "전송됨"):
                sent.append(d)
        what = {"teacher_action": "체크", "teacher_med_form": "의뢰서 확인", "teacher_edit": {"add": "추가", "delete": "삭제"}.get(tgt.get("op"), "수정"),
                "teacher_decision": "승인" if tgt.get("decision") == "approve" else "거절"}.get(ttype, ttype)
        first = restored[0] if restored else None
        cid = (self.store.ledger_row(first["ledger_id"]) or {}).get("child_id") if first else None
        bits = [f"{x['label']} {x['from']}({x['from_status']}) → " +
                (f"{x['to']}({x['to_status']})" if x["to"] is not None else "줄 지움") for x in restored]
        bits += [f"{d['recipient']}에게 보낼 {d['kind']} 초안 회수" for d in withdrawn]
        bits += [f"{d['recipient']}에게 보낼 {d['kind']} 다시 승인 대기" for d in reopened]
        outs.append(Outcome(ev["id"], ts, RECORD, "teacher_undo",
                            f"선생님 되돌림 ({what}): " + (" · ".join(bits) or ("이미 보낸 것은 그대로예요" if sent else "바뀐 것 없음")),
                            cid, first and (self.store.ledger_row(first["ledger_id"]) or {}).get("date"), None,
                            first and first["ledger_id"],
                            {"target": tid, "target_type": ttype, "what": what, "restored": restored,
                             "withdrawn": [d["id"] for d in withdrawn], "reopened": [d["id"] for d in reopened]}))
        for d in sent:   # 보낸 것은 되돌릴 수 없다 → 정정 초안
            md = (d["date"] or ts[:10])[5:].replace("-", "/")
            name = self.store.child(d["child_id"])["name"] if d["child_id"] and d["child_id"] != CLASS_CHILD else ""
            text = (f"앞서 보내 드린 {md} {name} {d['kind'].replace('_', ' ')} 건은 선생님 착오로 잘못 보내 드렸어요. "
                    f"확인해서 다시 알려 드릴게요.").replace("  ", " ")
            nd = self.drafter.draft(recipient=d["recipient"], kind="안내", facts=text, child=d["child_id"],
                                    date=d["date"], event_id=ev["id"], at=ts)
            outs.append(Outcome(ev["id"], ts, PENDING, "undo_after_sent",
                                f"이미 보낸 것은 되돌릴 수 없어요: {d['recipient']}에게 보낸 {d['kind']} → 정정 안내 초안을 만들었어요",
                                d["child_id"], d["date"], None, d["ledger_id"],
                                {"target": tid, "sent_draft_id": d["id"]}))
            if nd.get("result") == "drafted":
                outs.append(self._draft_outcome(ev, nd))
        return outs

    def _draft_outcome(self, ev: dict, d: dict) -> Outcome:
        return draft_outcome(ev, d)

    def _on_teacher_decision(self, ev: dict, *_):
        """미리 적어 둔 선생님 결정(승인/거절). 대상 초안은 받는 사람·아이·종류로 찾는다."""
        ts, m = ev["ts"], ev.get("draft", {})
        cid = self.store.child_id(m["child"]) if m.get("child") else None
        cands = [d for d in self.store.drafts(status="초안")
                 if (not m.get("id") or d["id"] == int(m["id"]))   # 웹 화면의 승인/거절 버튼은 초안 id로 고른다
                 and (not m.get("recipient") or m["recipient"] in d["recipient"])
                 and (cid is None or d["child_id"] == cid) and (not m.get("kind") or d["kind"] == m["kind"])]
        if not cands:
            return [Outcome(ev["id"], ts, SILENCE, "no_pending_draft", f"결정할 승인 대기 초안 없음: {m}")]
        d = cands[-1]
        approve = ev["decision"] == "approve"
        if approve:
            try:
                self.outbox.approve(d["id"], ts, ev.get("content"))
            except BadDraftText as e:   # 선생님이 고친 문장이 검사에 걸림 → 승인하지 않고 그대로 대기
                return [Outcome(ev["id"], ts, PENDING, "teacher_edit_blocked", str(e), d["child_id"], d["date"], None,
                                d["ledger_id"], {"draft_id": d["id"], "edited": ev.get("content")})]
            outs = []
            after = self.store.draft(d["id"])
            if after["edited_from"]:
                outs.append(Outcome(ev["id"], ts, RECORD, "teacher_edited",
                                    f"선생님이 고쳐서 승인: {d['recipient']}에게 {d['kind']}",
                                    d["child_id"], d["date"], None, d["ledger_id"],
                                    {"draft_id": d["id"], "original": after["edited_from"], "edited": after["content"]}))
            outs.append(Outcome(ev["id"], ts, RECORD, "teacher_approved",
                                f"선생님 승인: {d['recipient']}에게 {d['kind']} (초안 {d['id']})",
                                d["child_id"], d["date"], None, d["ledger_id"], {"draft_id": d["id"]}))
            d = after
        else:
            self.outbox.reject(d["id"], ts, ev.get("reason"))
            outs = [Outcome(ev["id"], ts, RECORD, "teacher_refused",
                            f"선생님 거절 → 보내지 않음, 같은 건 다시 묻지 않음: {d['kind']} · 사유: {ev.get('reason') or '없음'}",
                            d["child_id"], d["date"], None, d["ledger_id"], {"draft_id": d["id"]})]
        if d["thread_id"] and self.agent is not None:
            return outs + self.agent.resume(ev, d["thread_id"])
        if approve:   # 코드가 만든 초안(투약보고서 등)은 여기서 바로 보낸다. 승인 검사는 Outbox가 한 번 더 한다
            try:
                r = self.outbox.send(d["id"], ts)
            except NotApproved as e:   # pragma: no cover - 위에서 승인했으므로 오지 않음
                return outs + [Outcome(ev["id"], ts, PENDING, "send_blocked_no_approval", str(e))]
            outs.append(Outcome(ev["id"], ts, RECORD, "sent" if r["result"] == "sent" else r["result"],
                                f"전송: {d['recipient']} ← {d['content']}", d["child_id"], d["date"], None,
                                d["ledger_id"], {"draft_id": d["id"]}))
        return outs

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

    # ------------------------------------------------------------------ 선생님 설정 · 반 기본값 (margin.prefs)
    SAFE_NOTE = "아이 안전 알림, 서명 없는 약 보류, 보호자 확인, 보내기 전 승인은 설정과 무관하게 그대로"

    def _on_teacher_prefs(self, ev: dict, *_):
        """알림 설정 바꾸기 (온보딩 포함). 바뀐 것을 결정 기록에 남긴다."""
        st, ts = self.store, ev["ts"]
        before = prefs.load(st)
        after = prefs.save(st, {**before, **(ev.get("prefs") or {})})
        diff = prefs.changes(before, after)
        first = after["onboarded"] and not before["onboarded"]
        details = {"before": before, "after": after, "changes": diff, "summary": prefs.describe(after)}
        if first:
            reason = "선생님 알림 설정 (처음): " + " / ".join(prefs.describe(after))
        elif diff:
            reason = "선생님 알림 설정 변경: " + " / ".join(diff)
        else:
            return [Outcome(ev["id"], ts, RECORD, "prefs_unchanged", "선생님 알림 설정 그대로", details=details)]
        return [Outcome(ev["id"], ts, RECORD, "prefs_changed", f"{reason} · {self.SAFE_NOTE}", details=details)]

    def _on_teacher_baseline(self, ev: dict, *_):
        """반 기본값 (등록 보호자, 알레르기, 정기 투약, 하원 시각): 확인하거나 고친다. 바뀐 것을 결정 기록에 남긴다."""
        st, ts = self.store, ev["ts"]
        if ev.get("confirm"):
            kids = st.children()
            base = [st.baseline(c["id"]) for c in kids]
            times: dict[str, int] = {}
            for b in base:
                times[b["pickup_time"]] = times.get(b["pickup_time"], 0) + 1
            reason = (f"반 기본값 확인 (선생님): 아이 {len(kids)}명 · 하원 보호자 "
                      f"{sum(g['can_pickup'] for b in base for g in b['guardians'])}명 · "
                      f"알레르기 {sum(bool(b['allergies']) for b in base)}명 · "
                      f"정기 투약 {sum(len(b['regular_meds']) for b in base)}건 · 하원 시각 "
                      + ", ".join(f"{t} {n}명" for t, n in sorted(times.items())))
            return [Outcome(ev["id"], ts, RECORD, "baseline_confirmed", reason, details={"children": len(kids)})]
        cid = st.child_id(ev["child"])
        before = st.baseline(cid)
        after = st.set_baseline(cid, **{k: ev[k] for k in ("pickup_time", "guardians", "allergies", "regular_meds")
                                        if k in ev})
        diff = prefs.baseline_changes(before, after)
        details = {"before": before, "after": after, "changes": diff}
        if not diff:
            return [Outcome(ev["id"], ts, RECORD, "baseline_unchanged", f"반 기본값 그대로: {after['name']}",
                            cid, details=details)]
        return [Outcome(ev["id"], ts, RECORD, "baseline_changed",
                        f"반 기본값 변경 (선생님): {after['name']} · " + " / ".join(diff), cid, details=details)]

    def _digest(self, ev: dict) -> list[Outcome]:
        """설정 때문에 미뤄 둔 알림이 그 시각을 지나면 '모아 보기' 알림 하나로."""
        st, ts = self.store, ev["ts"]
        due = prefs.due(st, ts)
        if not due:
            return []
        lines = [prefs.item_line(st, d) for d in due]
        slot = min(d["details"]["route"]["deliver_at"] for d in due)
        items = [{"decision_id": d["id"], "child_id": d["child_id"], "item": d["item"], "ts": d["ts"],
                  "line": line, "why": d["details"]["route"]["why"]} for d, line in zip(due, lines)]
        return [Outcome(ev["id"], ts, ALERT, "digest", f"모아 보기 ({slot[11:16]}) · {len(due)}건: " + " / ".join(lines),
                        date=ts[:10], details={"decision_ids": [d["id"] for d in due], "slot": slot,
                                               "lines": lines, "items": items})]

    # ------------------------------------------------------------------ 교사회의 인수인계 (margin.handover)
    def _handover(self, ev: dict, outs: list[Outcome]) -> list[Outcome]:
        """원장님 공지 한 줄(반 전체 일반업무 '교사회의')로 메모 초안, 회의 중 알림 담당, 복귀 요약이 바뀐다. LLM 없음."""
        ts, st = ev["ts"], self.store
        for o in outs:   # 공지가 장부에 들어온 순간: 무엇을 해 둘지 한 줄 덧붙인다
            if o.action == ALERT and o.child_id == CLASS_CHILD and o.item == "일반업무" and o.ledger_id:
                for m in handover.meetings(st, o.date):
                    if m.ledger_id == o.ledger_id:
                        o.reason += (f" · {m.date[5:7]}/{m.date[8:10]} {handover.minus(m.start, handover.LEAD_MIN)[11:16]}에 "
                                     f"{m.short}께 드릴 인수인계 메모 초안을 만들어 둘게요")

        m = handover.meeting_at(st, ts)
        if m:   # 회의 중: 급한 알림은 대신 봐 주시는 선생님 담당, 나머지는 끝나고 모아서
            for o in outs:
                if o.action != ALERT:
                    continue
                original = o.reason
                if handover.is_urgent(o):
                    o.reason = f"{m.short}께 바로 알림 (교사회의 중) · {original}"
                    o.details = {**(o.details or {}), "handover": {"to": m.covering, "urgent": True, "original": original}}
                else:
                    o.reason = f"교사회의 중이라 {m.end[11:16]} 복귀 요약에 모아 드림 · {original}"
                    o.details = {**(o.details or {}), "handover": {"deferred": True, "original": original}}

        extra: list[Outcome] = []
        for m in handover.meetings(st, ts[:10]):
            drafted = [d for d in st.drafts() if d["kind"] == handover.MEMO_KIND and d["ledger_id"] == m.ledger_id]
            if handover.minus(m.start, handover.LEAD_MIN) <= ts < m.end and not drafted:
                d = self.drafter.draft(recipient=m.covering, kind=handover.MEMO_KIND, facts=handover.memo(st, m),
                                       ledger_id=m.ledger_id, event_id=ev["id"], at=ts)
                if d["result"] == "drafted":
                    dr = d["draft"]
                    extra.append(Outcome(ev["id"], ts, ALERT, "handover_memo_drafted",
                                         f"인수인계 메모 초안 ({m.span} 교사회의, {m.short}께): {handover.memo_counts(st, m)} "
                                         f"→ 선생님이 승인하면 보내요", CLASS_CHILD, m.date, "일반업무", m.ledger_id,
                                         {"draft_id": dr["id"], "memo": dr["content"], "to": m.covering}))
                else:
                    extra.append(draft_outcome(ev, d))
            done = any(x["ledger_id"] == m.ledger_id for x in st.decisions(reason_code="handover_return"))
            if ts >= m.end and not done:
                head, secs = handover.return_summary(st, m)
                lines = [(k, [teacher_text(x, st) for x in v]) for k, v in secs]
                extra.append(Outcome(ev["id"], ts, ALERT, "handover_return",
                                     f"{head}\n{handover.render(lines)}", CLASS_CHILD, m.date, "일반업무",
                                     m.ledger_id, {"head": head, "sections": lines}))
        return outs + extra

    def _label(self, row: dict) -> str:
        return label(self.store, row)
