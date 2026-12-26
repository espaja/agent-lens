"""Shared HTTP and domain API error types for Backread."""

from __future__ import annotations

from typing import Any, Dict, Optional


class LensApiError(Exception):
    """Structured API error carrying a machine-readable code and HTTP status."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = int(status_code)
        self.extra: Dict[str, Any] = dict(extra) if extra else {}
