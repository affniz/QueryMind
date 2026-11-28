"""Validation for LLM-generated SQL.

This is the first of two layers. The second, and the one that actually
enforces tenant isolation, is the per-user database role every query runs
under (see app/db_roles.py). This layer exists to reject anything that is not
a plain read query over the caller's own tables, and to give the LLM a precise
error message it can use to correct itself.

The query is parsed into a full syntax tree with sqlglot (Postgres dialect)
and every node is inspected, so table references and function calls are found
wherever they appear: in WHERE clauses, select lists, function arguments,
subqueries and CTEs. The SQL that is returned is regenerated from that tree,
so the database executes exactly what was validated.
"""
import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError


class UnsafeSQLError(Exception):
    pass


# Node types that must never appear anywhere in the tree: data modification,
# DDL, utility commands (SET ROLE, COPY, ...), SELECT INTO and row locking.
_FORBIDDEN_NODE_NAMES = (
    "Insert", "Update", "Delete", "Merge", "Create", "Drop", "Alter", "AlterTable",
    "TruncateTable", "Command", "Copy", "Into", "Lock", "Set", "Grant", "Revoke",
    "Transaction", "Commit", "Rollback", "Use", "Pragma", "Analyze", "Describe",
)
_FORBIDDEN_NODES = tuple(
    getattr(exp, name) for name in _FORBIDDEN_NODE_NAMES if hasattr(exp, name)
)

# Functions sqlglot does not recognise. AnonymousAggFunc (unknown aggregates)
# is not a subclass of Anonymous, so both are checked.
_ANONYMOUS_FUNCS = tuple(
    getattr(exp, name) for name in ("Anonymous", "AnonymousAggFunc") if hasattr(exp, name)
)

# sqlglot maps standard SQL functions (COUNT, SUM, ROUND, DATE_TRUNC, EXTRACT,
# window functions, ...) to typed expression classes, and those are allowed.
# Anything it does not recognise becomes `exp.Anonymous`; that is where all of
# Postgres's side-effecting or privileged functions land (query_to_xml,
# set_config, pg_sleep, pg_read_file, lo_import, dblink, nextval, ...), so an
# anonymous function is only allowed if it is on this list of pure functions.
_ALLOWED_ANONYMOUS_FUNCTIONS = frozenset({
    # date / time
    "age", "clock_timestamp", "date_bin", "date_part", "isfinite", "justify_days",
    "justify_hours", "justify_interval", "localtime", "localtimestamp",
    "make_date", "make_interval", "make_time", "make_timestamp", "make_timestamptz",
    "statement_timestamp", "timeofday", "timezone", "to_date", "to_timestamp",
    "transaction_timestamp",
    # string
    "ascii", "btrim", "char_length", "character_length", "chr", "concat", "concat_ws",
    "format", "initcap", "left", "length", "lpad", "ltrim", "md5", "octet_length",
    "overlay", "quote_literal", "quote_nullable", "regexp_count", "regexp_instr",
    "regexp_like", "regexp_match", "regexp_matches", "regexp_replace",
    "regexp_split_to_array", "regexp_split_to_table", "regexp_substr", "repeat",
    "replace", "reverse", "right", "rpad", "rtrim", "split_part", "starts_with",
    "strpos", "substr", "to_ascii", "to_hex", "translate",
    # numeric
    "abs", "cbrt", "ceil", "ceiling", "degrees", "div", "exp", "factorial", "floor",
    "gcd", "lcm", "ln", "log", "log10", "mod", "pi", "power", "radians", "random",
    "round", "scale", "sign", "sqrt", "to_number", "trunc", "width_bucket",
    "acos", "asin", "atan", "atan2", "cos", "cot", "sin", "tan",
    # aggregates and window functions
    "bit_and", "bit_or", "bool_and", "bool_or", "corr", "covar_pop", "covar_samp",
    "cume_dist", "dense_rank", "every", "first_value", "json_agg",
    "json_object_agg", "jsonb_agg", "jsonb_object_agg", "last_value", "mode",
    "nth_value", "ntile", "percent_rank", "percentile_disc", "regr_avgx",
    "regr_avgy", "regr_count", "regr_intercept", "regr_r2", "regr_slope",
    "regr_sxx", "regr_sxy", "regr_syy", "stddev", "stddev_pop", "stddev_samp",
    "var_pop", "var_samp", "variance",
    # arrays and json
    "array_append", "array_cat", "array_length", "array_lower", "array_position",
    "array_positions", "array_prepend", "array_remove", "array_replace",
    "array_to_string", "array_upper", "cardinality", "generate_subscripts",
    "json_array_length", "json_build_array", "json_build_object",
    "json_extract_path", "json_extract_path_text", "json_typeof",
    "jsonb_array_length", "jsonb_build_array", "jsonb_build_object",
    "jsonb_extract_path", "jsonb_extract_path_text", "jsonb_typeof",
    "row_to_json", "string_to_array", "to_json", "to_jsonb",
    # conditional
    "coalesce", "greatest", "least", "nullif",
})


def _visible_cte_names(node: exp.Expression) -> set[str]:
    """CTE names defined in a WITH clause that encloses `node`.

    Postgres only lets a query refer to CTEs from its own or an enclosing WITH,
    so a CTE defined inside one subquery cannot be used to "shadow" a real
    table name somewhere else in the statement.
    """
    names: set[str] = set()
    parent = node.parent
    while parent is not None:
        # The arg is "with_" in current sqlglot releases and "with" in older ones.
        with_clause = parent.args.get("with_") or parent.args.get("with")
        if isinstance(with_clause, exp.With):
            names.update(cte.alias_or_name.lower() for cte in with_clause.expressions)
        parent = parent.parent
    return names


def validate_sql(sql: str, allowed_tables: set[str]) -> str:
    """Return the validated query as Postgres SQL, or raise UnsafeSQLError."""
    allowed = {t.lower() for t in allowed_tables}

    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except SqlglotError as e:
        raise UnsafeSQLError(f"Could not parse the SQL query: {e}") from e

    if len(statements) != 1:
        raise UnsafeSQLError(f"Expected exactly one SQL statement, got {len(statements)}.")
    tree = statements[0]

    if not isinstance(tree, exp.Query):
        raise UnsafeSQLError(
            f"Only SELECT queries are allowed, got: {tree.key.upper()}"
        )

    for node in tree.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise UnsafeSQLError(
                f"Only read-only SELECT queries are allowed; found {node.key.upper()}."
            )

        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                # A set-returning function in FROM, e.g. generate_series(...).
                # The function itself is checked below.
                continue
            name = node.name.lower()
            schema = (node.db or "").lower()
            if node.catalog or schema not in ("", "public"):
                raise UnsafeSQLError(
                    f"Query references a table outside the allowed schema: {node.sql(dialect='postgres')}"
                )
            if not schema and name in _visible_cte_names(node):
                continue
            if name not in allowed:
                raise UnsafeSQLError(f"Query references unauthorized tables: {{'{name}'}}")

        elif isinstance(node, exp.Dot) and isinstance(node.expression, exp.Func):
            raise UnsafeSQLError(
                f"Schema-qualified function calls are not allowed: {node.sql(dialect='postgres')}"
            )

        elif isinstance(node, _ANONYMOUS_FUNCS):
            func = (node.name or "").lower()
            if func not in _ALLOWED_ANONYMOUS_FUNCTIONS:
                raise UnsafeSQLError(
                    f"Function {func}() is not allowed. Use standard SQL functions only."
                )

    return tree.sql(dialect="postgres")
