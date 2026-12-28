import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Empty, type useConfirm } from "../../../shared/ui";
import { type Asset, type RuleRow, upgradeCommand, workName } from "../model/upgradeModel";

export function UpgradeRuleList({
  rules,
  works,
  busy,
  canAcquire,
  canReplace,
  onStartRule,
  onOpenHistory,
  onResetAction,
  onSend,
  confirmation,
}: {
  rules: RuleRow[];
  works: Map<string, Asset>;
  busy: boolean;
  canAcquire: boolean;
  canReplace: boolean;
  onStartRule: (row: RuleRow) => void;
  onOpenHistory: (ruleId: string, check?: string) => void;
  onResetAction: () => void;
  onSend: (url: string, body?: object, method?: string) => void;
  confirmation: ReturnType<typeof useConfirm>;
}) {
  return (
    <CardSection>
      {!rules.length && <Empty>暂无记录</Empty>}
      {rules.map(row => {
        const url = "upgrade-rules/" + encodeURIComponent(row.id);
        const policy = row.policy;
        if (!policy) {
          return (
            <div className="upgrade-row" key={row.id}>
              {row.id} · 规则数据不完整
            </div>
          );
        }
        const asset = works.get(policy.kind + "-" + policy.tmdbId);
        return (
          <div className="upgrade-row" key={row.id}>
            <div>
              {asset ? workName(asset) : "TMDB " + policy.tmdbId}
              <p className="muted">
                {policy.resolution ? policy.resolution + "p · " : ""}每 {policy.hours} 小时
              </p>
            </div>
            <span>{row.enabled ? "已启用" : "已暂停"}</span>
            <div className="button-row">
              <Button variant="outline" disabled={busy} onClick={() => onStartRule(row)}>
                编辑规则
              </Button>
              <Button variant="outline"
                disabled={busy || (!row.enabled && ((policy.autoAcquire && !canAcquire) || (policy.autoReplace && !canReplace)))}
                onClick={() => {
                  const submit = () => onSend(url, { ...upgradeCommand(row.version), policy, enabled: !row.enabled }, "PATCH");
                  if (!row.enabled && (policy.autoAcquire || policy.autoReplace)) {
                    confirmation.ask({
                      title: "恢复长期自动规则",
                      message: "恢复后会重新按此规则自动检查；已授权的获取或替换也会重新启用。",
                      confirmLabel: "确认恢复",
                      onConfirm: submit,
                    });
                  } else {
                    submit();
                  }
                }}
              >
                {row.enabled ? "暂停" : "启用"}
              </Button>
              <Button variant="outline"
                onClick={() => {
                  onResetAction();
                  onOpenHistory(row.id);
                }}
              >
                查看规则记录
              </Button>
              {!!row.enabled && (
                <Button variant="outline"
                  disabled={busy || (policy.autoAcquire && !canAcquire) || (policy.autoReplace && !canReplace)}
                  onClick={() => {
                    const schedule = () => {
                      const body = upgradeCommand(row.version);
                      onOpenHistory(row.id, body.operationId);
                      onSend(url + "/check", body);
                    };
                    if (policy.autoAcquire || policy.autoReplace) {
                      confirmation.ask({
                        title: "提前执行自动规则",
                        message:
                          "检查会提前运行，并可能执行这条规则已经授权的" +
                          (policy.autoAcquire && policy.autoReplace ? "获取和替换" : policy.autoAcquire ? "获取" : "替换") +
                          "。",
                        confirmLabel: "确认检查",
                        onConfirm: schedule,
                      });
                    } else {
                      schedule();
                    }
                  }}
                >
                  立即检查
                </Button>
              )}
              <Button variant="outline"
                disabled={busy}
                onClick={() => {
                  confirmation.ask({
                    title: "停止规则",
                    message: "停止此规则并保留历史？",
                    onConfirm: () => onSend(url, upgradeCommand(row.version), "DELETE"),
                  });
                }}
              >
                停止
              </Button>
            </div>
          </div>
        );
      })}
    </CardSection>
  );
}
