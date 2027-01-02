import { Label } from "@/components/ui/label";
import { CardSection } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { NativeSelect } from "@/components/ui/native-select";
import type { Dispatch, SetStateAction } from "react";
import { Link } from "react-router-dom";
import type { useConfirm } from "../../../shared/ui";
import { decisionHref } from "../../jobs/decisionInbox";
import {
  ACQUISITION_COPY,
  describeEvidence,
  describeSpecs,
  type Selection,
  upgradeCommand,
  upgradeLabel,
  type UpgradeRun,
} from "../model/upgradeModel";
import { CatalogCandidates } from "./CatalogCandidates";
import { UpgradeBatchAcquisition } from "./UpgradeBatchAcquisition";
import { UpgradeTrackCheck } from "./UpgradeTrackCheck";
import { VersionComparison } from "./VersionComparison";

export function UpgradeRunDetail({
  run,
  result,
  item,
  hasTarget,
  canonical,
  params,
  busy,
  isAcquiring,
  acquisitionBlocked,
  selection,
  confirmed,
  setSelection,
  onSubmitAcquisition,
  onSend,
  confirmation,
}: {
  run: string;
  result: UpgradeRun;
  item: string;
  hasTarget: boolean;
  canonical: boolean;
  params: URLSearchParams;
  busy: boolean;
  isAcquiring: boolean;
  acquisitionBlocked: boolean;
  selection: Selection[];
  confirmed: Selection[];
  setSelection: Dispatch<SetStateAction<Selection[]>>;
  onSubmitAcquisition: (previewId: string, version: number, itemId?: string) => void;
  onSend: (url: string, body?: object, method?: string) => void;
  confirmation: ReturnType<typeof useConfirm>;
}) {
  return (
    <CardSection>
      <h2>
        {upgradeLabel(result.state)} · {result.items.length} 项
      </h2>
      {item && !hasTarget && <p role="status">找不到原处理项，已打开所属计划。</p>}
      {result.catalogReview && (
        <details>
          <summary>目录检索 · {result.catalogReview.total} 条结果</summary>
          <p className="muted">命中不代表已确认作品或分集，不会自动接收未核对的文件。</p>
          {result.catalogReview.needsReview.length > 0 && (
            <ul>
              {result.catalogReview.needsReview.map(resource => (
                <li key={resource.id}>
                  <Link to={"/resources/" + encodeURIComponent(resource.id)}>{resource.title || "未命名候选"}</Link>
                </li>
              ))}
            </ul>
          )}
        </details>
      )}

      {!result.writesEnabled && <p className="muted">当前仅可核对候选，替换已暂停。</p>}
      {result.acquisitionEnabled &&
        result.state === "preview" &&
        !result.rule_id &&
        result.policy?.kind === "tv" &&
        result.items.filter(i=>!i.stale && ["search","review"].includes(i.state)).length > 1 && (
          <UpgradeBatchAcquisition
            key={result.id}
            run={result.id}
            disabled={busy || isAcquiring || acquisitionBlocked}
            onAuthorize={id => onSubmitAcquisition(id, result.version)}
          />
        )}
      {result.items.map(i => {
        const options = i.options || [];
        const selected = selection.find(v => v.id === i.id);
        const acquisition = i.acquisitions?.[0];
        const canChoose =
          !isAcquiring &&
          !acquisitionBlocked &&
          result.writesEnabled &&
          result.state === "preview" &&
          !result.rule_id &&
          !i.stale &&
          i.state === "review";
        const decisionId = "upgrade:" + i.id;
        if (canonical && i.cancellablePlanVersion == null && result.state === "preview" && !i.stale && i.state === "review" && !isAcquiring && params.get("pending") !== decisionId) {
          return (
            <div className="upgrade-row" key={i.id} id={"upgrade-item-" + i.id} tabIndex={-1}>
              <span>
                {i.path} · {upgradeLabel(i.reason)}
              </span>
              <Button asChild><Link to={decisionHref(decisionId)} state={{ decisionReturn: "/library/upgrades?" + params }}>
                处理待办
              </Link></Button>
            </div>
          );
        }
        return (
          <div className="upgrade-row" key={i.id} id={"upgrade-item-" + i.id} tabIndex={-1}>
            <div>
              {i.path}
              <p className="muted">{i.candidate || upgradeLabel(i.reason)}</p>
              {i.current && options.length > 0 && (
                <VersionComparison key={result.id + ":" + i.id} count={options.length}>
                  <p>
                    当前版本：{describeSpecs(i.current)} · {describeEvidence(i.current.evidence)}
                  </p>
                  <ul>
                    {options.map(option => (
                      <li key={option.fileId}>
                        <span>
                          {option.path} · {upgradeLabel(option.reason)}
                        </span>
                        <p className="muted">
                          {describeSpecs(option)} · {describeEvidence(option.evidence)}
                        </p>
                      </li>
                    ))}
                  </ul>
                  {result.trackInspectionEnabled && result.state === "preview" && !i.stale && ["search","review"].includes(i.state) && (
                    <UpgradeTrackCheck
                      key={result.id + ":" + i.id}
                      run={result.id}
                      item={i.id}
                      version={result.version}
                      candidate={selected?.fileId}
                      onRepreview={
                        result.policy && i.asset_id
                          ? () =>
                              onSend("upgrade-runs", {
                                ...upgradeCommand(),
                                policy: { ...result.policy, autoAcquire: false, autoReplace: false },
                                scopeMode: "selected",
                                assets: [i.asset_id],
                              })
                          : undefined
                      }
                    />
                  )}
                </VersionComparison>
              )}
              {result.state === "preview" && !result.rule_id && !i.stale && ["search", "review"].includes(i.state) && (
                <CatalogCandidates
                  key={i.id}
                  runId={result.id}
                  itemId={i.id}
                  enabled={!!result.acquisitionEnabled && !busy && !isAcquiring && !acquisitionBlocked}
                  onAuthorize={id => onSubmitAcquisition(id, result.version, i.id)}
                  acquisition={acquisition}
                />
              )}
              {acquisition && (
                <div className="upgrade-acquisition-status">
                  <p role="status">{ACQUISITION_COPY[acquisition.state] || "获取状态待核对。"}</p>
                  {acquisition.state === "candidate" && result.policy && i.asset_id && (
                    <Button variant="outline"
                      disabled={busy}
                      onClick={() =>
                        onSend("upgrade-runs", {
                          ...upgradeCommand(),
                          policy: { ...result.policy, autoAcquire: false, autoReplace: false },
                          scopeMode: "selected",
                          assets: [i.asset_id],
                        })
                      }
                    >
                      重新预览这个版本
                    </Button>
                  )}
                </div>
              )}
            </div>
            {!!i.deliveries?.length && (
              <div>
                {i.deliveries.map((d, index) => (
                  <div key={d.newVersion + index}>
                    <strong>{d.isCurrent ? "已交付，当前使用此版本" : "已交付，当前版本已变化"}</strong>
                    <p>
                      {d.oldOwnership === "user"
                        ? "个人旧文件不会自动回收。"
                        : d.oldFileState === "protected" && d.protectedUntil
                          ? "系统旧文件保护至 " + new Date(d.protectedUntil).toLocaleString()
                          : d.oldFileState
                            ? "旧文件：" + upgradeLabel(d.oldFileState)
                            : "没有可核对的旧文件状态。"}
                    </p>
                  </div>
                ))}
              </div>
            )}
            <span>{i.stale ? "版本已变化" : upgradeLabel(i.reason)}</span>
            {!!i.stale && !i.deliveries?.length && result.policy && i.asset_id && (
              <Button variant="outline"
                disabled={busy}
                onClick={() =>
                  onSend("upgrade-runs", {
                    ...upgradeCommand(),
                    policy: { ...result.policy, autoAcquire: false, autoReplace: false },
                    scopeMode: "selected",
                    assets: [i.asset_id],
                  })
                }
              >
                按当前版本重新预览
              </Button>
            )}
            {i.cancellablePlanVersion != null && (
              <Button variant="outline"
                disabled={busy}
                onClick={() => {
                  confirmation.ask({
                    title: "取消尚未执行的换版",
                    message: "保留原版和候选文件。已经开始的操作不能取消。",
                    confirmLabel: "取消换版",
                    onConfirm: () => onSend("organize-plans/" + i.id + "/cancel", { ...upgradeCommand(i.cancellablePlanVersion || 0), runId: result.id }),
                  });
                }}
              >
                取消换版
              </Button>
            )}
            {result.state === "preview" && result.rule_id && result.policy && i.asset_id && !i.stale && i.state === "review" && (
              <Button variant="outline"
                disabled={busy}
                onClick={() =>
                  onSend("upgrade-runs", {
                    ...upgradeCommand(),
                    policy: { ...result.policy, autoAcquire: false, autoReplace: false },
                    scopeMode: "selected",
                    assets: [i.asset_id],
                  })
                }
              >
                打开手动预览
              </Button>
            )}
            {canChoose && options.some(option => option.selectable) && (
              <div className="upgrade-fields">
                <Label>
                  选择候选版本
                  <NativeSelect
                    value={selected?.fileId || ""}
                    disabled={busy}
                    onChange={e => {
                      const fileId = e.target.value;
                      setSelection(previous => [
                        ...previous.filter(v => v.id !== i.id),
                        ...(fileId ? [{ id: i.id, versionId: i.version_id, fileId, confirmOwned: false }] : []),
                      ]);
                    }}
                  >
                    <option value="">不替换</option>
                    {options
                      .filter(option => option.selectable)
                      .map(option => (
                        <option value={option.fileId} key={option.fileId}>
                          {option.path}
                        </option>
                      ))}
                  </NativeSelect>
                </Label>
                {selected && i.current?.ownership === "user" && (
                  <Label>
                    <NativeCheckbox
                      checked={selected.confirmOwned}
                      disabled={busy}
                      onChange={e => {
                        const confirmOwned = e.target.checked;
                        setSelection(previous => previous.map(v => (v.id === i.id ? { ...v, confirmOwned } : v)));
                      }}
                    />{" "}
                    允许替换播放入口，保留我提供的旧文件
                  </Label>
                )}
              </div>
            )}
          </div>
        );
      })}
      <div className="button-row">
        {!isAcquiring && !acquisitionBlocked && result.writesEnabled && result.state === "preview" && confirmed.length > 0 && (
          <Button variant="outline"
            disabled={busy}
            onClick={() => {
              confirmation.ask({
                title: "确认洗版",
                message: `替换所选 ${confirmed.length} 个版本？系统旧文件保护 7 天，你提供的旧文件不会自动回收。`,
                onConfirm: () => onSend("upgrade-runs/" + run + "/confirm", { ...upgradeCommand(result.version), items: confirmed }),
              });
            }}
          >
            确认洗版
          </Button>
        )}
        {result.state === "preview" && (
          <Button variant="outline" disabled={busy} onClick={() => onSend("upgrade-runs/" + run + "/cancel", upgradeCommand(result.version))}>
            取消计划
          </Button>
        )}
      </div>
    </CardSection>
  );
}
