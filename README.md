# Margin

> 키즈노트는 기록하고, 우리는 기억하고 판단한다.

만 2세반 담임 선생님을 위한 에이전트. 들어오는 메시지마다 딱 하나만 묻는다: **"이 메시지 때문에 장부가 바뀌나?"**
바뀌면 알리고, 안 바뀌면 침묵한다. 모든 침묵에는 이유가 기록된다.

LangChain KR Deep Agents 해커톤 제출작 (팀 김션). **모든 데이터는 합성 데이터, 가명이다.**

유저 플로우 (Before 0번, After 1~18번): [FigJam 유저 플로우 v3](https://www.figma.com/board/xgSWV6Zh8JKkyU4hme3PaS)

## 빠른 시작 (API 키 없이 5분)

준비물: Python 3.11 이상, git. 제출 시점 코드는 태그 `v1.0-submission`으로 고정되어 있다.

```bash
git clone https://github.com/sihyunlkim/margin-ai-agent.git
cd margin-ai-agent
git checkout v1.0-submission          # 제출 시점 그대로 보기 (생략하면 최신 main)
python3 -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -e ".[dev]"

python replay.py --quiet              # 예제 데이터(data/) 사흘치 재생 → 알림 45 · 기록 32 · 침묵 19 · 기준선 4 (이벤트 69개)
python web.py --open                  # 웹 데모 http://127.0.0.1:8000 (공책) · /teacher (선생님 폰) · /split (나란히 보기)
python -m pytest                      # 223개 통과 + live 3개 건너뜀
```

여기까지는 API 키가 필요 없다 (오프라인 정책 모델이 같은 Deep Agent 그래프를 돌린다).

### API 키가 필요한 것과 필요 없는 것

| 명령 | 키 | 하는 일 |
| --- | --- | --- |
| `python replay.py`, `python replay.py --quiet`, `--agent none` | 필요 없음 | 예제 데이터 사흘치 재생 (녹화본 + 오프라인 정책 모델) |
| `python web.py --open` | 필요 없음 | 웹 데모 세 화면 |
| `python -m pytest` | 필요 없음 | 223개 통과. live 3개는 키가 없으면 건너뜀 |
| `python replay.py --agent live`, `python web.py --agent live` | `ANTHROPIC_API_KEY` | Claude가 실제로 판단 |
| `--inject "<발신자>: <본문>"`로 녹화본에 없는 새 문장 넣기 | `ANTHROPIC_API_KEY` | 새 문장 해석에 Claude 호출 (키가 없으면 `대기`로 남음) |
| `python bench.py` | `ANTHROPIC_API_KEY` | live 지연 측정과 판단 비교 |
| `python -m pytest -m live` | `ANTHROPIC_API_KEY` | 실제 Claude 테스트 3개 |
| LangSmith 추적 (위 live 명령과 함께) | `LANGSMITH_API_KEY` (선택) | 이벤트마다 실행 기록 |

### `.env`로 키 넣기

```bash
cp .env.example .env     # 그리고 .env 를 열어 값을 채운다
```

```dotenv
ANTHROPIC_API_KEY=sk-ant-...
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=lsv2_...
LANGSMITH_PROJECT=margin
```

`replay.py`, `web.py`, `bench.py`는 시작할 때 프로젝트 폴더의 `.env`를 자동으로 읽는다 (`margin/envfile.py`, 셸에 이미 있는 값이 우선). `.env`는 `.gitignore`에 있어 GitHub에 올라가지 않는다.
그 뒤로는 `python replay.py --agent live`, `python web.py --agent live --open`처럼 그대로 실행하면 된다.
`pytest`는 `.env`를 읽지 않는다 (키가 있으면 live 테스트가 돌아 비용이 들기 때문). live 테스트는 `set -a; source .env; set +a` 후 `python -m pytest -m live`.

예제 데이터는 `data/` 세 파일이다: `reference.json`(아이·보호자·연락처·알레르기 기준 정보), `events.jsonl`(12/13~12/16 메시지·의뢰서·선생님 결정 69개), `interpretations.json`(메시지 해석 녹화본). 더 자세한 옵션은 아래 [실행](#실행)과 [웹 데모](#웹-데모-권장).

## 구성 (2단계: Deep Agent · 3단계: 동작 고정 + LangSmith)

```
이벤트 ─▶ 코드 필터 (관계자? 중복? 연결 전 기준 이력? 이미 결석인 아이의 결석 연락?) ─▶ 침묵 + 이유 기록 (LLM 안 부름)
                │ 통과한 관계자 메시지
                ▼
        메인 에이전트 (create_deep_agent, Claude Sonnet 5.5)
          write_todos → interpret_message → update_ledger ──▶ no_change면 침묵
                │ 출석 변경·번복이면
                ▼
          task → correction-analyst (서브에이전트 1개, 읽기 전용, Claude Opus 5.5)
                   read_ledger · search_decisions · read_message 로 이전 결정 탐색
                   → 결정별 cancel / restore / reconfirm / keep + 원문 인용
                │
          update_ledger(cascade) → draft_message → send_message ──▶ interrupt_on: 선생님 승인 대기
                                                                     │ teacher_decision 이벤트
                                                                     ▼
                                                     승인 → 전송 + 보낸 스냅샷 / 거절 → 안 보냄, 다시 안 물음
```

| 구성 | 파일 |
| --- | --- |
| 메인 에이전트 + `correction-analyst` + 도구 + 승인 흐름 | `margin/agent.py` |
| `interpret_message` (구조화 출력 LLM 호출, 녹화본 우선) | `margin/interpret.py` |
| `draft_message` / 전송 (투약보고서 고정 양식, 승인 검사, 보낸 스냅샷) | `margin/drafts.py` |
| 하지 않는 일 (코드 가드) | `margin/guards.py` |
| 오프라인 정책 모델 (API 키 없이 같은 그래프를 돌리는 LLM 대역) | `margin/offline.py` |
| 모델 설정 (역할별: Sonnet 5.5 / Opus 5.5 / Haiku 5.5, 프리셋 `fast`·`opus`) | `margin/models.py` |
| live 지연 측정 + 판단 회귀 검사 | `bench.py` |
| SQLite 장부 / 파이프라인 / 결정론적 규칙 (1단계) | `margin/store.py`, `margin/pipeline.py`, `margin/rules.py` |
| 교사회의 인수인계 메모 · 회의 중 알림 담당 · 복귀 요약 (LLM 없음) | `margin/handover.py` |
| 리플레이 CLI | `replay.py` |
| 기준 정보 / 이벤트 / 해석 녹화본 | `data/reference.json`, `data/events.jsonl`, `data/interpretations.json` |

### 웹 데모 (권장)

```bash
pip install -e ".[dev]"
python web.py --open             # http://127.0.0.1:8000 · 오프라인 정책 모델, API 키 불필요
python web.py --agent live       # Claude로 실제 판단 (ANTHROPIC_API_KEY 필요, LangSmith 환경 변수도 그대로 동작)
python web.py --decisions manual # 대본 속 선생님 결정 대신 화면에서 직접 승인·거절
```

CLI 로그와 같은 파이프라인·에이전트·장부 코드를 그대로 쓴다 (추가 의존성 없음, 표준 라이브러리 `http.server`). 화면에서 보이는 것:

| 영역 | 내용 |
| --- | --- |
| 들어온 메시지와 판단 | 왼쪽은 채널별 메시지(카톡·문자·키즈노트·통화), 붉은 여백선 오른쪽은 Margin의 판단. 알림은 형광펜, 침묵은 연필색으로 이유와 함께, 연쇄는 보라색 ↳. 메시지마다 거쳐 간 단계(관계자 → 중복 → 에이전트)를 칩으로 표시 |
| 에이전트가 한 일 | 이벤트별 도구 호출 순서 (계획 → 해석 → 장부 반영 → 초안). 번복이면 **정정 분석가(서브에이전트)** 의 읽기 과정과 권고(취소·되살림·재확인)를 보라색 상자로 |
| 아이별 장부 | 날짜별 장부. 방금 바뀐 줄이 깜빡이고, 판단 메모에 마우스를 올리면 해당 줄이 표시된다. 줄을 누르면 변경 이력 |
| 승인 대기 | 초안을 **승인하고 보내기 / 거절(사유)**. 한 번 직접 누르면 대본 속 결정은 건너뛴다. 거절한 건은 다시 묻지 않는다 |
| 메시지 끼워 넣기 | `--inject`와 같다. 보낸 사람·내용·시각. 오프라인에서는 코드 규칙(관계자 아님, 모르는 번호의 아이 언급, 중복)만 판단되고 새 문장 해석은 live가 필요 |
| 장면으로 가기 | 아침 요약, 같은 소식 다른 채널, 결석 번복 연쇄, 모르는 번호 하원, 서명 없는 의뢰서, **교사회의 인수인계**, 다시 묻지 않기, 원재료 모르는 간식 |

live 모드에서 판단은 백그라운드에서 돌고, 화면에는 지금 판단 중인 메시지 옆에 **Claude의 생각 요약과 말이 토큰 단위로 자라고**, 부르는 도구가 결과 요약(예: "도윤 출석 → 결석 · 바뀜")과 함께 하나씩 쌓인다. 정정 분석가 안의 생각과 도구는 보라색으로 들여 쓴다. 판단이 끝나면 같은 내용이 메시지마다 "에이전트가 한 일"에 남는다. 오프라인 모드도 정책 모델이 도구 사이에 한 줄 설명을 남겨 같은 칸이 채워진다.

### 선생님 폰 화면 (`/teacher`)과 영상용 나란히 보기 (`/split`)

공책(`/`)은 심사위원에게 **에이전트의 속**을 보여 주는 화면이다. 실제 선생님은 휴대폰으로 본다.

| 주소 | 내용 |
| --- | --- |
| `/teacher` | 선생님 폰 화면. "오늘 메시지 N개를 읽고 알림은 M개만" 숫자, 지금 결정할 일(카드를 오른쪽으로 밀면 보내기, 왼쪽은 거절 사유 시트), 알림 목록(한 메시지의 연쇄는 한 카드 안에), 새 알림이 오면 위에서 내려오는 배너, 교사회의 중 표시, 조용히 넘긴 메시지 수와 이유(누르면 시트), 오늘 탭(시간 맞춰 할 일·오늘 바뀐 일·알레르기). 침묵은 숫자로만 보인다 |
| `/split` | 영상용 한 화면 (1920×1080 권장). 왼쪽은 폰 틀 안의 선생님 화면, 오른쪽은 공책. 위에 "선생님 폰에 간 알림" 대 "Margin이 읽은 메시지·조용히 넘긴 메시지" 숫자 |

**초안 바로 고치기.** 결정 카드의 회색 글 상자를 누르면 그 자리에서 입력칸이 되고, 고치면 버튼이 "고친 내용으로 보내기"로 바뀐다 (공책의 승인 패널도 같은 방식). 투약보고서는 의뢰서에서 옮긴 약·용량·시각·보관 칸은 잠겨 있고 특이사항만 고칠 수 있다 ("반만 먹었어요" 같은 빠른 선택 포함). 고친 문장도 보내기 전에 초안 검사(`draft_problems`)를 다시 거치고, 걸리면 보내지 않고 카드에 남는다 (`teacher_edit_blocked`). 보내면 공책에 원문 → 고친 글이 `teacher_edited` 기록으로 남고, 초안에는 `edited_from`(원문)이 저장된다.

**할 일 탭 (오늘 · 내일 · 모레).** 재생 시계 기준으로 장부를 사흘치 보여 준다 (투약 시각, 하원 인계, 결석, 대체식·알레르기, 교사회의). 동그라미를 누르면 장부에 ‘완료’로 기록된다 (`POST /api/check`; 투약이면 대본의 체크와 같이 투약보고서 초안 → 승인 대기). 내일·모레 일은 그날이 되어야 체크된다.

**보류된 약은 두 번 확인.** 서명된 의뢰서가 없는 약은 '의뢰서 필요'로 표시되고, 동그라미를 눌러도 체크되지 않고 "서명된 의뢰서를 받았나요?"가 열린다. 의뢰서의 약·용량·시각·보관을 확인하고 '의뢰서 받음 (서명 확인)'을 누르면 (`POST /api/med_form` → `teacher_med_form` 이벤트) 장부에 확인 기록이 남고 보류에서 예정으로 옮겨진다. 먹인 뒤 동그라미를 다시 눌러야 완료가 되고 투약보고서 초안이 만들어진다 (승인 후 전송). 서버도 같은 규칙을 검사한다: 확인 전 체크나 '완료' 수정은 `med_check_blocked`. 되돌리면 다시 보류가 된다.

**선생님 수동 수정.** 줄을 누르면 세부사항 시트에서 내용·시각·상태를 고치거나 삭제(취소로 남김)하고, "새로운 할 일"로 줄을 더한다 (`POST /api/edit` → `teacher_edit` 이벤트). 기록은 `teacher_manual_edit/add/delete` (출처: 선생님 수동 수정, 원래 → 새 값)로 남고 줄에 `source='teacher'`가 붙는다. 선생님이 고친 줄은 선생님 말이 기준이라, 나중에 메시지·에이전트가 다르게 바꾸려 하면 `store.update_ledger`가 덮어쓰지 않고 `teacher_edit_conflict` 알림으로 묻는다. 하지 않는 일은 그대로다: 투약은 직접 넣어도 서명된 의뢰서가 없으면 보류(`med_unsigned_held`), 의뢰서에서 옮긴 약·용량·시각을 바꾸면 보류(`med_manual_change_held`).

**되돌리기 (실행 취소).** 체크된 동그라미를 다시 누르면 체크가 풀리고, 체크·수정·삭제·승인·거절 뒤 5초 동안 탭 바 위에 '실행 취소'가 뜬다 (`POST /api/undo` `{event_id}` 또는 `{ledger_id}` → `teacher_undo` 이벤트). 장부 줄은 그 일 전 모습으로 돌아가고(추가였으면 줄을 지움), 그 일로 생긴 초안이 아직 승인 대기면 회수한다 (투약 체크 → 투약보고서 초안). 거절을 되돌리면 초안이 다시 승인 대기로 오고 '다시 묻지 않음'도 풀린다. 그 뒤로 또 바뀐 줄은 덮어쓰지 않고 `undo_blocked`, 이미 보낸 것은 되돌릴 수 없으니 `undo_after_sent` + 받은 분께 보낼 정정 안내 초안(승인 후 전송)을 만든다. 모두 공책에 `선생님 되돌림`으로 남는다.

**한 번 더 묻기.** 예정 시각보다 30분 넘게 이른 투약을 체크하거나, 아직 끝나지 않은 교사회의를 지우거나 취소하면 무슨 일이 생기는지 알려 주고 한 번 더 묻는다 (이른 투약은 보고서에 지금 시각으로 적힘, 회의를 지우면 인수인계 메모·복귀 요약이 안 나옴). 서버도 `confirmed` 없이는 막는다.

**새 버전으로 자동 새로고침.** 서버는 켜질 때 코드 지문(`build`)을 만들어 상태에 실어 보낸다. 업데이트하고 서버를 다시 켜면 열려 있던 세 화면이 스스로 새로고침한다.

세 화면은 같은 서버 상태를 보고 1~2초마다 따라간다. 폰에서 승인하면 공책에도 기록되고, 공책에서 재생하면 폰에 배너가 뜬다.
홈 화면에 추가하면 앱처럼 열린다 (manifest, 아이콘, 서비스 워커). 휴대폰으로 보려면 같은 와이파이에서 `python web.py --host 0.0.0.0` 후 `http://<컴퓨터 IP>:8000/teacher`.
(서비스 워커는 https나 localhost에서만 켜진다. 와이파이 주소로 열면 홈 화면 추가만 되고 오프라인 캐시는 없다.) 실제 앱(푸시 알림, 키즈노트 연동)은 다음 단계다.

키보드 → 로 한 걸음씩, `자동 재생`으로 흘려 볼 수 있다. 화면 파일은 `web/` (index.html, app.css, app.js), 테스트는 `tests/test_web.py`.

### 실행

```bash
pip install -e ".[dev]"

python replay.py                 # 12/13(연결 전 이력) ~ 12/16, 이벤트 69개. 오프라인 정책 모델 (API 키 불필요)
python replay.py --quiet         # 알림만
python replay.py --agent none    # 에이전트 없이 1단계 코드 경로만 (연쇄 없음)
python replay.py --db margin.db  # 장부를 파일로 남겨 sqlite3로 열어보기

# Claude로 실제 실행 (메인·해석 = claude-sonnet-5-5, 정정 분석가 = claude-opus-5-5, 문장 다듬기 = claude-haiku-5-5)
# --models opus 를 붙이면 메인·해석도 Opus (이전 방식)
# ANTHROPIC_API_KEY 환경 변수가 꼭 필요하다. `ant auth login` 로그인은 langchain-anthropic이 읽지 않는다.
export ANTHROPIC_API_KEY=...
export LANGSMITH_TRACING=true LANGSMITH_API_KEY=... LANGSMITH_PROJECT=margin   # 추적 (선택)
python replay.py --agent live
python replay.py --agent live --inject "010-0000-1104: 오늘 도윤이 할머니가 데리러 가요" --at 2026-12-14T10:30

python -m pytest                 # 226개 (223 통과 + live 3개 건너뜀), API 키 없이 돈다. live 3개는 키가 있을 때만
python -m pytest -m live         # 실제 Claude 테스트만 (MARGIN_MODELS=opus 로 전부 Opus 배치도)
python bench.py                  # live 지연 측정 + 오프라인 기준과 결정 비교 (도윤 장면까지)
python bench.py --models opus    # 같은 측정을 전부 Opus로 (전후 비교)
```

`--inject`는 같은 파이프라인을 탄다. 녹화본에 없는 새 문장은 `interpret_message`가 Claude를 부르므로 `--agent live`가 필요하다. 키가 없으면 `대기`(해석기 없음)로 남는다.

### 오프라인 정책 모델에 대해 (정직하게)

`--agent offline`(기본)과 테스트는 실제 `create_deep_agent` 그래프, 도구, 서브에이전트, `interrupt_on`, 체크포인터, 코드 가드를 그대로 쓴다.
바뀌는 것은 **"다음에 어떤 도구를 부를지 고르는 LLM"** 하나뿐이다. 그 자리에 `margin/offline.py`의 정책 함수(시스템 프롬프트에 적힌 절차를 코드로 옮긴 것)가 들어간다.
그래서 리플레이가 결정론적이고 키 없이 재현된다. 실제 판단 품질은 `--agent live`와 `tests/test_live.py`로 확인한다.

### 모델 배치

역할마다 모델을 나눈다. 판단 품질이 가장 중요한 **정정 분석가(결석 번복 연쇄)는 어느 배치에서도 Opus**다.

| 역할 | `fast` (기본) | `opus` (이전 방식) | 비고 |
| --- | --- | --- | --- |
| 메인 에이전트 (절차 따르기, 도구 고르기) | `claude-sonnet-5-5` · effort medium | `claude-opus-5-5` · high | 스트리밍 + 생각 요약 |
| `interpret_message` | `claude-sonnet-5-5` · medium | `claude-opus-5-5` · high | 구조화 출력 `method="json_schema"`. 대본 속 메시지는 녹화본을 쓰므로 끼워 넣은 새 문장에만 쓰인다 |
| `correction-analyst` | `claude-opus-5-5` · high | `claude-opus-5-5` · high | 스트리밍. 생각 요약은 받지 않음 + 서버 거절 폴백 (`fallbacks: "default"`) |
| `draft_message` 문장 다듬기 | `claude-haiku-5-5` · low | 같음 | 사실만. 투약보고서는 LLM 없이 고정 양식 |

바꾸는 법: `--models fast|opus` (replay.py, web.py, bench.py) 또는 `MARGIN_MODELS`. 역할별로는 `MARGIN_MAIN_MODEL`, `MARGIN_ANALYST_EFFORT` 같은 환경 변수.
생각 요약을 끄려면 `MARGIN_SHOW_THINKING=0`.
생각 요약은 메인 에이전트만 받는다. langchain-anthropic은 `effort`만 주면 생각 요약을 자동으로 켜는데, 정정 분석가 요청이 이 때문에 `reasoning_extraction`으로 거절된 적이 있어
나머지 역할은 `display: "omitted"`를 명시한다. 정정 분석가는 서버 거절 폴백(beta `server-side-fallback-2026-07-01`)도 켠다. 계정에서 이 beta가 400이면 `MARGIN_REFUSAL_FALLBACK=0`.
정정 분석가 effort는 `high`가 기본이다. `python bench.py --analyst-effort medium`에서 "회귀 없음"이 나오면 `MARGIN_ANALYST_EFFORT=medium`으로 바꿀 수 있다. 이 모델들은 `temperature`를 받지 않으므로 재현성은 녹화본(카세트)과 오프라인 정책 모델로 확보한다.

**빠른 모델이 절차를 건너뛰어도 연쇄는 빠지지 않는다.** 출석 줄이 실제로 바뀌었는데 메인 에이전트가 정정 분석가를 부르지 않고 끝내면,
코드가 같은 실행에 "4단계부터 이어서 하라"를 한 번 더 넣는다 (`AgentRunner._missed_cascade`, 테스트 `test_missed_correction_analyst_is_called_by_code`).
해석된 변경을 메인 에이전트가 장부에 반영하지 않고 끝내도(또는 해석조차 안 하고 끝내도) 코드가 같은 `update_ledger`로 반영한다
(`AgentRunner._apply_missed_changes`). live에서 조리실의 "네, 도윤이 토마토리조또 다시 준비할게요."(e10b)를 Sonnet이 침묵으로 끝낸 적이 있어 넣었다.
반영 여부(바뀜/그대로=침묵/보류)는 원래부터 장부와 가드가 정한다. 테스트 `test_kitchen_reply_updates_held_item_even_if_model_stops_early`.
**정정 분석가가 실패해도 연쇄는 빠지지 않는다.** 분석가 호출이 거절·오류로 끝나거나 메인 에이전트 실행 자체가 예외로 끝나도, 출석 줄이 바뀌었는데 연쇄가 처리되지 않았으면
코드가 같은 규칙(`offline.recommend`)으로 같은 날 줄을 정리하고 조리실 초안을 만든 뒤 `cascade_fallback` 알림을 남긴다 (`AgentRunner._code_cascade`, 테스트 `test_reversal_cascade_survives_analyst_refusal`).
'하지 않는 일'은 원래부터 모델과 무관하게 코드 가드가 지킨다.

**코드로 먼저 거르기.** 이미 장부에 '결석'인 아이에 대해 같은 보호자가 다시 보낸 결석 연락(다른 채널 포함)은 에이전트를 깨우지 않고
`already_absent` 침묵으로 끝낸다 (`rules.known_absence`). 번복·시각·다른 날·다른 아이·다른 일 단어가 하나라도 있으면 거르지 않고 원래대로 에이전트가 본다.

**프롬프트 캐싱.** `create_deep_agent`가 메인과 정정 분석가에 `AnthropicPromptCachingMiddleware`를 붙여 도구 정의·시스템 프롬프트·대화 앞부분을 캐시한다
(이벤트가 바뀌어도 도구+시스템 프롬프트는 캐시에서 읽음). 해석기는 고정 지시문에 `cache_control`을 건다. 요청 모양은 `tests/test_speed.py`가 고정한다.
`bench.py`가 이벤트별로 입력 토큰 중 캐시에서 읽은 비율을 보여 준다.

### 리플레이에서 보이는 연쇄 (12/14 도윤)

```
07:30 [알림] 아침 요약 · 연결 전 이력 중 오늘 할 일 4건: 서아 12-14 투약 … / 도윤 12-14 투약 … / 도윤 12-14 대체식 … / 하연 12-14 대체식 …
08:10 ▸ e06 "오늘 하루 쉴게요"
08:10 [알림] 장부 변경: 도윤 12-14 출석 → 결석
08:10 [알림] ↳ 이미 '확인됨' 상태인 일이 바뀜 → 조용히 바꾸지 않고 보류, 상대 확인 요청: 도윤 12-14 대체식
08:10 [알림] ↳ 연쇄 반영: 도윤 12-14 투약 (예정) → (취소됨) · 결석 → 투약 취소 (아직 보내지 않은 일)
08:10 [알림] 승인 대기: 조리실에게 보낼 조리실 취소 초안 — …
08:15 [침묵] 이미 결석으로 적힌 아이의 결석 연락: 도윤 12-14 출석은 08:10부터 '결석' → … Claude를 부르지 않고 침묵   ← 키즈노트로 온 같은 소식
08:16 [침묵] 중복: 08:10 kakao 메시지와 같은 내용
08:20 [기록] 선생님 승인 → 전송: 조리실 ← 대체식 취소 요청
09:30 ▸ e10 "늦게라도 갈게요. 11시쯤 도착할 것 같아요."
09:30 [알림] 장부 변경: 도윤 12-14 출석 → 지각 (11시쯤 도착)
09:30 [알림] ↳ 연쇄 반영: 대체식 (취소됨) → (보류) · 취소를 이미 조리실에 보냄 → 조용히 되살리지 않고 재준비 확인
09:30 [알림] ↳ 연쇄 반영: 투약 (취소됨) → (예정) · 취소를 아직 보내지 않음 → 되살림 (투약 13:00, 도착 11시 → 시간 맞음)
09:30 [알림] 승인 대기: 조리실에게 보낼 조리실 재준비 초안 — …
09:35 [기록] 선생님 승인 → 전송: 조리실 ← 재준비 가능 여부 확인
09:50 [알림] 장부 변경: 도윤 12-14 대체식 (조리실이 다시 확정)
```

## 교사회의 인수인계 (LLM 없음)

원장님 공지 "내일 14:00~15:00 교사회의, 옆 반 박선생님이 봐 주실 거예요"(e16)는 장부에 반 전체 일반업무 한 줄로 들어간다.
그 한 줄로 다음 날 알림 대상과 할 일이 알아서 바뀐다. 투약보고서처럼 장부에서 코드로 만드는 고정 양식이다 (`margin/handover.py`).

| 시각 | 하는 일 |
| --- | --- |
| 공지 받을 때 | "12/15 13:45에 박선생님께 드릴 인수인계 메모 초안을 만들어 둘게요"를 덧붙여 알림 |
| 13:45 (회의 15분 전) | 인수인계 메모 초안: 회의 시간에 걸린 투약·하원(인계자), 알레르기·대체식 아이(결석 제외), 결석, 확인 중이거나 오늘 바뀐 일 → **선생님 승인 후에만** 박선생님께 전송 |
| 14:00~15:00 | 급한 알림(모르는 사람이 데리러 옴, 투약·하원 시각, 보호자 말 엇갈림)은 "박선생님께 바로 알림"으로 담당 표시. 급하지 않은 알림(투약보고서 승인 요청 등)은 "15:00 복귀 요약에 모아 드림" |
| 15:00 | 복귀 요약: 박선생님께 간 일, 회의 중 처리된 일(박선생님 기록), 모아 둔 일, 아직 남은 투약·하원·확인 중인 일. 남은 일은 메모와 같은 함수로 만든다 |

리플레이 12/15: 이준 14:30 투약의뢰서, 윤서 아빠 14:30 이른 하원, 13:45 메모 초안 → 13:50 승인·전송, 14:20 모르는 번호 "예준이 이모인데요" → 박선생님께,
14:28 박선생님이 윤서 하원 체크, 14:31 이준 투약 시각 초과 → 박선생님께, 14:38 박선생님 투약 체크 → 투약보고서 초안은 15:00까지 모음, 15:00 복귀 요약.
웹 데모는 장면 버튼 **교사회의 인수인계**, 시계 옆에 "곧 교사회의" / "교사회의 중 · 박선생님 담당" 표시. 테스트 `tests/test_handover.py`.

## 하지 않는 일 (코드 + 테스트)

프롬프트에만 적지 않는다. 에이전트가 무엇을 요청하든 장부 쓰기·전송 직전에 코드가 막는다.

| 하지 않는 일 | 코드 검사 | 테스트 |
| --- | --- | --- |
| 선생님 승인 없이 보내지 않는다 | `send_message`는 `interrupt_on`에 걸려 있고, `Outbox.send`도 승인 기록이 없으면 `NotApproved` | `test_no_send_without_approval`, `test_agent_pauses_for_approval_and_reject_means_not_sent`, `test_nothing_sent_without_teacher_approval` |
| 알레르기를 추측하지 않는다 | 해석이 `불확실`인 음식은 "알레르기 확인하지 못했습니다" + `보류` (에이전트가 `확인됨`으로 써도) | `test_unknown_food_is_held_not_guessed`, `test_llm_cannot_skip_allergy_guard_by_writing_confirmed` |
| 거절한 건을 다시 묻지 않는다 | 같은 종류·같은 장부 줄의 거절 기록이 있으면 초안을 만들지 않음. 가드가 보류시킨 일(의뢰서 요청·원재료 확인)은 `update_ledger`가 직접 거절 기록을 확인해 침묵을 남긴다 (LLM이 초안을 부르든 말든) | `test_no_reask_after_refusal`, `test_refused_request_silence_does_not_depend_on_llm` (리플레이 e35a) |
| 서명된 의뢰서 없이 투약을 확정하지 않는다 | 그 아이·날짜의 서명된 투약의뢰서가 없으면 투약 줄은 `보류` | `test_med_not_confirmed_without_signed_form` |
| 이미 보낸 취소를 조용히 되살리지 않는다 | 취소 스냅샷이 있는 줄을 되살리면 `reconfirm_required` → `보류` | `test_sent_cancellation_is_not_silently_revived` |
| 의뢰서 확인 없이 투약 완료로 적지 않는다 | `guards.med_needs_form`: 보류됐거나 의뢰서가 없는 약은 선생님 체크·완료 수정도 막음. 의뢰서 칸이 비면 투약보고서를 만들지 않음 | `tests/test_held_med.py` |
| 투약보고서에 LLM을 쓰지 않는다 | 고정 양식, 의뢰서 원문에서 옮김 | `test_med_report_is_fixed_template_without_llm` |
| 모델의 혼잣말·메모를 내보내지 않는다 | 초안 검사(`draft_problems`: 영어 메모, "Hmm/wait/fix", 반복 문장, 지나치게 긴 글). 걸리면 고정 문형 → 장부 줄만으로 만든 문장으로 바꾸고, `Outbox.send`가 보내기 직전에 한 번 더 막음 (`BadDraftText`) | `tests/test_drafts_safety.py` |
| 다른 아이 보호자 말로 하원을 바꾸지 않는다 | `pipeline.hold_other_guardian_pickup`: 원래 하원 줄은 그대로, 따로 보류하고 등록 보호자에게 확인 초안 | `test_other_childs_guardian_cannot_change_pickup` |
| 조건부·되묻는 답을 허락으로 보지 않는다 | `rules.pickup_reply`: 보류한 채 네/아니요로 다시 묻는 초안 | `test_conditional_reply_is_not_permission_and_is_asked_again` |

## 추적 (LangSmith)

코드 수정 없이 환경 변수로 켠다. 키가 없으면 아무것도 보내지 않는다 (오프라인 테스트·리플레이 그대로).

```bash
export LANGSMITH_TRACING=true
export LANGSMITH_API_KEY=lsv2_...        # smith.langchain.com → Settings → API Keys
export LANGSMITH_PROJECT=margin          # 선택 (기본 default)
export ANTHROPIC_API_KEY=...
python replay.py --agent live            # 첫 줄에 "LangSmith 추적 켜짐 · 프로젝트: margin"
```

| LangSmith에서 보이는 것 | 내용 |
| --- | --- |
| `margin:<type>:<event_id>` | 이벤트 하나 = 추적 하나. **코드 필터에서 끝난 침묵(관계자 아님, 중복)도 남는다.** 출력 `decisions`에 알림·침묵·기록, 선생님용 이유, 원문 이유(`trace_reason`) |
| └ `margin-agent:<event_id>` | Deep Agent 실행. 메인 에이전트 → 도구(`interpret_message`, `update_ledger`, `draft_message`, `send_message`) |
| └└ `correction-analyst` | 정정 분석 서브에이전트 구간 (09:30 도윤 번복 장면) |
| metadata | `event_id`, `event_type`, `ts`, `channel`, `sender`, `thread_id` |

한 번의 리플레이는 같은 `thread_id`로 묶여 Threads 화면에서 사흘 흐름으로 이어 볼 수 있다.
승인 대기 후 재개(선생님 결정 이벤트)는 그 결정 이벤트의 추적 아래에 붙는다. CLI가 끝날 때 남은 추적을 flush한다.
추적이 켜져 있어도 판단 결과는 SQLite `decisions` 테이블에도 그대로 남는다. 구현: `margin/tracing.py`, 테스트: `test_langsmith_traces_each_event_including_code_silences`.

### 핵심 실행 기록 (공개 링크)

같은 live 리플레이 한 번(2026-12-12 11:33~11:35 KST, `python replay.py --agent live`)에서 고른 6건이다. 로그인 없이 열린다.

LangSmith 기본 보관 기간(14일) 때문에 이 링크는 2026-12-26쯤 열리지 않을 수 있다. 그때는 위 [추적 (LangSmith)](#추적-langsmith)의 환경 변수로 `python replay.py --agent live`를 돌리면 같은 이름(`margin:<type>:<event_id>`)의 실행이 다시 남는다. 같은 판단은 키 없이 `python replay.py`와 `tests/golden/replay_decisions.json`으로도 확인할 수 있다.

| 사례 | 이벤트 | 결과 | LangSmith |
| --- | --- | --- | --- |
| 행동: 결석 번복 연쇄 | e10 "늦게라도 갈게요. 11시쯤 도착할 것 같아요." | 출석 결석→지각, 대체식·투약 연쇄(정정 분석가 서브에이전트), 조리실 재준비 초안 승인 대기 | [margin:message:e10](https://smith.langchain.com/public/27358673-5055-4334-8159-e97454b019bd/r) |
| 침묵: 이미 결석 | e07 키즈노트로 온 같은 결석 연락 | `already_absent` (Claude를 부르지 않음) | [margin:message:e07](https://smith.langchain.com/public/f55921bb-b7f6-4d6c-aa73-4d1b647dfbf3/r) |
| 침묵: 중복 | e08 같은 메시지 재전송 | `duplicate_message` | [margin:message:e08](https://smith.langchain.com/public/bec8a104-c2c4-4a38-8d0e-2a8f6183fc3c/r) |
| 침묵: 장부 그대로 | e21 이미 적힌 할머니 하원을 다시 알림 | `ledger_unchanged` | [margin:message:e21](https://smith.langchain.com/public/7e983ed3-f313-40dc-864e-73d87f1924d4/r) |
| 승인 거절 | e33b 선생님이 의뢰서 요청 초안 거절 | `teacher_refused` (보내지 않음) | [margin:teacher_decision:e33b](https://smith.langchain.com/public/530794c6-fc93-49ce-97fe-a3068ffcb32e/r) |
| 보류 + 다시 묻지 않음 | e35a 서명 없는 카톡 투약 요청 | `med_unsigned_held` + `refused_before` | [margin:message:e35a](https://smith.langchain.com/public/781eaee1-fa2b-47c5-90ee-0fa420141459/r) |

## 선생님 화면에는 쉬운 한국어만

LLM이 쓴 이유에는 `sent_snapshots id 1, ledger_id 4`, `근거: e10` 같은 내부 이름이 섞여 나올 수 있다.
`margin/plain.py`가 선생님에게 보이는 이유와 보낼 초안에서 이를 빼고, 이벤트 id는 "12/14 09:30 메시지"처럼 시각으로 바꾼다.
원문 이유는 `details.trace_reason`(LangSmith·SQLite)에만 남는다. 정정 분석가 프롬프트에도 같은 규칙을 적었다.

## 동작 고정 (3단계 테스트)

`tests/test_locks.py` — 모두 오프라인, API 키 불필요.

| 고정한 것 | 테스트 |
| --- | --- |
| 리플레이 전체 결정 (이벤트별 알림·침묵·기록, 이유 코드) | `test_replay_matches_golden` (`tests/golden/replay_decisions.json`), `test_replay_counts` (알림 45, 침묵 19, 기록 32, 기준선 4) |
| 침묵 종류별 이벤트 (관계자 아님, 장부 변화 없음, 중복, 인사, 다시 묻지 않음, 시각 경과) | `test_every_silence_kind_is_kept` |
| 기준선: 연결 전 알림 없음, 연결 시 아침 요약 **한 건** | `test_baseline_history_never_alerts`, `test_morning_summary_is_one_alert` |
| 연쇄: 결석 번복 → 대체식 재준비 확인 + 투약 되살림 | `test_reversal_cascade_is_locked` |
| 거절한 건 다시 묻지 않음: **LLM이 draft_message를 부르지 않아도** 코드가 침묵을 남김 | `test_refused_request_silence_does_not_depend_on_llm[drafts / skips-drafts]` |
| 받는 사람 표기가 달라도(엄마/어머님) 같은 건이면 다시 안 물음 | `test_refusal_matches_same_case_even_if_recipient_is_worded_differently` |
| 선생님 화면·초안에 내부 id 없음 | `test_no_internal_ids_reach_the_teacher`, `test_leaky_llm_reason_is_cleaned_but_kept_for_traces` |

의도한 변경으로 결정 목록이 바뀌면 `MARGIN_UPDATE_GOLDEN=1 python -m pytest tests/test_locks.py`로 다시 만들고 diff를 확인한다.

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
| 같은 아이의 다른 보호자가 60분 안에 출석·하원을 다르게 말함 | 최신 말로 반영하되 "보호자 말이 엇갈림" 알림 (`guardian_conflict`). 같은 보호자의 번복은 해당 없음 | `test_two_guardians_contradicting_is_flagged_to_teacher`, `test_agent_flags_contradicting_guardians` |
| 모르는 발신자가 우리 반 아이 이름을 언급 | 하원 `보류` + 등록 보호자(엄마 → 아빠 순)에게 "이 분 보내도 되나요" 확인 초안 (승인 후 전송) | `test_unknown_sender_naming_child_needs_guardian_check` |
| 확인 요청을 받은 보호자의 분명한 네/아니요 답 ("네", "넵", "아뇨"처럼 짧은 답 포함, 선생님이 질문을 아직 승인하지 않았어도) | 하원 줄 `확인됨`(인계) 또는 `거절됨`(인계 안 함), 알림은 "하원 인계 확인 · 보내도 됨" / "하원 인계 거절 · 보내지 않음". 아직 안 보낸 질문 초안은 닫는다. 애매하거나 다른 이야기가 섞이면 에이전트가 열린 질문(`open_question`)을 함께 받아서 본다 | `test_guardian_reply_settles_held_pickup`, `test_short_replies_are_linked_to_open_question`, `test_reply_before_question_is_sent_still_settles_and_closes_question`, `test_ambiguous_reply_is_left_to_agent` |
| 하원 줄이 취소·거절로 바뀜 (에이전트가 쓴 경우 포함) | 알림 문구는 항상 "하원 인계 거절 · 보내지 않음" (`pickup_refused`). "하원 → 할머니 인계"처럼 허락으로 읽히지 않게 | `test_agent_written_cancelled_pickup_is_worded_as_refusal` |
| 같은 날 같은 관계자가 같은 내용 재전송 (채널 무관) | 침묵 (`duplicate_message`) | `test_exact_resend_is_silent_duplicate` |
| 다른 말로 같은 소식 (카톡 + 키즈노트) | 장부 변화 없음 → 침묵 (`ledger_unchanged`) | `test_same_news_on_second_channel_is_silent_no_ledger_change` |
| 첫 연결 전 이력 | 장부에 기준선으로만, 알림 없음 | `test_baseline_sends_no_alerts` |
| 기준 이력 안의 오늘 할 일 | 연결 시 아침 요약 알림 하나로 올라옴 | `test_baseline_keeps_today_med_request`, `test_morning_summary_is_one_alert` |
| 기한이 지났는데 완료 아님 | 한 번만 알림 (`overdue`) | `test_overdue_med_alerts_once` |
| 투약의뢰서 필수 항목 누락 (서명 등) | 투약 리스트 `보류` + 알림 + 보호자에게 "무엇이 빠졌고 어떻게 다시 보내면 되는지" 초안 (승인 후 전송) | `test_med_form_without_signature_is_held` |
| 등록 보호자가 미등록 인계자를 알림 | 하원 전 알림 (전화 확인 불필요) | `test_unregistered_pickup_from_registered_parent_is_notice` |

## 리플레이 데이터

`data/events.jsonl`에는 **사실만** 있다. "투약 미체크" 같은 판단은 없다. 시계(`tick`)는 시각만 내고, 미체크를 찾는 것은 코드의 일이다 (`test_events_are_facts_only`).

이벤트 종류: `message`(kakao / sms / kidsnote / call_transcript), `med_form`(정형 투약의뢰서), `tick`, `connect`(첫 연결), `teacher_action`(선생님 체크), `teacher_sent`(선생님이 직접 보낸 것), `teacher_decision`(초안 승인/거절. 미리 적어 둔 선생님 결정이라 같은 하루를 몇 번이든 똑같이 재생).

들어 있는 장면: 어제 들어온 오늘자 투약의뢰서(기준 이력), 조리실이 확정한 도윤 대체식(우유 제외), 서명 없는/있는 의뢰서, 카톡+키즈노트 중복 결석, 같은 메시지 재전송, **결석 → 조리실 취소 승인 → 번복 "늦게라도 갈게요" → 재준비 확인 승인 → 조리실 재확정**, 엄마가 알린 삼촌 하원, 모르는 번호의 "지우 삼촌인데요" → 엄마에게 확인 → "네 동생 맞아요"로 인계 확인, 예준 할머니 사칭 → 엄마 "보내지 마세요"로 거절, 이름 없는 통화 기록, 원장님 교사회의 공지 → 다음 날 13:45 인수인계 메모 → 회의 중 모르는 이모의 하원 요청·투약 시각 → 15:00 복귀 요약, 13:30 투약 기한 초과, 투약 체크 → 투약보고서 초안 → 승인/거절, 서명 없는 카톡 투약 요청 → 의뢰서 요청 초안 거절 → 다시 묻지 않음, 원재료 없는 생일잔치 간식 → 알레르기 확인 보류, 친구 단톡·광고·택배 문자.

### 해석 녹화본

메시지를 장부 변경으로 바꾸는 '해석'은 `interpret_message`(Claude 구조화 출력)의 일이다. 기본 리플레이는 재현성을 위해 `data/interpretations.json`(카세트)을 먼저 쓰고, 녹화본에 없는 메시지만 Claude를 부른다. 해석 결과는 `interpretations` 테이블에 남고, 코드 가드는 확실도를 여기서 읽는다. 투약의뢰서는 정형 양식이라 코드가 직접 읽는다.

## 기존 자산과 새로 구현한 범위

저장소는 해커톤 기간(2026-12-11 첫 커밋)에 처음부터 만들었다. 팀이 이전에 만든 코드나 데이터는 쓰지 않았다.

| 구분 | 내용 |
| --- | --- |
| 가져다 쓴 것 (외부 라이브러리·서비스) | LangChain Deep Agents `create_deep_agent`와 기본 제공 기능(`write_todos`, `task` 서브에이전트 호출, `interrupt_on` 승인 대기, 프롬프트 캐싱 미들웨어), LangGraph 체크포인터, `langchain-anthropic`(Claude Sonnet 5.5 / Opus 5.5 / Haiku 5.5), LangSmith 추적, Pydantic, Python 표준 라이브러리(`sqlite3`, `http.server`) |
| 새로 구현한 것 | 아이별 SQLite 장부와 변경 이력·결정 기록·보낸 스냅샷(`store.py`), 관계자·중복·기준선 코드 필터와 결정론적 규칙(`pipeline.py`, `rules.py`), 메인 에이전트 프롬프트·도구 7종·정정 분석가 서브에이전트와 누락 보정(`agent.py`, `tools.py`), 구조화 해석(`interpret.py`), 초안·투약보고서 고정 양식·초안 검사(`drafts.py`), 하지 않는 일 코드 가드(`guards.py`), 교사회의 인수인계(`handover.py`), 알림 때 설정(`prefs.py`), 쉬운 한국어 변환(`plain.py`), `.env` 읽기(`envfile.py`), LangSmith 이벤트별 추적(`tracing.py`), 오프라인 정책 모델(`offline.py`), 웹 데모 세 화면(`web.py`, `web/`), 리플레이·벤치 CLI, 테스트 17개 파일 |
| 새로 만든 데이터 | 합성 기준 정보·사흘치 이벤트 69개·해석 녹화본(`data/`), 리플레이 결정 기준 파일(`tests/golden/replay_decisions.json`) |

### Deep Agents가 수행하는 단계

코드 필터를 통과한 관계자 메시지 하나마다 메인 에이전트가 다음 순서로 일한다 (LangSmith `margin-agent:<event_id>` 구간에 같은 순서로 남는다).

1. `write_todos`로 처리 계획을 세운다.
2. `interpret_message`로 메시지를 {아이, 항목, 변경, 확실도, 원문 인용}으로 해석한다.
3. `update_ledger`로 장부에 반영한다. 바뀐 것이 없으면 여기서 침묵하고 이유를 남긴다.
4. 출석이 바뀌었거나 번복이면 `task`로 정정 분석가를 부른다. 분석가는 `read_ledger`, `search_decisions`, `read_message`로 그날 장부·이전 결정·보낸 기록·원문을 읽고 결정별 취소·되살림·재확인·유지를 권고한다.
5. 권고대로 `update_ledger`(연쇄)를 하고 `draft_message`로 초안을 쓴다.
6. `send_message`는 `interrupt_on`에서 멈추고, 선생님의 승인·거절 이벤트로 같은 실행이 이어진다.

## 알려진 한계

- 오프라인 정책 모델은 LLM 대역이다. 판단 품질의 증거는 `--agent live` 실행과 LangSmith 기록이다.
- 해석 녹화본은 사람이 쓴 것이다. live 실행 결과로 다시 녹화하는 기능은 아직 없다.
- 식단표(알레르기 번호 대조), 하원 보호자 번복은 아직 없다. 교사회의 인수인계는 반 전체 회의 한 건(공지에 시각 범위와 대신 봐 주는 선생님 이름이 있을 때)만 다룬다. 박선생님께 '바로 알림'은 표시까지이고 실제 채널로 보내지는 않는다.
- 승인 대기 상태는 메모리 체크포인터에 있다. 프로세스를 넘어 이어 가려면 SQLite 체크포인터로 바꿔야 한다.
- 실제 채널 연동은 없다. `Outbox.deliver`가 그 자리다.
