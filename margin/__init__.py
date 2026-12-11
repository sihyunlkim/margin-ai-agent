"""Margin: 만 2세반 담임 선생님의 아이별 하루 상태 장부 에이전트.

1단계: 결정론적 장부·필터 (store, pipeline, rules)
2단계: Deep Agent (agent: 메인 에이전트 + correction-analyst), 해석기(interpret), 초안·전송(drafts), 가드(guards)
"""
from .interpret import MessageInterpreter
from .pipeline import Outcome, Pipeline, RecordedInterpreter
from .store import Store
from .tools import make_tools

__all__ = ["MessageInterpreter", "Outcome", "Pipeline", "RecordedInterpreter", "Store", "make_tools"]
