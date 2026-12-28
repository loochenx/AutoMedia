import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { api, patch } from "../../../../api";
import { useActionFeedback } from "../../../../hooks";
import { ActionNotice, ErrorState, Loading, SwitchField, useConfirm } from "../../../../shared/ui";
import type { Settings } from "../../../../types";

export function TelegramBot() {
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<Settings>("/api/v1/settings", { signal }),
  });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [token, setToken] = useState("");
  const [draftChat, setChat] = useState<string | null>(null);
  const [draftIntake, setIntake] = useState<boolean | null>(null);
  const chat = draftChat ?? settings.data?.tgChatId ?? "";
  const intake = Boolean(chat.trim()) && (draftIntake ?? Boolean(settings.data?.enableTgIntake));

  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;

  return (
    <CardSection>
      <div className="panel-head">
        <h2>Telegram Bot</h2>
      </div>
      <form
        className="settings-form stack-form"
        onSubmit={event => {
          event.preventDefault();
          void action.run(
            async () => {
              const result = await patch("/api/v1/settings", {
                tgBotToken: token,
                tgChatId: chat,
                enableTgIntake: intake,
              });
              setToken("");
              await settings.refetch();
              setChat(null);
              setIntake(null);
              return result;
            },
            "已保存",
            { commitDraft: true, target: event.currentTarget },
          );
        }}
      >
        <Label>
          Bot Token
          <Input
            type="password"
            value={token}
            onChange={event => setToken(event.target.value)}
            placeholder={settings.data?.tgBotTokenConfigured ? "留空保留" : "输入 Token"}
          />
        </Label>
        <Label>
          Chat ID
          <Input
            value={chat}
            onChange={event => {
              setChat(event.target.value);
              if (!event.target.value.trim()) setIntake(false);
            }}
          />
        </Label>
        <SwitchField label="接收转发的消息并补集" checked={intake} disabled={!chat} onChange={setIntake} />
        <div className="button-row">
          <Button type="submit" disabled={action.busy}>保存设置</Button>
        </div>
      </form>
      {settings.data?.tgBotTokenConfigured && (
        <details className="secondary-details">
          <summary>凭据管理</summary>
          <Button variant="destructive"
            type="button"
            disabled={action.busy}
            onClick={() =>
              confirmation.ask({
                title: "清除 Bot Token",
                message: "停止 Telegram 通知，其他功能保留。",
                confirmLabel: "清除 Token",
                onConfirm: () =>
                  void action.run(async () => {
                    const result = await patch("/api/v1/settings", { clearTgBotToken: true });
                    await settings.refetch();
                    return result;
                  }, "已清除"),
              })
            }
          >
            清除 Token
          </Button>
        </details>
      )}
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
    </CardSection>
  );
}
