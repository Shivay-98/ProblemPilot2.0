"""User model — authentication, profile, and settings."""
import uuid
from typing import Optional
from datetime import datetime, timezone
from sqlalchemy import String, Boolean, DateTime, Text, JSON
from sqlalchemy.orm import Mapped, mapped_column, relationship
from backend.database import Base, safe_iso


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    hashed_password: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

    # Operating mode preference: autonomous | guided | hybrid
    operating_mode: Mapped[str] = mapped_column(String(20), default="hybrid")

    # Authorization role: 'user' | 'admin'
    role: Mapped[str] = mapped_column(String(20), default="user")

    # Quota tier: 'free' | 'pro' | 'enterprise'
    tier: Mapped[str] = mapped_column(String(20), default="free")

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    # Settings stored as JSON
    preferences: Mapped[dict] = mapped_column(JSON, default=dict)

    # GitHub integration
    github_access_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    github_username: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    github_connected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    github_oauth_state: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)

    def set_github_token(self, token: Optional[str]):
        """Encrypt token before persisting at rest."""
        from backend.security import encrypt_credential
        self.github_access_token = encrypt_credential(token) if token else None

    def get_github_token(self) -> Optional[str]:
        """Decrypt token from storage at rest."""
        from backend.security import decrypt_credential
        return decrypt_credential(self.github_access_token) if self.github_access_token else None

    # Relationships
    projects = relationship("Project", back_populates="owner", cascade="all, delete-orphan")
    research_sessions = relationship("ResearchSession", back_populates="owner", cascade="all, delete-orphan")

    def to_dict(self):
        return {
            "id": self.id,
            "email": self.email,
            "username": self.username,
            "full_name": self.full_name,
            "name": self.full_name or self.username,
            "operating_mode": self.operating_mode,
            "role": self.role,
            "tier": self.tier,
            "is_admin": self.is_admin,
            "is_active": self.is_active,
            "created_at": safe_iso(self.created_at),
            "github_connected": bool(self.github_access_token),
            "github_username": self.github_username,
            "preferences": self.preferences or {},
        }
