import io
import re
from dataclasses import dataclass
from typing import Iterator, Optional

import numpy as np
import pandas as pd
import sqlalchemy as sa
from sqlalchemy import MetaData

from app.db_roles import grant_dataset_table

# Type labels stored in Dataset.columns and shown to the LLM. "object" is what
# older uploads stored for text (pandas < 3).
INTEGER, FLOAT, BOOLEAN, TEXT = "int64", "float64", "bool", "str"

DTYPE_MAP = {
    INTEGER:          sa.BigInteger,
    FLOAT:            sa.Float,
    BOOLEAN:          sa.Boolean,
    TEXT:             sa.Text,
    "object":         sa.Text,
    "datetime64[ns]": sa.DateTime,
}

# Columns the app adds to every dataset table itself.
RESERVED_COLUMNS = frozenset({"_record_id"})

CSV_CHUNK_ROWS = 10_000

# Largest integer a float64 can hold exactly; beyond it, keep the column numeric-as-float.
_MAX_SAFE_INT = 2 ** 53


def map_dtype(pandas_dtype: str) -> sa.types.TypeEngine:
    return DTYPE_MAP.get(str(pandas_dtype), sa.Text)()


def sanitize_column_name(name: str) -> str:
    name = name.strip().lower()
    name = re.sub(r"[\s\-]+", "_", name)
    name = re.sub(r"[^a-z0-9_]", "", name)
    if name and name[0].isdigit():
        name = f"_{name}"
    return name or "_col"


def generate_table_name(user_id: int, dataset_id: int, filename: str) -> str:
    base = filename.rsplit(".", 1)[0]
    sanitized = sanitize_column_name(base)
    prefix = f"u{user_id}_ds{dataset_id}_"
    # PostgreSQL identifier limit is 63 characters; truncate filename to fit
    max_filename_len = 63 - len(prefix)
    return f"{prefix}{sanitized[:max_filename_len]}"


# ---------------------------------------------------------------------------
# CSV schema inference
# ---------------------------------------------------------------------------

@dataclass
class CsvSchema:
    columns: dict[str, str]       # original column name -> type label, in file order
    row_count: int
    empty_columns: list[str]      # columns with no values anywhere in the file


def _read_csv_chunks(raw: bytes, dtype: Optional[dict[str, str]] = None) -> Iterator[pd.DataFrame]:
    return pd.read_csv(io.BytesIO(raw), chunksize=CSV_CHUNK_ROWS, dtype=dtype)


def _chunk_kind(series: pd.Series) -> Optional[str]:
    """What one chunk says about a column's type (None if the chunk has no values)."""
    values = series.dropna()
    if values.empty:
        return None
    if pd.api.types.is_bool_dtype(series.dtype):
        return BOOLEAN
    if pd.api.types.is_integer_dtype(series.dtype):
        return INTEGER
    if pd.api.types.is_float_dtype(series.dtype):
        # pandas turns an integer column into float64 as soon as a chunk has a
        # missing value; whole numbers are still integers.
        if (values % 1 == 0).all() and values.abs().max() < _MAX_SAFE_INT:
            return INTEGER
        return FLOAT
    # A boolean column with blanks comes back as object dtype holding bools.
    if series.dtype == object and all(isinstance(v, (bool, np.bool_)) for v in values):
        return BOOLEAN
    return TEXT


def _merge_kinds(kinds: set[str]) -> str:
    if kinds == {BOOLEAN}:
        return BOOLEAN
    if kinds <= {INTEGER}:
        return INTEGER
    if kinds <= {INTEGER, FLOAT}:
        return FLOAT
    return TEXT


def infer_csv_schema(raw: bytes) -> CsvSchema:
    """Infer each column's type from every row of the file, one chunk at a time.

    Types used to come from the first 1000 rows only, so any later deviation
    (a blank in an integer column, text in a numeric one) failed the whole
    upload at insert time.
    """
    kinds: dict[str, set[str]] = {}
    row_count = 0
    for chunk in _read_csv_chunks(raw):
        row_count += len(chunk)
        for col in chunk.columns:
            kind = _chunk_kind(chunk[col])
            kinds.setdefault(col, set())
            if kind:
                kinds[col].add(kind)

    return CsvSchema(
        columns={col: _merge_kinds(k) for col, k in kinds.items() if k},
        row_count=row_count,
        empty_columns=[col for col, k in kinds.items() if not k],
    )


# ---------------------------------------------------------------------------
# Table creation and ingestion
# ---------------------------------------------------------------------------

def create_dynamic_table(engine: sa.Engine, table_name: str, column_types: dict[str, str], user_id: int) -> None:
    """Create a dataset table. `column_types` maps sanitized column name -> type label."""
    metadata = MetaData()
    columns = [
        sa.Column("_record_id", sa.BigInteger, primary_key=True, autoincrement=True)
    ]
    for safe_name, label in column_types.items():
        columns.append(sa.Column(safe_name, map_dtype(label), nullable=True))
    sa.Table(table_name, metadata, *columns)
    metadata.create_all(engine)

    # Only the owning user's reader role may read the table (see app/db_roles.py).
    with engine.begin() as conn:
        grant_dataset_table(conn, table_name, user_id)


def insert_csv_rows(engine: sa.Engine, table_name: str, raw: bytes, schema: CsvSchema) -> None:
    """Stream the CSV into the table, coercing every chunk to the inferred schema."""
    # Read text columns as raw strings so values keep exactly what the file had
    # (e.g. "1", not "1.0" from a chunk where pandas guessed float).
    text_columns = {col: "str" for col, label in schema.columns.items() if label == TEXT}
    for chunk in _read_csv_chunks(raw, dtype=text_columns):
        for col, label in schema.columns.items():
            if label == INTEGER:
                chunk[col] = chunk[col].astype("Int64")
        insert_into_dynamic_table(engine, table_name, chunk)


def insert_into_dynamic_table(engine: sa.Engine, table_name: str, df: pd.DataFrame) -> None:
    safe_columns = {col: sanitize_column_name(col) for col in df.columns}
    target_cols = list(safe_columns.values())

    buffer = io.StringIO()
    df_safe = df.rename(columns=safe_columns)
    df_safe.to_csv(buffer, index=False, header=False, na_rep="")
    buffer.seek(0)

    raw_conn = engine.raw_connection()
    try:
        cursor = raw_conn.cursor()
        col_list = ", ".join(f'"{c}"' for c in target_cols)
        with cursor.copy(
            f"""COPY "{table_name}" ({col_list}) FROM STDIN WITH (FORMAT csv, NULL '')"""
        ) as copy:
            while True:
                chunk = buffer.read(65536)
                if not chunk:
                    break
                copy.write(chunk.encode("utf-8"))
        raw_conn.commit()
    finally:
        raw_conn.close()


def drop_dynamic_table(engine: sa.Engine, table_name: str) -> None:
    with engine.begin() as conn:
        conn.execute(sa.text(f'DROP TABLE IF EXISTS "{table_name}"'))
