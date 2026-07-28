import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, LogOut, QrCode, RefreshCw } from "lucide-react";
import { type FormEvent, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, patch, post, safeExternalUrl } from "../api";
import { Empty, ErrorState, Loading, PageHeader, Status } from "../components/UI";

const tabs = [
  ["115", "115 网盘"],
  ["emby", "Emby 与分类映射"],
  ["pansou", "PanSou"],
  ["telegram", "Telegram 资源账号与频道"],
  ["bot", "Telegram Bot 入库通知"],
] as const;

export function IntegrationsPage() {
  const [params, setParams] = useSearchParams();
  const active = params.get("tab") || "115";
  return (
    <>
      <PageHeader eyebrow="INTEGRATIONS" title="集成管理" description="集中管理外部服务；资源账号与 Bot 通知使用独立凭证域。" />
      <div className="tabs">{tabs.map(([id, label]) => <button key={id} className={active === id ? "active" : ""} onClick={() => setParams({ tab: id })}>{label}</button>)}</div>
      {active === "115" && <Drives />}
      {active === "emby" && <Emby />}
      {active === "pansou" && <Pansou />}
      {active === "telegram" && <TelegramSource />}
      {active === "bot" && <TelegramBot />}
    </>
  );
}

function Drives() {
  const client = useQueryClient();
  const drives = useQuery({ queryKey: ["drives"], queryFn: () => api<any[]>("/api/v1/drives") });
  const risk = useQuery({ queryKey: ["115-risk"], queryFn: () => api<any[]>("/api/v1/drives/115/risk-status"), refetchInterval: 15_000 });
  if (drives.isLoading) return <Loading />;
  return <div className="two-column"><section className="panel"><div className="panel-head"><h2>115 网盘账号</h2><span className="muted">播放优先</span></div>{drives.error ? <ErrorState error={drives.error} /> : !drives.data?.length ? <Empty>尚未配置网盘，请使用扫码登录添加</Empty> : <div className="list">{drives.data.map((drive) => { const state = risk.data?.find((item) => item.driveId === drive.id); return <article className="list-row" key={drive.id}><div><strong>{drive.name}</strong><p>Cookie {drive.cookieConfigured ? "已配置" : "未配置"} · 队列 {state?.queueLength || 0}</p></div><Status value={state?.circuitOpen ? "failed" : drive.cookieConfigured ? "ok" : "warning"} label={state?.circuitOpen ? "熔断中" : drive.cookieConfigured ? "正常" : "待配置"} /><button onClick={() => void post(`/api/v1/drives/${drive.id}/test`)}>测试</button><button className="danger" onClick={() => confirm(`确认删除「${drive.name}」？`) && void api(`/api/v1/drives/${drive.id}`, { method: "DELETE" }).then(() => client.invalidateQueries({ queryKey: ["drives"] }))}>删除</button></article>; })}</div>}</section><DriveForm onDone={() => void client.invalidateQueries({ queryKey: ["drives"] })} /></div>;
}

function Emby() {
  const client = useQueryClient();
  const servers = useQuery({ queryKey: ["servers"], queryFn: () => api<any[]>("/api/v1/servers") });
  return <div className="two-column"><section className="panel"><div className="panel-head"><h2>Emby 服务器</h2><button className="primary" onClick={() => void post("/api/v1/library/sync")}><RefreshCw size={16} />同步快照</button></div>{servers.isLoading ? <Loading /> : servers.error ? <ErrorState error={servers.error} /> : !servers.data?.length ? <Empty>尚未配置 Emby</Empty> : <div className="list">{servers.data.map((server) => <article className="list-row" key={server.id}><div><strong>{server.name}</strong><p>{server.url}</p></div><Status value={server.apiKeyConfigured ? "ok" : "warning"} label={server.apiKeyConfigured ? "凭证已配置" : "缺少 API Key"} /><button className="danger" onClick={() => confirm(`确认删除「${server.name}」？`) && void api(`/api/v1/servers/${server.id}`, { method: "DELETE" }).then(() => client.invalidateQueries({ queryKey: ["servers"] }))}>删除</button></article>)}</div>}<h3>分类映射</h3><p className="muted">电影、剧集、动漫与综艺的媒体库映射在服务器配置详情中维护。</p></section><ServerForm onDone={() => void client.invalidateQueries({ queryKey: ["servers"] })} /></div>;
}

function Pansou() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const [address, setAddress] = useState("");
  const [token, setToken] = useState("");
  useEffect(() => setAddress(settings.data?.pansouAPIAddress || ""), [settings.data]);
  const test = async () => {
    if (!settings.data?.pansouAPIAddress) return;
    await post("/api/v1/settings/test/pansou", { pansouAPIAddress: settings.data.pansouAPIAddress });
  };
  return <section className="panel narrow"><div className="panel-head"><h2>PanSou</h2><button onClick={() => void test()}><Check size={16} />连接测试</button></div>{settings.isLoading ? <Loading /> : <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void patch("/api/v1/settings", { pansouAPIAddress: address, pansouToken: token }).then(() => { setToken(""); void settings.refetch(); }); }}><label>服务地址<input value={address} onChange={(event) => setAddress(event.target.value)} /></label><label>Bearer Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.pansouTokenConfigured ? "留空保留原值" : "未启用认证可留空"} /></label><button className="primary">保存 PanSou 配置</button><p className="muted">所有查询串行执行并优先复用本地缓存，不增加额外并发。</p></form>}</section>;
}

function TelegramSource() {
  const client = useQueryClient();
  const account = useQuery({ queryKey: ["telegram-account"], queryFn: () => api<any>("/api/v1/telegram/account"), refetchInterval: 3000 });
  const authorized = ["authorized", "completed"].includes(account.data?.status);
  const statusLabels: Record<string, string> = {
    logged_out: "未登录",
    connecting: "正在连接",
    pending: "等待扫码",
    waiting_scan: "等待扫码",
    waiting_confirm: "等待确认",
    needs_2fa: "需要两步验证",
    password_required: "需要两步验证",
    completed: "已登录",
    authorized: "已登录",
    expired: "二维码已过期",
    failed: "登录失败",
  };
  const channels = useQuery({ queryKey: ["telegram-channels"], queryFn: () => api<any[]>("/api/v1/telegram/channels"), enabled: authorized });
  const [raw, setRaw] = useState("");
  const [qrNonce, setQrNonce] = useState(0);
  const [starting, setStarting] = useState(false);
  const [authError, setAuthError] = useState<unknown>(null);
  const startQr = async () => {
    setStarting(true);
    setAuthError(null);
    try {
      await post("/api/v1/telegram/auth/qr");
      setQrNonce(Date.now());
    } catch (error) {
      setAuthError(error);
    } finally {
      await account.refetch();
      setStarting(false);
    }
  };
  const add = async (event: FormEvent) => { event.preventDefault(); await post("/api/v1/telegram/channels", { raw, trustScore: 50 }); setRaw(""); void channels.refetch(); };
  return <div className="two-column"><section className="panel"><div className="panel-head"><h2>Telegram 资源账号</h2><Status value={authorized ? "ok" : account.data?.status === "failed" ? "failed" : "warning"} label={statusLabels[account.data?.status] || account.data?.status || "未登录"} /></div>{account.isLoading ? <Loading /> : account.error ? <ErrorState error={account.error} /> : authorized ? <div className="detail-stack"><p>账号 Session 已加密保存，可用于白名单频道的增量索引。</p><button className="danger" onClick={() => void post("/api/v1/telegram/auth/logout").then(() => account.refetch())}><LogOut size={16} />注销资源账号</button></div> : <div className="qr-login">{!account.data?.configured && <TelegramCredentials onDone={() => account.refetch()} />}<button className="primary" disabled={!account.data?.configured || starting} onClick={() => void startQr()}><QrCode size={16} />{starting ? "正在连接 Telegram…" : "生成登录二维码"}</button>{authError !== null && <ErrorState error={authError} />}{["pending","waiting_scan","waiting_confirm"].includes(account.data?.status) && <img key={qrNonce} src={`/api/v1/telegram/auth/qr/image?t=${qrNonce}`} alt="Telegram 登录二维码" onError={() => setAuthError(new Error("二维码加载失败，请重新生成"))} />}{["password_required","needs_2fa"].includes(account.data?.status) && <TwoFactor onDone={() => account.refetch()} />}</div>}</section><section className="panel"><div className="panel-head"><h2>频道白名单</h2><span>{channels.data?.length || 0} 个频道</span></div><form className="stack-form" onSubmit={add}><textarea value={raw} onChange={(event) => setRaw(event.target.value)} placeholder="@channel、t.me 链接、-100 Channel ID 或私有邀请链接" /><button disabled={!raw.trim()}>解析并添加</button></form><div className="list">{(channels.data || []).map((channel) => <article className="list-row" key={channel.id}><div><strong>{channel.title || channel.username || channel.channelId}</strong><p>{channel.category || "未分类"} · 可信度 {channel.trustScore}</p></div><button onClick={() => void post("/api/v1/telegram/sync", { channelId: channel.id, mode: "incremental" })}>同步</button></article>)}</div></section></div>;
}

function DriveForm({ onDone }: { onDone: () => void }) {
  const [name, setName] = useState("家庭 115");
  const [cookie, setCookie] = useState("");
  const [qr, setQr] = useState<any>(null);
  const [status, setStatus] = useState("");
  const [qrCookie, setQrCookie] = useState("");
  useEffect(() => {
    if (!qr || status === "凭证获取成功") return;
    const timer = window.setInterval(async () => {
      const query = `uid=${encodeURIComponent(qr.uid)}&time=${encodeURIComponent(qr.time)}&sign=${encodeURIComponent(qr.sign)}&app=tv`;
      try {
        const state = await api<any>(`/api/v1/drives/115/qrcode/status?${query}`);
        setStatus(state.message || state.status);
        if (state.status === "confirmed") {
          const result = await post<any>(`/api/v1/drives/115/qrcode/cookie?${query}`);
          setQrCookie(result.cookie);
          setStatus("凭证获取成功");
        }
      } catch (error) {
        setStatus(error instanceof Error ? error.message : "扫码状态查询失败");
      }
    }, 3000);
    return () => clearInterval(timer);
  }, [qr, status]);
  const start = async () => { const token = await api<any>("/api/v1/drives/115/qrcode/token?app=tv"); setQr(token); setStatus("请使用 115 App 扫码并确认"); };
  const qrUrl = safeExternalUrl(qr?.qrcodeUrl);
  return <section className="panel"><h2>添加 115 网盘</h2><form className="stack-form" onSubmit={(event) => { event.preventDefault(); const credential = qrCookie || cookie.trim(); if (!credential) return; void post("/api/v1/drives", { name: name.trim() || "115 网盘", kind: "pan115", pan115: { cookie: credential } }).then(() => { setCookie(""); setQrCookie(""); setQr(null); onDone(); }); }}><label>云盘名称<input value={name} onChange={(event) => setName(event.target.value)} /></label><label>Cookie<input type="password" value={cookie} onChange={(event) => setCookie(event.target.value)} placeholder="手动输入，或使用扫码登录" /></label><button type="button" onClick={() => void start()}><QrCode size={16} />扫码登录</button>{qrUrl && <div className="qr-login"><img src={qrUrl} alt="115 登录二维码" /><span className="muted">{status}</span></div>}<button className="primary" disabled={!cookie.trim() && !qrCookie}>验证并添加</button></form></section>;
}

function ServerForm({ onDone }: { onDone: () => void }) {
  const [name, setName] = useState("家庭 Emby");
  const [url, setUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  return <section className="panel"><h2>添加 Emby</h2><form className="stack-form" onSubmit={(event) => { event.preventDefault(); void post("/api/v1/servers", { name, kind: "emby", url, apiKey, isDefault: true, redirectPort: 11580 }).then(() => { setApiKey(""); onDone(); }); }}><label>名称<input value={name} onChange={(event) => setName(event.target.value)} /></label><label>服务器地址<input type="url" value={url} onChange={(event) => setUrl(event.target.value)} placeholder="http://192.168.0.4:8096" /></label><label>API Key<input type="password" value={apiKey} onChange={(event) => setApiKey(event.target.value)} /></label><button className="primary" disabled={!url || !apiKey}>验证并添加</button></form></section>;
}

function TelegramCredentials({ onDone }: { onDone: () => void }) {
  const [apiId, setApiId] = useState("");
  const [apiHash, setApiHash] = useState("");
  return <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void patch("/api/v1/settings", { telegramAPIId: apiId, telegramAPIHash: apiHash }).then(() => { setApiId(""); setApiHash(""); onDone(); }); }}><label>Telegram API ID<input inputMode="numeric" value={apiId} onChange={(event) => setApiId(event.target.value)} /></label><label>Telegram API Hash<input type="password" value={apiHash} onChange={(event) => setApiHash(event.target.value)} /></label><button disabled={!apiId || !apiHash}>保存 API 凭证</button></form>;
}

function TwoFactor({ onDone }: { onDone: () => void }) {
  const [password, setPassword] = useState("");
  return <form className="stack-form" onSubmit={(event) => { event.preventDefault(); void post("/api/v1/telegram/auth/2fa", { password }).then(onDone); }}><input type="password" value={password} onChange={(event) => setPassword(event.target.value)} placeholder="Telegram 两步验证密码" /><button>提交 2FA</button></form>;
}

function TelegramBot() {
  const settings = useQuery({ queryKey: ["settings"], queryFn: () => api<any>("/api/v1/settings") });
  const [token, setToken] = useState("");
  const [chat, setChat] = useState("");
  useEffect(() => { if (settings.data) setChat(settings.data.tgChatId || ""); }, [settings.data]);
  const save = async (event: FormEvent) => { event.preventDefault(); await patch("/api/v1/settings", { tgBotToken: token, tgChatId: chat }); setToken(""); void settings.refetch(); };
  return <section className="panel narrow"><div className="panel-head"><h2>Telegram Bot 入库通知</h2><Status value={settings.data?.tgBotTokenConfigured ? "ok" : "warning"} label={settings.data?.tgBotTokenConfigured ? "已配置" : "未配置"} /></div><form className="stack-form" onSubmit={save}><label>Bot Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.tgBotTokenConfigured ? "留空保留原值" : "输入 Bot Token"} /></label><label>默认 Chat ID<input value={chat} onChange={(event) => setChat(event.target.value)} /></label><button className="primary">保存通知设置</button></form><p className="muted">仅在媒体确认入库后通知；不提供 WxPusher、Bark、Webhook 等多渠道能力。</p></section>;
}
