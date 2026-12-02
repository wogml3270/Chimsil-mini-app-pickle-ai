# chimsil-mini-apps

개인용 미니앱 2종의 소스 코드입니다. 각 앱은 서로 독립적으로 동작하며, 공통 빌드 도구 없이 순수 HTML/CSS/JavaScript(+Flask)로만 구성되어 있습니다.

```
chimsil-mini-apps/
├── reward-tracker/
│   └── index.html              # 응모·이벤트 수익 트래커 (프론트엔드 단독, localStorage)
└── daily-dashboard/
    ├── index.html              # 데일리 대시보드 화면
    ├── app.py                  # 데일리 대시보드 Flask 백엔드 + SQLite 캐시
    └── config.example.json     # 설정 예시 (계정·좌표·할 일·모닝콜)
```

---

## 1. reward-tracker — 응모·이벤트 수익 트래커

단일 HTML 파일로 끝나는 클라이언트 전용 앱입니다. 서버도, 외부 라이브러리도 쓰지 않고 바닐라 JS + CSS로 작성했습니다.

### 데이터

| 저장 위치 | 내용 |
|---|---|
| `BASE_ITEMS` (스크립트 내 상수 배열) | 예시 응모 내역. `id, title, category, appliedDate, announceDate, rewardText, maxValue, method, alarm, url` 필드 |
| `localStorage["custom_entries"]` | 사용자가 "+ 직접 추가"로 넣은 항목 배열 (BASE_ITEMS와 같은 스키마) |
| `localStorage["entry_{id}"]` | 항목별 진행 상태 JSON — `status`(`waiting` / `won` / `lost`)와 `earned`(확정 수익 금액) |

### 화면 구성

- **요약 카드 4개**: 총 응모 건수(대기중 건수), 확정 수익(당첨 건수), 기대 최대 보상(대기중 항목의 `maxValue` 최고가), 다음 발표일(가장 가까운 `announceDate`와 D-day).
- **필터**: 전체 / 대기중 / 당첨 / 미당첨.
- **목록**: `BASE_ITEMS` + 사용자 추가 항목을 합쳐 `announceDate` 오름차순으로 정렬한 뒤 카드 그리드로 렌더링. 빈 `announceDate`는 맨 뒤로 보냅니다.
- **추가 모달**: 제목, 분류(퀴즈·설문 / 공모전 / 바운티 / 기타), 발표일, 경품 설명, 최대 기대 금액, 메모(URL)를 입력받아 `custom_entries`에 저장합니다. 메모가 `http(s)://`로 시작하면 링크로 취급합니다.

### 특징

- 모든 상태가 브라우저 `localStorage`에만 남기 때문에 백엔드 없이 정적 호스팅만으로 동작합니다.
- 렌더링 시 사용자 입력 문자열을 `escapeHtml` / `escapeAttr`로 이스케이프합니다.

---

## 2. daily-dashboard — 데일리 대시보드

프론트엔드(단일 HTML) + Flask 백엔드(`app.py`) 구성입니다.

### 설정 파일

개인 계정, 좌표, 할 일 같은 값은 코드에 넣지 않고 설정 파일에서 읽습니다.

```bash
cp daily-dashboard/config.example.json daily-dashboard/config.json
# config.json 을 열어 본인 값으로 수정
```

- 읽는 순서: 환경변수 `DASHBOARD_CONFIG`가 가리키는 파일 → `daily-dashboard/config.json` → `daily-dashboard/config.example.json`
- `config.json` 은 `.gitignore`에 포함되어 있으므로 커밋되지 않습니다. `config.json` 이 없으면 `config.example.json`(더미 값)으로 그대로 동작합니다.
- 설정 키

  | 키 | 설명 |
  |---|---|
  | `calendars` | `[{"label": "회사", "account": "work@example.com"}]` — 불러올 Google 계정과 화면에 표시할 라벨(회사/개인) |
  | `locations` | `[{"label": "집", "coords": "37.5000, 127.0000"}]` — 날씨를 볼 지점 이름과 "위도, 경도" |
  | `morning_calls` | `[{"label": "07:40 모닝콜", "path": "scheduled-actions/.../action.md"}]` — 모닝콜 상태를 읽을 액션 파일 (상대 경로는 실행 디렉터리 → `app.py` 디렉터리 순으로 탐색) |
  | `tasks` | `[{"id": "t_1", "group": "회사", "title": "...", "due": "오늘", "done": false}]` — DB가 비었을 때 최초 시드할 체크리스트 |

### 프론트엔드 `index.html`

- 초기 상태는 호스트가 주입하는 `window.initialData`를 쓰고, 없으면 빈 상태에서 시작합니다.
- 백엔드와 같은 오리진에 있을 때 다음 상대 경로 API를 호출합니다.
  - `GET api/refresh` (+ `?force=1`) — 화면 데이터 일괄 조회
  - `POST api/tasks/add` — 할 일 추가
  - `POST api/tasks/toggle` — 완료 토글
  - `POST api/tasks/delete` — 삭제
- 화면 레이아웃
  - 상단 스트립: 🌤️ 날씨(지점별 현재 기온·상태), ⏰ 평일 모닝콜 활성/일시정지 상태
  - 좌측 패널: 향후 7일 캘린더(설정한 계정들의 일정 병합, 시작 시각 오름차순)
  - 우측 패널: ✅ 업무·개인 체크리스트 — 전체/회사/개인 탭, 미완료 우선 정렬, 항목 추가 입력줄
- 탭이 다시 보이게 되면(`visibilitychange`) 자동으로 데이터를 다시 불러옵니다. "🔄 새로고침" 버튼은 `force=1`로 캐시를 무시합니다.

### 백엔드 `app.py`

Flask + SQLite 단일 파일 앱입니다.

- **DB 위치**: 환경변수 `DATA_DIR`(기본 `app.py`가 있는 디렉터리) 아래 `dashboard.db`
- **캐시 TTL**: 환경변수 `CACHE_TTL`(기본 600초 = 10분). `force=1`이면 TTL을 무시하고 다시 수집합니다.
- **테이블**
  - `tasks(id TEXT PK, grp TEXT, title TEXT, due TEXT, done INTEGER, sort_order INTEGER)` — 테이블이 비어 있으면 설정의 `tasks`로 최초 시드
  - `cache(key TEXT PK, value TEXT, updated_at REAL)` — 라이브 스냅샷 JSON 캐시
- **API**

  | 메서드 | 경로 | 설명 |
  |---|---|---|
  | GET | `/api/load` | 캐시된 스냅샷 + 체크리스트 반환 |
  | GET | `/api/refresh` | 위와 같고 `?force=1`이면 강제 갱신, `refreshed_at`(HH:MM) 포함 |
  | POST | `/api/tasks/toggle` | `{id, done}` |
  | POST | `/api/tasks/add` | `{title, group, due}` — 빈 제목은 400 |
  | POST | `/api/tasks/delete` | `{id}` |

- **스냅샷 수집(`get_live_snapshot`)**: `ThreadPoolExecutor`로 아래 작업을 병렬 실행하고 결과를 `cache` 테이블에 JSON으로 저장합니다.
  - **캘린더**: 외부 `gog` CLI(`gog calendar events ...`)를 subprocess로 호출해 설정에 등록한 계정들의 향후 7일 일정을 가져옵니다. `id, summary, start, end, location`만 선택하고, 설정의 `label`을 `source`로 붙입니다.
  - **날씨**: 외부 `weather` CLI를 설정에 등록한 지점 좌표로 호출해 현재 기온, 상태(한국어 매핑), 최고/최저를 만듭니다.
  - **모닝콜 상태**: 설정에 등록한 `action.md` 헤더를 읽어 `paused: true` 여부로 활성/일시정지 판단.
  - 모든 외부 호출은 timeout 4~5초이며, 실패하거나 출력이 JSON이 아니면 빈 값으로 폴백합니다(대시보드 자체는 계속 뜸).

### 실행

```bash
pip install flask
cp daily-dashboard/config.example.json daily-dashboard/config.json   # 값 수정
python daily-dashboard/app.py        # 또는 flask --app app run (daily-dashboard 디렉터리에서)
```

- `PORT`(기본 5000), `DATA_DIR`, `CACHE_TTL`, `DASHBOARD_CONFIG` 환경변수로 동작을 바꿀 수 있습니다.
- 같은 오리진에서 `index.html`을 함께 서빙하면 프론트가 `api/*` 상대 경로로 백엔드를 호출합니다.

### 외부 의존성

캘린더·날씨 수집은 `gog`, `weather` CLI가 PATH에 있어야 하고, 모닝콜 상태는 설정에 적은 `action.md` 경로가 실제로 있을 때만 읽습니다. 없으면 해당 영역은 비어 있는 채로 렌더링됩니다.
