import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, ApiError, post } from "../../../api";
import { ActionNotice, Empty, ErrorState, Loading, Status } from "../../../shared/ui";
import { createRequestId } from "../../../requestId";
import { markFormSaved, useActionFeedback } from "../../../hooks";
import type {
  PackRow,
  PackScanDetail as PackScanResult,
  PackScanResumable as Resumable,
} from "../../../types";
import { episodeCode, fileSizeLabel, packRowStatusLabel } from "../../../uiLabels";

import { packOperation, setPackOperation } from "../model/packReceipts";

export type { Resumable };

type PackReceipt = { transferId: string; episodeCount: number; state?: string; error?: string | null };

type Choice = { fileId: string; checked: boolean };

/**
 * 一集有多个候选文件时，路径里共有的那一段区分不了任何东西。去掉全部候选共有的
 * 目录前缀，剩下的正好是它们的差别——通常就是文件名，同名不同目录时会带上目录。
 */
export function optionLabels(options: PackRow["options"]): string[] {
  const parts = options.map((option) => (option.path || option.name || "").split("/"));
  const first = parts[0] || [];
  let shared = 0;
  while (shared < first.length - 1 && parts.every((value) => value[shared] === first[shared])) {
    shared += 1;
  }
  return parts.map((value) => value.slice(shared).join("/"));
}

// 要核对的是文件名——省略号从尾巴上砍，砍掉的正好是版本号那一段，留下的是各行
// 都一样的目录前缀。改成主显文件名，完整路径挂在 title 上备查。
function fileLabel(row: PackRow): string {
  return row.fileName || row.path?.split("/").pop() || "—";
}

// 服务端没挑出默认文件时退到第一个候选，否则这一行勾上了也提交不了。
function defaultFileId(row: PackRow): string {
  return row.fileId || row.options[0]?.fileId || "";
}

/**
 * 扫描只读取 115 分享目录，人工确认后才转存。
 * 将作业号写入 `?scan=`，让刷新或返回时能继续核对已有扫描。
 */
export function PackFillDialog({
  subscriptionId,
  scanId,
  onClose,
  onDone,
  onRestart,
}: {
  subscriptionId: string;
  scanId?: string;
  onClose: (transferId?: string, state?: string) => void;
  onDone: () => Promise<void>;
  onRestart?: { label: string; run: () => void };
}) {
  const [params, setParams] = useSearchParams();
  const client = useQueryClient();
  const jobId = scanId || params.get("scan") || "";
  const [url, setUrl] = useState("");
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const action = useActionFeedback();
  const ownOp=useRef("");
  const [unknown,setUnknown]=useState("");
  const [posted,setPosted]=useState("");
  const scope = { subscriptionId, jobId };
  const operationId = packOperation(params, scope);
  const verify=!!operationId && (operationId!==ownOp.current || operationId===unknown);
  const receipt=useQuery({
    queryKey:["pack-receipt",subscriptionId,operationId],enabled:verify,retry:false,
    queryFn:({signal})=>api<PackReceipt>(
      `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/pack/operations/${encodeURIComponent(operationId)}`, {signal}),
  });

  const setScan = (next: string | null) => setParams((current) => {
    const value = new URLSearchParams(current);
    if (next) value.set("scan", next);
    else value.delete("scan");
    value.delete("packOp");
    return value;
  }, { replace: true });

  const scan = useQuery({
    queryKey: ["pack-scan", subscriptionId, jobId],
    queryFn: () => api<PackScanResult>(
      `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/pack/scan/${encodeURIComponent(jobId || "")}`,
    ),
    enabled: Boolean(jobId) && !verify,
    // 一次 115 目录读取要一秒，一个分享扫完通常在分钟级；两秒一问既跟得上进度，
    // 也不会把速率预算浪费在轮询上。
    refetchInterval: (query) => {
      if (query.state.status === "error" || document.hidden) return false;
      const state = query.state.data?.state;
      return state && ["succeeded", "failed", "cancelled"].includes(state) ? false : 2000;
    },
  });

  useEffect(() => setChoices({}), [jobId, subscriptionId]);
  const preview = scan.data?.preview;
  const rows = useMemo(() => preview?.rows || [], [preview?.rows]);
  const backLabel = onRestart?.label || "换个链接";
  const restart = () => {
    if (onRestart) return onRestart.run();
    setScan(null);
    setChoices({});
  };

  const resumable = useQuery({
    queryKey: ["pack-resume", subscriptionId],
    queryFn: () => api<{ scan: Resumable | null }>(
      `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/pack/scan`,
    ),
    enabled: !jobId && !verify,
  });
  const previous = resumable.data?.scan;

  useEffect(() => {
    setChoices(current => Object.fromEntries(rows.map(row => {
      const choice = current[row.taskId];
      const valid = choice && row.options.some(option => option.fileId === choice.fileId);
      return [row.taskId, valid ? choice : { fileId: defaultFileId(row), checked: row.selected }];
    })));
  }, [rows]);

  const selected = rows.filter((row) => choices[row.taskId]?.checked && choices[row.taskId]?.fileId);
  const pickableRows = rows.filter((row) => row.options.length > 0);
  const setAll = (checked: boolean) => setChoices((current) => Object.fromEntries(rows.map((row) => [
    row.taskId,
    {
      fileId: current[row.taskId]?.fileId || defaultFileId(row),
      checked: checked && row.options.length > 0,
    },
  ])));

  if (verify) return <section className="pack-panel">
    {receipt.isFetching ? <Loading>正在核对原授权…</Loading> : receipt.data?.transferId ? <>
      <p role="status">{receipt.data.state === "failed"
        ? receipt.data.error || "转存未完成，请查看获取批次。"
        : receipt.data.state === "succeeded"
          ? `${receipt.data.episodeCount} 集已入库。`
          : `${receipt.data.episodeCount} 集已排队转存，尚未确认入库。`}</p>
      <div className="button-row">
        <Link to={"/resources/transfers/"+encodeURIComponent(receipt.data.transferId)}>查看获取批次</Link>
        <Button type="button" variant="outline" onClick={() => onClose(receipt.data.transferId, receipt.data.state)}>{onRestart ? "完成这条" : "完成"}</Button>
      </div>
    </> : receipt.error instanceof ApiError && receipt.error.status === 422 ? <>
      <p role="alert">{receipt.error.message}</p>
      <Button type="button" onClick={restart}>{backLabel}</Button>
    </> : <>
      <p role="status">暂未查到原授权，不代表提交失败。请勿再次转存。</p>
      <Button type="button" onClick={()=>void receipt.refetch()}>核对原授权</Button>
    </>}
  </section>;

  if (!jobId) {
    return (
      <section className="pack-panel">
        {previous && (
          <>
            <p className="form-hint">
              {previous.state === "succeeded"
                ? `上次扫描还有 ${previous.remainingCount} 集没挑，不用再读一遍目录。`
                : "上次的扫描还在读目录，读完就能挑。"}
            </p>
            <div className="button-row">
              <Button variant="outline" type="button" onClick={() => setScan(previous.jobId)}>接着挑</Button>
            </div>
          </>
        )}
        <Label className="field-group">
          <span>分享链接</span>
          <Input
            id="pack-url"
            value={url}
            disabled={action.busy}
            placeholder="https://115.com/s/xxxxx?password=1234"
            onChange={(event) => setUrl(event.target.value)}
          />
        </Label>
        {/* 访问码本来就能从链接里解出来（password / pwd / code / receive_code / p
            五个参数和 #password= 片段都认），但没人说过，于是看着像得先手工拆开。 */}
        <p className="form-hint">
          粘贴完整链接及访问码。预览仅匹配待补集，确认前不转存、不写入资源库。
        </p>
        <div className="pack-foot">
          <Button type="button"
            disabled={action.busy || !url.trim()}
            onClick={event => {
              const button = event.currentTarget;
              void action.run(async () => {
                const result = await post<{ jobId: string }>(
                  `/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/pack/scan`,
                  { url: url.trim() },
                );
                if (button.isConnected) {
                  markFormSaved(button);
                  setScan(result.jobId);
                }
                return result;
              });
            }}
          >
            开始扫描
          </Button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    );
  }

  if (scan.isLoading) return <Loading>正在读取这次扫描的进度</Loading>;
  // 地址中的扫描号可能已过期，提供重新扫描的入口。
  if (scan.error) {
    return (
      <section className="pack-panel">
        <ErrorState error={scan.error} />
        <div className="pack-foot">
          <Button type="button" variant="outline" onClick={restart}>{backLabel}</Button>
        </div>
      </section>
    );
  }
  const state = scan.data?.state;
  if (state === "failed" || state === "cancelled") {
    return (
      <section className="pack-panel">
        <Empty hint={state === "cancelled" ? "换个链接可以重新扫一次。" : scan.data?.error?.message || "扫描没有完成"}>
          {state === "cancelled" ? "扫描已取消" : "这个分享没有读出来"}
        </Empty>
        <div className="pack-foot">
          <Button type="button" variant="outline" onClick={restart}>{backLabel}</Button>
        </div>
      </section>
    );
  }
  if (!preview) {
    return (
      <section className="pack-panel">
        <Loading>{scan.data?.detail || "正在读取分享目录"}</Loading>
        <p className="form-hint">
          扫描在后台跑，关掉这个窗口不会打断它；下次打开「手动补集」还是这一次的进度。
        </p>
        <div className="pack-foot">
          <Button type="button" variant="outline"
            disabled={action.busy}
            onClick={() => void action.run(async () => {
              const result = await post(`/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`);
              await scan.refetch();
              return result;
            })}
          >
            取消扫描
          </Button>
        </div>
        <ActionNotice feedback={action.feedback} />
      </section>
    );
  }

  return (
    <section className="pack-panel">
      <p className="muted">
        {preview.wantedCount} 个缺集，对上了 {preview.matchedCount} 集
        {preview.seasonUnknownCount ? `，另有 ${preview.seasonUnknownCount} 集季号不明` : ""}
      </p>
      {preview.truncatedNote && <p className="pack-warn">{preview.truncatedNote}</p>}
      <div className="button-row">
        <Button variant="outline"
          type="button"
          disabled={action.busy || selected.length === pickableRows.length}
          onClick={() => setAll(true)}
        >
          全选可选的 {pickableRows.length} 集
        </Button>
        <Button variant="outline" type="button" disabled={action.busy || !selected.length} onClick={() => setAll(false)}>
          取消选择
        </Button>
      </div>
      <div className="pack-rows">
        {rows.map((row) => {
          const choice = choices[row.taskId];
          const pickable = row.options.length > 0;
          const labels = row.options.length > 1 ? optionLabels(row.options) : [];
          return (
            <div className={`pack-row${choice?.checked ? " is-picked" : ""}`} key={row.taskId}>
              <Label className="pack-pick">
                <NativeCheckbox
                  checked={Boolean(choice?.checked)}
                  disabled={action.busy || !pickable}
                  aria-label={`选中 ${episodeCode(row.season, row.episode)}`}
                  onChange={(event) => setChoices((current) => ({
                    ...current,
                    [row.taskId]: {
                      fileId: current[row.taskId]?.fileId || defaultFileId(row),
                      checked: event.target.checked,
                    },
                  }))}
                />
                <strong>{episodeCode(row.season, row.episode)}</strong>
              </Label>
              <div className="pack-file">
                {row.title && <span className="muted">{row.title}</span>}
                {row.options.length > 1 ? (
                  <NativeSelect
                    disabled={action.busy}
                    value={choice?.fileId || defaultFileId(row)}
                    aria-label={`${episodeCode(row.season, row.episode)} 的版本`}
                    onChange={(event) => setChoices((current) => ({
                      ...current,
                      [row.taskId]: {
                        fileId: event.target.value,
                        checked: current[row.taskId]?.checked ?? row.selected,
                      },
                    }))}
                  >
                    {/* 大小放最前面：下拉在手机上装不下整行，被省略号吃掉的应该是最
                        不重要的那一头，而挑版本时先看的就是这个数。 */}
                    {row.options.map((option, index) => (
                      <option key={option.fileId} value={option.fileId} title={option.path}>
                        {fileSizeLabel(option.size)} · {labels[index]}
                      </option>
                    ))}
                  </NativeSelect>
                ) : (
                  <span className="pack-path" title={row.path || undefined}>{fileLabel(row)}</span>
                )}
                {row.note && <span className="muted">{row.note}</span>}
              </div>
              <div className="pack-meta">
                {/* 十行里九行都写「已对上」，那个徽章就不再是信息了。只标出例外。 */}
                {row.status !== "matched"
                  && <Status value={row.status} label={packRowStatusLabel(row.status)} />}
                <span className="muted">{fileSizeLabel(row.size)}</span>
              </div>
            </div>
          );
        })}
      </div>
      <div className="pack-foot">
        <Button type="button" variant="outline" disabled={action.busy} onClick={restart}>{backLabel}</Button>
        <Button type="button"
          disabled={action.busy || !selected.length || !!posted}
          onClick={event => {
            const button = event.currentTarget;
            void action.run(async () => {
              const id=createRequestId();
              ownOp.current=id;
              setParams(previous=>{
                const next=new URLSearchParams(previous);
                setPackOperation(next, scope, id);
                return next;
              },{replace:true});
              let result: PackReceipt;
              try {
                result=await post(`/api/v1/subscriptions/${encodeURIComponent(subscriptionId)}/pack/commit`,{
                  url:preview.url, scanId:jobId, operationId:id,
                  selections:selected.map(row=>({
                    taskId:row.taskId,fileId:choices[row.taskId].fileId,
                    fileName:row.options.find(option=>option.fileId===choices[row.taskId].fileId)?.name || row.fileName,
                  })),
                });
              } catch(error) {
                if (!(error instanceof ApiError) || ![400,403,404,422].includes(error.status)){
                  if (button.isConnected) markFormSaved(button);
                  setUnknown(id);
                } else if (button.isConnected) {
                  setParams(previous=>{
                    const next=new URLSearchParams(previous);setPackOperation(next, scope, null);return next;
                  },{replace:true});
                }
                throw error;
              }
              if (result.state === "failed" || result.state === "succeeded") {
                if (button.isConnected) markFormSaved(button);
                client.setQueryData(["pack-receipt",subscriptionId,id],result);
                setUnknown(id);
                await onDone();
                return result;
              }
              setPosted(id);
              if (button.isConnected) markFormSaved(button);
              void client.invalidateQueries({ queryKey: ["pack-scan", subscriptionId], refetchType: "none" });
              await onDone();
              if (button.isConnected) {
                if (!scanId) onClose(result.transferId);
                else {
                  setParams(previous => {
                    const next = new URLSearchParams(previous);
                    setPackOperation(next, scope, null);
                    return next;
                  }, { replace: true });
                  try {
                    const updated = await scan.refetch();
                    if (button.isConnected && updated.isSuccess && !updated.data?.preview?.rows.some(row => row.options.length)) onClose(result.transferId);
                  } finally {
                    if (button.isConnected) setPosted("");
                  }
                }
              }
              return result;
            }, scanId ? "已收到转存回执" : undefined);
          }}
        >
          转存选中的 {selected.length} 集
        </Button>
      </div>
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}
