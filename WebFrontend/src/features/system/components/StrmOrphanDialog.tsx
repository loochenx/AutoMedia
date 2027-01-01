import { useQuery } from "@tanstack/react-query";
import { api } from "../../../api";
import type { StrmOrphanListResponse } from "../../../types";
import { Dialog, Empty, ErrorState, Loading } from "../../../shared/ui";

export function StrmOrphanDialog({ onClose }: { onClose: () => void }) {
  const preview = useQuery({
    queryKey: ["strm-orphans"],
    queryFn: () => api<StrmOrphanListResponse>("/api/v1/system/strm/orphans"),
  });
  const data = preview.data;
  return <Dialog title="STRM 孤儿清单" onClose={onClose}>
    {preview.isLoading && <Loading />}
    {preview.error && <ErrorState error={preview.error} />}
    {data && <>
      {data.state !== "complete" && <p role="status">目录尚未核实，请先扫描媒体目录。</p>}
      {(data.protectedTotal ?? 0) > 0 && <p role="status">{data.protectedTotal} 个文件有历史交付凭证，当前归属未核实，已保护。</p>}
      {data.state === "complete" && !data.items.length && <Empty>本次盘点未发现可列为孤儿的 STRM。</Empty>}
      {!!data.items.length && <>
        <p>这些文件在本地，但未登记。仅供核对，不会删除。</p>
        <ul>{data.items.map(item => <li className="break-all" key={item.path}>{item.path}</li>)}</ul>
        {data.truncated === true && <p>仅显示前 500 个文件。</p>}
      </>}
    </>}
  </Dialog>;
}
