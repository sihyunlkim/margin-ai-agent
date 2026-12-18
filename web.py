#!/usr/bin/env python3
"""Margin 웹 데모: 리플레이를 브라우저에서 한 단계씩 보고, 초안을 직접 승인·거절하고, 메시지를 끼워 넣는다.

    python web.py                    # http://127.0.0.1:8000 (오프라인 정책 모델, API 키 불필요)
    python web.py --agent live       # Claude로 실제 실행 (ANTHROPIC_API_KEY 필요). 생각과 도구 호출이 실시간으로 보인다
    python web.py --agent live --models opus   # 전부 Opus (이전 방식)
    python web.py --port 8080 --open # 다른 포트, 브라우저 자동으로 열기

추가 의존성 없음 (표준 라이브러리 http.server). 판단은 replay.py와 같은 파이프라인·에이전트·장부 코드가 한다.
화면은 web/ 폴더의 정적 파일 3개다.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
import time
import traceback
import webbrowser
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from langchain_core.callbacks import BaseCallbackHandler

from margin import Store, models, tracing
from margin.store import STATUSES
from margin.envfile import load_env
from replay import DATA, load_events, make_pipeline, parse_inject

ROOT = Path(__file__).parent
STATIC = ROOT / "web"


def build_id() -> str:
    """화면·서버 코드의 지문. 열려 있던 화면은 이 값이 바뀌면 스스로 새로고침한다 (업데이트 전 화면이 남지 않게)."""
    h = hashlib.sha256()
    for f in sorted([ROOT / "web.py", *STATIC.rglob("*"), *(ROOT / "margin").rglob("*.py")]):
        if f.is_file() and not f.name.startswith("."):
            h.update(f.relative_to(ROOT).as_posix().encode() + b"\0" + f.read_bytes())
    return h.hexdigest()[:12]


BUILD = build_id()   # 서버가 켜질 때 한 번
EARLY_MED_MIN = 30   # 예정 시각보다 이만큼 넘게 이르면 투약 체크 전에 한 번 더 묻는다

CHANNELS = {"kakao": "카카오톡", "sms": "문자", "kidsnote": "키즈노트", "call_transcript": "통화 기록",
            "inject": "직접 입력"}
ITEMS = ["출석", "투약", "대체식", "하원", "일반업무"]

# 화면 상단 "장면으로 가기" 버튼: 이 이벤트까지 재생한다
SCENES = [
    {"id": "e05", "title": "연결과 아침 요약", "note": "연결 전 이력은 알림 없이 장부에만. 오늘 할 일은 아침 요약 한 건으로"},
    {"id": "e08", "title": "같은 소식, 다른 채널", "note": "카톡·키즈노트로 온 같은 결석 소식은 침묵"},
    {"id": "e10b", "focus": "e10", "title": "결석 번복과 연쇄", "note": "정정 분석가가 이전 결정을 다시 보고, 보낸 취소는 조용히 되살리지 않음"},
    {"id": "e12", "title": "모르는 번호의 하원 요청", "note": "우리 반 아이 이름을 언급한 모르는 발신자 → 보호자 확인"},
    {"id": "e22", "title": "서명 없는 투약의뢰서", "note": "필수 항목이 빠진 의뢰서는 투약 리스트에 올리지 않고 보류"},
    {"id": "e30e", "focus": "e29t", "title": "교사회의 인수인계",
     "note": "원장님 공지 한 줄로 13:45 메모 초안 → 승인 후 박선생님께, 회의 중 급한 알림은 박선생님 담당, 15:00 복귀 요약"},
    {"id": "e35a", "title": "거절한 건은 다시 묻지 않기", "note": "선생님이 거절한 의뢰서 요청을 같은 날 다시 꺼내지 않음"},
    {"id": "e36a", "title": "원재료 모르는 간식", "note": "알레르기를 추측하지 않고 조리실에 확인 요청"},
]

# 끼워 넣기 예시 (오프라인에서도 코드 규칙으로 판단되는 것 위주)
INJECT_EXAMPLES = [
    {"sender": "010-5555-0303", "text": "서아 할아버지인데요, 오늘 제가 서아 데리러 갈게요.",
     "hint": "모르는 번호가 아이 이름을 말함 → 보호자 확인 (오프라인 가능)"},
    {"sender": "1588-7777", "text": "[광고] 연말 키즈카페 이용권 특가!",
     "hint": "관계자가 아님 → 읽지 않고 침묵 (오프라인 가능)"},
    {"sender": "010-0000-1104", "text": "선생님, 도윤이가 밤새 열이 나서 오늘 하루 쉴게요.",
     "hint": "도윤 엄마의 같은 문장 재전송 → 중복 침묵 (같은 날일 때)"},
    {"sender": "010-0000-1104", "text": "오늘은 도윤이 할머니가 4시에 데리러 가요.",
     "hint": "새 문장 → 해석에 Claude 필요 (live 모드)"},
]


class BusyError(RuntimeError):
    pass


def error_text(e: Exception) -> str:
    """화면에 보일 오류. 우리가 쓴 안내 문장(ValueError·BusyError)은 문장만, 예상 못 한 오류는 종류도 함께."""
    return str(e) if type(e) in (ValueError, BusyError) else f"{type(e).__name__}: {e}"


def rules_text(ev: dict) -> str:
    if ev["type"] == "med_form":
        from margin import rules
        return rules.render_med_form(ev["form"])
    return {"teacher_decision": "선생님 결정", "teacher_action": "선생님 체크", "teacher_edit": "선생님 수동 수정", "teacher_undo": "선생님 되돌림",
            "teacher_med_form": "선생님 의뢰서 확인", "teacher_prefs": "선생님 알림 설정",
            "teacher_baseline": "반 기본값", "tick": "시각 확인",
            "connect": "연결"}.get(ev["type"], ev["type"])


class TraceRecorder(BaseCallbackHandler):
    """에이전트의 도구 호출을 이벤트별로 모은다. correction-analyst(서브에이전트) 안의 호출은 따로 표시한다."""

    raise_error = False

    def __init__(self):
        self.steps: list[dict] = []
        self.parent: dict = {}
        self.names: dict = {}
        self.open: dict = {}

    def reset(self):
        self.steps, self.open, self.thoughts, self.streamed = [], {}, {}, set()

    # -------------------------------------------------- 생각 (live: 토큰 단위 스트리밍, 오프라인: 정책 모델의 한 줄 설명)
    def _think(self, run_id, kind: str, text: str):
        """같은 모델 호출 안에서 같은 종류(생각 요약 / 말)가 이어지면 한 칸에 덧붙인다."""
        if not text:
            return
        cur = self.thoughts.get(run_id)
        if cur is None or cur["kind"] != kind or (self.steps and self.steps[-1] is not cur):
            if cur is not None:
                cur["output"] = "done"
            cur = {"tool": THOUGHT, "kind": kind, "text": "", "sub": self._inside_task(run_id), "args": None,
                   "output": None}
            self.steps.append(cur)
            self.thoughts[run_id] = cur
        cur["text"] += text

    def on_llm_new_token(self, token, *, chunk=None, run_id, parent_run_id=None, **kw):
        msg = getattr(chunk, "message", None)
        parts = _content_parts(msg.content) if msg is not None else [("say", token or "")]
        for kind, text in parts:
            if text:
                self.streamed.add(run_id)
                self._think(run_id, kind, text)

    def on_llm_end(self, response, *, run_id, **kw):
        if run_id not in self.streamed:   # 스트리밍이 아닌 모델(오프라인 정책 등): 끝난 메시지에서 한 번에
            try:
                msg = response.generations[0][0].message
            except (AttributeError, IndexError):
                msg = None
            for kind, text in _content_parts(getattr(msg, "content", "")):
                self._think(run_id, kind, text)
        cur = self.thoughts.pop(run_id, None)
        if cur is not None:
            cur["output"] = "done"
            cur["text"] = _clip(cur["text"].strip(), 2400)

    def _inside_task(self, run_id) -> bool:
        p = self.parent.get(run_id)
        while p is not None:
            if self.names.get(p) == "task":
                return True
            p = self.parent.get(p)
        return False

    def on_chain_start(self, serialized, inputs, *, run_id, parent_run_id=None, **kw):
        self.parent[run_id] = parent_run_id

    def on_chat_model_start(self, serialized, messages, *, run_id, parent_run_id=None, **kw):
        self.parent[run_id] = parent_run_id

    def on_llm_start(self, serialized, prompts, *, run_id, parent_run_id=None, **kw):
        self.parent[run_id] = parent_run_id

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None, **kw):
        name = (serialized or {}).get("name") or kw.get("name") or "tool"
        self.parent[run_id], self.names[run_id] = parent_run_id, name
        args = inputs if isinstance(inputs, dict) else _maybe_json(input_str)
        step = {"tool": name, "args": _clip(args), "sub": self._inside_task(run_id), "output": None}
        self.steps.append(step)
        self.open[run_id] = step

    def on_tool_end(self, output, *, run_id, **kw):
        step = self.open.pop(run_id, None)
        if step is None:
            return
        upd = getattr(output, "update", None)   # deepagents 도구는 Command(update=...)를 돌려주기도 한다
        if isinstance(upd, dict):
            if "todos" in upd:
                output = upd["todos"]
            elif upd.get("messages"):
                output = getattr(upd["messages"][-1], "content", "")
        content = getattr(output, "content", output)
        if not isinstance(content, (str, list, dict)):
            content = str(content)
        step["output"] = _clip(_maybe_json(content))

    def on_tool_error(self, error, *, run_id, **kw):
        step = self.open.pop(run_id, None)
        if step is not None:
            step["output"] = {"error": str(error)[:300]}


THOUGHT = "_thought"


def _content_parts(content) -> list[tuple[str, str]]:
    """모델 출력(문자열 또는 블록 목록) → [(thinking|say, 글)]. 도구 호출 블록은 도구 단계에서 따로 보인다."""
    if isinstance(content, str):
        return [("say", content)] if content else []
    out = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "thinking":
            out.append(("thinking", b.get("thinking") or ""))
        elif b.get("type") == "text":
            out.append(("say", b.get("text") or ""))
    return out


def _maybe_json(s):
    if isinstance(s, str):
        try:
            return json.loads(s)
        except (ValueError, TypeError):
            return s
    return s


def _clip(v, n: int = 1200):
    """화면에 보낼 만큼만 (긴 문자열은 자른다)."""
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + "…"
    if isinstance(v, dict):
        return {k: _clip(x, n) for k, x in v.items()}
    if isinstance(v, list):
        return [_clip(x, n) for x in v[:30]]
    return v


def live_step(s: dict) -> dict:
    """판단 중 화면에 보낼 한 단계. 생각은 마지막 부분만 (계속 자라므로), 도구는 화면 요약에 쓰는 인자·결과까지."""
    out = {"tool": s["tool"], "sub": s["sub"], "done": s["output"] is not None}
    if s["tool"] == THOUGHT:
        text = s["text"]
        out.update(kind=s["kind"], text=("…" + text[-700:]) if len(text) > 700 else text)
    else:
        out.update(args=s.get("args"), output=s.get("output"))
    return out


class Demo:
    """웹 데모 한 판: 장부(SQLite 메모리) + 파이프라인 + 남은 이벤트 큐."""

    def __init__(self, agent: str = "offline", decisions: str = "script"):
        self.lock = threading.RLock()
        self.job_lock = threading.Lock()
        self.job: dict | None = None        # 지금 돌고 있는 작업 (live 판단은 수십 초 걸린다)
        self.job_result: dict | None = None
        self.job_error: str | None = None
        self.current: dict | None = None    # 지금 판단 중인 이벤트
        self._cached: dict | None = None
        self.reset(agent, decisions)

    # ------------------------------------------------------------------ 백그라운드 작업
    def start(self, fn, label: str) -> threading.Thread:
        """판단은 요청 스레드 밖에서 돌린다. 그동안 화면은 /api/state로 진행 상황(생각 중인 메시지, 도구 호출)을 본다."""
        with self.job_lock:   # 판단 중인 작업이 self.lock을 쥐고 있으므로 따로 잠근다
            if self.job is not None:
                raise BusyError("아직 앞의 판단이 끝나지 않았어요. 잠시 뒤에 다시 눌러 주세요.")
            self.job = {"label": label, "started_at": time.time()}
            self._cached = self.snapshot()
            self.job_result, self.job_error = None, None

        def run():
            try:
                self.job_result = fn()
            except Exception as e:   # 화면에 그대로 보여 준다
                traceback.print_exc()
                self.job_error = error_text(e)
            finally:
                self.current = None
                self._cached = self.snapshot()
                self.job = None

        t = threading.Thread(target=run, daemon=True, name="margin-job")
        t.start()
        return t

    def job_info(self) -> dict | None:
        job, cur = self.job, self.current
        if job is None:
            return None
        info = {"label": job["label"], "elapsed": round(time.time() - job["started_at"], 1),
                "steps": [live_step(s) for s in list(self.recorder.steps)]}
        if cur:
            info["event"] = cur
        return info

    def state(self) -> dict:
        """작업 중이면 시작 직전 상태 + 진행 상황 (장부를 건드리지 않는다). 아니면 지금 상태."""
        info = self.job_info()   # 먼저 한 번만 읽는다: 그 사이 작업이 끝나면 옛 상태를 '끝남'으로 보내게 된다
        if info is not None and self._cached is not None:
            return {**self._cached, "job": info, "last_error": None}
        return {**self.snapshot(), "job": None, "last_error": self.job_error}

    # ------------------------------------------------------------------ 상태
    def reset(self, agent: str | None = None, decisions: str | None = None):
        with self.lock:
            self.agent = agent or self.agent
            self.decisions = decisions or self.decisions
            self.store = Store(":memory:")
            self.store.load_reference(DATA / "reference.json")
            self.pipe = make_pipeline(self.store, DATA / "interpretations.json", self.agent)
            self.recorder = TraceRecorder()
            if self.pipe.agent is not None:
                self.pipe.agent.callbacks = [self.recorder]
            self.queue = load_events(DATA / "events.jsonl")
            self.queue.sort(key=lambda e: e["ts"])
            self.log: list[dict] = []
            self.n = 0
            self.undone: set[str] = set()   # 이미 되돌린 선생님 일 (두 번 되돌리지 않게)
            self.setup: list[dict] = getattr(self, "setup", [])   # 온보딩·설정·반 기본값: 처음부터 다시 해도 유지
            self.epoch = getattr(self, "epoch", 0) + 1   # 화면들이 같은 판을 보고 있는지 (공책·선생님 폰 동기화)
            self.clock = self.queue[0]["ts"]
            for body in self.setup:   # 선생님이 정해 둔 설정을 새 판의 처음에 다시 적용한다 (장면을 다른 설정으로 다시 보기)
                self.n += 1
                self._process({**body, "id": f"setup{self.n}", "ts": self.clock}, origin="teacher")

    def _record(self, ev: dict, outs, steps, origin: str):
        contact = self.store.find_contact(ev.get("sender"))
        msg = self.store.read_message(ev["id"]) or {}
        self.log.append({
            "seq": len(self.log), "event": ev, "origin": origin,
            "text": msg.get("text") or ev.get("text") or "",
            "channel": CHANNELS.get(ev.get("channel"), ev.get("channel")),
            "sender_name": contact["name"] if contact else None,
            "sender_role": contact["role"] if contact else None,
            "outcomes": [asdict(o) for o in outs],
            "steps": steps,
        })

    def _process(self, ev: dict, origin: str = "script"):
        self.recorder.reset()
        contact = self.store.find_contact(ev.get("sender"))
        self.current = {"id": ev["id"], "ts": ev["ts"], "type": ev["type"], "sender": ev.get("sender"),
                        "sender_name": contact["name"] if contact else None,
                        "channel": CHANNELS.get(ev.get("channel"), ev.get("channel")),
                        "text": ev.get("text") or (rules_text(ev))}
        outs = self.pipe.process(ev)
        self.clock = max(self.clock, ev["ts"])
        self._record(ev, outs, list(self.recorder.steps), origin)
        return outs

    def _next(self):
        """큐에서 다음 이벤트 하나를 처리한다. '내가 직접 결정' 모드면 대본의 선생님 결정은 건너뛴다.
        선생님 설정으로 미뤄 둔 알림의 '모아 보기' 시각이 다음 이벤트보다 앞이면, 그 시각에 시계를 먼저 한 번 돌린다."""
        from margin import prefs
        while self.queue:
            due = prefs.next_due(self.store) if self.store.get_state("connected_at") else None
            if due and self.clock <= due < self.queue[0]["ts"]:
                self.n += 1
                ev = {"id": f"digest{self.n}", "ts": due, "type": "tick"}
                return ev, self._process(ev, origin="digest")
            ev = self.queue.pop(0)
            if ev["type"] == "teacher_decision" and self.decisions == "manual":
                self.clock = max(self.clock, ev["ts"])
                continue
            return ev, self._process(ev)
        return None, []

    def step(self, mode: str = "one", until: str | None = None) -> dict:
        with self.lock:
            first_seq = len(self.log)
            if mode == "scene" and until and not any(e["id"] == until for e in self.queue):
                self.reset()   # 이미 지나간 장면이면 처음부터 다시
                first_seq = 0
            day = self.queue[0]["ts"][:10] if self.queue else None
            while self.queue:
                if mode == "day" and self.queue[0]["ts"][:10] != day:
                    break
                ev, outs = self._next()
                if ev is None:
                    break
                if mode == "one":
                    break
                if mode == "alert" and any(o.action in ("alert", "pending") for o in outs):
                    break
                if mode == "scene" and ev["id"] == until:
                    break
            return {"from_seq": first_seq}

    def decide(self, draft_id: int, approve: bool, reason: str | None, content: str | None = None) -> dict:
        with self.lock:
            d = self.store.draft(draft_id)
            if not d or d["status"] != "초안":
                raise ValueError("이미 결정된 초안이거나 없는 초안입니다")
            # 한 번 직접 결정하면 대본 속 선생님 결정은 건너뛴다 (같은 초안을 두 번 결정하지 않게)
            self.decisions = "manual"
            self.n += 1
            ev = {"id": f"web{self.n}", "ts": self.clock, "type": "teacher_decision",
                  "draft": {"id": draft_id}, "decision": "approve" if approve else "reject"}
            if not approve:
                ev["reason"] = reason or "선생님이 화면에서 거절"
            elif content is not None and content.strip() != d["content"].strip():
                ev["content"] = content   # 선생님이 카드에서 고친 문장 (검사 후 이 문장으로 보낸다)
            first_seq = len(self.log)
            self._process(ev, origin="teacher")
            return {"from_seq": first_seq}

    def _block_unfinished_meeting(self, row: dict) -> None:
        """교사회의를 미리 완료로 바꾸면 인수인계 메모와 복귀 요약이 사라진다."""
        from margin import handover
        m = handover.unfinished(self.store, row, self.clock)
        if m:
            raise ValueError(f"교사회의가 끝나는 {m.end[11:16]} 뒤에 체크할 수 있어요")

    def _asks(self, row: dict) -> dict:
        """하기 전에 한 번 더 물을 일: {"done": 완료로 바꿀 때, "delete": 지우거나 취소할 때}."""
        from margin import handover
        if row["status"] in DONE_STATUSES:
            return {}
        m = handover.unfinished(self.store, row, self.clock)
        if m:
            return {"delete": f"교사회의({m.span})가 아직 끝나지 않았어요. 지우면 인수인계 메모와 {m.end[11:16]} 복귀 요약이 나오지 않아요."}
        due = row["deadline"]
        if row["item"] == "투약" and due and self.clock < handover.minus(due, EARLY_MED_MIN):
            return {"done": f"{due[11:16]}에 먹일 약인데 지금은 {self.clock[11:16]}이에요. 벌써 먹였나요? "
                            f"투약보고서에 {self.clock[11:16]}에 먹인 것으로 적혀요."}
        return {}

    def _need_yes(self, row: dict, what: str, confirmed: bool) -> bool:
        """한 번 더 물어야 하는데 선생님이 아직 답하지 않았으면 막는다. 묻고 나서 하는 일이면 True."""
        ask = self._asks(row).get(what)
        if ask and not confirmed:
            raise ValueError(ask)
        return bool(ask)

    def check(self, ledger_id: int, confirmed: bool = False) -> dict:
        """할 일 목록의 동그라미 체크 = 선생님이 그 일을 했다는 기록 (대본의 투약·하원 체크와 같은 길)."""
        from margin.guards import MED_CHECK_BLOCKED, med_needs_form
        with self.lock:
            r = self.store.ledger_row(ledger_id)
            if not r:
                raise ValueError("장부에 없는 줄입니다")
            if r["status"] in DONE_STATUSES:
                raise ValueError("이미 끝났거나 취소된 일이에요")
            if r["date"] > self.clock[:10]:
                raise ValueError("그날이 되면 체크할 수 있어요")
            self._block_unfinished_meeting(r)
            if med_needs_form(self.store, r):
                raise ValueError(MED_CHECK_BLOCKED)
            early = self._need_yes(r, "done", confirmed)
            self.n += 1
            child = r["child_id"] if r["child_id"] == "_class" else self.store.child(r["child_id"])["name"]
            action = {"투약": "med_check", "하원": "pickup_done"}.get(r["item"], "mark_done")
            ev = {"id": f"web{self.n}", "ts": self.clock, "type": "teacher_action", "action": action,
                  "child": child, "date": r["date"], "key": r["key"], "by": "선생님 (할 일 목록)"}
            if early:
                ev["early_confirmed"] = True
            if action == "mark_done":
                ev["item"] = r["item"]
            first_seq = len(self.log)
            self._process(ev, origin="teacher")
            return {"from_seq": first_seq}

    def edit_row(self, body: dict) -> dict:
        """선생님 수동 수정: 할 일 목록에서 줄 고치기(update)·추가(add)·삭제(delete = 취소로 남김)."""
        with self.lock:
            op = body.get("op", "update")
            if op not in ("update", "add", "delete"):
                raise ValueError("op는 update·add·delete 중 하나")
            st = self.store
            if op == "add":
                child, date, item = body.get("child") or "", body.get("date") or "", body.get("item") or ""
                if item not in ITEMS:
                    raise ValueError("항목을 골라 주세요")
                cid = st.child_id(child) if child == "_class" or st.child(child) else None
                if not cid:
                    raise ValueError("아이를 골라 주세요")
                keys = {r["key"] for r in st.read_ledger(child=cid, date=date, item=item)}
                key = "default" if "default" not in keys else next(f"manual{i}" for i in range(1, 999) if f"manual{i}" not in keys)
            else:
                r = st.ledger_row(int(body.get("ledger_id") or 0))
                if not r:
                    raise ValueError("장부에 없는 줄입니다")
                cid, date, item, key = r["child_id"], r["date"], r["item"], r["key"]
                if op == "update" and body.get("status") == "완료":
                    self._block_unfinished_meeting(r)
                    self._need_yes(r, "done", bool(body.get("confirmed")))
                if op == "delete" or body.get("status") == "취소됨":
                    self._need_yes(r, "delete", bool(body.get("confirmed")))
            if op != "delete" and not (body.get("content") or "").strip():
                raise ValueError("내용을 적어 주세요")
            if body.get("status") and body["status"] not in STATUSES:
                raise ValueError("알 수 없는 상태")
            self.n += 1
            ev = {"id": f"web{self.n}", "ts": self.clock, "type": "teacher_edit", "op": op,
                  "child": cid, "date": date, "item": item, "key": key}
            for k in ("content", "status"):
                if body.get(k):
                    ev[k] = body[k].strip()
            if "time" in body:   # "HH:MM" 또는 빈 값(시각 없음)
                t = (body.get("time") or "").strip()
                ev["deadline"] = f"{date}T{t}:00+09:00" if re.fullmatch(r"\d{2}:\d{2}", t) else None
            first_seq = len(self.log)
            self._process(ev, origin="teacher")
            return {"from_seq": first_seq}

    def confirm_med_form(self, body: dict) -> dict:
        """보류된 약의 첫 번째 확인: 서명된 의뢰서를 받았다고 적고 할 일로 옮긴다. 투약 완료 체크는 그다음에 따로."""
        from margin.guards import med_needs_form
        with self.lock:
            r = self.store.ledger_row(int(body.get("ledger_id") or 0))
            if not r or not med_needs_form(self.store, r):
                raise ValueError("의뢰서 확인이 필요한 약이 아니에요")
            f = {k: " ".join(str(body.get(k) or "").split())[:40] for k in ("medicine", "dose", "time", "storage")}
            missing = [name for k, name in (("medicine", "약 이름"), ("dose", "용량"), ("time", "시각"), ("storage", "보관")) if not f[k]]
            if missing:
                raise ValueError(f"의뢰서를 보고 {', '.join(missing)}도 적어 주세요")
            if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", f["time"]):
                raise ValueError("시각을 다시 확인해 주세요")
            self.n += 1
            ev = {"id": f"web{self.n}", "ts": self.clock, "type": "teacher_med_form", "ledger_id": r["id"],
                  "child": r["child_id"], "date": r["date"], "item": r["item"], "by": "선생님 (할 일 목록)",
                  "form": {"child": self.store.child(r["child_id"])["name"], "date": r["date"], "medicine": f["medicine"],
                           "dose": f["dose"], "times": [f["time"]], "count": 1, "storage": f["storage"], "signature": True}}
            first_seq = len(self.log)
            self._process(ev, origin="teacher")
            return {"from_seq": first_seq}

    # ------------------------------------------------------------------ 온보딩 · 알림 설정 · 반 기본값
    def set_prefs(self, p: dict) -> dict:
        """알림 설정 (온보딩 포함). 장부의 결정 기록에 남고, 처음부터 다시 재생해도 유지된다."""
        from margin import prefs
        with self.lock:
            p = {k: v for k, v in (p or {}).items() if k in prefs.DEFAULTS}
            prefs.normalize({**prefs.load(self.store), **p})   # 잘못된 값은 기록 전에 막는다
            self._remember({"type": "teacher_prefs", "prefs": p})
            return self._teacher_event({"type": "teacher_prefs", "prefs": p})

    def set_baseline(self, body: dict) -> dict:
        """반 기본값: {"confirm": true} 전체 확인, 또는 {"child", "pickup_time"?, "guardians"?, "allergies"?, "regular_meds"?}."""
        with self.lock:
            if body.get("confirm"):
                ev = {"type": "teacher_baseline", "confirm": True}
            else:
                if not body.get("child") or not self.store.child(body["child"]):
                    raise ValueError("아이를 골라 주세요")
                ev = {"type": "teacher_baseline", "child": self.store.child(body["child"])["id"]}
                for k in ("pickup_time", "guardians", "allergies", "regular_meds"):
                    if k in body:
                        ev[k] = body[k]
                if "pickup_time" in ev and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(ev["pickup_time"])):
                    raise ValueError("하원 시각은 16:00 처럼 적어 주세요")
            self._remember(ev)
            return self._teacher_event(ev)

    def _remember(self, body: dict) -> None:
        if body.get("type") == "teacher_prefs":   # 설정은 마지막 것만 남기면 된다 (반 기본값은 아이마다 쌓인다)
            merged = {}
            for b in self.setup:
                if b["type"] == "teacher_prefs":
                    merged.update(b["prefs"])
            merged.update(body["prefs"])
            self.setup = [b for b in self.setup if b["type"] != "teacher_prefs"] + [{"type": "teacher_prefs", "prefs": merged}]
        else:
            self.setup.append(body)

    def _teacher_event(self, body: dict) -> dict:
        self.n += 1
        first_seq = len(self.log)
        self._process({**body, "id": f"web{self.n}", "ts": self.clock}, origin="teacher")
        return {"from_seq": first_seq}

    UNDOABLE = ("teacher_action", "teacher_edit", "teacher_decision", "teacher_med_form")

    def undo(self, event_id: str | None = None, ledger_id: int | None = None) -> dict:
        """선생님 되돌림 (실행 취소). event_id = 방금 한 일 (알림의 '실행 취소'),
        ledger_id = 체크된 동그라미를 다시 누름 → 그 줄을 끝냄으로 만든 선생님 체크를 되돌린다."""
        with self.lock:
            by_id = {l["event"]["id"]: l["event"] for l in self.log}
            if ledger_id is not None:
                hist = [h for h in self.store.ledger_history(int(ledger_id))
                        if h.get("event_id") in by_id and by_id[h["event_id"]]["type"] in self.UNDOABLE
                        and h["event_id"] not in self.undone]
                if not hist:
                    raise ValueError("되돌릴 선생님 체크가 없어요")
                event_id = hist[-1]["event_id"]
            tgt = by_id.get(event_id or "")
            if not tgt or tgt["type"] not in self.UNDOABLE:
                raise ValueError("되돌릴 수 있는 선생님 일이 아니에요")
            if event_id in self.undone:
                raise ValueError("이미 되돌린 일이에요")
            self.n += 1
            ev = {"id": f"web{self.n}", "ts": self.clock, "type": "teacher_undo", "target": tgt}
            first_seq = len(self.log)
            outs = self._process(ev, origin="teacher")
            if not any(o.reason_code == "undo_blocked" for o in outs):
                self.undone.add(event_id)
            return {"from_seq": first_seq}

    def inject(self, sender: str, text: str, at: str | None) -> dict:
        with self.lock:
            self.n += 1
            spec = f"{sender.strip()}: {text.strip()}"
            if at and len(at) == 16:
                at_full = at + ":00+09:00"
            else:
                at_full = at
            ev = parse_inject(spec, None, self.clock, self.n)
            ev["id"] = f"inj{self.n}"
            first_seq = len(self.log)
            if at_full and at_full > self.clock:
                ev["ts"] = at_full   # 미래 시각이면 큐에 끼워 두고, 그 시각이 되면 재생된다
                self.queue.append(ev)
                self.queue.sort(key=lambda e: e["ts"])
                return {"from_seq": first_seq, "queued": True}
            self._process(ev, origin="inject")
            return {"from_seq": first_seq, "queued": False}

    def snapshot(self) -> dict:
        from margin import prefs
        from margin.guards import med_form_for, med_needs_form
        from margin.rules import med_hint
        with self.lock:
            st = self.store
            p = prefs.load(st)
            waiting: dict[str, int] = {}
            for d in prefs.pending(st):
                at = d["details"]["route"]["deliver_at"]
                waiting[at] = waiting.get(at, 0) + 1
            kids = {c["id"]: c for c in st.children()}
            allergies = {cid: [a["allergen"] for a in st.allergies(cid)] for cid in kids}
            base = {cid: st.baseline(cid) for cid in kids}   # 반 기본값 (온보딩·설정 화면)
            ledger = st.read_ledger()
            for r in ledger:
                if med_needs_form(st, r):   # 폰: 동그라미를 누르면 체크 대신 '서명된 의뢰서를 받았나요?'
                    src = med_form_for(st, r)
                    r["needs_form"] = med_hint(r["content"], r["key"], r["deadline"], src and src["raw"].get("form"))
                asks = self._asks(r)
                if asks:
                    r["ask"] = asks   # 폰: 이 일을 하기 전에 한 번 더 묻는 말
                r["history"] = [{"at": h["at"], "event_id": h["event_id"], "result": h["result"],
                                 "content": (h["after"] or {}).get("content"),
                                 "status": (h["after"] or {}).get("status")} for h in st.ledger_history(r["id"])]
            names = {c["id"]: c["name"] for c in kids.values()}
            names["_class"] = "반 전체"
            drafts = st.drafts()
            for d in drafts:
                d["child_name"] = names.get(d["child_id"])
            nxt = self.queue[0] if self.queue else None
            return {
                "build": BUILD,
                "version": f"{self.epoch}:{len(self.log)}:{self.agent}:{self.decisions}",
                "agent": self.agent, "decisions": self.decisions, "has_key": models.has_api_key(),
                "tracing": tracing.status(), "clock": self.clock, "connected_at": st.get_state("connected_at"),
                "remaining": len(self.queue), "meeting": _meeting_badge(st, self.clock),
                "next": {"id": nxt["id"], "ts": nxt["ts"], "type": nxt["type"]} if nxt else None,
                "children": [{"id": c["id"], "name": c["name"], "pickup_time": c["pickup_time"],
                              "allergies": allergies[c["id"]], "guardians": base[c["id"]]["guardians"],
                              "regular_meds": base[c["id"]]["regular_meds"],
                              "allergy_notes": base[c["id"]]["allergies"]} for c in kids.values()],
                "prefs": p, "prefs_summary": prefs.describe(p),
                "class_now": {"span": prefs.class_span(p), "end": p["class_time"]["end"]} if prefs.in_class(p, self.clock) else None,
                "digest_waiting": [{"deliver_at": k, "count": n} for k, n in sorted(waiting.items())],
                "logged_only": len(prefs.logged_only(st, self.clock[:10])),
                "items": ITEMS, "ledger": ledger, "drafts": drafts, "log": self.log,
                "sent": st.sent_snapshots(), "scenes": SCENES, "inject_examples": INJECT_EXAMPLES,
                "contacts": [dict(r) for r in st.conn.execute(
                    "SELECT c.name, c.role, MIN(i.identifier) AS identifier FROM contacts c "
                    "JOIN contact_identifiers i ON i.contact_id=c.id WHERE i.identifier LIKE '010-%' "
                    "GROUP BY c.id ORDER BY c.role, c.name")],
            }


def _meeting_badge(st, clock: str) -> dict | None:
    """시계 옆 표시: 회의 15분 전부터 '곧 교사회의', 회의 중에는 '교사회의 중 · 박선생님 담당'."""
    from margin import handover
    for m in handover.meetings(st, clock[:10]):
        if handover.minus(m.start, handover.LEAD_MIN) <= clock < m.end:
            return {"span": m.span, "short": m.short, "phase": "now" if m.active(clock) else "soon"}
    return None


DONE_STATUSES = ("완료", "취소됨", "거절됨")

# 화면 주소: / 공책(에이전트의 속) · /teacher 선생님 폰 (홈 화면에 추가 가능) · /split 영상용 나란히 보기
PAGES = {"/teacher": "/teacher.html", "/teacher/": "/teacher.html", "/split": "/split.html", "/split/": "/split.html"}


def make_handler(demo: Demo):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):   # 조용히
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):   # 브라우저가 먼저 끊음 (새로고침 등): 조용히 넘긴다
                pass

        def _job(self, fn, label: str):
            """작업을 백그라운드로 시작하고 잠깐 기다린다. 금방 끝나면(오프라인) 바로 결과, 아니면 running."""
            try:
                t = demo.start(fn, label)
            except BusyError as e:
                return self._json({"error": str(e)}, 409)
            t.join(timeout=1.5)
            if t.is_alive():
                return self._json({"running": True, "state": demo.state()})
            if demo.job_error:
                return self._json({"error": demo.job_error, "state": demo.state()}, 500)
            return self._json({**(demo.job_result or {}), "state": demo.state()})

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, ensure_ascii=False, default=str).encode(), "application/json; charset=utf-8")

        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/api/state":
                return self._json(demo.state())
            path = PAGES.get(path, path)
            f = (STATIC / ("index.html" if path == "/" else path.lstrip("/"))).resolve()
            if STATIC.resolve() not in f.parents or not f.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = ("application/manifest+json" if f.suffix == ".webmanifest"
                     else mimetypes.guess_type(f.name)[0] or "application/octet-stream")
            if ctype.startswith("text/") or ctype.endswith("javascript"):
                ctype += "; charset=utf-8"
            self._send(200, f.read_bytes(), ctype)

        def do_POST(self):
            path = self.path.split("?")[0]
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            label = {"/api/step": "판단하는 중", "/api/decide": "선생님 결정을 반영하는 중",
                     "/api/inject": "끼워 넣은 메시지를 판단하는 중",
                     "/api/check": "할 일을 체크하는 중", "/api/med_form": "의뢰서를 확인하는 중", "/api/edit": "장부를 고치는 중",
                     "/api/undo": "되돌리는 중", "/api/prefs": "알림 설정을 바꾸는 중",
                     "/api/baseline": "반 기본값을 바꾸는 중"}.get(path)
            try:
                if path == "/api/step":
                    return self._job(lambda: demo.step(body.get("mode", "one"), body.get("until")), label)
                elif path == "/api/decide":
                    return self._job(lambda: demo.decide(int(body["draft_id"]), body.get("decision") == "approve",
                                                         body.get("reason"), body.get("content")), label)
                elif path == "/api/edit":
                    return self._job(lambda: demo.edit_row(body), label)
                elif path == "/api/undo":
                    lid = body.get("ledger_id")
                    return self._job(lambda: demo.undo(body.get("event_id"), int(lid) if lid is not None else None), label)
                elif path == "/api/prefs":
                    return self._job(lambda: demo.set_prefs(body.get("prefs") or {}), label)
                elif path == "/api/baseline":
                    return self._job(lambda: demo.set_baseline(body), label)
                elif path == "/api/med_form":
                    return self._job(lambda: demo.confirm_med_form(body), label)
                elif path == "/api/check":
                    return self._job(lambda: demo.check(int(body["ledger_id"]), bool(body.get("confirmed"))), label)
                elif path == "/api/inject":
                    if not body.get("sender") or not body.get("text"):
                        return self._json({"error": "보낸 사람과 내용을 모두 적어 주세요"}, 400)
                    return self._job(lambda: demo.inject(body["sender"], body["text"], body.get("at")), label)
                elif demo.job is not None:
                    return self._json({"error": "판단이 끝난 뒤에 바꿀 수 있어요"}, 409)
                elif path == "/api/reset":
                    agent = body.get("agent") or demo.agent
                    if agent == "live" and not models.has_api_key():
                        return self._json({"error": "live 모드에는 ANTHROPIC_API_KEY 환경 변수가 필요합니다. "
                                                    "키를 export 한 뒤 python web.py 를 다시 실행해 주세요."}, 400)
                    demo.reset(agent, body.get("decisions"))
                    r = {"from_seq": 0}
                elif path == "/api/mode":
                    demo.decisions = "manual" if body.get("decisions") == "manual" else "script"
                    r = {"from_seq": len(demo.log)}
                else:
                    return self._json({"error": "없는 주소"}, 404)
            except Exception as e:   # 화면에 그대로 보여 준다
                traceback.print_exc()
                return self._json({"error": error_text(e)}, 500)
            return self._json({**r, "state": demo.state()})

    return Handler


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return   # 브라우저가 연결을 먼저 끊은 것. 에러 아님
        super().handle_error(request, client_address)


def main(argv=None):
    load_env()  # 프로젝트 폴더의 .env (있으면)
    p = argparse.ArgumentParser(description="Margin 웹 데모")
    p.add_argument("--agent", choices=["offline", "live", "none"], default="offline")
    p.add_argument("--decisions", choices=["script", "manual"], default="script",
                   help="script: 대본의 선생님 결정대로 · manual: 승인/거절을 화면에서 직접")
    p.add_argument("--models", choices=["fast", "opus"],
                   help="live 모델 배치. fast(기본): 메인·해석 Sonnet, 정정 분석가 Opus · opus: 전부 Opus")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8000)))
    p.add_argument("--open", action="store_true", help="브라우저를 자동으로 연다")
    a = p.parse_args(argv)
    if a.models:
        os.environ["MARGIN_MODELS"] = a.models
    if a.agent == "live" and not models.has_api_key():
        sys.exit("--agent live 에는 ANTHROPIC_API_KEY 환경 변수가 필요합니다.")
    demo = Demo(a.agent, a.decisions)
    srv = QuietServer((a.host, a.port), make_handler(demo))
    url = f"http://{a.host}:{a.port}"
    print(f"Margin 웹 데모 · {url} · 에이전트: {a.agent}" + (f" · {tracing.status()}" if tracing.status() else ""))
    print(f"  공책(에이전트의 속) {url}/ · 선생님 폰 {url}/teacher · 영상용 나란히 보기 {url}/split")
    if a.host in ("127.0.0.1", "localhost"):
        print("  휴대폰으로 보려면 같은 와이파이에서 --host 0.0.0.0 으로 실행하고 http://<이 컴퓨터 IP>:%d/teacher" % a.port)
    if a.agent == "live":
        print(f"모델 ({models.preset_name()}): {models.summary()}")
    if a.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tracing.flush()


if __name__ == "__main__":
    main()
