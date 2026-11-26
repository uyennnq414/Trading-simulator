from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class QualityFinding:
    code: str
    detail: str


def quote_quality(*, observed_at: datetime, now: datetime, max_age_seconds: int) -> tuple[QualityFinding, ...]:
    """Check timestamp freshness in O(1); caller sets the configured freshness limit."""
    if max_age_seconds < 0:
        raise ValueError("Maximum age cannot be negative.")
    if (observed_at.tzinfo is None or observed_at.utcoffset() is None
            or now.tzinfo is None or now.utcoffset() is None):
        raise ValueError("Timestamps must be timezone-aware.")
    age = (now - observed_at).total_seconds()
    if age < 0:
        return (QualityFinding("FUTURE_TIMESTAMP", "Observation time is later than validation time."),)
    if age > max_age_seconds:
        return (QualityFinding("STALE_QUOTE", f"Quote age {int(age)}s exceeds {max_age_seconds}s."),)
    return ()
