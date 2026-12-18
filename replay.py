#!/usr/bin/env python3
"""가상 시계로 이벤트를 시간순 재생한다.

    python replay.py                                  # 기본 데이터 3.5일치 재생
    python replay.py --quiet                          # 알림만 보기
    python replay.py --inject "010-0000-1101: 오늘 서아 쉬어요" --at 2026-12-15T08:00
    python replay.py --inject "시우 엄마: 선생님 감사해요"       # 연락처 이름도 발신자로 쓸 수 있음
    python replay.py --db margin.db                   # 장부를 파일로 남김
    python replay.py --agent live                     # Claude로 실제 실행 (ANTHROPIC_API_KEY 필요)
    python replay.py --agent none                     # 에이전트 없이 1단계 코드 경로만

--agent offline(기본): 같은 Deep Agent 그래프를 오프라인 정책 모델로 돌린다 (API 키 불필요, 결정론적).
--agent live: 메인 에이전트·해석기 = Claude Sonnet 5.5, 정정 분석가 = Claude Opus 5.5, 문장 다듬기 = Claude Haiku 5.5
              (--models opus 로 전부 Opus. 자세한 배치는 margin/models.py)
LangSmith 추적: LANGSMITH_TRACING=true LANGSMITH_API_KEY=... [LANGSMITH_PROJECT=margin]
"""
from __future__ import annotations

import argparse
import os
import json
import sys
from collections import Counter
from pathlib import Path

from margin import MessageInterpreter, Pipeline, Store
from margin.envfile import load_env

ROOT = Path(__file__).parent
DATA = ROOT / "data"

TAGS = {"alert": "알림", "silence": "침묵", "baseline": "기준선", "record": "기록", "pending": "대기"}


def load_events(path: str | Path) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def parse_inject(spec: str, at: str | None, last_ts: str, n: int) -> dict:
    """'<발신자>: <본문>' → message 이벤트. 첫 ': '(콜론+공백)에서 나눈다."""
    if ": " not in spec:
        raise SystemExit(f'--inject 형식은 "<발신자>: <본문>" 입니다: {spec!r}')
    sender, text = spec.split(": ", 1)
    ts = at or last_ts
    if len(ts) == 16:  # YYYY-MM-DDTHH:MM
        ts += ":00+09:00"
    return {"id": f"inj{n}", "ts": ts, "type": "message", "channel": "inject", "sender": sender.strip(),
            "text": text.strip()}


def build(events: list[dict], injects: list[str], at: str | None) -> list[dict]:
    last_ts = max(e["ts"] for e in events) if events else "2026-12-14T09:00:00+09:00"
    extra = [parse_inject(s, at, last_ts, i) for i, s in enumerate(injects, 1)]
    # 같은 시각이면 원래 이벤트 다음에 끼운다 (안정 정렬)
    return sorted(events + extra, key=lambda e: e["ts"])


def make_pipeline(store: Store, interpretations: str | Path, agent: str = "offline",
                  preset: str | None = None) -> Pipeline:
    if agent == "none":
        return Pipeline(store, MessageInterpreter.from_file(interpretations))
    from margin.agent import AgentRunner
    if agent == "offline":
        from margin.offline import offline_models
        main, analyst = offline_models()
        interp = MessageInterpreter.from_file(interpretations)
        runner = AgentRunner(store, main_model=main, analyst_model=analyst, interpreter=interp)
    elif agent == "live":
        from margin import models
        from margin.agent import live_runner
        if not models.has_api_key():
            raise SystemExit("--agent live 에는 ANTHROPIC_API_KEY 환경 변수가 필요합니다. "
                             "(`ant auth login` 로그인은 langchain-anthropic이 읽지 않습니다. "
                             "console.anthropic.com 에서 키를 만들어 export ANTHROPIC_API_KEY=... 로 넣어 주세요)")
        runner = live_runner(store, str(interpretations), preset)
        interp = runner.interpreter
    else:
        raise SystemExit(f"알 수 없는 --agent: {agent}")
    return Pipeline(store, interp, agent=runner)


def run(events: list[dict], *, reference: str | Path, interpretations: str | Path, db: str = ":memory:",
        out=sys.stdout, quiet: bool = False, agent: str = "offline"):
    from margin import tracing
    store = Store(db)
    store.load_reference(reference)
    pipe = make_pipeline(store, interpretations, agent)
    if tracing.status():
        print(tracing.status(), file=out)
    if agent == "live":
        from margin import models
        print(f"모델 ({models.preset_name()}): {models.summary()}", file=out)
    try:
        return _run(pipe, store, events, out, quiet)
    finally:
        tracing.flush()   # 짧게 끝나는 CLI: 남은 LangSmith 추적을 보내고 끝낸다


def _run(pipe, store, events, out, quiet):
    all_outs = []
    day = last_ev = None
    for ev in events:
        outs = pipe.process(ev)
        all_outs += outs
        for o in outs:
            if quiet and o.action != "alert":
                continue
            if ev["ts"][:10] != day:
                day = ev["ts"][:10]
                print(f"\n── {day} ──", file=out)
            src = store.read_message(ev["id"])["text"] or ev["type"]
            if ev["id"] != last_ev and ev["type"] in ("message", "med_form") and not quiet:
                print(f"{ev['ts'][11:16]} ▸ {ev['id']} {ev.get('sender')}: {src[:70]}", file=out)
            last_ev = ev["id"]
            mark = " ↳" if o.reason_code == "cascade_change" or (o.details or {}).get("cascade") else ""
            print(f"{ev['ts'][11:16]} [{TAGS.get(o.action, o.action)}]{mark} {o.reason}", file=out)
            if quiet and o.action in ("alert", "pending") and ev["type"] in ("message", "med_form"):
                print(f"        ↳ {ev['id']} {ev.get('sender')}: {src[:70]}", file=out)
    counts = Counter(o.action for o in all_outs)
    print("\n요약: " + ", ".join(f"{TAGS.get(k, k)} {v}" for k, v in counts.most_common())
          + f" (이벤트 {len(events)}개)", file=out)
    waiting = store.drafts(status="초안")
    if waiting:
        print("승인 대기 초안: " + " / ".join(f"{d['recipient']}·{d['kind'].replace('_', ' ')}" for d in waiting),
              file=out)
    return store, all_outs


def main(argv=None):
    load_env()  # 프로젝트 폴더의 .env (있으면)
    p = argparse.ArgumentParser(description="Margin 리플레이")
    p.add_argument("--events", default=DATA / "events.jsonl")
    p.add_argument("--reference", default=DATA / "reference.json")
    p.add_argument("--interpretations", default=DATA / "interpretations.json")
    p.add_argument("--db", default=":memory:", help="SQLite 파일 경로 (기본: 메모리)")
    p.add_argument("--inject", action="append", default=[], metavar='"<발신자>: <본문>"',
                   help="이벤트 하나를 같은 파이프라인으로 끼워 넣는다 (여러 번 가능)")
    p.add_argument("--at", help="끼워 넣을 시각 (예: 2026-12-15T08:00). 기본: 마지막 이벤트 시각")
    p.add_argument("--quiet", action="store_true", help="알림만 출력")
    p.add_argument("--agent", choices=["offline", "live", "none"], default="offline",
                   help="offline: 오프라인 정책 모델(기본) · live: Claude · none: 에이전트 없이 코드 경로")
    p.add_argument("--models", choices=["fast", "opus"],
                   help="live 모델 배치. fast(기본): 메인·해석 Sonnet, 정정 분석가 Opus · opus: 전부 Opus (이전 방식)")
    a = p.parse_args(argv)
    if a.models:
        os.environ["MARGIN_MODELS"] = a.models
    if a.db != ":memory:" and Path(a.db).exists():
        Path(a.db).unlink()  # 재생은 항상 빈 장부에서 시작 (재현성)
    events = build(load_events(a.events), a.inject, a.at)
    run(events, reference=a.reference, interpretations=a.interpretations, db=a.db, quiet=a.quiet, agent=a.agent)


if __name__ == "__main__":
    main()
