import { Button } from "@/components/ui/button";
import { EpisodeFactsDisclosure } from "../../jobs/components/TransferFacts";
import { type RefObject } from "react";
import { Link, useLocation } from "react-router-dom";
import { usePosterListReturn } from "../../../shared/components/posterReturn";
import { Empty, FilterBar, SegmentedFilter, Status } from "../../../shared/ui";
import { channelSearchHistory, episodeWorkActive, episodeWorkLabel } from "../../episodes/episodeWork";
import { jobDetailUrl } from "../../jobs/presentation";
import type { SubscriptionEpisode } from "../../../types";
import { transferWatchLabel, dateTimeLabel, episodeAliasLabel, episodeCode, episodeOutputLabel, episodeStatusLabel, pipelineStageLabel, resourceWaitLabels } from "../../../uiLabels";

const EPISODE_BUCKETS: Array<[value: string, label: string]> = [
  ["all", "全部"], ["attention", "需要处理"], ["waiting", "等待中"], ["running", "进行中"],
  ["library", "已入库"], ["pending", "缺集"], ["upcoming", "待播出"],
];

const BUCKET_EMPTY: Record<string, string> = {
  attention: "暂无需要处理的分集",
  waiting: "暂无等待中的分集",
  running: "暂无进行中的分集",
  library: "暂无已入库的分集",
  pending: "暂无已确认的缺集",
  upcoming: "暂无已排期的待播分集",
};

const LIBRARY_STATES = new Set(["completed", "adopted"]);
const ATTENTION_STATES = new Set(["failed", "awaiting_selection", "waiting_user"]);
const IDLE_STATES = new Set(["not_aired", "air_date_unknown", "not_in_library", "cancelled"]);

export function episodeBucket(episode: SubscriptionEpisode): string {
  if (episodeWorkActive(episode.episodeWork)) return "running";
  if (episode.inventoryState === "present") return "pending";
  if (episode.watchReason === "historical_transfer") return "pending";
  if (episode.watchReason) return "waiting";
  if (episode.deliveryHeld || ATTENTION_STATES.has(episode.status)
    || episode.canRetry || episode.canSelectCandidate || episode.resourceWait?.reason === "source_numbering") return "attention";
  if (episode.status === "waiting_resource" || episode.resourceWait?.reason === "link_backoff") return "waiting";
  if (LIBRARY_STATES.has(episode.status) || IDLE_STATES.has(episode.status) || !episode.taskId) return "pending";
  return "running";
}

// Inventory, air schedule, and the current operation are separate axes. In
// particular, a previous completed task is not proof the NAS still has the file.
function episodeInventoryBucket(episode: SubscriptionEpisode) {
  if (episode.inventoryState === "present") return "library";
  if (episode.airState === "scheduled") return "upcoming";
  if (episode.inventoryState !== "missing") return "unknown";
  if (episode.airState === "due" || (episode.airState == null && episode.aired)) return "pending";
  return null;
}

const inventoryLabels = { library: "已入库", upcoming: "待播出", pending: "缺集", unknown: "库存待核对" };

function inEpisodeFilter(episode: SubscriptionEpisode, bucket: string) {
  if (bucket === "library" || bucket === "pending" || bucket === "upcoming") {
    if (episode.inventoryState === "unknown" && episode.previousInventoryState) {
      // A filter may display explicitly historical rows; it cannot create a receipt or action.
      return episodeInventoryBucket({...episode, inventoryState: episode.previousInventoryState}) === bucket;
    }
    return episodeInventoryBucket(episode) === bucket;
  }
  return episodeBucket(episode) === bucket;
}

type EpisodeTaskActions = {
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResearch: (taskId: string) => void;
  onSelectSource: (episode: SubscriptionEpisode) => void;
  onConfirmFile: (episode: SubscriptionEpisode) => void;
  onReviewNumbering: (episode: SubscriptionEpisode) => void;
  onRefreshResources?: () => void;
};

export function EpisodeSection({
  episodes, bucket, onBucket, focusEpisode, gridRef, busy,
  ...actions
}: {
  episodes: SubscriptionEpisode[];
  bucket: string;
  onBucket: (value: string) => void;
  focusEpisode: string | null;
  gridRef: RefObject<HTMLDivElement | null>;
  busy: boolean;
} & EpisodeTaskActions) {
  const previous = episodes.some(ep => ep.inventoryState === "unknown" && ep.previousInventoryState);
  const options = previous ? EPISODE_BUCKETS.map(([value,label]): [string,string] =>
    [value, value === "library" ? "上次已入库" : value === "pending" ? "上次缺集" : label]) : EPISODE_BUCKETS;
  const visible = bucket === "all"
    ? episodes
    : episodes.filter((episode) => inEpisodeFilter(episode, bucket));
  const location = useLocation();
  const taskList = usePosterListReturn(location.pathname + location.search, visible.length, undefined, gridRef);
  const seasons = [...new Set(visible.map((episode) => Number(episode.season)))].sort((a, b) => a - b);
  // A bookmark can outlive an episode or exclude it via the current filter.
  const focused = focusEpisode && visible.find(episode => `${episode.season}x${episode.episode}` === focusEpisode);
  const opened = new Set(seasons.filter((season) => visible.some(
    (episode) => Number(episode.season) === season && episodeBucket(episode) === "attention",
  )));
  if (focused) opened.add(Number(focused.season));
  if (!opened.size && seasons.length) opened.add(seasons[0]);

  const grid = (rows: SubscriptionEpisode[]) => (
    <div className="episode-grid">
      {rows.map((episode) => (
        <EpisodeCard
          key={`${episode.season}-${episode.episode}`}
          episode={episode}
          rememberTask={taskList.remember}
          focused={focusEpisode === `${episode.season}x${episode.episode}`}
          busy={busy}
          {...actions}
        />
      ))}
    </div>
  );

  return (
    <>
      <FilterBar>
        <SegmentedFilter label="分集筛选" value={bucket} options={options} onChange={onBucket} />
      </FilterBar>
      <div ref={gridRef}>
        {!visible.length ? (
          <Empty action={bucket !== "all" && episodes.length > 0 && (
            <Button variant="outline" type="button" onClick={() => onBucket("all")}>查看全部分集</Button>
          )}>
            {previous && bucket === "pending" ? "上次核对没有缺集" : previous && bucket === "library" ? "上次核对没有已入库的分集" : BUCKET_EMPTY[bucket] || "还没有分集记录"}
          </Empty>
        ) : seasons.length < 2 ? grid(visible) : seasons.map((season) => {
          const rows = visible.filter((episode) => Number(episode.season) === season);
          const attention = rows.filter((episode) => episodeBucket(episode) === "attention").length;
          return (
            <details className="episode-season" key={season} open={opened.has(season)}>
              <summary>
                <strong>第 {season} 季</strong>
                <span className="disclosure-meta">{rows.length} 集{attention ? ` · 需处理 ${attention}` : ""}</span>
              </summary>
              {grid(rows)}
            </details>
          );
        })}
      </div>
    </>
  );
}

export function EpisodeCard({
  episode, focused, busy, rememberTask, movie = false, onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
  onReviewNumbering, onRefreshResources,
}: {
  episode: SubscriptionEpisode;
  focused: boolean;
  movie?: boolean;
  rememberTask?: (id: string) => void;
  busy: boolean;
} & EpisodeTaskActions) {
  const taskId = episode.taskId;
  const { pathname, search, key, state } = useLocation();
  const originId = `task:${episode.season}x${episode.episode}:${taskId}`;
  const statusLabel = episode.watchReason === "inactive" ? "暂不可处理" : transferWatchLabel(episode.watchReason) ?? episodeStatusLabel(episode.deliveryHeld ? "delivery_held" : episode.status);
  const stageLabel = episode.watchReason ? "" : pipelineStageLabel(episode.failureStage);
  const failureMessage = episode.watchReason === "record" ? null : episode.watchReason === "no_selectable_source" ? "当前来源均不可选，未重新下载" : episode.watchReason === "incomplete_history" ? "历史清单不完整，未重新下载" : episode.deliveryHeld ? episode.deliveryHoldReason : episode.failure?.message;
  const resourceWait = episode.resourceWait;
  // Keep inventory evidence separate; do not repeat the same negative search as a
  // stage, badge, completed run and reason. An active run or real failure still shows.
  const waitingForSource = resourceWait?.reason === "no_verified_resource";
  const activeWork = episodeWorkActive(episode.episodeWork);
  const previousEmptySearch = waitingForSource && episode.episodeWork?.kind === "search" &&
    episode.episodeWork.state === "succeeded" && episode.episodeWork.result === "本轮未找到资源";
  const refreshResources = resourceWait?.reason === "no_verified_resource" ? onRefreshResources : undefined;
  const reviewNumbering = resourceWait?.reason === "source_numbering";
  const priorFile = episode.failure?.code === "identity_prior_acquisition_requires_reconciliation" || episode.watchReason === "incomplete_history";
  const canCheckTransfer = episode.status === "failed" && episode.failure?.code === "transfer_timeout";
  const canAct = episode.deliveryHeld || episode.canRetry || episode.canCancel || episode.canSelectCandidate
    || episode.canResearch || episode.canConfirmFile || canCheckTransfer || reviewNumbering || refreshResources;
  const aliasLabel = episodeAliasLabel(episode.aliases);
  const inventoryBucket = episodeInventoryBucket(episode);
  const inventoryLabel = episode.inventoryState === "unknown" && episode.previousInventoryState === "present" ? "上次已入库"
    : inventoryBucket === "unknown" && episode.previousInventoryState === "missing" ? "上次未入库"
    : inventoryBucket === "upcoming" && movie ? "未上映"
    : inventoryBucket === "pending" && movie ? "待入库" : inventoryBucket && inventoryLabels[inventoryBucket];
  const showWorkStatus = !waitingForSource && statusLabel !== inventoryLabel && (
    episode.deliveryHeld || (episode.status === "air_date_unknown" && !inventoryLabel)
    || (!LIBRARY_STATES.has(episode.status) && !IDLE_STATES.has(episode.status))
  );
  return (
    <div
      className={`episode${focused ? " is-focused" : ""}`}
      tabIndex={focused ? -1 : undefined}
      data-episode={`${episode.season}x${episode.episode}`}
    >
      <div className="episode-head">
        {!movie && <strong>{episodeCode(episode.season, episode.episode)}</strong>}
        {inventoryLabel && <Status value={episode.inventoryState === "present" ? "succeeded" : "muted"} label={inventoryLabel} />}
        {showWorkStatus && <Status value={episode.deliveryHeld ? "warning" : episode.status} label={statusLabel} />}
      </div>
      {!movie && episode.inventoryState === "present" && episode.deliveryReceipt && (
        <p className="episode-alias">NAS 回执 · {dateTimeLabel(episode.deliveryReceipt.verifiedAt)}</p>
      )}
      {episode.episodeOutput && <p className="episode-alias">当前整理编号 {episodeOutputLabel(episode.episodeOutput)}</p>}
      {aliasLabel && <p className="episode-alias">{aliasLabel}</p>}
      {!movie && inventoryBucket === "upcoming" && episode.airDate && <p className="episode-alias">计划播出：{episode.airDate}</p>}
      {!waitingForSource && !episode.deliveryHeld && episode.functionLabel && <p>{episode.functionLabel}{stageLabel && stageLabel !== episode.functionLabel ? ` · ${stageLabel}` : ""}</p>}
      {failureMessage && <EpisodeFailure message={failureMessage} />}
      {resourceWait && !(waitingForSource && activeWork) && <p className="muted">{resourceWaitLabels[resourceWait.reason]}
        {resourceWait.nextSearchAt && ` · 下次补搜计划 ${dateTimeLabel(resourceWait.nextSearchAt)}`}
        {resourceWait.retryAt && ` · 重试时间 ${dateTimeLabel(resourceWait.retryAt)}`}</p>}
      {!movie && episode.episodeWork && !previousEmptySearch && !channelSearchHistory(episode.episodeWork) && <p role="status">{episodeWorkLabel(episode.episodeWork)}</p>}
      {taskId && episode.watchReason !== "inactive" && episode.inventoryState !== "present" && <EpisodeFactsDisclosure taskId={taskId}/>}
      {(!movie || priorFile) && taskId && episode.inventoryState !== "present" && episode.watchReason !== "historical_transfer" &&
        <Button asChild variant="outline"><Link data-poster-id={originId}
          onClick={event => {
            if (!event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) rememberTask?.(originId);
          }}
          to={jobDetailUrl(`media:${taskId}`)} state={{ subscriptionBack: pathname + search, subscriptionParentState: state, taskOriginKey: key, showPriorFile: priorFile ? taskId : undefined }}>{priorFile ? "查看旧文件记录" : episode.watchReason && !["inactive", "no_selectable_source"].includes(episode.watchReason) ? "查看转存记录" : "查看任务"}</Link></Button>}
      {movie && !priorFile && taskId && canAct && episode.watchReason !== "historical_transfer" && (
        <div className="episode-actions">
          {episode.deliveryHeld && episode.canConfirmFile &&
            <Button type="button" onClick={() => onConfirmFile(episode)}>核对原转存</Button>}
          {episode.deliveryHeld ? <Button asChild variant="outline"><Link to={jobDetailUrl(`media:${taskId}`)}>查看任务</Link></Button> : <>
            {reviewNumbering && <Button type="button" onClick={() => onReviewNumbering(episode)}>核对资源编号</Button>}
            {refreshResources && <Button type="button" variant="outline" disabled={busy} onClick={refreshResources}>资源刷新</Button>}
            {episode.canSelectCandidate && <Button type="button" onClick={() => onSelectSource(episode)}>选源</Button>}
            {episode.canConfirmFile && <Button type="button" onClick={() => onConfirmFile(episode)}>查看文件处理方式</Button>}
            {canCheckTransfer && <Button type="button" variant="outline" onClick={() => onConfirmFile(episode)}>核对原文件</Button>}
            {episode.canRetry && <Button type="button" variant="outline" disabled={busy} onClick={() => onRetry(taskId)}>重试</Button>}
            {episode.canCancel && <Button type="button" variant="outline" disabled={busy} onClick={() => onCancel(taskId)}>取消本次任务</Button>}
            {episode.canResearch && <Button type="button" variant="outline" disabled={busy} onClick={() => onResearch(taskId)}>重新匹配</Button>}
          </>}
        </div>
      )}
    </div>
  );
}

const FAILURE_SUMMARY = 30;

function EpisodeFailure({ message }: { message: string }) {
  const text = message.trim();
  if (text.length <= FAILURE_SUMMARY) return <p className="form-error">{text}</p>;
  const firstLine = text.split("\n", 1)[0];
  const sentenceEnd = firstLine.search(/[。！？；]/);
  const completeSentence = sentenceEnd >= 0 && sentenceEnd < FAILURE_SUMMARY;
  const prefix = firstLine.slice(0, completeSentence ? sentenceEnd + 1 : FAILURE_SUMMARY);
  return (
    <details className="episode-failure">
      <summary className="form-error">
        <span>{prefix}{!completeSentence && prefix.length < firstLine.length && <span className="failure-ellipsis">…</span>}</span>
      </summary>
      <p className="form-error">{text.slice(prefix.length)}</p>
    </details>
  );
}
