"""모델 설정. high 1종(해석·판단·정정 분석), low 1종(문장 다듬기).

Claude Opus 5.5 / Haiku 5.5. 이 모델들은 temperature를 받지 않고(400), 강제 tool_choice도 받지 않는다.
재현성은 temperature 대신 녹화본(data/interpretations.json)과 오프라인 정책 모델로 확보한다.
환경 변수로 바꿀 수 있다: MARGIN_HIGH_MODEL, MARGIN_LOW_MODEL.
"""
from __future__ import annotations

import os

HIGH_MODEL = os.environ.get("MARGIN_HIGH_MODEL", "claude-opus-5-5")
LOW_MODEL = os.environ.get("MARGIN_LOW_MODEL", "claude-haiku-5-5")


def has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def high_model(effort: str = "high"):
    from langchain_anthropic import ChatAnthropic
    return ChatAnthropic(model=HIGH_MODEL, max_tokens=16000, effort=effort)


def low_model():
    from langchain_anthropic import ChatAnthropic
    return ChatAnthropic(model=LOW_MODEL, max_tokens=2000, effort="low")
