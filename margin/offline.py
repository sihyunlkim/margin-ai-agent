"""API 키 없이 같은 Deep Agent 그래프를 돌리기 위한 오프라인 정책 모델 (LLM 대역).

실제 실행에서는 Claude가 도구를 고른다. 오프라인에서는 아래 정책 함수가 같은 도구를, 같은 순서로 부른다.
그래프, 도구, 서브에이전트, interrupt_on(승인 대기), 체크포인터, 코드 가드는 모두 실제와 같다.
바뀌는 것은 '다음에 어떤 도구를 부를지 고르는 부분'뿐이다. 그래서 테스트와 리플레이가 결정론적이다.

정책은 시스템 프롬프트(MAIN_PROMPT, ANALYST_PROMPT)에 적힌 절차를 그대로 코드로 옮긴 것이다.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class PolicyChatModel(BaseChatModel):
    """메시지 목록 → 다음 AIMessage(도구 호출 또는 최종 답)를 정책 함수로 만든다."""

    policy: Callable[[list[BaseMessage]], AIMessage]
    model_name: str = "margin-offline-policy"

    @property
    def _llm_type(self) -> str:
        return "margin-offline-policy"

    def _get_ls_params(self, stop=None, **kwargs):
        params = super()._get_ls_params(stop=stop, **kwargs)
        params["ls_provider"] = "margin"
        params["ls_model_name"] = self.model_name
        return params

    def bind_tools(self, tools, **kwargs):  # 정책이 도구 이름을 알고 있다
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self.policy(messages))])


# ---------------------------------------------------------------------- 공통
def _load(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                pass
        return {"result": "text", "text": text}


def _run(messages: list[BaseMessage]) -> tuple[HumanMessage, list[ToolMessage]]:
    """이번 실행의 사람 메시지와 그 뒤의 도구 결과."""
    idx = max(i for i, m in enumerate(messages) if isinstance(m, HumanMessage))
    return messages[idx], [m for m in messages[idx:] if isinstance(m, ToolMessage)]


def _calls(*calls: tuple[str, dict], tag: str, say: str = "") -> AIMessage:
    """도구 호출. say는 실제 Claude가 도구 사이에 남기는 한두 마디를 흉내 낸 것 (웹 화면의 '생각' 칸에 보인다)."""
    return AIMessage(say, tool_calls=[{"name": n, "args": a, "id": f"{tag}-{i}"} for i, (n, a) in enumerate(calls)])


def _by_name(tms: list[ToolMessage], name: str) -> list[Any]:
    return [_load(m.content) for m in tms if m.name == name]


# ---------------------------------------------------------------------- 메인 에이전트 정책
def main_policy(messages: list[BaseMessage]) -> AIMessage:
    human, tms = _run(messages)
    ev = _load(human.content)
    ev_id = ev.get("event_id")
    tag = f"m{len(messages)}"

    if not _by_name(tms, "write_todos"):
        return _calls(("write_todos", {"todos": [
            {"content": "메시지 해석 (interpret_message)", "status": "in_progress"},
            {"content": "장부 반영 (update_ledger) · 바뀌지 않으면 침묵", "status": "pending"},
            {"content": "출석 변경·번복이면 correction-analyst에 연쇄 분석", "status": "pending"},
            {"content": "필요한 초안 → 선생님 승인 요청 (send_message)", "status": "pending"},
        ]}), tag=tag, say="관계자 메시지가 왔어요. 이 메시지 때문에 장부가 바뀌는지부터 봅니다.")

    interp = _by_name(tms, "interpret_message")
    if not interp:
        return _calls(("interpret_message", {"event_id": ev_id}), tag=tag,
                      say="원문에서 아이, 항목, 바뀐 내용을 뽑고 근거 문장을 그대로 옮겨 둡니다.")
    interp = interp[0]
    if interp.get("result") != "ok" or not interp.get("changes"):
        return AIMessage("해석 결과 장부에 반영할 내용이 없어 침묵합니다." if interp.get("result") == "ok"
                         else "해석기를 쓸 수 없어 대기합니다.")
    changes = interp["changes"]

    updates = _by_name(tms, "update_ledger")
    primary = [u for u in updates if not u.get("cascade")]
    if not primary:
        return _calls(*[("update_ledger", {
            "child": c["child"], "date": c["date"], "item": c["item"], "content": c["content"],
            "status": c.get("status", "예정"), "evidence_event_id": ev_id, "evidence_quote": c.get("quote", ""),
            "key": c.get("key", "default"), "deadline": c.get("deadline")}) for c in changes], tag=tag,
            say="해석한 내용을 장부에 써 봅니다. 이미 같은 내용이면 바뀐 게 없으니 침묵합니다.")

    changed = [u for u in primary if u.get("result") in ("created", "updated", "reconfirm_required")]
    needs_analysis = [u for u in changed if u["row"]["item"] == "출석"
                      or any(c.get("is_correction") and c["item"] == u["row"]["item"] for c in changes)]
    tasks = _by_name(tms, "task")
    if needs_analysis and not tasks:
        u = needs_analysis[0]
        desc = json.dumps({"event_id": ev_id, "child": u["row"]["child_id"], "date": u["row"]["date"],
                           "new": u["row"]["content"]}, ensure_ascii=False)
        return _calls(("task", {"description": desc, "subagent_type": "correction-analyst"}), tag=tag,
                      say="출석이 바뀌었어요. 같은 날 대체식·투약에 연쇄가 생길 수 있으니 직접 정하지 않고 "
                          "정정 분석가에게 이전 결정을 다시 보게 합니다.")

    recs = [r for r in (tasks[0].get("recommendations", []) if tasks else []) if r["action"] != "keep"]
    cascade = [u for u in updates if u.get("cascade")]
    if recs and not cascade:
        out = []
        for r in recs:
            content = r.get("new_content") or ""
            status = {"cancel": "취소됨", "reconfirm": "보류"}.get(r["action"]) or r.get("new_status") or "예정"
            out.append(("update_ledger", {
                "child": tasks[0]["child"], "date": tasks[0]["date"], "item": r["item"], "content": content,
                "status": status, "evidence_event_id": ev_id, "evidence_quote": r["evidence_quote"],
                "key": r.get("key", "default"), "why": r["reason"], "cascade": True}))
        return _calls(*out, tag=tag, say="분석가 권고대로 반영합니다. 이미 상대에게 보낸 일은 조용히 바꾸지 않습니다.")

    # 초안이 필요한 것: 연쇄 결과 + 가드가 보류시킨 것
    wanted = []
    for r in recs:
        u = next((c for c in cascade if c.get("ledger_id") == r["ledger_id"]), None)
        if not u or not r.get("notify"):
            continue
        if r["action"] == "cancel" and u["result"] == "reconfirm_required":
            wanted.append({"recipient": r["notify"], "kind": "조리실_취소", "ledger_id": r["ledger_id"],
                           "apply_status": "취소됨", "facts": f"{u['row']['content']} · {r['reason']}"})
        elif r["action"] == "reconfirm":
            wanted.append({"recipient": r["notify"], "kind": "조리실_재준비", "ledger_id": r["ledger_id"],
                           "apply_status": "전송됨", "facts": f"{u['row']['content']} · {r['reason']}"})
    sender = (ev.get("sender") or {}).get("name") or ""
    for u in primary:
        if u.get("guard") == "med_unsigned_held" and u["result"] != "no_change":
            wanted.append({"recipient": sender, "kind": "의뢰서_요청", "ledger_id": u["ledger_id"],
                           "facts": u["row"]["content"]})
        elif u.get("guard") == "allergy_unverified_held" and u["result"] != "no_change":
            wanted.append({"recipient": "조리실", "kind": "원재료_확인", "ledger_id": u["ledger_id"],
                           "facts": u["row"]["content"].split(": ", 1)[-1].split(" (원재료")[0]})
    drafts = _by_name(tms, "draft_message")
    if wanted and not drafts:
        return _calls(*[("draft_message", w) for w in wanted], tag=tag,
                      say="상대에게 알려야 할 일이 있어 초안을 씁니다. 원문에 있는 사실만 씁니다.")

    made = [d["draft"]["id"] for d in drafts if d.get("result") == "drafted"]
    sent_calls = [c for m in messages if isinstance(m, AIMessage)
                  for c in (m.tool_calls or []) if c["name"] == "send_message"]
    asked = {int(c["args"]["draft_id"]) for c in sent_calls}
    for did in made:
        if did not in asked:   # 하나씩 승인 요청
            return _calls(("send_message", {"draft_id": did}), tag=tag,
                          say="보내기 전에 선생님 승인을 받습니다.")

    return AIMessage(_summary(primary, cascade, drafts, tms))


def _summary(primary, cascade, drafts, tms) -> str:
    parts = [f"장부 {sum(u.get('result') != 'no_change' for u in primary)}건 반영"]
    if all(u.get("result") == "no_change" for u in primary):
        parts = ["장부 변화 없음 → 침묵"]
    if cascade:
        parts.append(f"연쇄 {len(cascade)}건")
    if drafts:
        parts.append(f"초안 {sum(d.get('result') == 'drafted' for d in drafts)}건")
    sends = _by_name(tms, "send_message")
    if sends:
        parts.append("전송 결과: " + ", ".join(str(s.get("result", s.get("text", "")))[:40] for s in sends))
    return " · ".join(parts)


# ---------------------------------------------------------------------- 정정 분석가 정책
def analyst_policy(messages: list[BaseMessage]) -> AIMessage:
    human, tms = _run(messages)
    task = _load(human.content)
    tag = f"a{len(messages)}"
    if any(isinstance(m, AIMessage) and any(c["name"] == "CorrectionAnalysis" for c in (m.tool_calls or []))
           for m in messages):
        return AIMessage("분석 완료")
    if not _by_name(tms, "read_ledger"):
        return _calls(("read_ledger", {"child": task["child"], "date": task["date"]}),
                      ("search_decisions", {"child": task["child"]}),
                      ("read_message", {"event_id": task["event_id"]}), tag=tag,
                      say="새 메시지 기준으로 다시 봅니다. 그날 장부, 이전 결정, 이미 보낸 기록부터 찾습니다.")
    rows = _by_name(tms, "read_ledger")[0]
    found = _by_name(tms, "search_decisions")[0]
    return _calls(("CorrectionAnalysis", recommend(task, rows, found)), tag=tag)


def recommend(task: dict, rows: list[dict], found: dict) -> dict:
    """정정 분석가 절차(ANALYST_PROMPT)를 코드로 옮긴 것. 오프라인 정책과, live에서 정정 분석가 호출이 실패했을 때의
    코드 연쇄(AgentRunner._code_cascade)가 같이 쓴다. 입력은 read_ledger / search_decisions 결과 그대로."""
    att = next((r for r in rows if r["item"] == "출석"), None)
    if att is None:
        return {"event_id": task["event_id"], "child": task["child"], "date": task["date"],
                "recommendations": [], "unclear_points": ["출석 줄이 없음"]}
    hist = found.get("ledger_history", {})
    prior_quote = None
    for h in reversed(hist.get(str(att["id"]), hist.get(att["id"], []))):
        if h.get("before") and h["before"].get("evidence_quote") != att["evidence_quote"]:
            prior_quote = h["before"].get("evidence_quote")
            break
    absent = "결석" in att["content"]
    sent_ids = {s["ledger_id"] for s in found.get("sent_snapshots", []) if s.get("ledger_id")}
    arrival = re.search(r"(\d{1,2})\s*시", att["content"])
    recs, unclear = [], []
    for r in rows:
        if r["item"] == "출석" or r["status"] == "완료":
            continue
        base = {"ledger_id": r["id"], "item": r["item"], "key": r["key"], "evidence_quote": att["evidence_quote"],
                "prior_quote": prior_quote, "new_content": r["content"]}
        partner = "조리실" if r["item"] == "대체식" else None
        if absent:
            if r["status"] == "취소됨":
                recs.append({**base, "action": "keep", "reason": "이미 취소됨"})
            elif r["status"] in ("확인됨", "전송됨") and partner:
                recs.append({**base, "action": "cancel", "notify": partner,
                             "reason": f"결석 → {partner}에 이미 확정된 {r['item']} 취소 알림 필요"})
            else:
                recs.append({**base, "action": "cancel", "reason": f"결석 → {r['item']} 취소 (아직 보내지 않은 일)"})
            continue
        if r["status"] != "취소됨":
            recs.append({**base, "action": "keep", "reason": "출석 변경과 무관"})
            continue
        if r["id"] in sent_ids:
            recs.append({**base, "action": "reconfirm", "notify": partner,
                         "reason": f"결석 번복 · 취소를 이미 {partner or '상대'}에 보냄 → 조용히 되살리지 않고 재준비 확인"})
            continue
        prev = _before_cancel(hist.get(str(r["id"]), hist.get(r["id"], [])))
        if r["item"] == "투약" and arrival and r.get("deadline"):
            due_h, due_m = map(int, r["deadline"][11:16].split(":"))
            if int(arrival.group(1)) * 60 > due_h * 60 + due_m:
                recs.append({**base, "action": "reconfirm",
                             "reason": f"도착 예정 {arrival.group(1)}시가 투약 시각 {r['deadline'][11:16]}보다 늦음"})
                unclear.append(f"{r['key']}: 도착이 투약 시각보다 늦음 → 보호자와 투약 시각 확인 필요")
                continue
        recs.append({**base, "action": "restore", "new_status": prev.get("status", "예정"),
                     "new_content": prev.get("content", r["content"]),
                     "reason": "결석 번복 · 취소를 아직 보내지 않음 → 이전 상태로 되살림"
                               + (f" (투약 {r['deadline'][11:16]}, 도착 예정 {arrival.group(1)}시 → 시간 맞음)"
                                  if r["item"] == "투약" and arrival and r.get("deadline") else "")})
    return {"event_id": task["event_id"], "child": task["child"], "date": task["date"],
            "recommendations": recs, "unclear_points": unclear}


def _before_cancel(history: list[dict]) -> dict:
    for h in reversed(history):
        if (h.get("after") or {}).get("status") == "취소됨" and h.get("before"):
            return h["before"]
    return {}


def offline_models() -> tuple[PolicyChatModel, PolicyChatModel]:
    return PolicyChatModel(policy=main_policy), PolicyChatModel(policy=analyst_policy, model_name="margin-offline-analyst")
