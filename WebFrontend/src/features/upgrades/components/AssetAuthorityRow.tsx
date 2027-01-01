import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import { api } from "../../../api";
import { VersionCandidateAction } from "./VersionCandidateAction";
import { createRequestId } from "../../../requestId";
import { type Asset, UPGRADE_API_BASE, assetOwnershipLabel } from "../model/upgradeModel";

type Preview = {
  previewId: string; assetId: string; version: number; scope: "restore_only"; expiresAt: string;
  evidenceSource: "delivery_receipt" | "user_verified_file";
  title: string; season: number; episode: number; path: string; remotePath: string;
};
type Receipt = { id: string; assetId: string; version: number; state: "granted" | "revoked" };
type Command = { previewId?: string; operationId: string; versionId: string;
  version: number; scope: "restore_only"; confirm: true };

export function AssetAuthorityRow({asset, disabled}: {asset: Asset; disabled: boolean}) {
  const client = useQueryClient();
  const [preview, setPreview] = useState<Preview | null>(null);
  const [revoke, setRevoke] = useState(false);
  const [command, setCommand] = useState<Command | null>(null);
  const [receipt, setReceipt] = useState<Receipt | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const base = UPGRADE_API_BASE + "upgrade-assets/" + encodeURIComponent(asset.id) + "/";
  const version = asset.bindingVersion;
  const current = preview?.assetId === asset.id && preview.version === version && preview.scope === "restore_only";
  const start = async () => {
    if (!version || pending) return;
    setPending(true); setError(""); setPreview(null); setCommand(null); setReceipt(null);
    try {
      const p = await api<Preview>(base + "binding-preview", {method:"POST",body:JSON.stringify({versionId:asset.id,version,scope:"restore_only"})}, () => false);
      if (!p.previewId || p.assetId !== asset.id || p.version !== version || p.scope !== "restore_only" || !p.expiresAt) throw new Error("核对结果不完整");
      setPreview(p);
    } catch (e) { setError(e instanceof Error ? e.message : "核对失败"); } finally { setPending(false); }
  };
  const execute = async () => {
    if (!version || pending || (!revoke && !current)) return;
    const body: Command = command ?? { operationId:createRequestId(),versionId:asset.id,version,scope:"restore_only",confirm:true,
      ...(!revoke && preview ? {previewId:preview.previewId} : {}) };
    setCommand(body); setPending(true); setError("");
    try {
      const result = await api<Receipt>(base+(revoke?"revoke":"bind"),{method:"POST",body:JSON.stringify(body)}, () => false);
      if (result.id !== body.operationId || result.assetId !== asset.id || result.version !== body.version+1 || result.state !== (revoke?"revoked":"granted")) throw new Error("回执未核实，请查询本次操作");
      setReceipt(result); setPreview(null); setRevoke(false); setCommand(null);
      await client.invalidateQueries({queryKey:["upgrade","assets"]});
    } catch (e) { setError(e instanceof Error ? e.message : "结果未核实"); } finally { setPending(false); }
  };
  const check = async () => {
    if (!command || pending) return;
    setPending(true); setError("");
    try {
      const result = await api<Receipt>(base+"binding-operations/"+encodeURIComponent(command.operationId));
      if (result.id !== command.operationId || result.assetId !== asset.id || result.version !== command.version+1 || result.state !== (revoke?"revoked":"granted")) throw new Error("回执未核实");
      setReceipt(result); setPreview(null); setRevoke(false); setCommand(null);
      await client.invalidateQueries({queryKey:["upgrade","assets"]});
    } catch (e) { setError(e instanceof Error ? e.message : "暂未找到回执"); } finally { setPending(false); }
  };
  return <div className="upgrade-row">
    <div>{asset.path}</div>
    <span>{assetOwnershipLabel(asset)}</span>
    {asset.bindingReason && <small className="muted">{asset.bindingReason}</small>}
    {asset.canBind === true && version && !preview && !revoke && <Button variant="outline" disabled={disabled || pending} onClick={start}>核验并授权</Button>}
    {asset.canRevoke === true && version && !revoke && <Button variant="outline" disabled={disabled || pending} onClick={() => {setRevoke(true);setPreview(null);setError("");setCommand(null);setReceipt(null);}}>撤销授权</Button>}
    {asset.canRegisterVersion===true && <VersionCandidateAction asset={asset} disabled={disabled||pending} />}
    {preview && current && <div>
      <p>{preview.title} {preview.episode>0 && `· 第 ${preview.season} 季第 ${preview.episode} 集`}</p>
      <p>{preview.remotePath}</p>
      <p>{preview.evidenceSource === "delivery_receipt" ? "已核对原交付回执和本地文件。" : "已核对单个云端文件和本地签名。"}仅授予此文件的恢复资格，不会自动替换或删除文件。</p>
    </div>}
    {revoke && <p>撤销此文件的恢复资格，不会改动现有文件。</p>}
    {(current || revoke) && <div className="button-row">
      <Button variant="outline" disabled={pending} onClick={() => {setPreview(null);setRevoke(false);setCommand(null);setError("");}}>取消</Button>
      <Button disabled={pending || disabled || !version || (command !== null && command.version !== version)} onClick={execute}>{revoke ? "确认撤销" : "确认授权"}</Button>
    </div>}
    {command && <Button variant="outline" disabled={pending} onClick={check}>查询本次回执</Button>}
    {pending && <p role="status">处理中…</p>}
    {error && <p role="alert">{error}</p>}
    {receipt && <p role="status">{receipt.state === "granted" ? "已登记恢复资格" : "授权已撤销"}</p>}
  </div>;
}
