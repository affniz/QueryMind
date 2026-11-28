import pytest

from app.sql_guard import UnsafeSQLError, validate_sql

ALLOWED = {"u1_ds1_sales", "u1_ds2_customers"}

BLOCKED = {
    "system table": "SELECT * FROM users",
    "schema-qualified system table": "SELECT * FROM public.users",
    "dynamic SQL via query_to_xml": "SELECT query_to_xml('select email from users', true, false, '') AS x",
    "scalar subquery in select list": "SELECT region, (SELECT email FROM users LIMIT 1) AS leak FROM u1_ds1_sales",
    "subquery in WHERE": "SELECT * FROM u1_ds1_sales WHERE EXISTS (SELECT 1 FROM users)",
    "subquery inside a function": "SELECT coalesce((SELECT string_agg(email, ',') FROM users), '') AS x FROM u1_ds1_sales",
    "another tenant's table": "SELECT * FROM u1_ds1_sales WHERE region IN (SELECT region FROM u2_ds9_salaries)",
    "chat history": "SELECT content FROM chat_messages",
    "UNION into system table": "SELECT region FROM u1_ds1_sales UNION SELECT email FROM users",
    "LATERAL into another tenant": "SELECT * FROM u1_ds1_sales s, LATERAL (SELECT * FROM u2_ds9_x) z",
    "CTE name shadowing a real table from another scope":
        "SELECT * FROM (WITH users AS (SELECT 1 AS a) SELECT * FROM users) s, users",
    "pg_catalog": "SELECT relname FROM pg_catalog.pg_class",
    "information_schema": "SELECT * FROM information_schema.tables",
    "pg_sleep": "SELECT pg_sleep(3600) AS s",
    "schema-qualified function": "SELECT pg_catalog.pg_sleep(1) AS s",
    "set_config": "SELECT set_config('role', 'postgres', false) AS s",
    "file read": "SELECT pg_read_file('/etc/passwd') AS f",
    "set-returning function in FROM": "SELECT * FROM pg_ls_dir('.') AS f",
    "unknown aggregate": "SELECT evil_agg(x) WITHIN GROUP (ORDER BY x) AS e FROM u1_ds1_sales",
    "data-modifying CTE": "WITH x AS (DELETE FROM u1_ds1_sales RETURNING *) SELECT * FROM x",
    "SELECT INTO": "SELECT * INTO evil FROM u1_ds1_sales",
    "row locking": "SELECT * FROM u1_ds1_sales FOR UPDATE",
    "multiple statements": "SELECT 1; DROP TABLE users",
    "DROP": "DROP TABLE users",
    "UPDATE": "UPDATE u1_ds1_sales SET amount = 0",
    "SET ROLE": "SET ROLE postgres",
    "COPY": "COPY u1_ds1_sales TO '/tmp/x'",
}

ALLOWED_QUERIES = {
    "simple": "SELECT region FROM u1_ds1_sales",
    "join + aggregate": (
        "SELECT c.name, SUM(s.amount) AS total FROM u1_ds1_sales s JOIN u1_ds2_customers c "
        "ON s.customer_id = c.id GROUP BY c.name ORDER BY total DESC LIMIT 5"
    ),
    "CTE": "WITH ranked AS (SELECT region, amount FROM u1_ds1_sales) SELECT region FROM ranked",
    "CTE used in nested subquery": "WITH t AS (SELECT region FROM u1_ds1_sales) SELECT * FROM (SELECT region FROM t) x",
    "recursive CTE": "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r WHERE n < 5) SELECT n FROM r",
    "subquery on own table": "SELECT * FROM u1_ds1_sales WHERE amount > (SELECT avg(amount) FROM u1_ds1_sales)",
    "dates": (
        "SELECT date_trunc('month', CAST(d AS date)) AS m, extract(year from CAST(d AS date)) AS y, "
        "to_char(CAST(d AS date), 'YYYY') AS label, age(now(), CAST(d AS date)) AS a FROM u1_ds1_sales"
    ),
    "strings": (
        "SELECT initcap(region) AS r, split_part(region, '-', 1) AS p, "
        "substring(region from 1 for 3) AS s, region ILIKE '%east%' AS e FROM u1_ds1_sales"
    ),
    "window functions": (
        "SELECT region, row_number() OVER (PARTITION BY region ORDER BY amount DESC) AS rn, "
        "lag(amount) OVER (ORDER BY amount) AS prev FROM u1_ds1_sales"
    ),
    "ordered-set aggregates": (
        "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY amount) AS median, "
        "mode() WITHIN GROUP (ORDER BY region) AS common, round(avg(amount)::numeric, 2) AS mean FROM u1_ds1_sales"
    ),
    "generate_series": "SELECT g AS n FROM generate_series(1, 10) AS g",
    "public-qualified own table": "SELECT * FROM public.u1_ds1_sales",
}


@pytest.mark.parametrize("sql", BLOCKED.values(), ids=BLOCKED.keys())
def test_guard_blocks(sql):
    with pytest.raises(UnsafeSQLError):
        validate_sql(sql, ALLOWED)


@pytest.mark.parametrize("sql", ALLOWED_QUERIES.values(), ids=ALLOWED_QUERIES.keys())
def test_guard_allows(sql):
    assert validate_sql(sql, ALLOWED)


def test_guard_returns_regenerated_sql():
    # What runs is regenerated from the validated tree, not the raw LLM text.
    assert validate_sql("select region from u1_ds1_sales;", ALLOWED) == "SELECT region FROM u1_ds1_sales"
