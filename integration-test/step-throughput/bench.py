"""Run only via run.sh, on its private Docker network and disposable DB."""

import asyncio
import collections
import json
import logging
import os
import sys
import time
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import event

from executor_service.application.commands import (
    CreateOperationCommand,
    FinalizeExecutionCommand,
    StepSpec,
    SubmitExecutionCommand,
)
from executor_service.container import ApplicationContainer
from executor_service.domain.enums import (
    ExecutionStatus,
    OperationMode,
    RuntimePool,
    RuntimeTargetStatus,
    StepStatus,
    TriggerType,
)
from executor_service.infrastructure.db.migrations import upgrade_database
from executor_service.infrastructure.db.models import RuntimeTargetORM
from executor_service.infrastructure.jupyter.transport import (
    JupyterHttpTransport,
)
from executor_service.settings import Settings
from tests.runtime_credentials import runtime_credential_fields

logging.basicConfig(level=logging.ERROR)


async def main():
    token = os.environ["TEST_TOKEN"]
    settings = Settings()
    if (
        not token
        or settings.database_dsn
        != f"postgresql+psycopg://postgres:{token}@pg/postgres"
        or settings.redis_dsn != "redis://redis:6379/0"
        or str(settings.storage_root) != "/tmp/bench"
    ):
        raise RuntimeError("Use run.sh with a disposable database.")
    c = ApplicationContainer(settings)
    try:
        await benchmark(c, int(sys.argv[1]), token)
    finally:
        await c.engine.dispose()
        await c.redis.aclose()
    if "smoke" in sys.argv[2:]:
        from scripts import jupyter_multi_smoke

        await jupyter_multi_smoke.main()


async def benchmark(c: ApplicationContainer, rounds: int, token: str) -> None:
    await upgrade_database(c.engine, c.settings)
    await c.maintenance.initialize()
    async with c.session_factory() as db, db.begin():
        db.add(
            RuntimeTargetORM(
                name="bench",
                connection_config={"endpoint": "http://lab:8888"},
                **runtime_credential_fields(token),
                pool=RuntimePool.INTERACTIVE,
                status=RuntimeTargetStatus.ACTIVE,
                max_concurrent_executions=12,
                supported_profiles=["default"],
                enabled=True,
            )
        )
    counts = collections.Counter()
    event.listen(
        c.engine.sync_engine,
        "before_cursor_execute",
        lambda *a: counts.update(["sql"]),
    )
    event.listen(
        c.engine.sync_engine, "begin", lambda *a: counts.update(["tx"])
    )
    orig = JupyterHttpTransport.request

    async def rec(self, *a, **kw):
        counts.update(["http"])
        return await orig(self, *a, **kw)

    svc = c.execution_service

    async def runner(e):
        await c.execution_worker._runner.run(e.id)

    async def submit(i):
        e = await svc.submit(
            SubmitExecutionCommand(
                str(uuid4()),
                OperationMode.MULTI,
                TriggerType.INTERACTIVE,
                "default",
                f"tester{i}",
                None,
                None,
                "bench",
                operation_wait_timeout_seconds=600,
                steps=(
                    StepSpec(
                        0,
                        "import pandas as pd, numpy as np\ndf = pd.DataFrame({'k':np.arange(100000)%100,'v':np.arange(100000)})",
                    ),
                ),
            )
        )
        await runner(e)
        return await check(e)

    async def check(e):
        x = await svc.get(e.id)
        assert x.status == ExecutionStatus.WAITING_FOR_OPERATION and all(
            s.status == StepStatus.SUCCEEDED for s in x.steps
        ), (x.status, x.error_message, [s.status for s in x.steps])
        return x

    body = ['a = df.groupby("k").v.sum()\nassert a.sum()==4999950000'] * 19 + [
        'a = df.groupby("k").v.sum()\nassert a.sum()==4999950000\nprint(int(a.sum()))'
    ]

    async def prepare(e, kind):
        codes = {
            "one": ["\n".join(body)],
            "pass": ["pass"] * 20,
            "twenty": body,
            "five": body[-5:],
        }[kind]
        return await svc.create_operation(
            CreateOperationCommand(
                e.id,
                str(uuid4()),
                e.version,
                tuple(
                    StepSpec(len(e.steps) + j, x) for j, x in enumerate(codes)
                ),
            )
        )

    async def measure(es, k, r):
        batch = await asyncio.gather(*(prepare(e, k) for e in es))
        counts.clear()
        t = time.perf_counter()
        cpu = time.process_time()
        await asyncio.gather(*(runner(e) for e in batch))
        data = dict(
            k=k,
            r=r,
            n=len(es),
            seconds=round(time.perf_counter() - t, 5),
            cpu=round(time.process_time() - cpu, 5),
            **counts,
        )
        es = await asyncio.gather(*(check(e) for e in batch))
        print(json.dumps(data), flush=True)
        return es

    async def finish(e):
        await svc.finalize_execution(
            FinalizeExecutionCommand(e.id, str(uuid4()), e.version)
        )
        await runner(e)
        x = await svc.get(e.id)
        assert x.status == ExecutionStatus.SUCCEEDED, x.status
        assert x.notebook_path is not None
        doc = await c.runtime_storage.read_notebook(
            x.runtime_type,
            x.runtime_target_id,
            x.notebook_path,
            runtime_pool=x.runtime_pool,
        )
        cells = doc["cells"]
        assert isinstance(cells, list) and len(cells) == len(e.steps)
        for cell in cells:
            if "print(int(a.sum()))" in str(cell["source"]):
                assert "4999950000" in str(cell["outputs"])

    with patch.object(JupyterHttpTransport, "request", rec):
        if "concurrent" not in sys.argv[2:]:
            es = [await submit(0)]
            es = await measure(es, "five", -1)
            for r in range(rounds):
                for k in (
                    ["pass", "one", "twenty"]
                    if r % 2 == 0
                    else ["twenty", "one", "pass"]
                ):
                    es = await measure(es, k, r)
            await finish(es[0])
        es = await asyncio.gather(*(submit(i + 1) for i in range(4)))
        for r in range(-1, rounds):
            es = await measure(es, "five", r)
        await asyncio.gather(*(finish(e) for e in es))


if __name__ == "__main__":
    asyncio.run(main())
