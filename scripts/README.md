# scripts

운영과 검증에 쓰는 독립 실행 스크립트 모음이다. 애플리케이션 코드(`src/`)는 이 폴더를 import하지
않는다. 단위 테스트가 일부 공용 assertion 모듈만 가져다 쓴다.

대부분 실제 PostgreSQL, Redis, Jupyter가 필요하다. 로컬 토폴로지는 먼저
`local_test_preflight.py`로 점검하고, 각 시나리오의 배경은
[Executor Resilience Testing](../docs/executor-resilience-testing.md)에 있다.

## 운영 도구

| 스크립트 | 용도 |
|---|---|
| `generate_api_keys.py` | 새 API Key와 `AUTH_CLIENTS`에 넣을 SHA-256 해시 출력 |
| `backend_compatibility_check.py` | 배포 대상 PostgreSQL/Redis 호환성 점검 (`backend_compatibility_flow.py` 사용) |
| `fsync_probe.py` | Executor Pod 안에서 공유 결과 저장소의 fsync 시간 측정 |
| `process_cpu_probe.py` | `ps`가 없는 Pod(Executor, Jupyter) 안에서 프로세스별 CPU 사용률과 CPU limit throttling 측정 |
| `uid_isolation_probe.py` | 볼륨이 사용자 UID별로 파일을 격리하는지 확인 |
| `isolation_test_1_victim.py`, `isolation_test_2_attacker.py` | 사용자 간 파일 격리 수동 점검. 1번 실행 후 다른 사용자로 2번 실행 |
| `quality_gate.py` | ruff, ty, pytest 품질 게이트 실행 ([Quality Gates](../docs/quality-gates.md)) |
| `generate_execution_redoc.py` | `dev_docs/execution-api-redoc.html` 재생성 |
| `agent_event_consumer_example.py` | Agent 쪽 Redis 이벤트 소비자 참고 구현 |
| `deliverables/` | `docs/deliverables`의 Word, PDF, 엑셀 산출물 생성 (`build.py`가 진입점) |

## 로컬 검증 묶음

| 스크립트 | 용도 |
|---|---|
| `local_test_preflight.py` | 부하, soak 실행 전에 로컬 구성 전체 점검 |
| `local_validation_suite.py` | 로컬 검증 단계를 차례로 실행하고 출력 보관 |

## Jupyter 스모크와 E2E

| 스크립트 | 확인하는 것 |
|---|---|
| `single_jupyter_smoke.py` | Jupyter 서버 하나 등록 후 SINGLE 실행 끝까지 |
| `jupyter_execution_smoke.py` | MCP로 SINGLE 제출 후 결과 대기 |
| `jupyter_multi_smoke.py` | 유지 커널 하나에서 MULTI append |
| `jupyter_multi_lifecycle_smoke.py` | 대기 기한이 지난 MULTI 커널이 정확히 한 번 회수되는지 |
| `jupyter_multi_operation_soak.py` | 유지 커널에서 긴 MULTI Operation 반복 후 정상 마무리 |
| `jupyter_long_running_soak.py` | 긴 Step의 수명주기 |
| `jupyter_cancel_smoke.py` | 취소가 실행 중 커널을 중단시키는지 |
| `jupyter_timeout_abort_smoke.py` | 시간 초과 코드가 중단되고 커널이 idle로 돌아오는지 |
| `jupyter_failure_smoke.py` | Jupyter 오류가 FAILED와 오류 노트북으로 남는지 |
| `jupyter_retry_smoke.py` | FAILED 실행이 실패한 셀부터 재개되는지 |
| `jupyter_retry_offline_recovery_smoke.py` | OFFLINE 서버의 유지 커널 재시도가 복구 후 재개되는지 |
| `jupyter_worker_recovery_smoke.py` | Worker 정상 종료 후 FROM_START 재시도 |
| `jupyter_drain_smoke.py` | Target drain이 진행 중 작업은 지키고 신규 배정은 막는지 |
| `jupyter_fleet_smoke.py` | Jupyter 서버 두 대에 동시 실행이 분산되는지 |
| `jupyter_server_outage_smoke.py` | Jupyter 서버 하나를 멈췄다 살릴 때 fleet failover |
| `jupyter_shared_storage_failover_smoke.py` | 같은 저장소를 쓰는 Target 간 노트북 읽기 failover |
| `jupyter_batch_pool_smoke.py` | INTERACTIVE/BATCH 풀 용량 격리 |
| `jupyter_gateway_smoke.py` | Jupyter REST와 journal API |
| `jupyter_artifact_smoke.py` | 자동 및 Manifest Artifact 등록 |
| `jupyter_output_completeness_smoke.py` | 출력 누락 감지 |
| `live_notebook_artifact_e2e.py` | 실행이 끝난 뒤(성공·실패·취소) 남는 노트북과 원자적 다운로드 (`redis_compatibility_lifecycle_smoke.py`가 띄운 일회용 환경에서 실행) |
| `single_execution_observability_smoke.py` | SINGLE 상태, 영속화, 이벤트, Artifact, 세션 정리 |
| `single_failure_retry_cancel_e2e.py` | SINGLE 실패, 재시도, 취소의 모든 영속 경계 |
| `multi_execution_lifecycle_e2e.py` | MULTI 보정, 마무리, 취소의 영속 경계 |
| `source_report_matrix_smoke.py` | INLINE/PATH Python Step과 Markdown 리포트 |
| `path_execution_spec_smoke.py` | PATH 요청과 결과가 공유 저장소를 쓰는지 |
| `routing_fairness_smoke.py` | 미지원 프로필, Runtime 용량, FIFO 대기, 컨텍스트 격리 |
| `runtime_execution_loss_e2e.py` | 실제 커널 소실 감지 |
| `mcp_smoke.py` | 실행 중인 MCP 서버 연결 |

## 장애와 다중 Executor

| 스크립트 | 확인하는 것 |
|---|---|
| `multi_executor_failover_smoke.py` | Executor 프로세스 두 개 사이 크래시 failover |
| `multi_executor_drain_smoke.py` | SIGTERM drain과 대기 작업 인계 |
| `multi_executor_load_smoke.py` | 동시 실행 20~30건에서 용량 불변식 |
| `docker_worker_failover_e2e.py` | Docker Compose에서 Worker 소실 복구 |
| `kubernetes_worker_failover_e2e.py` | Kubernetes에서 Worker 소실 복구 |
| `docker_interrupted_result_e2e.py` | 취소, SIGTERM, SIGKILL, 오래된 Worker 복귀 시 부분 결과 |
| `executor_redis_outage_smoke.py` | Redis 중단 중 PostgreSQL 기준 정합성 |
| `redis_compatibility_lifecycle_smoke.py` | 새 DB와 별도 Executor 프로세스로 Redis 호환성 |
| `redis_stream_smoke.py` | Redis Stream 쓰기와 읽기 |
| `outbox_ordering_load_smoke.py` | Outbox 적체 시 이벤트 순서 |
| `postgres_query_plan_smoke.py` | 주요 쿼리가 인덱스를 타는지 |

## 부하와 측정

| 스크립트 | 용도 |
|---|---|
| `multi_load.py` | 배포된 Executor에 MULTI 세션 부하를 주고 처리량 출력 |
| `mixed_output_load_smoke.py` | 여러 출력 형태를 동시에 제출하고 결과 확인 |
| `t35_output_measurement.py` | 큰 Runtime 출력에서의 동작 측정 |

## 공용 모듈

다른 스크립트와 일부 단위 테스트가 import한다. 직접 실행하지 않는다.

`execution_spec_payload.py`, `local_test_support.py`, `resilience_common.py`,
`interrupted_result_assertions.py`, `interrupted_result_probe.py`, `worker_failover_assertions.py`
