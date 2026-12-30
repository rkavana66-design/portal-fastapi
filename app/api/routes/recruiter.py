import html
import os
from datetime import datetime, timezone
from uuid import UUID
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.api.deps import require_role
from app.models.models import (
    User, UserRole, Student, Recruiter, RecruiterOrg, Skill, Interview, SearchLog,
)
from app.schemas.student import StudentProfileResponse
from app.schemas.interview import CandidateSummary, InterviewCreate, InterviewResponse
from app.services.language_scores import compute_language_scores, top_language_scores
from app.core.config import settings
from app.core.rate_limit import limiter
from app.utils.email import send_email

router = APIRouter(prefix="/api/recruiter", tags=["recruiter"])

UPLOAD_ROOT = Path(settings.upload_dir)
# Public address of this backend, used to build photo links that users'
# browsers can actually open.
BACKEND_BASE_URL = "https://portal-fastapi.onrender.com"

MAX_RESULTS = 50
# When a minimum score is requested we must look at more students than we
# return, because the score filter runs after the database query.
SCORE_FILTER_SCAN_LIMIT = 300

LABEL_TEXT = {
    "qr_verified": "QR verified: the issuer's own verification link was checked.",
    "admin_reviewed": "Admin reviewed: a portal admin checked this document.",
    "ai_assisted": "AI-assisted: read by AI, not confirmed by the issuer.",
    "text_matched": "Text matched: name and issuer found on the document, not confirmed by the issuer.",
}


def _photo_url(student: Student) -> str | None:
    if not student.profile_photo_path:
        return None
    try:
        relative = Path(student.profile_photo_path).relative_to(UPLOAD_ROOT).as_posix()
    except ValueError:
        # The stored path is outside the uploads folder: show no photo
        # instead of failing the whole request.
        return None
    return f"{BACKEND_BASE_URL}/uploads/{relative}"


# ---------- Verification labels ----------
def _document_label(document) -> str | None:
    """How a verified document was checked. None means it is not verified."""
    if document.verification_status != "verified":
        return None
    details = document.verification_details
    if not isinstance(details, dict):
        details = {}
    if details.get("manually_reviewed_by"):
        return "admin_reviewed"
    if document.qr_found or details.get("qr_found"):
        return "qr_verified"
    if details.get("ai_review"):
        return "ai_assisted"
    return "text_matched"


def _label_counts(documents) -> dict:
    counts = {"qr_verified": 0, "admin_reviewed": 0, "ai_assisted": 0, "text_matched": 0}
    for document in documents:
        label = _document_label(document)
        if label:
            counts[label] += 1
    return counts


def _summary_text(counts: dict, student: Student) -> str:
    parts = []
    if counts["qr_verified"]:
        parts.append(f"{counts['qr_verified']} QR verified")
    if counts["admin_reviewed"]:
        parts.append(f"{counts['admin_reviewed']} admin reviewed")
    if counts["ai_assisted"]:
        parts.append(f"{counts['ai_assisted']} AI-assisted")
    if counts["text_matched"]:
        parts.append(f"{counts['text_matched']} text matched")
    if student.github_username:
        parts.append("GitHub account found")
    if student.leetcode_username:
        parts.append("LeetCode account found")
    return " · ".join(parts)


# ---------- Recruiter approval (controlled from Render settings) ----------
def _csv_env(name: str) -> set[str]:
    return {item.strip().lower() for item in os.environ.get(name, "").split(",") if item.strip()}


def _is_approved_recruiter(email: str) -> bool:
    """
    A recruiter is approved if their exact email is in APPROVED_RECRUITER_EMAILS,
    or their email domain is in APPROVED_RECRUITER_DOMAINS (comma separated).
    With neither setting, nobody is approved.
    """
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    if email in _csv_env("APPROVED_RECRUITER_EMAILS"):
        return True
    return email.split("@")[-1] in _csv_env("APPROVED_RECRUITER_DOMAINS")


def get_current_recruiter(
    current_user: User = Depends(require_role(UserRole.recruiter)),
    db: Session = Depends(get_db),
) -> Recruiter:
    recruiter = db.query(Recruiter).filter(Recruiter.user_id == current_user.id).first()
    if recruiter is None:
        raise HTTPException(status_code=404, detail="Recruiter profile not found for this account")
    if not _is_approved_recruiter(current_user.email):
        raise HTTPException(
            status_code=403,
            detail="Your recruiter account is waiting for approval from the portal admin.",
        )
    return recruiter


def _notify_student_of_interview(db: Session, recruiter: Recruiter, student: Student) -> None:
    """
    Emails the student that an interview was scheduled. The recruiter's own
    notes and links are deliberately NOT included, so the portal can't be
    used to send arbitrary text or links to students.
    """
    try:
        student_user = db.query(User).filter(User.id == student.user_id).first()
        if student_user is None or not student_user.email:
            return
        org = db.query(RecruiterOrg).filter(RecruiterOrg.id == recruiter.org_id).first()
        org_name = html.escape(org.name if org and org.name else "a company")
        recruiter_name = html.escape(recruiter.name or "A recruiter")
        student_name = html.escape(student.name or "there")
        body = (
            f"<p>Hello {student_name},</p>"
            f"<p>{recruiter_name} from {org_name} has scheduled an interview with you "
            f"on the Placement Portal.</p>"
            f"<p>Log in to the portal to see the date, time and details.</p>"
        )
        send_email(student_user.email, "New interview request — Placement Portal", body)
    except Exception as e:
        # A failed email must never stop the interview from being saved.
        print(f"[RECRUITER] Could not send interview email: {e}", flush=True)


# ---------- a) SEARCH CANDIDATES ----------
@router.get("/candidates", response_model=list[CandidateSummary])
def search_candidates(
    q: str | None = None,
    discipline: str | None = None,
    min_score: float | None = None,
    recruiter: Recruiter = Depends(get_current_recruiter),
    db: Session = Depends(get_db),
):
    # Log this search for the skill-demand dashboard — only when there's an
    # actual query, since a bare discipline-only browse isn't a meaningful
    # "skill" signal on its own.
    if q:
        db.add(SearchLog(recruiter_id=recruiter.id, query_text=q, discipline=discipline))
        db.commit()

    query = db.query(Student)

    if discipline:
        query = query.filter(Student.discipline == discipline)

    if q:
        pattern = f"%{q}%"
        matching_student_ids = (
            db.query(Skill.student_id).filter(Skill.name.ilike(pattern)).subquery()
        )
        query = query.filter(
            or_(Student.name.ilike(pattern), Student.id.in_(matching_student_ids))
        )

    fetch_limit = SCORE_FILTER_SCAN_LIMIT if min_score is not None else MAX_RESULTS
    students = query.order_by(Student.name).limit(fetch_limit).all()

    results: list[CandidateSummary] = []
    for student in students:
        scores = compute_language_scores(db, student.id)
        top = top_language_scores(scores, limit=3)

        if min_score is not None:
            best = max((s.percent for s in scores), default=0)
            if best < min_score:
                continue

        counts = _label_counts(student.documents)
        results.append(
            CandidateSummary(
                id=student.id,
                name=student.name,
                discipline=student.discipline,
                top_skills=top,
                verified_documents_count=sum(counts.values()),
                qr_verified_count=counts["qr_verified"],
                admin_reviewed_count=counts["admin_reviewed"],
                ai_assisted_count=counts["ai_assisted"],
                text_matched_count=counts["text_matched"],
                github_found=bool(student.github_username),
                leetcode_found=bool(student.leetcode_username),
                linkedin_listed=bool(student.linkedin_url),
                verification_summary=_summary_text(counts, student),
            )
        )
        if len(results) >= MAX_RESULTS:
            break

    return results


# ---------- b) CANDIDATE RESUME ----------
@router.get("/candidate/{student_id}/resume", response_model=StudentProfileResponse)
def get_candidate_resume(
    student_id: UUID,
    recruiter: Recruiter = Depends(get_current_recruiter),
    db: Session = Depends(get_db),
):
    student = db.query(Student).filter(Student.id == student_id).first()
    if student is None:
        raise HTTPException(status_code=404, detail="Candidate not found")

    verified_count = sum(1 for d in student.documents if d.verification_status == "verified")

    # Reuses the exact same response shape students see on their own profile —
    # a recruiter gets the same resume, not a separate/duplicated view that
    # could drift out of sync.
    return StudentProfileResponse(
        id=student.id,
        user_id=student.user_id,
        name=student.name,
        discipline=student.discipline,
        college=student.college,
        year_of_study=None,
        cgpa=None,
        github_url=student.github_url,
        github_username=student.github_username,
        linkedin_url=student.linkedin_url,
        leetcode_url=student.leetcode_url,
        leetcode_username=student.leetcode_username,
        leetcode_rating=student.leetcode_rating,
        portfolio_url=student.portfolio_url,
        summary=student.summary,
        profile_photo_url=_photo_url(student),
        documents=student.documents,
        skills=student.skills,
        projects=student.projects,
        verified_documents_count=verified_count,
        language_scores=compute_language_scores(db, student.id),
    )


# ---------- b2) CANDIDATE VERIFICATION SUMMARY ----------
@router.get("/candidate/{student_id}/verification-summary")
def get_candidate_verification_summary(
    student_id: UUID,
    recruiter: Recruiter = Depends(get_current_recruiter),
    db: Session = Depends(get_db),
):
    """How each of this candidate's claims was checked, in plain labels."""
    student = db.query(Student).filter(Student.id == student_id).first()
    if student is None:
        raise HTTPException(status_code=404, detail="Candidate not found")

    documents = []
    not_verified = 0
    for document in student.documents:
        label = _document_label(document)
        if label is None:
            not_verified += 1
            continue
        doc_type = getattr(document.type, "value", document.type)
        documents.append({
            "document_id": str(document.id),
            "type": str(doc_type),
            "label": label,
            "label_text": LABEL_TEXT[label],
            "issuer_domain": document.qr_domain if label == "qr_verified" else None,
            "added_at": document.created_at.isoformat() if document.created_at else None,
        })

    return {
        "student_id": str(student.id),
        "name": student.name,
        "verified_documents": documents,
        "documents_not_verified": not_verified,
        "profiles": {
            "github": {
                "status": "account_found" if student.github_username else "not_checked",
                "text": "GitHub account found. This does not prove the account belongs to the student."
                if student.github_username else "GitHub not checked.",
            },
            "leetcode": {
                "status": "account_found" if student.leetcode_username else "not_checked",
                "text": "LeetCode account found. This does not prove the account belongs to the student."
                if student.leetcode_username else "LeetCode not checked.",
            },
            "linkedin": {
                "status": "listed" if student.linkedin_url else "not_provided",
                "text": "LinkedIn link listed by the student. Not verified."
                if student.linkedin_url else "No LinkedIn link.",
            },
        },
    }


# ---------- c) BOOK INTERVIEW ----------
@router.post("/interviews", response_model=InterviewResponse)
def schedule_interview(
    payload: InterviewCreate,
    recruiter: Recruiter = Depends(get_current_recruiter),
    db: Session = Depends(get_db),
):
    # At most 10 interview bookings per recruiter per hour.
    limiter.check(f"interview:{recruiter.id}", 10, 3600)

    student = db.query(Student).filter(Student.id == payload.student_id).first()
    if student is None:
        raise HTTPException(status_code=404, detail="Candidate not found")

    if payload.mode not in ("online", "offline"):
        raise HTTPException(status_code=400, detail="mode must be 'online' or 'offline'")

    scheduled_at = payload.scheduled_at
    if scheduled_at.tzinfo is None:
        scheduled_at = scheduled_at.replace(tzinfo=timezone.utc)
    if scheduled_at <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Interview time must be in the future.")

    interview = Interview(
        recruiter_id=recruiter.id,
        student_id=student.id,
        scheduled_at=payload.scheduled_at,
        duration_minutes=payload.duration_minutes,
        mode=payload.mode,
        location_or_link=payload.location_or_link,
        notes=payload.notes,
    )
    db.add(interview)
    db.commit()
    db.refresh(interview)

    _notify_student_of_interview(db, recruiter, student)

    return InterviewResponse(
        id=interview.id,
        student_id=interview.student_id,
        student_name=student.name,
        scheduled_at=interview.scheduled_at,
        duration_minutes=interview.duration_minutes,
        mode=interview.mode,
        location_or_link=interview.location_or_link,
        notes=interview.notes,
        status=interview.status,
    )


# ---------- d) UPCOMING INTERVIEWS ----------
@router.get("/interviews", response_model=list[InterviewResponse])
def list_upcoming_interviews(
    recruiter: Recruiter = Depends(get_current_recruiter),
    db: Session = Depends(get_db),
):
    interviews = (
        db.query(Interview)
        .filter(Interview.recruiter_id == recruiter.id)
        .filter(Interview.status == "scheduled")
        .order_by(Interview.scheduled_at)
        .all()
    )

    results = []
    for interview in interviews:
        student = db.query(Student).filter(Student.id == interview.student_id).first()
        results.append(
            InterviewResponse(
                id=interview.id,
                student_id=interview.student_id,
                student_name=student.name if student else "Unknown candidate",
                scheduled_at=interview.scheduled_at,
                duration_minutes=interview.duration_minutes,
                mode=interview.mode,
                location_or_link=interview.location_or_link,
                notes=interview.notes,
                status=interview.status,
            )
        )
    return results
