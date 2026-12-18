"""프로젝트 폴더의 .env 를 읽어 환경 변수로 넣는다 (외부 라이브러리 없이).

    ANTHROPIC_API_KEY=sk-ant-...
    LANGSMITH_TRACING=true

한 줄에 `이름=값` 하나. `#`으로 시작하는 줄과 빈 줄은 건너뛴다. 값의 앞뒤 따옴표는 뗀다.
이미 셸에 있는 환경 변수는 덮어쓰지 않는다. 파일이 없으면 아무것도 하지 않는다.
"""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: str | os.PathLike | None = None) -> list[str]:
    """읽어 들인 변수 이름 목록을 돌려준다 (값은 돌려주지 않는다)."""
    p = Path(path) if path else ROOT / ".env"
    if not p.is_file():
        return []
    loaded = []
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if not key or key in os.environ:
            continue
        os.environ[key] = value
        loaded.append(key)
    return loaded
