"""Additive numbering contracts; internal proof and image digests stay private."""
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .episode_identity import NumberingMode, ResolutionStatus


class EpisodeAPIModel(BaseModel):
    model_config=ConfigDict(extra='forbid')


class EpisodeCoordinate(EpisodeAPIModel):
    season: int=Field(ge=0)
    episode: int=Field(ge=1)


class NativeEpisodeOutput(EpisodeCoordinate):
    tmdbId: int=Field(gt=0)


class EpisodeConfirmationTarget(EpisodeAPIModel):
    declaredEpisode: int=Field(gt=0)
    episodeId: str
    output: NativeEpisodeOutput


class NumberingChoice(EpisodeAPIModel):
    mode: NumberingMode='auto'
    variantId: str | None=Field(default=None,max_length=300)
    sourceTmdbId: int | None=Field(default=None,gt=0)

    @model_validator(mode='after')
    def consistent_mode(self):
        if (self.variantId is not None and self.mode not in ('continuous','seasonal')
                or self.sourceTmdbId is not None and self.mode!='native'):
            raise ValueError('编号方案参数不一致')
        return self


class NumberingOption(NumberingChoice):
    label: str


class EpisodeResolutionCommand(NumberingChoice):
    originId: str=Field(min_length=1,max_length=128)
    statementId: str=Field(min_length=36,max_length=36)
    episodes: list[int]=Field(min_length=1,max_length=1000)
    expectedRevision: int=Field(ge=1)
    expectedTargets: list[EpisodeConfirmationTarget]=Field(default_factory=list,max_length=1000)

    @model_validator(mode='after')
    def valid_episodes(self):
        if len(set(self.episodes))!=len(self.episodes) or any(type(n) is not int or n<1 for n in self.episodes):
            raise ValueError('原始集号无效')
        if self.mode!='auto' and (len(self.expectedTargets)!=len(self.episodes)
                or {t.declaredEpisode for t in self.expectedTargets}!=set(self.episodes)):
            raise ValueError('请先预览并确认每一集的目标')
        return self


class EpisodeResolutionAccepted(EpisodeAPIModel):
    statementId: str
    revision: int
    status: ResolutionStatus


class EpisodeNumberingTarget(EpisodeAPIModel):
    episodeId: str
    output: NativeEpisodeOutput | None=None
    continuous: list[EpisodeCoordinate]=Field(default_factory=list)
    seasonal: list[EpisodeCoordinate]=Field(default_factory=list)


class SourcePendingDecision(EpisodeAPIModel):
    id: str
    updatedAt: str
    proposalToken: str


class EpisodeSourceResolution(EpisodeAPIModel):
    pendingDecision: SourcePendingDecision | None = None
    statementId: str
    originId: str
    seriesId: str
    workTitle: str
    primaryTmdbId: int | None
    declaredSeason: int | None
    declaredEpisode: int
    revision: int
    status: ResolutionStatus
    reason: str
    selected: NumberingChoice
    targets: list[EpisodeNumberingTarget]=Field(default_factory=list)


class EpisodeSeriesOptions(EpisodeAPIModel):
    seriesId: str
    options: list[NumberingOption]=Field(default_factory=list,max_length=512)
    truncated: bool=False


class EpisodeResolutionPage(EpisodeAPIModel):
    items: list[EpisodeSourceResolution]=Field(default_factory=list,max_length=50)
    seriesOptions: list[EpisodeSeriesOptions]=Field(default_factory=list)
    nextCursor: str | None=None
    pending: bool=False
    preview: bool=False


class SourceNumberingPair(EpisodeAPIModel):
    sourceEpisode: int
    releaseDate: str
    targetSeason: int
    targetEpisode: int
    episodeId: str
    airDate: str
    title: str | None
    alreadyConfirmed: bool
    statementIds: list[str]


class SourceNumberingProposal(EpisodeAPIModel):
    token: str
    sourceSeason: int
    resourceId: str
    statementId: str
    releaseLabel: str
    pairs: list[SourceNumberingPair]


class SourceNumberingReviewRecord(EpisodeAPIModel):
    reviewId: str
    releaseLabel: str
    sourceSeason: int
    firstEpisode: int
    lastEpisode: int
    episodeCount: int


class SourceNumberingRevoked(EpisodeAPIModel):
    revoked: int


class SourceNumberingPreview(EpisodeAPIModel):
    releaseLabel: str | None
    proposals: list[SourceNumberingProposal]
    reviews: list[SourceNumberingReviewRecord] = Field(default_factory=list)


class NumberingDecisionRef(EpisodeAPIModel):
    taskId: str = Field(min_length=1, max_length=128)
    updatedAt: str = Field(min_length=1, max_length=128)


class SourceNumberingConfirmation(EpisodeAPIModel):
    decision: NumberingDecisionRef | None = None
    statementId: str = Field(min_length=36, max_length=36)
    token: str = Field(pattern=r"^[0-9a-f]{64}$")


class SourceNumberingAccepted(EpisodeAPIModel):
    confirmed: int
    rematched: int
    transferAuthorized: bool
