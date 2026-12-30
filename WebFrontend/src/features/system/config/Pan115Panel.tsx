import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { NativeSelect } from "@/components/ui/native-select";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Plus, QrCode } from "lucide-react";
import { useState } from "react";
import { dateTimeLabel, stateLabel } from "../../../uiLabels";
import { api, post } from "../../../api";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, MoreMenu, Status, useConfirm } from "../../../shared/ui";
import { markFormSaved, useActionFeedback, useVisiblePollInterval } from "../../../hooks";
import { useConnectionStatus } from "../../../shared/queries/useConnectionStatus";
import type { Drive, DriveTestResult, DriveTransferTestResult, Pan115RiskItem } from "../../../types";
import { Pan115QrBox, qrApps, usePan115QrLogin } from "./usePan115QrLogin";

const recentTransferSessionKey = "automedia.115-test-receipt.v1";
type TransferReceipt = { kind: "share" | "offline"; acceptedAt: number };

function recentTransferReceipt(): TransferReceipt | null {
  try {
    const value: Partial<TransferReceipt> = JSON.parse(sessionStorage.getItem(recentTransferSessionKey) ?? "null") ?? {};
    const { kind, acceptedAt } = value;
    if ((kind === "share" || kind === "offline") && typeof acceptedAt === "number"
      && Number.isSafeInteger(acceptedAt) && acceptedAt > 0 && acceptedAt <= Date.now() + 60_000) return { kind, acceptedAt };
  } catch {
    // Browser storage may be blocked. The in-page receipt still works.
  }
  return null;
}

function TransferReceiptNotice({ receipt }: { receipt: TransferReceipt | null }) {
  if (!receipt) return null;
  const label = receipt.kind === "offline" ? "115 离线下载任务已提交" : "115 转存任务已提交";
  return <ActionNotice feedback={{ tone: "success",
    message: `上次测试：${label} · ${dateTimeLabel(new Date(receipt.acceptedAt).toISOString())} · 本标签页记录`,
  }} />;
}

export function Drives() {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [adding, setAdding] = useState(false);
  const [transferFor, setTransferFor] = useState<Drive | null>(null);
  const [transferPending, setTransferPending] = useState(false);
  const [transferUnconfirmed, setTransferUnconfirmed] = useState(false);
  const [transferReceipt, setTransferReceipt] = useState(recentTransferReceipt);
  const rememberTransfer = (kind: TransferReceipt["kind"]) => {
    // Store acceptance only, never the request fields or provider response.
    const receipt: TransferReceipt = { kind, acceptedAt: Date.now() };
    setTransferReceipt(receipt);
    try { sessionStorage.setItem(recentTransferSessionKey, JSON.stringify(receipt)); }
    catch { /* In-page feedback remains visible. */ }
  };
  const riskPoll = useVisiblePollInterval(15_000);
  const drives = useQuery({
    queryKey: ["drives"],
    queryFn: ({ signal }) => api<Drive[]>("/api/v1/drives", { signal }),
  });
  const management = useConnectionStatus();
  const deploymentManaged = management.data?.driveManagementMode === "deployment";
  const webActions = management.isSuccess && !deploymentManaged;
  const risk = useQuery({
    queryKey: ["115-risk"],
    queryFn: ({ signal }) => api<Pan115RiskItem[]>("/api/v1/drives/115/risk-status", { signal }),
    refetchInterval: riskPoll,
  });
  const refresh = async () => {
    await Promise.all([
      client.invalidateQueries({ queryKey: ["drives"] }),
      client.invalidateQueries({ queryKey: ["115-risk"] }),
      client.invalidateQueries({ queryKey: ["connection-status"] }),
      client.invalidateQueries({ queryKey: ["dashboard"] }),
    ]);
  };
  if (drives.isLoading) return <Loading />;
  return (
    <CardSection>
      <div className="panel-head">
        <h2>115 网盘</h2>
        {webActions && <Button type="button" onClick={() => setAdding(true)}><Plus size={16} />添加网盘</Button>}
      </div>
      {deploymentManaged && <p className="form-hint">在部署配置中管理 115 凭证；网页不能扫码或测试账号。</p>}
      {management.isError && <ErrorState error={management.error} />}
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {!transferFor && <TransferReceiptNotice receipt={transferReceipt} />}
      {!transferFor && transferPending && <p role="status">正在提交测试，关闭窗口不会取消请求。</p>}
      {!transferFor && !transferPending && transferUnconfirmed && <p role="status">此次测试未获确认，未自动重试。</p>}
      {drives.error ? <ErrorState error={drives.error} /> : !drives.data?.length ? <Empty>暂无网盘</Empty> : (
        <div className="system-status-list">
          {drives.data.map((drive, index, all) => {
            // Preserve short names for a single account. Multi-account controls
            // must name their target without requiring sight or exposing raw IDs.
            const target = all.length === 1 ? undefined : all.some(other => other.id !== drive.id && other.name === drive.name)
              ? `${drive.name}（第 ${index + 1} 项）` : drive.name;
            const state = risk.data?.find((item) => item.driveId === drive.id);
            const capabilityStates = Object.values(drive.capabilities || {}) as string[];
            const circuitOpen = Boolean(state?.circuitState && state.circuitState !== "closed") || capabilityStates.includes("rate_limited");
            const credentialInvalid = state?.credentialValid === false || drive.credentialValid === false || drive.capabilities?.account === "invalid";
            const credentialConfigured = Boolean(drive.cookieConfigured);
            const endpointIssue = capabilityStates.some((value) => ["invalid", "unsupported", "network_error"].includes(value));
            const capabilityUnknown = credentialConfigured && (!drive.capabilities || !capabilityStates.length || capabilityStates.some((value) => value === "unknown"));
            const status = credentialInvalid
              ? { value: "failed", label: "凭证失效" }
              : circuitOpen
                ? { value: "failed", label: "已暂停请求" }
                : !credentialConfigured
                  ? { value: "warning", label: "待配置" }
                  : endpointIssue
                    ? { value: "warning", label: "部分不可用" }
                    : capabilityUnknown
                      ? { value: "warning", label: deploymentManaged ? "未验证" : "部分能力待检查" }
                      : { value: "ok", label: "正常" };
            return (
              <article className="list-row drive-row" key={drive.id}>
                <div className="drive-identity">
                  <strong>{drive.name}</strong>
                  <details><summary aria-label={target && `连接详情：${target}`}>连接详情</summary>
                    <p>登录端 {drive.loginApp || "web"}</p>
                    {drive.capabilities && (capabilityStates.every(value => value === "unknown") ? <p>尚无网盘能力检查记录。</p> : <p>账号 {stateLabel(drive.capabilities.account)} · 文件 {stateLabel(drive.capabilities.files)} · 目录 {stateLabel(drive.capabilities.folders)} · 接收记录 {stateLabel(drive.capabilities.receiveHistory)} · 分享接收 {stateLabel(drive.capabilities.shareReceive)}</p>)}
                    {drive.capabilityCheckedAt && <p>检查于 {dateTimeLabel(drive.capabilityCheckedAt)}</p>}
                    {typeof state?.queueDepth === "number" && state.queueDepth > 0 && <p>排队 {state.queueDepth} 项</p>}
                  </details>
                </div>
                <Status value={status.value} label={status.label} />
                {webActions && <div className="drive-actions">
                  {credentialInvalid || !credentialConfigured
                    ? <DriveCredentialForm drive={drive} target={target} onDone={() => void refresh()} />
                    : <details>
                      <Button asChild variant="outline"><summary aria-label={target && `更换登录：${target}`}>更换登录</summary></Button>
                      <DriveCredentialForm drive={drive} target={target} onDone={() => void refresh()} />
                    </details>}
                  <Button variant="outline" type="button" aria-label={target && `检查能力：${target}`} disabled={action.busy || circuitOpen || !credentialConfigured || credentialInvalid} onClick={() => void action.run(async () => { const result = await post(`/api/v1/drives/${encodeURIComponent(drive.id)}/capabilities/check`); await refresh(); return result; }, "能力检查完成")}>检查能力</Button>
                  <MoreMenu label={`更多操作：${target || drive.name}`} items={[
                    { key: "test", label: "测试账号", disabled: action.busy || circuitOpen || !credentialConfigured || credentialInvalid, onSelect: () => void action.run(async () => {
                      const result = await post<DriveTestResult>(`/api/v1/drives/${encodeURIComponent(drive.id)}/test`);
                      await refresh();
                      if (result.credentialValid === false) throw new Error("115 Cookie 已失效");
                      if (result.ok !== true) throw new Error("115 接口不可用");
                      return result;
                    }, "连接正常") },
                    {
                      key: "transfer",
                      label: "转存/离线测试",
                      disabled: action.busy || transferPending || circuitOpen || credentialInvalid || !credentialConfigured,
                      onSelect: () => { setTransferUnconfirmed(false); setTransferFor(drive); },
                    },
                    {
                      key: "delete",
                      label: "删除",
                      danger: true,
                      disabled: action.busy,
                      onSelect: () => confirmation.ask({
                        title: "删除网盘账号",
                        message: `删除「${drive.name}」后，引用该账号的 STRM 可能无法播放。`,
                        confirmLabel: "确认删除",
                        onConfirm: () => void action.run(async () => {
                          const result = await api(`/api/v1/drives/${encodeURIComponent(drive.id)}`, { method: "DELETE" });
                          await refresh();
                          return result;
                        }, "网盘账号已删除"),
                      }),
                    },
                  ]} />
                </div>}
              </article>
            );
          })}
        </div>
      )}
      {adding && (
        <Dialog title="添加 115 网盘" initialFocus="input" onClose={() => setAdding(false)}>
          <DriveForm onDone={() => { setAdding(false); void refresh(); }} />
        </Dialog>
      )}
      {transferFor && (
        <Dialog title={`${transferFor.name} · 转存/离线测试`} initialFocus="input"
          pendingExitMessage={transferPending ? "关闭窗口不会取消已提交的测试；本次填写内容将丢失。" : undefined}
          onClose={() => setTransferFor(null)}>
          <TransferReceiptNotice receipt={transferReceipt} />
          <TransferTestForm drive={transferFor} onAccepted={rememberTransfer} onPending={setTransferPending}
            onUnconfirmed={() => setTransferUnconfirmed(true)} />
        </Dialog>
      )}
    </CardSection>
  );
}

function DriveForm({ onDone }: { onDone: () => void }) {
  const [name, setName] = useState("家庭 115");
  const [loginApp, setLoginApp] = useState("web");
  const qr = usePan115QrLogin({
    driveId: null,
    name,
    loginApp,
    successFallback: "账号已添加",
    onDone,
  });

  return (
    <>
      <div className="stack-form">
        <Label>云盘名称<Input disabled={qr.scanning} value={name} onChange={(event) => setName(event.target.value)} /></Label>
        <Label>登录端
          <NativeSelect value={loginApp} disabled={qr.scanning} onChange={(event) => setLoginApp(event.target.value)}>
            {qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </NativeSelect>
        </Label>
        <p className="form-hint">扫码时保持页面打开；同端登录可能使旧会话失效。</p>
        <Button variant="outline" type="button" disabled={qr.action.busy || qr.scanning} onClick={qr.start}><QrCode size={16} />扫码登录</Button>
        <Pan115QrBox
          qrUrl={qr.qrUrl}
          alt="115 登录二维码"
          status={qr.status}
          onError={qr.handleImageError}
        />
      </div>
      <ActionNotice feedback={qr.action.feedback} />
    </>
  );
}

function DriveCredentialForm({ drive, target, onDone }: { drive: Drive; target?: string; onDone: () => void }) {
  const [loginApp, setLoginApp] = useState(drive.loginApp || "web");
  const qr = usePan115QrLogin({
    driveId: drive.id,
    name: drive.name,
    loginApp,
    successFallback: "Cookie 已更新，请重新检查能力",
    onDone,
  });

  return (
    <div className={qr.scanning ? "drive-credential scanning" : "drive-credential"}>
      <NativeSelect aria-label={`${target || drive.name} 登录端`} value={loginApp} disabled={qr.scanning} onChange={(event) => setLoginApp(event.target.value)}>
        {qrApps.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
      </NativeSelect>
      <Button variant="outline" type="button" aria-label={target && `重新扫码：${target}`} disabled={qr.action.busy || qr.scanning} onClick={qr.start}>重新扫码</Button>
      <Pan115QrBox
        qrUrl={qr.qrUrl}
        alt={`${drive.name} 登录二维码`}
        status={qr.status}
        onError={qr.handleImageError}
      />
      {qr.action.feedback && <span className="muted">{qr.action.feedback.message}</span>}
    </div>
  );
}

function TransferTestForm({ drive, onAccepted, onPending, onUnconfirmed }: {
  drive: Drive;
  onAccepted: (kind: TransferReceipt["kind"]) => void;
  onPending: (pending: boolean) => void;
  onUnconfirmed: () => void;
}) {
  const action = useActionFeedback();
  const [shareUrl, setShareUrl] = useState("");
  const [targetCid, setTargetCid] = useState("");
  const [accepted, setAccepted] = useState("");
  const payload = { shareUrl: shareUrl.trim(), targetCid: targetCid.trim(), confirm: true };
  const submission = JSON.stringify(payload);
  const ready = Boolean(payload.shareUrl && payload.targetCid && submission !== accepted);
  return (
    <form
      className="stack-form"
      onSubmit={(event) => {
        event.preventDefault();
        if (!ready) return;
        const form = event.currentTarget;
        void action.run(async () => {
          onPending(true);
          try {
            const result = await post<DriveTransferTestResult>(`/api/v1/drives/${encodeURIComponent(drive.id)}/transfer-test`, payload);
            if (!result.ok || !["completed", "processing"].includes(result.transferState || "")) {
              throw new Error(result.providerMessage || "115 未确认转存成功");
            }
            const current = new FormData(form);
            // Accepted once. Input edited while the request was in flight may be
            // the next test's draft, not the accepted request's fields.
            if (current.get("shareUrl") === shareUrl && current.get("targetCid") === targetCid) markFormSaved(form);
            setAccepted(submission);
            onAccepted(result.transferType === "ed2k" || result.transferType === "magnet" ? "offline" : "share");
          } catch (error) {
            onUnconfirmed();
            throw error;
          } finally {
            onPending(false);
          }
        });
      }}
    >
      <Label>分享 / ed2k / magnet 链接<Input name="shareUrl" value={shareUrl} onChange={(event) => setShareUrl(event.target.value)} placeholder="https://115.com/s/… 、ed2k://… 或 magnet:?…" /></Label>
      <Label>目标目录 ID<Input name="targetCid" inputMode="numeric" value={targetCid} onChange={(event) => setTargetCid(event.target.value)} placeholder="115 中已存在的目录 ID" /></Label>
      <p className="form-hint">提交真实测试任务，失败不自动重试。</p>
      <Button type="submit" disabled={action.busy || !ready}>提交测试</Button>
      {action.busy && <p role="status">正在提交测试，请稍候。</p>}
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}
