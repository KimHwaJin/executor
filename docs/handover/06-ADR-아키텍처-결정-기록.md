# 06. ADR: Executor 아키텍처 결정 기록

기준: `main` `0bfccb6` (2026-12-15). 설계 전체 그림은 [05. SDD](05-SDD-소프트웨어-설계서.md), 코드 위치는 [01. 소스코드 설명서](01-소스코드-설명서.md).

파일 경로는 모두 저장소 루트 기준 전체 경로다(이름만 있는 `config.yml` 등은 루트 파일). 공유 폴더 문서는 공유 폴더 기준 경로로 적는다.

## 읽는 법

- 결정 하나가 항목 하나다. 각 항목은 **상태 · 맥락 · 결정 · 검토한 대안 · 결과(얻은 것과 치른 것) · 근거**로 적는다.
- ADR-001~006은 저장소 `docs/architecture-decisions.md`(영문)에 이미 있던 결정을 한국어로 옮기고 현재 코드에 맞게 보강했다. ADR-007 이후는 코드와 공유 폴더 `executor-review/` 검토 문서에 흩어져 있던 결정을 이번에 모은 것이다.
- 상태: `채택`(현재 코드가 따름), `대체됨`(뒤 결정이 바꿈), `유보`(정하지 않음, `docs/deferred-decisions.md`).
- 새 결정은 다음 번호로 추가하고, 바뀐 결정은 지우지 않고 상태를 `대체됨`으로 바꾼 뒤 새 항목을 가리킨다. 저장소 `docs/architecture-decisions.md`에도 같이 반영한다.

## 목록

| 번호 | 결정 | 상태 |
|---|---|---|
| [ADR-001](#adr-001) | Agent와 Executor의 경계는 비동기 Operation이다 | 채택 |
| [ADR-002](#adr-002) | 저장소 소유를 공유 PV(결과)와 Jupyter PV(작업공간)로 나눈다 | 채택 |
| [ADR-003](#adr-003) | Execution Worker를 책임별 협력 객체로 나눈다 | 채택 |
| [ADR-004](#adr-004) | 작업 분배는 PostgreSQL 폴링으로, 주기 작업은 클러스터에서 한 Pod만 | 채택 |
| [ADR-005](#adr-005) | Executor 자체 분산 추적(tracing)을 없앤다 | 채택 |
| [ADR-006](#adr-006) | Runtime 종류를 어댑터로 꽂을 수 있게 한다 | 채택 |
| [ADR-007](#adr-007) | API와 Worker를 한 프로세스, 한 컨테이너에 둔다 | 채택 |
| [ADR-008](#adr-008) | 실행 소유권은 DB lease와 fencing token으로 지킨다 | 채택 |
| [ADR-009](#adr-009) | 실행 출력은 Jupyter 쪽 저널에 남기고, Worker 교체는 저널 재생(인계)으로 한다 | 채택 |
| [ADR-010](#adr-010) | 이벤트는 transactional outbox로, 테넌트별 Redis Stream에 발행한다 | 채택 |
| [ADR-011](#adr-011) | 멱등 키는 요청 본문에 두고 요청 지문으로 충돌을 가린다 | 채택 |
| [ADR-012](#adr-012) | Runtime 배정은 DB 전역 용량 계산으로, 메모리 여유 우선, 용량 없으면 claim하지 않는다 | 채택 |
| [ADR-013](#adr-013) | 사용자 격리는 커널을 사용자별 OS UID로 실행해 지킨다 | 채택 |
| [ADR-014](#adr-014) | readiness는 DB 스키마와 Worker 수락만, liveness는 Worker 루프 생존을 본다 | 채택 |
| [ADR-015](#adr-015) | 스키마는 확장 후 축소, 마이그레이션은 기동 시 한 Pod가 | 채택 |
| [ADR-016](#adr-016) | 설정은 이미지에 넣고 비밀은 해시·암호문으로 둔다 | 채택 |
| [ADR-017](#adr-017) | 실행 데이터 삭제는 자동 보존이 아니라 운영자 purge로 한다 | 채택(정책은 유보) |
| [ADR-018](#adr-018) | 오류 응답은 한 형식, 호출자는 `code`로만 분기한다 | 채택 |
| [ADR-019](#adr-019) | Redis 최소 버전을 6.2로 올리고 `XTRIM MINID`로 보존한다 | 채택 |
| [ADR-020](#adr-020) | MCP 서버는 유지하되 운영망에서는 끈다 | 채택 |

---

<a id="adr-001"></a>
## ADR-001. Agent와 Executor의 경계는 비동기 Operation이다

- 상태: 채택 (2026-08-13, API 계약 v2로 2026-08-19 갱신)

**맥락.** Agent는 대화와 계획(Task, Plan, LangGraph 체크포인트)을, Executor는 코드 실행을 맡는다. 실행은 몇 초에서 며칠까지 걸리고, Agent는 한 번의 판단마다 여러 셀을 한꺼번에 보내기도 하고 결과를 보고 다음 셀을 정하기도 한다.

**결정.**
- Agent의 판단 하나 = Executor의 Operation 하나(순서 있는 Step 1개 이상). ID(`execution_id`, `operation_id`, `step_id`)는 Executor가 만들어 즉시 돌려주고, Agent는 자기 계획 객체 옆에 저장한다. 두 서비스는 테이블이나 계획 ID를 공유하지 않는다.
- `operation_mode`로 오케스트레이션을 나눈다. SINGLE은 Operation 하나로 끝나고 커널을 정리한다. MULTI는 커널을 유지한 채 `WAITING_FOR_OPERATION`에 머물고, Agent가 Operation을 더 붙이거나 finalize한다. 실행한 Step은 바꿀 수 없다.
- 제출과 Operation 추가는 `202`로 접수만 한다. 진행은 이벤트로 알리고, 정본 결과는 조회 API(`execution_result_get` 등)로 맞춘다. 이벤트 payload에는 요약과 공유 PV 결과 참조만 싣는다.

**검토한 대안.** 동기 실행 API(긴 요청이 게이트웨이 타임아웃과 Pod 교체에 걸림), Agent 계획 객체를 Executor가 직접 저장(두 서비스 결합).

**결과.** Pod가 바뀌어도 요청이 끊기지 않고, 두 서비스가 독립 배포된다. 대신 호출자는 이벤트 구독 또는 롱폴(`wait_seconds`)로 완료를 알아내야 한다.

**근거.** 저장소 `docs/architecture-decisions.md` ADR-001, `dev_docs/executor-api.md`.

<a id="adr-002"></a>
## ADR-002. 저장소 소유를 공유 PV(결과)와 Jupyter PV(작업공간)로 나눈다

- 상태: 채택 (2026-08-13, 2026-10-31 PV 분리 검토로 재확인)

**맥락.** 결과는 Agent가 직접 읽어야 하고, 노트북·Artifact는 커널이 만든다. 두 가지를 한 볼륨에 두면 Executor가 Jupyter 볼륨을 마운트해야 하고, 커널이 결과 파일을 건드릴 수 있다.

**결정.**
- Agent·Executor 공유 PV: PATH 입력, 불변 소스 스냅샷, Step 출력 전체(`executor/executions/...`). Executor가 쓰고 Agent가 읽는다.
- Jupyter PV: 작업공간, 노트북, 리포트, Artifact. Jupyter(확장)만 쓴다. **Executor는 마운트하지 않고 드라이버(HTTP)로만 접근한다.**
- PostgreSQL에는 상태, 요약, 상대경로 참조만. 출력 본문은 DB와 Redis에 넣지 않는다.
- 노트북은 결과의 "투영"이다. 투영이 실패해도 성공한 Step을 되돌리지 않는다.

**검토한 대안.** 하나의 공용 볼륨(격리와 소유가 흐려짐), 출력 본문을 DB에 저장(DB 크기·연결 시간 증가).

**결과.** 두 PV를 완전히 다른 스토리지로 분리해도 코드 변경이 없다. 같은 풀의 Jupyter 서버는 같은 Jupyter PV를, 모든 Executor 레플리카는 같은 공유 PV를 마운트해야 한다(배포 조건).

**근거.** 저장소 ADR-002, 공유 폴더 `executor-review/pv-separation-review.md`.

<a id="adr-003"></a>
## ADR-003. Execution Worker를 책임별 협력 객체로 나눈다

- 상태: 채택 (2026-08-30, 2026-12-06 러너·claim·MCP 함수 분리로 보강)

**맥락.** Worker가 하나의 큰 모듈이라 수락, claim, 실행, 취소, 회수, 이벤트가 뒤섞여 있었다.

**결정.** `src/executor_service/infrastructure/execution_worker/worker.py`는 수명 파사드만 맡고, 수락(`src/executor_service/infrastructure/execution_worker/work_admission.py`), 슬롯(`src/executor_service/infrastructure/execution_worker/dispatcher.py`), claim(`src/executor_service/infrastructure/execution_worker/claiming.py`), 모드별 실행(`src/executor_service/infrastructure/execution_worker/single_runner.py`, `src/executor_service/infrastructure/execution_worker/multi_runner.py`), 공통 Step 처리(`src/executor_service/infrastructure/execution_worker/step_flow.py`), 결과 반영(`src/executor_service/infrastructure/execution_worker/step_executor.py`), 마감(`src/executor_service/infrastructure/execution_worker/run_finalizer.py`), 취소(`src/executor_service/infrastructure/execution_worker/cancellation.py`), 회수(`src/executor_service/infrastructure/execution_worker/lease_recovery.py`), 이벤트(`src/executor_service/infrastructure/execution_worker/event_writer/`)로 나눈다. 협력 객체는 파사드를 import하지 않는다. 믹스인, 호환 프록시, 범용 `utils.py`로 결합을 감추지 않는다.

**결과.** 협력 객체 단위로 나뉘어 각 책임이 작다. 대신 실행 하나를 따라가려면 여러 파일을 넘나들어야 해서 [01 문서 9.1](01-소스코드-설명서.md#91-읽는-순서)의 읽는 순서를 둔다.

**근거.** 저장소 ADR-003, 공유 폴더 `notes/2026-12-06-작업이력.md` 3장.

<a id="adr-004"></a>
## ADR-004. 작업 분배는 PostgreSQL 폴링으로, 주기 작업은 클러스터에서 한 Pod만

- 상태: 채택 (2026-10-21). 이전 `executor.work` Redis Stream 방식을 **대체**했다.

**맥락.** 예전에는 Redis Stream(`executor.work`), 소비자 그룹, DLQ로 Worker를 깨웠다. 그런데 할 일의 정본은 이미 PostgreSQL에 있어서, 큐가 상태를 중복 보관하고 따로 보존·DLQ·재조정이 필요했다. HPA로 Pod 수가 바뀌면 소비자 그룹 관리도 번거롭다.

**결정.**
- 각 Pod의 Worker가 1초마다 DB를 폴링한다. 취소 → 인계 → `QUEUED`/`FINALIZING` 순, 빈 슬롯(`EXECUTION_WORKER_MAX_ACTIVE`)만큼만 가져간다. `(created_at, id)` 커서를 돌려 막힌 실행이 뒤를 굶기지 않게 한다. claim은 `FOR UPDATE SKIP LOCKED`와 fencing token이라 폴링이 겹쳐도 안전하다.
- 같은 Pod에서 접수한 실행은 commit 직후 Worker를 바로 깨운다(지연 0). 다른 Pod는 폴링으로 1초 안에 찾는다.
- 주기 작업(lease 회수, 보존 세션 정리, MULTI 감사, 정비 Run, Runtime health, 이벤트 보존)은 키별 lease 행(`event_retention_lease`)을 조건부 UPDATE로 잡은 Pod 하나만 돈다. 모든 작업은 겹쳐도 안전하게 짜고, 이 lease는 부하 절감용이다.
- 상태 전이는 `src/executor_service/domain/transitions.py` 표 하나로 검사한다.

**검토한 대안.** Redis 작업 큐 유지(상태 중복, DLQ), PostgreSQL `LISTEN/NOTIFY`(연결을 계속 쥐어야 하고 놓친 알림은 결국 폴링 필요).

**결과.** Redis가 실행 경로에서 빠졌다. Pod당 초당 인덱스 쿼리 1회와 최대 1초 시작 지연을 치른다(노트북 규모 작업에는 무시할 수준). Pod 수가 늘어도 주기 작업 부하는 늘지 않는다.

**근거.** 저장소 ADR-004, `src/executor_service/infrastructure/cluster_passes.py`, `src/executor_service/infrastructure/execution_worker/work_admission.py`.

<a id="adr-005"></a>
## ADR-005. Executor 자체 분산 추적을 없앤다

- 상태: 채택 (2026-09-04)

**맥락.** span 생성, trace context 전파, OTLP/Phoenix 내보내기가 있었지만 사내망에 수집기가 없고 컬럼만 늘었다.

**결정.** 표준 로그, 실행 진단, 비즈니스 ID, 이벤트 순번만 남긴다. 마이그레이션 `0004`가 `traceparent`/`tracestate` 컬럼을 지웠다. MCP SDK가 `opentelemetry-api`를 끌어오지만 provider·exporter는 설정하지 않는다.

**결과.** 요청 하나를 여러 서비스에 걸쳐 따라가려면 `X-Request-ID`와 `execution_id`로 로그를 맞춘다.

**근거.** 저장소 ADR-005.

<a id="adr-006"></a>
## ADR-006. Runtime 종류를 어댑터로 꽂을 수 있게 한다

- 상태: 채택 (2026-10-22)

**맥락.** 지금은 Jupyter뿐이지만 실행마다 컨테이너, 샌드박스 같은 Runtime이 필요해질 수 있다. Worker·API·DB가 Jupyter를 직접 알면 추가 비용이 크다.

**결정.**
- Runtime 종류에 관한 모든 것은 `src/executor_service/infrastructure/runtime_adapters.py`의 어댑터 하나에 둔다(`ADAPTER_TYPES` 등록). 그 밖의 코드는 `RuntimeType`으로 분기하지 않는다.
- 드라이버는 `src/executor_service/domain/runtime.py`의 `RuntimeDriver` 계약을 구현한다(세션, 정확히 한 번 실행과 순서 있는 출력 추적, 자원 관측, 작업공간 파일).
- 핵심 계약 밖의 능력은 `RuntimeCapabilities`로 선언한다: `stateful_sessions`(없으면 MULTI 거절), `execution_journal`(없으면 인계 대신 실패·재시도), `durable_workspace`(Jupyter는 True, False 경로는 첫 사용처가 생길 때 구현).

**결과.** 새 Runtime은 enum 값 + 드라이버 + 어댑터로 추가한다([01 문서 8.7](01-소스코드-설명서.md#87-runtime-종류-추가-jupyter-외)). 대신 계약이 Jupyter에서 출발해 넓은 편이다(작업공간 파일 메서드 등).

**근거.** 저장소 ADR-006, 공유 폴더 `executor-review/runtime-extensibility-review.md`.

<a id="adr-007"></a>
## ADR-007. API와 Worker를 한 프로세스, 한 컨테이너에 둔다

- 상태: 채택

**맥락.** 배포 플랫폼(내부 폐쇄망 SaaS k8s)은 멀티 컨테이너(사이드카)를 허용하지 않고, CPU 기반 HPA가 자동 적용된다. Worker를 별도 Deployment로 두면 HPA 정책과 배포 단위가 둘이 되고, API Pod만 늘고 Worker는 그대로인 상황이 생긴다.

**결정.** Uvicorn 프로세스 하나의 이벤트 루프에 HTTP 처리, Worker, Outbox, 주기 작업을 함께 띄운다. 조립은 `src/executor_service/container.py`, 수명은 FastAPI lifespan(`container.start()`/`stop()`). `RUNTIME_ENABLED=false`면 Worker 없이 API만 뜬다(특수 용도).

**검토한 대안.** API Deployment와 Worker Deployment 분리(플랫폼 HPA·배포 정책과 안 맞음), 한 컨테이너 안 다중 프로세스(gunicorn 워커 여럿: Worker가 프로세스마다 생겨 슬롯·주기 작업 관리가 복잡).

**결과.**
- Pod 수 하나로 API와 실행 처리량이 함께 늘어난다. 구성 요소가 하나라 운영이 단순하다.
- 대신 DB 풀, CPU(이벤트 루프 1개), 스레드 풀을 API와 Worker가 나눠 쓴다. 한쪽이 바쁘면 다른 쪽도 느려진다([03 문서 2장](03-운영자-가이드.md#2-부하를-받는-지점)).
- 이벤트 루프를 막는 코드(동기 파일 I/O)는 반드시 스레드로 보낸다. 원격 I/O 동안 DB 연결을 쥐지 않는다.

**근거.** 프로젝트 전제(폐쇄망, 단일 컨테이너, CPU HPA), 공유 폴더 `executor-review/load-test-review-2026-11-22.md`.

<a id="adr-008"></a>
## ADR-008. 실행 소유권은 DB lease와 fencing token으로 지킨다

- 상태: 채택

**맥락.** Pod는 HPA, 롤링 업데이트, OOM으로 언제든 사라진다. 사라진 줄 알았던 Worker가 늦게 깨어나 결과를 쓰면 새 소유자의 결과와 섞인다.

**결정.**
- claim 때 `fencing_token`을 1 올리고 `lease_owner`, `lease_expires_at`(60초)을 기록한다. 15초마다 갱신한다.
- 실행에 관한 모든 DB 쓰기는 `require_active_lease()`로 소유자와 fencing token이 맞을 때만 반영된다.
- 결과 디렉터리 경로에 fencing token을 넣어 늦은 파일 쓰기도 다른 디렉터리로 가게 한다. 확정은 `.partial` → rename이고 확정 디렉터리는 불변이다.
- 취소는 별도 lease로 소유권을 가져가고 fencing token을 올려 실행 중 Worker를 밀어낸다.
- heartbeat가 lease 상실을 확인하면 그 작업을 즉시 멈추고, 인계·실패 기록·커널 정리는 하지 않는다(새 소유자의 것).

**검토한 대안.** 분산 락 서비스(Redis Redlock 등: 추가 의존, fencing 없이는 늦은 쓰기를 막지 못함), Pod 이름 기반 소유(재사용·재시작에 취약).

**결과.** 크래시 후 회수까지 최대 약 75초(lease 60초 + 회수 주기 15초) 진행이 멈춘 것처럼 보인다. 대신 중복 실행과 결과 혼입이 없다. 새 쓰기 경로는 반드시 fencing 검사를 거쳐야 한다(01 문서 7장 불변식 3).

**근거.** `src/executor_service/infrastructure/execution_leases.py`, `src/executor_service/infrastructure/execution_worker/lease_heartbeat.py`, `src/executor_service/infrastructure/execution_worker/lease_recovery.py`, `docs/execution-recovery.md`, `docs/production-readiness.md` PR-001.

<a id="adr-009"></a>
## ADR-009. 실행 출력은 Jupyter 쪽 저널에 남기고, Worker 교체는 저널 재생(인계)으로 한다

- 상태: 채택

**맥락.** 예전에는 Executor Pod가 커널 WebSocket을 직접 열어 출력을 받았다. 그 Pod가 사라지면 출력과 완료 응답을 받을 주체가 없어 "실패 처리 후 커널 삭제"밖에 할 수 없었다. HPA 스케일 인과 롤링 업데이트마다 긴 실행이 죽는 구조였다.

**결정.**
- 코드 실행과 출력 보관의 주체를 Jupyter 서버(확장)로 옮긴다. Executor는 `POST /executor/kernels/{id}/executions`로 요청 ID와 코드를 보내고, 확장이 요청별 저널(JSONL: 헤더, 순번 붙은 메시지, 종료 줄)을 남긴다. 같은 요청 ID는 한 번만 실행된다.
- Executor는 저널을 따라 읽기만 한다. 어느 Pod가 읽어도 결과가 같다.
- 정상 종료 시 못 끝난 Step은 `execution_handovers`에 남기고 lease를 놓는다. 다른 Pod가 새 실행보다 먼저 가져가 저널을 처음부터 재생한다. 비정상 종료는 lease 만료 후 저널이 있으면 인계, 없으면 실패.
- Jupyter 서버 재시작으로 저널이 사라지면 그 Step은 `LOST`로 실패한다(커널도 함께 사라졌으므로).

**검토한 대안.** 실패 후 재실행(부작용 있는 코드가 두 번 돔), Executor 쪽 영구 출력 버퍼(Pod가 사라지면 같이 사라짐).

**결과.** 스케일 인·롤링 업데이트에도 사용자 코드가 끊기지 않는다. 대신 Executor와 Jupyter 확장이 하나의 프로토콜로 묶여 함께 배포해야 한다. PR 49(머지됨)로 세 가지가 더해졌다. 커널은 예약(`POST /executor/kernel-reservations`) 후 시작하므로 확실히 안 뜬 경우만 재대기한다. 첫 Step의 커널 프로세스(`executions.runtime_instance_id`)에서만 다음 Step을 이어 실행하고, 커널이 바뀌었으면 `409 kernel_instance_changed` → `RUNTIME_SESSION_LOST`로 실패한다. 저널 종료는 fsync한 별도 파일 `<id>.end`로 남기며 기록에 실패하면 `LOST`다. 그래서 확장을 모든 Target에 먼저 배포해야 한다.

**근거.** 공유 폴더 `executor-review/reconnect-design.md`, `executor-review/reconnect-side-effects.md`, Jupyter 확장의 실행 저널, `src/executor_service/infrastructure/execution_worker/handover.py`.

<a id="adr-010"></a>
## ADR-010. 이벤트는 transactional outbox로, 테넌트별 Redis Stream에 발행한다

- 상태: 채택

**맥락.** Agent는 진행 이벤트로 다음 판단을 한다. 상태는 바뀌었는데 이벤트가 사라지거나, 이벤트는 갔는데 상태가 롤백되면 안 된다. Redis 장애가 실행을 멈춰서도 안 된다. 테넌트가 여럿이다.

**결정.**
- 상태 변경 트랜잭션 안에서 `execution_events`(조회용 이력)와 `outbox_events`(발행 대기)를 함께 쓴다(`src/executor_service/infrastructure/execution_worker/event_writer/persistence.py`).
- 발행기(`src/executor_service/infrastructure/outbox.py`)가 0.5초마다 `SKIP LOCKED`로 가져가 `executor.events.{tenant}`에 XADD한다. 실행 하나 안에서 순서를 지키고(앞선 PENDING이 있으면 보류), 실패는 2·4·8…60초로 재시도한다.
- 전달 보장은 at-least-once. 소비자는 `event_id` 또는 `(execution_id, event_sequence)`로 중복을 거른다.
- Redis 보존 7일, DB 이벤트 90일, 발행된 Outbox 7일.

**검토한 대안.** 상태 변경 후 바로 XADD(이중 쓰기 불일치), 단일 공용 Stream(테넌트 격리와 소비자 권한 분리가 안 됨).

**결과.** Redis가 죽어도 실행은 계속되고 이벤트는 복구 후 순서대로 나간다. 대신 이벤트가 최대 0.5초 이상 늦을 수 있고, 발행 중에는 Redis 응답을 기다리는 동안 DB 연결을 쥔다.

**근거.** `docs/event-delivery.md`, `docs/production-readiness.md` PR-006B·C, 공유 폴더 `dtest-agent-review/tenant-event-routing-review.md`.

<a id="adr-011"></a>
## ADR-011. 멱등 키는 요청 본문에 두고 요청 지문으로 충돌을 가린다

- 상태: 채택 (2026-10-22)

**맥락.** 호출자는 네트워크 오류나 Pod 교체 때 같은 명령을 다시 보낸다. REST와 MCP가 같은 명령을 받는데 MCP에는 헤더가 없다.

**결정.** 모든 변경 명령의 본문에 `idempotency_key`를 받는다(키는 호출자가 만든다). 범위는 제출이 `(tenant_id, key)`, Operation·재시도가 `(execution_id, key)`, 관리 명령이 `(scope, key)`(`command_receipts`). 같은 키에 내용이 다르면 요청 지문(sha256)으로 가려 `409 IDEMPOTENCY_CONFLICT`. 동시 경합은 UNIQUE 위반을 잡아 먼저 커밋된 결과를 돌려준다.

**검토한 대안.** `Idempotency-Key` 헤더(공개 API·게이트웨이가 없는 폐쇄망에서는 이점이 없고 MCP에 헤더가 없음). 외부 클라이언트나 멱등 게이트웨이가 생기면 헤더를 대체 형식으로 받는다.

**결과.** REST와 MCP의 검증·충돌 처리가 같다. 키를 재사용해 다른 요청을 보내는 호출자 버그는 409로 드러난다.

**근거.** 저장소 `docs/deferred-decisions.md` DD-004, 마이그레이션 `0014`.

<a id="adr-012"></a>
## ADR-012. Runtime 배정은 DB 전역 용량 계산으로, 메모리 여유 우선, 용량 없으면 claim하지 않는다

- 상태: 채택 (2026-11-19 검토 후 단계적으로 반영, 2026-12-06 사전 확인 추가)

**맥락.** Jupyter 서버 하나에 여러 사용자의 커널이 함께 돈다. 메모리가 넘치면 컨테이너 OOM으로 서버의 모든 커널이 죽는다. Pod가 여러 개라 Pod 로컬 계산으로는 초과 배정을 막을 수 없다. 죽은 Target이 실행을 계속 빨아들이거나, 용량이 찼을 때 Pod마다 매초 헛 claim을 해서 CPU가 오르고 HPA가 Pod를 늘리는 문제가 있었다.

**결정.**
- 용량은 DB 기준 전역으로 계산한다: 사용 슬롯 = max(DB 예약, 관측 세션 수), 배정 가능 메모리 = 용량 × 0.9 − 관측 사용량 − 관측 이후 시작한 커널 수 × 프로필 예약값.
- 후보 중 **배정 가능 메모리가 가장 큰 Target**을 고르고, CPU가 바쁜 곳은 뒤로, 관측이 오래된 곳은 맨 뒤로 둔다(관측이 끊긴 Target도 후보에서 빼지는 않는다).
- 고른 Target 행만 `FOR UPDATE`로 잠그고 다시 계산해 Pod 간 초과 배정을 막는다.
- 수락 단계에서 (풀, 타입, 프로필)마다 잠금 없이 용량을 먼저 보고, 없으면 claim 트랜잭션을 만들지 않는다.
- 코드를 보내기 전 Target 연결이 실패하면 실행을 `QUEUED`로 되돌리고 Target을 즉시 OFFLINE으로 표시한다(실행당 최대 2회).
- MULTI 대기와 보존 세션 재시도는 원래 Target·커널에 고정한다.

**검토한 대안.** 예약률 최소 선택(메모리 큰 작업이 몰림), 커널별 메모리 상한(`RLIMIT_DATA` 런처: 공유 폴더 `executor-review/memory-isolation.md`에서 검토했으나 미적용), 사용자별 동시 실행 쿼터(미적용).

**결과.** 용량이 찼을 때 Executor CPU가 오르지 않아 HPA가 엉뚱하게 반응하지 않는다. Executor Pod를 늘려도 Runtime 용량 부족은 풀리지 않는다는 점을 운영자가 알아야 한다. 이미 돌고 있는 커널이 커지는 것은 막지 못한다.

**근거.** 공유 폴더 `executor-review/runtime-dispatch-review-2026-11-19.md`, `executor-review/runtime-dispatch-memory-design-2026-11-19.md`, `executor-review/memory-isolation.md`, `notes/2026-12-06-작업이력.md`.

<a id="adr-013"></a>
## ADR-013. 사용자 격리는 커널을 사용자별 OS UID로 실행해 지킨다

- 상태: 채택 (2026-12-03 보안 점검 지적 대응)

**맥락.** 보안 점검에서 "공유 PV라 다른 사람 파일에 접근할 수 있다"는 매우 심각 지적을 받았다. 모든 커널이 Jupyter 서버와 같은 UID 1000으로 돌아 다른 테넌트·사용자의 작업공간, 서버 토큰(`/proc/<pid>/environ`), 다른 커널의 접속 키를 읽을 수 있었다.

**결정.**
- Executor가 (테넌트, 사용자)마다 UID를 하나 배정한다(`runtime_user_ids`, `100000 + id`). 행은 추가만 하므로 UID가 재사용되지 않는다.
- Jupyter 서버는 root로 돌고, 작업공간 준비 요청에서 `tenants/{t}/users/{u}`를 그 UID 소유 `0700`으로 만든다(상위는 `0711`). 커널은 폴더 소유자 UID로 실행된다(100000 미만이면 거부). 커널의 HOME·TMPDIR은 컨테이너 로컬 UID 전용 폴더.
- 서버는 기동 시 볼륨이 UID 격리를 실제로 지키는지 검사하고 실패하면 시작하지 않는다. 파일 접근은 `O_NOFOLLOW`로 심볼릭 링크를 따라가지 않는다. Executor API도 사용자 코드가 만든 경로를 그대로 믿지 않고 소유자 경로 안인지 검사한다.

**검토한 대안.** 테넌트 전용 Jupyter 서버·PVC(근본 격리지만 서버 수와 운영 부담이 테넌트 수만큼 늘어남. 테넌트 간 격리가 더 필요해지면 다시 검토), 비-root 서버 유지(권한 전환 불가).

**결과.** 사용자 코드는 자기 폴더만 읽고 쓴다. 대신 Jupyter 컨테이너에 root와 capability(`CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`, `KILL`)가 필요하고, PVC는 UID를 그대로 저장해야 한다(NFS `root_squash`·`all_squash` 불가). `runtime_user_ids`는 지우면 안 된다.

**근거.** 공유 폴더 `executor-review/shared-pv-file-isolation-review-2026-12-03.md`, 마이그레이션 `0018`.

<a id="adr-014"></a>
## ADR-014. readiness는 DB 스키마와 Worker 수락만, liveness는 Worker 루프 생존을 본다

- 상태: 채택 (2026-11-02 검토, 2026-12-06 liveness 보강)

**맥락.** 프로브가 너무 많은 것을 보면 일시적 부하나 외부 장애에 모든 Pod가 Service에서 빠지거나 재시작된다. 반대로 너무 적게 보면 "HTTP는 200인데 일을 안 하는" Pod가 남는다(Worker 루프만 죽은 경우).

**결정.**
- `/readyz`: ① 풀 밖 별도 연결로 2초 안에 `alembic_version` ≥ 기대 리비전 ② Worker가 claim을 받는 중. DB 풀 포화(부하)와 Redis 장애(이벤트 지연)는 넣지 않는다. 리비전은 "이상"으로 비교해 롤링 업데이트 중 구 Pod가 ready를 유지한다.
- `/healthz`: Worker의 필수 백그라운드 루프가 하나라도 끝났으면 503. liveness가 Pod를 재시작하고, 실행은 인계된다. drain 중이거나 멈춘 Worker는 정상으로 본다.
- `/workerz`: 운영자용 상세(admin 키).

**결과.** 공용 DB나 Redis가 잠깐 흔들려도 Pod가 줄줄이 빠지지 않는다. 대신 Redis 장애는 프로브가 아니라 `/workerz`의 `redis_reachable`과 Outbox 적체로 본다.

**근거.** 공유 폴더 `executor-review/worker-liveness-review-2026-11-02.md`, `src/executor_service/container.py` `readiness`, `src/executor_service/interfaces/http/app.py`.

<a id="adr-015"></a>
## ADR-015. 스키마는 확장 후 축소, 마이그레이션은 기동 시 한 Pod가

- 상태: 채택

**맥락.** 배포는 RollingUpdate라 구·신 Pod가 같은 스키마를 함께 쓴다. 별도 마이그레이션 Job을 둘 수 있는지는 플랫폼에 달려 있다.

**결정.**
- `DB_AUTO_MIGRATE=true`면 기동 시 Alembic upgrade를 한다. PostgreSQL advisory lock으로 한 Pod만 실행하고 나머지는 기다린다.
- 테이블, nullable 컬럼, 인덱스 추가는 언제든. 컬럼 삭제·이름 변경, NOT NULL 추가, 구 코드가 어길 제약은 코드가 그것을 안 쓰게 된 **다음 릴리스**에(expand, then contract). 피할 수 없으면 drain 후 `Recreate`.
- 상태값은 PostgreSQL enum이 아니라 문자열 + CHECK. Runtime Target에는 FK를 걸지 않는다(삭제 후에도 이력 유지).
- 리비전 번호는 4자리 연번, 앱은 `EXPECTED_SCHEMA_REVISION` 이상이면 ready.

**결과.** 배포 파이프라인이 단순하고 무중단이다. 대신 컬럼 정리에 릴리스가 두 번 필요하다.

**근거.** `src/executor_service/infrastructure/db/migrations.py`, `docs/startup-migrations.md`.

<a id="adr-016"></a>
## ADR-016. 설정은 이미지에 넣고 비밀은 해시·암호문으로 둔다

- 상태: 채택

**맥락.** 플랫폼에 ConfigMap과 Secret이 없다.

**결정.** `config.yml`(공통)과 `config.{APP_ENV}.yml`을 이미지에 넣고 `APP_ENV`로 고른다. 환경변수가 파일보다 우선한다. 호출자 API 키는 SHA-256만 둔다(교체 중 신·구 공존). Redis 비밀번호는 사내 AES 암호문, Runtime Target 토큰은 DB에 Fernet(`RUNTIME_CREDENTIAL_KEY`)으로 암호화해 둔다. 모든 키와 기본값은 `config.example.yml`에 설명하고 `src/executor_service/settings.py`와 맞춘다.

**결과.** 설정 변경도 이미지 재빌드·재배포다. `RUNTIME_CREDENTIAL_KEY`를 바꾸면 Target을 전부 다시 등록해야 한다.

**근거.** `src/executor_service/settings.py`, `config.prd.yml` 주석, `docs/api-keys.md`.

<a id="adr-017"></a>
## ADR-017. 실행 데이터 삭제는 자동 보존이 아니라 운영자 purge로 한다

- 상태: 채택(기능). 보존 기간 정책은 유보.

**맥락.** 이벤트·Outbox·Redis는 자동 정리되지만 실행 테이블, 공유 PV 결과, Jupyter 작업공간은 쌓이기만 했다. 무엇을 언제 지울지(규정, 사용자 요구)는 정해지지 않았다. 저장소 `docs/deferred-decisions.md` DD-008은 2026-09-06에 삭제 기능 자체를 유보했으나, 2026-12-06 PR 48로 운영자 purge를 먼저 구현했고, DD-008 상태도 "일부 결정"으로 바뀌었다.

**결정.**
- `POST /api/v1/maintenance/execution-purges`(admin)로 운영자가 조건(테넌트, 사용자, 프로젝트, 세션, 실행, 완료 시각, 상태)을 주고 범위(`RECORDS`, `ARTIFACTS`, `ALL`)를 고른다. 대상을 좁히는 조건 하나는 필수.
- 끝난 실행만, 커널이 남았거나 이벤트가 미발행인 실행은 건너뛴다. `dry_run`과 `limit`, `remaining`으로 나눠 실행한다.
- 실행 하나당 트랜잭션 하나, 파일을 먼저 지우고 실패하면 그 실행은 건드리지 않는다. `RECORDS`는 실행 행과 Artifact를 남겨 Artifact를 계속 조회·다운로드할 수 있게 한다(`records_purged_at`).

**검토한 대안.** 주기 자동 삭제(정책 없이 넣으면 되돌릴 수 없음), DB CASCADE에 맡긴 일괄 삭제(파일과 행이 어긋남, 긴 트랜잭션).

**결과.** 정책이 정해지면 주기 작업으로 감싸기만 하면 된다(ADR-004 방식). 지금은 운영자가 직접 돌려야 한다. `ARTIFACTS`·`ALL`은 새 Jupyter 확장이 필요하다.

**근거.** `src/executor_service/infrastructure/execution_purge.py`, `notes/2026-12-06-작업이력.md` 2장, `docs/deferred-decisions.md` DD-008.

<a id="adr-018"></a>
## ADR-018. 오류 응답은 한 형식, 호출자는 `code`로만 분기한다

- 상태: 채택 (2026-11-01, gaia-api-service·batch와 합의)

**결정.** 모든 오류는 `{"error": {"code", "message", "details"}}`. `code`는 대문자 snake_case, `details`는 항상 있고 요청 값 문제면 값마다 `location`, `message`, `type`(필요 시 `context`). 없는 경로·메서드도 같은 형식(`NOT_FOUND`, `METHOD_NOT_ALLOWED`). DB 연결 문제는 재시도 가능한 `503 DATABASE_UNAVAILABLE`. MCP 도구 오류도 같은 코드를 쓴다.

**결과.** 호출자 분기가 단순하다. 새 오류는 `src/executor_service/domain/errors.py`에 코드와 HTTP 상태를 함께 정의한다.

**근거.** 공유 폴더 `executor-review/error-format-unification-2026-11-01.md`, `dev_docs/errors.md`.

<a id="adr-019"></a>
## ADR-019. Redis 최소 버전을 6.2로 올리고 `XTRIM MINID`로 보존한다

- 상태: 채택

**맥락.** Redis 6.0 호환을 위해 Lua 스크립트, ID 파싱, 기동 시 호환성 검사로 오래된 Stream 항목을 지우고 있었고, Redis 계정에 `EVAL`·`INFO`·`COMMAND` 권한이 필요했다. 운영 Redis는 Sentinel 8.x다.

**결정.** 최소 버전을 6.2로 하고 보존은 `XTRIM <stream> MINID <기준>`(정확 모드) 한 줄로 한다. Redis 8.x 신기능(`XADD IDMP`, `XREADGROUP CLAIM` 등)은 쓰지 않는다. 연결은 standalone과 Sentinel(`REDIS_MODE`)을 지원한다.

**결과.** 우회 코드와 추가 권한이 사라졌다. redis-py 5.x는 공식 지원표 밖(8.x)이지만 실측 통과했으므로 정기 갱신 때 올린다.

**근거.** 공유 폴더 `executor-review/redis-8-upgrade-review-2026-11-15.md`, `executor-handoff/agent-redis-8-sentinel-변경안내.md`, `src/executor_service/infrastructure/event_retention.py`.

<a id="adr-020"></a>
## ADR-020. MCP 서버는 유지하되 운영망에서는 끈다

- 상태: 채택 (2026-12-06 재확인)

**맥락.** MCP는 Agent가 도구로 Executor를 직접 부르는 경로였지만, 현재 운영 호출자는 REST를 쓰고 내부망 규정상 운영에서 열 필요가 없다. 코드 리뷰 대비 검토에서 MCP 서버(731줄 함수)를 지울지 논의했다.

**결정.** MCP 서버는 유지하고(개발·검증용) 도구 그룹별 등록 함수로 나눈다. 도구는 REST와 같은 유스케이스·계약을 쓰고 로직을 갖지 않는다. stg·prd는 `MCP_ENABLED: false`. 인증 미들웨어가 `/mcp`에도 똑같이 적용된다.

**결과.** 기능 추가 시 MCP 도구도 맞춰야 하는 부담이 있다(01 문서 8.2). 쓰지 않기로 확정되면 `src/executor_service/interfaces/mcp/`만 지우면 되도록 경계를 유지한다.

**근거.** `notes/2026-12-06-작업이력.md` 4장, `src/executor_service/interfaces/mcp/server.py`.

---

## 유보된 결정

정하지 않고 미뤄 둔 것은 저장소 `docs/deferred-decisions.md`에 있다. 요약:

| 번호 | 주제 | 상태 |
|---|---|---|
| DD-001 | 분석 도구 반환값 저장 | 유보 |
| DD-002 | 재사용 Asset 승격과 공유 범위 | 유보 |
| DD-003 | 추가 감사 속성 | 유보(현재 결정은 감사 컬럼을 호출 클라이언트 기준으로 유지) |
| DD-004 | REST 멱등 키 전달 방식 | 결정(ADR-011) |
| DD-005 | MULTI 커널 상태 복구·재현 | 유보 |
| DD-006 | Step이 만든 Artifact 선언·발견 | 유보 |
| DD-007 | 노트북 재구성 | 유보 |
| DD-008 | 실행 삭제와 Artifact 독립 보존 | 일부 결정(ADR-017) |
| DD-009 | 실행 시간 지표와 타임아웃 계약 | 유보 |
| DD-010 | 실행 단위 Python 패키지 설치 | 유보 |
