"""Build a Runtime Driver for a stored Runtime Target."""

from executor_service.domain.runtime import RuntimeDriver, RuntimeDriverFactory
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.runtime_registry import (
    RuntimeTargetRegistry,
)


class RuntimeDriverProvider:
    """Builds a Runtime Driver after resolving its stored credential.

    Every caller that talks to a Target goes through here, so credential
    resolution lives in one place.
    """

    def __init__(
        self,
        registry: RuntimeTargetRegistry,
        driver_factory: RuntimeDriverFactory,
    ) -> None:
        self._registry = registry
        self._driver_factory = driver_factory

    def create(self, target: RuntimeTargetORM) -> RuntimeDriver:
        credential = self._registry.resolve_credential(
            target.credential_ref,
            target.credential_ciphertext,
        )
        return self._driver_factory.create(
            target.runtime_type,
            target.connection_config,
            credential,
        )
