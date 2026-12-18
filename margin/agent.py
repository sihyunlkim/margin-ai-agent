"""2단계: LangChain Deep Agents로 만든 메인 에이전트 + 정정 분석가 서브에이전트.

    코드 필터(관계자, 중복)를 통과한 관계자 메시지 하나마다 메인 에이전트가 깨어난다.

    메인 에이전트 (Claude Opus 5.5)
      write_todos       이 이벤트 처리 계획
      interpret_message 구조화 출력 LLM 호출 → {아이, 항목, 변경, 확실도, 원문 인용}
      read_ledger / read_message / search_decisions   읽기
      update_ledger     장부 반영. 바뀐 게 없으면 'no_change' (= 침묵). 쓰기 직전에 '하지 않는 일' 가드
      draft_message     초안 (투약보고서는 코드가 고정 양식으로). 거절한 건은 다시 만들지 않음
      send_message      interrupt_on으로 선생님 승인 전에는 실행되지 않음. 안에서도 승인 기록 검사
      task → correction-analyst   번복·정정(결석 → 지각 등)의 연쇄 분석

    서브에이전트 correction-analyst (하나뿐, 읽기 전용)
      read_ledger, read_message, search_decisions 로 이전 결정을 탐색하고
      결정별 cancel / restore / reconfirm / keep 권고와 인용을 돌려준다. 장부 반영은 메인 에이전트가 한다.
      따로 떼는 이유: 메인 에이전트가 자기 결정을 지키려는 편향을 줄이고, LangSmith에서 이름 붙은 구간으로 보인다.

LangSmith 추적은 환경 변수(LANGSMITH_TRACING=true, LANGSMITH_API_KEY, LANGSMITH_PROJECT)로 켠다.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field

from .drafts import KINDS, Drafter, NotApproved, Outbox, refusal_reason
from .guards import guard_change
from .interpret import MessageInterpreter
from . import rules
from .pipeline import (ALERT, PENDING, RECORD, SILENCE, Outcome, draft_outcome, guardian_conflict,
                       hold_other_guardian_pickup, ledger_outcome)
from .store import ITEMS, STATUSES, EvidenceError, Store

ANALYST_NAME = "correction-analyst"

# 가드 코드 → 코드가 정해 둔 후속 초안 종류
GUARD_FOLLOWUP = {"med_unsigned_held": "의뢰서_요청", "allergy_unverified_held": "원재료_확인"}


def refused_outcome(ev: dict, refused: dict, ledger_id: int | None) -> Outcome:
    """'거절한 건을 다시 묻지 않음' 침묵. LLM 경로와 무관하게 같은 문장·같은 코드."""
    return Outcome(ev["id"], ev["ts"], SILENCE, "refused_before", f"다시 묻지 않음: {refusal_reason(refused)}",
                   refused.get("child_id"), refused.get("date"), None, ledger_id or refused.get("ledger_id"),
                   {"refused_draft_id": refused["id"], "kind": refused["kind"]})


# ---------------------------------------------------------------------- 정정 분석가 출력
class Recommendation(BaseModel):
    ledger_id: int = Field(description="권고 대상 장부 줄 id")
    item: str
    key: str = "default"
    action: Literal["cancel", "restore", "reconfirm", "keep"] = Field(
        description="cancel=취소, restore=이전 상태로 되살림(아직 상대에게 안 보낸 것만), "
                    "reconfirm=상대에게 이미 보낸 일이라 재준비 확인 요청, keep=그대로")
    new_status: str | None = Field(None, description="restore일 때 되돌릴 상태")
    new_content: str | None = Field(None, description="반영할 내용. cancel/reconfirm은 지금 내용 그대로, restore는 취소 직전 내용")
    notify: str | None = Field(None, description="알려야 할 상대 (예: 조리실). 상대에게 이미 확정·전송된 일만")
    reason: str
    evidence_quote: str = Field(description="새 메시지 원문에서 글자 그대로 옮긴 근거")
    prior_quote: str | None = Field(None, description="이전 결정의 근거 원문")


class CorrectionAnalysis(BaseModel):
    event_id: str
    child: str
    date: str
    recommendations: list[Recommendation]
    unclear_points: list[str] = Field(default_factory=list, description="원문만으로 판단이 안 되는 점 (선생님 확인 대상)")


MAIN_PROMPT = """너는 Margin이다. 어린이집 만 2세반 담임 선생님 대신 아이별 하루 장부를 지킨다.
이벤트마다 질문은 하나다: "이 메시지 때문에 장부가 바뀌나?" 바뀌면 처리하고, 안 바뀌면 아무것도 하지 않는다(침묵).

순서
1. write_todos로 이 이벤트를 처리할 계획을 짧게 세운다.
2. interpret_message(event_id)로 해석한다. changes가 비었거나 result가 pending이면 거기서 끝낸다.
3. 각 change를 update_ledger로 반영한다. evidence_event_id는 이 이벤트, evidence_quote는 change의 quote 그대로,
   deadline은 change에 있으면 그대로. result가 no_change면 그 건은 침묵이다.
4. 바뀐 change가 출석(결석, 지각, 등원)이거나 is_correction이면 같은 아이·날짜의 다른 일(대체식, 투약, 하원)에
   연쇄가 생긴다. 직접 판단하지 말고 task 도구로 correction-analyst에게 맡긴다.
   description에 JSON으로 {"event_id", "child", "date", "new"}를 적는다.
5. 분석 결과의 권고마다 update_ledger(cascade=true, why=권고의 reason, evidence_quote=권고의 evidence_quote)를 부른다.
   - cancel: content=권고의 new_content(지금 내용 그대로), status="취소됨". 결과가 reconfirm_required면 상대에게 이미 확정된 일이므로
     draft_message(recipient=권고의 notify, kind="조리실_취소", ledger_id, apply_status="취소됨")를 만든다.
   - restore: new_status, new_content로 되돌린다.
   - reconfirm: content=권고의 new_content(지금 내용 그대로), status="보류". notify가 있으면
     draft_message(recipient=notify, kind="조리실_재준비", ledger_id, apply_status="전송됨").
   - keep: 아무것도 하지 않는다.
6. update_ledger 결과에 guard가 있으면 코드가 보류시킨 것이다.
   - med_unsigned_held: 보낸 보호자에게 draft_message(kind="의뢰서_요청")
   - allergy_unverified_held: 조리실에 draft_message(kind="원재료_확인")
   - result가 held_other_guardian이면 다른 아이 보호자의 하원 요청이다. 코드가 확인 초안까지 만들었으니 더 하지 않는다.
7. 초안이 만들어지면(result=drafted) send_message(draft_id)를 하나씩 부른다. 선생님 승인 전에는 실행되지 않는다.
   skipped_refused_before면 선생님이 이미 거절한 건이니 다시 묻지 않는다.
   update_ledger 결과에 refused_before가 있으면 그 초안은 만들지 않는다 (코드가 이미 '다시 묻지 않음'을 기록했다).

선생님에게 보이는 문장(why, facts, 마지막 요약)에는 내부 이름과 번호(ledger_id, draft_id, 이벤트 id)를 쓰지 않는다.
하지 않는 일: 승인 없이 보내지 않는다. 알레르기를 추측하지 않는다. 거절한 건을 다시 묻지 않는다.
서명된 투약의뢰서 없이 투약을 확정하지 않는다. 장부와 초안에는 원문에 있는 사실만 쓴다.
끝나면 한두 문장으로 무엇을 했는지, 또는 왜 침묵했는지 적는다."""

ANALYST_PROMPT = """너는 정정 분석가(correction-analyst)다. 새 메시지가 이미 내려진 결정 중 무엇을 바꾸는지 찾는다.
메인 에이전트가 내린 결정을 지키려 하지 말고 새 메시지 기준으로 다시 본다. 너는 읽기만 한다. 장부를 고치거나 보내지 않는다.

1. read_ledger(아이, 날짜)로 그날 장부를 읽는다. 출석 줄은 메인 에이전트가 이미 새 메시지대로 고쳤다.
2. search_decisions(child=아이)로 결정 기록, 장부 변경 이력, 보낸 스냅샷(sent_snapshots), 초안(승인·거절)을 찾는다.
3. read_message로 새 메시지와 이전 결정의 근거 원문을 확인한다. 관련된 결정이 더 보이면 더 찾아본다.
4. 출석 줄을 뺀 그날의 모든 줄에 권고를 하나씩 낸다.
   - 결석이면: 끝나지 않은 일은 cancel. 상대에게 이미 확정·전송된 일(상태 확인됨/전송됨, 예: 조리실 대체식)은 notify=상대.
   - 결석 번복(지각, 등원)이면: 취소됨인 일 중 취소를 이미 상대에게 보낸 것(sent_snapshots에 그 ledger_id가 있음)은
     reconfirm + notify=상대. 아직 안 보낸 취소는 restore(취소 직전 상태와 내용으로).
     투약은 도착 예정 시각이 투약 시각보다 늦으면 reconfirm하고 unclear_points에 적는다.
   - 영향이 없으면 keep.
5. evidence_quote는 새 메시지 원문에서 글자 그대로, prior_quote는 이전 결정의 근거 원문 그대로 옮긴다.
6. 원문만으로 판단이 안 되면 추측하지 말고 unclear_points에 적는다.
7. reason은 선생님이 그대로 읽는 문장이다. 쉬운 한국어 한두 문장으로 쓰고 내부 이름과 번호
   (sent_snapshots, ledger_id, draft_id, 이벤트 id e10 같은 것)는 쓰지 않는다. 시각과 사람으로 말한다
   (예: "08:20에 조리실에 취소를 이미 보냈으므로"). 근거는 evidence_quote, prior_quote에 따로 적는다."""


# ---------------------------------------------------------------------- 실행 상태
@dataclass
class Session:
    """지금 처리 중인 이벤트와, 도구 호출이 남긴 결정 기록."""
    event: dict | None = None
    contact: dict | None = None
    outcomes: list[Outcome] = field(default_factory=list)
    interpreted: list | None = None

    def begin(self, event: dict, contact: dict | None) -> None:
        self.event, self.contact, self.outcomes, self.interpreted = event, contact, [], None

    @property
    def now(self) -> str:
        return self.event["ts"]

    @property
    def sender(self) -> str | None:
        return self.contact["name"] if self.contact else None


def _j(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)


def make_agent_tools(store: Store, session: Session, interpreter: MessageInterpreter, drafter: Drafter,
                     outbox: Outbox) -> dict[str, Any]:
    """에이전트 도구. 모두 JSON 문자열을 돌려준다. 장부 쓰기·전송은 코드 가드를 거친다."""

    def read_ledger(child: str, date: str) -> str:
        """아이(이름 또는 id)의 그날 장부 줄(출석/투약/대체식/하원/일반업무)을 돌려준다. 반 전체 항목은 child='_class'."""
        try:
            return _j(store.read_ledger(child=child, date=date))
        except KeyError as e:
            return _j({"error": str(e)})

    def read_message(event_id: str) -> str:
        """원문 이벤트(채널, 보낸 사람, 시각, 본문)를 그대로 돌려준다."""
        ev = store.read_message(event_id)
        return _j(ev or {"error": f"없는 이벤트: {event_id}"})

    def search_decisions(child: str | None = None, since: str | None = None, item: str | None = None) -> str:
        """이전 결정(알림·침묵·보류 기록), 장부 변경 이력, 보낸 스냅샷, 초안(승인·거절)을 찾는다. 읽기 전용."""
        from .tools import make_tools
        try:
            return _j(make_tools(store).search_decisions(child=child, since=since, item=item))
        except KeyError as e:
            return _j({"error": str(e)})

    def interpret_message(event_id: str) -> str:
        """관계자 메시지를 장부 변경 목록으로 해석한다 (구조화 출력 LLM 호출).
        각 변경: child, date, item, key, content, status, certainty(확실|불확실), quote(원문 인용), is_correction.
        하원 인계자는 코드가 등록 보호자와 대조해 content와 deadline을 채운다."""
        ev = store.read_message(event_id)
        if ev is None:
            return _j({"result": "error", "error": f"없는 이벤트: {event_id}"})
        changes = interpreter.interpret(ev["raw"], store)
        session.interpreted = changes
        if changes is None:
            session.outcomes.append(Outcome(event_id, session.now, PENDING, "needs_interpretation",
                                            f"관계자({session.sender}) 메시지. 해석기를 쓸 수 없음(API 키 없음) → 대기"))
            return _j({"result": "pending", "reason": "해석기를 쓸 수 없음"})
        return _j({"result": "ok", "event_id": event_id, "changes": changes})

    def update_ledger(child: str, date: str, item: str, content: str, status: str, evidence_event_id: str,
                      evidence_quote: str, key: str = "default", deadline: str | None = None, why: str = "",
                      cascade: bool = False) -> str:
        """장부 한 줄을 고친다. 근거 인용은 원문에 글자 그대로 있어야 한다.
        result: created | updated | no_change(= 침묵) | reconfirm_required(이미 상대에게 확정·전송된 일이 바뀜 → 보류).
        cascade=true는 연쇄 반영(why에 이유). 쓰기 직전에 코드 가드가 투약·알레르기 규칙을 강제하며,
        가드가 바꾸면 결과의 guard에 이유 코드가 온다. result=teacher_conflict면 선생님이 직접 고친 줄이라
        바꾸지 않았다는 뜻이다 (코드가 선생님께 확인 요청을 남긴다). 다시 쓰려 하지 말 것."""
        ev = session.event
        if item not in ITEMS or status not in STATUSES:
            return _j({"result": "error", "error": f"item은 {ITEMS}, status는 {STATUSES} 중 하나"})
        try:
            cid = store.child_id(child)
        except KeyError as e:
            return _j({"result": "error", "error": str(e)})
        if item == "하원" and rules.other_childs_guardian(store, session.contact, cid):
            outs = hold_other_guardian_pickup(store, drafter, ev, session.contact, cid, date, status)
            session.outcomes.extend(outs)
            return _j({"result": "held_other_guardian", "ledger_id": outs[0].ledger_id, "guard": outs[0].reason_code,
                       "cascade": cascade, "instruction": "보낸 사람은 이 아이의 등록 보호자가 아니다. 코드가 보류하고 "
                       "등록 보호자 확인 초안까지 만들었다. 이 건은 더 쓰거나 초안을 만들지 않는다."})
        existing = store.read_ledger(child=cid, date=date, item=item)
        existing = next((r for r in existing if r["key"] == key), None)
        if deadline is None and existing:
            deadline = existing["deadline"]   # 연쇄 반영에서 기한을 잃지 않게
        g = guard_change(store, child_id=cid, date=date, item=item, content=content, status=status,
                         evidence_event_id=evidence_event_id)
        try:
            res = store.update_ledger(cid, date, item, g.content, g.status, key=key, deadline=deadline,
                                      evidence_event_id=evidence_event_id, evidence_quote=evidence_quote,
                                      at=session.now)
        except EvidenceError as e:
            session.outcomes.append(Outcome(ev["id"], session.now, PENDING, "evidence_not_verbatim",
                                            f"근거 인용 검증 실패 → 반영 보류: {e}", cid, date, item))
            return _j({"result": "error", "error": str(e)})
        flags = next((c for c in (session.interpreted or [])
                      if store.child(c.get("child", "")) and store.child_id(c["child"]) == cid
                      and c.get("item") == item), {}) if not cascade else {}
        ch = {**flags, "item": item, "quote": evidence_quote}
        session.outcomes.append(ledger_outcome(store, ev["id"], session.now, ch, res, ALERT, session.sender,
                                               g.code, g.reason, cascade_why=(why or "연쇄") if cascade else None))
        conflict = None if cascade else guardian_conflict(store, ev["id"], session.now, res)
        if conflict:   # 다른 보호자의 엇갈린 말: 따르기만 하지 않고 선생님께 알린다
            session.outcomes.append(conflict)
        if res["result"] == "teacher_conflict":   # 줄이 그대로이니 가드의 후속 초안(의뢰서 요청 등)도 필요 없다
            g.code = None
        out = {"result": res["result"], "ledger_id": res["ledger_id"], "row": res["after"],
               "before": res["before"], "guard": g.code, "cascade": cascade}
        # 가드가 보류시킨 일의 후속 초안(의뢰서 요청·원재료 확인)을 선생님이 이미 거절했으면,
        # LLM이 draft_message를 부르든 안 부르든 코드가 '다시 묻지 않음' 침묵을 남긴다 (하지 않는 일).
        follow = GUARD_FOLLOWUP.get(g.code or "")
        if follow and res["result"] != "no_change":
            r = drafter.refused(kind=follow, ledger_id=res["ledger_id"])
            if r:
                session.outcomes.append(refused_outcome(ev, r, res["ledger_id"]))
                out["refused_before"] = {"kind": follow, "reason": refusal_reason(r),
                                         "instruction": "선생님이 이미 거절한 건이다. 초안을 만들지 말고 다시 묻지 않는다."}
        return _j(out)

    def draft_message(recipient: str, kind: str, facts: str, child: str | None = None, date: str | None = None,
                      ledger_id: int | None = None, apply_status: str | None = None) -> str:
        """보낼 문장 초안을 만든다 (아직 보내지 않음). kind: 투약보고서|조리실_취소|조리실_재준비|의뢰서_요청|원재료_확인|안내.
        facts에는 확정된 사실만 쓴다. 투약보고서는 코드가 고정 양식으로 채운다.
        apply_status는 전송 후 장부 줄(ledger_id)에 줄 상태. 선생님이 같은 건을 거절했으면 skipped_refused_before."""
        d = drafter.draft(recipient=recipient, kind=kind, facts=facts, child=child, date=date, ledger_id=ledger_id,
                          apply_status=apply_status, event_id=session.event["id"], at=session.now,
                          given_at=session.now)
        already = d["result"] == "skipped_refused_before" and any(
            o.reason_code == "refused_before" and o.details.get("refused_draft_id") == d["refused_draft_id"]
            for o in session.outcomes)
        if not already:   # update_ledger가 이미 같은 거절을 기록했으면 한 번만
            o = draft_outcome(session.event, d)
            if d["result"] == "skipped_refused_before":
                o = refused_outcome(session.event, store.draft(d["refused_draft_id"]), ledger_id)
            session.outcomes.append(o)
        return _j(d)

    def send_message(draft_id: int) -> str:
        """초안을 보낸다. 선생님 승인 후에만 실행된다. 보낸 스냅샷을 남기고 같은 내용은 다시 보내지 않는다."""
        ev = session.event
        try:
            r = outbox.send(int(draft_id), session.now)
        except NotApproved as e:
            session.outcomes.append(Outcome(ev["id"], session.now, PENDING, "send_blocked_no_approval", str(e)))
            return _j({"result": "blocked", "error": str(e)})
        d = r.get("draft") or {}
        if r["result"] in ("sent", "already_sent_same"):
            session.outcomes.append(Outcome(
                ev["id"], session.now, RECORD if r["result"] == "sent" else SILENCE, r["result"],
                f"전송: {d.get('recipient')} ← {d.get('content')}" if r["result"] == "sent"
                else f"같은 내용을 이미 보냄: {d.get('recipient')}",
                d.get("child_id"), d.get("date"), None, d.get("ledger_id"), {"draft_id": d.get("id")}))
        return _j(r)

    return {f.__name__: f for f in (read_ledger, read_message, search_decisions, interpret_message,
                                    update_ledger, draft_message, send_message)}


def _disable_default_subagent(model) -> None:
    """정정 분석가 하나만 두기 위해 기본 general-purpose 서브에이전트를 끄고, 파일 쓰기 도구를 뺀다."""
    from deepagents import GeneralPurposeSubagentProfile, HarnessProfile, register_harness_profile
    from deepagents._models import get_model_identifier, get_model_provider
    provider, ident = get_model_provider(model), get_model_identifier(model)
    if not (provider and ident):
        raise ValueError("모델의 provider/식별자를 알 수 없어 하네스 프로필을 등록할 수 없음")
    register_harness_profile(f"{provider}:{ident}", HarnessProfile(
        general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        excluded_tools=frozenset({"write_file", "edit_file", "delete", "execute", "glob", "grep", "ls"}),
    ))


def _send_description(store: Store):
    def describe(tool_call, state, runtime) -> str:
        d = store.draft(tool_call["args"].get("draft_id", 0)) or {}
        return f"선생님 승인 필요 · 받는 사람: {d.get('recipient')} · 종류: {d.get('kind')}\n{d.get('content')}"
    return describe


# 프롬프트 캐싱: create_deep_agent가 메인 에이전트와 정정 분석가 모두에 AnthropicPromptCachingMiddleware를 붙인다.
# 도구 정의 마지막, 시스템 프롬프트 마지막, 대화 끝(top-level)에 중단점 3개 → 이벤트가 바뀌어도 도구+시스템 프롬프트는
# 캐시에서 읽고, 한 이벤트 안의 도구 반복은 앞부분 대화를 캐시에서 읽는다. 시스템 프롬프트에 시각·id 같은 바뀌는 값을
# 넣지 않는 것이 조건이다 (이벤트 정보는 사람 메시지로만 넣는다). tests/test_speed.py가 요청 모양을 고정한다.


def build_agent(store: Store, session: Session, *, main_model, analyst_model, interpreter: MessageInterpreter,
                drafter: Drafter, outbox: Outbox, checkpointer=None, tools: dict[str, Any] | None = None):
    from deepagents import create_deep_agent
    from langchain.agents.middleware import TodoListMiddleware
    from langgraph.checkpoint.memory import InMemorySaver

    tools = tools or make_agent_tools(store, session, interpreter, drafter, outbox)
    for m in {id(main_model): main_model, id(analyst_model): analyst_model}.values():
        _disable_default_subagent(m)
    return create_deep_agent(
        model=main_model,
        tools=[tools[n] for n in MAIN_TOOLS],
        system_prompt=MAIN_PROMPT,
        middleware=[TodoListMiddleware()],
        subagents=[analyst_spec(tools, analyst_model)],
        interrupt_on={"send_message": {"allowed_decisions": ["approve", "reject"],
                                       "description": _send_description(store)}},
        checkpointer=checkpointer or InMemorySaver(),
        name="margin",
    )


MAIN_TOOLS = ("interpret_message", "read_ledger", "read_message", "search_decisions", "update_ledger",
              "draft_message", "send_message")
ANALYST_TOOLS = ("read_ledger", "read_message", "search_decisions")   # 읽기 전용


def analyst_spec(tools: dict[str, Any], model) -> dict:
    return {
        "name": ANALYST_NAME,
        "description": ("번복·정정 메시지(결석 → 지각, 결석 연락, 정정 공지 등)가 오면 같은 아이·날짜의 이전 결정을 "
                        "탐색해 결정별 cancel/restore/reconfirm/keep 권고와 원문 인용을 돌려준다. 읽기 전용."),
        "system_prompt": ANALYST_PROMPT,
        "tools": [tools[n] for n in ANALYST_TOOLS],
        "model": model,
        "response_format": CorrectionAnalysis,
    }


class AgentRunner:
    """Pipeline이 이벤트마다 부르는 진입점. 승인 대기(interrupt)는 선생님 결정 이벤트로 이어서 실행한다."""

    def __init__(self, store: Store, *, main_model, analyst_model, interpreter: MessageInterpreter,
                 writer=None, recursion_limit: int = 80):
        self.store = store
        self.session = Session()
        self.interpreter = interpreter
        self.drafter = Drafter(store, writer)
        self.outbox = Outbox(store)
        self.recursion_limit = recursion_limit
        self.tools = make_agent_tools(store, self.session, interpreter, self.drafter, self.outbox)
        self.graph = build_agent(store, self.session, main_model=main_model, analyst_model=analyst_model,
                                 interpreter=interpreter, drafter=self.drafter, outbox=self.outbox, tools=self.tools)
        self.pending: dict[str, list[int]] = {}   # thread → 승인 대기 초안 id (interrupt 순서대로)
        self.callbacks: list = []   # 추가 콜백 (웹 데모가 도구 호출 과정을 화면에 그릴 때 쓴다)

    def _config(self, thread: str, ev: dict) -> dict:
        # max_concurrency=1: 병렬 도구 호출도 순서대로 실행 → 장부 쓰기와 결정 기록 순서가 재현 가능
        return {"configurable": {"thread_id": thread}, "recursion_limit": self.recursion_limit, "max_concurrency": 1,
                "run_name": f"margin-agent:{ev['id']}", "tags": ["margin", "agent", ev["type"]],
                "metadata": {"event_id": ev["id"], "thread": thread, "ts": ev["ts"],
                             "sender": self.session.sender},
                **({"callbacks": list(self.callbacks)} if self.callbacks else {})}

    def _prompt(self, ev: dict, contact: dict) -> str:
        child = self.store.child(contact["child_id"]) if contact.get("child_id") else None
        return ("새 이벤트가 코드 필터(관계자 확인, 중복 검사)를 통과했다. 처리하라.\n" + json.dumps({
            "event_id": ev["id"], "ts": ev["ts"], "channel": ev.get("channel"),
            "sender": {"name": contact["name"], "role": contact["role"], "child": child["name"] if child else None},
            "text": ev.get("text"),
        } | self._open_question(ev, contact), ensure_ascii=False, indent=1))

    def _open_question(self, ev: dict, contact: dict) -> dict:
        """이 보호자에게 열려 있는 하원 확인 질문. 짧은 답('네', '보내지 마세요')을 질문과 이어서 읽게 함께 준다."""
        from .rules import open_pickup_question
        ask = open_pickup_question(self.store, contact, (ev.get("ts") or "")[:10])
        if ask is None:
            return {}
        row, d = ask
        return {"open_question": {
            "kind": "하원_확인", "ledger_id": row["id"], "held_row": row["content"], "asked": d["content"],
            "note": "이 메시지는 위 질문에 대한 답일 수 있다. 허락이면 하원 줄을 '확인됨'(인계), 거절이면 '거절됨'(인계 안 함)으로 "
                    "바꾸고, 판단이 안 서면 보류로 두고 선생님께 알린다. 무관한 메시지로 넘기지 않는다."}}

    def handle(self, ev: dict, contact: dict) -> list[Outcome]:
        from langchain_core.messages import HumanMessage
        self.session.begin(ev, contact)
        result, error = self._invoke({"messages": [HumanMessage(self._prompt(ev, contact))]}, ev)
        if not result.get("__interrupt__"):
            self._apply_missed_changes(ev)
        missed = None if error else self._missed_cascade(result)
        if missed:   # 출석이 바뀌었는데 정정 분석가를 부르지 않고 끝냄 → 같은 thread에서 한 번 더 시킨다
            result, error = self._invoke({"messages": [HumanMessage(self._cascade_nudge(ev, missed))]}, ev)
        att = self._attendance_change()
        if att and not result.get("__interrupt__") and not self._cascade_done(result):
            # 정정 분석가가 실패(API 거절, 오류)했거나 결과 없이 끝남 → 연쇄를 조용히 건너뛰지 않고 코드 규칙으로 처리
            self._code_cascade(ev, att, error or self._analyst_error(result))
        outs = self._finish(ev["id"], result)
        if not outs:
            final = result["messages"][-1].content if result.get("messages") else ""
            if self.session.interpreted == []:
                outs = [Outcome(ev["id"], ev["ts"], SILENCE, "no_ledger_content",
                                f"관계자({contact['name']}) 메시지지만 장부와 관련된 내용 없음 (인사·감사 등)")]
            else:
                outs = [Outcome(ev["id"], ev["ts"], SILENCE, "agent_no_action",
                                f"에이전트 판단: 장부 변화 없음 · {str(final)[:120]}")]
        return outs

    def _invoke(self, payload, ev: dict) -> tuple[dict, str | None]:
        """그래프 실행. 실패해도(모델 거절·API 오류) 여기까지 쌓인 결정은 남기고, 이유를 돌려준다."""
        try:
            return self.graph.invoke(payload, self._config(ev["id"], ev)), None
        except Exception as e:   # noqa: BLE001 - 어떤 실패든 선생님 화면과 코드 안전망으로 넘긴다
            reason = f"{type(e).__name__}: {str(e)[:200]}"
            self.session.outcomes.append(Outcome(ev["id"], ev["ts"], PENDING, "agent_error",
                                                 f"에이전트 실행 중 오류 → 코드가 할 수 있는 일은 이어서 처리: {reason}"))
            return {}, reason

    def _attendance_change(self) -> Outcome | None:
        return next((o for o in self.session.outcomes
                     if o.item == "출석" and o.action == ALERT and not o.details.get("cascade")
                     and o.reason_code in ("ledger_changed", "reconfirm_required")), None)

    def _cascade_done(self, result: dict) -> bool:
        """정정 분석가가 결과를 돌려줬거나, 연쇄 반영이 하나라도 있으면 끝난 것으로 본다."""
        if any(o.details.get("cascade") or o.reason_code == "cascade_fallback" for o in self.session.outcomes):
            return True
        return self._analyst_error(result) is None and any(
            getattr(m, "type", "") == "tool" and getattr(m, "name", "") == "task" for m in result.get("messages", []))

    @staticmethod
    def _analyst_error(result: dict) -> str | None:
        """task(정정 분석가) 결과가 오류면 그 내용. 부르지 않았으면 '결과 없음'."""
        tms = [m for m in result.get("messages", []) if getattr(m, "type", "") == "tool" and getattr(m, "name", "") == "task"]
        if not tms:
            return "정정 분석가 결과 없음"
        last = tms[-1]
        text = str(last.content)
        if getattr(last, "status", "success") == "error" or text.lstrip().lower().startswith("error") \
                or "refusal" in text.lower():
            return text[:200]
        return None

    def _code_cascade(self, ev: dict, att: Outcome, why: str | None) -> None:
        """정정 분석가 절차를 코드로 (offline.recommend). 권고 반영과 초안은 에이전트와 같은 도구를 쓴다.
        초안은 승인 대기에 올라가고, 승인되면 파이프라인이 바로 보낸다 (승인 없이 보내지 않음은 그대로)."""
        from .offline import recommend
        child = self.store.child(att.child_id)["name"]
        rows = self.store.read_ledger(child=att.child_id, date=att.date)
        found = json.loads(self.tools["search_decisions"](child=att.child_id))
        analysis = recommend({"event_id": ev["id"], "child": child, "date": att.date}, rows, found)
        recs = [r for r in analysis["recommendations"] if r["action"] != "keep"]
        note = f" · 확인 필요: {' / '.join(analysis['unclear_points'])}" if analysis.get("unclear_points") else ""
        self.session.outcomes.append(Outcome(
            ev["id"], ev["ts"], ALERT, "cascade_fallback",
            f"정정 분석가를 쓸 수 없어 코드 규칙으로 같은 날 연쇄를 처리함: {child} {att.date[5:]} · 권고 {len(recs)}건{note}",
            att.child_id, att.date, "출석", att.ledger_id, {"analyst_error": why, "recommendations": recs}))
        for r in recs:
            content = r.get("new_content") or ""
            status = {"cancel": "취소됨", "reconfirm": "보류"}.get(r["action"]) or r.get("new_status") or "예정"
            res = json.loads(self.tools["update_ledger"](
                child=child, date=att.date, item=r["item"], content=content, status=status,
                evidence_event_id=ev["id"], evidence_quote=r["evidence_quote"], key=r.get("key", "default"),
                why=r["reason"], cascade=True))
            if not r.get("notify"):
                continue
            if r["action"] == "cancel" and res.get("result") == "reconfirm_required":
                kind, apply = "조리실_취소", "취소됨"
            elif r["action"] == "reconfirm":
                kind, apply = "조리실_재준비", "전송됨"
            else:
                continue
            self.tools["draft_message"](recipient=r["notify"], kind=kind, facts=f"{content} · {r['reason']}",
                                        ledger_id=r["ledger_id"], apply_status=apply)

    def _apply_missed_changes(self, ev: dict) -> None:
        """반영 안전망 (모델과 무관하게 코드가 확인한다).
        해석된 변경을 메인 모델이 update_ledger로 반영하지 않고 끝냈으면 코드가 같은 도구로 반영한다.
        반영 여부(바뀜/그대로=침묵/보류)는 원래부터 코드(장부·가드)가 정하므로, 모델이 건너뛸 이유가 없는 단계다.
        예: 조리실의 "네, 도윤이 토마토리조또 다시 준비할게요."를 빠른 모델이 침묵으로 끝낸 경우 (live e10b)."""
        s = self.session
        if s.interpreted is None and not any(o.reason_code == "needs_interpretation" for o in s.outcomes):
            self.tools["interpret_message"](ev["id"])   # 해석조차 안 하고 끝낸 경우
        done = {(o.child_id, o.item) for o in s.outcomes if o.item and not o.details.get("cascade")}
        for c in s.interpreted or []:
            try:
                cid = self.store.child_id(c["child"])
            except KeyError:
                continue
            if (cid, c["item"]) in done:
                continue
            n = len(s.outcomes)
            self.tools["update_ledger"](
                child=c["child"], date=c["date"], item=c["item"], content=c["content"],
                status=c.get("status", "예정"), evidence_event_id=ev["id"], evidence_quote=c.get("quote", ""),
                key=c.get("key", "default"), deadline=c.get("deadline"))
            for o in s.outcomes[n:]:
                o.details = {**(o.details or {}), "applied_by": "code_safety_net"}
            done.add((cid, c["item"]))

    def _missed_cascade(self, result: dict) -> Outcome | None:
        """연쇄 분석 안전망 (모델과 무관하게 코드가 확인한다).
        이번 이벤트로 출석 줄이 실제로 바뀌었는데 실행이 correction-analyst를 한 번도 부르지 않고 끝났으면 그 결정을 돌려준다.
        빠른 모델이 절차 4단계를 건너뛰어도 결석·번복 연쇄(대체식·투약·하원)가 빠지지 않게 한다."""
        if result.get("__interrupt__"):
            return None   # 승인 대기 중: 초안은 연쇄 분석 뒤에만 나온다
        called = any(c.get("name") == "task" and c.get("args", {}).get("subagent_type") == ANALYST_NAME
                     for m in result.get("messages", []) for c in (getattr(m, "tool_calls", None) or []))
        if called:
            return None
        return next((o for o in self.session.outcomes
                     if o.item == "출석" and o.action == ALERT and not o.details.get("cascade")
                     and o.reason_code in ("ledger_changed", "reconfirm_required")), None)

    def _cascade_nudge(self, ev: dict, o: Outcome) -> str:
        child = self.store.child(o.child_id) if o.child_id else None
        return ("출석이 바뀌었는데 연쇄 분석을 하지 않고 끝냈다. 순서 4단계부터 이어서 하라: "
                "task 도구로 correction-analyst를 부르고, 권고대로 5~7단계를 진행한다.\n" + json.dumps({
                    "event_id": ev["id"], "child": child["name"] if child else o.child_id, "date": o.date,
                    "new": o.details.get("content")}, ensure_ascii=False))

    def resume(self, ev: dict, thread: str) -> list[Outcome]:
        """선생님 결정 이벤트로 승인 대기 중인 실행을 이어 간다. 한 번의 interrupt에 초안이 여럿이면 모두 결정된 뒤 재개."""
        from langgraph.types import Command
        ids = self.pending.get(thread)
        if not ids:
            return []
        drafts = [self.store.draft(i) for i in ids]
        if any(d["status"] == "초안" for d in drafts):
            return []
        decisions = [{"type": "approve"} if d["status"] == "승인됨" else
                     {"type": "reject", "message": f"선생님 거절: {d['decision_reason'] or '사유 없음'}. "
                                                   "같은 건을 다시 묻지 말 것."} for d in drafts]
        del self.pending[thread]
        self.session.begin(ev, self.session.contact)
        result = self.graph.invoke(Command(resume={"decisions": decisions}), self._config(thread, ev))
        return self._finish(thread, result)

    def _finish(self, thread: str, result: dict) -> list[Outcome]:
        for intr in result.get("__interrupt__") or []:
            ids = [int(a["args"]["draft_id"]) for a in intr.value.get("action_requests", [])
                   if a["name"] == "send_message"]
            for i in ids:
                if self.store.draft(i):
                    self.store.set_draft(i, thread_id=thread)
            self.pending[thread] = ids
        return list(self.session.outcomes)


def live_runner(store: Store, cassette: str | None = None, preset: str | None = None) -> AgentRunner:
    """Claude로 도는 에이전트. 역할별 모델은 models.py (메인·해석 = 빠른 모델, 정정 분석가 = Opus)."""
    from . import models
    from .drafts import llm_writer
    interp = MessageInterpreter.from_file(cassette, llm=MessageInterpreter.structured_llm(
        models.build("interpret", preset)))
    return AgentRunner(store, main_model=models.build("main", preset), analyst_model=models.build("analyst", preset),
                       interpreter=interp, writer=llm_writer(models.build("writer", preset)))
