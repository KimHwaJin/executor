# Redis 정의서

| 항목 | 내용 |
|---|---|
| 시스템 | Executor (코드 실행 서비스) |
| 산출물 | 6-1. Redis 정의서 (6. Table 정의서의 짝) |
| 저장소 | Redis 8.0 이상 (검증: 8.0.6 / 8.2.11 / 8.4.8 / 8.6.8 / 8.8.4 / 8.10.3) |
| 클라이언트 | redis-py 7.4.1 (`redis>=7.4,<8`), RESP2, asyncio |
| 접속 방식 | dev·stg `standalone`(DB 3) / prd `sentinel`(DB 0) |
| 기준 소스 | `kimhwajin/executor` `225ca5a` (2026-12-07) |

Executor는 Redis를 **외부 소비자(Agent 등)에게 실행 이벤트를 전달하는 통로로만** 쓴다.
작업 큐, 분산 락, 캐시, 세션 저장은 모두 PostgreSQL이 맡으며 Redis에는 없다. 그래서 Redis가 멈춰도
실행 접수·실행·조회는 계속되고, 이벤트는 PostgreSQL Outbox에 쌓였다가 Redis가 돌아오면 순서대로 나간다.
Lua, Functions, 모듈, Pub/Sub, 트랜잭션(MULTI)은 쓰지 않는다.

## 1. 키 목록

| No | 키 패턴 | 자료구조 | 1건(Entry)이 뜻하는 것 | 쓰는 쪽 | 읽는 쪽 | TTL | 정리 정책 |
|---|---|---|---|---|---|---|---|
| 1 | `executor.events.<tenant_id>` | Stream | 실행 이벤트 1건 | Executor (Outbox 발행) | 외부 소비자(consumer group), Executor 조회 API | 없음 | 생성 후 7일(`XTRIM MINID`), 선택적으로 `MAXLEN ~` |

- 접두사 `executor.events`는 `REDIS_EVENT_STREAM`으로 바꿀 수 있다. 키 = `{REDIS_EVENT_STREAM}.{tenant_id}`
  (`domain/tenants.py` `tenant_event_stream`).
- `tenant_id` 형식: `^[a-z][a-z0-9-]{1,62}[a-z0-9]$` (3~64자). `dlq`, `work`는 Executor 예약어라 테넌트로 쓸 수 없다.
- 테넌트마다 Stream이 하나씩 생긴다. 미리 만들지 않으며, 그 테넌트의 첫 이벤트 `XADD` 때 Redis가 만든다.
- 이 외에 Executor 운영 코드가 만드는 키는 없다. 테스트 도구(`scripts/backend_compatibility_check.py` 등)만
  `{prefix}:retention`, `{prefix}:events.<tenant>` 같은 임시 키를 만들고 끝나면 지운다.

## 2. 키별 정의

### 2.1 `executor.events.<tenant_id>` (테넌트 이벤트 Stream)

| 속성 | 내용 |
|---|---|
| 자료구조 | Stream |
| Entry ID | Redis 자동 생성(`<밀리초>-<순번>`). Executor는 ID를 지정하지 않는다 |
| 값 인코딩 | 필드 8개, 모두 UTF-8 문자열 (`decode_responses=True`) |
| 생성 | 테넌트 첫 이벤트 `XADD` 시 자동 생성 |
| 쓰기 | `infrastructure/outbox.py` `OutboxPublisher.publish_batch` → `XADD` |
| 정리 | `infrastructure/event_retention.py` `EventRetentionManager._trim_event_streams` → `XTRIM MINID` (10분 주기, 클러스터에서 1 Pod) |
| 길이 상한 | `REDIS_EVENT_STREAM_MAXLEN` 설정 시 모든 `XADD`에 `MAXLEN ~ {값}`(근사). 기본 null(상한 없음) |
| TTL | 없음 (`EXPIRE` 미사용) |
| 읽기(외부) | 소비 시스템마다 자기 consumer group으로 `XREADGROUP` / `XACK` / `XAUTOCLAIM` |
| 읽기(내부) | 관리자 조회 API `/api/v1/event-streams/**` (읽기 전용) |
| 계약 모델 | `infrastructure/events.py` `ExecutionStreamEnvelope` |
| 원본 | PostgreSQL `execution_events` 1행 = Stream Entry 1건 (Outbox `outbox_events` 경유) |

#### 필드

| No | 필드 | 형식 | 필수 | 원본 컬럼 | 설명 |
|---|---|---|---|---|---|
| 1 | `event_id` | string(uuid) | Y | `execution_events.id` | 이벤트 ID. 소비자 중복 제거 키 |
| 2 | `event_type` | string | Y | `execution_events.event_type` | 아래 8종 중 하나 |
| 3 | `schema_version` | string | Y | `execution_events.schema_version` | 현재 `1.0` |
| 4 | `execution_id` | string(uuid) | Y | `execution_events.execution_id` | Execution ID |
| 5 | `event_sequence` | 숫자 문자열 | Y | `execution_events.event_sequence` | Execution 안 순번(1부터, 빈틈 없음) |
| 6 | `payload` | JSON 문자열(공백 없는 compact) | Y | `execution_events.payload` | 종류별 본문. 발행 직전 계약 모델로 다시 검증 |
| 7 | `occurred_at` | ISO-8601(UTC, 오프셋 포함) | Y | `execution_events.created_at` | 발생 시각 (Entry ID 시각과 다름) |
| 8 | `tenant_id` | string | Y | `executions.tenant_id` | Stream의 테넌트. payload에는 넣지 않는다 |

#### `event_type` 값

| No | 값 | 발생 시점 |
|---|---|---|
| 1 | `execution.started` | 커널 확보 후 실행 시작 |
| 2 | `execution.operation_started` | Operation 시작 |
| 3 | `execution.step_started` | Step 시도 시작 |
| 4 | `execution.step_handover_started` | Worker 종료·무응답으로 Step 추적이 끊김(커널은 계속 실행) |
| 5 | `execution.step_handover_completed` | 다른 Worker가 저널을 재생해 추적을 이어받음 |
| 6 | `execution.step_completed` | Step 종료(SUCCEEDED / FAILED / CANCELLED) |
| 7 | `execution.operation_completed` | Operation 종료 |
| 8 | `execution.completed` | Execution 종료 |

payload 상세 스키마는 `executor-handoff/executor-events.md`(이벤트 명세)를 따른다.

### 2.2 Consumer group (외부 소유)

| 항목 | 내용 |
|---|---|
| 소유 | 소비 시스템(Agent 등). Executor는 만들지도, ACK·claim·삭제하지도 않는다 |
| 생성 예 | `XGROUP CREATE executor.events.{tenant} {group} 0 MKSTREAM` (`BUSYGROUP`은 무시) |
| 원칙 | 시스템끼리 group을 공유하지 않는다. 처리 완료 후에만 `XACK`, `event_id`로 중복 제거 |
| 회수 | `XAUTOCLAIM` 사용 가능(Redis 8). 본문 없이 돌아온 ID는 보존 정리로 지워진 것이므로 `XACK` 후 DB 이력으로 보충 |
| Executor의 관여 | 조회 API로 group·consumer·pending 상태를 **읽기만** 한다(2.1 읽기(내부)) |
| 참고 구현 | `scripts/agent_event_consumer_example.py` |

## 3. 사용 명령

| No | 명령 | 호출 위치 | 시점 | 용도 |
|---|---|---|---|---|
| 1 | `XADD key [MAXLEN ~ n] * field value ...` | `outbox.py` `publish_batch` | Outbox 폴링(0.5초) | 이벤트 발행 |
| 2 | `XTRIM key MINID <cutoff>` (정확 트림) | `event_retention.py` `_trim_event_streams` | 10분마다 1 Pod | 7일 지난 Entry 삭제 |
| 3 | `PING` | `container.py` `redis_reachable` | `/workerz` 호출 시(1초 제한) | 연결 상태 보고용. readiness에는 쓰지 않음 |
| 4 | `EXISTS` | `event_stream_inspector.py` | 조회 API | Stream 존재 확인 |
| 5 | `XINFO STREAM`, `XINFO GROUPS`, `XINFO CONSUMERS` | `event_stream_inspector.py` `_view` | 조회 API | 길이, 누적 건수, group lag·pending, consumer idle |
| 6 | `XREVRANGE` | `event_stream_inspector.py` `entries` | 조회 API | 최신순 Entry 목록(필터 시 최대 1000건만 스캔) |
| 7 | `XPENDING` (요약·범위), `XRANGE` | `event_stream_inspector.py` `pending` | 조회 API | 미ACK Entry와 그 본문 |
| 8 | `AUTH` / `SELECT` | redis-py 연결 시 | 새 연결마다 | 인증, DB 선택(standalone) |
| 9 | `SENTINEL get-master-addr-by-name` 등 | redis-py `Sentinel` | sentinel 모드 새 연결마다 | 현재 마스터 조회 |

조회 API(4~7)는 파이프라인(`transaction=False`)으로 왕복을 줄이며, 쓰기·ACK·claim·트림 명령은 하나도 보내지 않는다.

## 4. 발행 흐름 (PostgreSQL → Redis)

| 단계 | 내용 |
|---|---|
| 1. 기록 | 상태 변경과 같은 DB 트랜잭션에서 `execution_events` 1행 + `outbox_events` 1행(PENDING)을 쓴다 |
| 2. 선점 | 각 Pod의 `OutboxPublisher`가 0.5초마다 PENDING을 최대 100건 `FOR UPDATE SKIP LOCKED`로 가져온다. 같은 Execution에 앞 순번 PENDING이 남아 있으면 뒤 순번은 가져오지 않는다 |
| 3. 발행 | 이벤트마다 payload를 계약 모델로 재검증하고 테넌트 Stream에 `XADD`(이벤트당 5초 제한) |
| 4. 완료 | 성공 시 `status=PUBLISHED`, `published_at` 기록 후 커밋 |
| 5. 실패 | `attempt_count+1`, `available_at`을 2·4·8·16·32·60초(상한 60초) 뒤로 미루고 `last_error`에 예외 종류만 기록. 그 Execution의 뒤 이벤트는 이번 배치에서 건너뛴다. Redis 연결·타임아웃 오류면 배치를 즉시 끊어 DB 잠금을 빨리 푼다 |

- **전달 보장: at-least-once.** `XADD` 성공 후 커밋 전에 Pod가 죽거나 DB가 끊기면 같은 이벤트가 다시 나간다.
  소비자는 `event_id`로 중복을 버린다.
- **순서: Execution 안에서만 보장**(`event_sequence` 순). 서로 다른 Execution의 이벤트는 Pod마다 섞여 들어갈 수 있다.
- **스케일 인/아웃:** Pod 수와 무관하게 SKIP LOCKED로 한 행은 한 Pod만 발행하고, 순번 조건으로 Execution 내 순서가
  지켜진다. 종료(SIGTERM) 시 남은 이벤트를 최대 10초(`OUTBOX_SHUTDOWN_TIMEOUT_SECONDS`) 더 발행하고, 못 보낸 행은
  PENDING으로 남아 다른 Pod가 이어서 보낸다.
- 계약 검증에 실패한 이벤트(코드 결함)는 그 Execution만 60초 간격으로 계속 재시도하며 막히고, 다른 Execution은 영향이 없다.

## 5. 보존·정리

| 대상 | 저장소 | 보존 | 설정 | 방식 |
|---|---|---|---|---|
| Stream Entry | Redis | 7일 | `REDIS_EVENT_RETENTION_SECONDS`(최소 3600) | `XTRIM MINID <지금-7일>` 정확 트림. 경계 이후 Entry는 남긴다 |
| Stream 길이 | Redis | 선택 | `REDIS_EVENT_STREAM_MAXLEN`(기본 null) | 매 `XADD`에 `MAXLEN ~` |
| 발행 완료 Outbox 행 | PostgreSQL | 발행 후 7일 | `PUBLISHED_OUTBOX_RETENTION_SECONDS` | 배치 삭제 |
| 실행 이벤트 이력 | PostgreSQL | 종료 후 90일 | `EXECUTION_EVENT_RETENTION_SECONDS` | 배치 삭제(미발행 Outbox가 있으면 보류) |

- 정리 작업은 `EVENT_RETENTION_INTERVAL_SECONDS`(600초)마다 `event_retention_lease` 테이블로 클러스터에서 한 Pod만
  실행한다. 한 번에 최대 60초까지만 돌고 나머지는 다음 회차로 넘긴다.
- 트림 대상 Stream 목록은 Redis `SCAN`이 아니라 PostgreSQL에서 구한다:
  `executions.tenant_id` ∪ `purged_stream_tenants.tenant_id`. Execution을 모두 purge한 테넌트도
  `purged_stream_tenants`에 남겨 Stream 정리가 계속되게 한다.
- `~ LIMIT` 근사 트림은 쓰지 않는다. `LIMIT`이 노드 크기(`stream-node-max-entries`, 기본 100)보다 작으면 아무것도 지우지 못하기 때문이다.
- 보존 기간은 "삭제 가능 시점"일 뿐 메모리 상한이 아니다. 실제 길이와 Redis 메모리는 모니터링한다.
- 7일 넘게 꺼져 있던 소비자는 Stream만으로 복구할 수 없고, REST/MCP 이벤트 이력(90일)으로 보충한다.

## 6. 연결 설정

| No | 설정 | 기본값 | dev / stg | prd | 설명 |
|---|---|---|---|---|---|
| 1 | `REDIS_MODE` | `standalone` | `standalone` | `sentinel` | 접속 방식 |
| 2 | `REDIS_URL` | `redis://localhost:6379/0` | `redis://:***@redis-master.infra.svc.cluster.local:6379/3` | 미사용 | standalone 접속 URL(비밀값) |
| 3 | `REDIS_SENTINEL_HOST` | null | - | 필수 | Sentinel 주소 |
| 4 | `REDIS_SENTINEL_PORT` | 26379 | - | 26379 | Sentinel 포트 |
| 5 | `REDIS_SENTINEL_MASTER_NAME` | null | - | 필수 | 감시 마스터 이름. 추측하지 않는다 |
| 6 | `REDIS_SENTINEL_USERNAME` | null | - | 계정 | Sentinel·Redis 공용 계정 |
| 7 | `REDIS_SENTINEL_AUTH` | null | - | 필수 | AES 암호화 비밀번호. 사내 `hcp` `AESCipher`로 복호화(이미지에 hcp 필요) |
| 8 | `REDIS_CONNECT_TIMEOUT_SECONDS` | 5 | 5 | 5 | 연결 타임아웃 |
| 9 | `REDIS_SOCKET_TIMEOUT_SECONDS` | 5 | 5 | 5 | 명령 응답 타임아웃 |
| 10 | `REDIS_EVENT_STREAM` | `executor.events` | 동일 | 동일 | Stream 이름 접두사 |
| 11 | `REDIS_EVENT_STREAM_MAXLEN` | null | null | null | Stream별 근사 길이 상한 |
| 12 | `OUTBOX_POLL_INTERVAL_SECONDS` | 0.5 | | | 미발행 확인 주기 |
| 13 | `OUTBOX_BATCH_SIZE` | 100 (1~1000) | | | 한 번에 발행할 최대 건수 |
| 14 | `OUTBOX_PUBLISH_TIMEOUT_SECONDS` | 5 | | | `XADD` 1건 제한 시간 |
| 15 | `OUTBOX_SHUTDOWN_TIMEOUT_SECONDS` | 10 | | | 종료 시 남은 발행 대기 |
| 16 | `EVENT_RETENTION_ENABLED` | true | | | 정리 작업 사용 |
| 17 | `EVENT_RETENTION_INTERVAL_SECONDS` | 600 | | | 정리 주기 |
| 18 | `REDIS_EVENT_RETENTION_SECONDS` | 604800 (7일) | | | Stream 보존 |

클라이언트 구성(`infrastructure/redis_client.py` `create_redis_client`):

- Pod당 클라이언트 1개(연결 풀 1개)를 발행·정리·조회·헬스체크가 함께 쓴다. 종료 시 `aclose()`.
- redis-py 자체 재시도는 0회(`Retry(NoBackoff(), 0)`). 재시도는 Outbox가 맡는다. URL 쿼리보다 위 타임아웃 설정이 우선한다.
- sentinel 모드는 새 연결마다 Sentinel에 현재 마스터를 묻는다. 페일오버 후 기존 연결은 실패하고 다음 연결이 새
  마스터로 붙으므로 재기동이 필요 없다. 모든 명령이 마스터로 간다(레플리카 읽기 없음).
- sentinel 모드 필수값(HOST, MASTER_NAME, AUTH)이 빠지면 기동 시 설정 검증에서 거절한다.
- Sentinel 배포의 한 노드를 `REDIS_URL`로 직접 가리키면 첫 페일오버까지만 동작하므로 금지한다.

## 7. 장애 시 동작

| 상황 | Executor 동작 | 영향 |
|---|---|---|
| 기동 시 Redis 불가 | 정상 기동. 연결은 첫 명령 때 맺는다 | 없음 |
| 운영 중 Redis 다운·네트워크 단절 | `XADD` 실패 → Outbox가 백오프(최대 60초)로 재시도, 이벤트는 DB에 보존 | 이벤트 전달 지연. 실행·조회 정상 |
| readiness(`/readyz`) | Redis를 검사하지 않는다 | Redis 장애로 Pod가 Service에서 빠지지 않음 |
| `/workerz` | `redis_reachable`(PING, 1초 제한)로 보고만 한다 | 운영자 확인용 |
| Sentinel 페일오버 | 진행 중 연결의 명령 1건 정도 실패 → Outbox 재시도, 다음 연결이 새 마스터로 | 실측: 마스터 kill 시 `XADD` 1건 실패·약 5초, 계획 전환 시 0건 |
| 비동기 복제로 인한 유실 | 페일오버 직전 ACK된 Entry가 새 마스터에 없을 수 있음. 코드로 완전히 막을 수 없다 | 소비자는 `event_sequence` 빈틈을 이벤트 이력 API로 보충. 서버 `min-replicas-to-write`로 구간 축소 |
| Redis 응답 지연 | 이벤트당 5초 제한, 연결성 오류면 배치 중단 후 다음 폴링 | DB 잠금 장시간 보유 없음 |
| `XTRIM` 실패(다운·ACL 거부) | 경고 로그 후 건너뜀. PostgreSQL 정리는 이미 수행 | 다음 회차(10분 뒤)에 트림 |
| 조회 API 중 Redis 오류 | `503 REDIS_UNAVAILABLE` | 조회만 실패 |
| 조회 대상 Stream·group 없음 | `404 EVENT_STREAM_NOT_FOUND` | - |
| Pod 축소·종료 | 최대 10초간 남은 이벤트 발행, 나머지는 PENDING으로 남아 다른 Pod가 발행 | 유실 없음 |
| Redis 장기 장애(7일 초과) | Outbox에는 계속 쌓이고, 복구 후 순서대로 발행 | 소비자 쪽에서 오래된 이벤트 도착 가능. DB Outbox 증가 |

## 8. 운영 요구사항 (플랫폼 확인 항목)

| 항목 | 요구 |
|---|---|
| 버전 | Redis 8.0 이상 GA(짝수 마이너). `8.5.x`는 8.6 RC라 운영 불가 |
| 엔드포인트 | 쓰기 가능한 마스터. 읽기 전용 레플리카 금지 |
| ACL (서비스 필수) | `AUTH`/`SELECT`(해당 시), `PING`, `XADD`, `XTRIM` on `executor.events.*` |
| ACL (조회 API 사용 시) | `EXISTS`, `XINFO`, `XREVRANGE`, `XRANGE`, `XPENDING` |
| ACL (sentinel) | 같은 계정이 Sentinel과 모든 Redis 노드(마스터·레플리카)에 동일하게 있어야 함 |
| `maxmemory-policy` | `noeviction` 또는 `volatile-*`. Stream에 TTL이 없어 `allkeys-*`면 메모리 압박 시 Stream 통째로 축출될 수 있음 |
| 영속성 | AOF 권장(로컬 Compose는 `--appendonly yes`). RDB/AOF를 이어받으면 Stream과 consumer group 위치 유지 |
| 복제 | `min-replicas-to-write 1`, `min-replicas-max-lag 10` 권장(페일오버 유실 구간 축소) |
| 공유 Redis | DB 번호로만 분리(dev·stg DB 3, prd DB 0). 키 접두사 `executor.events.`는 다른 서비스와 겹치지 않게 유지 |

## 9. 관련 PostgreSQL 테이블

| 테이블 | Redis와의 관계 |
|---|---|
| `execution_events` | Stream Entry의 원본. 90일 보존, 이벤트 이력 API의 근거 |
| `outbox_events` | 발행 대기열. PENDING → PUBLISHED. `last_error`, `attempt_count`로 발행 장애 확인 |
| `executions.tenant_id` | Stream 키를 정한다(불변) |
| `purged_stream_tenants` | Execution이 모두 purge된 테넌트. 트림 대상 Stream 목록 유지용 |
| `event_retention_lease` | 정리 작업을 주기당 한 Pod만 돌리기 위한 lease |

## 10. 문서 정합화 이력 (2026-12-10)

이 정의서를 쓰며 코드와 달랐던 문서를 함께 고쳤다. 코드 동작은 바뀌지 않았다.

| No | 문서 | 이전 내용 | 반영 |
|---|---|---|---|
| 1 | `executor-handoff/executor-events.md`, `executor-docs/execution-events-spec.md` | "Redis 6.0이라 `XAUTOCLAIM`이 없다", "`MINID`는 쓰지 않는다" | 저장소 `dev_docs/executor-events.md` 기준으로 `XAUTOCLAIM` 회수 안내로 교체 |
| 2 | `docs/redis-compatibility.md`, `README.md`, `deploy/kubernetes/README.md`, `docs/backend-compatibility-check.md`, 01·08 산출물 | 서비스 ACL을 `PING`, `XADD`, `XTRIM`만 안내 | 조회 API용 읽기 명령 `EXISTS`, `XINFO`, `XREVRANGE`, `XRANGE`, `XPENDING` 추가 |
| 3 | `executor-review/redis-8-upgrade-review-2026-11-15.md` | ACL에 `EVAL`, `XDEL`, `INFO`, `COMMAND` 유지 확인 | 검토 당시 기준임을 표시하고 현재 ACL을 덧붙임 |
| 4 | `06-Table-정의서`, `05-물리-ERD` | 스키마 리비전 `0017`, 테이블 20개 | `0021`, 테이블 22개(`purged_stream_tenants`, `runtime_user_ids` 추가)로 재생성 |
