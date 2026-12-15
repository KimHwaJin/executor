"""02-DB-설계서.md 부록(테이블별 물리 정의)을 ORM 모델에서 만든다.

executor 저장소 루트에서 실행한다.
    uv run python <이 파일> > /tmp/schema.md
설명(DESC)은 손으로 관리한다. 모델에 컬럼이 생기면 여기에 한 줄 더한다.
"""

from sqlalchemy.dialects import postgresql

import executor_service.infrastructure.db.models  # noqa: F401
from executor_service.infrastructure.db.base import Base

AUDIT = {
    "created_by_client",
    "created_by",
    "updated_by_client",
    "updated_by",
    "created_at",
    "updated_at",
}

DESC = {
    "executions": {
        "idempotency_key": "제출 멱등 키. 테넌트 안에서 유일",
        "request_fingerprint": "요청 본문 지문(sha256). 같은 키로 다른 요청이 오면 충돌",
        "cancel_idempotency_key": "취소 요청 멱등 키",
        "records_purged_at": "purge(RECORDS)로 Step·이벤트·결과를 지운 시각. 행은 Artifact 조회를 위해 남는다",
        "purge_retry_at": "purge가 저장소 오류로 이 실행을 건너뛴 시각. 다음 purge에서 뒤로 미룬다",
        "runtime_instance_id": "첫 Step을 실행한 커널 프로세스. 이후 Step은 이 프로세스에서만 실행한다(재시작 감지)",
        "status": "Execution 상태",
        "operation_mode": "SINGLE / MULTI",
        "operation_wait_timeout_seconds": "MULTI가 다음 Operation을 기다리는 최대 초(30 이상)",
        "trigger_type": "INTERACTIVE / BATCH. 풀 선택에 쓰인다",
        "runtime_pool": "배정 풀. trigger_type과 같은 값",
        "runtime_profile": "커널 프로필(kernelspec). RUNTIME_ALLOWED_PROFILES 중 하나",
        "user_id": "요청 사용자(X-User-Id)",
        "project_id": "요청 프로젝트(X-Project-Id)",
        "session_id": "호출자 대화 세션(X-Session-Id). 커널 세션과 무관",
        "tenant_id": "테넌트. 이벤트 Stream과 작업공간 경로를 나눈다",
        "metadata": "호출자가 넣은 임의 JSON",
        "cancellation_reason": "취소 사유",
        "cancellation_lease_owner": "취소 처리 중인 Worker",
        "cancellation_lease_expires_at": "취소 lease 만료 시각",
        "runtime_target_id": "배정된 Target. FK 없음(삭제된 Target은 runtime_target_purges로 해석)",
        "runtime_session_id": "Jupyter 커널 세션 ID",
        "workspace_path": "Jupyter 작업공간 상대경로",
        "notebook_path": "실행 노트북 상대경로",
        "notebook_projection_status": "노트북 반영 상태",
        "error_message": "마지막 오류 요약",
        "failure_type": "실패 원인 분류",
        "lease_owner": "실행 소유 Worker ID",
        "lease_expires_at": "실행 lease 만료 시각",
        "heartbeat_at": "마지막 lease 갱신",
        "fencing_token": "소유권 세대 번호. claim마다 +1",
        "retry_strategy": "가능한 재시도 방식",
        "retry_from_sequence": "FROM_FAILED_STEP 재시도 시작 Step",
        "retained_runtime_session_until": "재시도용 실패 세션 보존 기한",
        "retry_count": "재시도 횟수",
        "recovery_count": "Worker 장애 회수 횟수",
        "runtime_session_cleanup_status": "커널 세션 정리 상태",
        "runtime_abort_status": "시간 초과 등으로 중단한 결과",
        "finalization_requested": "MULTI finalize 요청 여부",
        "finalized_by": "종료 주체(AGENT, WAIT_TIMEOUT, MAX_RUNTIME)",
        "active_operation_id": "지금 처리 중이거나 대기 중인 Operation",
        "operation_wait_expires_at": "MULTI 다음 Operation 대기 기한",
        "execution_expires_at": "최대 수명 기한(첫 시작 + 7일)",
        "version": "낙관적 동시성 버전",
        "started_at": "첫 시작",
        "finished_at": "종료",
    },
    "execution_operations": {
        "operation_number": "Execution 안 순번(1부터)",
        "schema_version": "요청 스펙 버전(1.0)",
        "first_sequence": "첫 Step 순번",
        "last_sequence": "마지막 Step 순번",
        "operation_timeout_seconds": "Operation 시간 한도",
        "metadata": "호출자 JSON",
        "idempotency_key": "Operation 멱등 키. Execution 안에서 유일",
        "request_fingerprint": "요청 지문",
        "status": "Operation 상태",
        "execution_attempt_id": "이 Operation을 실행한 Attempt",
        "error_message": "오류 요약",
        "failure_type": "실패 원인",
    },
    "execution_steps": {
        "operation_id": "소속 Operation",
        "sequence": "Execution 전체에서의 순번(0부터)",
        "source_type": "INLINE / PATH",
        "source_path": "PATH일 때 공유 PV 상대경로",
        "source_sha256": "원본 코드 sha256",
        "source_snapshot_path": "Executor 스냅샷 상대경로",
        "source_size_bytes": "스냅샷 크기",
        "code_hash": "코드 해시",
        "step_timeout_seconds": "Step 시간 한도",
        "skill_name": "호출자 표시용",
        "tool_name": "호출자 표시용",
        "input_parameters": "호출자 입력 JSON",
        "status": "현재 Step 상태(최신 Attempt 기준)",
        "output_summary": "출력 요약 JSON",
        "result_execution_attempt_id": "현재 결과를 만든 Attempt",
        "result_manifest_path": "결과 manifest 상대경로",
        "result_manifest_checksum_sha256": "manifest sha256",
        "result_manifest_size_bytes": "manifest 크기",
        "result_fencing_token": "결과를 쓴 fencing token",
        "result_complete": "출력이 빠짐없이 저장됐는지",
        "result_representation_count": "출력 파일 수",
        "result_total_size_bytes": "출력 총 크기",
        "error_message": "오류 요약",
    },
    "execution_attempts": {
        "attempt_number": "Execution 안 순번(1부터)",
        "runtime_target_id": "실행한 Target. FK 없음",
        "runtime_session_id": "커널 세션",
        "status": "Attempt 상태",
        "lease_owner": "소유 Worker",
        "lease_expires_at": "lease 만료",
        "heartbeat_at": "마지막 갱신",
        "fencing_token": "이 Attempt의 fencing token",
        "error_message": "오류 요약",
        "failure_type": "실패 원인",
        "retry_strategy": "재시도 방식",
        "runtime_session_cleanup_status": "세션 정리 상태",
        "runtime_abort_status": "중단 결과",
    },
    "execution_step_attempts": {
        "execution_attempt_id": "소속 Attempt",
        "execution_step_id": "대상 Step",
        "sequence": "Step 순번",
        "status": "이 시도의 Step 상태",
        "output_summary": "출력 요약",
        "result_manifest_path": "이 시도의 manifest 상대경로",
        "peak_memory_bytes": "이 시도 동안 커널 최대 RSS(바이트). 측정 없는 이미지는 NULL",
        "cpu_seconds": "이 시도 동안 커널 CPU 시간(초). 측정 없는 이미지는 NULL",
        "result_fencing_token": "결과 fencing token",
        "result_complete": "출력 완전 여부",
    },
    "execution_step_runs": {
        "execution_step_attempt_id": "실행 중인 Step 시도(PK)",
        "request_id": "Jupyter 저널 요청 ID",
        "artifact_baseline": "Step 시작 시 작업공간 파일 목록(새 산출물 판별용)",
        "submitted_at": "커널에 코드를 보낸 시각",
    },
    "execution_handovers": {
        "execution_id": "인계 대기 Execution(PK)",
        "reason": "EXECUTOR_SHUTDOWN / EXECUTOR_UNRESPONSIVE",
        "paused_since": "출력 수신이 멈춘 시각",
    },
    "execution_retries": {
        "idempotency_key": "재시도 멱등 키",
        "from_sequence": "재시작 Step",
    },
    "execution_artifacts": {
        "execution_attempt_id": "만든 Attempt",
        "execution_step_id": "만든 Step",
        "execution_step_attempt_id": "만든 Step 시도",
        "parent_artifact_id": "원본 Artifact(파생 관계)",
        "external_parent_asset_id": "외부 자산 ID",
        "artifact_type": "종류",
        "storage_type": "PV / S3",
        "status": "AVAILABLE / INCOMPLETE / DELETED",
        "uri": "저장 위치 URI",
        "relative_path": "Jupyter 작업공간 상대경로",
        "media_type": "MIME",
        "size_bytes": "크기",
        "checksum_sha256": "sha256",
        "identity_hash": "중복 등록 방지 해시",
    },
    "execution_diagnostics": {
        "attempt_id": "관련 Attempt(FK 없음)",
        "operation_id": "관련 Operation(FK 없음)",
        "step_id": "관련 Step(FK 없음)",
        "step_sequence": "Step 순번",
        "fencing_token": "기록 시 fencing token",
        "detail": "진단 내용 JSON(code, phase, origin, severity 등)",
        "occurred_at": "발생 시각",
    },
    "execution_events": {
        "event_sequence": "Execution 안 이벤트 순번(1부터)",
        "event_type": "이벤트 종류",
        "schema_version": "이벤트 스키마 버전",
        "payload": "이벤트 본문 JSON",
    },
    "execution_event_sequences": {
        "last_sequence": "마지막으로 부여한 이벤트 순번"
    },
    "outbox_events": {
        "aggregate_type": "집계 종류(Execution)",
        "aggregate_id": "Execution ID",
        "event_sequence": "발행 순서",
        "execution_event_id": "원본 이벤트",
        "status": "PENDING / PUBLISHED",
        "attempt_count": "발행 시도 횟수",
        "available_at": "다음 발행 가능 시각(백오프)",
        "published_at": "발행 시각",
        "last_error": "마지막 발행 오류",
    },
    "runtime_targets": {
        "probe_generation": "진행 중인 상태 점검의 세대. 점검 중 설정이 바뀌거나 다른 점검이 끝나면 옛 결과를 버린다",
        "name": "Target 이름(유일)",
        "connection_config": "접속 설정 JSON(URL 등)",
        "connection_key": "물리 서버 식별 키. 같은 서버 중복 등록 방지",
        "credential_ref": "자격증명 참조",
        "credential_ciphertext": "Fernet 암호화 토큰",
        "pool": "INTERACTIVE / BATCH",
        "status": "ACTIVE / DRAINING / OFFLINE",
        "max_concurrent_executions": "동시 실행 슬롯",
        "supported_profiles": "지원 커널 프로필",
        "enabled": "false면 배정·probe 제외",
        "last_health_check_at": "마지막 health 확인",
        "last_health_error": "health 오류",
        "active_session_count": "Jupyter가 보고한 세션 수",
        "session_count_observed_at": "세션 수 관측 시각",
        "resource_observed_at": "자원 관측 시각",
        "resource_last_check_at": "자원 확인 시도 시각",
        "resource_last_error": "자원 관측 오류",
        "resource_source": "관측 출처(cgroup 등)",
        "resource_estimated": "추정치 여부",
        "resource_process_count": "커널 프로세스 수",
        "cpu_used_cores": "CPU 사용 코어",
        "cpu_capacity_cores": "CPU 용량",
        "cpu_utilization": "CPU 사용률(0~1)",
        "memory_used_bytes": "메모리 사용",
        "memory_capacity_bytes": "메모리 용량",
        "memory_utilization": "메모리 사용률",
        "resource_errors": "항목별 관측 오류",
    },
    "runtime_target_purges": {
        "target_id": "삭제된 Target의 원래 ID",
        "target_name": "삭제 당시 이름",
        "connection_config": "삭제 당시 접속 설정(자격증명 제외)",
    },
    "executor_maintenance": {
        "singleton_key": "항상 'executor'",
        "admission_state": "ACTIVE / DRAINING",
        "version": "변경 버전",
    },
    "maintenance_runs": {
        "action": "STOP_ACTIVE_EXECUTIONS",
        "status": "Run 상태",
        "lease_owner": "처리 중인 Worker",
        "fencing_token": "Run 소유권 세대",
    },
    "maintenance_run_targets": {
        "execution_id": "중지 대상 Execution",
        "selected_execution_status": "선정 당시 상태",
        "status": "대상 처리 상태",
        "stop_requested_at": "중지 요청 시각",
        "completed_at": "처리 완료",
    },
    "event_retention_lease": {
        "singleton_key": "작업 키(events, lease-recovery, runtime-health 등)",
        "lease_owner": "이번 주기를 잡은 Pod",
        "lease_expires_at": "다음 주기 가능 시각",
        "last_started_at": "마지막 시작",
        "last_completed_at": "마지막 완료",
        "last_error": "마지막 오류",
    },
    "purged_stream_tenants": {
        "tenant_id": "실행이 모두 purge된 테넌트. 이벤트 Stream 보존 정리 대상에 계속 남긴다",
    },
    "runtime_user_ids": {
        "id": "번호. 커널 OS UID = 100000 + id. 행은 추가만 하므로 UID가 재사용되지 않는다",
        "tenant_id": "테넌트",
        "user_id": "사용자(X-User-Id)",
    },
    "command_receipts": {
        "scope": "명령 범위(Runtime Target, 정비, Artifact 생성 등)",
        "command_type": "명령 종류",
        "result": "처음 실행한 결과 JSON. 같은 키 재요청에 그대로 돌려준다",
    },
}

COMMON = {
    "id": "식별자",
    "execution_id": "소속 Execution",
    "maintenance_run_id": "소속 Run",
    "idempotency_key": "멱등 키",
    "request_fingerprint": "요청 지문(sha256)",
    "runtime_type": "Runtime 종류(JUPYTER)",
    "runtime_profile": "커널 프로필",
    "pool": "INTERACTIVE / BATCH",
    "lease_expires_at": "lease 만료",
    "heartbeat_at": "마지막 lease 갱신",
    "error_message": "오류 요약",
    "started_at": "시작",
    "finished_at": "종료",
    "event_type": "이벤트 종류",
    "skill_name": "호출자 표시용",
    "tool_name": "호출자 표시용",
    "input_parameters": "호출자 입력 JSON",
    "metadata": "호출자 또는 등록 시 메타데이터 JSON",
    "result_manifest_checksum_sha256": "manifest sha256",
    "result_manifest_size_bytes": "manifest 크기",
    "result_representation_count": "출력 파일 수",
    "result_total_size_bytes": "출력 총 크기",
    "name": "이름",
    "description": "설명",
    "notebook_projection_attempt_count": "노트북 반영 시도 횟수",
    "notebook_projection_error": "노트북 반영 오류",
    "notebook_projected_at": "노트북 반영 시각",
}

dialect = postgresql.dialect()


def default(column):
    if column.server_default is not None:
        return str(column.server_default.arg)
    if column.default is not None:
        arg = column.default.arg
        if callable(arg):
            return "앱 생성"
        return str(arg.value if hasattr(arg, "value") else arg)
    return ""


for table in Base.metadata.sorted_tables:
    notes = DESC.get(table.name, {})
    print(f"### {table.name}\n")
    print("| 컬럼 | 타입 | NULL | 기본값 | 설명 |\n|---|---|---|---|---|")
    for c in table.columns:
        if c.name in AUDIT:
            continue
        key = "PK" if c.primary_key else ("FK" if c.foreign_keys else "")
        name = f"`{c.name}`" + (f" {key}" if key else "")
        typ = c.type.compile(dialect).replace(
            "TIMESTAMP WITH TIME ZONE", "timestamptz"
        )
        print(
            f"| {name} | {typ} | {'Y' if c.nullable else 'N'} | {default(c)} | {notes.get(c.name) or COMMON.get(c.name, '')} |"
        )
    audit = [c.name for c in table.columns if c.name in AUDIT]
    if audit:
        print(f"\n감사 컬럼: {', '.join(f'`{a}`' for a in audit)}\n")
    extra = []
    for con in sorted(table.constraints, key=lambda x: str(x.name or "")):
        kind = type(con).__name__
        if kind == "UniqueConstraint":
            extra.append(
                f"- UNIQUE `{con.name}` ({', '.join(c.name for c in con.columns)})"
            )
        elif kind == "ForeignKeyConstraint":
            extra.append(
                f"- FK `{', '.join(c.name for c in con.columns)}` → `{con.referred_table.name}` (ON DELETE {con.ondelete or 'NO ACTION'})"
            )
        elif kind == "CheckConstraint" and " IN (" not in str(con.sqltext):
            extra.append(f"- CHECK `{con.name}`: `{con.sqltext}`")
    for index in sorted(table.indexes, key=lambda x: str(x.name)):
        cols = ", ".join(str(e).split(".")[-1] for e in index.expressions)
        where = index.dialect_options["postgresql"].get("where")
        extra.append(
            f"- INDEX `{index.name}` ({cols})"
            + (f" WHERE {where}" if where is not None else "")
        )
    if extra:
        print("\n".join(extra))
    print()
