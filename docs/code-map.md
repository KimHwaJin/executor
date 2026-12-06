# 코드 지도와 용어집

코드를 처음 읽거나 리뷰할 때 어디서부터 보면 되는지 정리한 문서다. 경로는 모두
`src/executor_service/` 기준이다.

## 계층

| 계층 | 폴더 | 하는 일 | 의존해도 되는 것 |
|---|---|---|---|
| 도메인 | `domain/` | 상태, 전이 규칙, 오류, Runtime 드라이버 계약. 프레임워크를 모른다 | 없음 |
| 애플리케이션 | `application/` | 요청을 받아 검증하고 저장하는 유스케이스와 조회 포트 | `domain` |
| 인프라 | `infrastructure/` | PostgreSQL, Redis, Jupyter, 파일 저장소 구현과 Execution Worker | `domain`, `application` |
| 인터페이스 | `interfaces/` | REST(FastAPI)와 MCP 어댑터, 요청과 응답 계약 | `application`, `domain` |
| 조립 | `container.py`, `main.py`, `settings.py` | 객체를 만들어 연결하고 프로세스 수명 관리 | 전부 |

실행 비즈니스 로직의 대부분은 `infrastructure/execution_worker/`에 있다. Worker는 DB 행을 직접
잠그고 갱신해야 해서 저장소 포트 뒤로 숨기지 않았다.

## 실행 한 건의 흐름

1. **제출.** `interfaces/http/executions/commands.py` 또는 `interfaces/mcp/server.py`가 요청을
   `application/commands.py`의 명령으로 바꾼다. `application/services/submission.py`가 검증하고
   소스 스냅샷을 공유 저장소에 쓴 뒤 Execution, Step, Operation 행을 한 트랜잭션에 저장한다.
   제출은 이벤트를 만들지 않는다. 첫 이벤트는 Worker가 시작할 때의 `execution.started`다.
2. **깨우기.** 커밋이 끝나면 `container.py`가 같은 프로세스의 Worker를 바로 깨운다. 다른 Pod는
   1초(`RECONCILE_INTERVAL_SECONDS`)마다 스스로 DB를 다시 본다. Redis는 Worker를 깨우는 데 쓰지 않는다.
3. **수락.** `execution_worker/work_admission.py`가 처리할 QUEUED 행, 넘겨받을 handover, 취소
   요청을 고르고 `dispatcher.py`의 빈 슬롯에 넣는다.
4. **선점.** `execution_worker/runner.py`가 `claiming.py`로 행을 잠그고 Runtime Target을 고른 뒤
   lease를 만든다. 실행 모드에 따라 `single_runner.py` 또는 `multi_runner.py`로 넘긴다.
5. **실행.** 러너는 `lease_heartbeat.py`로 lease를 갱신하면서 Step을 하나씩 돈다. Step 하나의
   시작, 실행, 성공, 실패는 `step_flow.py`가 묶고, 실제 DB 갱신과 결과 저장은 `step_executor.py`가
   한다. 커널 호출은 `infrastructure/jupyter/`의 드라이버가 한다.
6. **마무리.** `run_finalizer.py`가 필수 결과와 Artifact를 확인하고 Execution을 최종 상태로
   바꾼다. 상태 변경과 이벤트는 `execution_worker/event_writer/`가 같은 트랜잭션에 기록한다.
7. **이벤트 발행.** `infrastructure/outbox.py`가 Outbox 행을 Redis Stream으로 보낸다. Agent는
   이 이벤트를 받고 REST로 결과를 읽는다.

## 백그라운드 작업

`execution_worker/worker.py`의 `start()`가 아래 작업을 띄운다. 클러스터 전체에서 한 Pod만
돌리는 작업은 `cluster_passes.py`가 정한다.

| 작업 | 파일 | 하는 일 |
|---|---|---|
| 작업 수락 | `work_admission.py` | QUEUED, handover, 취소를 슬롯에 배정 |
| 만료 lease 회수 | `lease_recovery.py` | 주인이 사라진 실행을 재시도나 실패로 정리 |
| MULTI 감사 | `multi_lifecycle.py` | 대기 기한, 실행 기한, 사라진 커널 처리 |
| 실패 세션 정리 | `retained_session_cleanup.py` | 보존 기간이 지난 실패 커널 삭제 |
| Maintenance Run | `infrastructure/maintenance_runs/` | 운영자가 요청한 Target 정리 진행 |
| Target 상태 감시 | `runtime_registry/monitor.py` | Jupyter 서버 상태와 자원 조회 |
| Outbox 발행 | `outbox.py` | 이벤트를 Redis로 전달 |
| 이벤트 보존 | `event_retention.py` | Redis Stream과 이벤트 이력 크기 제한 |

## 영역별 시작점

| 알고 싶은 것 | 먼저 볼 파일 |
|---|---|
| 상태와 허용 전이 | `domain/enums.py`, `domain/transitions.py` |
| 드라이버가 지켜야 할 계약 | `domain/runtime.py` |
| REST 경로 전체 | `interfaces/http/app.py`, `interfaces/http/executions/__init__.py` |
| 요청과 응답 모양 | `interfaces/contracts/` |
| 조회 API의 SQL | `infrastructure/execution_queries/` |
| DB 테이블 | `infrastructure/db/models/` |
| 실행 결과 파일 구조 | `infrastructure/result_storage/` |
| Artifact 탐색과 저장 | `infrastructure/artifacts/` |
| Target 등록, 삭제, 선택 | `infrastructure/runtime_registry/`, `runtime_target_selector.py` |
| 취소 | `execution_worker/cancellation.py` |
| 데이터 purge | `infrastructure/execution_purge.py` |
| 설정값 | `settings.py`, `config.example.yml` |

## 용어집

| 용어 | 뜻 | 코드 |
|---|---|---|
| Execution | 사용자가 제출한 실행 한 건. SINGLE 또는 MULTI | `ExecutionORM` |
| SINGLE | 모든 Step을 한 번에 받아 끝까지 돌리고 커널을 지우는 실행 | `OperationMode.SINGLE` |
| MULTI | 커널을 유지한 채 Operation을 계속 이어 붙이는 실행 | `OperationMode.MULTI` |
| Operation | MULTI에서 한 번에 추가한 Step 묶음. SINGLE은 Operation 하나 | `ExecutionOperationORM` |
| Step | 셀 하나에 해당하는 실행 단위 | `ExecutionStepORM` |
| Attempt | Execution을 처음부터 또는 실패 지점부터 다시 돌린 회차 | `ExecutionAttemptORM` |
| Step Attempt | Attempt 안에서 Step 하나를 실행한 기록 | `ExecutionStepAttemptORM` |
| Runtime Target | 실행을 맡는 Jupyter 서버 한 대 | `RuntimeTargetORM` |
| Runtime Pool | Target 묶음. `INTERACTIVE`와 `BATCH` | `RuntimePool` |
| 커널, runtime session | Target 위에서 코드를 실행하는 Jupyter 커널. DB에는 `runtime_session_id`로 저장 | `runtime_session_id` |
| session_id | 사용자의 분석 세션 ID. 커널과 관계없다 | `ExecutionORM.session_id` |
| lease | Worker 하나가 실행 한 건을 맡고 있다는 DB 기록. 15초마다 갱신하고 60초 지나면 만료 | `ExecutionLease` |
| fencing token | lease를 새로 잡을 때마다 올라가는 번호. 갱신과 저장 시 이 번호가 맞아야 반영된다 | `fencing_token` |
| handover | Worker가 종료할 때 실행 중인 Step을 커널은 그대로 둔 채 다른 Worker에 넘기는 것 | `ExecutionHandoverORM` |
| Outbox | 상태 변경과 같은 트랜잭션에 저장했다가 나중에 Redis로 보내는 이벤트 | `OutboxEventORM` |
| Artifact | 실행이 만든 파일 중 결과로 등록한 것 | `ExecutionArtifactORM` |
| Maintenance | Executor 전체의 신규 작업 수락을 멈추는 점검 모드 | `infrastructure/maintenance.py` |
| Maintenance Run | Target 정리를 운영자 요청으로 끝까지 진행하는 작업 기록 | `infrastructure/maintenance_runs/` |
| drain | Target 하나에 새 작업만 배정하지 않는 상태. 진행 중인 작업은 계속된다 | `RuntimeTargetStatus.DRAINING` |
| purge | 끝난 Execution의 기록이나 파일을 운영자가 지우는 것 | `execution_purge.py` |
| diagnostics | 실패 원인을 남기는 별도 기록. 상태와 분리돼 있다 | `ExecutionDiagnosticORM` |

드라이버 메서드의 `session_id` 인자는 커널 ID를 뜻한다. 사용자의 분석 세션과 다르니 읽을 때
주의한다. 이름을 `runtime_session_id`로 맞추는 작업은 정리 계획에 있다.
