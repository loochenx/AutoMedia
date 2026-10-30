"""One identity projection. This package owns no network client or worker."""
from .resolver import EpisodeResolver
from .store import EpisodeIdentityStore

__all__ = ['EpisodeResolver', 'EpisodeIdentityStore']

# The compatibility release can decode V2, but must never run the old stages on it.
EXECUTION_SUPPORTED = False
