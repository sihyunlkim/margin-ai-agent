"""모델 설정: 역할마다 모델을 따로 둔다 (속도와 판단 품질을 나눠서).

    역할          기본 (fast)                      opus (되돌리기용)
    main         claude-sonnet-5-5 · medium       claude-opus-5-5 · high    메인 에이전트 (도구 고르기, 절차 따르기)
    interpret    claude-sonnet-5-5 · medium       claude-opus-5-5 · high    interpret_message 구조화 출력
    analyst      claude-opus-5-5   · high         claude-opus-5-5 · high    correction-analyst (번복 연쇄 판단)
    writer       claude-haiku-5-5  · low          claude-haiku-5-5 · low    draft_message 문장 다듬기

정정 분석가(결석 번복 연쇄)는 어느 프리셋에서도 Opus다. 판단 품질이 가장 중요한 곳이라 싼 모델로 내리지 않는다.
'하지 않는 일'은 모델과 무관하게 코드 가드가 지킨다 (guards.py, drafts.py, agent.py).

바꾸는 법 (환경 변수, 또는 replay.py / web.py 의 --models)
    MARGIN_MODELS=fast|opus                 프리셋 (기본 fast)
    MARGIN_MAIN_MODEL=claude-opus-5-5       역할별 모델 (프리셋보다 우선)
    MARGIN_MAIN_EFFORT=high                 역할별 effort (low|medium|high|xhigh|max)
    MARGIN_SHOW_THINKING=0                  생각 요약 끄기 (기본: 메인·분석가의 생각 요약을 받아 화면에 흘려 보냄)
    MARGIN_HIGH_MODEL / MARGIN_LOW_MODEL    예전 이름. 설정되어 있으면 main·interpret·analyst / writer에 적용

Claude Opus 5.5 / Sonnet 5.5 / Haiku 5.5는 temperature를 받지 않고(400), 강제 tool_choice도 받지 않는다.
재현성은 temperature 대신 녹화본(data/interpretations.json)과 오프라인 정책 모델로 확보한다.

프롬프트 캐싱: 메인·정정 분석가는 deepagents가 기본으로 붙이는 AnthropicPromptCachingMiddleware가
도구 정의·시스템 프롬프트·대화 앞부분을 캐시한다 (5분). 해석기는 interpret.py가 고정 지시문에 cache_control을 건다.
"""
from __future__ import annotations

import os
from dataclasses import dataclass

ROLES = ("main", "interpret", "analyst", "writer")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"

PRESETS: dict[str, dict[str, tuple[str, str]]] = {
    # 정정 분석가 effort는 high 유지. medium은 bench.py --analyst-effort medium 에서 '회귀 없음'이 확인되면 바꾼다
    # (그 전에는 MARGIN_ANALYST_EFFORT=medium 으로 시험만).
    "fast": {"main": (SONNET, "medium"), "interpret": (SONNET, "medium"),
             "analyst": (OPUS, "high"), "writer": (HAIKU, "low")},
    "opus": {"main": (OPUS, "high"), "interpret": (OPUS, "high"),
             "analyst": (OPUS, "high"), "writer": (HAIKU, "low")},
}
DEFAULT_PRESET = "fast"

# 역할별 최대 출력. 메인·분석가는 생각 + 도구 호출, 해석은 JSON, 문장 다듬기는 짧은 문장.
MAX_TOKENS = {"main": 16000, "interpret": 8000, "analyst": 16000, "writer": 2000}
STREAM_ROLES = ("main", "analyst")   # 화면에 생각을 흘려 보낼 역할


@dataclass(frozen=True)
class RoleConfig:
    role: str
    model: str
    effort: str

    def label(self) -> str:
        return f"{self.model} · {self.effort}"


def has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def preset_name(preset: str | None = None) -> str:
    name = (preset or os.environ.get("MARGIN_MODELS") or DEFAULT_PRESET).strip().lower()
    if name not in PRESETS:
        raise ValueError(f"알 수 없는 모델 프리셋: {name} (가능: {', '.join(PRESETS)})")
    return name


def config(role: str, preset: str | None = None) -> RoleConfig:
    """역할 → (모델, effort). 우선순위: 역할별 환경 변수 > 예전 환경 변수 > 프리셋."""
    if role not in ROLES:
        raise ValueError(f"알 수 없는 역할: {role}")
    model, effort = PRESETS[preset_name(preset)][role]
    legacy = os.environ.get("MARGIN_LOW_MODEL" if role == "writer" else "MARGIN_HIGH_MODEL")
    model = os.environ.get(f"MARGIN_{role.upper()}_MODEL") or legacy or model
    effort = (os.environ.get(f"MARGIN_{role.upper()}_EFFORT") or effort).strip().lower()
    if effort not in EFFORTS:
        raise ValueError(f"MARGIN_{role.upper()}_EFFORT는 {EFFORTS} 중 하나")
    return RoleConfig(role, model, effort)


def show_thinking() -> bool:
    return os.environ.get("MARGIN_SHOW_THINKING", "1").strip().lower() not in ("0", "false", "no", "off")


def request_kwargs(role: str, preset: str | None = None) -> dict:
    """ChatAnthropic 생성 인자 (테스트에서 API 없이 확인할 수 있게 따로 둔다)."""
    c = config(role, preset)
    kw: dict = {"model": c.model, "max_tokens": MAX_TOKENS[role], "effort": c.effort}
    if role in STREAM_ROLES:
        # 스트리밍: 웹 화면이 생각과 도구 호출을 토큰 단위로 받는다 (총 시간은 같고, 기다림이 보이는 판단이 된다).
        kw["streaming"] = True
        if show_thinking():
            # Opus 5.5 / Sonnet 5.5는 생각 내용을 기본으로 비워서 보낸다. 요약을 받아야 화면에 보여 줄 수 있다.
            kw["thinking"] = {"type": "adaptive", "display": "summarized"}
    return kw


def build(role: str, preset: str | None = None):
    from langchain_anthropic import ChatAnthropic
    return ChatAnthropic(**request_kwargs(role, preset))


def summary(preset: str | None = None) -> str:
    """시작할 때 한 줄로 찍는 모델 배치."""
    return " / ".join(f"{r} {config(r, preset).label()}" for r in ROLES)


# ---------------------------------------------------------------------- 예전 이름 (호환)
def high_model(effort: str = "high"):
    """예전 호출부 호환: 정정 분석가 설정(Opus)으로 만든다."""
    return build("analyst")


def low_model():
    return build("writer")
