# Margin

> 키즈노트는 기록하고, 우리는 기억하고 판단한다.

만 2세반 담임 선생님을 위한 에이전트. 들어오는 메시지마다 딱 하나만 묻는다: **"이 메시지 때문에 장부가 바뀌나?"**
바뀌면 알리고, 안 바뀌면 침묵한다. 모든 침묵에는 이유가 기록된다.

LangChain KR Deep Agents 해커톤 제출작. **모든 데이터는 합성 데이터, 가명이다.**

## 지금 단계 (1단계: 장부 + 리플레이, LLM 없음)

| 구성 | 파일 |
| --- | --- |
| SQLite 장부 | `margin/store.py` |
| 이벤트 파이프라인 (관계자 필터 → 중복 → 해석 → 장부 갱신) | `margin/pipeline.py` |
| 결정론적 규칙 (아이 이름 언급, 투약의뢰서 필수 항목, 하원 보호자 대조) | `margin/rules.py` |
| 2단계 Deep Agent용 도구 | `margin/tools.py` |
| 리플레이 CLI | `replay.py` |
| 기준 정보 / 이벤트 / 해석 녹화본 | `data/reference.json`, `data/events.jsonl`, `data/interpretations.json` |

### 실행

```bash
python replay.py                 # 12/13(연결 전 이력) ~ 12/16, 이벤트 39개 재생
python replay.py --quiet         # 알림만
python replay.py --inject "010-7777-1234: 서아 오늘 제가 데리러 가요" --at 2026-12-14T08:30
python replay.py --inject "시우 엄마: 오늘 일찍 데리러 갈게요"   # 연락처 이름도 발신자로 가능
python replay.py --db margin.db  # 장부를 파일로 남겨 sqlite3로 열어보기

pip install pytest && python -m pytest
```

의존성은 표준 라이브러리뿐이다 (테스트만 pytest).

## 장부

**핵심 테이블 3개**

1. `ledger` — 아이 / 날짜 / 항목 / 내용 / 상태 / 기한 / 근거(원문 이벤트 id + 인용)
   - 항목: `출석` `투약` `대체식` `하원` `일반업무` (반 전체 항목은 아이 `_class`)
   - 상태: `초안 → 예정 → 전송됨 → 확인됨 → 완료`, 그리고 `취소됨` `보류` `거절됨`
2. `sent_snapshots` — 받는 사람 / 날짜분 / 내용 요약 / 보낸 시각. 같은 내용은 다시 보내지 않고 변경분만 비교
3. 기준 정보 — `children`, `guardians`(인계 가능 보호자), `contacts` + `contact_identifiers`(관계자 필터), `allergies`, `settings`(투약의뢰서 필수 항목)

보조: `events`(원문), `ledger_history`(변경 이력), `decisions`(알림·침묵·보류 기록과 이유), `state`(첫 연결 시각).

`update_ledger`는 다음 중 하나를 돌려준다.

| result | 뜻 |
| --- | --- |
| `created` / `updated` | 장부가 바뀜 → 알림 |
| `no_change` | 내용·상태·기한이 그대로 → 침묵 |
| `reconfirm_required` | 이미 `전송됨`/`확인됨`인 작업이 번복됨 → 조용히 되돌리지 않고 `보류` + 재준비 확인 요청 |

근거 인용은 원문에 **글자 그대로** 있어야 한다. 아니면 반영하지 않고 보류한다.

## 코드 규칙 (LLM 아님)

| 규칙 | 결과 | 테스트 |
| --- | --- | --- |
| 연락처에 없는 발신자 | 내용을 읽지 않고 침묵 (`sender_not_contact`) | `test_non_contact_is_ignored_with_reason` |
| 모르는 발신자가 우리 반 아이 이름을 언급 | 하원 `보류` + "보호자 확인 필요" 알림 | `test_unknown_sender_naming_child_needs_guardian_check` |
| 같은 날 같은 관계자가 같은 내용 재전송 (채널 무관) | 침묵 (`duplicate_message`) | `test_exact_resend_is_silent_duplicate` |
| 다른 말로 같은 소식 (카톡 + 키즈노트) | 장부 변화 없음 → 침묵 (`ledger_unchanged`) | `test_same_news_on_second_channel_is_silent_no_ledger_change` |
| 첫 연결 전 이력 | 장부에 기준선으로만, 알림 없음 | `test_baseline_sends_no_alerts` |
| 기준 이력 안의 오늘 할 일 | 연결 시 올라옴 | `test_baseline_keeps_today_med_request` |
| 기한이 지났는데 완료 아님 | 한 번만 알림 (`overdue`) | `test_overdue_med_alerts_once` |
| 투약의뢰서 필수 항목 누락 (서명 등) | 투약 리스트 `보류` + 알림 | `test_med_form_without_signature_is_held` |
| 등록 보호자가 미등록 인계자를 알림 | 하원 전 알림 (전화 확인 불필요) | `test_unregistered_pickup_from_registered_parent_is_notice` |

## 리플레이 데이터

`data/events.jsonl`에는 **사실만** 있다. "투약 미체크" 같은 판단은 없다. 시계(`tick`)는 시각만 내고, 미체크를 찾는 것은 코드의 일이다 (`test_events_are_facts_only`).

이벤트 종류: `message`(kakao / sms / kidsnote / call_transcript), `med_form`(정형 투약의뢰서), `tick`, `connect`(첫 연결), `teacher_action`(선생님 체크), `teacher_sent`(선생님이 보낸 것).

들어 있는 장면: 어제 들어온 오늘자 투약의뢰서(기준 이력), 서명 없는/있는 의뢰서, 카톡+키즈노트 중복 결석, 같은 메시지 재전송, 결석 번복 "늦게라도 갈게요", 엄마가 알린 삼촌 하원, 모르는 번호의 "지우 삼촌인데요", 이름 없는 통화 기록, 원장님 교사회의 공지, 13:30 투약 기한 초과, 친구 단톡·광고·택배 문자.

### 해석 녹화본

메시지를 장부 변경으로 바꾸는 '해석'은 2단계 LLM의 일이다. 1단계에서는 `data/interpretations.json`(카세트)에서 읽는다. 녹화본에 없는 관계자 메시지(예: `--inject`)는 `pending`(해석 대기)으로 남는다. 투약의뢰서는 정형 양식이라 코드가 직접 읽는다.

## 2단계로 넘길 인터페이스

```python
from margin import Store, Pipeline, make_tools
tools = make_tools(store)
tools.read_ledger(child, date)
tools.update_ledger(child, date, item, content, status, evidence_event_id, evidence_quote, key="default", deadline=None)
tools.search_decisions(child=None, since=None, item=None)   # 결정 기록 + 장부 변경 이력 + 보낸 스냅샷
tools.read_message(event_id)
```

`Pipeline(store, interpreter)`의 `interpreter`는 `interpret(event, store) -> list[dict] | None` 프로토콜이다. 2단계에서 `RecordedInterpreter`를 Deep Agent(`interpret_message`, `draft_message`, 서브에이전트 `correction-analyst`)로 바꾼다.

## 아직 안 하는 것 (2단계 이후)

- 결석 → 대체식·투약 취소 같은 **연쇄 반영** (correction-analyst 몫. 장부의 `reconfirm_required`는 이미 준비됨)
- 승인/거절 흐름, `send_message` + `interrupt_on`, 거절한 건 다시 묻지 않기
- 알레르기 번호 대조, 식단
- LangSmith 트레이스
