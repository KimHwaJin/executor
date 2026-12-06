"""Jupyter kernel session lifecycle."""

import asyncio
from datetime import datetime
from uuid import UUID

from executor_service.domain.enums import RuntimeAbortStatus
from executor_service.domain.runtime import (
    RuntimeAbortResult,
    RuntimeConnectionFailedError,
    RuntimeDriverError,
    RuntimeKernelNotStartedError,
)
from executor_service.infrastructure.jupyter.transport import (
    JupyterHttpTransport,
)


def _reserved_id(value: str) -> bool:
    try:
        return UUID(value).version == 8
    except ValueError:
        return False


class JupyterSessionClient:
    def __init__(self, transport: JupyterHttpTransport) -> None:
        self._transport = transport

    async def reserve(self) -> str:
        response = await self._transport.request(
            "POST", "/executor/kernel-reservations"
        )
        try:
            kernel_id = str(UUID(response.json()["id"]))
            if not _reserved_id(kernel_id):
                raise ValueError("Invalid reserved kernel ID")
            return kernel_id
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeDriverError(
                "Invalid kernel reservation response."
            ) from exc

    async def start_reserved(
        self, session_id: str, profile: str, path: str
    ) -> None:
        try:
            response = await self._transport.request(
                "PUT",
                f"/executor/kernel-reservations/{session_id}",
                json={"name": profile, "path": path},
                allowed_statuses={404},
            )
        except RuntimeConnectionFailedError as exc:
            raise RuntimeKernelNotStartedError(
                "Could not connect to activate the kernel reservation."
            ) from exc
        if response.status_code == 404:
            try:
                body = response.json()
            except ValueError:
                body = None
            if (
                isinstance(body, dict)
                and body.get("code") == "kernel_reservation_expired"
            ):
                raise RuntimeKernelNotStartedError(
                    "Kernel reservation expired."
                )
            raise RuntimeDriverError(
                "Kernel activation returned an unrecognized 404."
            )

    async def start(self, profile: str, working_directory: str) -> str:
        response = await self._transport.request(
            "POST",
            "/api/kernels",
            json={"name": profile, "path": working_directory},
        )
        return str(response.json()["id"])

    async def interrupt(self, session_id: str) -> None:
        await self._transport.request(
            "POST",
            f"/api/kernels/{session_id}/interrupt",
            allowed_statuses={204, 404},
        )

    async def abort(
        self, session_id: str, timeout_seconds: float
    ) -> RuntimeAbortResult:
        try:
            interrupt = await self._transport.request(
                "POST",
                f"/api/kernels/{session_id}/interrupt",
                allowed_statuses={204, 404},
            )
            if interrupt.status_code == 404:
                return RuntimeAbortResult(
                    RuntimeAbortStatus.SESSION_MISSING,
                    "Runtime session disappeared before interruption.",
                )
            async with asyncio.timeout(timeout_seconds):
                while True:
                    response = await self._transport.request(
                        "GET",
                        f"/api/kernels/{session_id}",
                        allowed_statuses={200, 404},
                    )
                    if response.status_code == 404:
                        return RuntimeAbortResult(
                            RuntimeAbortStatus.SESSION_MISSING,
                            "Runtime session disappeared while confirming abort.",
                        )
                    try:
                        execution_state = response.json()["execution_state"]
                    except (KeyError, TypeError, ValueError) as exc:
                        raise RuntimeDriverError(
                            "Jupyter kernel status response is invalid."
                        ) from exc
                    if execution_state == "idle":
                        return RuntimeAbortResult(
                            RuntimeAbortStatus.IDLE_CONFIRMED
                        )
                    await asyncio.sleep(min(0.25, timeout_seconds / 10))
        except TimeoutError:
            return RuntimeAbortResult(
                RuntimeAbortStatus.FAILED,
                "Runtime did not confirm an idle session before the abort "
                "deadline.",
            )
        except RuntimeDriverError as exc:
            return RuntimeAbortResult(
                RuntimeAbortStatus.FAILED,
                str(exc)[:2000],
            )

    async def delete(self, session_id: str) -> None:
        await self._transport.request(
            "DELETE",
            f"/executor/kernel-reservations/{session_id}"
            if _reserved_id(session_id)
            else f"/api/kernels/{session_id}",
            allowed_statuses={204, 404},
        )

    async def last_activity(self, session_id: str) -> datetime | None:
        response = await self._transport.request(
            "GET",
            f"/api/kernels/{session_id}",
            allowed_statuses={200, 404},
        )
        if response.status_code == 404:
            return None
        try:
            # Jupyter writes UTC with a trailing Z.
            return datetime.fromisoformat(response.json()["last_activity"])
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeDriverError(
                "Jupyter kernel status response is invalid."
            ) from exc

    async def exists(self, session_id: str) -> bool:
        response = await self._transport.request(
            "GET",
            f"/api/kernels/{session_id}",
            allowed_statuses={200, 404},
        )
        return response.status_code == 200

    async def list_ids(self) -> frozenset[str]:
        """Every kernel the server runs now, in one request."""
        response = await self._transport.request("GET", "/api/kernels")
        try:
            kernels = response.json()
            if not isinstance(kernels, list) or not all(
                isinstance(kernel, dict)
                and isinstance(kernel.get("id"), str)
                and kernel["id"].strip()
                for kernel in kernels
            ):
                raise ValueError("Expected a list of kernel IDs.")
            return frozenset(kernel["id"] for kernel in kernels)
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeDriverError(
                "Jupyter kernel list response is invalid."
            ) from exc
