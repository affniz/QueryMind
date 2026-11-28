import logging

from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, Query
from sqlalchemy import select, or_
from sqlalchemy.orm import Session
from app.cache import purge_query_cache
from app.database import get_db, get_readonly_db, engine
from app.db_roles import QuerySandboxError, run_readonly_query
from app.models import Dataset, Folder, Relationship, User
from app.schemas import DatasetResponse, DatasetMoveFolder
from app.auth import get_current_user
from app.table_manager import (
    generate_table_name,
    create_dynamic_table,
    insert_into_dynamic_table,
    drop_dynamic_table,
    sanitize_column_name,
)
import pandas as pd
import io

logger = logging.getLogger(__name__)

router = APIRouter()

@router.post("/upload", response_model=DatasetResponse, status_code=status.HTTP_201_CREATED)
async def upload_csv(file:UploadFile=File(...),current_user: User = Depends(get_current_user),db:Session=Depends(get_db)):
    if not file.filename.endswith(".csv"):# type: ignore[union-attr]
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,detail="Only CSV files are accepted.")

    contents = await file.read()
    raw_buffer = io.BytesIO(contents)

    # --- First pass: schema inference on the first 1000 rows ---
    # Reading only a sample keeps memory usage low regardless of file size.
    try:
        df_sample = pd.read_csv(io.BytesIO(contents), nrows=1000)
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Could not parse CSV: {e}")

    if df_sample.empty:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,detail="Uploaded CSV is empty.")

    df_sample = df_sample.where(pd.notnull(df_sample), None)
    empty_columns = [col for col in df_sample.columns if df_sample[col].isnull().all()]
    if empty_columns:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"These columns are entirely empty: {empty_columns}. Please clean your CSV before uploading."
        )

    # Store sanitized column names to match the actual DB schema.
    # The LLM schema prompt uses these names, so they must match the table columns.
    column_types: dict[str, str] = {}
    for col in df_sample.columns:
        safe_name = sanitize_column_name(col)
        if safe_name in column_types:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Column name collision after sanitization: '{safe_name}' is produced by multiple columns. "
                       f"Please rename ambiguous columns before uploading."
            )
        column_types[safe_name] = str(df_sample[col].dtype)

    # Count total rows without loading the whole file into RAM
    raw_buffer.seek(0)
    total_rows = sum(1 for _ in raw_buffer) - 1  # subtract header row
    raw_buffer.seek(0)

    dataset = Dataset(
        name=file.filename,
        table_name="",
        row_count=total_rows,
        columns=column_types,
        user_id=current_user.id,
    )
    db.add(dataset)
    db.flush()

    table_name = generate_table_name(current_user.id, dataset.id, file.filename)  # type: ignore[arg-type]
    dataset.table_name = table_name
    try:
        create_dynamic_table(engine, table_name, df_sample, current_user.id)

        # --- Second pass: chunked ingestion ---
        # Stream the full file in 10k-row chunks so even gigabyte-scale CSVs
        # never require loading more than one chunk into RAM at a time.
        raw_buffer.seek(0)
        chunk_iter = pd.read_csv(raw_buffer, chunksize=10_000)
        for chunk in chunk_iter:
            chunk = chunk.where(pd.notnull(chunk), None)
            insert_into_dynamic_table(engine, table_name, chunk)
    except Exception as e:
        db.rollback()
        drop_dynamic_table(engine, table_name)
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,detail=f"Failed to create table for dataset: {str(e)}")

    db.commit()
    db.refresh(dataset)

    return dataset

@router.get("/",response_model=list[DatasetResponse])
async def get_datasets(current_user: User = Depends(get_current_user),db:Session=Depends(get_db),
    skip: int = Query(0, ge=0, description="Number of datasets to skip"),
    limit: int = Query(20, ge=1, le=100, description="Max datasets to return")):
    datasets = db.execute(select(Dataset).where(Dataset.user_id == current_user.id).offset(skip).limit(limit)).scalars().all()
    return datasets

@router.get("/{dataset_id}",response_model=DatasetResponse)
async def get_dataset(dataset_id:int,current_user: User = Depends(get_current_user),db:Session=Depends(get_db)):
    dataset = db.execute(select(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == current_user.id)).scalar_one_or_none()
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,detail=f"Dataset with id {dataset_id} not found.")
    return dataset

@router.get("/{dataset_id}/preview")
def preview_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    readonly_db: Session = Depends(get_readonly_db),
    limit: int = Query(10, ge=1, le=100, description="Number of rows to preview"),
):
    dataset = db.execute(
        select(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == current_user.id)
    ).scalar_one_or_none()
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Dataset {dataset_id} not found.")

    try:
        rows = run_readonly_query(
            readonly_db,
            current_user.id,
            f'SELECT * FROM "{dataset.table_name}" LIMIT :limit',
            {"limit": limit},
        )
    except QuerySandboxError as e:
        logger.error("Query sandbox unavailable for preview: %s", e)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The query sandbox is not configured. Run `python -m app.setup_readonly`.",
        )

    return {"dataset_id": dataset_id, "table_name": dataset.table_name, "rows": [
        {k: v for k, v in r.items() if k != "_record_id"} for r in rows
    ]}


@router.delete("/{dataset_id}")
async def delete_dataset(dataset_id:int,current_user: User = Depends(get_current_user),db:Session=Depends(get_db)):
    dataset = db.execute(select(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == current_user.id)).scalar_one_or_none()
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,detail=f"Dataset with id {dataset_id} not found.")
    
    relationships = db.execute(select(Relationship).where(or_(Relationship.source_dataset_id == dataset_id, Relationship.target_dataset_id == dataset_id))).scalars().all()
    for rel in relationships:
        db.delete(rel)
    
    drop_dynamic_table(engine, dataset.table_name)

    db.delete(dataset)
    db.commit()
    # Cached answers contain rows from this dataset; don't keep serving them.
    purge_query_cache(current_user.id, dataset_id)
    return {"message":f"Dataset {dataset_id} deleted successfully."}


@router.patch("/{dataset_id}/folder", response_model=DatasetResponse)
async def move_dataset_to_folder(
    dataset_id: int,
    body: DatasetMoveFolder,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    dataset = db.execute(
        select(Dataset).where(Dataset.id == dataset_id, Dataset.user_id == current_user.id)
    ).scalar_one_or_none()
    if not dataset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Dataset {dataset_id} not found.")

    if body.folder_id is not None:
        folder = db.execute(
            select(Folder).where(Folder.id == body.folder_id, Folder.user_id == current_user.id)
        ).scalar_one_or_none()
        if not folder:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Folder {body.folder_id} not found.")

    dataset.folder_id = body.folder_id
    db.commit()
    db.refresh(dataset)
    return dataset