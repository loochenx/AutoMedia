import { Label } from "@/components/ui/label";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { NativeCheckbox } from "@/components/ui/checkbox";
import { useQuery } from "@tanstack/react-query";
import { Trash2 } from "lucide-react";
import { useState } from "react";
import { api, post } from "../../../api";
import { markFormSaved, useActionFeedback } from "../../../hooks";
import { strmOrphanReasonLabel } from "../../../uiLabels";
import type { StrmOrphanDeleteResponse, StrmOrphanListResponse } from "../../../types";
import { ActionNotice, Dialog, Empty, ErrorState, Loading, useConfirm } from "../../../shared/ui";

/**
 * 本地有、云端没有的 STRM。播放器仍会把它们列成可播放的剧集，点开才报错，
 * 所以清单要能看，也要能删——但删哪些由人决定：`foreign` 那一类可能指向
 * 我们管不着的另一个网盘目录，默认不勾。
 */
export function StrmOrphanDialog({ onClose }: { onClose: () => void }) {
  const action = useActionFeedback();
  const confirmation = useConfirm();
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const orphans = useQuery({
    queryKey: ["strm-orphans"],
    queryFn: () => api<StrmOrphanListResponse>("/api/v1/system/strm/orphans"),
  });

  const items = orphans.data?.items || [];
  const safe = items.filter((item) => item.reason !== "foreign");
  const toggle = (path: string) => setSelected((current) => {
    const next = new Set(current);
    if (!next.delete(path)) next.add(path);
    return next;
  });
  const remove = (paths: string[]) => {
    void action.run(async () => {
      const result = await post<StrmOrphanDeleteResponse>(
        "/api/v1/system/strm/orphans/delete", { paths },
      );
      setSelected(new Set());
      await orphans.refetch();
      return result;
    }, (result) => result.rejected.length
      ? `已删除 ${result.deleted} 个，${result.rejected.length} 个未通过核对，请重新预览后处理`
      : `已删除 ${result.deleted} 个 STRM 文件`);
  };
  const askRemove = () => {
    const paths = [...selected];
    if (!paths.length) return;
    confirmation.ask({
      title: "删除孤儿 STRM",
      message: `将从 NAS 删除 ${paths.length} 个 STRM 文件，媒体文件不受影响。`,
      confirmLabel: "确认删除",
      onConfirm: () => remove(paths),
    });
  };

  return (
    <Dialog
      title="STRM 孤儿清单"
      onClose={onClose}
      actions={
        <Button variant="destructive" type="button"
          disabled={action.busy || !selected.size}
          onClick={askRemove}
        >
          <Trash2 size={16} />删除所选（{selected.size}）
        </Button>
      }
    >
      {confirmation.element}
      <ActionNotice feedback={action.feedback} />
      {orphans.isLoading && <Loading />}
      {orphans.error && <ErrorState error={orphans.error} />}
      {!orphans.isLoading && !orphans.error && !items.length && (
        <Empty>没有孤儿文件。跑一次「全量生成（预览）」会刷新这份清单。</Empty>
      )}
      {!!items.length && (
        <>
          <div className="button-row">
            <Button variant="outline"
              type="button"
              disabled={!safe.length}
              onClick={() => setSelected(new Set(safe.map((item) => item.path)))}
            >
              选中可安全删除的 {safe.length} 个
            </Button>
            <Button variant="outline" type="button" disabled={!selected.size} onClick={event => { setSelected(new Set()); markFormSaved(event.currentTarget); }}>
              取消选择
            </Button>
          </div>
          <div className="list">
            {items.map((item) => (
              <Label className="list-row orphan-row" key={item.path}>
                <NativeCheckbox
                  checked={selected.has(item.path)}
                  onChange={() => toggle(item.path)}
                />
                <div>
                  <strong className="break-all">{item.path}</strong>
                  {item.cloudPath && <p className="break-all">{item.cloudPath}</p>}
                </div>
                <Badge variant="secondary">{strmOrphanReasonLabel(item.reason)}</Badge>
              </Label>
            ))}
          </div>
        </>
      )}
    </Dialog>
  );
}
