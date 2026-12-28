import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { type FormEvent, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import { ErrorState, Loading } from "../../../shared/ui";
import { useAuth } from "../../auth/AuthContext";

export function AccountSettings() {
  const account = useQuery({ queryKey: ["console-account"], queryFn: ({ signal }) =>
    api<{username: string}>("/api/v1/auth/account", { signal }) });
  if (account.isPending) return <Loading />;
  if (account.isError) return <ErrorState error={account.error} />;
  return <AccountForm key={account.data.username} username={account.data.username} />;
}

function AccountForm({ username }: { username: string }) {
  const { updateAccount } = useAuth();
  const [name, setName] = useState(username);
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const lock = useRef(false);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (lock.current) return;
    if (!name.trim()) { setError("请输入用户名"); return; }
    if (name.trim() === username && !next) { setError("用户名和密码均未修改"); return; }
    if (!current) { setError("请输入当前密码"); return; }
    if (next && Array.from(next).length < 12) { setError("新密码至少需要 12 个字符"); return; }
    if (next && next !== confirm) { setError("两次输入的新密码不一致"); return; }
    lock.current = true; setBusy(true); setError("");
    try { await updateAccount(name.trim(), current, next || null); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "保存失败，请重试"); }
    finally { lock.current = false; setBusy(false); }
  }
  return <CardSection><form className="settings-form stack-form" onSubmit={submit}>
    <h2>登录账号</h2>
    <Label>用户名<Input name="username" autoComplete="username" autoCapitalize="none" spellCheck={false}
      value={name} onChange={e => setName(e.target.value)} /></Label>
    <Label>当前密码<Input name="currentPassword" autoComplete="current-password" type="password"
      value={current} onChange={e => setCurrent(e.target.value)} /></Label>
    <Label>新密码（可选）<Input name="newPassword" autoComplete="new-password" type="password"
      placeholder="至少 12 个字符" maxLength={256} value={next} onChange={e => { setNext(e.target.value); if (!e.target.value) setConfirm(""); }} /></Label>
    {!!next && <Label>确认新密码<Input name="confirmPassword" autoComplete="new-password" type="password"
      maxLength={256} value={confirm} onChange={e => setConfirm(e.target.value)} /></Label>}
    <p className="form-hint">保存后，所有浏览器和使用订阅功能的播放器都需要重新登录。</p>
    <div aria-live="polite">{error && <p className="form-error" role="alert">{error}</p>}</div>
    <div className="row-actions"><Button type="submit" disabled={busy}>{busy ? "正在保存…" : "保存并重新登录"}</Button></div>
  </form></CardSection>;
}
