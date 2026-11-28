import asyncio
import hashlib
import json
import logging
import re
from typing import Any, AsyncGenerator, AsyncIterator, Iterable, Optional

import psycopg
import redis as redis_lib
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from groq import Groq
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, selectinload

from app.auth import get_current_user
from app.database import get_db, get_readonly_db
from app.db_roles import QuerySandboxError, run_readonly_query
from app.models import Dataset, Folder, Relationship, User, ChatSession, ChatMessage
from app.rate_limiter import check_rate_limit
from app.schemas import AskRequest
from app.sql_guard import validate_sql, UnsafeSQLError
from ..cache import cache
from ..config import settings

logger = logging.getLogger(__name__)

router = APIRouter()
client = Groq(api_key=settings.GROQ_API_KEY)

# Maximum number of past conversation turns to include in the LLM prompt.
# Each turn is one user question + one assistant answer = 2 messages.
_MAX_HISTORY_TURNS = 3

# Hard cap on rows returned by any LLM-generated query.
_RESULT_ROW_LIMIT = 100

_CACHE_TTL_SECONDS = 86400


def clean_sql(sql: str) -> str:
    # Strip <think>...</think> blocks emitted by reasoning/thinking models
    sql = re.sub(r"<think>.*?</think>", "", sql, flags=re.DOTALL)
    sql = sql.strip()
    # Strip markdown backtick fences (most common LLM output format)
    if sql.startswith("```"):
        sql = sql.split("\n", 1)[-1]  # drop first line (e.g. ```sql)
    if sql.endswith("```"):
        sql = sql.rsplit("```", 1)[0]
    # Strip triple-quote fences
    if sql.startswith("'''"):
        sql = sql.split("\n", 1)[-1]
    if sql.endswith("'''"):
        sql = sql.rsplit("'''", 1)[0]
    return sql.rstrip(";").strip()


def build_schema_prompt(
    target_dataset: Optional[Dataset],
    all_datasets: list[Dataset],
    relationships: list[Relationship],
    folder_name: Optional[str] = None,
) -> str:
    """Build the system prompt for SQL generation.

    When target_dataset is None (folder-scoped mode), the prompt instructs
    the LLM to treat all tables as equally queryable with free JOINs.
    When target_dataset is provided (dataset-scoped mode), the existing
    behaviour is preserved.
    """
    try:
        tables_str = ""
        for ds in all_datasets:
            cols = "\n".join(f"    - {col} ({dtype})" for col, dtype in ds.columns.items())
            tables_str += f"\nTable: {ds.table_name}  (from file: {ds.name})\n{cols}\n"

        if relationships:
            rels_str = "\nRelationships (foreign keys):\n"
            for rel in relationships:
                src = rel.source_dataset
                tgt = rel.target_dataset
                if src is None or tgt is None:
                    logger.warning(
                        "Skipping orphaned relationship id=%s (source_dataset_id=%s, target_dataset_id=%s)",
                        rel.id,
                        rel.source_dataset_id,
                        rel.target_dataset_id,
                    )
                    continue
                rels_str += f"  - {src.table_name}.{rel.source_column} → {tgt.table_name}.{rel.target_column}\n"
        else:
            rels_str = "\nNo relationships defined between tables.\n"

        if target_dataset is not None:
            # Dataset-scoped: hint at the primary table but allow JOINs
            scope_instruction = (
                f"The user is asking about the table '{target_dataset.table_name}' "
                f"(from file: '{target_dataset.name}'), but you may JOIN with other tables if the question requires it."
            )
        else:
            # Folder-scoped: all tables are equally available
            ctx = f" in the '{folder_name}' folder" if folder_name else ""
            scope_instruction = (
                f"The user is asking about data{ctx}. "
                "You have full access to ALL the tables listed above. "
                "Use any of them and JOIN freely as needed to answer the question. "
                "Do not assume one table is more important than another."
            )

        return f"""You are a PostgreSQL expert. The user has the following tables:{tables_str}{rels_str}
    {scope_instruction}
    Rules:
    - Return ONLY the raw SQL query, no explanation, no markdown, no backticks.
    - PostgreSQL syntax only.
    - When filtering text columns, use ILIKE with wildcards instead of =. For example: name ILIKE '%alice%'
    - Every expression that is not a plain column reference (computed values, casts, aggregates) MUST have an explicit AS alias, lowercase with underscores.
    - If the question is not answerable from these tables, return exactly "IRRELEVANT" with no other text.
    - Only return IRRELEVANT if the question genuinely cannot be answered; if it can be computed from existing columns, do that instead.
    - Never use OVER() on arbitrary expressions.
    - If an aggregate must be compared to row values, use a CTE or subquery.
    - Prefer ORDER BY ... LIMIT 1 instead of window functions when only the top row is requested."""
    except Exception as e:
        logger.error("Error building schema prompt: %s", e)
        raise


def build_answer_prompt(question: str, sql_query: str, results: list) -> str:
    return f"""You are a data analyst. A user asked the following question about their data:
    Question: {question}
    The Following SQL query was run:{sql_query}
    The query returned these results:
    {json.dumps(jsonable_encoder(results), indent=2)}
    Please provide a clear,concise plain-English answer to the user's question based on these results.
    Formatting rules
    - If the answer is a single value or short fact, respond in one plain sentence
    - If the answer involves multiple rows or a list of items, use comma separated list in a single sentence.
    - Do not use markdown - no asterisk , no bold , no headers
    - Write naturally, as if explaining to someone verbally"""


async def _generate_sql(
    schema_prompt: str,
    question: str,
    history: list,
    error_context: str | None = None,
    previous_sql: str | None = None,
) -> str:
    """Call the LLM to generate SQL.

    On a retry attempt (error_context is set), the previous failed SQL and the
    exact error message are injected so the LLM can self-correct without
    restarting from scratch.
    """
    messages: list[dict] = [{"role": "system", "content": schema_prompt}]

    # Inject past conversation turns (capped to _MAX_HISTORY_TURNS)
    max_history_messages = _MAX_HISTORY_TURNS * 2
    for entry in history[-max_history_messages:]:
        role = "user" if entry.role == "user" else "assistant"
        messages.append({"role": role, "content": entry.content})

    if error_context and previous_sql:
        # Retry path: give the LLM the broken query + error so it can fix it
        messages.append({
            "role": "user",
            "content": (
                f"{question}\n\n"
                f"Your previous SQL query was:\n{previous_sql}\n\n"
                f"It failed with this error:\n{error_context}\n\n"
                "Please return a corrected SQL query only, with no explanation."
            ),
        })
    else:
        messages.append({"role": "user", "content": question})

    response = await asyncio.to_thread(
        client.chat.completions.create,
        model=settings.GROQ_MODEL,
        temperature=0,
        messages=messages,
    )
    raw = response.choices[0].message.content
    if raw is None:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="LLM returned an empty response for SQL generation.",
        )
    return raw.strip()


# ---------------------------------------------------------------------------
# Shared pipeline: SQL generation → validation → sandboxed execution → answer
# ---------------------------------------------------------------------------

def _cache_key(
    kind: str,
    user_id: int,
    scope_id: int,
    request: AskRequest,
    datasets: list[Dataset],
    relationships: list[Relationship],
) -> str:
    """Cache key covering everything that shapes the answer.

    Besides the question and conversation history, it includes the exact set of
    tables and relationships the LLM is shown, so moving a dataset between
    folders or editing relationships can never return a stale answer.
    The "<kind>:<user>:<scope>:" prefix is what purge_query_cache() matches on.
    """
    fingerprint = json.dumps({
        "question": request.question.strip().lower(),
        "history": [h.model_dump() for h in request.history],
        "datasets": sorted(ds.id for ds in datasets),
        "relationships": sorted(rel.id for rel in relationships),
    }, sort_keys=True)
    digest = hashlib.sha256(fingerprint.encode()).hexdigest()[:32]
    return f"{kind}:{user_id}:{scope_id}:{digest}"


def _persist_exchange(
    db: Session,
    current_user: User,
    request: AskRequest,
    answer: str,
    sql_query: str,
    results: list[dict[str, Any]],
) -> None:
    """Save the question and answer to the request's chat session, if it has one."""
    if request.session_id is None:
        return
    try:
        session = db.execute(
            select(ChatSession).where(
                ChatSession.id == request.session_id,
                ChatSession.user_id == current_user.id,
            )
        ).scalar_one_or_none()
        if session:
            db.add(ChatMessage(session_id=session.id, role="user", content=request.question))
            db.add(ChatMessage(
                session_id=session.id,
                role="assistant",
                content=answer,
                sql=sql_query,
                results=results,
            ))
            # Bump updated_at so the sessions list re-sorts correctly
            session.updated_at = func.now()
            db.commit()
    except Exception as e:
        db.rollback()
        logger.warning("Failed to persist chat messages to session %s: %s", request.session_id, e)


def _strip_internal_columns(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in row.items() if k != "_record_id"} for row in rows]


def _is_statement_timeout(error: DBAPIError) -> bool:
    return isinstance(getattr(error, "orig", None), psycopg.errors.QueryCanceled)


async def _generate_and_run_sql(
    *,
    schema_prompt: str,
    request: AskRequest,
    allowed_tables: set[str],
    readonly_db: Session,
    user_id: int,
    irrelevant_detail: str,
) -> tuple[str, list[dict[str, Any]]]:
    """Ask the LLM for SQL, validate it and run it in the user's sandbox, with retries."""
    last_error: str | None = None
    previous_sql: str | None = None

    for attempt in range(settings.MAX_SQL_RETRIES):
        try:
            raw_sql = await _generate_sql(
                schema_prompt,
                request.question,
                request.history,
                error_context=last_error,
                previous_sql=previous_sql,
            )
        except HTTPException:
            raise
        except Exception as e:
            last_error = str(e)
            logger.warning("Attempt %d — SQL generation failed: %s", attempt + 1, e)
            continue

        if raw_sql.strip() == "IRRELEVANT":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=irrelevant_detail)

        candidate_sql = clean_sql(raw_sql)
        previous_sql = candidate_sql
        logger.info("Attempt %d — generated SQL: %s", attempt + 1, candidate_sql)

        try:
            candidate_sql = validate_sql(candidate_sql, allowed_tables)
        except UnsafeSQLError as e:
            last_error = f"SQL safety validation failed: {e}"
            logger.warning("Attempt %d — unsafe SQL (%s): %s", attempt + 1, e, candidate_sql)
            continue

        # Wrap in a hard LIMIT to guard against unbounded LLM-generated queries.
        safe_query = f"SELECT * FROM ({candidate_sql}) AS _safe_query LIMIT {_RESULT_ROW_LIMIT}"
        try:
            # Runs in a worker thread so a slow query never blocks the event loop.
            rows = await asyncio.to_thread(run_readonly_query, readonly_db, user_id, safe_query)
        except QuerySandboxError as e:
            logger.error("Query sandbox unavailable: %s", e)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="The query sandbox is not configured. Run `python -m app.setup_readonly`.",
            )
        except DBAPIError as e:
            if _is_statement_timeout(e):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"The generated query ran longer than {settings.QUERY_TIMEOUT_MS / 1000:g}s "
                        "and was cancelled. Try a more specific question."
                    ),
                )
            last_error = str(e.orig) if e.orig is not None else str(e)
            logger.warning("Attempt %d — SQL execution failed: %s", attempt + 1, last_error)
            continue

        return candidate_sql, jsonable_encoder(_strip_internal_columns(rows))

    logger.error(
        "All %d SQL generation attempts failed. Last error: %s",
        settings.MAX_SQL_RETRIES,
        last_error,
    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Could not generate a valid SQL query after multiple attempts. Please rephrase your question.",
    )


def _read_cache(cache_key: str) -> Optional[dict[str, Any]]:
    try:
        cached = cache.get(cache_key)
        return json.loads(cached) if cached else None
    except (redis_lib.RedisError, json.JSONDecodeError) as e:
        logger.warning("Cache read failed: %s", e)
        return None


def _cached_event_stream(
    cached_data: dict[str, Any],
    *,
    request: AskRequest,
    current_user: User,
    db: Session,
) -> StreamingResponse:
    results = _strip_internal_columns(cached_data["results"])

    async def stream() -> AsyncGenerator[str, None]:
        yield f"event: sql\ndata: {json.dumps(cached_data['sql_query'])}\n\n"
        for word in cached_data["answer"].split(" "):
            yield f"event: token\ndata: {json.dumps(word + ' ')}\n\n"
            await asyncio.sleep(0)
        done_payload = {
            "row_count": cached_data["row_count"],
            "results": results,
            "cached": True,
        }
        yield f"event: done\ndata: {json.dumps(done_payload)}\n\n"
        # A cached answer is still part of this conversation.
        _persist_exchange(db, current_user, request, cached_data["answer"], cached_data["sql_query"], results)

    return StreamingResponse(stream(), media_type="text/event-stream")


async def _iterate_in_thread(iterable: Iterable[Any]) -> AsyncIterator[Any]:
    """Iterate a blocking iterator (the Groq stream) without blocking the event loop."""
    iterator = iter(iterable)
    sentinel = object()
    while True:
        item = await asyncio.to_thread(next, iterator, sentinel)
        if item is sentinel:
            return
        yield item


def _answer_event_stream(
    *,
    request: AskRequest,
    sql_query: str,
    results: list[dict[str, Any]],
    current_user: User,
    db: Session,
    cache_key: str,
) -> StreamingResponse:
    """SSE stream: sql → token* → done, then persist to the chat session and cache."""

    async def stream() -> AsyncGenerator[str, None]:
        # 1. Emit the SQL immediately so the frontend can show it before the answer arrives
        yield f"event: sql\ndata: {json.dumps(sql_query)}\n\n"

        # 2. Stream the answer tokens
        accumulated_answer: list[str] = []
        try:
            llm_stream = await asyncio.to_thread(
                client.chat.completions.create,
                model=settings.GROQ_MODEL,
                messages=[
                    {"role": "user", "content": build_answer_prompt(request.question, sql_query, results)},
                ],
                stream=True,
            )
            async for chunk in _iterate_in_thread(llm_stream):
                delta = chunk.choices[0].delta.content
                if delta:
                    accumulated_answer.append(delta)
                    yield f"event: token\ndata: {json.dumps(delta)}\n\n"
        except Exception as e:
            logger.error("Streaming answer generation failed: %s", e, exc_info=True)
            message = "The answer could not be generated. Please try again."
            yield f"event: error\ndata: {json.dumps(message)}\n\n"
            return

        full_answer = "".join(accumulated_answer)

        # 3. Emit the done event with the full results payload
        done_payload = {"row_count": len(results), "results": results, "cached": False}
        yield f"event: done\ndata: {json.dumps(done_payload)}\n\n"

        # 4. Persist messages to the chat session (if a session_id was provided)
        _persist_exchange(db, current_user, request, full_answer, sql_query, results)

        # 5. Cache the completed response for 24 hours
        try:
            cache_payload = {
                "question": request.question,
                "sql_query": sql_query,
                "answer": full_answer,
                "row_count": len(results),
                "results": results,
            }
            cache.set(cache_key, json.dumps(jsonable_encoder(cache_payload)), ex=_CACHE_TTL_SECONDS)
        except Exception as e:
            logger.warning("Redis cache write failed: %s", e)

    return StreamingResponse(stream(), media_type="text/event-stream")


def _load_relationships(db: Session, dataset_ids: list[int]) -> list[Relationship]:
    return list(db.execute(
        select(Relationship)
        .options(
            selectinload(Relationship.source_dataset),
            selectinload(Relationship.target_dataset),
        )
        .where(
            Relationship.source_dataset_id.in_(dataset_ids),
            Relationship.target_dataset_id.in_(dataset_ids),
        )
    ).scalars().all())


# ---------------------------------------------------------------------------
# Dataset-scoped ask endpoint
# ---------------------------------------------------------------------------

@router.post("/{dataset_id}/ask")
async def ask_question(
    dataset_id: int,
    request: AskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    readonly_db: Session = Depends(get_readonly_db),
    _: None = Depends(check_rate_limit),
):
    """Ask a plain-English question about a dataset.

    Returns a Server-Sent Events (SSE) stream with the following events:
    - event: sql      — the generated SQL query (emitted before execution)
    - event: token    — individual answer tokens streamed in real-time
    - event: done     — JSON payload with results + row_count
    - event: error    — error detail string if answer generation fails mid-stream
    """
    # Authorise first: a cached answer must never outlive access to the dataset.
    dataset = db.execute(
        select(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == current_user.id)
    ).scalar_one_or_none()
    if not dataset:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Dataset with id {dataset_id} not found",
        )

    all_datasets = list(db.execute(
        select(Dataset).where(Dataset.user_id == current_user.id)
    ).scalars().all())

    # Scope the LLM context to only the datasets in the same folder.
    # If the frontend sends folder_dataset_ids, restrict to those IDs only
    # (always keeping the target dataset itself).
    if request.folder_dataset_ids is not None:
        allowed_folder_ids = set(request.folder_dataset_ids) | {dataset_id}
        all_datasets = [ds for ds in all_datasets if ds.id in allowed_folder_ids]

    relationships = _load_relationships(db, [ds.id for ds in all_datasets])

    cache_key = _cache_key("query", current_user.id, dataset_id, request, all_datasets, relationships)
    cached_data = _read_cache(cache_key)
    if cached_data:
        return _cached_event_stream(cached_data, request=request, current_user=current_user, db=db)

    try:
        schema_prompt = build_schema_prompt(dataset, all_datasets, relationships)
    except Exception as e:
        logger.error("Failed to build schema prompt: %s", e, exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An internal error occurred while building the query context. Please try again.",
        )

    sql_query, results = await _generate_and_run_sql(
        schema_prompt=schema_prompt,
        request=request,
        allowed_tables={ds.table_name.lower() for ds in all_datasets},
        readonly_db=readonly_db,
        user_id=current_user.id,
        irrelevant_detail=(
            "Your question does not appear to be relevant to this dataset. "
            f"Please visit /datasets/{dataset_id} to see the dataset."
        ),
    )

    return _answer_event_stream(
        request=request,
        sql_query=sql_query,
        results=results,
        current_user=current_user,
        db=db,
        cache_key=cache_key,
    )


# ---------------------------------------------------------------------------
# Folder-scoped ask endpoint
# ---------------------------------------------------------------------------

@router.post("/folder/{folder_id}/ask")
async def ask_folder(
    folder_id: int,
    request: AskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    readonly_db: Session = Depends(get_readonly_db),
    _: None = Depends(check_rate_limit),
):
    """Ask a plain-English question across ALL datasets in a folder.

    The LLM sees every table in the folder and may JOIN freely.
    Returns the same SSE stream as the dataset ask endpoint.
    """
    folder = db.execute(
        select(Folder).where(Folder.id == folder_id, Folder.user_id == current_user.id)
    ).scalar_one_or_none()
    if not folder:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Folder not found.")

    all_datasets = db.execute(
        select(Dataset).where(Dataset.folder_id == folder_id, Dataset.user_id == current_user.id)
    ).scalars().all()

    if not all_datasets:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This folder has no datasets. Please upload a CSV first.",
        )

    relationships = _load_relationships(db, [ds.id for ds in all_datasets])

    cache_key = _cache_key("folder_query", current_user.id, folder_id, request, list(all_datasets), relationships)
    cached_data = _read_cache(cache_key)
    if cached_data:
        return _cached_event_stream(cached_data, request=request, current_user=current_user, db=db)

    try:
        # target_dataset=None → folder-scoped prompt
        schema_prompt = build_schema_prompt(None, all_datasets, relationships, folder_name=folder.name)
    except Exception as e:
        logger.error("Failed to build folder schema prompt: %s", e, exc_info=True)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Error building query context.")

    sql_query, results = await _generate_and_run_sql(
        schema_prompt=schema_prompt,
        request=request,
        allowed_tables={ds.table_name.lower() for ds in all_datasets},
        readonly_db=readonly_db,
        user_id=current_user.id,
        irrelevant_detail="Your question does not appear to be relevant to this folder's data.",
    )

    return _answer_event_stream(
        request=request,
        sql_query=sql_query,
        results=results,
        current_user=current_user,
        db=db,
        cache_key=cache_key,
    )
