import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Label } from "@/components/ui/label";
import { Input } from "@/components/ui/input";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api } from "../../../api";
import { ActionNotice, ErrorState, Loading } from "../../../shared/ui";
import { useActionFeedback } from "../../../hooks";
import type { PlayerSubscriptionSettings as PlayerSettings } from "../../../types";
import type { components } from "../../../generated/api";

const path = "/api/v1/player-subscriptions";
const queryKey = ["player-subscriptions"];
const devicesKey = ["player-devices"];
type Device = components["schemas"]["PlayerDevice"];
type DeviceSecret = components["schemas"]["PlayerDeviceSecret"];

export function PlayerSubscriptionSettings() {
  const queryClient = useQueryClient();
  const settings = useQuery({ queryKey, queryFn: ({ signal }) => api<PlayerSettings>(path, { signal }) });
  const devices = useQuery({ queryKey: devicesKey, queryFn: ({ signal }) => api<Device[]>(path + "/devices", { signal }), enabled: Boolean(settings.data && settings.data.runtimeStatus !== "unavailable") });
  const action = useActionFeedback();
  const [username, setUsername] = useState("");
  const [secret, setSecret] = useState<DeviceSecret | null>(null);
  const [confirm, setConfirm] = useState<{label: string;run: () => Promise<void>} | null>(null);

  if (settings.isPending) return <Loading />;
  if (settings.isError) return <ErrorState error={settings.error} />;
  const value = settings.data;
  if (value.runtimeStatus === "unavailable") return <CardSection><p>播放器订阅未开放。</p></CardSection>;
  if (value.runtimeStatus !== "enabled" && value.runtimeStatus !== "disabled") {
    return <CardSection><p>未能确认播放器订阅状态，请检查前后端版本。</p></CardSection>;
  }
  const save = (enabled: boolean, allowRemove: boolean, autoFollow: boolean) => action.run(async () => {
    const result = await api<PlayerSettings>(path, { method: "PUT", body: JSON.stringify({ enabled, allowRemove, autoFollow }) });
    if (result.enabled !== enabled || result.allowRemove !== allowRemove || result.autoFollow !== autoFollow) throw new Error("未能确认设置已保存");
    queryClient.setQueryData(queryKey,result);
    await queryClient.invalidateQueries({queryKey:devicesKey});
  },"播放器设置已保存");
  const refreshDevices = async () => { await queryClient.invalidateQueries({queryKey:devicesKey}); };
  const insecure = !value.secureTransport;
  const disabled = insecure || action.busy;
  return (
    <CardSection>
      <div className="settings-form detail-stack">
        <div className="row-actions"><strong>播放器订阅</strong><span>{value.enabled?"已启用":"已停用"}</span></div>
        {insecure && <p>请通过受信任的 HTTPS 入口管理播放器账号。</p>}
        {(value.storedEnabled || value.storedAllowRemove) && <p>旧版开关未生效，需要重新启用并创建独立账号。</p>}
        <div className="row-actions">
          <Button type="button" variant={value.enabled?"outline":"default"} disabled={disabled}
            onClick={() => value.enabled ? setConfirm({label:"停用订阅并断开播放器？",run:async()=>{await save(false,false,false);}}) : void save(true,false,false)}
          >{value.enabled?"停用订阅":"启用订阅"}</Button>
          {(value.storedEnabled || value.storedAllowRemove) && !value.enabled && <Button variant="outline" type="button" disabled={disabled} onClick={()=>void save(false,false,false)}>关闭旧版开关</Button>}
        </div>
        <Label className="row-actions"><NativeCheckbox checked={value.allowRemove} disabled={disabled||!value.enabled} onChange={e=>void save(true,e.target.checked,value.autoFollow)} /> 允许取消自己添加的订阅</Label>
        <Label className="row-actions"><NativeCheckbox checked={value.autoFollow} disabled={disabled||!value.enabled} onChange={e=>e.target.checked?setConfirm({label:"允许播放器新增已核实作品的自动追更？",run:async()=>{await save(true,value.allowRemove,true);}}):void save(true,value.allowRemove,false)} /> 新订阅自动追更（仅已核实的作品）</Label>
        {!value.autoFollow && <p>播放器新增订阅默认暂停，可在订阅页启用。</p>}
        {value.lastReceipt && <p>最近操作：{({create:"新增",restore:"恢复",cancel:"取消"} as Record<string,string>)[value.lastReceipt.action] ?? "变更"}订阅 · {value.lastReceipt.projected?"已记录":"记录待同步"}</p>}
        <h3>播放器账号</h3>
        <div className="row-actions">
          <Label htmlFor="player-username">账号名</Label>
          <Input className="max-w-xs" id="player-username" value={username} autoComplete="off" placeholder="例如 living-room" onChange={e=>setUsername(e.target.value)} />
          <Button disabled={disabled||! /^[A-Za-z0-9_.-]{3,64}$/.test(username)} onClick={()=>void action.run(async()=>{
            const v=await api<DeviceSecret>(path+"/devices",{method:"POST",body:JSON.stringify({username})});
            setSecret(v);setUsername("");await refreshDevices();
          },"播放器账号已创建")}>创建账号</Button>
        </div>
        {secret && <div><p>请保存此密码，仅显示一次。</p><p>{secret.username}</p><p className="break-all">{secret.password}</p><Button variant="outline" onClick={()=>setSecret(null)}>关闭密码</Button></div>}
        {devices.isError && <ErrorState error={devices.error} />}
        {devices.data?.map(d=><div key={d.id} className="row-actions">
          <span>{d.username} · {d.enabled?`${d.sessions} 个登录`:"已停用"}</span>
          <Button variant="outline" disabled={disabled||!d.enabled} onClick={()=>setConfirm({label:`重置 ${d.username} 的密码并断开登录？`,run:async()=>{await action.run(async()=>{setSecret(await api<DeviceSecret>(path+"/devices/"+d.id+"/rotate",{method:"POST"}));await refreshDevices();},"密码已重置");}})}>重置密码</Button>
          <Button variant="outline" disabled={disabled||!d.enabled} onClick={()=>setConfirm({label:`停用 ${d.username}？`,run:async()=>{await action.run(async()=>{await api(path+"/devices/"+d.id,{method:"DELETE"});await refreshDevices();},"账号已停用");}})}>停用</Button>
        </div>)}
        <Button variant="outline" disabled={disabled||!devices.data?.some(d=>d.enabled)} onClick={()=>setConfirm({label:"断开全部播放器登录？未移交管理的自动追更将暂停。",run:async()=>{await action.run(async()=>{await api(path+"/sessions",{method:"DELETE"});await refreshDevices();},"播放器登录已断开");}})}>断开全部登录</Button>
        {confirm && <div role="alertdialog" aria-label={confirm.label}><p>{confirm.label}</p><div className="row-actions"><Button disabled={disabled} onClick={()=>{const run=confirm.run;setConfirm(null);void run();}}>确认</Button><Button variant="outline" onClick={()=>setConfirm(null)}>取消</Button></div></div>}
        <ActionNotice feedback={action.feedback} />
      </div>
    </CardSection>
  );
}
