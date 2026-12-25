import os
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

_BEIJING = ZoneInfo("Asia/Shanghai")


def logical_today() -> date:
    """Return the pipeline business date without changing the physical clock."""
    raw_configured = os.environ.get("PIPELINE_EFFECTIVE_DATE")
    if raw_configured is None or not raw_configured.strip():
        raw_configured = os.environ.get("EFFECTIVE_DATE")
    configured = raw_configured.strip() if raw_configured is not None else ""
    if configured:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", configured):
            raise ValueError(
                f"Invalid pipeline effective date {configured!r}; expected YYYY-MM-DD"
            )
        try:
            return date.fromisoformat(configured)
        except ValueError as exc:
            raise ValueError(
                f"Invalid pipeline effective date {configured!r}; expected YYYY-MM-DD"
            ) from exc
    return datetime.now(_BEIJING).date()


def logical_date_text() -> str:
    return logical_today().isoformat()
