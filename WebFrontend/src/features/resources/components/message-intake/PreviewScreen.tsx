import { Label } from "@/components/ui/label";
import { Button } from "@/components/ui/button";
import { NativeCheckbox, NativeRadio } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { useState } from "react";
import { Empty } from "../../../../shared/ui";
import type { MessageLinkRow as LinkRow, MessagePreviewResponse as Preview } from "../../../../types";
import { episodeCode, fileSizeLabel, linkKindLabel } from "../../../../uiLabels";
import {
  ACTION_LABEL,
  fillsLabel,
  type IntakeAction,
  intakeAction,
  intakeKey,
  linkTail,
  needsTorrent,
  pickedLinks,
  type TargetChoices,
} from "./intakeShared";

export function PreviewScreen({
  preview,
  checked,
  archiveHost,
  setChecked,
  onBack,
  onCommit,
  onAttachTorrent,
  busy,
  completed,
  unknown,
  onViewResult,
  targetChoices,
  setTargetChoices,
}: {
  preview: Preview;
  checked: Record<string, boolean>;
  archiveHost?: string;
  setChecked: (next: Record<string, boolean>) => void;
  onBack: () => void;
  onCommit: (mode: IntakeAction) => void;
  onAttachTorrent: (row: LinkRow, file: File) => void;
  busy: boolean;
  completed: Set<string>;
  unknown: boolean;
  onViewResult: () => void;
  targetChoices: TargetChoices;
  setTargetChoices: (value: TargetChoices) => void;
}) {
  const [group, setGroup] = useState<IntakeAction | null>(null);
  if (!preview.rows.length) {
    return (
      <section className="pack-panel">
        <Empty hint="115 分享、电驴、磁力三种都认；这段里一条都没有。">没有从这段文字里读出链接</Empty>
        <div className="pack-foot">
          <Button variant="outline" onClick={onBack}>改一改再试</Button>
        </div>
      </section>
    );
  }

  const chosen = pickedLinks(preview, checked, targetChoices).filter(link => !completed.has(link.id));
  const groups = [...new Set(chosen.map(link => link.action))];
  const mode = groups.length === 1 ? groups[0] : group && groups.includes(group) ? group : null;
  const selected = mode ? chosen.filter(link => link.action === mode) : [];
  const targetIds = selected.flatMap(link => link.fills.map(fill => fill.taskId));
  const targets = new Set(targetIds);
  const invalidTargets =
    mode !== "scan_share" &&
    (selected.some(link => !link.fills.length) ||
      targets.size !== targetIds.length ||
      (selected.some(link => link.row.torrentScope) && (selected.length !== 1 || targets.size !== 1)));
  const tally =
    mode === "scan_share"
      ? `只扫描 ${selected.length} 个分享，不转存文件`
      : mode
        ? `将为 ${targets.size} 项缺口登记获取任务`
        : groups.length
          ? "请选择本次要执行的操作"
          : "未选中链接";
  const buttonLabel =
    mode === "scan_share" ? `扫描 ${selected.length} 个分享` : mode ? `${ACTION_LABEL[mode]} · ${targets.size} 项` : "选择操作";

  return (
    <section className="pack-panel">
      <p className="muted">
        读出 {preview.linkCount} 条链接，在你选的 {preview.subscriptionCount} 部里比对
      </p>
      <div className="pack-rows">
        {preview.rows.map((row, index) => (
          <div className="link-card" key={intakeKey(index, row.url)}>
            <div className="link-head">
              <strong>{linkKindLabel(row.transferType)}</strong>
              <span className="link-tail muted" title={row.url}>
                {linkTail(row.url)}
              </span>
              {row.hasAccessCode && <span className="muted">带访问码</span>}
            </div>
            {row.structuredTitle && <span className="muted">消息里写的是《{row.structuredTitle}》</span>}
            {row.knownResource && (
              <span className="muted">资源库已有（{row.knownResource.firstSeenAt.slice(0, 10)} 收录）</span>
            )}
            {row.torrentScope && (
              <div>
                {archiveHost && <p>清单来源：{archiveHost}</p>}
                <p>
                  已核对正片：{row.torrentScope.mainPath}（{fileSizeLabel(row.torrentScope.mainSize)}）
                </p>
                <p>
                  若确认，115 将下载整个种子：{row.torrentScope.fileCount} 个文件，共 {fileSizeLabel(row.torrentScope.totalBytes)}
                  。仅匹配正片。
                </p>
              </div>
            )}
            {row.matches.map(match => {
              const id = intakeKey(index, match.subscriptionId);
              return (
                <div key={id}>
                  <Label className={`pack-row${checked[id] ? " is-picked" : ""}`}>
                    <span className="pack-pick">
                      <NativeCheckbox
                        checked={Boolean(checked[id])}
                        disabled={busy || unknown || completed.has(id)}
                        aria-label={`用 ${linkKindLabel(row.transferType)} ${linkTail(row.url)} 补 ${match.title}`}
                        onChange={event => setChecked({ ...checked, [id]: event.target.checked })}
                      />
                      <strong>{match.title}</strong>
                    </span>
                    <span className="pack-file">
                      <span>{fillsLabel(row, match)}</span>
                    </span>
                    <span className="pack-meta">
                      {completed.has(id) ? (
                        <span>已受理</span>
                      ) : (
                        !match.titleAgrees && <span className="pack-warn">片名不符，请核对</span>
                      )}
                    </span>
                  </Label>
                  {checked[id] && !completed.has(id) && intakeAction(row, match) !== "scan_share" && match.fills.length > 1 && (
                    <details>
                      <summary>选择剧集 · 已选 {targetChoices[id]?.length ?? match.fills.length} 集</summary>
                      {match.fills.map(fill => (
                        <Label className="upgrade-choice" key={fill.taskId}>
                          <NativeCheckbox
                            checked={targetChoices[id]?.includes(fill.taskId) ?? true}
                            disabled={busy || unknown}
                            onChange={event => {
                              const current = targetChoices[id] ?? match.fills.map(value => value.taskId);
                              const next = event.target.checked
                                ? [...current, fill.taskId]
                                : current.filter(value => value !== fill.taskId);
                              setTargetChoices({ ...targetChoices, [id]: next });
                            }}
                          />
                          {episodeCode(fill.season, fill.episode)}
                        </Label>
                      ))}
                    </details>
                  )}
                </div>
              );
            })}
            {(!row.matches.length || needsTorrent(row)) && (
              <div>
                <span className="muted">
                  {needsTorrent(row)
                    ? "暂无可核实的文件清单。可返回换个来源，或补充种子文件。"
                    : row.issue === "torrent_no_matching_gap"
                      ? "已核对文件清单，正片与所选订阅的当前缺集不匹配。"
                      : row.issueText || "对不上你选的任何一部的缺口，这一条不会动。"}
                </span>
                {needsTorrent(row) &&
                  (preview.linkCount === 1 && preview.rows.length === 1 ? (
                    <details>
                      <summary>补充种子文件（可选）</summary>
                      <Label className="field">
                        选择配套的 .torrent 文件
                        <Input
                          type="file"
                          accept=".torrent,application/x-bittorrent"
                          disabled={busy || unknown}
                          onChange={event => {
                            const file = event.currentTarget.files?.[0];
                            event.currentTarget.value = "";
                            if (file) onAttachTorrent(row, file);
                          }}
                        />
                        <small>只核对文件清单，不启动下载。</small>
                      </Label>
                    </details>
                  ) : (
                    <p>请单独粘贴这条磁力链接，再选择配套的 .torrent 文件。</p>
                  ))}
              </div>
            )}
          </div>
        ))}
      </div>
      {groups.length > 1 && !unknown && (
        <fieldset>
          <legend>本次操作</legend>
          {groups.map(value => (
            <Label key={value}>
              <NativeRadio
                name="intake-action"
                checked={mode === value}
                disabled={busy}
                onChange={() => setGroup(value)}
              />
              {ACTION_LABEL[value]}
            </Label>
          ))}
        </fieldset>
      )}
      <div className="pack-foot">
        <span className="pack-tally muted">{unknown ? "结果待核对。请到任务中心查看，不要再次提交。" : tally}</span>
        {!completed.size && !unknown && (
          <Button variant="outline" disabled={busy} onClick={onBack}>
            返回修改
          </Button>
        )}
        {completed.size > 0 && (
          <Button variant="outline" disabled={busy || unknown} onClick={onViewResult}>
            查看本批进度
          </Button>
        )}
        {invalidTargets && <span role="status">请选择剧集；同一集只能选一个来源。</span>}
        {!unknown && (
          <Button
            disabled={busy || !mode || !selected.length || invalidTargets}
            onClick={() => {
              if (mode) onCommit(mode);
            }}
          >
            {buttonLabel}
          </Button>
        )}
      </div>
    </section>
  );
}
