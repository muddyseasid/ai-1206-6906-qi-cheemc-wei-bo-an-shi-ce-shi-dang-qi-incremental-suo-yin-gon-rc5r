"""Power-amplifier fault tombstones and strict half-open [start, end) schedule revoker."""

from .contracts import (
    AmpFaultRecord,
    RevocationBatchResult,
    RevokedSlotRejection,
    WindowCheckResult,
)
from .service import AmpFaultRevokerService, windows_overlap

__all__ = [
    "AmpFaultRecord",
    "AmpFaultRevokerService",
    "RevocationBatchResult",
    "RevokedSlotRejection",
    "WindowCheckResult",
    "windows_overlap",
]
