import { SettingsEditor } from "../persistent/SettingsEditor";
import type { Snapshot } from "../persistent/model";
import { CardSection } from "@/components/ui/card";
import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useQueryClient } from "@tanstack/react-query";
import { LogOut, QrCode } from "lucide-react";
import { useState } from "react";
import { patch, post } from "../../../../api";
import { useActionFeedback } from "../../../../hooks";
import { ActionNotice, ErrorState, Loading, Status, useConfirm } from "../../../../shared/ui";
import { TELEGRAM_STATUS_LABELS, useTelegramAccount } from "./telegramShared";

function TelegramCredentials({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [apiId, setApiId] = useState("");
  const [apiHash, setApiHash] = useState("");
  return (
    <form
      className="settings-form stack-form"
      onSubmit={event => {
        event.preventDefault();
        void action.run(
          async () => {
            const result = await patch("/api/v1/settings", { telegramAPIId: apiId, telegramAPIHash: apiHash });
            setApiId("");
            setApiHash("");
            await onDone();
            return result;
          },
          "已保存",
          { commitDraft: true, target: event.currentTarget },
        );
      }}
    >
      <Label>
        Telegram API ID
        <Input inputMode="numeric" value={apiId} onChange={event => setApiId(event.target.value)} />
      </Label>
      <Label>
        Telegram API Hash
        <Input type="password" value={apiHash} onChange={event => setApiHash(event.target.value)} />
      </Label>
      <Button variant="outline" type="submit" disabled={action.busy || !apiId || !apiHash}>保存设置</Button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

function TwoFactor({ onDone }: { onDone: () => void | Promise<void> }) {
  const action = useActionFeedback();
  const [password, setPassword] = useState("");
  return (
    <form
      className="settings-form stack-form"
      onSubmit={event => {
        event.preventDefault();
        void action.run(
          async () => {
            const result = await post("/api/v1/telegram/auth/2fa", { password });
            setPassword("");
            await onDone();
            return result;
          },
          "Telegram 账号已登录",
          { commitDraft: true, target: event.currentTarget },
        );
      }}
    >
      <Input
        aria-label="Telegram 两步验证密码"
        type="password"
        value={password}
        onChange={event => setPassword(event.target.value)}
        placeholder="Telegram 两步验证密码"
      />
      <Button variant="outline" type="submit" disabled={action.busy || !password}>提交 2FA</Button>
      <ActionNotice feedback={action.feedback} />
    </form>
  );
}

export function TelegramAccount({persistent}: {persistent?:Snapshot} = {}) {
  const client = useQueryClient();
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const { account, authorized } = useTelegramAccount();
  const loggingOut = account.data?.status === "logging_out";
  const logoutFailed = account.data?.status === "logout_failed";
  const stateError = typeof account.data?.error === "string" ? account.data.error : "";
  const apiRestart = persistent?.restartRequiredKeys.some(key => key==="telegramAPIId" || key==="telegramAPIHash");
  const [qrNonce, setQrNonce] = useState(0);
  const [editCredentials, setEditCredentials] = useState(false);
  const [failedImage, setFailedImage] = useState("");
  const qrImage = `/api/v1/telegram/auth/qr/image?t=${qrNonce}&expires=${encodeURIComponent(account.data?.qrExpiresAt ?? "")}`;

  const startQr = () =>
    void action.run(async () => {
      const result = await post("/api/v1/telegram/auth/qr");
      setFailedImage("");
      setQrNonce(Date.now());
      await account.refetch();
      return result;
    });

  return (
    <div className="panel-stack">
      <CardSection>
        <div className="panel-head">
          <h2>Telegram 资源账号</h2>
          <Status
            value={authorized ? "ok" : logoutFailed || account.data?.status === "failed" ? "failed" : "warning"}
            label={TELEGRAM_STATUS_LABELS[account.data?.status || ""] || (authorized ? "已登录" : "未知状态")}
          />
        </div>
        {account.isLoading ? (
          <Loading />
        ) : account.error ? (
          <ErrorState error={account.error} />
        ) : authorized || loggingOut || logoutFailed ? (
          <div className="detail-stack">
            {confirmation.element}
            {authorized && <p className="form-hint">只读频道链接，不发消息。</p>}
            <div className="button-row">
              <Button variant="destructive" type="button"
                disabled={action.busy || loggingOut}
                onClick={() => confirmation.ask({
                  title: "注销 Telegram 账号？",
                  message: "注销后将停止同步资源频道，重新登录后才能继续。",
                  confirmLabel: "确认注销",
                  danger: true,
                  onConfirm: () => void action.run(async () => {
                    try {
                      return await post("/api/v1/telegram/auth/logout");
                    } finally {
                      await Promise.all([account.refetch(), client.invalidateQueries({ queryKey: ["telegram-channels"] })]);
                    }
                  }, "已注销"),
                })}
              >
                <LogOut size={16} />{logoutFailed ? "重试注销" : "注销"}
              </Button>
            </div>
          </div>
        ) : (
          <div className="qr-login">
            {account.data?.configured && !["pending", "connecting", "password_required", "waiting_scan", "waiting_confirm", "needs_2fa"].includes(account.data?.status ?? "") && (
              <Button type="button" variant="ghost" aria-expanded={editCredentials} onClick={() => setEditCredentials(value => !value)}>
                {editCredentials ? "收起 API 凭据" : "修改 API 凭据"}
              </Button>
            )}
            {(!account.data?.configured || editCredentials) && (
              persistent ? <SettingsEditor section="telegram" snapshot={persistent} embedded onSaved={()=>{setEditCredentials(false); void account.refetch();}}/> : <TelegramCredentials
                onDone={async () => {
                  setEditCredentials(false);
                  await account.refetch();
                }}
              />
            )}
            {apiRestart && <p role="status">API 凭据已保存，重启服务后才能用于新登录。</p>}
            <Button type="button" disabled={!account.data?.configured || action.busy || editCredentials || apiRestart} onClick={startQr}>
              <QrCode size={16} />
              {action.busy ? "连接中…" : "生成二维码"}
            </Button>
            {failedImage === qrImage && <ActionNotice feedback={{ tone: "error", message: "二维码加载失败，请重新生成" }} />}
            {["pending", "waiting_scan", "waiting_confirm"].includes(account.data?.status || "") && (
              <img
                key={qrImage}
                src={qrImage}
                alt="Telegram 登录二维码"
                onError={() => setFailedImage(qrImage)}
              />
            )}
            {["password_required", "needs_2fa"].includes(account.data?.status || "") && (
              <TwoFactor
                onDone={() => {
                  void account.refetch();
                }}
              />
            )}
          </div>
        )}
        {!action.feedback && stateError && <ActionNotice feedback={{ tone: "error", message: stateError }} />}
        <ActionNotice feedback={action.feedback} />
      </CardSection>
    </div>
  );
}
