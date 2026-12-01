"""Original declarations are not rewritten by a later file observation."""
from dataclasses import dataclass
from pathlib import PurePosixPath
import re
from app.contracts.episode_identity import CoordinateQuery, EpisodeIdentityError


@dataclass(frozen=True)
class RawEpisodeDeclaration:
    work_scope: str
    title: str
    season: int | None
    episodes: tuple[int,...]
    excluded: bool


@dataclass(frozen=True)
class OriginalFileObservation:
    file_id: str
    original_relative_path: str
    size: int | None
    provider_digest: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.original_relative_path,str):
            raise EpisodeIdentityError('original_file_observation_invalid')
        path=PurePosixPath(self.original_relative_path)
        if (not self.file_id or not isinstance(self.file_id,str) or len(self.file_id)>256
                or not self.original_relative_path or len(self.original_relative_path)>4096 or '\x00' in self.original_relative_path
                or path.is_absolute() or '..' in path.parts or str(path)!=self.original_relative_path
                or self.size is not None and (type(self.size) is not int or self.size<0)
                or self.provider_digest is not None and (not isinstance(self.provider_digest,str) or not re.fullmatch('[a-fA-F0-9]{40}',self.provider_digest))):
            raise EpisodeIdentityError('original_file_observation_invalid')


@dataclass(frozen=True)
class ObservedFileMatch:
    file: OriginalFileObservation
    episode_ids: tuple[str,...]
    state: str
    reason: str
    query: CoordinateQuery | None = None
    dependency_sha256: str | None = None
