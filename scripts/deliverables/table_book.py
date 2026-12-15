"""The table definition workbook, in the layout of the batch service's Table 정의서.

Sheets: 표지, 테이블 목록, 테이블 관계, one sheet per table (header block,
columns, constraints, indexes), and an appendix for data kept outside the RDB.
`schema.py` calls `build`; do not run this file by itself.
"""

import math
from pathlib import Path

from column_descriptions import TABLES
from column_names import COMMON_NAMES, GROWTH, INDEX_PURPOSE, NAMES
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.properties import PageSetupProperties
from sqlalchemy import (
    CheckConstraint,
    ForeignKeyConstraint,
    PrimaryKeyConstraint,
    Table,
    UniqueConstraint,
)

FONT = "맑은 고딕"
LINE = Side(style="thin", color="8C8C8C")
BOX = Border(left=LINE, right=LINE, top=LINE, bottom=LINE)
HEAD = PatternFill("solid", fgColor="D9E2F3")
LABEL = PatternFill("solid", fgColor="F2F2F2")
KEY = PatternFill("solid", fgColor="FFF2CC")
LINK = "0563C1"
TABLE_WIDTHS = (5, 34, 20, 15, 6, 6, 26, 6, 10, 62)

VERSION = "1.3"
HISTORY = [
    ("1.0 / 2026-11-25", "최초 작성"),
    ("1.1 / 2026-11-27", "md, PPT 사본 추가. 내용은 엑셀과 같음"),
    (
        "1.2 / 2026-12-15",
        "스키마 리비전 0021 반영: purged_stream_tenants, runtime_user_ids 테이블과 "
        "executions·runtime_targets 컬럼 4개 추가. 테이블 순서를 업무 영역 순으로 맞춤",
    ),
    (
        "1.3 / 2026-12-15",
        "엑셀 양식을 batch Table 정의서와 같게 바꿈: 표지, 테이블 관계 시트, "
        "컬럼 한글명, 기본키 표시, 제약과 인덱스(용도 포함)를 나눠 적음. 테이블 구조 변경 없음",
    ),
]


def put(
    sheet,
    row: int,
    column: int,
    value,
    *,
    bold=False,
    size=10,
    fill=None,
    center=False,
    box=True,
    color=None,
    span=1,
):
    """Write one cell (merged over `span` columns) in the house style."""
    cell = sheet.cell(row=row, column=column, value=value)
    cell.font = Font(name=FONT, size=size, bold=bold, color=color)
    cell.alignment = Alignment(
        horizontal="center" if center else "left",
        vertical="center",
        wrap_text=True,
    )
    for c in range(column, column + span):
        target = sheet.cell(row=row, column=c)
        if box:
            target.border = BOX
        if fill:
            target.fill = fill
    if span > 1:
        sheet.merge_cells(
            start_row=row,
            start_column=column,
            end_row=row,
            end_column=column + span - 1,
        )
    return cell


def width_of(text: str) -> int:
    return sum(2 if ord(ch) > 0x2E7F else 1 for ch in text)


def fit_row(
    sheet, row: int, cells: list[tuple[object, float]], base=18.0
) -> None:
    """Size a row so the longest wrapped cell fits; `cells` is (value, column width)."""
    lines = max(
        (
            math.ceil(width_of(str(v)) / (w * 1.15))
            for v, w in cells
            if v not in (None, "")
        ),
        default=1,
    )
    sheet.row_dimensions[row].height = base if lines <= 1 else 15 * lines + 3


def widths(sheet, values) -> None:
    for index, width in enumerate(values, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width


def landscape(sheet, freeze: str | None) -> None:
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    if freeze:
        sheet.freeze_panes = freeze


def column_name(table: str, column: str) -> str:
    name = NAMES[table].get(column) or COMMON_NAMES.get(column)
    if not name:
        raise SystemExit(
            f"column_names.py에 {table}.{column} 한글 컬럼명이 없다"
        )
    return name


def unique_columns(table: Table) -> set[str]:
    names = {c.name for c in table.columns if c.unique}
    for con in table.constraints:
        if isinstance(con, UniqueConstraint):
            names |= {c.name for c in con.columns}
    return names


def constraint_list(table: Table) -> list[tuple[str, str, str]]:
    """(name, kind, detail) in PK, FK, UNIQUE, CHECK order."""
    order = {
        PrimaryKeyConstraint: 0,
        ForeignKeyConstraint: 1,
        UniqueConstraint: 2,
        CheckConstraint: 3,
    }
    rows = []
    for con in table.constraints:
        kind = type(con)
        if kind not in order:
            continue
        name = str(con.name) if con.name else "(자동 부여)"
        if isinstance(con, PrimaryKeyConstraint):
            text = ("PRIMARY KEY", ", ".join(c.name for c in con.columns))
        elif isinstance(con, ForeignKeyConstraint):
            target = con.elements[0].column.table.name
            text = (
                "FOREIGN KEY",
                f"({', '.join(c.name for c in con.columns)}) → {target} "
                f"({', '.join(e.column.name for e in con.elements)})"
                + (f" ON DELETE {con.ondelete}" if con.ondelete else ""),
            )
        elif isinstance(con, UniqueConstraint):
            text = ("UNIQUE", ", ".join(c.name for c in con.columns))
        else:
            text = ("CHECK", str(con.sqltext))
        rows.append((order[kind], name, *text))
    rows.sort(key=lambda r: (r[0], r[1]))
    return [r[1:] for r in rows]


def index_list(table: Table) -> list[tuple[str, str, str, str]]:
    rows = []
    for index in sorted(table.indexes, key=lambda i: str(i.name)):
        purpose = INDEX_PURPOSE.get(str(index.name))
        if not purpose:
            raise SystemExit(
                f"column_names.INDEX_PURPOSE에 {index.name} 용도가 없다"
            )
        where = index.dialect_options["postgresql"].get("where")
        columns = ", ".join(str(e).split(".")[-1] for e in index.expressions)
        rows.append(
            (
                str(index.name) + (" (UNIQUE)" if index.unique else ""),
                columns,
                str(where) if where is not None else "",
                purpose,
            )
        )
    return rows


def cover(
    book: Workbook, tables: dict[str, Table], revision: str, base: str
) -> None:
    sheet = book.active
    sheet.title = "표지"
    widths(sheet, (4, 22, 60, 4))
    put(
        sheet,
        4,
        2,
        "Table 정의서",
        bold=True,
        size=24,
        center=True,
        box=False,
        span=2,
    )
    sheet.row_dimensions[4].height = 46
    put(
        sheet,
        5,
        2,
        "Executor (레포 executor)",
        size=14,
        center=True,
        box=False,
        span=2,
    )
    info = [
        ("시스템명", "Executor (레포 executor, 코드 실행 서비스)"),
        ("문서명", "Table 정의서"),
        ("문서 버전", VERSION),
        ("작성일", HISTORY[-1][0].split(" / ")[1]),
        ("기준 소스", base),
        ("기준 DB revision", f"{revision} (Alembic)"),
        ("DBMS", "PostgreSQL"),
        ("데이터베이스 / 스키마", "서비스 전용 DB / 기본 스키마(public)"),
        (
            "테이블 수",
            f"{len(tables)}개 (migration 관리용 alembic_version 제외)",
        ),
        ("VectorDB", "사용하지 않음 (해당 없음)"),
        (
            "작성 방법",
            "컬럼·타입·NULL 여부·키·제약·인덱스는 소스의 SQLAlchemy 모델에서 자동 추출했다"
            "(scripts/deliverables/schema.py). 한글 이름, 설명, 인덱스 용도는 "
            "scripts/deliverables/column_descriptions.py와 column_names.py에 손으로 적는다.",
        ),
    ]
    row = 8
    for label, value in info:
        put(sheet, row, 2, label, bold=True, fill=LABEL)
        put(sheet, row, 3, value)
        fit_row(sheet, row, [(value, 60)], base=22)
        row += 1
    row += 1
    put(sheet, row, 2, "개정 이력", bold=True, fill=HEAD, center=True, span=2)
    row += 1
    put(sheet, row, 2, "버전 / 일자", bold=True, fill=LABEL)
    put(sheet, row, 3, "내용", bold=True, fill=LABEL)
    for when, what in HISTORY:
        row += 1
        put(sheet, row, 2, when)
        put(sheet, row, 3, what)
        fit_row(sheet, row, [(what, 60)], base=22)
    row += 2
    put(sheet, row, 2, "표기", bold=True, fill=HEAD, center=True, span=2)
    for label, value in [
        ("PK / FK / UQ", "기본키 / 외래키(참조 대상 표기) / 유일 제약에 포함"),
        ("NN", "NOT NULL. Y면 NULL 불가"),
        ("TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE"),
        (
            "기본값",
            "DB 서버 기본값만 적는다. 그 밖의 기본값은 애플리케이션(ORM)이 채운다",
        ),
        ("노란 칸", "기본키 컬럼"),
    ]:
        row += 1
        put(sheet, row, 2, label, bold=True, fill=LABEL)
        put(sheet, row, 3, value)
        fit_row(sheet, row, [(value, 60)], base=20)
    sheet.page_setup.orientation = "portrait"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
    sheet.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 1


def table_list(
    book: Workbook, tables: dict[str, Table], ordered: list[str]
) -> None:
    sheet = book.create_sheet("테이블 목록")
    col_widths = (5, 10, 26, 18, 12, 44, 16, 34, 8)
    widths(sheet, col_widths)
    put(
        sheet,
        1,
        1,
        "테이블 목록",
        bold=True,
        size=14,
        center=True,
        box=False,
        span=9,
    )
    sheet.row_dimensions[1].height = 28
    head = [
        "No",
        "스키마",
        "테이블 ID",
        "테이블명",
        "주제 영역",
        "설명",
        "삭제·보존",
        "증가 요인",
        "컬럼 수",
    ]
    for c, text in enumerate(head, start=1):
        put(sheet, 3, c, text, bold=True, fill=HEAD, center=True)
    for i, name in enumerate(ordered, start=1):
        row = 3 + i
        korean, area, meaning, retention = TABLES[name]
        values = [
            i,
            "public",
            name,
            korean,
            area,
            meaning,
            retention,
            GROWTH[name],
            len(tables[name].columns),
        ]
        for c, value in enumerate(values, start=1):
            cell = put(
                sheet,
                row,
                c,
                value,
                center=c in (1, 2, 5, 9),
                color=LINK if c == 3 else None,
            )
            if c == 3:
                cell.hyperlink = f"#'{name}'!A1"
        fit_row(
            sheet, row, list(zip(values, col_widths, strict=True)), base=24
        )
    note = len(ordered) + 5
    put(
        sheet,
        note,
        1,
        "참고: 테이블 ID를 누르면 그 테이블 시트로 간다. DB에는 Alembic이 관리하는 "
        "alembic_version(version_num) 테이블이 함께 있다. 현재 적용된 migration revision "
        "한 행만 가지며 업무 데이터가 아니라 이 목록에서 제외했다.",
        box=False,
        span=9,
    )
    sheet.row_dimensions[note].height = 32
    landscape(sheet, "A4")
    sheet.page_setup.fitToHeight = 1


def relations(book, tables, ordered, loose) -> None:
    sheet = book.create_sheet("테이블 관계")
    col_widths = (5, 24, 14, 26, 26, 28, 56, 30)
    widths(sheet, col_widths)
    put(
        sheet,
        1,
        1,
        "테이블 관계 (외래키)",
        bold=True,
        size=14,
        center=True,
        box=False,
        span=8,
    )
    sheet.row_dimensions[1].height = 28
    head = [
        "No",
        "부모 테이블",
        "부모 컬럼",
        "자식 테이블",
        "자식 컬럼",
        "관계 설명",
        "제약명",
        "비고",
    ]
    for c, text in enumerate(head, start=1):
        put(sheet, 3, c, text, bold=True, fill=HEAD, center=True)
    row, number = 3, 0
    for name in ordered:
        child = tables[name]
        for con in sorted(
            child.foreign_key_constraints, key=lambda c: str(c.name)
        ):
            columns = list(con.columns)
            parent = con.elements[0].column.table.name
            nullable = any(c.nullable for c in columns)
            single = _single_key(child, [c.name for c in columns])
            cardinality = (
                ("0..1" if nullable else "1")
                + " : "
                + ("0..1" if single else "0..N")
            )
            notes = []
            if nullable:
                notes.append("자식 컬럼 NULL 허용")
            if con.ondelete:
                notes.append(f"ON DELETE {con.ondelete}")
            number += 1
            row += 1
            values = [
                number,
                parent,
                ", ".join(e.column.name for e in con.elements),
                name,
                ", ".join(c.name for c in columns),
                f"{TABLES[name][0]} ({cardinality})",
                str(con.name),
                ", ".join(notes),
            ]
            for c, value in enumerate(values, start=1):
                put(sheet, row, c, value, center=c == 1)
            fit_row(sheet, row, list(zip(values, col_widths, strict=True)))
    for child, column, parent, target, why in loose:
        number += 1
        row += 1
        values = [
            number,
            parent,
            target,
            child,
            column,
            f"{TABLES[child][0]} (0..1 : 0..N)",
            "(외래키 없음)",
            why,
        ]
        for c, value in enumerate(values, start=1):
            put(sheet, row, c, value, center=c == 1)
        fit_row(sheet, row, list(zip(values, col_widths, strict=True)))
    row += 2
    put(
        sheet,
        row,
        1,
        "관계 설명의 괄호는 논리 카디널리티(부모 : 자식)다. 제약명이 '(외래키 없음)'인 행은 "
        "외래키 없이 값으로만 가리키는 참조다. 다른 테이블과 외래키가 없는 독립 테이블: "
        "runtime_targets(값 참조만 받음), executor_maintenance, event_retention_lease, "
        "purged_stream_tenants, runtime_user_ids, command_receipts.",
        box=False,
        span=8,
    )
    sheet.row_dimensions[row].height = 32
    landscape(sheet, "A4")


def _single_key(table: Table, columns: list[str]) -> bool:
    if [c.name for c in table.primary_key.columns] == columns:
        return True
    return any(
        isinstance(con, UniqueConstraint)
        and [c.name for c in con.columns] == columns
        for con in table.constraints
    )


def table_sheet(
    book, table: Table, references: dict, describe, sql_type
) -> None:
    name = table.name
    korean, area, meaning, retention = TABLES[name]
    sheet = book.create_sheet(name[:31])
    widths(sheet, TABLE_WIDTHS)
    put(
        sheet,
        1,
        1,
        f"테이블 정의서: {name} ({korean})",
        bold=True,
        size=14,
        box=False,
        span=10,
    )
    sheet.row_dimensions[1].height = 28
    header = [
        (3, "테이블 ID", f"public.{name}", "테이블명", korean),
        (4, "주제 영역", area, "삭제·보존", retention),
    ]
    for row, l1, v1, l2, v2 in header:
        put(sheet, row, 1, l1, bold=True, fill=LABEL, span=2)
        put(sheet, row, 3, v1, span=4)
        put(sheet, row, 7, l2, bold=True, fill=LABEL)
        put(sheet, row, 8, v2, span=3)
    pk = [c.name for c in table.primary_key.columns]
    for row, label, value in [
        (5, "설명", meaning),
        (6, "기본키", ", ".join(pk)),
    ]:
        put(sheet, row, 1, label, bold=True, fill=LABEL, span=2)
        put(sheet, row, 3, value, span=8)
    head = [
        "No",
        "컬럼 ID",
        "컬럼명",
        "데이터 타입",
        "NN",
        "PK",
        "FK (참조)",
        "UQ",
        "기본값",
        "설명",
    ]
    for c, text in enumerate(head, start=1):
        put(sheet, 8, c, text, bold=True, fill=HEAD, center=True)
    unique = unique_columns(table)
    row = 8
    for i, column in enumerate(table.columns, start=1):
        row += 1
        is_pk = column.primary_key
        values = [
            i,
            column.name,
            column_name(name, column.name),
            sql_type(column),
            "" if column.nullable else "Y",
            "Y" if is_pk else "",
            references.get((name, column.name), ""),
            "Y" if column.name in unique else "",
            str(column.server_default.arg)
            if column.server_default is not None
            else "",
            describe(table, column),
        ]
        for c, value in enumerate(values, start=1):
            put(
                sheet,
                row,
                c,
                value,
                center=c in (1, 5, 6, 8),
                fill=KEY if is_pk and c in (2, 3) else None,
            )
        fit_row(sheet, row, list(zip(values, TABLE_WIDTHS, strict=True)))
    row += 2
    put(sheet, row, 1, "제약", bold=True, size=11, box=False, span=10)
    row += 1
    for column, text, span in [
        (1, "No", 1),
        (2, "제약명", 1),
        (3, "종류", 2),
        (5, "내용", 6),
    ]:
        put(
            sheet,
            row,
            column,
            text,
            bold=True,
            fill=HEAD,
            center=True,
            span=span,
        )
    for i, (con_name, kind, detail) in enumerate(
        constraint_list(table), start=1
    ):
        row += 1
        put(sheet, row, 1, i, center=True)
        put(sheet, row, 2, con_name)
        put(sheet, row, 3, kind, span=2)
        put(sheet, row, 5, detail, span=6)
        fit_row(sheet, row, [(con_name, 34), (detail, 125)])
    row += 2
    put(sheet, row, 1, "인덱스", bold=True, size=11, box=False, span=10)
    row += 1
    for column, text, span in [
        (1, "No", 1),
        (2, "인덱스명", 1),
        (3, "컬럼", 4),
        (7, "조건 (부분 인덱스)", 1),
        (8, "용도", 3),
    ]:
        put(
            sheet,
            row,
            column,
            text,
            bold=True,
            fill=HEAD,
            center=True,
            span=span,
        )
    indexes = index_list(table)
    if not indexes:
        row += 1
        put(
            sheet,
            row,
            1,
            "별도 인덱스 없음 (기본키·유일 제약이 만드는 인덱스만 사용)",
            span=10,
        )
    for i, (index_name, columns, where, purpose) in enumerate(
        indexes, start=1
    ):
        row += 1
        put(sheet, row, 1, i, center=True)
        put(sheet, row, 2, index_name)
        put(sheet, row, 3, columns, span=4)
        put(sheet, row, 7, where)
        put(sheet, row, 8, purpose, span=3)
        fit_row(
            sheet,
            row,
            [(index_name, 34), (columns, 47), (where, 26), (purpose, 78)],
        )
    landscape(sheet, "A9")


def appendix(book, stores: list[list[str]]) -> None:
    sheet = book.create_sheet("부록 RDB 외 저장소")
    col_widths = (5, 30, 60, 14, 60)
    widths(sheet, col_widths)
    put(
        sheet,
        1,
        1,
        "부록: RDB 밖에 있지만 DB 행이 가리키거나 서비스가 주고받는 데이터",
        bold=True,
        size=14,
        box=False,
        span=5,
    )
    sheet.row_dimensions[1].height = 28
    put(sheet, 2, 1, "Vector DB는 사용하지 않는다.", box=False, span=5)
    for c, text in enumerate(
        ["No", "저장소", "위치 · 필드", "타입", "설명"], start=1
    ):
        put(sheet, 4, c, text, bold=True, fill=HEAD, center=True)
    for i, (store, field, kind, _a, _b, text) in enumerate(stores, start=1):
        values = [i, store, field, kind, text]
        for c, value in enumerate(values, start=1):
            put(sheet, 4 + i, c, value, center=c == 1)
        fit_row(sheet, 4 + i, list(zip(values, col_widths, strict=True)))
    landscape(sheet, "A5")


def build(
    path: Path,
    tables: dict[str, Table],
    revision: str,
    base: str,
    loose: list[tuple],
    stores: list[list[str]],
    describe,
    sql_type,
) -> None:
    ordered = [name for name in TABLES if name in tables]
    references: dict[tuple[str, str], str] = {}
    for table in tables.values():
        for con in table.foreign_key_constraints:
            for column, element in zip(con.columns, con.elements, strict=True):
                key = (table.name, column.name)
                target = f"{element.column.table.name}.{element.column.name}"
                references[key] = ", ".join(
                    filter(None, [references.get(key), target])
                )
    for child, column, parent, target, _why in loose:
        references[child, column] = f"{parent}.{target} (FK 없음)"
    book = Workbook()
    cover(book, tables, revision, base)
    table_list(book, tables, ordered)
    relations(book, tables, ordered, loose)
    for name in ordered:
        table_sheet(book, tables[name], references, describe, sql_type)
    appendix(book, stores)
    book.properties.title = "Executor Table 정의서"
    book.save(path)
