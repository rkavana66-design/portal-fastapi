import os
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.models.models import User, Student, Recruiter, RecruiterOrg, EmailVerification, UserRole
from app.schemas.auth import (
    SignupRequest, LoginRequest, TokenResponse, MessageResponse,
    ForgotPasswordRequest, ResetPasswordRequest, ResendVerificationRequest,
)
from app.core.security import (
    hash_password, verify_password, create_access_token,
    generate_raw_token, hash_token,
)
from app.core.rate_limit import limiter, client_ip
from app.utils.email import send_email, verification_email_html, reset_password_email_html
from app.core.config import settings

router = APIRouter(prefix="/api/auth", tags=["auth"])

FREE_EMAIL_DOMAINS = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"}

VERIFY_TOKEN_HOURS = 24
RESET_TOKEN_HOURS = 1


def _csv_env(name: str) -> set[str]:
    return {item.strip().lower() for item in os.environ.get(name, "").split(",") if item.strip()}


def _create_verification_token(db: Session, user: User, purpose: str, hours: int) -> str:
    raw_token = generate_raw_token()
    record = EmailVerification(
        user_id=user.id,
        token_hash=hash_token(raw_token),
        purpose=purpose,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=hours),
    )
    db.add(record)
    db.commit()
    return raw_token


# ---------- SIGNUP ----------
@router.post("/signup", response_model=MessageResponse, status_code=status.HTTP_201_CREATED)
def signup(payload: SignupRequest, request: Request, db: Session = Depends(get_db)):
    limiter.check(f"signup:{client_ip(request)}", 5, 3600)

    # Only students and recruiters can be created through public signup.
    # Admin accounts are never created here.
    if payload.role not in (UserRole.student, UserRole.recruiter):
        raise HTTPException(status_code=400, detail="That account type cannot be created here.")

    domain = payload.email.split("@")[1].lower()

    if payload.role == UserRole.recruiter and domain in FREE_EMAIL_DOMAINS:
        raise HTTPException(
            status_code=400,
            detail="Recruiters must sign up with a company email address, not a personal one.",
        )

    if db.query(User).filter(User.email == payload.email.lower()).first():
        raise HTTPException(status_code=409, detail="An account with this email already exists")

    user = User(
        email=payload.email.lower(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        is_verified=False,
    )
    db.add(user)
    db.flush()  # get user.id before commit

    if payload.role == UserRole.student:
        db.add(Student(user_id=user.id, name=payload.name, discipline=payload.discipline, college=payload.college))
    elif payload.role == UserRole.recruiter:
        org = db.query(RecruiterOrg).filter(RecruiterOrg.domain == domain).first()
        if org is None:
            org = RecruiterOrg(name=domain.split(".")[0].title(), domain=domain)
            db.add(org)
            db.flush()
        db.add(Recruiter(user_id=user.id, org_id=org.id, name=payload.name, designation=payload.designation))

    db.commit()
    db.refresh(user)

    raw_token = _create_verification_token(db, user, "verify_email", VERIFY_TOKEN_HOURS)
    link = f"{settings.client_url}/verify-email/{raw_token}"
    send_email(user.email, "Verify your email — Placement Portal", verification_email_html(link, payload.name))

    return MessageResponse(message="Account created. Check your email to verify your account before logging in.")


# ---------- VERIFY EMAIL ----------
@router.get("/verify-email/{token}", response_model=MessageResponse)
def verify_email(token: str, db: Session = Depends(get_db)):
    hashed = hash_token(token)
    record = (
        db.query(EmailVerification)
        .filter(
            EmailVerification.token_hash == hashed,
            EmailVerification.purpose == "verify_email",
            EmailVerification.used_at.is_(None),
            EmailVerification.expires_at > datetime.now(timezone.utc),
        )
        .first()
    )
    if record is None:
        raise HTTPException(status_code=400, detail="Verification link is invalid or has expired.")

    user = db.query(User).filter(User.id == record.user_id).first()
    user.is_verified = True
    record.used_at = datetime.now(timezone.utc)
    db.commit()

    return MessageResponse(message="Email verified. You can now log in.")


# ---------- RESEND VERIFICATION ----------
@router.post("/resend-verification", response_model=MessageResponse)
def resend_verification(payload: ResendVerificationRequest, request: Request, db: Session = Depends(get_db)):
    email = payload.email.lower()
    limiter.check(f"resend:{client_ip(request)}", 5, 3600)
    limiter.check(f"resend-email:{email}", 3, 3600)

    generic = MessageResponse(message="If that account exists and is unverified, a new link was sent.")
    user = db.query(User).filter(User.email == email).first()
    if user is None or user.is_verified:
        return generic

    raw_token = _create_verification_token(db, user, "verify_email", VERIFY_TOKEN_HOURS)
    link = f"{settings.client_url}/verify-email/{raw_token}"
    name = user.student.name if user.student else (user.recruiter.name if user.recruiter else "there")
    send_email(user.email, "Verify your email — Placement Portal", verification_email_html(link, name))
    return generic


# ---------- LOGIN ----------
@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    email = payload.email.lower()
    limiter.check(f"login-email:{email}", 8, 900)
    limiter.check(f"login-ip:{client_ip(request)}", 40, 900)

    user = db.query(User).filter(User.email == email).first()
    if user is None or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")

    if not user.is_verified:
        # Demo/testing only: emails listed in AUTO_VERIFY_EMAILS (a Render setting,
        # comma separated) are marked verified on a correct-password login.
        if email in _csv_env("AUTO_VERIFY_EMAILS"):
            user.is_verified = True
            db.commit()
        else:
            raise HTTPException(status_code=403, detail="Please verify your email before logging in.")

    limiter.reset(f"login-email:{email}")

    name = user.student.name if user.student else (user.recruiter.name if user.recruiter else "")
    token = create_access_token({"sub": str(user.id), "role": user.role.value, "email": user.email})

    return TokenResponse(access_token=token, role=user.role, name=name, email=user.email)


# ---------- FORGOT PASSWORD ----------
@router.post("/forgot-password", response_model=MessageResponse)
def forgot_password(payload: ForgotPasswordRequest, request: Request, db: Session = Depends(get_db)):
    email = payload.email.lower()
    limiter.check(f"forgot:{client_ip(request)}", 5, 3600)
    limiter.check(f"forgot-email:{email}", 3, 3600)

    generic = MessageResponse(message="If that email is registered, a reset link has been sent.")
    user = db.query(User).filter(User.email == email).first()
    if user is None:
        return generic

    raw_token = _create_verification_token(db, user, "reset_password", RESET_TOKEN_HOURS)
    link = f"{settings.client_url}/reset-password/{raw_token}"
    name = user.student.name if user.student else (user.recruiter.name if user.recruiter else "there")
    send_email(user.email, "Reset your password — Placement Portal", reset_password_email_html(link, name))
    return generic


# ---------- RESET PASSWORD ----------
@router.post("/reset-password/{token}", response_model=MessageResponse)
def reset_password(token: str, payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    hashed = hash_token(token)
    record = (
        db.query(EmailVerification)
        .filter(
            EmailVerification.token_hash == hashed,
            EmailVerification.purpose == "reset_password",
            EmailVerification.used_at.is_(None),
            EmailVerification.expires_at > datetime.now(timezone.utc),
        )
        .first()
    )
    if record is None:
        raise HTTPException(status_code=400, detail="Reset link is invalid or has expired.")

    user = db.query(User).filter(User.id == record.user_id).first()
    user.password_hash = hash_password(payload.password)
    record.used_at = datetime.now(timezone.utc)
    db.commit()

    return MessageResponse(message="Password updated. You can now log in with your new password.")

Fix 2: app/main.py (the path must be exactly app/main.py, not inside routes)

Open app → main.py and click the pencil icon.
Press Ctrl+A, then Delete.
Use the Copy button on the code block below, paste it in, and click Commit changes twice.
python
import os

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from app.db.session import Base, engine, SessionLocal
from app.models import models  # noqa: F401 — ensures models are registered before create_all
from app.models.models import User, UserRole
from app.api.routes import auth, examples, student, verification, assessment, recruiter, insights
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
