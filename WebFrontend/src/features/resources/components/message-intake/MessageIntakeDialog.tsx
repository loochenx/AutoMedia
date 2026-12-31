import { Button } from "@/components/ui/button";
import { useQueries } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, ApiError, post } from "../../../../api";
import { markFormSaved, useActionFeedback } from "../../../../hooks";
import { createRequestId } from "../../../../requestId";
import { ActionNotice, Loading } from "../../../../shared/ui";
import type {
  MessageCommitResponse as CommitResult,
  MessageLinkRow as LinkRow,
  MessagePreviewResponse as Preview,
} from "../../../../types";
import { jobDetailUrl } from "../../../jobs/presentation";
import { autoScope, filterMagnetPreview, scopeMatches } from "../../model/messageTorrent";
import { ComposeScreen } from "./ComposeScreen";
import {
  archiveAttachment,
  type AttachedTorrent,
  encodeBatchScan,
  type IntakeAction,
  intakeKey,
  needsTorrent,
  pickedLinks,
  type PreviewEnvelope,
  readBatchScans,
  readTorrent,
  type TargetChoices,
} from "./intakeShared";
import { BatchPickScreen, PickScreen } from "./PickScreens";
import { PreviewScreen } from "./PreviewScreen";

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
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);
  const [targetChoices, setTargetChoices] = useState<TargetChoices>({});
  const [result, setResult] = useState<CommitResult | null>(null);
  const [accepted, setAccepted] = useState<CommitResult>({ scanJobs: [], attachedTaskCount: 0 });
  const [completed, setCompleted] = useState<Set<string>>(new Set());
  const [unknown, setUnknown] = useState(false);
  const action = useActionFeedback();
  const receiptAnchor = useRef<HTMLDivElement>(null);
  const localOperations = useRef(new Set<string>());

  const operationIds = [
    ...new Set(params.getAll("intakeOp").filter(value => /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(value))),
  ].slice(-3);
  const operationId = operationIds.at(-1) || "";
  const restoring = !!operationId && (unknown || !localOperations.current.has(operationId));

  const lookups = useQueries({
    queries: operationIds.map(id => ({
      queryKey: ["intake-receipt", id],
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        api<CommitResult>("/api/v1/message/operations/" + encodeURIComponent(id), { signal }),
      enabled: restoring,
      retry: false,
    })),
  });
  const known = lookups.flatMap(({ data }) =>
    Array.isArray(data?.scanJobs) && Number.isSafeInteger(data.attachedTaskCount) ? [data] : [],
  );
  const recovered: CommitResult | null = known.length
    ? {
        scanJobs: [...new Map(known.flatMap(receipt => receipt.scanJobs).map(job => [job.jobId, job])).values()],
        attachedTaskCount: known.reduce((count, receipt) => count + receipt.attachedTaskCount, 0),
        attachedTasks: [
          ...new Map(known.flatMap(receipt => receipt.attachedTasks || []).map(task => [task.taskId, task])).values(),
        ],
      }
    : null;
  const missingReceipts = operationIds.length - known.length;

  const works = (params.get("works") || "").split(",").filter(Boolean);
  const batch = readBatchScans(params);

  const toggle = (id: string) =>
    setPicked(current => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const applyPreview = (data: Preview) => {
    data = { ...data, rows: data.rows.map(row => ({
      ...row, transferType: row.transferType === "115" ? "share" : row.transferType,
      matches: (row.scanRequired && row.issue ? [] : row.matches || []).map(match => ({ ...match, fills: match.fills || [] })),
    })) };
    setPreview(data);
    setTargetChoices({});
    setChecked(
      Object.fromEntries(
        data.rows.flatMap((row, index) =>
          row.matches.map(match => [intakeKey(index, match.subscriptionId), match.titleAgrees === true && !row.torrentScope]),
        ),
      ),
    );
  };

  const runPreview = () =>
    void action.run(async () => {
      setAttachment(null);
      const { archiveProof, ...data } = await post<PreviewEnvelope>("/api/v1/message/preview", {
        text,
        subscriptionIds: [...picked],
      });
      if (!alive.current) return;
      const registered = archiveAttachment(data, archiveProof, picked);
      if (registered) {
        setAttachment(registered);
        applyPreview(data);
        return;
      }
      if (archiveProof != null) {
        // An invalid exact grant cannot be silently reinterpreted as local history.
        applyPreview({
          ...data,
          rows: data.rows.map(row =>
            row.transferType === "magnet"
              ? { ...row, matches: [], torrentScope: null, issue: "torrent_metadata_required", issueText: null }
              : row,
          ),
        });
        return;
      }
      applyPreview(filterMagnetPreview(data, text, picked));
    });

  const attachTorrent = (row: LinkRow, file: File) =>
    void action.run(async () => {
      if (!needsTorrent(row) || preview?.linkCount !== 1 || preview.rows.length !== 1) return;
      const encoded = await readTorrent(file);
      if (!alive.current) return;
      const updated = await post<Preview>("/api/v1/message/preview", {
        text,
        subscriptionIds: [...picked],
        torrentMetadata: encoded,
      });
      if (!alive.current) return;
      const newRow = updated.rows[0];
      const scope = newRow?.torrentScope;
      if (
        updated.linkCount !== 1 ||
        updated.rows.length !== 1 ||
        newRow?.url !== row.url ||
        newRow.transferType !== "magnet" ||
        !scope ||
        !scopeMatches(row.url, scope)
      ) {
        throw new Error(newRow?.issueText || "未能核实这个种子的文件清单，不会启动下载。");
      }
      setAttachment({ data: encoded, url: row.url, fingerprint: scope.fingerprint });
      applyPreview(updated);
    });

  const viewResult = (data: CommitResult, receiptId?: string) => {
    // Opening the accepted result is explicit. Clear the submitted dialog draft
    // before changing its result params, not after the router evaluates blockers.
    markFormSaved(receiptAnchor.current);
    if (data.scanJobs.length || receiptId) {
      setParams(
        current => {
          const next = new URLSearchParams(current);
          for (const name of ["works", "sub", "scan", "batchScan", "packOp"]) next.delete(name);
          data.scanJobs.forEach(job => next.append("batchScan", encodeBatchScan(job)));
          if (data.scanJobs.length) next.set("scan", data.scanJobs[0].jobId);
          if (receiptId && !next.getAll("intakeOp").includes(receiptId)) next.append("intakeOp", receiptId);
          return next;
        },
        { replace: true },
      );
    }
    setResult(data);
  };

  const runCommit = (mode: IntakeAction) =>
    void action.run(
      async () => {
        if (unknown) return;
        const remaining = pickedLinks(preview, checked, targetChoices).filter(link => !completed.has(link.id));
        const chosen = remaining.filter(link => link.action === mode);
        if (!chosen.length) return;
        const targets = chosen.flatMap(link => link.fills.map(fill => fill.taskId));
        if (mode !== "scan_share" && (chosen.some(link => !link.fills.length) || new Set(targets).size !== targets.length)) return;
        const scoped = chosen.find(link => link.row.torrentScope);
        const manual =
          scoped && attachment && attachment.url === scoped.row.url && attachment.fingerprint === scoped.row.torrentScope?.fingerprint
            ? attachment
            : null;
        if (
          scoped &&
          (chosen.length !== 1 ||
            targets.length !== 1 ||
            mode !== "offline_download" ||
            (manual?.archive && (manual.archive.subscriptionId !== scoped.match.subscriptionId || manual.archive.taskId !== targets[0])) ||
            (!manual && !autoScope(scoped.row, text, picked)))
        ) {
          throw new Error("下载范围尚未核实，请返回重新预览。");
        }
        const selections = chosen.map(({ row, match, fills }) => ({
          url: row.url,
          subscriptionId: match.subscriptionId,
          action: mode,
          ...(row.torrentScope ? { torrentFingerprint: row.torrentScope.fingerprint } : {}),
          taskIds: mode === "scan_share" ? [] : fills.map(fill => fill.taskId),
        }));
        const nextOperationId = createRequestId();
        localOperations.current.add(nextOperationId);
        setParams(
          current => {
            const next = new URLSearchParams(current);
            next.append("intakeOp", nextOperationId);
            return next;
          },
          { replace: true },
        );
        let data: CommitResult;
        try {
          data = await post<CommitResult>("/api/v1/message/commit", {
            text,
            selections,
            operationId: nextOperationId,
            ...(manual ? (manual.archive ? { registeredArchive: true } : { torrentMetadata: manual.data }) : {}),
          });
        } catch (error) {
          if (!alive.current) throw error; // Never rewrite the URL after the user left this dialog.
          const archiveUnavailable = !!scoped && !!attachment?.archive && error instanceof ApiError && error.status === 410;
          if (!archiveUnavailable && (!(error instanceof ApiError) || ![400, 403, 404, 422].includes(error.status))) {
            setAttachment(null);
            setUnknown(true);
            throw new Error("结果待核对，请先查看原任务。", { cause: error });
          }
          setParams(
            current => {
              const next = new URLSearchParams(current);
              next.delete("intakeOp", nextOperationId);
              return next;
            },
            { replace: true },
          );
          if (archiveUnavailable) {
            setAttachment(null);
            setPreview(null);
            setChecked({});
            setTargetChoices({});
            throw new Error("归档核对已失效，本次未提交。请重新预览。", { cause: error });
          }
          throw error;
        }
        if (!alive.current) return;
        // A known acceptance changes the underlying list, not the submitted
        // operation. A refresh failure must never turn acceptance into a retry.
        void onDone().catch(() => undefined);
        const next: CommitResult = {
          scanJobs: [...new Map([...accepted.scanJobs, ...data.scanJobs].map(job => [job.jobId, job])).values()],
          attachedTaskCount: accepted.attachedTaskCount + data.attachedTaskCount,
          attachedTasks: [...(accepted.attachedTasks || []), ...(data.attachedTasks || [])],
        };
        if (scoped) setAttachment(null);
        setAccepted(next);
        setCompleted(new Set([...completed, ...chosen.map(link => link.id)]));
        if (chosen.length === remaining.length) viewResult(next, nextOperationId);
        return next;
      },
      undefined,
      { commitDraft: true },
    );

  return (
    <div ref={receiptAnchor}>
      {batch.length ? (
        <BatchPickScreen
          batch={batch}
          attachedTaskCount={result?.attachedTaskCount ?? recovered?.attachedTaskCount ?? 0}
          onClose={onClose}
          onDone={onDone}
        />
      ) : result || works.length ? (
        <PickScreen
          works={works}
          attachedTaskCount={result?.attachedTaskCount ?? recovered?.attachedTaskCount ?? 0}
          onClose={onClose}
          onDone={onDone}
        />
      ) : restoring ? (
        <section className="pack-panel">
          {lookups.some(query => query.isFetching) && <Loading>正在核对本次提交…</Loading>}
          {recovered && (
            <>
              <p role="status">
                已受理 · {recovered.scanJobs.length} 个分享扫描 · {recovered.attachedTaskCount} 项获取任务
              </p>
              {recovered.scanJobs.length > 0 && (
                <Button onClick={() => viewResult(recovered)}>
                  查看本批进度
                </Button>
              )}
            </>
          )}
          {missingReceipts > 0 && !lookups.some(query => query.isFetching) && (
            <>
              <p role="status">{missingReceipts} 次提交暂未查到回执。请勿重复提交。</p>
              <Button onClick={() => void Promise.all(lookups.map(query => query.refetch()))}>
                再次核对回执
              </Button>
            </>
          )}
          <Link to="/jobs">查看任务</Link>
        </section>
      ) : preview ? (
        <PreviewScreen
          preview={preview}
          checked={checked}
          archiveHost={attachment?.archive?.sourceHost}
          setChecked={setChecked}
          onBack={() => {
            setPreview(null);
            setAttachment(null);
          }}
          onAttachTorrent={attachTorrent}
          onCommit={runCommit}
          busy={action.busy}
          completed={completed}
          unknown={unknown}
          onViewResult={() => viewResult(accepted)}
          targetChoices={targetChoices}
          setTargetChoices={setTargetChoices}
        />
      ) : (
        <ComposeScreen text={text} setText={setText} picked={picked} toggle={toggle} onPreview={runPreview} busy={action.busy} />
      )}
      {result?.attachedTasks?.length || recovered?.attachedTasks?.length ? (
        <ul aria-label="本次获取任务">
          {(result?.attachedTasks || recovered?.attachedTasks || []).map((task, index) => (
            <li key={task.taskId}>
              <Link to={jobDetailUrl("media:" + task.taskId)}>查看获取任务 {index + 1}</Link>
            </li>
          ))}
        </ul>
      ) : null}
      <ActionNotice feedback={action.feedback} />
    </div>
  );
}
