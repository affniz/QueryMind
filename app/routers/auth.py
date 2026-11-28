from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session
from sqlalchemy import select
from app.database import get_db
from app import models, schemas
from app.rate_limiter import (
    check_login_allowed,
    clear_failed_logins,
    login_throttle_key,
    record_failed_login,
)
from app.utils import hash_password, verify_password
from app.auth import create_access_token

router = APIRouter(prefix="/auth", tags=["auth"])

# These endpoints are plain `def` so FastAPI runs them in its threadpool:
# bcrypt is deliberately slow and would otherwise block the event loop.

_DUMMY_HASH = hash_password("timing-equaliser-not-a-real-password")


@router.post("/register", response_model=schemas.UserOut, status_code=status.HTTP_201_CREATED)
def register(user: schemas.UserCreate, db: Session = Depends(get_db)):
    existing = db.execute(select(models.User).where(models.User.email == user.email)).scalar_one_or_none()
    if existing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email already registered"
        )
    new_user = models.User(
        email=user.email,
        hashed_password=hash_password(user.password)
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    return new_user


@router.post("/login", response_model=schemas.Token)
def login(request: Request, form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    throttle_key = login_throttle_key(request, form.username)
    check_login_allowed(throttle_key)

    user = db.execute(select(models.User).where(models.User.email == form.username)).scalar_one_or_none()
    # Always run bcrypt so response time doesn't reveal whether the email exists.
    password_ok = verify_password(form.password, user.hashed_password if user else _DUMMY_HASH)
    if not user or not password_ok:
        record_failed_login(throttle_key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    clear_failed_logins(throttle_key)
    token = create_access_token(data={"sub": user.email})
    return {"access_token": token, "token_type": "bearer"}
