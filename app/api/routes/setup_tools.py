import hmac
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.models import User
from app.core.rate_limit import limiter, client_ip

router = APIRouter(prefix="/api/setup", tags=["setup"])


def _check_key(request: Request, provided: str) -> None:
    """The tools only work while SETUP_KEY is set in Render (16+ characters)."""
    limiter.check(f"setup:{client_ip(request)}", 10, 900)
    expected = os.environ.get("SETUP_KEY", "")
    if len(expected) < 16:
        raise HTTPException(status_code=404, detail="Not found")
    if not hmac.compare_digest((provided or "").encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Wrong key")


class SetupRequest(BaseModel):
    setup_key: str
    email: str | None = None


@router.post("/verify-user")
def verify_user(payload: SetupRequest, request: Request, db: Session = Depends(get_db)):
    _check_key(request, payload.setup_key)
    if not payload.email:
        raise HTTPException(status_code=400, detail="email is required")
    user = db.query(User).filter(User.email == payload.email.strip().lower()).first()
    if user is None:
        raise HTTPException(status_code=404, detail="No user with that email")
    user.is_verified = True
    db.commit()
    return {"message": f"{user.email} is now verified"}


@router.post("/list-users")
def list_users(payload: SetupRequest, request: Request, db: Session = Depends(get_db)):
    _check_key(request, payload.setup_key)
    users = db.query(User).order_by(User.email).limit(200).all()
    return [
        {
            "email": u.email,
            "role": u.role.value if hasattr(u.role, "value") else str(u.role),
            "verified": bool(u.is_verified),
        }
        for u in users
    ]

Step 2: Replace app/main.py so it loads the new file

Open app → main.py, click the pencil icon, press Ctrl+A, then Delete.
Paste only the code below, and click Commit changes twice.
python
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.db.session import Base, engine, SessionLocal
from app.models import models  # noqa: F401 — ensures models are registered before create_all
from app.models.models import User, UserRole
from app.api.routes import (
    auth, examples, student, verification, assessment, recruiter, insights, setup_tools,
)
from app.core.config import settings
from app.core.security import hash_password

ADMIN_EMAIL = "admin@setuportal.org"

app = FastAPI(title="Placement Portal — Auth Service")

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.client_url],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# For a hackathon, create_all is fine to get moving fast.
# Switch to Alembic migrations (`alembic upgrade head`) once the schema stabilizes.
Base.metadata.create_all(bind=engine)

# Serves uploaded files (profile photos, certificates) at /uploads/...
app.mount("/uploads", StaticFiles(directory=settings.upload_dir), name="uploads")

app.include_router(auth.router)
app.include_router(examples.router)
app.include_router(student.router)
app.include_router(verification.router)
app.include_router(verification.student_alias_router)
app.include_router(assessment.router)
app.include_router(recruiter.router)
app.include_router(insights.router)
app.include_router(setup_tools.router)


@app.on_event("startup")
def one_time_setup_from_env():
    """
    One-time setup driven by environment variables, so secrets never appear in
    code or chat. Set the variables on Render, let the service restart, check
    the logs, then DELETE the variables.

    ADMIN_NEW_PASSWORD (min 12 characters): creates the admin account if it
        doesn't exist, or changes its password if it does.
    SEED_ASSESSMENT_DATA=1: loads the sample assessment tests. Safe to repeat;
        tests that already exist are skipped.
    """
    new_password = os.environ.get("ADMIN_NEW_PASSWORD")
    if new_password:
        if len(new_password) < 12:
            print("ADMIN_NEW_PASSWORD ignored: it must be at least 12 characters.", flush=True)
        else:
            db = SessionLocal()
            try:
                admin_user = db.query(User).filter(User.email == ADMIN_EMAIL).first()
                if admin_user is None:
                    db.add(User(
                        email=ADMIN_EMAIL,
                        password_hash=hash_password(new_password),
                        role=UserRole.admin,
                        is_verified=True,
                    ))
                    db.commit()
                    print("Admin account created. Now delete ADMIN_NEW_PASSWORD on Render.", flush=True)
                elif admin_user.role == UserRole.admin:
                    admin_user.password_hash = hash_password(new_password)
                    db.commit()
                    print("Admin password updated. Now delete ADMIN_NEW_PASSWORD on Render.", flush=True)
                else:
                    print("ADMIN_NEW_PASSWORD ignored: that email belongs to a non-admin account.", flush=True)
            finally:
                db.close()

    if os.environ.get("SEED_ASSESSMENT_DATA") == "1":
        try:
            from scripts.seed_assessment_data import seed
            seed()
            print("Assessment tests loaded. Now delete SEED_ASSESSMENT_DATA on Render.", flush=True)
        except Exception as e:
            print(f"Seeding failed: {e}", flush=True)


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.get("/api/health/db")
def health_db():
    """Runs one tiny query, so the database counts as 'accessed'."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return {"status": "ok", "database": "ok"}
    except Exception as e:
        print(f"[HEALTH] Database check failed: {e}", flush=True)
        raise HTTPException(status_code=503, detail="Database not reachable")
