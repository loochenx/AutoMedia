"""Finite native-coordinate associations; no internal evidence in responses."""
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,model_validator
from .episode_api import EpisodeNumberingTarget,NativeEpisodeOutput

MAX_SQLITE_INT=2**63-1


class AssociationAPIModel(BaseModel):
    model_config=ConfigDict(extra='forbid')


class AssociationCoordinate(AssociationAPIModel):
    tmdbId: int=Field(gt=0,le=MAX_SQLITE_INT,strict=True)
    season: int=Field(ge=0,le=MAX_SQLITE_INT,strict=True)
    episode: int=Field(gt=0,le=MAX_SQLITE_INT,strict=True)


class AssociationEpisodePair(AssociationAPIModel):
    source: AssociationCoordinate
    target: AssociationCoordinate


class AssociationCommand(AssociationAPIModel):
    primaryTmdbId: int=Field(gt=0,le=MAX_SQLITE_INT,strict=True)
    secondaryTmdbId: int=Field(gt=0,le=MAX_SQLITE_INT,strict=True)
    confirmedPrimaryTmdbId: int=Field(gt=0,le=MAX_SQLITE_INT,strict=True)
    expectedPrimaryRevision: int=Field(ge=0,le=MAX_SQLITE_INT,strict=True)
    expectedSecondaryRevision: int=Field(ge=0,le=MAX_SQLITE_INT,strict=True)
    pairs: list[AssociationEpisodePair]=Field(default_factory=list,max_length=10000)

    @model_validator(mode='after')
    def primary_confirmation(self):
        if self.primaryTmdbId!=self.confirmedPrimaryTmdbId or self.primaryTmdbId==self.secondaryTmdbId:
            raise ValueError('请明确确认保留的主 TMDB')
        return self


class AssociationWithdrawal(AssociationAPIModel):
    expectedRevision: int=Field(ge=1,le=MAX_SQLITE_INT,strict=True)


class AssociationAccepted(AssociationAPIModel):
    id: str
    state: Literal['active','withdrawn']
    revision: int
    idempotent: bool=False
    held: int=0
    rematch: int=0
    unchanged: int=0


class AssociatedTMDB(AssociationAPIModel):
    tmdbId: int
    title: str
    primary: bool
    metadataComplete: bool
    metadataFresh: bool
    metadataFetchedAt: str | None
    nativeEpisodeCount: int
    mappedEpisodeCount: int


class AssociationSummary(AssociationAPIModel):
    id: str
    primaryTmdbId: int
    secondaryTmdbId: int
    revision: int
    state: Literal['active','withdrawn']


class EpisodeWorkView(AssociationAPIModel):
    seriesId: str
    requestedTmdbId: int
    primaryTmdbId: int | None
    revision: int
    executionState: Literal['disabled','preparing','enabled','blocked']
    executionSupported: bool
    commandsEnabled: bool
    members: list[AssociatedTMDB]=Field(default_factory=list,max_length=100)
    associations: list[AssociationSummary]=Field(default_factory=list,max_length=100)
    associationsTruncated: bool=False


class NativeEpisodeItem(AssociationAPIModel):
    native: NativeEpisodeOutput
    title: str | None
    airDate: str | None
    mappingState: Literal['mapped','unmapped','conflict','pending']
    reason: str
    target: EpisodeNumberingTarget | None=None


class NativeEpisodePage(AssociationAPIModel):
    tmdbId: int
    primaryTmdbId: int | None
    workRevision: int
    metadataRevision: int
    metadataFresh: bool
    metadataComplete: bool
    items: list[NativeEpisodeItem]=Field(default_factory=list,max_length=50)
    nextCursor: str | None=None


class IdentityMetadataAccepted(AssociationAPIModel):
    jobId: str
    state: str
    deduplicated: bool
