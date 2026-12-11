import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from margin import Pipeline, RecordedInterpreter, Store  # noqa: E402
import replay  # noqa: E402

DATA = ROOT / "data"
D1 = "2026-12-14"


def ts(date: str, hm: str) -> str:
    return f"{date}T{hm}:00+09:00"


@pytest.fixture
def store():
    s = Store(":memory:")
    s.load_reference(DATA / "reference.json")
    return s


@pytest.fixture
def make_pipe(store):
    """해석 녹화본을 테스트마다 직접 넣는 파이프라인."""
    def _make(mapping=None, connected_at: str | None = ts(D1, "07:00")):
        pipe = Pipeline(store, RecordedInterpreter(mapping or {}))
        if connected_at:
            pipe.process({"id": "connect", "ts": connected_at, "type": "connect"})
        return pipe
    return _make


@pytest.fixture(scope="module")
def full_replay():
    events = replay.load_events(DATA / "events.jsonl")
    with open("/dev/null", "w") as devnull:
        store, outs = replay.run(events, reference=DATA / "reference.json",
                                 interpretations=DATA / "interpretations.json", out=devnull)
    return store, outs, events
