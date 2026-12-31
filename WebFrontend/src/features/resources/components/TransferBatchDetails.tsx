import { TransferFilePicker } from "../../subscriptions/components/TransferFilePicker";
import { Button } from "@/components/ui/button";
import { CardSection } from "@/components/ui/card";
import { EpisodeFactsDisclosure } from "../../jobs/components/TransferFacts";
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, post } from "../../../api";
import { ErrorState, Loading, PageHeader } from "../../../shared/ui";
import { formatTransferBatchTitle, sidecarLabel, storageStateLabel } from "../model/storageShared";

type Batch = {
  work_title?: string;
  single_season?: number;
  single_episode?: number;
  state?: string;
  canRecheck?: boolean;
  recheckBlockReason?: string | null;
  transferVersion?: string;
  failure_code?: string | null;
  failureCategory?: string | null;
  summary: {
    files: number;
    subscriptionRequests: number;
    subscriptionDelivered: number;
    deliveryReceipts?: number;
    upgradeRequests: number;
    upgradeCandidates: number;
    upgradeReview: number;
    upgradeDelivered: number;
    truncated: boolean;
  };
  items: { id: string; path: string; state: string }[];
  linked: {
    id: string;
    taskVersion?: string;
    subscriptionId?: string;
    canConfirm?: boolean;
    season: number;
    episode: number;
    state: string;
    failure_code: string | null;
    delivery_receipt_id: string | null;
  }[];
  upgradeMembers: {
    item_id: string;
    run_id: string;
    asset_path: string;
    file_path: string | null;
    outcome: "candidate" | "review" | "waiting";
    state: string;
    receipt_id: string | null;
  }[];
};

const title = (path: string) => path.split("/").filter(Boolean).at(-1) || path;
const subscriptionState = (item: Batch["linked"][number]) =>
  item.delivery_receipt_id
    ? "已交付，有 STRM 回执"
    : "本批次未见入库回执";

const failureReasons: Record<string, string> = {
  share_expired: "原分享已失效或取消。",
  invalid_access_code: "原分享的访问码无效。",
  offline_rejected: "原离线链接已被拒绝。",
};

export function TransferBatchDetails({ id, onRun, initiallyOpen = false }: { id: string; onRun?: (run: string) => void; initiallyOpen?: boolean }) {
  const [open, setOpen] = useState(initiallyOpen);
  const [accepted, setAccepted] = useState("");
  const batch = useQuery({
    queryKey: ["upgrade", "transfer-detail", id],
    enabled: open,
    queryFn: () => api<Batch>("/api/v1/transfers/" + encodeURIComponent(id)),
  });
  const info = batch.data;
  // Older batch responses can omit lists with no linked records. Missing
  // evidence must not crash this page or enable a remote recheck.
  const linked = info?.linked ?? [];
  const members = info?.upgradeMembers ?? [];
  const files = info?.items ?? [];
  const pending = linked.find(row => row.state === "waiting_user" && row.failure_code === "unknown_remote");
  const uncertain = info?.state === "unknown_remote" || ((info?.state === "failed" || info?.state === "cancelled") && info.failure_code === "unknown_remote");
  const terminal = info?.state === "failed" && !uncertain;
  const failureReason = info?.failureCategory ? failureReasons[info.failureCategory] : "";
  const recheck = useMutation({
    retry: false,
    mutationFn: async () => {
      if (!pending?.taskVersion || !info?.canRecheck || !info.transferVersion) throw new Error("请刷新转存记录");
      return post<void>(`/api/v1/tasks/${encodeURIComponent(pending.id)}/recheck-transfer-files`, {
        taskVersion: pending.taskVersion, transferId: id, transferVersion: info.transferVersion,
      });
    },
    onSuccess: () => batch.refetch(),
  });

  const content = (
    <div className="detail-stack">
      {batch.isLoading && <Loading />}
      {batch.error && <ErrorState error={batch.error} />}
      {info && (
        <>
          <div className="batch-summary-bar">
            {info.state && <span>本地获取记录：{storageStateLabel("transfers", info.state)}</span>}
            <p>{info.summary.files ? <>云端文件 <strong>{info.summary.files}</strong> 个</> : "未记录云端文件"} · 入库回执 <strong>{info.summary.deliveryReceipts ?? info.summary.subscriptionDelivered}</strong> 项</p>
          </div>
          {terminal && <p role="status">{failureReason}{linked.length
            ? "这次获取已结束。后续处理请查看关联任务。"
            : Array.isArray(info.linked) ? "这次获取已结束，没有关联任务，无需处理。" : "这次获取已结束。"}</p>}
          {info.state === "polling" && <p role="status">{pending
            ? "转存结果尚未确认。请在原 115 账号查看下载记录，不要重复转存。"
            : "转存记录仍在处理中，无需重新提交。"}</p>}
          {accepted && <p role="status">已提交原文件核验。<Link to={"/jobs/" + encodeURIComponent(accepted)}>查看入库进度</Link></p>}
          {uncertain && <CardSection aria-label="核对转存">
            <p>转存结果尚未确认，请勿重复提交。</p>
            {info.canRecheck && pending?.taskVersion && info.transferVersion
              ? <Button type="button" variant="outline" disabled={recheck.isPending || batch.isFetching} onClick={() => recheck.mutate()}>
                {recheck.isPending ? "读取中…" : "重新读取原目录"}
              </Button>
              : <p>{info.recheckBlockReason === "original_account_unproven"
                ? "原转存账号未核实，请在原 115 账号查看下载记录。"
                : "请在原 115 账号查看下载记录。"}</p>}
            {recheck.error && <p role="alert">{recheck.error.message}</p>}
            {recheck.isSuccess && <p role="status">已读取原目录清单，未重新转存。</p>}
          </CardSection>}
          {info.summary.subscriptionRequests > 0 && (
            <CardSection aria-label="订阅交付">
              <div className="panel-head">
                <h3>订阅交付</h3>
                <span className="muted">订阅任务 {info.summary.subscriptionRequests} 项</span>
              </div>
              <ul className="storage-list">
                {linked.map(item => (
                  <li className="list-row storage-row" key={item.id}>
                    <span>
                      <strong>{item.episode > 0 ? `第 ${item.season} 季第 ${item.episode} 集` : "电影"}</strong>
                      {" · "}
                      {subscriptionState(item)}
                    </span>
                    {terminal && <Link to={"/jobs/" + encodeURIComponent("media:" + item.id)}>查看关联任务</Link>}
                    <EpisodeFactsDisclosure taskId={item.id} batchId={id}/>
                    {item.canConfirm && item.subscriptionId && !accepted && <TransferFilePicker single
                      taskId={item.id} expectedTransferId={id} coordinate={{subscriptionId:item.subscriptionId,season:item.season,episode:item.episode}}
                      onConfirmed={receipt => setAccepted(receipt.jobId)} onSelectTask={() => undefined}
                      onDone={async () => { await batch.refetch(); }} />}
                  </li>
                ))}
              </ul>
            </CardSection>
          )}
          {terminal && !info.summary.subscriptionRequests && linked.length > 0 &&
            <ul className="storage-list">{linked.map(item => <li key={item.id}>
              <Link to={"/jobs/" + encodeURIComponent("media:" + item.id)}>
                {item.episode > 0 ? `第 ${item.episode} 集 · 查看关联任务` : "查看关联任务"}
              </Link>
            </li>)}</ul>}
          {info.summary.upgradeRequests > 0 && (
            <CardSection aria-label="洗版候选">
              <div className="panel-head">
                <h3>洗版候选</h3>
                <span className="muted">
                  洗版任务 {info.summary.upgradeRequests} 项 · 候选待选 {info.summary.upgradeCandidates} 项 · 待核对 {info.summary.upgradeReview} 项 · 有换版回执 {info.summary.upgradeDelivered} 项
                </span>
              </div>
              <ul className="storage-list">
                {members.map(member => (
                  <li className="list-row storage-row" key={member.item_id}>
                    <span>
                      <strong>
                        <Link
                          to={"/library/upgrades?run=" + encodeURIComponent(member.run_id) + "&item=" + encodeURIComponent(member.item_id)}
                          onClick={() => onRun?.(member.run_id)}
                        >
                          {title(member.asset_path)}
                        </Link>
                      </strong>
                      {" · "}
                      {member.receipt_id
                        ? "已换版，有 STRM 回执"
                        : member.outcome === "review"
                          ? "身份待核对，未换版"
                          : member.outcome === "candidate"
                            ? "候选待选，未换版"
                            : member.state === "observe_only"
                              ? "正在核对原请求，不会重发"
                              : "尚未取得候选"}
                      {member.file_path ? ` · ${title(member.file_path)}` : ""}
                    </span>
                  </li>
                ))}
              </ul>
            </CardSection>
          )}
          {files.length > 0 && (
            <details className="secondary-details">
              <summary>云端文件<span className="disclosure-meta">{files.length} 个</span></summary>
              <ul className="storage-list">
                {files.map(file => (
                  <li className="list-row storage-row" key={file.id}>
                    <span className="break-all">{title(file.path)}</span>
                    <span className="muted">{file.state === "candidate" ? sidecarLabel(file.path) || "待选文件" : storageStateLabel("files",file.state)}</span>
                  </li>
                ))}
              </ul>
            </details>
          )}
          <details className="secondary-details">
            <summary>批次标识</summary>
            <code className="break-all">{id}</code>
          </details>
          {info.summary.truncated && <p className="muted">详情每类最多显示 200 项；洗版状态计数为所显示的范围。</p>}
        </>
      )}
    </div>
  );

  if (initiallyOpen) return <><PageHeader title={info?.work_title
    ? formatTransferBatchTitle({ ...info, path:null }) + " · 获取批次" : "获取批次详情"} />{content}</>;

  return (
    <details className="secondary-details" open={open} onToggle={e => setOpen(e.currentTarget.open)}>
      <summary>查看批次详情</summary>
      {content}
    </details>
  );
}
