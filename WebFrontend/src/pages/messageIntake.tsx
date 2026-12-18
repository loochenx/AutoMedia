import { useQueries, useQuery, useQueryClient } from "@tanstack/react-query";
import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, ApiError, post } from "../api";
import { ActionNotice, Empty, ErrorState, Loading } from "../components/UI";
import { markFormSaved, useActionFeedback, useVisiblePollInterval } from "../hooks";
import type {
  MessageCommitResponse as CommitResult,
  MessageLinkMatch as LinkMatch,
  MessageLinkRow as LinkRow,
  MessagePreviewResponse as Preview,
} from "../types";
import { jobDetailUrl } from "../features/jobs/presentation";
import { createRequestId } from "../requestId";
import { episodeCode, fileSizeLabel, linkKindLabel } from "../uiLabels";
import { autoScope, filterMagnetPreview, scopeMatches } from "./messageTorrent";
import { PackFillDialog, type Resumable } from "./packParts";
import { bindLegacyPackOperation, packOperation, recordedScan, setPackOperation } from "./packReceipts";

type PickableSubscription = {
  id: string;
  title: string;
  kind?: string | null;
  season?: number | null;
  missingCount?: number | null;
};

const key = (row: number, subscriptionId: string) => `${row}:${subscriptionId}`;

type IntakeAction = "scan_share" | "transfer_share" | "offline_download";
const actionLabel: Record<IntakeAction,string> = {
  scan_share: "扫描分享", transfer_share: "转存文件", offline_download: "离线下载",
};
function intakeAction(row: LinkRow, match: LinkMatch): IntakeAction {
  return row.transferType !== "share" ? "offline_download" : match.kind === "movie" ? "transfer_share" : "scan_share";
}
const METADATA_LIMIT = 256 * 1024;
type ArchiveGrant = { sourceHost: string; subscriptionId: string; taskId: string };
type AttachedTorrent = { url: string; fingerprint: string } & ({ data: string; archive?: never } | { archive: ArchiveGrant; data?: never });
type PreviewEnvelope = Preview & { archiveProof?: { sourceHost: string } | null };
function verifiedScope(scope: LinkRow["torrentScope"]): scope is NonNullable<LinkRow["torrentScope"]> {
  return !!scope && /^[0-9a-f]{64}$/i.test(scope.fingerprint) && /^[0-9a-f]{40}$/i.test(scope.infoHash)
    && !!scope.mainPath?.trim() && Number.isSafeInteger(scope.fileCount) && scope.fileCount > 0
    && Number.isSafeInteger(scope.mainSize) && scope.mainSize > 0
    && Number.isSafeInteger(scope.totalBytes) && scope.totalBytes >= scope.mainSize;
}

// No archive request is issued by the browser. The server binds the registered
// manifest to the selection again on commit. A registered manifest never leaves the server.
function archiveAttachment(data: Preview, proof: PreviewEnvelope["archiveProof"], picked: Set<string>): AttachedTorrent | null {
  if (!proof || picked.size !== 1 || data.subscriptionCount !== 1 || data.linkCount !== 1 || data.rows.length !== 1) return null;
  const host = proof.sourceHost;
  if (typeof host !== "string" || !host.length || host.length > 253 || !host.split(".").every(label =>
      /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/i.test(label))) return null;
  const row = data.rows[0];
  const match = row.matches[0];
  const scope = row.torrentScope;
  if (row.issue || row.state !== "matched" || row.transferType !== "magnet" || !/^magnet:\?/i.test(row.url)
      || !verifiedScope(scope) || !scopeMatches(row.url, scope) || row.matches.length !== 1 || match.kind !== "tv" || match.titleAgrees !== true
      || !picked.has(match.subscriptionId) || match.fills.length !== 1 || !match.fills[0].taskId) return null;
  return {url: row.url, fingerprint: scope.fingerprint,
    archive: {sourceHost: host, subscriptionId: match.subscriptionId, taskId: match.fills[0].taskId}};
}
function needsTorrent(row: LinkRow) {
  return row.transferType === "magnet" && row.issue === "torrent_metadata_required";
}

function readTorrent(file: File): Promise<string> {
  if (!/\.torrent$/i.test(file.name) || !file.size || file.size > METADATA_LIMIT) {
    throw new Error("请选择不超过 256 KiB 的非空 .torrent 文件。");
  }
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result.split(",")[1] : "";
      if (result) resolve(result);
      else reject(new Error("未读到种子文件，请重新选择。"));
    };
    reader.onerror = reader.onabort = () => reject(new Error("种子文件读取失败，请重新选择。"));
    reader.readAsDataURL(file);
  });
}

type TargetChoices = Record<string, string[]>;
function pickedLinks(preview: Preview | null, checked: Record<string, boolean>, targets: TargetChoices = {}) {
  return (preview?.rows || []).flatMap((row, index) => row.matches.flatMap(match => {
    const id=key(index, match.subscriptionId);
    const action=intakeAction(row,match);
    const fills=match.fills.filter(fill=>!targets[id] || targets[id].includes(fill.taskId));
    return checked[id] ? [{ id, row, match, action, fills }] : [];
  }));
}


export function linkTail(url: string): string {
  const share = /\/s\/([^?#/]+)/.exec(url);
  if (share) return share[1];
  const filename = /^ed2k:\/\/\|file\|([^|]+)\|/i.exec(url)?.[1] || /[?&]dn=([^&]+)/i.exec(url)?.[1];
  if (filename) {
    try {
      return decodeURIComponent(filename);
    } catch {
      return filename;
    }
  }
  const hash = /btih:([A-Za-z0-9]+)/i.exec(url);
  return hash ? hash[1].slice(0, 12) : url.slice(0, 24);
}

function seasonLabel(season?: number | null) {
  return season == null ? "整剧" : season === 0 ? "特别篇" : `第 ${season} 季`;
}

function pickLabel(item: PickableSubscription): string {
  return item.kind === "movie"
    ? `比对 ${item.title}`
    : `比对 ${item.title} ${seasonLabel(item.season)}`;
}

function gapLabel(item: PickableSubscription): string {
  const missing = Number(item.missingCount || 0);
  if (item.kind === "movie") return missing > 0 ? "待收" : "已入库";
  return missing > 0 ? `还缺 ${missing} 集` : "不缺集";
}

function fillsLabel(row: LinkRow, match: LinkMatch): string {
  if (row.transferType === "share" && match.kind !== "movie") {
    return `先扫描目录，再从还缺的 ${match.fills.length} 集里挑`;
  }
  if (match.kind === "movie") return "整条收下";
  return match.fills.map((fill) => episodeCode(fill.season, fill.episode)).join("、");
}

function useIntakeSubscriptions(enabled = true) {
  return useQuery({
    queryKey: ["subscriptions", "message-intake"],
    queryFn: ({ signal }) => api<PickableSubscription[]>("/api/v1/subscriptions", { signal }),
    enabled,
  });
}

function ComposeScreen({
  text,
  setText,
  picked,
  toggle,
  onPreview,
  busy,
}: {
  text: string;
  setText: (value: string) => void;
  picked: Set<string>;
  toggle: (id: string) => void;
  onPreview: () => void;
  busy: boolean;
}) {
  const [query, setQuery] = useState("");
  const subscriptions = useIntakeSubscriptions();

  const options = useMemo(() => {
    const all = subscriptions.data || [];
    const wanted = query.trim().toLowerCase();
    return all
      .filter((item) => (
        picked.has(item.id)
        || (wanted
          ? item.title.toLowerCase().includes(wanted)
          : Number(item.missingCount || 0) > 0)
      ))
      .sort((left, right) => Number(right.missingCount || 0) - Number(left.missingCount || 0));
  }, [subscriptions.data, query, picked]);

  return (
    <section className="pack-panel">
      <label className="field-group">
        <span>消息原文</span>
        <textarea
          id="message-text"
          rows={6}
          value={text}
          disabled={busy}
          placeholder="把频道里那段消息整段贴进来，链接、访问码、集数说明都留着"
          onChange={(event) => setText(event.target.value)}
        />
      </label>
      <p className="form-hint">
        可批量粘贴 115 分享、电驴或磁力链接，自动识别访问码。
      </p>
      <label className="field-group">
        <span>比对哪几部</span>
        <input
          id="message-subscription-search"
          value={query}
          placeholder="搜索订阅标题"
          onChange={(event) => setQuery(event.target.value)}
        />
      </label>
      <p className="form-hint">至少选一部，只比对所选订阅。</p>
      {subscriptions.isLoading ? <Loading /> : subscriptions.error ? (
        <ErrorState error={subscriptions.error} />
      ) : !options.length ? (
        <Empty hint={query ? "换个词再找找。" : "所有订阅都不缺东西，没什么可补的。"}>
          没有可选的订阅
        </Empty>
      ) : (
        <div className="pack-rows">
          {options.map((item) => (
            <label className={`pack-row${picked.has(item.id) ? " is-picked" : ""}`} key={item.id}>
              <span className="pack-pick">
                <input
                  type="checkbox"
                  disabled={busy}
                  checked={picked.has(item.id)}
                  aria-label={pickLabel(item)}
                  onChange={() => toggle(item.id)}
                />
                <strong>{item.title}</strong>
              </span>
              <span className="pack-file">
                <span className="muted">
                  {item.kind === "movie" ? "电影" : `${seasonLabel(item.season)}`}
                </span>
              </span>
              <span className="pack-meta">
                <span className="muted">{gapLabel(item)}</span>
              </span>
            </label>
          ))}
        </div>
      )}
      <div className="pack-foot">
        <button
          className="primary"
          disabled={busy || !text.trim() || !picked.size}
          onClick={onPreview}
        >
          看看能补什么
        </button>
      </div>
    </section>
  );
}

function PreviewScreen({
  preview,
  checked,
  archiveHost,
  setChecked,
  onBack,
  onCommit,
  onAttachTorrent,
  busy, completed, unknown, onViewResult, targetChoices, setTargetChoices,
}: {
  preview: Preview;
  checked: Record<string, boolean>;
  archiveHost?: string;
  setChecked: (next: Record<string, boolean>) => void;
  onBack: () => void;
  onCommit: (mode: IntakeAction) => void;
  onAttachTorrent: (row: LinkRow, file: File) => void;
  busy: boolean;
  completed: Set<string>;
  unknown: boolean;
  onViewResult: () => void;
  targetChoices: TargetChoices;
  setTargetChoices: (value: TargetChoices) => void;
}) {
  const [group, setGroup] = useState<IntakeAction | null>(null);
  if (!preview.rows.length) {
    return (
      <section className="pack-panel">
        <Empty hint="115 分享、电驴、磁力三种都认；这段里一条都没有。">
          没有从这段文字里读出链接
        </Empty>
        <div className="pack-foot">
          <button onClick={onBack}>改一改再试</button>
        </div>
      </section>
    );
  }

  const chosen = pickedLinks(preview, checked, targetChoices).filter(link=>!completed.has(link.id));
  const groups = [...new Set(chosen.map(link=>link.action))];
  const mode = groups.length === 1 ? groups[0] : group && groups.includes(group) ? group : null;
  const selected = mode ? chosen.filter(link=>link.action===mode) : [];
  const targetIds = selected.flatMap(link=>link.fills.map(fill=>fill.taskId));
  const targets = new Set(targetIds);
  const invalidTargets = mode !== "scan_share" && (
    selected.some(link=>!link.fills.length) || targets.size !== targetIds.length
    || (selected.some(link=>link.row.torrentScope) && (selected.length !== 1 || targets.size !== 1))
  );
  const tally = mode === "scan_share" ? `只扫描 ${selected.length} 个分享，不转存文件`
    : mode ? `将为 ${targets.size} 项缺口登记获取任务`
    : groups.length ? "请选择本次要执行的操作" : "未选中链接";
  const buttonLabel = mode === "scan_share" ? `扫描 ${selected.length} 个分享`
    : mode ? `${actionLabel[mode]} · ${targets.size} 项` : "选择操作";

  return (
    <section className="pack-panel">
      <p className="muted">
        读出 {preview.linkCount} 条链接，在你选的 {preview.subscriptionCount} 部里比对
      </p>
      <div className="pack-rows">
        {preview.rows.map((row, index) => (
          <div className="link-card" key={key(index, row.url)}>
            <div className="link-head">
              <strong>{linkKindLabel(row.transferType)}</strong>
              <span className="link-tail muted" title={row.url}>{linkTail(row.url)}</span>
              {row.hasAccessCode && <span className="muted">带访问码</span>}
            </div>
            {row.structuredTitle && (
              <span className="muted">消息里写的是《{row.structuredTitle}》</span>
            )}
            {row.knownResource && (
              <span className="muted">
                资源库已有（{row.knownResource.firstSeenAt.slice(0, 10)} 收录）
              </span>
            )}
            {row.torrentScope && <div>
              {archiveHost && <p>清单来源：{archiveHost}</p>}
              <p>已核对正片：{row.torrentScope.mainPath}（{fileSizeLabel(row.torrentScope.mainSize)}）</p>
              <p>若确认，115 将下载整个种子：{row.torrentScope.fileCount} 个文件，共 {fileSizeLabel(row.torrentScope.totalBytes)}。仅匹配正片。</p>
            </div>}
            {row.matches.map((match) => {
              const id = key(index, match.subscriptionId);
              return (
                <div key={id}>
                <label className={`pack-row${checked[id] ? " is-picked" : ""}`}>
                  <span className="pack-pick">
                    <input
                      type="checkbox"
                      checked={Boolean(checked[id])}
                      disabled={busy || unknown || completed.has(id)}
                      aria-label={
                        `用 ${linkKindLabel(row.transferType)} ${linkTail(row.url)} 补 ${match.title}`
                      }
                      onChange={(event) => setChecked({ ...checked, [id]: event.target.checked })}
                    />
                    <strong>{match.title}</strong>
                  </span>
                  <span className="pack-file">
                    <span>{fillsLabel(row, match)}</span>
                  </span>
                  <span className="pack-meta">
                    {completed.has(id) ? <span>已受理</span> : !match.titleAgrees &&
                      <span className="pack-warn">片名不符，请核对</span>}
                  </span>
                </label>
                {checked[id] && !completed.has(id) && intakeAction(row,match)!=="scan_share"
                  && match.fills.length>1 && <details>
                  <summary>选择剧集 · 已选 {targetChoices[id]?.length ?? match.fills.length} 集</summary>
                  {match.fills.map(fill=><label className="upgrade-choice" key={fill.taskId}>
                    <input type="checkbox" checked={targetChoices[id]?.includes(fill.taskId) ?? true}
                      disabled={busy || unknown} onChange={event=>{
                        const current=targetChoices[id] ?? match.fills.map(value=>value.taskId);
                        const next=event.target.checked ? [...current,fill.taskId] : current.filter(value=>value!==fill.taskId);
                        setTargetChoices({...targetChoices,[id]:next});
                      }}/>
                    {episodeCode(fill.season, fill.episode)}
                  </label>)}
                </details>}
                </div>
              );
            })}
            {(!row.matches.length || needsTorrent(row)) && <div>
                <span className="muted">{needsTorrent(row) ? "暂无可核实的文件清单。可返回换个来源，或补充种子文件。"
                  : row.issue === "torrent_no_matching_gap" ? "已核对文件清单，正片与所选订阅的当前缺集不匹配。"
                  : row.issueText || "对不上你选的任何一部的缺口，这一条不会动。"}</span>
                {needsTorrent(row) && (preview.linkCount === 1 && preview.rows.length === 1
                  ? <details><summary>补充种子文件（可选）</summary><label className="field">选择配套的 .torrent 文件
                      <input type="file" accept=".torrent,application/x-bittorrent" disabled={busy || unknown}
                        onChange={event=>{
                          const file = event.currentTarget.files?.[0];
                          event.currentTarget.value = "";
                          if (file) onAttachTorrent(row, file);
                        }} />
                      <small>只核对文件清单，不启动下载。</small>
                    </label></details>
                  : <p>请单独粘贴这条磁力链接，再选择配套的 .torrent 文件。</p>)}
            </div>}
          </div>
        ))}
      </div>
      {groups.length > 1 && !unknown && <fieldset>
        <legend>本次操作</legend>
        {groups.map(value=><label key={value}><input type="radio" name="intake-action"
          checked={mode===value} disabled={busy} onChange={()=>setGroup(value)}/>{actionLabel[value]}</label>)}
      </fieldset>}
      <div className="pack-foot">
        <span className="pack-tally muted">{unknown ? "结果待核对。请到任务中心查看，不要再次提交。" : tally}</span>
        {!completed.size && !unknown && <button disabled={busy} onClick={onBack}>返回修改</button>}
        {completed.size > 0 && <button disabled={busy || unknown} onClick={onViewResult}>查看本批进度</button>}
        {invalidTargets && <span role="status">请选择剧集；同一集只能选一个来源。</span>}
        {!unknown && <button className="primary" disabled={busy || !mode || !selected.length || invalidTargets}
          onClick={()=>{ if (mode) onCommit(mode); }}>{buttonLabel}</button>}
      </div>
    </section>
  );
}

type WorkTabItem = {
  id: string;
  active: boolean;
  disabled?: boolean;
  label: ReactNode;
  onSelect: () => void;
};

function PickPanelShell({
  attachedTaskCount,
  tabs,
  children,
}: {
  attachedTaskCount: number;
  tabs: WorkTabItem[];
  children: ReactNode;
}) {
  return (
    <section className="pack-panel">
      {attachedTaskCount > 0 && (
        <p className="muted">{attachedTaskCount} 项已排入 115 任务队列，进度在任务中心。</p>
      )}
      {tabs.length > 1 && (
        <div className="work-tabs" role="group" aria-label="待挑集作品">
          {tabs.map((tab) => (
            <button
              key={tab.id}
              type="button"
              className={tab.active ? "is-current" : undefined}
              aria-pressed={tab.active}
              disabled={tab.disabled}
              onClick={tab.onSelect}
            >
              {tab.label}
            </button>
          ))}
        </div>
      )}
      {children}
    </section>
  );
}

function workStatus(scan: Resumable | null): string {
  if (!scan) return "已挑完";
  if (scan.state !== "succeeded") return "扫描中";
  return `还剩 ${scan.remainingCount} 集`;
}

type BatchScan = { subscriptionId: string; jobId: string };

function encodeBatchScan(scan: BatchScan) {
  return `${scan.subscriptionId},${scan.jobId}`;
}

function readBatchScans(params: URLSearchParams): BatchScan[] {
  return [...new Set(params.getAll("batchScan"))].flatMap(entry => {
    const [subscriptionId, jobId, extra] = entry.split(",");
    return subscriptionId && jobId && !extra ? [{ subscriptionId, jobId }] : [];
  });
}

function BatchPickScreen({ batch, attachedTaskCount, onClose, onDone }: {
  batch: BatchScan[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const current = batch.find(item => item.jobId === params.get("scan")) ?? batch[0];
  const subscriptions = useIntakeSubscriptions();
  const titleOf = (id: string) => subscriptions.data?.find(item => item.id === id)?.title || id;

  const select = (jobId: string) => setParams(value => {
    const next = new URLSearchParams(value);
    bindLegacyPackOperation(next, current);
    next.set("scan", jobId);
    return next;
  }, { replace: true });

  const advance = () => {
    const remaining = batch.filter(item => item.jobId !== current.jobId);
    if (!remaining.length) {
      onClose();
      return;
    }
    setParams(value => {
      const next = new URLSearchParams(value);
      setPackOperation(next, current, null);
      next.delete("batchScan");
      remaining.forEach(item => next.append("batchScan", encodeBatchScan(item)));
      next.set("scan", remaining[0].jobId);
      return next;
    }, { replace: true });
  };

  const tabs: WorkTabItem[] = batch.map((item, index) => {
    const title = titleOf(item.subscriptionId);
    const sameTitle = batch.filter(other => titleOf(other.subscriptionId) === title).length > 1;
    const active = current.jobId === item.jobId;
    return {
      id: item.jobId,
      active,
      label: sameTitle ? `${title} · 扫描 ${index + 1}` : title,
      onSelect: () => { if (!active) select(item.jobId); },
    };
  });

  return (
    <PickPanelShell attachedTaskCount={attachedTaskCount} tabs={tabs}>
      <PackFillDialog
        key={current.jobId}
        subscriptionId={current.subscriptionId}
        scanId={current.jobId}
        onClose={advance}
        onDone={onDone}
        onRestart={{ label: batch.length > 1 ? "挑下一条" : "知道了", run: advance }}
      />
    </PickPanelShell>
  );
}

// Older bookmarks identify subscriptions and resolve their most recent scan.
function PickScreen({
  works,
  attachedTaskCount,
  onClose,
  onDone,
}: {
  works: string[];
  attachedTaskCount: number;
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const queryClient = useQueryClient();
  const visiblePoll = useVisiblePollInterval(3000);
  const sub = params.get("sub") || "";

  const subscriptions = useIntakeSubscriptions(works.length > 0);
  const titleOf = (id: string) => (
    (subscriptions.data || []).find((item) => item.id === id)?.title || id
  );

  const scans = useQueries({
    queries: works.map((id) => ({
      queryKey: ["pack-resume", id],
      queryFn: ({ signal }: { signal: AbortSignal }) => api<{ scan: Resumable | null }>(
        `/api/v1/subscriptions/${encodeURIComponent(id)}/pack/scan`,
        { signal },
      ),
      refetchInterval: (query: { state: { data?: { scan: Resumable | null } } }) => {
        const state = query.state.data?.scan?.state;
        return state === "queued" || state === "running" ? visiblePoll : false;
      },
    })),
  });

  // Old bookmarks may outlive the scan preview. An unresolved command stays
  // pinned to its original scan, even if the latest resumable scan changed.
  const marked = { subscriptionId: sub, jobId: params.get("scan") || "" };
  const legacyActive = marked.jobId && packOperation(params, marked) ? marked.jobId : "";
  const entries = works.map((id, index) => {
    const recent = scans[index]?.data?.scan;
    const receiptJob = (id === sub && legacyActive) || recordedScan(params, id);
    return { id, jobId: receiptJob || recent?.jobId, label: receiptJob ? "核对原授权" : workStatus(recent || null) };
  });
  const open = entries.filter((work): work is typeof work & { jobId: string } => !!work.jobId);
  const current = open.find(work => work.id === sub) || open[0] || null;
  const loading = scans.some((item) => item.isLoading);

  const go = (next: { id: string; jobId: string } | null) => setParams((value) => {
    const query = new URLSearchParams(value);
    bindLegacyPackOperation(query, marked);
    if (!next) {
      query.delete("sub");
      query.delete("scan");
      return query;
    }
    query.set("sub", next.id);
    query.set("scan", next.jobId);
    return query;
  }, { replace: true });

  useEffect(() => {
    if (loading) return;
    if (current) {
      if (current.id !== sub || params.get("scan") !== current.jobId) go(current);
    } else if (sub || params.get("scan")) {
      go(null);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [loading, current?.id, current?.jobId, sub, params]);

  const advance = () => {
    const next = open.find((work) => work.id !== current?.id);
    if (next) go(next);
    else onClose();
  };

  const tabs: WorkTabItem[] = entries.map(({ id, jobId, label }) => ({
    id,
    active: current?.id === id,
    disabled: !jobId,
    label: <>{titleOf(id)}<span className="muted"> · {label}</span></>,
    onSelect: () => { if (jobId) go({ id, jobId }); },
  }));

  return (
    <PickPanelShell attachedTaskCount={attachedTaskCount} tabs={tabs}>
      {current ? (
        <PackFillDialog
          key={current.id + ":" + current.jobId}
          subscriptionId={current.id}
          onClose={advance}
          onDone={async () => {
            await queryClient.invalidateQueries({ queryKey: ["pack-resume"] });
            await onDone();
          }}
          onRestart={{ label: open.length > 1 ? "挑下一部" : "知道了", run: advance }}
        />
      ) : loading ? (
        <Loading>正在看这一批还有什么可挑</Loading>
      ) : (
        <>
          {works.length > 0 && (
            <Empty hint="剩下的都在任务中心跑，不用守着。">这一批没有要挑的集了</Empty>
          )}
          <div className="pack-foot">
            <button className="primary" onClick={onClose}>知道了</button>
          </div>
        </>
      )}
    </PickPanelShell>
  );
}

export function MessageIntakeDialog({
  onClose,
  onDone,
}: {
  onClose: () => void;
  onDone: () => Promise<void>;
}) {
  const [params, setParams] = useSearchParams();
  const [text, setText] = useState("");
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [preview, setPreview] = useState<Preview | null>(null);
  const [checked, setChecked] = useState<Record<string, boolean>>({});
  const [attachment, setAttachment] = useState<AttachedTorrent | null>(null);
  const alive = useRef(false);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const [targetChoices,setTargetChoices] = useState<TargetChoices>({});
  const [result, setResult] = useState<CommitResult | null>(null);
  const [accepted, setAccepted] = useState<CommitResult>({ scanJobs: [], attachedTaskCount: 0 });
  const [completed, setCompleted] = useState<Set<string>>(new Set());
  const [unknown, setUnknown] = useState(false);
  const action = useActionFeedback();
  const receiptAnchor = useRef<HTMLDivElement>(null);
  const localOperations = useRef(new Set<string>());
  const operationIds = [...new Set(params.getAll("intakeOp")
    .filter(value=>/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value)))].slice(-3);
  const operationId = operationIds.at(-1) || "";
  const restoring=!!operationId && (unknown || !localOperations.current.has(operationId));
  const lookups=useQueries({queries:operationIds.map(id=>({
    queryKey:["intake-receipt",id],
    queryFn:({signal}: {signal:AbortSignal})=>api<CommitResult>("/api/v1/message/operations/"+encodeURIComponent(id),{signal}),
    enabled:restoring,
    retry:false,
  }))});
  const known=lookups.flatMap(({data})=>Array.isArray(data?.scanJobs)
    && Number.isSafeInteger(data.attachedTaskCount) ? [data] : []);
  const recovered: CommitResult | null=known.length ? {
    scanJobs:[...new Map(known.flatMap(receipt=>receipt.scanJobs).map(job=>[job.jobId,job])).values()],
    attachedTaskCount:known.reduce((count,receipt)=>count+receipt.attachedTaskCount,0),
    attachedTasks:[...new Map(known.flatMap(receipt=>receipt.attachedTasks || []).map(task=>[task.taskId,task])).values()],
  } : null;
  const missingReceipts = operationIds.length-known.length;

  const works = (params.get("works") || "").split(",").filter(Boolean);
  const batch = readBatchScans(params);

  const toggle = (id: string) => setPicked((current) => {
    const next = new Set(current);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  });

  const applyPreview = (data: Preview) => {
    setPreview(data);
    setTargetChoices({});
    setChecked(Object.fromEntries(
      data.rows.flatMap((row, index) => row.matches.map(
        (match) => [key(index, match.subscriptionId), match.titleAgrees === true && !row.torrentScope],
      )),
    ));
  };
  const runPreview = () => void action.run(async () => {
    setAttachment(null);
    const {archiveProof, ...data} = await post<PreviewEnvelope>("/api/v1/message/preview", {text, subscriptionIds: [...picked]});
    if (!alive.current) return;
    const registered = archiveAttachment(data, archiveProof, picked);
    if (registered) {
      setAttachment(registered);
      applyPreview(data);
      return;
    }
    if (archiveProof != null) {
      // An invalid exact grant cannot be silently reinterpreted as local history.
      applyPreview({...data, rows: data.rows.map(row => row.transferType === "magnet"
        ? {...row, matches: [], torrentScope: null, issue: "torrent_metadata_required", issueText: null} : row)});
      return;
    }
    applyPreview(filterMagnetPreview(data, text, picked));
  });
  const attachTorrent = (row: LinkRow, file: File) => void action.run(async () => {
    if (!needsTorrent(row) || preview?.linkCount !== 1 || preview.rows.length !== 1) return;
    const encoded = await readTorrent(file);
    if (!alive.current) return;
    const updated = await post<Preview>("/api/v1/message/preview", {
      text, subscriptionIds: [...picked], torrentMetadata: encoded,
    });
    if (!alive.current) return;
    const newRow = updated.rows[0];
    const scope = newRow?.torrentScope;
    if (updated.linkCount !== 1 || updated.rows.length !== 1 || newRow?.url !== row.url
        || newRow.transferType !== "magnet" || !scope || !scopeMatches(row.url, scope)) {
      throw new Error(newRow?.issueText || "未能核实这个种子的文件清单，不会启动下载。");
    }
    setAttachment({data: encoded, url: row.url, fingerprint: scope.fingerprint});
    applyPreview(updated);
  });

  const viewResult = (data: CommitResult, receiptId?: string) => {
    // Opening the accepted result is explicit. Clear the submitted dialog draft
    // before changing its result params, not after the router evaluates blockers.
    markFormSaved(receiptAnchor.current);
    if (data.scanJobs.length || receiptId) {
      setParams(current => {
        const next = new URLSearchParams(current);
        for (const name of ["works", "sub", "scan", "batchScan", "packOp"]) next.delete(name);
        data.scanJobs.forEach(job => next.append("batchScan", encodeBatchScan(job)));
        if (data.scanJobs.length) next.set("scan", data.scanJobs[0].jobId);
        if (receiptId && !next.getAll("intakeOp").includes(receiptId)) next.append("intakeOp",receiptId);
        return next;
      }, { replace: true });
    }
    setResult(data);
  };

  const runCommit = (mode: IntakeAction) => void action.run(async () => {
    if (unknown) return;
    const remaining = pickedLinks(preview, checked, targetChoices).filter(link=>!completed.has(link.id));
    const chosen = remaining.filter(link=>link.action === mode);
    if (!chosen.length) return;
    const targets=chosen.flatMap(link=>link.fills.map(fill=>fill.taskId));
    if (mode!=="scan_share" && (chosen.some(link=>!link.fills.length) || new Set(targets).size!==targets.length)) return;
    const scoped = chosen.find(link=>link.row.torrentScope);
    const manual = scoped && attachment && attachment.url === scoped.row.url
      && attachment.fingerprint === scoped.row.torrentScope?.fingerprint ? attachment : null;
    if (scoped && (chosen.length !== 1 || targets.length !== 1 || mode !== "offline_download"
        || (manual?.archive && (manual.archive.subscriptionId !== scoped.match.subscriptionId || manual.archive.taskId !== targets[0]))
        || (!manual && !autoScope(scoped.row, text, picked)))) {
      throw new Error("下载范围尚未核实，请返回重新预览。");
    }
    const selections = chosen.map(({row, match, fills}) => ({
      url: row.url, subscriptionId: match.subscriptionId, action: mode,
      ...(row.torrentScope ? { torrentFingerprint: row.torrentScope.fingerprint } : {}),
      taskIds: mode === "scan_share" ? [] : fills.map(fill=>fill.taskId),
    }));
    const operationId = createRequestId();
    localOperations.current.add(operationId);
    setParams(current => {
      const next = new URLSearchParams(current);
      next.append("intakeOp",operationId);
      return next;
    }, {replace:true});
    let data: CommitResult;
    try {
      data = await post<CommitResult>("/api/v1/message/commit", {
        text, selections, operationId, ...(manual
          ? manual.archive ? {registeredArchive: true} : {torrentMetadata: manual.data} : {}),
      });
    } catch (error) {
      const archiveUnavailable = !!scoped && !!attachment?.archive && error instanceof ApiError && error.status === 410;
      if (!archiveUnavailable && (!(error instanceof ApiError) || ![400, 403, 404, 422].includes(error.status))) {
        setAttachment(null);
        setUnknown(true);
        throw new Error("结果待核对，请先查看原任务。", { cause: error });
      }
      setParams(current=>{
        const next=new URLSearchParams(current);
        next.delete("intakeOp",operationId);
        return next;
      }, {replace:true});
      if (archiveUnavailable) {
        setAttachment(null);
        setPreview(null);
        setChecked({});
        setTargetChoices({});
        throw new Error("归档核对已失效，本次未提交。请重新预览。", {cause: error});
      }
      throw error;
    }
    const next: CommitResult = {
      scanJobs: [...new Map([...accepted.scanJobs, ...data.scanJobs].map(job=>[job.jobId,job])).values()],
      attachedTaskCount: accepted.attachedTaskCount + data.attachedTaskCount,
      attachedTasks: [...(accepted.attachedTasks || []), ...(data.attachedTasks || [])],
    };
    if (scoped) setAttachment(null);
    setAccepted(next);
    setCompleted(new Set([...completed, ...chosen.map(link=>link.id)]));
    if (chosen.length === remaining.length) viewResult(next, operationId);
    return next;
  }, undefined, { commitDraft: true });

  return (
    <div ref={receiptAnchor}>
      {batch.length ? (
        <BatchPickScreen batch={batch} attachedTaskCount={result?.attachedTaskCount ?? recovered?.attachedTaskCount ?? 0} onClose={onClose} onDone={onDone} />
      ) : result || works.length ? (
        <PickScreen
          works={works}
          attachedTaskCount={result?.attachedTaskCount ?? recovered?.attachedTaskCount ?? 0}
          onClose={onClose}
          onDone={onDone}
        />
      ) : restoring ? (
        <section className="pack-panel">
          {lookups.some(query=>query.isFetching) && <Loading>正在核对本次提交…</Loading>}
          {recovered && <>
            <p role="status">已受理 · {recovered.scanJobs.length} 个分享扫描 · {recovered.attachedTaskCount} 项获取任务</p>
            {recovered.scanJobs.length > 0 && <button className="primary" onClick={()=>viewResult(recovered)}>查看本批进度</button>}
          </>}
          {missingReceipts > 0 && !lookups.some(query=>query.isFetching) && <>
            <p role="status">{missingReceipts} 次提交暂未查到回执。请勿重复提交。</p>
            <button className="primary" onClick={()=>void Promise.all(lookups.map(query=>query.refetch()))}>再次核对回执</button>
          </>}
          <Link to="/jobs">查看任务</Link>
        </section>
      ) : preview ? (
        <PreviewScreen
          preview={preview}
          checked={checked}
          archiveHost={attachment?.archive?.sourceHost}
          setChecked={setChecked}
          onBack={() => { setPreview(null); setAttachment(null); }}
          onAttachTorrent={attachTorrent}
          onCommit={runCommit}
          busy={action.busy}
          completed={completed}
          unknown={unknown}
          onViewResult={()=>viewResult(accepted)}
          targetChoices={targetChoices}
          setTargetChoices={setTargetChoices}
        />
      ) : (
        <ComposeScreen
          text={text}
          setText={setText}
          picked={picked}
          toggle={toggle}
          onPreview={runPreview}
          busy={action.busy}
        />
      )}
      {(result?.attachedTasks?.length || recovered?.attachedTasks?.length) ? (
        <ul aria-label="本次获取任务">{(result?.attachedTasks || recovered?.attachedTasks || []).map((task,index)=>
          <li key={task.taskId}><Link to={jobDetailUrl("media:"+task.taskId)}>查看获取任务 {index+1}</Link></li>
        )}</ul>
      ) : null}
      <ActionNotice feedback={action.feedback} />
    </div>
  );
}
