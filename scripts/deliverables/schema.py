"""Build the physical ERD and the table definitions (workbook, Markdown) from the ORM models.

Run from the repository root:
    uv run --with openpyxl python scripts/deliverables/schema.py
Outputs go to docs/deliverables/. Do not edit them by hand; change the models
(and column_descriptions.py) and run this again.
"""

from pathlib import Path

from column_descriptions import AUDIT, COMMON, DESC, TABLES
from drawio import Diagram
from openpyxl import Workbook
from openpyxl.styles import Font
from sheets import lay_out, write_grid
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    Table,
    UniqueConstraint,
)
from sqlalchemy.dialects import postgresql

import executor_service.infrastructure.db.models  # noqa: F401
from executor_service.infrastructure.db.base import Base

OUT = Path("docs/deliverables")
DIALECT = postgresql.dialect()

AREA_KIND = {
    "실행 요청": "service",
    "실행 시도": "caller",
    "인계": "note",
    "결과": "runtime",
    "이벤트": "store",
    "Runtime": "platform",
    "운영": "warn",
    "멱등": "plain",
}
# Physical ERD columns, left to right; tables stack top to bottom.
ERD_COLUMNS = [
    [
        "runtime_targets",
        "runtime_target_purges",
        "command_receipts",
        "event_retention_lease",
        "runtime_user_ids",
    ],
    [
        "maintenance_runs",
        "maintenance_run_targets",
        "executor_maintenance",
        "execution_retries",
        "execution_handovers",
        "execution_event_sequences",
        "purged_stream_tenants",
    ],
    ["executions"],
    ["execution_operations", "execution_attempts", "execution_diagnostics"],
    ["execution_steps", "execution_step_attempts", "execution_step_runs"],
    ["execution_events", "outbox_events", "execution_artifacts"],
]
TABLE_WIDTH, COLUMN_GAP, ROW_GAP, ROW_HEIGHT, TOP = 330, 110, 50, 18, 90


def sql_type(column) -> str:
    return column.type.compile(DIALECT).replace(
        "TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ"
    )


def default(column) -> str:
    if column.server_default is not None:
        return str(column.server_default.arg)
    if column.default is not None:
        arg = column.default.arg
        if callable(arg):
            return "앱 생성"
        return str(arg.value if hasattr(arg, "value") else arg)
    return ""


def describe(table: Table, column) -> str:
    if column.name in AUDIT:
        return AUDIT_DESC[column.name]
    text = DESC.get(table.name, {}).get(column.name) or COMMON.get(column.name)
    if not text:
        raise SystemExit(
            f"column_descriptions.py에 {table.name}.{column.name} 설명이 없다"
        )
    return text


AUDIT_DESC = {
    "created_by_client": "행을 만든 호출 클라이언트",
    "created_by": "행을 만든 사용자",
    "updated_by_client": "마지막으로 고친 호출 클라이언트",
    "updated_by": "마지막으로 고친 사용자",
    "created_at": "생성 시각",
    "updated_at": "마지막 변경 시각",
}


def key_marks(table: Table, column) -> str:
    unique = {
        c.name
        for con in table.constraints
        if isinstance(con, UniqueConstraint)
        for c in con.columns
    }
    marks = [
        m
        for m, on in (
            ("PK", column.primary_key),
            ("FK", bool(column.foreign_keys)),
            ("UK", column.name in unique),
        )
        if on
    ]
    return ",".join(marks)


def physical_erd(tables: dict[str, Table]) -> None:
    missing = set(tables) - {name for column in ERD_COLUMNS for name in column}
    if missing:
        raise SystemExit(f"ERD_COLUMNS에 없는 테이블: {sorted(missing)}")
    diagram = Diagram("물리 ERD", 2800, 1600)
    rows: dict[tuple[str, str], str] = {}
    place: dict[str, float] = {}
    middle: dict[tuple[str, str], float] = {}
    for index, names in enumerate(ERD_COLUMNS):
        x, y = 40 + index * (TABLE_WIDTH + COLUMN_GAP), TOP
        for name in names:
            place[name] = x
            table = tables[name]
            columns = list(table.columns)
            labels = [
                f"{key_marks(table, c) or '&nbsp;&nbsp;'}&nbsp; <b>{c.name}</b> "
                f"<font color='#666666'>{sql_type(c)}{'' if c.nullable else ' NN'}</font>"
                for c in columns
            ]
            cells = diagram.table(
                f"{name} ({TABLES[name][0]})",
                labels,
                x,
                y,
                TABLE_WIDTH,
                AREA_KIND[TABLES[name][1]],
                ROW_HEIGHT,
            )
            for position, column in enumerate(columns):
                rows[name, column.name] = cells[position]
                middle[name, column.name] = (
                    y + 26 + ROW_HEIGHT * (position + 0.5)
                )
            y += 26 + ROW_HEIGHT * len(labels) + ROW_GAP
    # A foreign key to a table more than one column away would cut across the
    # tables between them, so it travels along a lane above the tables instead.
    lanes: dict[str, float] = {}
    for table in tables.values():
        for constraint in sorted(
            table.foreign_key_constraints, key=lambda c: str(c.name)
        ):
            column = next(iter(constraint.columns))
            target = next(iter(constraint.elements)).column
            style = (
                "endFill=0;startFill=0;strokeColor=#555555;startArrow=ERzeroToMany;"
                f"endArrow={'ERzeroToOne' if column.nullable else 'ERmandOne'};"
            )
            source_x, target_x = place[table.name], place[target.table.name]
            if abs(source_x - target_x) <= TABLE_WIDTH + COLUMN_GAP:
                diagram.edge(
                    rows[table.name, column.name],
                    rows[target.table.name, target.name],
                    style="edgeStyle=entityRelationEdgeStyle;" + style,
                )
                continue
            lane = lanes.setdefault(
                target.table.name, TOP - 20 - 12 * len(lanes)
            )
            diagram.edge(
                rows[table.name, column.name],
                rows[target.table.name, target.name],
                style="exitX=0;exitY=0.5;entryX=1;entryY=0.5;" + style,
                points=[
                    (source_x - 30, middle[table.name, column.name]),
                    (source_x - 30, lane),
                    (target_x + TABLE_WIDTH + 30, lane),
                    (
                        target_x + TABLE_WIDTH + 30,
                        middle[target.table.name, target.name],
                    ),
                ],
            )
    legend_y = TOP
    for area, kind in AREA_KIND.items():
        diagram.node(
            area, 40 + 6 * (TABLE_WIDTH + COLUMN_GAP), legend_y, 120, 26, kind
        )
        legend_y += 34
    diagram.save(OUT / "diagrams" / "05-물리-ERD.drawio")


def constraint_rows(table: Table) -> list[list[str]]:
    result: list[list[str]] = []
    for con in sorted(table.constraints, key=lambda c: str(c.name or "")):
        name = str(con.name)
        if isinstance(con, UniqueConstraint):
            columns = ", ".join(c.name for c in con.columns)
            result.append(["UNIQUE", name, columns, ""])
        elif isinstance(con, ForeignKeyConstraint):
            result.append(
                [
                    "FK",
                    name,
                    ", ".join(c.name for c in con.columns),
                    f"→ {con.referred_table.name} (ON DELETE {con.ondelete or 'NO ACTION'})",
                ]
            )
        elif isinstance(con, CheckConstraint):
            result.append(["CHECK", name, "", str(con.sqltext)])
    for index in sorted(table.indexes, key=lambda i: str(i.name)):
        columns = ", ".join(str(e).split(".")[-1] for e in index.expressions)
        where = index.dialect_options["postgresql"].get("where")
        result.append(
            [
                "UNIQUE INDEX" if index.unique else "INDEX",
                str(index.name),
                columns,
                f"WHERE {where}" if where is not None else "",
            ]
        )
    return result


def table_workbook(tables: dict[str, Table], revision: str) -> None:
    book = Workbook()
    summary = book.active
    summary.title = "테이블 목록"
    summary["A1"] = "Executor Table 정의서"
    summary["A1"].font = Font(bold=True, size=14)
    summary["A2"] = (
        f"DBMS: PostgreSQL / 스키마 리비전(Alembic): {revision} / Vector DB: 사용하지 않음"
    )
    ordered = [name for name in TABLES if name in tables]
    write_grid(
        summary,
        4,
        [
            "No",
            "테이블 ID",
            "테이블명",
            "업무 영역",
            "1건이 뜻하는 것",
            "컬럼 수",
            "정리 정책",
        ],
        [
            [
                i,
                name,
                *TABLES[name][:3],
                len(tables[name].columns),
                TABLES[name][3],
            ]
            for i, name in enumerate(ordered, start=1)
        ],
    )
    lay_out(summary, (5, 30, 18, 12, 44, 8, 16))
    for name in ordered:
        table = tables[name]
        sheet = book.create_sheet(name[:31])
        sheet["A1"] = f"{name} ({TABLES[name][0]})"
        sheet["A1"].font = Font(bold=True, size=13)
        sheet["A2"] = (
            f"{TABLES[name][1]} 영역. {TABLES[name][2]}. 정리 정책: {TABLES[name][3]}"
        )
        after = write_grid(
            sheet,
            4,
            ["No", "컬럼 ID", "타입", "NULL", "키", "기본값", "설명"],
            [
                [
                    i,
                    c.name,
                    sql_type(c),
                    "Y" if c.nullable else "N",
                    key_marks(table, c),
                    default(c),
                    describe(table, c),
                ]
                for i, c in enumerate(table.columns, start=1)
            ],
        )
        write_grid(
            sheet,
            after,
            ["No", "제약·인덱스 이름", "종류", "", "", "컬럼", "내용"],
            [
                [i, name_, kind, "", "", columns, detail]
                for i, (kind, name_, columns, detail) in enumerate(
                    constraint_rows(table), start=1
                )
            ],
        )
        lay_out(sheet, (5, 44, 24, 6, 8, 30, 70))
    other = book.create_sheet("부록 RDB 외 저장소")
    other["A1"] = "RDB 밖에 있지만 DB 행이 가리키거나 서비스가 주고받는 데이터"
    other["A1"].font = Font(bold=True, size=13)
    other["A2"] = "Vector DB는 사용하지 않는다."
    write_grid(
        other,
        4,
        ["No", "저장소", "위치 · 필드", "타입", "", "", "설명"],
        [[i, *row] for i, row in enumerate(OTHER_STORES, start=1)],
    )
    lay_out(other, (5, 22, 76, 14, 3, 3, 70))
    book.save(OUT / "dist" / "06-Table-정의서.xlsx")


def cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def grid(head: list[str], rows: list[list[object]]) -> str:
    lines = [
        "| " + " | ".join(head) + " |",
        "|" + "---|" * len(head),
        *("| " + " | ".join(cell(v) for v in row) + " |" for row in rows),
    ]
    return "\n".join(lines) + "\n"


def table_markdown(tables: dict[str, Table], revision: str) -> None:
    """The same content as the workbook, as one Markdown file."""
    ordered = [name for name in TABLES if name in tables]
    parts = [
        "# Table 정의서\n",
        "<!-- scripts/deliverables/schema.py가 만든다. 손으로 고치지 않는다. -->\n",
        grid(
            ["항목", "내용"],
            [
                ["시스템", "Executor (코드 실행 서비스)"],
                ["산출물", "6. Table 정의서"],
                ["DBMS", "PostgreSQL"],
                ["스키마 리비전(Alembic)", f"`{revision}`"],
                ["Vector DB", "사용하지 않음"],
            ],
        ),
        f"테이블 {len(ordered)}개의 컬럼, 제약, 인덱스를 ORM 모델에서 뽑았다. "
        "제출본은 같은 내용의 `dist/06-Table-정의서.xlsx`다.\n",
        "## 1. 테이블 목록\n",
        grid(
            [
                "No",
                "테이블 ID",
                "테이블명",
                "업무 영역",
                "1건이 뜻하는 것",
                "컬럼 수",
                "정리 정책",
            ],
            [
                [
                    i,
                    f"`{name}`",
                    *TABLES[name][:3],
                    len(tables[name].columns),
                    TABLES[name][3],
                ]
                for i, name in enumerate(ordered, start=1)
            ],
        ),
        "## 2. 테이블별 정의\n",
    ]
    for number, name in enumerate(ordered, start=1):
        table = tables[name]
        parts += [
            f"### 2.{number} {name} ({TABLES[name][0]})\n",
            f"{TABLES[name][1]} 영역. {TABLES[name][2]}. 정리 정책: {TABLES[name][3]}\n",
            grid(
                ["No", "컬럼 ID", "타입", "NULL", "키", "기본값", "설명"],
                [
                    [
                        i,
                        f"`{c.name}`",
                        sql_type(c),
                        "Y" if c.nullable else "N",
                        key_marks(table, c),
                        f"`{default(c)}`" if default(c) else "",
                        describe(table, c),
                    ]
                    for i, c in enumerate(table.columns, start=1)
                ],
            ),
            grid(
                ["No", "제약·인덱스 이름", "종류", "컬럼", "내용"],
                [
                    [
                        i,
                        f"`{name_}`",
                        kind,
                        columns,
                        f"`{detail}`" if kind == "CHECK" else detail,
                    ]
                    for i, (kind, name_, columns, detail) in enumerate(
                        constraint_rows(table), start=1
                    )
                ],
            ),
        ]
    parts += [
        "## 3. RDB 외 저장소\n",
        "RDB 밖에 있지만 DB 행이 가리키거나 서비스가 주고받는 데이터다. "
        "Vector DB는 사용하지 않는다.\n",
        grid(
            ["No", "저장소", "위치 · 필드", "타입", "설명"],
            [
                [i, row[0], f"`{row[1]}`", row[2], row[5]]
                for i, row in enumerate(OTHER_STORES, start=1)
            ],
        ),
    ]
    (OUT / "06-Table-정의서.md").write_text("\n".join(parts), encoding="utf-8")


MD_ONLY = ("<!-- md-only:start -->", "<!-- md-only:end -->")
# Columns that point at a row of another table without a foreign key.
LOOSE_REFERENCES = [
    (
        "executions",
        "runtime_target_id",
        "runtime_targets",
        "id",
        "Target을 지워도 실행 이력이 남아야 한다",
    ),
    (
        "execution_attempts",
        "runtime_target_id",
        "runtime_targets",
        "id",
        "Target을 지워도 시도 이력이 남아야 한다",
    ),
    (
        "runtime_target_purges",
        "target_id",
        "runtime_targets",
        "id",
        "지워진 Target의 ID를 기억한다",
    ),
]


def single_key(table: Table, column) -> bool:
    """Whether the column alone identifies a row (sole PK or sole UNIQUE)."""
    if [c.name for c in table.primary_key.columns] == [column.name]:
        return True
    return any(
        isinstance(con, UniqueConstraint)
        and [c.name for c in con.columns] == [column.name]
        for con in table.constraints
    )


def foreign_keys(tables: dict[str, Table]) -> list[tuple]:
    """(child table, column, parent table, parent column, constraint)."""
    result = []
    for name in TABLES:
        table = tables[name]
        for constraint in sorted(
            table.foreign_key_constraints, key=lambda c: str(c.name)
        ):
            column = next(iter(constraint.columns))
            target = next(iter(constraint.elements)).column
            result.append((table, column, target.table, target, constraint))
    return result


def mermaid(tables: dict[str, Table], with_columns: bool) -> str:
    lines = ["```mermaid", "erDiagram"]
    for name in TABLES:
        if not with_columns:
            lines.append(f"    {name}")
            continue
        lines.append(f"    {name} {{")
        for column in tables[name].columns:
            keys = key_marks(tables[name], column)
            kind = sql_type(column).replace(" ", "_")
            note = "" if column.nullable else ' "NN"'
            lines.append(
                f"        {kind} {column.name}{' ' + keys if keys else ''}{note}"
            )
        lines.append("    }")
    for child, column, parent, _target, _constraint in foreign_keys(tables):
        left = "|o" if column.nullable else "||"
        right = "o|" if single_key(child, column) else "o{"
        lines.append(
            f"    {parent.name} {left}--{right} {child.name} : {column.name}"
        )
    for child, column, parent, _target, _why in LOOSE_REFERENCES:
        lines.append(f"    {parent} |o..o{{ {child} : {column}")
    return "\n".join([*lines, "```", ""])


def erd_markdown(tables: dict[str, Table]) -> None:
    """Write the physical ERD as text into the md-only part of 05-물리-ERD.md."""
    fks = foreign_keys(tables)
    references = {
        (child.name, column.name): f"`{parent.name}.{target.name}`"
        for child, column, parent, target, _ in fks
    }
    references |= {
        (child, column): f"`{parent}.{target}` (FK 없음)"
        for child, column, parent, target, _ in LOOSE_REFERENCES
    }
    parts = [
        MD_ONLY[0],
        "",
        "<!-- 여기부터 md-only:end까지는 scripts/deliverables/schema.py가 만든다. "
        "손으로 고치지 않는다. Word 제출본에는 넣지 않는다. -->",
        "",
        "## 7. 텍스트 ERD",
        "",
        "그림과 같은 내용을 글로 적은 것이다. "
        f"테이블 {len(tables)}개, 컬럼 {sum(len(t.columns) for t in tables.values())}개, "
        f"외래 키 {len(fks)}개를 모두 담았다. "
        "Mermaid를 그려 주는 화면(GitHub 등)에서는 7.1과 7.2가 그림으로 보인다.",
        "",
        "### 7.1 관계 개요",
        "",
        "실선은 외래 키, 점선은 외래 키 없이 값으로만 가리키는 참조다. "
        "선 위의 글자는 자식 테이블의 컬럼이다.",
        "",
        mermaid(tables, with_columns=False),
        "### 7.2 전체 ERD (컬럼 포함)",
        "",
        "`PK` 기본 키, `FK` 외래 키, `UK` UNIQUE 제약에 든 컬럼, `NN` NOT NULL.",
        "",
        mermaid(tables, with_columns=True),
        "### 7.3 외래 키",
        "",
        grid(
            [
                "No",
                "자식 테이블.컬럼",
                "부모 테이블.컬럼",
                "부모 : 자식",
                "NULL",
                "ON DELETE",
                "제약 이름",
            ],
            [
                [
                    i,
                    f"`{child.name}.{column.name}`",
                    f"`{parent.name}.{target.name}`",
                    ("0..1" if column.nullable else "1")
                    + " : "
                    + ("0..1" if single_key(child, column) else "0..N"),
                    "Y" if column.nullable else "N",
                    constraint.ondelete or "NO ACTION",
                    f"`{constraint.name}`",
                ]
                for i, (
                    child,
                    column,
                    parent,
                    target,
                    constraint,
                ) in enumerate(fks, start=1)
            ],
        ),
        "외래 키 없이 값으로만 가리키는 참조는 다음과 같다.",
        "",
        grid(
            ["No", "테이블.컬럼", "가리키는 곳", "외래 키를 걸지 않은 이유"],
            [
                [i, f"`{child}.{column}`", f"`{parent}.{target}`", why]
                for i, (child, column, parent, target, why) in enumerate(
                    LOOSE_REFERENCES, start=1
                )
            ],
        ),
        "### 7.4 테이블별 컬럼",
        "",
    ]
    for number, name in enumerate(TABLES, start=1):
        table = tables[name]
        parts += [
            f"#### 7.4.{number} {name} ({TABLES[name][0]})",
            "",
            f"{TABLES[name][1]} 영역. {TABLES[name][2]}.",
            "",
            grid(
                ["No", "컬럼", "타입", "NULL", "키", "참조", "설명"],
                [
                    [
                        i,
                        f"`{c.name}`",
                        sql_type(c),
                        "Y" if c.nullable else "N",
                        key_marks(table, c),
                        references.get((name, c.name), ""),
                        describe(table, c),
                    ]
                    for i, c in enumerate(table.columns, start=1)
                ],
            ),
        ]
    parts.append(MD_ONLY[1])
    path = OUT / "05-물리-ERD.md"
    text = path.read_text(encoding="utf-8")
    head = text.split(MD_ONLY[0])[0].rstrip("\n")
    path.write_text(head + "\n\n" + "\n".join(parts) + "\n", encoding="utf-8")


STREAM = "Redis Stream executor.events.<tenant>"
SHARED = "공유 PV <STORAGE_ROOT>/executor/executions/<execution_id>/"
JUPYTER = "Jupyter PV tenants/<tenant>/users/<user>/projects/<project>/sessions/<session>/executions/<execution_id>/"
OTHER_STORES = [
    [STREAM, "event_id", "string(uuid)", "", "", "이벤트 ID. 중복 제거 키"],
    [STREAM, "event_type", "string", "", "", "이벤트 종류 8개 중 하나"],
    [STREAM, "schema_version", "string", "", "", "1.0"],
    [STREAM, "execution_id", "string(uuid)", "", "", "Execution ID"],
    [
        STREAM,
        "event_sequence",
        "숫자 문자열",
        "",
        "",
        "Execution별 순번(1부터)",
    ],
    [STREAM, "payload", "JSON 문자열", "", "", "종류별 본문"],
    [STREAM, "occurred_at", "ISO-8601", "", "", "발생 시각"],
    [STREAM, "tenant_id", "string", "", "", "Stream의 테넌트"],
    [
        SHARED,
        "operations/<operation_id>/sources/<step_id>.py",
        "파일",
        "",
        "",
        "소스 스냅샷. execution_steps.source_snapshot_path가 가리킨다",
    ],
    [
        SHARED,
        "operations/<operation_id>/steps/<step_id>/attempts/<attempt_id>/<fencing_token>.partial/",
        "디렉터리",
        "",
        "",
        "쓰는 중인 결과. Worker 하나만 쓴다",
    ],
    [
        SHARED,
        ".../attempts/<attempt_id>/<fencing_token>/manifest.json",
        "파일",
        "",
        "",
        "확정된 Step 결과 목록. execution_step_attempts.result_manifest_path가 가리킨다. 불변",
    ],
    [
        SHARED,
        ".../attempts/<attempt_id>/<fencing_token>/outputs/",
        "디렉터리",
        "",
        "",
        "출력 파일. manifest가 경로, 크기, sha256을 가진다",
    ],
    [
        JUPYTER,
        "notebooks/execution.ipynb",
        "파일",
        "",
        "",
        "실행 노트북. executions.notebook_path",
    ],
    [
        JUPYTER,
        "artifacts/",
        "디렉터리",
        "",
        "",
        "산출물. execution_artifacts.relative_path",
    ],
    [
        JUPYTER,
        "artifacts/manifest.jsonl",
        "파일",
        "",
        "",
        "코드가 선언한 산출물 목록",
    ],
]


def main() -> None:
    tables = dict(Base.metadata.tables)
    if set(tables) != set(TABLES):
        raise SystemExit(
            f"column_descriptions.TABLES와 모델이 다르다: {set(tables) ^ set(TABLES)}"
        )
    revision = max(
        p.name[:4] for p in Path("migrations/versions").glob("0*.py")
    )
    physical_erd(tables)
    table_workbook(tables, revision)
    table_markdown(tables, revision)
    erd_markdown(tables)


if __name__ == "__main__":
    main()
