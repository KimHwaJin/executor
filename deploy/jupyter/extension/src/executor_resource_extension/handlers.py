from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from typing import Any

from jupyter_server.auth.decorator import (  # ty: ignore[unresolved-import]
    authorized,
    ws_authenticated,
)
from jupyter_server.base.handlers import (  # ty: ignore[unresolved-import]
    APIHandler,
    JupyterHandler,
)
from jupyter_server.base.websocket import (  # ty: ignore[unresolved-import]
    WebSocketMixin,
)
from tornado import web  # ty: ignore[unresolved-import]
from tornado.websocket import (  # ty: ignore[unresolved-import]
    WebSocketClosedError,
    WebSocketHandler,
)

from executor_resource_extension.collector import ResourceCollector
from executor_resource_extension.executions import (
    ExecutionJournals,
    JournalBusyError,
    JournalNotFoundError,
    KernelInstanceChangedError,
    KernelNotFoundError,
)
from executor_resource_extension.file_download import (
    FileChangedError,
    FileRangeError,
    OpenedFileDownload,
    open_download,
)
from executor_resource_extension.kernel_reservations import (
    ReservationExpiredError,
)
from executor_resource_extension.kernel_usage import (
    kernel_pid,
    kernel_usages,
)
from executor_resource_extension.storage import (
    RuntimeStorage,
    StoragePathError,
)


class ResourceStatusHandler(APIHandler):
    @web.authenticated
    def get(self) -> None:
        collector: ResourceCollector = self.settings[
            "executor_resource_collector"
        ]
        self.set_header("Cache-Control", "no-store")
        self.finish(collector.collect())

    def write_error(self, status_code: int, **kwargs: Any) -> None:
        self.set_header("Content-Type", "application/json")
        self.finish(
            {
                "status": status_code,
                "message": "Resource status collection failed.",
            }
        )


class KernelReserveHandler(APIHandler):
    auth_resource = "kernels"

    @web.authenticated
    @authorized(action="execute", resource="kernels")
    async def post(self) -> None:
        self.set_status(201)
        self.finish(
            {"id": self.settings["executor_kernel_reservations"].reserve()}
        )


class ReservedKernelHandler(APIHandler):
    auth_resource = "kernels"

    @web.authenticated
    @authorized(action="execute", resource="kernels")
    async def put(self, kernel_id: str) -> None:
        payload = self.get_json_body()
        if not isinstance(payload, dict) or not all(
            isinstance(payload.get(field), str) and payload[field]
            for field in ("name", "path")
        ):
            raise web.HTTPError(
                400, reason="Kernel name and workspace are required."
            )
        try:
            await self.settings["executor_kernel_reservations"].start(
                self.kernel_manager,
                kernel_id,
                payload["name"],
                payload["path"],
            )
        except ReservationExpiredError:
            self.set_status(404)
            self.finish({"code": "kernel_reservation_expired"})
            return
        self.finish({"id": kernel_id})

    @web.authenticated
    @authorized(action="write", resource="kernels")
    async def delete(self, kernel_id: str) -> None:
        await self.settings["executor_kernel_reservations"].delete(
            self.kernel_manager, kernel_id
        )
        self.set_status(204)
        self.finish()


class KernelUsageHandler(APIHandler):
    """Memory and CPU of every running kernel, read on request only."""

    @web.authenticated
    async def get(self) -> None:
        manager = self.kernel_manager
        kernels = {
            kernel_id: manager.get_kernel(kernel_id)
            for kernel_id in manager.list_kernel_ids()
        }
        usages = await asyncio.to_thread(
            kernel_usages,
            {
                kernel_id: kernel_pid(kernel)
                for kernel_id, kernel in kernels.items()
            },
        )
        self.set_header("Cache-Control", "no-store")
        self.finish(
            {
                "schema_version": "1.0",
                "kernels": [
                    {
                        "kernel_id": kernel_id,
                        "execution_state": getattr(
                            kernel, "execution_state", None
                        ),
                        **usages[kernel_id],
                    }
                    for kernel_id, kernel in kernels.items()
                ],
                "observed_at": datetime.now(UTC).isoformat(),
            }
        )


class ExecutionStartHandler(APIHandler):
    @web.authenticated
    async def post(self, kernel_id: str) -> None:
        journals: ExecutionJournals = self.settings["executor_journals"]
        payload = self.get_json_body()
        if not isinstance(payload, dict):
            raise web.HTTPError(400, reason="JSON object body is required.")
        try:
            request_id = str(payload["request_id"])
            expected = payload.get("expected_instance_id")
            if expected is not None and not isinstance(expected, str):
                raise ValueError("expected_instance_id must be a string.")
            created = await journals.start(
                self.kernel_manager,
                kernel_id,
                request_id,
                str(payload["code"]),
                expected,
            )
        except (KeyError, ValueError) as exc:
            raise web.HTTPError(
                422, reason="request_id and code are required."
            ) from exc
        except KernelNotFoundError as exc:
            raise web.HTTPError(404, reason="Kernel was not found.") from exc
        except KernelInstanceChangedError:
            # The kernel restarted: the state earlier Steps built is gone.
            self.set_status(409)
            self.finish({"code": "kernel_instance_changed"})
            return
        try:
            # The first answer and every resent one name the same process.
            instance_id = journals.instance_id(kernel_id, request_id)
        except JournalNotFoundError as exc:
            raise web.HTTPError(404, reason="Journal was not found.") from exc
        self.set_status(201 if created else 200)
        self.finish({"created": created, "instance_id": instance_id})


class ExecutionJournalHandler(APIHandler):
    @web.authenticated
    def delete(self, kernel_id: str, request_id: str) -> None:
        journals: ExecutionJournals = self.settings["executor_journals"]
        try:
            journals.delete(kernel_id, request_id)
        except ValueError as exc:
            raise web.HTTPError(422, reason="Invalid request_id.") from exc
        except JournalNotFoundError as exc:
            raise web.HTTPError(404, reason="Journal was not found.") from exc
        except JournalBusyError as exc:
            raise web.HTTPError(
                409, reason="Execution is still running."
            ) from exc
        self.set_status(204)
        self.finish()


class ExecutionStreamHandler(WebSocketMixin, WebSocketHandler, JupyterHandler):
    """Push journal entries after ?after=N; reconnecting loses nothing."""

    auth_resource = "kernels"

    def set_default_headers(self) -> None:
        """JupyterHandler's HTTP headers do not apply to WebSockets."""

    @ws_authenticated
    async def get(self, kernel_id: str, request_id: str) -> None:
        journals: ExecutionJournals = self.settings["executor_journals"]
        try:
            after = int(self.get_argument("after", "0"))
            self._entries = journals.follow(kernel_id, request_id, after)
            first = await anext(self._entries)
        except OSError as exc:
            raise web.HTTPError(
                503, reason="Journal storage is unavailable."
            ) from exc
        except ValueError as exc:
            raise web.HTTPError(422, reason="Invalid stream request.") from exc
        except JournalNotFoundError as exc:
            raise web.HTTPError(404, reason="Journal was not found.") from exc
        self._first = first
        await super().get(kernel_id, request_id)

    def open(self, kernel_id: str, request_id: str) -> None:  # type: ignore[override]
        super().open()
        self._push = asyncio.create_task(self._send_entries())

    async def _send_entries(self) -> None:
        try:
            await self.write_message(json.dumps(self._first))
            async for entry in self._entries:
                await self.write_message(json.dumps(entry))
        except WebSocketClosedError:
            return
        except OSError:
            # Reconnect at the last delivered sequence when storage recovers.
            self.close(code=1011, reason="Journal storage is unavailable.")
            return
        finally:
            await self._entries.aclose()
        self.close()

    def on_close(self) -> None:
        self._push.cancel()

    def on_message(self, message: str | bytes) -> None:
        """The stream is one-way; client messages are ignored."""


class StorageHandler(APIHandler):
    @property
    def storage(self) -> RuntimeStorage:
        return self.settings["executor_runtime_storage"]

    def payload(self) -> dict[str, Any]:
        payload = self.get_json_body()
        if not isinstance(payload, dict):
            raise web.HTTPError(400, reason="JSON object body is required.")
        return payload

    def write_storage_error(self, exc: Exception) -> None:
        if isinstance(
            exc, (StoragePathError, KeyError, TypeError, UnicodeDecodeError)
        ):
            raise web.HTTPError(422, reason=str(exc)) from exc
        if isinstance(exc, FileNotFoundError):
            raise web.HTTPError(
                404, reason="Runtime storage path was not found."
            ) from exc
        raise exc


class WorkspacePrepareHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            result = await asyncio.to_thread(
                self.storage.prepare_workspace,
                str(payload["workspace_path"]),
                str(payload["owner_path"]),
                payload["owner_uid"],
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class ArtifactSnapshotHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            workspace = str(payload["workspace_path"])
            if "manifest_start" in payload:
                start = payload["manifest_start"]
                if type(start) is not int:
                    raise StoragePathError(
                        "Manifest offset must be an integer."
                    )
                result = await asyncio.to_thread(
                    self.storage.snapshot_with_manifest, workspace, start
                )
            else:
                result = await asyncio.to_thread(
                    self.storage.snapshot, workspace
                )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class FileMetadataHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            result = await asyncio.to_thread(
                self.storage.file_metadata, str(self.payload()["path"])
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class FileContentHandler(StorageHandler):
    @web.authenticated
    async def get(self) -> None:
        download: OpenedFileDownload | None = None
        try:
            path = self.get_query_argument("path")
            # Retired query bounds must not silently become full downloads.
            if (
                "start" in self.request.arguments
                or "end" in self.request.arguments
            ):
                raise web.HTTPError(400, reason="Use the Range header.")
            download = await open_download(
                partial(self.storage.open_file, path),
                self.request.headers.get("Range"),
            )
            self.set_status(206 if download.partial else 200)
            self.set_header("Content-Type", "application/octet-stream")
            self.set_header("Content-Length", str(download.length))
            self.set_header("Cache-Control", "no-store")
            self.set_header("Accept-Ranges", "bytes")
            self.set_header("ETag", f'"{download.checksum_sha256}"')
            self.set_header("X-Checksum-SHA256", download.checksum_sha256)
            if download.partial:
                self.set_header(
                    "Content-Range",
                    f"bytes {download.start}-{download.end}/{download.size}",
                )
            while True:
                chunk = await asyncio.to_thread(download.read_chunk)
                if not chunk:
                    break
                self.write(chunk)
                await self.flush()
        except FileRangeError as exc:
            self.set_status(416)
            self.set_header("Accept-Ranges", "bytes")
            self.set_header("Content-Range", f"bytes */{exc.size}")
            self.finish({"message": str(exc)})
        except Exception as exc:
            if self._headers_written:
                # A JSON error or another file must never be appended to bytes
                # already sent as a download. Close the incomplete response.
                self.log.warning(
                    "Runtime file download interrupted: %s",
                    type(exc).__name__,
                )
                if self.request.connection is not None:
                    self.request.connection.close()
                return
            if isinstance(exc, FileChangedError):
                self.log.warning("Runtime file download setup failed: %s", exc)
                raise web.HTTPError(
                    409,
                    reason="File changed during download; retry after saving.",
                ) from exc
            self.write_storage_error(exc)
        finally:
            if download is not None:
                await asyncio.to_thread(download.close)


class ManifestReadHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            result = await asyncio.to_thread(
                self.storage.read_manifest,
                str(payload["workspace_path"]),
                int(payload.get("start", 0)),
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class NotebookPrepareHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            result = await asyncio.to_thread(
                self.storage.prepare_notebook,
                workspace_path=str(payload["workspace_path"]),
                execution_id=str(payload["execution_id"]),
                runtime_profile=str(payload["runtime_profile"]),
                cells=payload["cells"],
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class NotebookReadHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            result = await asyncio.to_thread(
                self.storage.read_notebook,
                str(self.payload()["notebook_path"]),
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class FileWriteHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            result = await asyncio.to_thread(
                self.storage.write_text,
                str(payload["path"]),
                str(payload["content"]),
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class FileDeleteHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            result = await asyncio.to_thread(
                self.storage.delete_files, self.payload()["paths"]
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class WorkspaceDeleteHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            result = await asyncio.to_thread(
                self.storage.delete_workspace,
                str(self.payload()["workspace_path"]),
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)


class NotebookProjectHandler(StorageHandler):
    @web.authenticated
    async def post(self) -> None:
        try:
            payload = self.payload()
            result = await asyncio.to_thread(
                self.storage.project_notebook,
                notebook_path=str(payload["notebook_path"]),
                notebook=payload["notebook"],
            )
        except Exception as exc:
            self.write_storage_error(exc)
            return
        self.finish(result)
