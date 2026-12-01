"""One finite parsing boundary shared by source selection and original files."""
from pathlib import PurePosixPath
from app.contracts.episode_identity import EpisodeIdentityError, digest
from app.contracts.episode_source import RawEpisodeDeclaration
from app.domain import has_auto_exclusion
from app.services.resource_parsing import parse_resource_structure

CLAIM_PARSER_VERSION = 1
MAX_DECLARATION_TEXT_BYTES = 131072
MAX_DECLARATIONS = 128
MAX_DECLARED_EPISODES = 1000


def parse_declarations(text: str, *, file_name: bool = False) -> tuple[RawEpisodeDeclaration,...]:
    if not isinstance(text,str) or len(text.encode()) > MAX_DECLARATION_TEXT_BYTES:
        raise EpisodeIdentityError('source_declaration_oversized')
    if file_name:
        text=PurePosixPath(text).stem
    structure = parse_resource_structure(text,identity_claims=True)
    result: list[RawEpisodeDeclaration] = []
    for offset,work in enumerate(structure.works):
        scope = digest([CLAIM_PARSER_VERSION,offset,work.title])
        excluded = has_auto_exclusion(work.title)
        for season,episodes in [(group.season,group.episodes) for group in work.coverage_groups]+[(None,work.unseasoned_episodes)]:
            if not episodes:
                continue
            if len(episodes)>MAX_DECLARED_EPISODES or len(result)>=MAX_DECLARATIONS:
                raise EpisodeIdentityError('source_declaration_limit')
            result.append(RawEpisodeDeclaration(scope,work.title,season,episodes,excluded))
    return tuple(result)
