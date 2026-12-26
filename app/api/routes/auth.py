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
