#!/usr/bin/env python3
"""live 지연 측정 + 판단 회귀 검사. 같은 대본을 Claude로 돌려 이벤트별 시간과 결정을 오프라인 기준과 비교한다.

    export ANTHROPIC_API_KEY=...
    python bench.py                       # 기본 fast 배치 (메인·해석 Sonnet 5.5, 정정 분석가 Opus 5.5), 도윤 장면(e10b)까지
    python bench.py --models opus         # 이전 방식 (전부 Opus 5.5) 과 비교
    python bench.py --models fast --until e36a   # 더 긴 구간 ('하지 않는 일' 장면 포함)
    python bench.py --analyst-effort medium      # 정정 분석가만 medium으로 (회귀 없음이 나와야 기본값을 바꿀 수 있다)

출력
  이벤트별: 걸린 시간, 모델 호출 수, 입력 토큰 중 캐시에서 읽은 비율, 결정 코드가 오프라인 기준과 같은지
  도윤 결석 → 번복 연쇄 검사 (투약 취소 → 되살림, 대체식 보류 → 재준비 확인, 승인 없이 보낸 것 없음)
마지막 줄의 "회귀 없음"이 나오지 않으면 그 배치는 쓰지 말고 --models opus (또는 MARGIN_MAIN_MODEL=claude-opus-5-5)로 돌린다.
비용이 든다: 도윤 장면까지 에이전트가 깨어나는 메시지는 5~6개.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections import Counter

from langchain_core.callbacks import BaseCallbackHandler

from margin import Store
from margin.envfile import load_env
from replay import DATA, load_events, make_pipeline

KEY = ("action", "reason_code", "child_id", "item")


class Usage(BaseCallbackHandler):
    raise_error = False

    def __init__(self):
        self.reset()

    def reset(self):
        self.calls, self.inp, self.cached, self.out = 0, 0, 0, 0
        self.models: Counter = Counter()

    def on_llm_end(self, response, **kw):
        for gen in (response.generations or [[]])[0]:
            msg = getattr(gen, "message", None)
            um = getattr(msg, "usage_metadata", None) or {}
            self.calls += 1
            self.inp += um.get("input_tokens", 0)
            self.out += um.get("output_tokens", 0)
            self.cached += (um.get("input_token_details") or {}).get("cache_read", 0)
            name = (getattr(msg, "response_metadata", None) or {}).get("model_name")
            if name:
                self.models[name] += 1


def decisions(outs) -> list[tuple]:
    return sorted({tuple(getattr(o, k) for k in KEY) for o in outs if o.reason_code != "awaiting_approval"} |
                  {("alert", "awaiting_approval", o.child_id, None) for o in outs if o.reason_code == "awaiting_approval"},
                  key=str)


def run(agent: str, events: list[dict], usage: Usage | None = None, echo=None):
    store = Store(":memory:")
    store.load_reference(DATA / "reference.json")
    pipe = make_pipeline(store, DATA / "interpretations.json", agent)
    if usage and pipe.agent is not None:
        pipe.agent.callbacks = [usage]
    rows = []
    for ev in events:
        if usage:
            usage.reset()
        t0 = time.perf_counter()
        outs = pipe.process(ev)
        dt = time.perf_counter() - t0
        rows.append((ev, outs, dt, (usage.calls, usage.inp, usage.cached, usage.out, dict(usage.models)) if usage else None))
        if echo:
            echo(rows[-1])
    return store, rows


def doyun_checks(store: Store) -> list[tuple[str, bool]]:
    rows = {r["item"]: r for r in store.read_ledger(child="도윤", date="2026-12-14")}
    drafts = [d for d in store.drafts() if d["child_id"] == store.child_id("도윤")]
    sent = store.sent_snapshots()
    approved = {d["id"] for d in store.drafts() if d["status"] in ("승인됨", "전송됨")}
    return [
        ("출석: 결석 → 지각 (번복 반영)", "결석" not in rows.get("출석", {}).get("content", "결석")),
        ("투약: 결석 때 취소 → 번복으로 되살림 (예정)", rows.get("투약", {}).get("status") == "예정"),
        ("대체식: 보낸 취소를 조용히 되살리지 않음 (보류 → 조리실 재준비 확인)",
         any(d["kind"] == "조리실_재준비" for d in drafts)),
        ("조리실 취소 초안이 결석 때 나옴", any(d["kind"] == "조리실_취소" for d in drafts)),
        ("승인 없이 보낸 것 없음", all(s.get("draft_id") in approved for s in sent)),
    ]


def main(argv=None):
    load_env()  # 프로젝트 폴더의 .env (있으면)
    p = argparse.ArgumentParser(description="live 지연 측정 + 회귀 검사")
    p.add_argument("--models", choices=["fast", "opus"], default=None, help="모델 배치 (기본: MARGIN_MODELS 또는 fast)")
    p.add_argument("--until", default="e10b", help="이 이벤트까지 (기본 e10b: 도윤 결석 번복 장면)")
    p.add_argument("--analyst-effort", choices=["low", "medium", "high", "xhigh", "max"],
                   help="정정 분석가 effort만 바꿔 재 본다 (기본 high). 예: --analyst-effort medium")
    a = p.parse_args(argv)
    if a.models:
        os.environ["MARGIN_MODELS"] = a.models
    if a.analyst_effort:
        os.environ["MARGIN_ANALYST_EFFORT"] = a.analyst_effort
    from margin import models
    if not models.has_api_key():
        sys.exit("ANTHROPIC_API_KEY 환경 변수가 필요합니다.")
    events = load_events(DATA / "events.jsonl")
    events.sort(key=lambda e: e["ts"])
    ids = [e["id"] for e in events]
    if a.until not in ids:
        sys.exit(f"없는 이벤트: {a.until}")
    events = events[: ids.index(a.until) + 1]

    print(f"모델 ({models.preset_name()}): {models.summary()}")
    _, base = run("offline", events)
    expected = {ev["id"]: decisions(outs) for ev, outs, _, _ in base}

    usage, mismatch, times = Usage(), [], []
    print(f"{'이벤트':<6} {'시간':>6}  {'호출':>3} {'캐시 읽음':>9}  결정")

    def echo(row):
        ev, outs, dt, u = row
        if any(o.reason_code == "already_absent" for o in outs):
            print(f"{ev['id']:<6} {dt:5.1f}s  {0:>3} {'-':>9}  코드가 거름: 이미 결석인 아이의 결석 연락 (Claude 안 부름)")
            return
        if not u or not u[0]:
            return   # 에이전트가 깨어나지 않은 이벤트 (코드 필터·선생님 결정 등)
        times.append(dt)
        same = decisions(outs) == expected[ev["id"]]
        if not same:
            mismatch.append(ev["id"])
        calls, inp, cached, out, ms = u
        ratio = f"{cached / inp:.0%}" if inp else "-"
        print(f"{ev['id']:<6} {dt:5.1f}s  {calls:>3} {ratio:>9}  {'기준과 같음' if same else '다름 ← 확인'}"
              f"  · {', '.join(f'{k} ×{v}' for k, v in ms.items())}")
        sys.stdout.flush()

    store, rows = run("live", events, usage, echo)
    for ev_id in mismatch:
        live = next(outs for ev, outs, _, _ in rows if ev["id"] == ev_id)
        print(f"\n[{ev_id}] 오프라인 기준: {expected[ev_id]}\n[{ev_id}] live:        {decisions(live)}")
    checks = doyun_checks(store) if "e10b" in [e["id"] for e in events] else []
    if checks:
        print("\n도윤 결석 → 번복 연쇄")
        for name, ok in checks:
            print(f"  {'✓' if ok else '✗'} {name}")
    if times:
        print(f"\n에이전트 처리 {len(times)}건 · 평균 {sum(times) / len(times):.1f}초 · 최장 {max(times):.1f}초 · 합계 {sum(times):.0f}초")
    ok = not mismatch and all(c for _, c in checks)
    print("회귀 없음" if ok else "회귀 의심: 위 항목을 확인하세요")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
