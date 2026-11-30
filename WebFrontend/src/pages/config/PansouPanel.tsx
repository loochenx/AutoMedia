import { useQuery } from "@tanstack/react-query";
import { Check } from "lucide-react";
import { useState } from "react";
import { api, patch, post } from "../../api";
import { ActionNotice, ErrorState, Loading, useConfirm } from "../../components/UI";
import { useActionFeedback } from "../../hooks";
import type { Settings } from "../../types";

export function Pansou() {
  const settings = useQuery({
    queryKey: ["settings"],
    queryFn: ({ signal }) => api<Settings>("/api/v1/settings", { signal }),
  });
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [draft, setAddress] = useState<string | null>(null);
  const address = draft ?? settings.data?.pansouAPIAddress ?? "";
  const [token, setToken] = useState("");
  if (settings.isLoading) return <Loading />;
  if (settings.error) return <ErrorState error={settings.error} />;
  return (
    <section className="panel narrow">
      <div className="panel-head">
        <h2>PanSou</h2>
        <button
          disabled={action.busy || !address.trim()}
          onClick={() => void action.run(() => post("/api/v1/settings/test/pansou", { pansouAPIAddress: address.trim(), pansouToken: token }), "连接正常")}
        >
          <Check size={16} />测试
        </button>
      </div>
      <form
        className="stack-form"
        onSubmit={(event) => {
          event.preventDefault();
          void action.run(async () => {
            const result = await patch("/api/v1/settings", { pansouAPIAddress: address.trim(), pansouToken: token });
            setToken("");
            await settings.refetch();
            setAddress(null);
            return result;
          }, "已保存", { commitDraft: true, target: event.currentTarget });
        }}
      >
        <label>服务地址<input value={address} onChange={(event) => setAddress(event.target.value)} /></label>
        <label>Bearer Token<input type="password" value={token} onChange={(event) => setToken(event.target.value)} placeholder={settings.data?.pansouTokenConfigured ? "留空保留" : "可留空"} /></label>
        <div className="button-row">
          <button className="primary" disabled={action.busy}>保存设置</button>
          {settings.data?.pansouTokenConfigured && (
            <button
              type="button"
              className="danger"
              disabled={action.busy}
              onClick={() => confirmation.ask({
                title: "清除 PanSou Token",
                message: "清除后改为匿名访问，需鉴权的 PanSou 将不可用。",
                confirmLabel: "清除 Token",
                onConfirm: () => void action.run(async () => {
                  const result = await patch("/api/v1/settings", { clearPansouToken: true });
                  await settings.refetch();
                  return result;
                }, "PanSou Token 已清除"),
              })}
            >
              清除 Token
            </button>
          )}
        </div>
      </form>
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
    </section>
  );
}
