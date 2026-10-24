from __future__ import annotations
import logging
from functools import lru_cache

from app.services.resource_labels import (
    evidence_label as evidence_label,
)


try:
    from opencc import OpenCC
except ImportError:  # pragma: no cover - compatibility fallback is intentional.
    OpenCC = None


logger = logging.getLogger("resource_catalog")

# A share leaves the candidate pool for good only on an explicit verdict.
# `share_unavailable_confirmed` is the one two sources agreed on: 115 refused
# it and PanSou independently reported the link dead.
PERMANENT_SHARE_CODES = frozenset(
    {"share_expired", "share_cancelled", "share_unavailable_confirmed"}
)


@lru_cache(maxsize=1)
def title_converters():
    """Share initialized, read-only conversion dictionaries within one process."""
    if OpenCC is None:
        return None, None
    simplified, traditional = OpenCC("s2t"), OpenCC("t2s")
    # OpenCC.convert lazily fills dictionaries. Complete that mutation here;
    # callers only convert text and never reconfigure these shared instances.
    simplified.convert("")
    traditional.convert("")
    return simplified, traditional
