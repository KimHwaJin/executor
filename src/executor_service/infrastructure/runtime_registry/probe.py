"""Runtime Target health and resource probing."""

import logging
from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from executor_service.application.runtime_targets import RuntimeTargetView
from executor_service.domain.enums import RuntimeTargetStatus
from executor_service.domain.models import utc_now
from executor_service.domain.runtime import RuntimeResourceObservation
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.runtime_adapters import (
    RuntimeAdapterRegistry,
)
from executor_service.infrastructure.runtime_diagnostics import (
    failure_message,
    redact_message,
)
from executor_service.infrastructure.runtime_registry.credentials import (
    RuntimeCredentialCipher,
)
from executor_service.infrastructure.runtime_registry.mappers import (
    as_float,
    as_int,
    resource_source,
    runtime_target_view,
)
from executor_service.infrastructure.runtime_registry.targets import (
    required_target,
)
from executor_service.settings import Settings

logger = logging.getLogger(__name__)

_MAX_PERSISTED_ERROR_LENGTH = 500
_MAX_REPORTED_PROFILES = 20
_MAX_PROFILE_LENGTH = 64


class RuntimeTargetProber:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        credentials: RuntimeCredentialCipher,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._credentials = credentials
        self._driver_factory = RuntimeAdapterRegistry(settings)

    async def probe(
        self,
        target_id: UUID,
        *,
        actor_client: str | None = None,
        actor_id: str | None = None,
    ) -> RuntimeTargetView:
        generation = uuid4()
        async with self._session_factory() as session, session.begin():
            target = await required_target(session, target_id, lock=True)
            if target.enabled:
                target.probe_generation = generation
            last_check = target.last_health_check_at
            credential = self._credentials.resolve(
                target.credential_ref, target.credential_ciphertext
            )
            enabled = target.enabled
            observed_config = target.connection_config
            observed_credential = target.credential_ciphertext
            observed_pool = target.pool

        if not enabled:
            return await self._view(target_id)

        driver = self._driver_factory.create(
            target.runtime_type, target.connection_config, credential
        )
        profiles: list[str] = []
        active_session_count: int | None = None
        error: str | None = None
        resource: RuntimeResourceObservation | None = None
        resource_error: str | None = None
        status_requested_at = utc_now()
        try:
            status = await driver.status()
        except Exception as exc:
            error = _probe_failure("RUNTIME_STATUS_UNAVAILABLE", exc)
        if error is None:
            raw_session_count = status.get("active_session_count")
            if type(raw_session_count) is not int or raw_session_count < 0:
                error = _bounded_error(
                    "RUNTIME_STATUS_INVALID",
                    "Runtime Target did not return a non-negative "
                    "active_session_count.",
                )
            else:
                active_session_count = raw_session_count
        if error is None:
            try:
                reported_profiles = await driver.supported_profiles()
            except Exception as exc:
                error = _probe_failure("RUNTIME_PROFILES_UNAVAILABLE", exc)
            else:
                allowed_profiles = set(
                    self._driver_factory.adapter(
                        target.runtime_type
                    ).allowed_profiles()
                )
                profiles = [
                    profile
                    for profile in reported_profiles
                    if profile in allowed_profiles
                ]
                if not profiles:
                    error = _bounded_error(
                        "RUNTIME_PROFILE_MISMATCH",
                        "Runtime Target supports none of the configured "
                        "profiles; "
                        f"allowed={_profile_list(allowed_profiles)} "
                        f"reported={_profile_list(reported_profiles)}.",
                    )
        # Executor time from before the request: the Runtime's clock may
        # differ, and a kernel started after this instant may be missing
        # from the observation.
        resource_requested_at = utc_now()
        if error is None:
            try:
                resource = await driver.resource_status()
            except Exception as exc:
                resource_error = _probe_failure(
                    "RUNTIME_RESOURCE_UNAVAILABLE", exc
                )
                logger.warning(
                    "Runtime Target resource probe failed runtime_target_id=%s"
                    " runtime_probe_error=%s",
                    target_id,
                    resource_error,
                )
        else:
            resource_error = _bounded_error(
                "RUNTIME_RESOURCE_SKIPPED",
                "Resource probe skipped because health probe failed.",
            )
            logger.warning(
                "Runtime Target health probe failed runtime_target_id=%s"
                " runtime_probe_error=%s",
                target_id,
                error,
            )
        await driver.close()

        async with self._session_factory() as session, session.begin():
            target = await required_target(session, target_id, lock=True)
            if (
                target.probe_generation != generation
                or target.last_health_check_at != last_check
                or target.connection_config != observed_config
                or target.credential_ciphertext != observed_credential
                or target.pool != observed_pool
            ):
                # A response from the previous endpoint/credential must not
                # validate the newly configured Target.
                return await runtime_target_view(
                    session, target, self._settings
                )
            if target.enabled:
                checked_at = utc_now()
                if error is None:
                    if target.status != RuntimeTargetStatus.DRAINING:
                        target.status = RuntimeTargetStatus.ACTIVE
                    target.supported_profiles = profiles
                elif target.status != RuntimeTargetStatus.DRAINING:
                    target.status = RuntimeTargetStatus.OFFLINE
                target.last_health_check_at = checked_at
                target.last_health_error = error
                if error is None and active_session_count is not None:
                    target.active_session_count = active_session_count
                    target.session_count_observed_at = status_requested_at
                target.resource_last_check_at = utc_now()
                target.resource_last_error = resource_error
                if resource is not None:
                    _apply_resource_observation(
                        target, resource, resource_requested_at
                    )
                target.updated_at = utc_now()
                if actor_client is not None:
                    target.updated_by_client = actor_client
                    target.updated_by = actor_id
            view = await runtime_target_view(session, target, self._settings)
            if (
                view.session_count_fresh
                and view.active_session_count is not None
                and view.active_session_count > view.active_execution_count
            ):
                logger.warning(
                    "Runtime session count exceeds durable reservations"
                    " runtime_target_id=%s active_execution_count=%s"
                    " active_session_count=%s",
                    view.id,
                    view.active_execution_count,
                    view.active_session_count,
                )
            return view

    async def _view(self, target_id: UUID) -> RuntimeTargetView:
        async with self._session_factory() as session:
            target = await required_target(session, target_id)
            return await runtime_target_view(
                session,
                target,
                self._settings,
            )


def _probe_failure(code: str, error: BaseException) -> str:
    return _bounded_error(code, failure_message(error))


def _bounded_error(code: str, message: str) -> str:
    normalized = " ".join(message.split())
    return f"{code}: {normalized}"[:_MAX_PERSISTED_ERROR_LENGTH]


def _profile_list(profiles: object) -> str:
    if not isinstance(profiles, (list, tuple, set, frozenset)):
        return "[invalid]"
    values = sorted(
        redact_message(str(profile))[:_MAX_PROFILE_LENGTH]
        for profile in profiles
    )
    visible = values[:_MAX_REPORTED_PROFILES]
    if len(values) > len(visible):
        visible.append(f"...+{len(values) - len(visible)}")
    return f"[{','.join(visible)}]"


def _apply_resource_observation(
    target: RuntimeTargetORM,
    resource: RuntimeResourceObservation,
    observed_at: datetime,
) -> None:
    target.resource_observed_at = observed_at
    target.resource_source = resource_source(resource)
    target.resource_estimated = bool(
        resource.cpu.estimated or resource.memory.estimated
    )
    target.resource_process_count = resource.process_count
    target.cpu_used_cores = as_float(resource.cpu.used)
    target.cpu_capacity_cores = as_float(resource.cpu.capacity)
    target.cpu_utilization = resource.cpu.utilization
    target.memory_used_bytes = as_int(resource.memory.used)
    target.memory_capacity_bytes = as_int(resource.memory.capacity)
    target.memory_utilization = resource.memory.utilization
    target.resource_errors = list(resource.cpu.errors + resource.memory.errors)
