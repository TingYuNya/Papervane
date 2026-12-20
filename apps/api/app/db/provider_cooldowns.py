from sqlalchemy import BigInteger, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class PublicProviderCooldown(Base):
    """Only limited public endpoints have rows. Timestamps are UTC epoch milliseconds."""

    __tablename__ = "public_provider_cooldowns"

    scope: Mapped[str] = mapped_column(String(64), primary_key=True)
    until_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
    strikes: Mapped[int] = mapped_column(Integer, nullable=False)
    probe_until_ms: Mapped[int] = mapped_column(BigInteger, nullable=False)
