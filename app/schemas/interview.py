from datetime import datetime
from typing import Optional
from uuid import UUID

from pydantic import BaseModel, Field

from app.schemas.assessment import LanguageScoreSchema


# ---------- Candidate search ----------
class CandidateSummary(BaseModel):
    id: UUID
    name: str
    discipline: Optional[str] = None
    top_skills: list[LanguageScoreSchema] = []
    verified_documents_count: int = 0
    # How the verified documents were checked (see recruiter.py).
    qr_verified_count: int = 0
    admin_reviewed_count: int = 0
    ai_assisted_count: int = 0
    text_matched_count: int = 0
    # External profiles: "found" means the account exists, not that it is theirs.
    github_found: bool = False
    leetcode_found: bool = False
    linkedin_listed: bool = False
    verification_summary: str = ""


# ---------- Interview booking ----------
class InterviewCreate(BaseModel):
    student_id: UUID
    scheduled_at: datetime
    duration_minutes: int = Field(default=30, gt=0, le=240)
    mode: str = "online"  # "online" | "offline"
    location_or_link: Optional[str] = None
    notes: Optional[str] = None


class InterviewResponse(BaseModel):
    id: UUID
    student_id: UUID
    student_name: str
    scheduled_at: datetime
    duration_minutes: int
    mode: str
    location_or_link: Optional[str] = None
    notes: Optional[str] = None
    status: str

    class Config:
        from_attributes = True
