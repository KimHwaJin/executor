# 문서 안내

문서는 다섯 곳에 나뉘어 있다.

- `docs/handover/`: 인수인계 묶음(한국어). 소스코드 설명서, DB 설계서, 운영자·유지보수 가이드, SDD, ADR.
  코드 리뷰나 인수인계는 [handover/README.md](handover/README.md)부터 읽는다.
- `docs/`: Executor를 운영하고 유지보수하는 사람을 위한 현재 기준 문서.
- `dev_docs/`: Agent와 프론트엔드 개발자를 위한 API, 이벤트 계약 문서.
- `docs/deliverables/`: 제출용 산출물. `scripts/deliverables/build.py`로 생성한다.
- `docs/history/`: 특정 날짜의 검증 기록과 검토 메모. 현재 동작의 기준이 아니다.

처음 읽는다면 [코드 지도와 용어집](code-map.md), [아키텍처 결정](architecture-decisions.md),
[실행 실패와 복구](execution-recovery.md) 순서를 권한다.

## 구조와 결정

| 문서 | 내용 |
|---|---|
| [code-map.md](code-map.md) | 계층, 실행 한 건의 흐름, 영역별 시작점, 용어집 |
| [architecture-decisions.md](architecture-decisions.md) | ADR. Runtime 플러그인, 드라이버 계약 등 |
| [deferred-decisions.md](deferred-decisions.md) | 다른 팀 합의를 기다리며 미룬 결정 (`Status: DEFERRED`) |
| [production-readiness.md](production-readiness.md) | 운영 전 남은 보강 항목 |

## 실행 흐름

| 문서 | 내용 |
|---|---|
| [execution-spec.md](execution-spec.md) | ExecutionSpec 1.0 요청 형식 |
| [execution-response-contracts.md](execution-response-contracts.md) | REST와 MCP가 공유하는 응답 모델 |
| [execution-recovery.md](execution-recovery.md) | lease, handover, 재시도, 실패 상태 전이 |
| [event-delivery.md](event-delivery.md) | Outbox와 Redis Stream, 작업 수락 |
| [required-result-completion.md](required-result-completion.md) | 필수 결과 전달 실패 시 성공으로 보지 않는 규칙 |
| [result-persistence-failure-boundaries.md](result-persistence-failure-boundaries.md) | 결과 파일, DB, 이벤트 사이의 장애 경계 |
| [runtime-execution-loss-detection.md](runtime-execution-loss-detection.md) | 커널 소실 감지 |
| [runtime-output-completeness.md](runtime-output-completeness.md) | Jupyter 출력 누락 처리 |
| [runtime-diagnostics.md](runtime-diagnostics.md) | 진단 기록과 조회 위치 |

## 결과와 저장소

| 문서 | 내용 |
|---|---|
| [shared-result-storage.md](shared-result-storage.md) | 실행 결과 공유 저장소 계약 |
| [shared-pv-path-contract.md](shared-pv-path-contract.md) | 공유 PV 경로 규칙 |
| [artifact-manifest.md](artifact-manifest.md) | Artifact 자동 탐색과 Manifest |
| [artifact-filename-policy.md](artifact-filename-policy.md) | Artifact 파일명과 경로 규칙 |

## API

| 문서 | 내용 |
|---|---|
| [rest-api.md](rest-api.md) | REST API v1 전체 |
| [rest-execution-error-logging.md](rest-execution-error-logging.md) | Execution 요청 실패 로그 |
| [api-keys.md](api-keys.md) | API Key 발급과 `AUTH_CLIENTS` |

## 운영

| 문서 | 내용 |
|---|---|
| [runtime-targets.md](runtime-targets.md) | Runtime Target 등록, 증설, drain, purge |
| [executor-maintenance.md](executor-maintenance.md) | Executor 점검 모드와 데이터 purge |
| [multi-executor-operations.md](multi-executor-operations.md) | 여러 Pod 운영과 잠금 불변식 |
| [database-operations.md](database-operations.md) | 커넥션 풀과 DB 운영 |
| [startup-migrations.md](startup-migrations.md) | 시작 시 Alembic 자동 적용 |
| [redis-compatibility.md](redis-compatibility.md) | Redis 버전과 ACL 요구사항 |
| [backend-compatibility-check.md](backend-compatibility-check.md) | 배포 전 PostgreSQL/Redis 호환성 점검 |

## 테스트

| 문서 | 내용 |
|---|---|
| [quality-gates.md](quality-gates.md) | ruff, ty, pytest 품질 게이트 |
| [executor-resilience-testing.md](executor-resilience-testing.md) | 실제 프로세스 장애 시나리오 |

스크립트별 용도는 [scripts/README.md](../scripts/README.md)에 있다.

## 기록 (docs/history)

| 문서 | 내용 |
|---|---|
| [docker-interrupted-result-validation.md](history/docker-interrupted-result-validation.md) | 2026-08-31 취소와 종료 시 부분 결과 검증 |
| [hard-loss-result-validation.md](history/hard-loss-result-validation.md) | 강제 종료와 오래된 Worker 복귀 검증 |
| [runtime-storage-pool-isolation.md](history/runtime-storage-pool-isolation.md) | 2026-09-06 저장소 풀 격리 작업 기록 |
| [execution-time-contract-review.md](history/execution-time-contract-review.md) | 2026-09-21 실행 시간 정책 검토 |
| [runtime-package-installation-review.md](history/runtime-package-installation-review.md) | 2026-10-19 실행 중 패키지 설치 검토 |
