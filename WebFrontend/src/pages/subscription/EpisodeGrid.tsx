import { type RefObject } from "react";
import { Link } from "react-router-dom";
import { Empty, FilterBar, SegmentedFilter, Status } from "../../components/UI";
import { jobDetailUrl } from "../../features/jobs/presentation";
import type { SubscriptionEpisode } from "../../types";
import { episodeAliasLabel, episodeCode, episodeOutputLabel, episodeStatusLabel, pipelineStageLabel } from "../../uiLabels";

const EPISODE_BUCKETS: Array<[value: string, label: string]> = [
  ["all", "全部"], ["attention", "需要处理"], ["running", "进行中"],
  ["library", "已入库"], ["pending", "未入库"],
];

const BUCKET_EMPTY: Record<string, string> = {
  attention: "这一部没有等着人动手的分集",
  running: "没有正在跑的分集",
  library: "还没有入库的分集",
  pending: "没有还没安排的分集",
};

export const LIBRARY_STATES = new Set(["completed", "adopted"]);
const ATTENTION_STATES = new Set(["failed", "awaiting_selection", "waiting_resource", "waiting_user"]);
const IDLE_STATES = new Set(["not_aired", "air_date_unknown", "not_in_library", "cancelled"]);

export function episodeBucket(episode: SubscriptionEpisode): string {
  if (LIBRARY_STATES.has(episode.status)) return "library";
  if (episode.deliveryHeld || ATTENTION_STATES.has(episode.status)
    || episode.canRetry || episode.canSelectCandidate || episode.canResearch) return "attention";
  if (IDLE_STATES.has(episode.status) || !episode.taskId) return "pending";
  return "running";
}

export type EpisodeTaskActions = {
  onRetry: (taskId: string) => void;
  onCancel: (taskId: string) => void;
  onResearch: (taskId: string) => void;
  onSelectSource: (episode: SubscriptionEpisode) => void;
  onConfirmFile: (episode: SubscriptionEpisode) => void;
};

export function EpisodeSection({
  episodes, bucket, onBucket, focusEpisode, gridRef, busy,
  onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
}: {
  episodes: SubscriptionEpisode[];
  bucket: string;
  onBucket: (value: string) => void;
  focusEpisode: string | null;
  gridRef: RefObject<HTMLDivElement | null>;
  busy: boolean;
} & EpisodeTaskActions) {
  const visible = bucket === "all"
    ? episodes
    : episodes.filter((episode) => episodeBucket(episode) === bucket);
  const seasons = [...new Set(visible.map((episode) => Number(episode.season)))].sort((a, b) => a - b);
  const focusSeason = Number((focusEpisode || "").split("x")[0]);
  const opened = new Set(seasons.filter((season) => visible.some(
    (episode) => Number(episode.season) === season && episodeBucket(episode) === "attention",
  )));
  if (focusSeason) opened.add(focusSeason);
  if (!opened.size && seasons.length) opened.add(seasons[0]);

  const grid = (rows: SubscriptionEpisode[]) => (
    <div className="episode-grid">
      {rows.map((episode) => (
        <EpisodeCard
          key={`${episode.season}-${episode.episode}`}
          episode={episode}
          focused={focusEpisode === `${episode.season}x${episode.episode}`}
          busy={busy}
          onRetry={onRetry}
          onCancel={onCancel}
          onResearch={onResearch}
          onSelectSource={onSelectSource}
          onConfirmFile={onConfirmFile}
        />
      ))}
    </div>
  );

  return (
    <>
      <FilterBar>
        <SegmentedFilter label="分集筛选" value={bucket} options={EPISODE_BUCKETS} onChange={onBucket} />
      </FilterBar>
      <div ref={gridRef}>
        {!visible.length ? (
          <Empty hint="可切换筛选或查看全部。">
            {BUCKET_EMPTY[bucket] || "还没有分集记录"}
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
  episode, focused, busy, movie = false, onRetry, onCancel, onResearch, onSelectSource, onConfirmFile,
}: {
  episode: SubscriptionEpisode;
  focused: boolean;
  movie?: boolean;
  busy: boolean;
} & EpisodeTaskActions) {
  const taskId = episode.taskId;
  const statusLabel = episodeStatusLabel(episode.deliveryHeld ? "delivery_held" : episode.status);
  const stageLabel = episode.failureStage ? pipelineStageLabel(episode.failureStage) : "";
  const failureMessage = episode.deliveryHeld ? episode.deliveryHoldReason : episode.failure?.message;
  const canCheckTransfer = episode.status === "failed" && episode.failure?.code === "transfer_timeout";
  const canAct = episode.deliveryHeld || episode.canRetry || episode.canCancel || episode.canSelectCandidate
    || episode.canResearch || episode.canConfirmFile || canCheckTransfer;
  const aliasLabel = episodeAliasLabel(episode.aliases);
  return (
    <div
      className={`episode${focused ? " is-focused" : ""}`}
      data-episode={`${episode.season}x${episode.episode}`}
    >
      <div className="episode-head">
        {!movie && <strong>{episodeCode(episode.season, episode.episode)}</strong>}
        {(episode.inventoryState !== "unknown" || episode.taskId || episode.airState !== "due")
          && <Status value={episode.deliveryHeld ? "warning" : episode.status} label={statusLabel} />}
      </div>
      {episode.episodeOutput && <p className="episode-alias">当前整理编号 {episodeOutputLabel(episode.episodeOutput)}</p>}
      {aliasLabel && <p className="episode-alias">{aliasLabel}</p>}
      {!movie && episode.airDate && <p className="episode-alias">计划播出：{episode.airDate}</p>}
      {!episode.deliveryHeld && episode.functionLabel && <p>{episode.functionLabel}{stageLabel && stageLabel !== episode.functionLabel ? ` · ${stageLabel}` : ""}</p>}
      {failureMessage && <EpisodeFailure message={failureMessage} />}
      {taskId && canAct && (
        <div className="episode-actions">
          {episode.deliveryHeld ? <Link className="button-link" to={jobDetailUrl(`media:${taskId}`)}>查看任务</Link> : <>
            {episode.canSelectCandidate && <button className="primary" onClick={() => onSelectSource(episode)}>选源</button>}
            {episode.canConfirmFile && <button className="primary" onClick={() => onConfirmFile(episode)}>指认文件</button>}
            {canCheckTransfer && <button onClick={() => onConfirmFile(episode)}>核对原文件</button>}
            {episode.canRetry && <button disabled={busy} onClick={() => onRetry(taskId)}>重试</button>}
            {episode.canCancel && <button disabled={busy} onClick={() => onCancel(taskId)}>取消本次任务</button>}
            {episode.canResearch && <button disabled={busy} onClick={() => onResearch(taskId)}>重新匹配</button>}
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
