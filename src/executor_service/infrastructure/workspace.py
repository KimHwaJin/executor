"""Runtime-owned workspace paths and Notebook document materialization."""

import re
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

import nbformat
from nbformat import NotebookNode
from nbformat.v4.nbbase import random_cell_id

from executor_service.domain.enums import RuntimeType
from executor_service.domain.tenants import user_storage_path

SAFE_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")


class WorkspacePathError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ExecutionWorkspace:
    runtime_relative_path: str
    owner_path: str
    notebook_path: str
    reports_path: str
    artifacts_path: str
    manifest_path: str
    runtime_type: RuntimeType = RuntimeType.JUPYTER


class WorkspaceOwner(Protocol):
    """What places an Execution's folder: the domain object or its row."""

    @property
    def id(self) -> UUID: ...
    @property
    def tenant_id(self) -> str: ...
    @property
    def user_id(self) -> str: ...
    @property
    def project_id(self) -> str | None: ...
    @property
    def session_id(self) -> str | None: ...
    @property
    def runtime_type(self) -> RuntimeType: ...


class WorkspaceManager:
    """Build safe Runtime-relative paths without touching an Executor filesystem."""

    def plan(self, execution: WorkspaceOwner) -> ExecutionWorkspace:
        owner_path = user_storage_path(
            _segment(execution.tenant_id, "tenant_id"),
            _segment(execution.user_id, "user_id"),
        )
        relative = "/".join(
            (
                owner_path,
                "projects",
                _segment(execution.project_id or "unscoped", "project_id"),
                "sessions",
                _segment(execution.session_id or "unscoped", "session_id"),
                "executions",
                str(execution.id),
            )
        )
        return ExecutionWorkspace(
            runtime_relative_path=relative,
            owner_path=owner_path,
            notebook_path=f"{relative}/notebooks/execution.ipynb",
            reports_path=f"{relative}/reports",
            artifacts_path=f"{relative}/artifacts",
            manifest_path=f"{relative}/artifacts/manifest.jsonl",
            runtime_type=execution.runtime_type,
        )

    def notebook_document(
        self,
        workspace: ExecutionWorkspace,
        runtime_profile: str,
        cells: list[str],
        outputs: list[list[dict[str, object]]],
        execution_counts: list[int | None],
    ) -> dict[str, Any]:
        notebook = nbformat.v4.new_notebook(
            metadata={
                "executor": {"workspace": workspace.runtime_relative_path},
                "kernelspec": {
                    "name": runtime_profile,
                    "display_name": runtime_profile,
                },
            }
        )
        # ``new_code_cell`` validates each cell on nbformat's slow path,
        # which costs more than everything else here once a session has
        # a few hundred Steps. The whole notebook is validated once below.
        notebook.cells = [
            NotebookNode(
                id=random_cell_id(),
                cell_type="code",
                metadata=NotebookNode(),
                execution_count=execution_counts[index],
                source=code,
                outputs=[nbformat.from_dict(output) for output in output_list],
            )
            for index, (code, output_list) in enumerate(
                zip(cells, outputs, strict=True)
            )
        ]
        nbformat.validate(notebook)
        return notebook


def _segment(value: str, label: str) -> str:
    if not SAFE_SEGMENT.fullmatch(value):
        raise WorkspacePathError(
            f"{label} contains characters that are unsafe for a Runtime path."
        )
    return value
