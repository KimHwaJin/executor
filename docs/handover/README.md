# Executor 인수인계서

기준: 저장소 `kimhwajin/executor` `main` `c30ed34` (2026-12-06, PR 48 머지 직후), 스키마 리비전 `0019`
열린 PR: PR 49(커널 프로세스 연속성 검사 등, 리비전 `0020`·`0021`). 문서 곳곳에 `PR 49`로 머지 후 바뀌는 점을 적었다.

파일 경로는 모두 저장소 루트 기준 전체 경로다(이름만 있는 `config.yml` 등은 루트 파일). 공유 폴더 문서는 공유 폴더 기준 경로로 적는다.

이 문서는 인수인계 묶음의 표지다. 서비스가 무엇이고, 무엇에 기대어 돌며, 지금 무엇이 남았는지를 적는다. 상세는 아래 문서로 이어진다.

| 문서 | 내용 |
|---|---|
| [01. 소스코드 설명서](01-소스코드-설명서.md) | **코드 리뷰용.** 저장소 지도, 계층, 모듈 사전, 실행 흐름, Worker 상세, 불변식, 기능 추가 가이드(REST, MCP, 이벤트, 상태, 마이그레이션, 설정, Runtime, 주기 작업, 확장 API), 테스트 지도, 읽는 순서 |
| [02. DB 설계서와 ERD](02-DB-설계서.md) | 논리·물리 설계, ERD, 마이그레이션 이력, 보존과 purge, 공유 스토리지 구조, 테이블별 정의(생성) |
| [03. 운영자 가이드](03-운영자-가이드.md) | 부하 지점, 스케일·재시작 동작, 장애 진단, 진단 SQL, 운영 작업(Target, 접수 중단, 커널 정리, Jupyter 배포 조건), purge |
| [04. 유지보수 가이드](04-유지보수-가이드.md) | 작업·머지 규칙, 변경 체크리스트, 같이 고칠 문서, 릴리스·배포·롤백, 의존성 갱신, 정기 점검, 남은 일 |
| [05. SDD 소프트웨어 설계서](05-SDD-소프트웨어-설계서.md) | 목적·범위, 시스템 맥락, 요구사항과 제약, 논리·프로세스·배포·데이터 뷰, 상태 기계, 인터페이스, 품질 속성, 추적표 |
| [06. ADR 아키텍처 결정 기록](06-ADR-아키텍처-결정-기록.md) | 결정 20건(맥락, 결정, 대안, 결과, 근거)과 유보된 결정 |

이 묶음은 저장소 `docs/handover/`와 프로젝트 공유 폴더 `executor-handover/`에 같은 내용으로 있다. 본문의 "공유 폴더 `executor-review/…`" 등은 저장소 밖 프로젝트 공유 폴더의 검토 기록을 가리킨다.

처음 보는 사람은 이 문서 → 05 SDD → 01 → 06 순서로, 운영자는 03 → 04 순서로 읽으면 된다.

## 1. 서비스 정의

Executor는 호출자(Agent, Batch)가 보낸 Python 코드 묶음을 Jupyter 커널에서 **비동기로** 실행하고, 그 상태와 결과를 보관해 돌려주는 서비스다.

- 요청을 받으면 즉시 `202`로 접수만 하고, 실제 실행은 같은 프로세스의 Worker가 나중에 가져가 처리한다.
- 실행 상태와 이력은 PostgreSQL, Step 결과 파일은 공유 PV, 진행 이벤트는 Redis Stream으로 전달한다.
- 실행 단위는 `Execution > Operation > Step`이다. Step 하나가 노트북 셀 하나다.
  - **SINGLE**: Operation 하나로 끝나는 실행. 끝나면 커널을 정리한다.
  - **MULTI**: 커널을 살려 둔 채 Agent가 Operation을 이어 붙이는 대화형 실행. `finalize`나 대기 시간 초과로 끝난다.

하지 않는 일: 코드 생성, 최종 사용자 인증(호출 서비스가 넘긴 `X-User-Id` 등을 신뢰), 커널 이미지 관리(Jupyter 이미지 쪽 책임), 자동 데이터 삭제(운영자 purge만 있다).

배포 환경: 내부 폐쇄망 SaaS k8s, **단일 컨테이너**(사이드카 불가), **CPU 기반 HPA 자동 적용**. 그래서 API와 Worker가 한 프로세스에 있고 Pod끼리는 DB로만 조율한다([ADR-007](06-ADR-아키텍처-결정-기록.md#adr-007), [ADR-004](06-ADR-아키텍처-결정-기록.md#adr-004)).

## 2. 시스템 구성

```mermaid
flowchart LR
  A[gaia-api-service] -- REST / MCP --> E
  B[batch] -- REST --> E
  subgraph E[Executor Pod: API + Worker 한 프로세스]
    API[HTTP API] --> DB[(PostgreSQL)]
    W[Worker] --> DB
    OB[Outbox 발행] --> R[(Redis Stream)]
  end
  W -- 코드 실행 / 저널 스트림 --> J[Jupyter Runtime Target들]
  W -- 결과 파일 --> PV[(공유 PV: STORAGE_ROOT)]
  API -- 소스 스냅샷 --> PV
  R -- executor.events.{tenant} --> A
  A -- 결과 파일 직접 읽기 --> PV
```

| 구성 요소 | 역할 | 끊기면 |
|---|---|---|
| PostgreSQL | 유일한 상태 원본. Worker 사이 조율(lease, 행 잠금)도 여기서 한다 | 서비스 전체 중단. readiness 실패 |
| Redis | 실행 이벤트 전달 전용. 테넌트별 Stream `executor.events.<tenant>` | 이벤트만 지연. Outbox에 쌓였다가 복구 후 순서대로 발행 |
| 공유 PV (`STORAGE_ROOT`) | 소스 스냅샷, Step 결과(manifest, 출력). Agent·Batch와 같은 경로로 마운트 | 제출과 Step 마감 실패 |
| Jupyter Runtime Target | 커널 실행. Executor 전용 확장(`deploy/jupyter/extension`)이 필수 | 해당 Target만 OFFLINE, 다른 Target으로 배정 |
| Jupyter PV | 커널 작업공간, 노트북, Artifact. 공유 PV와 별개 저장소 | 노트북·Artifact 조회 실패 |

Executor는 여러 Pod로 떠도 서로 직접 통신하지 않는다. 모든 조율은 PostgreSQL 행(lease, fencing token, `SKIP LOCKED`)으로 한다. 그래서 Pod 수가 바뀌어도 설정 변경 없이 동작한다.

## 3. 기술 스택

Python 3.12, FastAPI + Uvicorn, SQLAlchemy 2 (async, psycopg 3), Alembic, redis-py, httpx와 websockets(Jupyter 연결), MCP Python SDK. 패키지·실행은 `uv`.

## 4. 저장소와 작업 규칙

| 위치 | 내용 |
|---|---|
| `src/executor_service/` | 서비스 코드 (205개 파일, 약 33,900줄) |
| `migrations/versions/` | Alembic 리비전 `0001`~`0019` |
| `tests/` | 단위·통합 테스트 |
| `scripts/` | 스모크·부하·장애 주입 스크립트 |
| `deploy/jupyter/` | Executor 전용 Jupyter 이미지와 확장 |
| `docs/`, `dev_docs/` | 주제별 상세 문서(영문 위주). 이 묶음과 다르면 코드와 이 묶음이 기준 |
| `config.yml`, `config.{dev,stg,prd}.yml` | 설정. 이미지에 함께 들어간다 |
| `config.example.yml` | 모든 설정 키와 기본값, 한국어 설명. 서비스는 읽지 않는다 |

- `main`에 직접 작업하지 않고 작업 브랜치에서 한다. 머지는 GitHub 버튼이 아니라 **로컬 `git merge` 후 push**한다.
- 머지 전 확인: `uv run ruff check .`, `uv run ty check`, `uv run pytest`, `uv run alembic check`. 상세는 [04 문서](04-유지보수-가이드.md).
- 스키마 변경은 확장 후 축소(expand, then contract) 원칙. 컬럼 삭제·이름 변경은 코드가 그 컬럼을 안 쓰게 된 **다음 릴리스**에 한다. 롤링 업데이트 중 구·신 Pod가 같은 스키마를 쓰기 때문이다.

## 5. 비밀값

값은 문서에 적지 않는다. 플랫폼에 Secret이 없어 `config.{APP_ENV}.yml`에 들어간다.

| 키 | 용도 | 주의 |
|---|---|---|
| `AUTH_CLIENTS[].key_sha256` | 호출자 API 키의 SHA-256 | 원문은 저장하지 않는다. 발급은 `scripts/generate_api_keys.py`, 교체 중에는 신·구 해시를 함께 둔다 |
| `DATABASE_URL` | PostgreSQL 접속 | |
| `REDIS_URL` 또는 `REDIS_SENTINEL_*` | Redis 접속. prd는 Sentinel, 비밀번호는 사내 AES 암호문 | |
| `RUNTIME_CREDENTIAL_KEY` | Runtime Target 토큰을 DB에 암호화하는 Fernet 키 | **바꾸면 등록된 Target 토큰을 모두 못 읽는다.** 교체하려면 Target을 전부 다시 등록해야 한다 |

호출자: `gaia-api-service`(relay, 모든 테넌트 대리), `batch`(relay), `ops`(admin, 관리 API 전용).

## 6. 현재 상태와 남은 일

### 6.1 11/22 이후 바뀐 것 (요약)

| 영역 | 변경 |
|---|---|
| 결과 저장 | 소스 스냅샷을 Operation 디렉터리에 한 번에 기록, Step 결과의 사본·중간 파일 제거, fsync 최소화(PR 27, 28) |
| 성능 | 노트북 반영을 Operation마다 1회로, Jupyter 클라이언트 재사용, 상태 조회 롱폴(`wait_seconds`), 접수 직후 같은 Pod Worker 깨우기, Step당 DB 왕복 감소(PR 29~39) |
| 사용자 격리 | 커널을 사용자별 OS UID로 실행, 사용자 폴더 `0700`, Jupyter 서버 root(리비전 0018) |
| 관측 | Step별 커널 최대 메모리·CPU 기록(0017), 실행·Target 커널 사용량 API |
| 안정성 | Worker 루프가 죽으면 `/healthz` 503으로 재시작, 시작 전 Target 실패 시 재대기(최대 2회), 용량이 없으면 claim 시도 안 함, lease를 잃은 작업 즉시 중단 |
| 운영 | 실행 데이터 purge API(0019), 실행 무관 Artifact 목록, 고아 커널 조회·삭제, MULTI 대기 감사 상한 제거 |
| 코드 정리 | 러너·claim·MCP 등록 함수 분리, 드라이버 생성 일원화, `docs/code-map.md`·`docs/README.md`·`scripts/README.md` 추가 |

전체 이력은 공유 폴더 `notes/2026-12-06-작업이력.md`와 저장소 `git log`.

### 6.2 진행 중

| 항목 | 상태 | 문서 영향 |
|---|---|---|
| PR 49: 커널 프로세스 연속성(`instance_id`), 저널 실패 시 대기자 해제, purge된 Artifact 복구, 멱등 경합 시 스냅샷 정리 | 열림 | 머지되면 기대 리비전 `0021`, 02 문서 부록 재생성, 01 문서의 `PR 49` 표시 정리 |

### 6.3 알려진 한계 (운영 전 결정 필요)

| 한계 | 내용 |
|---|---|
| 데이터 보존 정책 | purge 기능은 있지만 언제 무엇을 지울지 정하지 않았다. 자동 주기 purge 없음 |
| 메트릭 없음 | `/metrics`가 없다. 관측은 로그, `/workerz`, 관리 API, SQL |
| 출력 상한 미확정 | `RUNTIME_MAX_OUTPUT_MESSAGE_BYTES` 32 MiB는 운영값으로 승인되지 않았다 |
| 품질 게이트 CI 미연결 | 게이트 스크립트는 있으나 사내 CI에 연결되지 않았다(`--integration`의 잘못된 파일 참조는 PR 50에서 수정) |
| 커널별 메모리 상한 없음 | 배정 계산으로 OOM 가능성을 줄일 뿐, 돌고 있는 커널이 커지는 것은 막지 못한다 |

### 6.4 참고 기록

공유 폴더의 검토 문서가 변경 이유를 담고 있다. 주요 결정은 [06 ADR](06-ADR-아키텍처-결정-기록.md)에 근거 문서와 함께 정리했다.

## 7. 담당

| 영역 | 담당 | 연락처 |
|---|---|---|
| Executor 서비스 | (작성 필요) | |
| PostgreSQL | (작성 필요) | |
| Redis | (작성 필요) | |
| Jupyter Runtime | (작성 필요) | |
