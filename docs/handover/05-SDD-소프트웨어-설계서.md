# 05. SDD: Executor 소프트웨어 설계서

| 항목 | 값 |
|---|---|
| 대상 | Executor 서비스 (`kimhwajin/executor`) |
| 기준 | `main` `c30ed34` (2026-12-06), 스키마 `0019` |
| 미반영 | PR 49(열림): 커널 프로세스 연속성 검사, 리비전 `0020`·`0021` |
| 관련 문서 | [01 소스코드 설명서](01-소스코드-설명서.md), [02 DB 설계서](02-DB-설계서.md), [03 운영자 가이드](03-운영자-가이드.md), [04 유지보수 가이드](04-유지보수-가이드.md), [06 ADR](06-ADR-아키텍처-결정-기록.md) |

파일 경로는 모두 저장소 루트 기준 전체 경로다(이름만 있는 `config.yml` 등은 루트 파일). 공유 폴더 문서는 공유 폴더 기준 경로로 적는다.

이 문서는 "무엇을, 왜 이런 구조로 만들었나"를 한곳에 모은 설계서다. 파일 단위 설명은 01, 테이블 단위는 02, 결정의 근거와 대안은 06에 있고 여기서는 겹치지 않게 연결만 한다.

---

## 1. 개요

### 1.1 목적

Executor는 호출자(Agent, Batch)가 보낸 Python 코드 묶음을 Jupyter 커널에서 **비동기로** 실행하고, 그 상태와 결과를 보관해 돌려주는 서비스다. 코드를 만들거나 계획을 세우지 않는다. 받은 코드를 정해진 순서로, 정확히 한 번 실행하고, 무슨 일이 있었는지를 잃지 않고 남기는 것이 책임의 전부다.

### 1.2 범위

| 포함 | 제외 |
|---|---|
| 실행 접수(REST, MCP), 멱등 처리 | 코드 생성, 실행 계획(Agent 책임) |
| Jupyter 커널 배정, 실행, 취소, 시간 초과 중단, 재시도 | 최종 사용자 인증(호출 서비스가 넘긴 `X-User-Id`를 신뢰) |
| 결과 저장(공유 PV), 노트북 반영, Artifact 등록·다운로드 | 커널 이미지와 패키지 관리(Jupyter 이미지 책임) |
| 실행 이벤트 발행(Redis Stream) | 이벤트 소비, 화면 |
| Runtime Target(Jupyter 서버) 등록·감시·용량 관리 | Jupyter 서버 자체의 배포·스케일링 |
| 운영 기능: 접수 중단, 일괄 중지, 데이터 purge, 진단 | 메트릭 수집(미구현) |

### 1.3 용어

용어집은 저장소 `docs/code-map.md`와 같다. 이 문서에서 자주 쓰는 것만 적는다.

| 용어 | 뜻 |
|---|---|
| Execution | 실행 요청 한 건. SINGLE 또는 MULTI |
| Operation | 한 번에 받은 Step 묶음. SINGLE은 1개, MULTI는 계속 추가 |
| Step | 노트북 셀 하나에 해당하는 코드 |
| Attempt | Worker가 실행을 claim한 1회 |
| Runtime Target | 실행을 맡는 Jupyter 서버 한 대. 풀(INTERACTIVE, BATCH)에 속한다 |
| lease, fencing token | 실행 한 건의 소유권 기록과, 소유권이 바뀔 때마다 오르는 번호 |
| handover(인계) | Worker 교체 시 커널은 그대로 두고 저널을 재생해 이어받는 것 |
| Outbox | 상태 변경과 같은 트랜잭션에 저장했다가 나중에 Redis로 보내는 이벤트 |

---

## 2. 시스템 맥락

```mermaid
flowchart LR
  A[gaia-api-service] -- "REST (relay 키, 모든 테넌트 대리)" --> E
  B[batch] -- REST --> E
  O["gaia-api-service 관리자 화면 / 운영자"] -- "관리 REST (admin 키 ops)" --> E
  subgraph E["Executor Pod × N (HPA, 단일 컨테이너: API + Worker)"]
  end
  E <-- "상태, 조율(lease, 잠금)" --> DB[(PostgreSQL 공용)]
  E -- "XADD executor.events.{tenant}" --> R[(Redis Sentinel)]
  R -- 구독 --> A
  E -- "HTTP + WebSocket (확장 API)" --> J[Jupyter Runtime Target × M]
  E -- "소스 스냅샷, Step 결과" --> PV[(공유 PV RWX: STORAGE_ROOT)]
  A -- "입력 파일 쓰기, 결과 파일 읽기" --> PV
  J --- JPV[(Jupyter PV RWX: 작업공간, 노트북, Artifact)]
```

| 외부 요소 | 관계 | 계약 |
|---|---|---|
| gaia-api-service | 주 호출자. 실행 제출, 결과 조회, 이벤트 구독 | `dev_docs/executor-api.md`, `dev_docs/executor-events.md` |
| batch | 배치 실행 제출(BATCH 풀) | 같음 |
| PostgreSQL | 유일한 상태 원본이자 Pod 간 조율 수단 | 02 문서 |
| Redis | 이벤트 전달 전용. 테넌트별 Stream | `dev_docs/executor-events.md` |
| 공유 PV | Agent·Executor가 같은 경로로 마운트. 입력 파일과 결과 파일 | `docs/shared-pv-path-contract.md`, `dev_docs/step-result-manifest.md` |
| Jupyter Runtime Target | 커널 실행. Executor 전용 확장 필수 | `deploy/jupyter/README.md`, `src/executor_service/domain/runtime.py` |

---

## 3. 요구사항과 제약

### 3.1 기능 요구사항

| ID | 요구 | 설계 요소 |
|---|---|---|
| F-1 | 코드 묶음을 접수하고 즉시 ID를 돌려준다(비동기) | 제출 유스케이스, `202` 응답 |
| F-2 | 같은 요청을 다시 보내도 한 번만 실행한다 | 멱등 키 + 요청 지문 |
| F-3 | SINGLE: Step을 순서대로 실행하고 커널을 정리한다 | `src/executor_service/infrastructure/execution_worker/single_runner.py` |
| F-4 | MULTI: 커널을 유지한 채 Operation을 이어 붙이고 finalize로 끝낸다 | `src/executor_service/infrastructure/execution_worker/multi_runner.py`, `src/executor_service/infrastructure/execution_worker/multi_lifecycle.py` |
| F-5 | 취소, Step·Operation 시간 초과 중단, 실패 Step부터 재시도 | `src/executor_service/infrastructure/execution_worker/cancellation.py`, `src/executor_service/infrastructure/execution_worker/run_finalizer.py`, 보존 세션 |
| F-6 | 결과(출력 전체, 노트북, Artifact)를 조회·다운로드 | 공유 PV 결과, Runtime 저장소, 조회 API |
| F-7 | 진행 이벤트를 테넌트별로 순서대로 전달 | transactional outbox, Redis Stream |
| F-8 | Jupyter 서버를 등록·감시하고 용량 안에서 배정 | `src/executor_service/infrastructure/runtime_registry/`, `src/executor_service/infrastructure/runtime_target_selector.py` |
| F-9 | 운영자가 접수 중단, 일괄 중지, 데이터 삭제를 할 수 있다 | `src/executor_service/application/maintenance*.py`, `src/executor_service/infrastructure/maintenance*.py`, `src/executor_service/infrastructure/maintenance_runs/`, `src/executor_service/application/execution_purge.py`, `src/executor_service/infrastructure/execution_purge.py` |
| F-10 | 실패 원인과 시도 이력을 남긴다 | `execution_attempts`, `execution_diagnostics` |

### 3.2 비기능 요구사항과 제약

| ID | 요구·제약 | 설계 대응 |
|---|---|---|
| N-1 | **내부 폐쇄망 SaaS k8s.** ConfigMap·Secret 없음, 외부 인터넷 없음 | 설정 파일을 이미지에 포함, 비밀은 해시·사내 AES 암호문, 의존성은 사내 Nexus |
| N-2 | **멀티 컨테이너 불가**(사이드카, 별도 Worker Deployment 불가) | API와 Worker를 한 프로세스 한 컨테이너에 둔다([ADR-007](06-ADR-아키텍처-결정-기록.md#adr-007)) |
| N-3 | **CPU 기반 HPA 자동 적용.** Pod 수가 예고 없이 늘고 준다 | 무상태 Pod, DB로만 조율, 스케일 인 시 인계([ADR-004](06-ADR-아키텍처-결정-기록.md#adr-004), [ADR-009](06-ADR-아키텍처-결정-기록.md#adr-009)) |
| N-4 | Pod가 죽어도 실행이 중복되거나 결과가 섞이면 안 된다 | lease + fencing token, 불변 결과 디렉터리([ADR-008](06-ADR-아키텍처-결정-기록.md#adr-008)) |
| N-5 | 사용자 코드가 다른 사용자 파일을 읽으면 안 된다(보안 점검 지적) | 사용자별 커널 UID([ADR-013](06-ADR-아키텍처-결정-기록.md#adr-013)) |
| N-6 | 공용 PostgreSQL 연결 예산(max_connections 100) | Pod당 최대 15 연결, 원격 I/O 중 연결 미보유 |
| N-7 | Redis 장애가 실행을 멈추면 안 된다 | Redis는 이벤트 전달만, readiness에서 제외 |
| N-8 | 운영 API 문서·MCP는 운영망에서 끈다 | `DOCS_ENABLED`, `MCP_ENABLED` false |
| N-9 | Python 3.12, 사내 표준 로깅(`hcp.framework.logger`) | `src/executor_service/logging_setup.py` |

---

## 4. 아키텍처 뷰

### 4.1 논리 뷰

네 계층(domain ← application ← infrastructure, interfaces → application)과 조립 계층. 상세와 강제 방식은 [01 문서 2장](01-소스코드-설명서.md#2-계층-구조와-의존-규칙).

| 구성요소 | 책임 | 주요 위치 |
|---|---|---|
| API 어댑터 | REST·MCP 요청을 명령·조회로 바꾸고 인증한다 | `src/executor_service/interfaces/` |
| 실행 유스케이스 | 검증, 멱등, 저장 | `src/executor_service/application/services/` |
| 조회 | 실행·이력·결과·노트북·Artifact 조회 | `src/executor_service/application/execution_queries.py`, `src/executor_service/infrastructure/execution_queries/` |
| Execution Worker | 할 일 선택, claim, 실행, 마감, 회수 | `src/executor_service/infrastructure/execution_worker/` |
| Runtime 경계 | Runtime 종류 독립 계약과 Jupyter 드라이버 | `src/executor_service/domain/runtime.py`, `src/executor_service/infrastructure/runtime_adapters.py`, `src/executor_service/infrastructure/jupyter/` |
| Runtime 관리 | Target 등록, 감시, 배정 | `src/executor_service/infrastructure/runtime_registry/`, `src/executor_service/infrastructure/runtime_target_selector.py` |
| 결과 저장 | 공유 PV 스냅샷·결과 | `src/executor_service/infrastructure/result_storage/` |
| 이벤트 | 이벤트 계약, Outbox, 보존 | `src/executor_service/infrastructure/events.py`, `src/executor_service/infrastructure/outbox.py`, `src/executor_service/infrastructure/event_retention.py` |
| 운영 | 접수 중단, 일괄 중지, purge, 진단 | `src/executor_service/application/maintenance*.py`, `src/executor_service/infrastructure/maintenance*.py`, `src/executor_service/infrastructure/maintenance_runs/`, `src/executor_service/application/execution_purge.py`, `src/executor_service/infrastructure/execution_purge.py`, `src/executor_service/infrastructure/diagnostic_*` |

### 4.2 프로세스(동시성) 뷰

Pod 하나 = 프로세스 하나 = asyncio 이벤트 루프 하나. 그 안에서 아래 작업이 함께 돈다.

| 작업 | 개수 | 성격 |
|---|---|---|
| HTTP 요청 처리(Uvicorn) | 요청마다 | 짧은 DB 트랜잭션. 다운로드는 스트리밍 |
| execution-reconciler | 1 | 1초 주기 또는 wake |
| 실행 작업(job) | 최대 `EXECUTION_WORKER_MAX_ACTIVE`(20) + 취소 | 대부분 Jupyter 응답 대기. 파일 쓰기는 스레드 풀 |
| lease heartbeat | 실행마다 | 15초 |
| Outbox 발행 | 1 | 0.5초 |
| 클러스터 주기 작업 6종 | 각 1 | 15초 또는 600초, 클러스터에서 한 Pod만 실제 수행 |

설계 원칙: 이벤트 루프를 막는 작업(파일 I/O, fsync)은 `asyncio.to_thread`, 원격 호출에는 모두 타임아웃, 원격 I/O 동안 DB 연결을 쥐지 않는다. 그래서 동시 실행 수는 DB 풀 크기에 묶이지 않는다.

Pod 간에는 직접 통신이 없다. 모든 조율은 PostgreSQL에서 한다.

| 조율 대상 | 수단 |
|---|---|
| 같은 실행을 두 Pod가 잡지 않기 | `SELECT … FOR UPDATE SKIP LOCKED` + lease 조건 |
| 늦은 쓰기 막기 | fencing token 비교(`require_active_lease`) |
| Target 초과 배정 막기 | 고른 Target 행 `FOR UPDATE` 후 재계산 |
| 주기 작업 중복 줄이기 | `event_retention_lease` 키별 조건부 UPDATE |
| 마이그레이션 한 번만 | PostgreSQL advisory lock |
| 전체 접수 중단 | `executor_maintenance` 행(`FOR SHARE`/`FOR UPDATE`) |

### 4.3 배포 뷰

```mermaid
flowchart TB
  subgraph k8s["사내 SaaS k8s 네임스페이스"]
    subgraph D["Deployment executor (RollingUpdate maxSurge 1 / maxUnavailable 0, HPA CPU)"]
      P1["Pod: executor 컨테이너 1개<br/>requests 250m/512Mi, limits 2/2Gi<br/>/healthz liveness, /readyz readiness"]
      P2["Pod ..."]
    end
    S[Service :8000] --> P1 & P2
    subgraph JP["Jupyter Deployment(들) (root 서버, 커널은 사용자 UID)"]
      J1[Jupyter + executor_resource_extension]
    end
  end
  P1 & P2 --> PVC1[(executor-shared-pvc RWX /mnt/data)]
  J1 --> PVC2[(Jupyter PVC RWX)]
  P1 & P2 --> PG[(PostgreSQL)]
  P1 & P2 --> RS[(Redis Sentinel)]
```

- Executor 컨테이너: UID 1000, read-only 루트 파일시스템, `/tmp`는 emptyDir, capability 전부 drop. `terminationGracePeriodSeconds` 90 = preStop 5초 + HTTP 20초 + Worker drain 30초 + 여유.
- 설정: `APP_ENV=prd` → 이미지 안 `config.prd.yml`. 환경변수가 파일보다 우선.
- Jupyter: 같은 풀의 서버는 같은 Jupyter PVC를 마운트해야 한다. Executor는 Jupyter PVC를 마운트하지 않는다.
- 상세 조건은 저장소 `deploy/kubernetes/README.md`, `deploy/jupyter/README.md`, 03 문서 6.7.

### 4.4 데이터 뷰

| 저장소 | 담는 것 | 소유 | 설계 원칙 |
|---|---|---|---|
| PostgreSQL | 상태, 이력, lease, 이벤트, Outbox, Target, 정비 상태 | Executor | 유일한 상태 원본. 상태값은 문자열 + CHECK. Target에는 FK 없음 |
| 공유 PV `STORAGE_ROOT/executor/executions/` | 소스 스냅샷, Step 결과(manifest, 출력 파일) | Executor 쓰기, Agent 읽기 | 불변. `.partial` → rename 확정. sha256 검증 |
| Jupyter PV `tenants/{t}/users/{u}/…` | 작업공간, 노트북, Artifact | Jupyter(확장) | Executor는 HTTP로만 접근. 사용자 폴더 `0700` |
| Redis Stream `executor.events.{tenant}` | 발행된 이벤트 사본 | Executor 쓰기, Agent 읽기 | 7일 보존. 원본은 DB |

ERD와 테이블 정의는 [02 문서](02-DB-설계서.md).

---

## 5. 동적 설계

### 5.1 Execution 상태 기계

전이 표의 원본은 `src/executor_service/domain/transitions.py`이며 다이어그램은 [02 문서 2.3](02-DB-설계서.md#23-상태와-전이)에 있다. 요약:

| 현재 | 다음 | 계기 |
|---|---|---|
| QUEUED | RUNNING / CANCEL_REQUESTED / FAILED | claim / 취소 / 대기 초과 등 |
| RUNNING | SUCCEEDED / FAILED / WAITING_FOR_OPERATION / CANCEL_REQUESTED / QUEUED | 완료 / 실패 / MULTI Operation 완료 / 취소 / 보존 세션 재시도가 Target을 기다림, 시작 전 실패 재대기 |
| WAITING_FOR_OPERATION | QUEUED / FINALIZING / CANCEL_REQUESTED / FAILED | 다음 Operation / finalize / 취소 / 대기 초과 |
| FINALIZING | RUNNING / CANCEL_REQUESTED / FAILED | 마무리 실행 |
| CANCEL_REQUESTED | CANCELLED / FAILED | 취소 완료 / 최대 수명 초과로 중지 |
| FAILED | QUEUED | SINGLE 재시도 |

### 5.2 주요 시나리오

| 시나리오 | 흐름 | 상세 |
|---|---|---|
| 제출 | 검증 → 멱등 조회 → 스냅샷(연결 없이) → INSERT → 202 → 같은 Pod Worker wake | 01 문서 4.1 |
| SINGLE 실행 | admission → claim(Target, fencing, lease, Attempt) → 작업공간·노트북·커널 → Step마다 저널 실행·결과 봉인·DB 반영 → 노트북 반영 → 커널 삭제 → 완료 이벤트 | 01 문서 4.2 |
| MULTI | 첫 Operation 후 WAITING_FOR_OPERATION(커널 유지) → Operation 추가 시 같은 Target·커널로 QUEUED → … → finalize 또는 대기 초과로 종료 | `src/executor_service/infrastructure/execution_worker/multi_runner.py`, `src/executor_service/infrastructure/execution_worker/multi_lifecycle.py` |
| 취소 | API가 CANCEL_REQUESTED → Worker가 취소 lease 획득, fencing 증가 → 커널 interrupt·확인 → CANCELLED | `src/executor_service/infrastructure/execution_worker/cancellation.py` |
| 시간 초과 | Step·Operation 한도 초과 → interrupt → 멈춤 확인 결과(`runtime_abort_status`)로 실패 확정 | `src/executor_service/infrastructure/execution_worker/run_finalizer.py` |
| 실패 후 재시도 | TOOL_ERROR면 커널 1시간 보존 → `POST retry` → 같은 커널에서 실패 Step부터 | `src/executor_service/infrastructure/execution_worker/claiming.py` 보존 세션 |
| 스케일 인 | SIGTERM → claim 중단 → 30초 대기 → 남은 Step은 handover 기록 → 다른 Pod가 저널 재생 | 01 문서 5.2 |
| Pod 크래시 | lease 60초 만료 → lease-recovery가 저널 있으면 인계, 없으면 LEASE_EXPIRED | 01 문서 5.2 |
| 스케일 아웃 | 새 Pod 기동 정리 → 1초 폴링으로 대기 실행을 나눠 가짐. 설정 불필요 | 03 문서 3장 |
| Jupyter 장애 | 시작 전이면 QUEUED로 되돌리고 Target OFFLINE(최대 2회), 실행 중이면 RUNTIME_SESSION_LOST. probe 복구 시 ACTIVE | 01 문서 4.2 |
| 이벤트 발행 | 상태 변경 트랜잭션에 이벤트+Outbox → 발행기가 순서대로 XADD → PUBLISHED | 01 문서 4.3 |

흐름도 그림은 공유 폴더 `executor-deliverables/diagrams/03-흐름-*.drawio`(제출, Worker 실행, MULTI, 취소, 인계, 이벤트).

---

## 6. 인터페이스 설계

### 6.1 REST (`/api/v1`)

| 묶음 | 경로 | 권한 |
|---|---|---|
| 실행 명령 | `POST /executions`, `/executions/{id}/cancel`, `/retry`, `/operations`, `/finalize` | 호출자 |
| 실행 조회 | `GET /executions`, `/executions/{id}`(`wait_seconds`), `/result`, `/kernel-usage`, `/diagnostics`, `/steps[/{id}]`, `/operations[/{id}[/result|/steps]]`, `/attempts[/{id}[/steps]]`, `/events` | 호출자(소유 테넌트·사용자만) |
| 노트북 | `GET /executions/{id}/notebook`, `/notebook/cells/{index}` | 호출자 |
| Artifact | `GET /executions/{id}/artifacts`, `POST /executions/{id}/artifacts`, `GET /artifacts`, `/artifacts/{id}`, `/artifacts/{id}/content`(Range) | 호출자 |
| Runtime | `POST/GET /runtime-targets`, `GET /runtime-pools`, `GET/DELETE /runtime-targets/{id}`, `/kernels`, `DELETE /kernels/{kernel_id}`, `POST /probe`, `/drain`, `/activate`, `/disable` | admin |
| 정비 | `GET /maintenance`, `POST /maintenance/drain`, `/activate`, `/runs`, `GET /runs/{id}[/targets]`, `POST /maintenance/execution-purges` | admin |
| 이벤트 진단 | `GET /event-streams[/{tenant}[/entries|/groups/{group}/pending]]` | admin |
| 상태 | `/healthz`, `/readyz`(공개), `/workerz`(admin) | |

전체 계약은 `dev_docs/api-reference/`와 OpenAPI(`dev_docs/api-reference/openapi.json`).

### 6.2 인증과 식별

| 헤더 | 의미 |
|---|---|
| `X-Api-Key` | 호출 서비스 키. 서버는 SHA-256만 보관(`AUTH_CLIENTS`) |
| `X-Tenant-Id` | relay 키가 대리할 테넌트(`allowed_tenants`, `["*"]` 허용) |
| `X-User-Id` | 최종 사용자(사번 등). 형식만 검사하고 신뢰한다 |
| `X-Project-Id`, `X-Session-Id` | 사용자 분석 범위. 작업공간 경로가 된다 |
| `X-Request-ID` | 추적용. 오류 로그에 남는다 |

키 종류: relay(`gaia-api-service`, `batch`), admin(`ops`). 실행은 테넌트가 다르면 404로 숨기고, `X-User-Id`가 있으면 사용자까지 맞아야 한다.

### 6.3 MCP

`/mcp`(Streamable HTTP, stateless). 도구 31개, REST와 같은 유스케이스·계약을 쓴다. 운영(stg·prd)에서는 꺼져 있고 개발·검증용이다. 목록은 `dev_docs/api-reference/04-mcp.md`.

### 6.4 이벤트

Redis Stream `executor.events.{tenant}`, 봉투 필드 `event_id`, `event_type`, `schema_version`("1.0"), `execution_id`, `event_sequence`, `payload`, `occurred_at`, `tenant_id`. 이벤트 8종과 payload는 `src/executor_service/infrastructure/events.py`, 소비자 안내는 `dev_docs/executor-events.md`. 보장: 실행 단위 순서, at-least-once.

### 6.5 오류 형식

`{"error": {"code", "message", "details"}}`. `code`는 대문자 snake_case이고 호출자는 이것으로만 분기한다. 코드 목록은 `src/executor_service/domain/errors.py`, 문서는 `dev_docs/errors.md`. DB 연결 문제는 `503 DATABASE_UNAVAILABLE`(재시도 가능), 그 외 예기치 못한 오류는 `500 INTERNAL_ERROR`.

### 6.6 Runtime 계약 (Executor ↔ Jupyter 확장)

Executor 쪽 계약은 `src/executor_service/domain/runtime.py`의 `RuntimeDriver`, Jupyter 쪽 구현은 확장 라우트 `/executor/kernels/{id}/executions`(저널), `/executor/resource-status`, `/executor/kernel-usage`, `/executor/storage/...`. 확장과 Executor는 함께 버전을 관리하며, 새 필드는 "없으면 예전처럼" 동작하게 만든다.

---

## 7. 품질 속성 설계

| 속성 | 설계 |
|---|---|
| 확장성(HPA) | 무상태 Pod, DB로만 조율. Pod당 동시 실행 상한(20)으로 백로그를 여러 Pod에 나눔. 용량이 찼을 때 claim을 시도하지 않아 헛 CPU가 HPA를 부풀리지 않음. 주기 작업은 Pod 수가 늘어도 클러스터에서 한 번 |
| 가용성 | 스케일 인·롤링 업데이트에 실행 인계, 크래시는 lease 만료 후 회수(최대 약 75초 정지). Worker 루프가 죽으면 liveness로 재시작. Redis 장애는 이벤트 지연만 |
| 일관성 | 상태 원본 DB 하나, 전이 표 하나, fencing으로 늦은 쓰기 차단, 이벤트는 상태와 같은 트랜잭션, 결과 파일 불변 |
| 정확히 한 번 실행 | 저널 요청 ID로 코드는 한 번만 보냄. 인계는 재생. 성공한 코드는 재실행하지 않음 |
| 보안 | API 키 해시 보관, 테넌트·사용자 소유 검사, 관리 API admin 전용, 커널은 사용자 UID로 실행(다른 사용자 파일 접근 불가), 파일 접근은 `O_NOFOLLOW`, 공유 PV 경로 안전 검사, 운영망에서 문서·MCP 끔, 요청 본문 상한(30 MiB) |
| 성능 | 원격 I/O 중 DB 연결 미보유, fsync 최소화(Operation 스냅샷 1회, Step 봉인 1회), 노트북 반영은 Operation마다 1회, Jupyter 클라이언트 재사용, 상태 조회 롱폴 |
| 관측성 | 표준 로그, Runtime 실패 구조화 로그, 실행별 진단·이벤트·시도 이력 API, `/workerz`, 이벤트 스트림 진단 API. 메트릭 엔드포인트는 없음 |
| 확장 용이성 | Runtime 종류는 어댑터 하나로 추가(capability 기반). 새 기능 연결 지점은 01 문서 8장 |
| 운영성 | 접수 중단·재개, 일괄 중지 Run, Target drain, 고아 커널 정리, purge(dry run, 한도, 재개 가능) |

부하 특성과 병목은 [03 문서 2장](03-운영자-가이드.md#2-부하를-받는-지점).

---

## 8. 가정과 한계

| 항목 | 내용 |
|---|---|
| Jupyter 서버 재시작 | 실행 저널이 컨테이너 임시 경로라 사라진다. 실행 중 Step은 `LOST`로 실패한다(의도) |
| MULTI 커널 소실 | 커널 상태를 재현하지 않는다. 실행이 실패한다(`docs/deferred-decisions.md` DD-005) |
| 호출자 신뢰 | `X-User-Id`, `X-Tenant-Id`는 relay 키를 가진 호출자가 정한다 |
| 메모리 격리 | 커널별 메모리 상한은 없다. 배정 가능 메모리 계산으로 컨테이너 OOM 가능성을 줄일 뿐이다 |
| 데이터 보존 | 자동 purge 정책이 없다 |
| 메트릭 | 없다 |
| `durable_workspace=False` Runtime | 계약만 있고 구현되지 않았다 |

---

## 9. 추적표 (요구 → 결정 → 코드)

| 요구 | ADR | 핵심 코드 | 검증 |
|---|---|---|---|
| N-2 단일 컨테이너 | ADR-007 | `src/executor_service/container.py`, `src/executor_service/infrastructure/execution_worker/worker.py` | `tests/test_main.py`, `tests/test_http_endpoints.py` |
| N-3 HPA | ADR-004, ADR-009, ADR-014 | `src/executor_service/infrastructure/execution_worker/work_admission.py`, `src/executor_service/infrastructure/cluster_passes.py`, `src/executor_service/infrastructure/execution_worker/worker.py stop` | `tests/test_work_admission.py`, `tests/test_worker_drain.py`, `tests/test_multi_worker_postgres.py` |
| N-4 중복·혼입 방지 | ADR-008 | `src/executor_service/infrastructure/execution_leases.py`, `src/executor_service/infrastructure/execution_worker/claiming.py`, `src/executor_service/infrastructure/result_storage/paths.py` | `tests/test_lease_*`, `tests/test_cancellation_ownership.py` |
| F-7 이벤트 | ADR-010 | `src/executor_service/infrastructure/execution_worker/event_writer/`, `src/executor_service/infrastructure/outbox.py` | `tests/test_events.py`, `tests/test_tenant_event_streams.py` |
| F-1, F-2 비동기·멱등 | ADR-001, ADR-011 | `src/executor_service/application/services/submission.py`, `src/executor_service/domain/fingerprints.py` | `tests/test_execution_service.py` |
| N-5 사용자 격리 | ADR-013 | `src/executor_service/infrastructure/runtime_user_ids.py`, 확장 `deploy/jupyter/extension/src/executor_resource_extension/provisioner.py`·`deploy/jupyter/extension/src/executor_resource_extension/isolation.py` | `tests/test_runtime_user_ids.py`, 확장 `deploy/jupyter/extension/tests/test_user_isolation.py` |
| F-8 Runtime | ADR-006, ADR-012 | `src/executor_service/infrastructure/runtime_adapters.py`, `src/executor_service/infrastructure/runtime_target_selector.py` | `tests/test_runtime_adapters.py`, `tests/test_target_selector_logging.py` |
| 저장소 분리 | ADR-002 | `src/executor_service/infrastructure/result_storage/`, `src/executor_service/infrastructure/runtime_storage.py` | `tests/test_result_storage.py`, `tests/test_runtime_storage_access.py` |
