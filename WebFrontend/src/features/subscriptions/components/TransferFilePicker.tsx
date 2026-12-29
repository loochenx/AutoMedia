import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeSelect } from "@/components/ui/native-select";
import { useLatestMutation } from "../../../shared/useLatestMutation";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { useLayoutEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { PriorFileRecord } from "../../jobs/components/PriorFileRecord";
import { fileReviewSuccessMessage, matchesFileRejection, parseFileReceipt, type FileReviewKind } from "../../jobs/fileReviewReceipt";
import { jobDetailUrl } from "../../jobs/presentation";
import { reserveFileReview, releaseFileReview, markFileReviewAccepted, rememberUnverifiedReviewForTracking, useFileReviewLock, useVerifiedFileReceipt, type FileCoordinate, type ScopedFileReceipt } from "../../jobs/fileReviewState";
import { createRequestId } from "../../../requestId";
import { api, ApiError, post } from "../../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import type { components } from "../../../generated/api";
import type { TaskCandidate } from "../../../types";
import { dateTimeLabel, linkStateLabel, sourceLabel, episodeCode, episodeOutputLabel, fileSizeLabel } from "../../../uiLabels";
import { CandidateCard, candidateBlockReason, candidateTitle } from "../../resources/components/candidateParts";

export function candidateDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "选择资源";
  return `为 S${season.padStart(2, "0")}E${number.padStart(2, "0")} 选择资源`;
}

function filesDialogTitle(episode: string | null) {
  const [season, number] = (episode || "").split("x");
  if (!season || !number) return "查看原转存文件";
  return `S${season.padStart(2, "0")}E${number.padStart(2, "0")} · 原转存文件`;
}

type ReviewTask = components["schemas"]["TransferFileReviewTask"];
type ReviewTarget = { task: ReviewTask; transferId: string };
const manifestSavedMessage = "已保存原下载清单";

export function TransferFileDialog({
  taskId, episode, coordinate: initialCoordinate, verify, onClose, onDone, onConfirmed, single = false,
}: {
  taskId: string; single?: boolean;
  episode: string | null;
  coordinate: FileCoordinate;
  verify: boolean;
  onClose: () => void;
  onDone: (task?: ReviewTask) => Promise<void>;
  onConfirmed: (receipt: ScopedFileReceipt) => void;
}) {
  const [target, setTarget] = useState<ReviewTarget>();
  const [last, setLast] = useState<ScopedFileReceipt>();
  const [readDirectory, setReadDirectory] = useState(false);
  const activeTask = target?.task;
  const activeTaskId = activeTask?.taskId ?? taskId;
  const coordinate = activeTask ? (activeTask.episode ? `${activeTask.season}x${activeTask.episode}` : null) : episode;
  const verifiedLast = useVerifiedFileReceipt(last).verified;
  const title = verify ? "核对原下载目录" : filesDialogTitle(coordinate);
  return (
    <Dialog title={activeTask ? `${activeTask.title} · ${title}` : title} onClose={onClose}>
      {verifiedLast && <p className="action-notice success" role="status">{episodeCode(verifiedLast.season, verifiedLast.episode)} · {fileReviewSuccessMessage(verifiedLast.kind)}{" "}
        <Link to={jobDetailUrl(verifiedLast.jobId)} state={{ fileReceiptOrigin: { receipt: verifiedLast } }}>查看任务结果</Link>
      </p>}
      {verify && !readDirectory ? <Button variant="outline" onClick={() => setReadDirectory(true)}>查询 115 目录</Button> :
      <TransferFilePicker
        key={activeTaskId}
        taskId={activeTaskId} single={single}
        coordinate={activeTask ?? initialCoordinate}
        expectedTransferId={target?.transferId}
        verify={verify}
        onDone={() => onDone(activeTask)}
        onSelectTask={next => {
          setLast(undefined);
          setTarget(next);
        }}
        onConfirmed={(result, next) => {
          if (!next) {
            onConfirmed(result);
            return;
          }
          setLast(result);
          setTarget(next);
        }}
      />}
    </Dialog>
  );
}

export function TransferFilePicker({
  taskId,
  coordinate,
  onDone,
  onSelectTask,
  onConfirmed,
  verify = false,
  expectedTransferId,single=false,
}: {
  taskId: string;
  coordinate: FileCoordinate;
  verify?: boolean;
  expectedTransferId?: string;single?:boolean;
  onDone: () => Promise<void>;
  onSelectTask: (next: ReviewTarget) => void;
  onConfirmed: (receipt: ScopedFileReceipt, next?: ReviewTarget) => void;
}) {
  const guard = useFileReviewLock(taskId);
  const blockedOnce = useRef(false);
  if (guard.blocked) blockedOnce.current = true;
  const remoteVerify = verify && !blockedOnce.current;
  const files = useQuery({
    queryKey: ["transfer-files", taskId, remoteVerify, guard.scope],
    queryFn: ({ signal }) => api<components["schemas"]["TransferFilePage"]>(
      `/api/v1/tasks/${encodeURIComponent(taskId)}/transfer-files${remoteVerify ? "?verify=true" : ""}`,
      { signal },
    ),
    refetchOnMount: "always",
    refetchOnWindowFocus: false,
    refetchOnReconnect: !verify,
    networkMode: verify ? "always" : "online",
    retry: false,
  });
  const action = useActionFeedback();
  const mounted = useRef(false);
  useLayoutEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  const locked = useRef(false);
  const [uncertain, setUncertain] = useState(false);
  const [storageFailed, setStorageFailed] = useState(false);
  const source = "media:" + taskId;
  const submit = (op: string, body: unknown, kind: FileReviewKind, next?: ReviewTarget) => {
    if (locked.current || uncertain || storageFailed || !guard.scope || guard.blocked || !files.isFetchedAfterMount || files.error || files.isFetching) return;
    if (!/^[a-zA-Z0-9_-]{1,128}$/.test(coordinate.subscriptionId) || !Number.isSafeInteger(coordinate.season) ||
      coordinate.season < 0 || !Number.isSafeInteger(coordinate.episode) || coordinate.episode < 0) return;
    const requestId = createRequestId();
    const scope = guard.scope;
    if (!reserveFileReview(scope, taskId, op, requestId)) { setStorageFailed(true); return; }
    locked.current = true;
    void action.run(async () => {
      const unknownResult = () => { if (mounted.current) setUncertain(true); };
      let result: components["schemas"]["TaskActionResult"];
      try {
        result = await api(`/api/v1/tasks/${encodeURIComponent(taskId)}/${op}`, {
          method: "POST", headers: { "X-AutoMedia-Review-Request": requestId }, body: JSON.stringify(body),
        }, () => false);
      } catch (error) {
        if (error instanceof ApiError && matchesFileRejection(error.status, error.reviewRejection, taskId, op, requestId)) {
          locked.current = false; // Explicit rejection, not an accepted command.
          releaseFileReview(scope, taskId, op, requestId);
          throw error;
        }
        unknownResult();
        return;
      }
      const receipt = parseFileReceipt(source, kind, result);
      if (!receipt) { unknownResult(); return; }
      markFileReviewAccepted(scope, taskId, op, requestId);
      if (mounted.current && receipt.jobId) {
        const scoped = { ...coordinate, kind: receipt.kind, source, jobId: receipt.jobId, scope };
        rememberUnverifiedReviewForTracking(scoped);
        onConfirmed(scoped, next);
      }
      // Settlement is independent of rendering the next snapshot. Never enable a
      // duplicate command or report failure if a later cache refresh fails.
      await Promise.resolve().then(() => onDone()).catch(() => undefined);
    });
  };
  type RecheckResult = { manifestSaved: true } | { manifestSaved: false; error: unknown };
  const [pendingRecheckRead, setPendingRecheckRead] = useState<RecheckResult | null>(null);
  const [selectedPack, setSelectedPack] = useState("");
  const readRecheckResult = async (result: RecheckResult) => {
    await files.refetch({ throwOnError: true });
    setPendingRecheckRead(null);
    if (!result.manifestSaved) throw result.error;
  };
  if (files.isLoading) return <Loading />;
  if (files.error) {
    if (verify) return <section>
      <ErrorState error={files.error} />
      <Button type="button" variant="outline" disabled={files.isFetching} onClick={() => void files.refetch()}>重新核对原下载目录</Button>
    </section>;
    if (!pendingRecheckRead) return <ErrorState error={files.error} />;
    return <section>
      <p role="status">{pendingRecheckRead.manifestSaved
        ? "清单已保存，但读取失败。刷新不会重新核对原下载。"
        : "暂时读不到最新结果。刷新不会重新核对原下载。"}</p>
      <ErrorState error={files.error} />
      <Button type="button" variant="outline" disabled={action.busy || files.isFetching} onClick={() => void action.run(
        () => readRecheckResult(pendingRecheckRead), manifestSavedMessage,
      )}>刷新清单</Button>
    </section>;
  }
  if (!files.isFetchedAfterMount || files.isFetching && !files.data) return <Loading />;
  if (storageFailed || guard.unavailable) return <Empty hint="当前会话无法安全记录提交，请重新登录或启用本站存储。">暂时不能提交</Empty>;
  if (uncertain || (guard.blocked && !locked.current)) return <section>
    {["no_matching_file", "held_transfer_missing"].includes(files.data?.recovery?.reasonCode || "") && <p>原转存文件不含本集</p>}
    <p role="status">{guard.recorded ? "已有提交记录。请先查看原任务，不要重复提交。" : "未收到提交结果。请先查看原任务，不要重复提交。"}</p>
    <Button asChild variant="outline"><Link to={jobDetailUrl(source)}>查看原任务</Link></Button>
  </section>;
  const rows = files.data?.files || [];
  const recovery = files.data?.recovery;
  if (recovery?.reasonCode === "read_only") return <section className="decision-panel-body">
    <p>{recovery.reason}</p>
    {recovery.transferId && <Button asChild variant="outline">
      <Link to={"/resources/transfers/" + encodeURIComponent(recovery.transferId)}>查看转存记录</Link>
    </Button>}
  </section>;
  if (!verify && !recovery) return <Empty>没有可执行的文件核对记录</Empty>;
  if (recovery?.reasonCode === "identity_prior_acquisition_requires_reconciliation") return <PriorFileRecord taskId={taskId} />;
  if (expectedTransferId && recovery?.transferId !== expectedTransferId) {
    return <Empty hint="请从任务中心重新打开本集。">本集的原转存已变化</Empty>;
  }
  const relatedTasks = files.data?.relatedFileTasks || [];
  const otherTask = !single && relatedTasks.find(task => task.taskId !== taskId);
  const transferId = recovery?.transferId;
  const group = !verify && otherTask && transferId ? (
    <Label className="field-group">
      <span>本次转存的相关分集</span>
      <NativeSelect value={taskId} disabled={action.busy || files.isFetching} onChange={event => {
        const task = relatedTasks.find(item => item.taskId === event.target.value);
        if (task) onSelectTask({ task, transferId });
      }}>
        {!relatedTasks.some(task => task.taskId === taskId) && <option value={taskId} disabled>当前任务</option>}
        {relatedTasks.map(task => (
          <option key={task.taskId} value={task.taskId}>
            {task.title}{task.episode > 0 && ` · ${episodeCode(task.season, task.episode)}`}
          </option>
        ))}
      </NativeSelect>
    </Label>
  ) : null;
  const output = relatedTasks.find(task => task.taskId === taskId)?.episodeOutput;
  const busy = action.busy || files.isFetching;
  const reviewContext = <>
    {group}
    {output && <p className="muted">整理编号 {episodeOutputLabel(output)}</p>}
    {recovery?.fileCheckOutcome && <p role="status">
      {recovery.fileCheckOutcome.finished ? (recovery.canRecheckFiles ? "自动核查已停止，可手动重查。" : "核查已结束：") : "最近一次核查："}
      {recovery.fileCheckOutcome.reason} · {dateTimeLabel(recovery.fileCheckOutcome.checkedAt)}
    </p>}
    {recovery?.canRecheckFiles && recovery.transferVersion && <>
      <p>从 115 重新读取这次下载的文件清单，保存核对结果，不会重新下载。</p>
      <Button type="button" disabled={busy} onClick={() => void action.run(async () => {
        let result: RecheckResult;
        try {
          await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/recheck-transfer-files`, {
            taskVersion: recovery.taskVersion, transferVersion: recovery.transferVersion,
          });
          result = { manifestSaved: true };
        } catch (error) {
          // 115 没确认完成时，后端可能已保存核查结论再返回非 2xx。
          // 只用 GET 读取结论，不能重跑核查或显示清单保存成功。
          result = { manifestSaved: false, error };
        }
        setPendingRecheckRead(result);
        await readRecheckResult(result);
      }, manifestSavedMessage)}>从 115 核对文件</Button>
    </>}
  </>;
  const held = recovery?.reasonCode === "held_transfer_missing" || recovery?.reasonCode === "held_transfer_unverified";
  const next = otherTask && transferId ? { task: otherTask, transferId } : undefined;
  if (verify) {
    const remote = files.data?.remoteCheck;
    return <section className="decision-panel-body">
      <div className="decision-callout file-check-result">
        <p>{remote?.reason || recovery?.reason || "暂未取得原目录核对结果"}</p>
        {remote && <p className="muted">已核对 {remote.directoryCount} 个目录、{remote.fileCount} 个文件。</p>}
        {remote?.matchedFileName && <p className="break-all">候选文件：{remote.matchedFileName}</p>}
        <p className="muted">{remote?.status === "unmatched" && !remote.directoryCount && !remote.fileCount
          ? "未向 115 发起查询。"
          : "本次仅核对原目录，未重新转存。请在 115 查看下载记录，确认结果前不要重复提交。"}</p>
      </div>
    </section>;
  }
  if (recovery?.status === "adopt_existing") {
    return <section className="decision-panel-body">
      {reviewContext}
      <div className="decision-callout">
        <div>
          <p>{recovery.reason}</p>
          <p>核验通过后，将已有文件计入本集，无需重新下载。</p>
        </div>
      </div>
      <div className="button-row">
        <Button type="button" disabled={busy} onClick={() => submit("adopt-existing", {
          fileId: recovery.suggestedFileId, taskVersion: recovery.taskVersion,
          transferVersion: recovery.transferVersion, assetId: recovery.localAssetId,
          assetVersionId: recovery.localAssetVersionId,
        }, "adopted", next)}>核验并使用已有文件</Button>
      </div>
      <ActionNotice feedback={action.feedback} />
    </section>;
  }
  if (recovery?.reasonCode === "cross_season_numbering") {
    const packs = recovery.confirmedPacks ?? [];
    const pack = packs.find(item => item.resourceId === selectedPack);
    return <section className="candidate-section">
      {reviewContext}
      <p role="status">{recovery.reason}</p>
      {rows.map(file => <p key={file.fileId}>{file.name}</p>)}
      {packs.length > 0 && recovery.transferVersion && <>
        <Label className="field-group">
          <span>已确认连续编号的合集</span>
          <NativeSelect value={pack?.resourceId ?? ""} disabled={busy} onChange={event => {
            action.clearFeedback();
            setSelectedPack(event.target.value);
          }}>
            <option value="">选择合集</option>
            {packs.map(item => <option value={item.resourceId} key={item.resourceId}>{item.title}</option>)}
          </NativeSelect>
        </Label>
        {pack && <p>{pack.canReuse
          ? "只复用已完成的转存；证据变化时停下，不会重新转存。"
          : "未找到可复用的文件。新转存可能转入整包，仍只为当前集建任务。"}</p>}
        <Button type="button" variant="outline" disabled={busy || !pack} onClick={() => pack && submit("replace-source", {
          taskVersion: recovery.taskVersion, transferVersion: recovery.transferVersion,
          confirmedPackResourceId: pack.resourceId, reuseOnly: Boolean(pack.canReuse),
        }, pack.canReuse ? "pack_reused" : "pack_replaced", next)}>{pack ? (pack.canReuse ? "复用已有转存" : "新转存补本集") : "选择合集后继续"}</Button>
      </>}
      <ActionNotice feedback={action.feedback} />
    </section>;
  }
  // A disproved batch has no file choice. Put the real decision first; keep
  // the rejected files available as evidence without rendering dead controls.
  const excludedBatch = rows.length > 0 && recovery?.canReplaceSource && !!recovery.transferVersion &&
    (recovery.reasonCode === "held_transfer_missing" ||
      (recovery.reasonCode === "no_matching_file" && recovery.confirmableFileIds?.length === 0));
  if (held && !recovery?.canReplaceSource) {
    return <section>
      {reviewContext}
      <p role="status">{recovery?.reason}</p>
      <ActionNotice feedback={action.feedback} />
    </section>;
  }
  if (!rows.length && !recovery?.canReplaceSource) {
    const outcome = recovery?.fileCheckOutcome;
    return <>{reviewContext}<Empty hint={outcome ? undefined : recovery?.reason || "请核对原结果或换源。"}>
      {outcome?.finished ? "未能确认原下载文件"
        : recovery?.reasonCode === "manifest_truncated" ? "文件清单待核对" : "未收到视频文件"}
    </Empty>
      <ActionNotice feedback={action.feedback} />
    </>;
  }
  return (
    <section className="candidate-section">
      {reviewContext}
      {!held && rows.length > 0 && (!recovery || ["ready", "choose_file"].includes(recovery.status)) &&
        <p>请核对文件名和集号。确认后会按本集编号重命名并入库。没有对应文件时，请勿选择。</p>}
      {recovery && rows.length > 0 && <p>{excludedBatch ? "原转存文件不含本集" : recovery.reason}</p>}
      {!excludedBatch && rows.map((file) => (
        <article className="candidate" key={file.fileId}>
          <div>
            <strong>{file.name}</strong>
            {recovery?.suggestedFileId === file.fileId && <p>与本集匹配</p>}
            <p>{fileSizeLabel(file.size)}</p>
          </div>
          {!held && recovery?.confirmableFileIds && !recovery.confirmableFileIds.includes(file.fileId)
            ? <span className="muted">与本集不匹配</span>
            : !held && <Button type="button"
            disabled={busy || (recovery != null && !["ready", "choose_file"].includes(recovery.status))}
            onClick={() => submit("confirm-file", {
              fileId: file.fileId, taskVersion: recovery?.taskVersion,
              transferVersion: recovery?.transferVersion ?? undefined,
            }, "confirmed", next)}
          >
            确认用于本集
          </Button>}
        </article>
      ))}
      {recovery?.canReplaceSource && recovery.transferVersion && <>
        <p>{held ? "将按当前目录为本集创建新任务，可能触发 115 转存。原文件和记录会保留。" : "为本集重新找资源，可能发起新的 115 转存。原记录会保留。"}</p>
        <Button type="button" variant="outline" disabled={busy} onClick={() => submit("replace-source", {
          taskVersion: recovery.taskVersion, transferVersion: recovery.transferVersion,
        }, "replaced")}>换源补集</Button>
      </>}
      <ActionNotice feedback={action.feedback} />
      {excludedBatch && <details><summary>查看原文件（{rows.length}）</summary>
        <ul>{rows.map(file => <li className="break-all" key={file.fileId}>{file.name} · {fileSizeLabel(file.size)}</li>)}</ul>
      </details>}
    </section>
  );
}

function needsForce(item: TaskCandidate) {
  return item.transferType === "share" && ["locked", "uncertain", "unsupported"].includes(item.linkState || "");
}

export function SubscriptionCandidates({
  taskId, onDone, onSelected, expectedDecisionAt, episodeTitle, recheck,
}: {
  taskId: string;
  onDone: () => Promise<void>;
  onSelected: () => void;
  expectedDecisionAt?: string;
  episodeTitle?: string;
  recheck?: (expectedVersion?: string) => Promise<string>;
}) {
  const client = useQueryClient();
  const path = `/api/v1/tasks/${encodeURIComponent(taskId)}`;
  const candidates = useQuery({
    queryKey: ["candidates", taskId, expectedDecisionAt],
    queryFn: ({ signal }) => api<TaskCandidate[]>(path + "/candidates", { signal }),
    staleTime: 0,
    refetchOnMount: "always",
  });
  const action = useActionFeedback();
  const [confirming, setConfirming] = useState<TaskCandidate | null>(null);
  const [checkedAfter, setCheckedAfter] = useState<number | null>(null);
  const [needsCheck, setNeedsCheck] = useState(false);
  const taskKey = ["select-candidate", taskId];
  const mutationKey = [...taskKey, expectedDecisionAt];
  const submitting = !!useLatestMutation({ mutationKey: taskKey, status: "pending" });
  const last = useLatestMutation({ mutationKey, exact: true });
  const selection = useMutation({
    mutationKey,
    retry: false,
    networkMode: "always",
    mutationFn: async (item: TaskCandidate) => {
      await recheck?.(expectedDecisionAt);
      await post(path + "/select-candidate", {
        candidateId: item.id,
        force: needsForce(item),
        confirmReviewedNumbering: Boolean(item.requiresNumberingConfirmation),
        expectedDecisionAt,
      });
    },
    onSuccess: () => { void Promise.resolve().then(() => onDone()).catch(() => undefined); },
  });
  const select = (item: TaskCandidate) => {
    if (client.isMutating({ mutationKey: taskKey })) return;
    setConfirming(null);
    if (!candidates.data?.includes(item)) {
      setNeedsCheck(true);
      return;
    }
    selection.mutate(item, { onSuccess: onSelected });
  };
  const reload = (refresh: boolean) => {
    setConfirming(null);
    setNeedsCheck(true);
    void action.run(async () => {
      const result = refresh ? await post<{ task?: { id?: string; updatedAt?: string } }>(path + "/candidates/refresh") : null;
      if (result?.task?.id && result.task.id !== taskId) throw new Error("任务已变化，请重新核对");
      const version = await recheck?.(result?.task?.updatedAt);
      // A new version mounts its own candidate query. Never put new rows under the previous version.
      if (version === expectedDecisionAt) await candidates.refetch({ throwOnError: true });
      setCheckedAfter(last?.submittedAt ?? null);
      setNeedsCheck(false);
      if (refresh) await onDone();
    }, refresh ? "候选已刷新" : "已重新核对");
  };
  if (submitting) return <p role="status">正在提交选源，请等待结果…</p>;
  if (last?.status === "success" && expectedDecisionAt) return <p role="status">已选择资源，请查看任务结果。</p>;
  if (needsCheck || (last?.status === "error" && checkedAfter !== last.submittedAt)) return (
    <section className="candidate-section">
      <p role="status">{action.busy ? "正在核对候选和待办…" : "暂时无法确认选源结果，请先核对待办和任务记录。"}</p>
      <ActionNotice feedback={action.feedback} />
      {last?.error && <ErrorState error={last.error} />}
      <Button variant="outline" type="button" disabled={action.busy} onClick={() => reload(false)}>重新核对待办</Button>
    </section>
  );
  if (candidates.isLoading) return <Loading />;
  if (candidates.error) return <ErrorState error={candidates.error} />;
  const busy = action.busy || candidates.isFetching;
  const invalidTask = candidates.data?.some(item => item.selectionBlockCode === "invalid_context");
  const hasChoices = candidates.data?.some((item) => !candidateBlockReason(item));
  const hasCheckable = (candidates.data || []).some((item) => item.linkCheckApplicable !== false && item.transferType !== "ed2k" && item.transferType !== "magnet");
  return (
    <section className="candidate-section">
      {!!candidates.data?.length && !hasChoices && !invalidTask && <p>当前没有可选来源。可从本地资源库刷新候选，不会重新下载。</p>}
      {expectedDecisionAt && hasChoices &&
        <p>请选择本集的下载来源。下一步可核对资源和覆盖集数，确认后才会提交给 115。</p>}
      {!invalidTask && <div className="candidate-tools">
        <Button type="button" variant="outline" disabled={busy} onClick={() => reload(true)}><RefreshCw size={15} />从资源库刷新</Button>
        {hasCheckable && <Button type="button" variant="outline" disabled={busy} onClick={() => void action.run(async () => { const result = await post(`/api/v1/tasks/${encodeURIComponent(taskId)}/candidates/check`); await candidates.refetch(); return result; }, "检测已提交")}>检测链接有效性</Button>}
      </div>}
      {!candidates.data?.length ? <Empty hint="可重新检索或添加来源。">暂无候选资源</Empty> : candidates.data.map((item) => (
        <CandidateCard
          key={item.id}
          item={item}
          busy={busy}
          onSelect={() => item.requiresNumberingConfirmation || expectedDecisionAt
            ? setConfirming(item)
            : select(item)}
        />
      ))}
      {confirming && <Dialog title={confirming.requiresNumberingConfirmation ? "确认转存本集" : "确认获取所选资源"} presentation="sheet" onClose={() => setConfirming(null)}>
        {episodeTitle && <p>{episodeTitle}</p>}
        <strong className="break-all">{candidateTitle(confirming)}</strong>
        <p>
          {sourceLabel(confirming.source)} · {confirming.transferLabel || (
            confirming.transferType === "share" ? "分享链接" : confirming.transferType === "magnet" ? "磁力链接" :
            confirming.transferType === "ed2k" ? "电驴链接" : "传输方式未知"
          )} · {linkStateLabel(confirming.linkState || (confirming.transferType === "share" ? "unchecked" : "not_applicable"))}
        </p>
        {needsForce(confirming) && <p className="op-failed">链接尚未通过核验，继续获取可能失败。</p>}
        <p>{confirming.requiresNumberingConfirmation ? "将使用这条已核对编号的资源提交 115 转存。转存后仍会核验文件，未确认的文件不会入库。" : "将使用所选资源继续获取。其他候选不会提交。"}</p>
        {(confirming.coverageKind === "season_pack" || (confirming.coveredEpisodeCount || 0) > 1) &&
          <p className="muted">{confirming.coveredEpisodeCount ? `覆盖 ${confirming.coveredEpisodeCount} 集。` : "合集资源。"}115 可能转入整包，此次选择只针对当前集。</p>}
        <div className="button-row dialog-footer">
          <Button variant="outline" type="button" onClick={() => setConfirming(null)}>取消</Button>
          <Button type="button" disabled={busy} onClick={() => select(confirming)}>{confirming.requiresNumberingConfirmation ? "确认提交 115" : "确认获取"}</Button>
        </div>
      </Dialog>}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}
