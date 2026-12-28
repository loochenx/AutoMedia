import { Button } from "@/components/ui/button";
import { useQuery } from "@tanstack/react-query";
import { Check, ChevronRight, Folder, RefreshCw } from "lucide-react";
import { useState } from "react";
import { api, ApiError } from "../../api";
import { Dialog } from "../ui";

import type { Pan115FolderPage as FolderResponse } from "../../types";

export function CloudFolderPicker({
  label,
  onSelect,
  onClose,
}: {
  label: string;
  onSelect: (path: string) => void;
  onClose: () => void;
}) {
  const [cid, setCid] = useState("0");
  const folders = useQuery({
    queryKey: ["115-folders", cid],
    queryFn: () => api<FolderResponse>(`/api/v1/drives/115/folders?cid=${encodeURIComponent(cid)}`),
  });
  const currentPath = folders.data?.currentPath || "";
  const crumbs = (folders.data?.crumbs || []).filter((item) => item.cid !== "0");
  const error = folders.error instanceof ApiError
    ? folders.error.message
    : "无法读取 115 文件夹";

  return (
    <Dialog title={`选择${label}`} onClose={onClose}>
      <div className="folder-picker">
        <p className="muted">{folders.data?.driveName || "默认 115 云盘"}</p>
        <nav className="folder-crumbs" aria-label="当前文件夹">
          <Button variant="ghost" type="button" className={cid === "0" ? "active" : ""} onClick={() => setCid("0")}>根目录</Button>
          {crumbs.map((item) => <span key={item.cid}><ChevronRight size={14} /><Button variant="ghost" type="button" className={item.cid === cid ? "active" : ""} onClick={() => setCid(item.cid)}>{item.name}</Button></span>)}
        </nav>
        {folders.isLoading ? <p className="muted">读取文件夹…</p> : folders.isError ? <div className="inline-error"><p>{error}</p><Button variant="ghost" type="button" onClick={() => void folders.refetch()}><RefreshCw size={15} />重试</Button></div> : <>
          <div className="folder-picker-current">
            <div><span>当前目录</span><strong>{currentPath || "根目录不可选"}</strong></div>
            <Button type="button" disabled={!currentPath} onClick={() => { onSelect(currentPath); onClose(); }}><Check size={16} />选择此目录</Button>
          </div>
          <div className="folder-list" aria-label="子文件夹">
            {folders.data?.folders?.length ? folders.data.folders.map((folder) => <Button variant="ghost" type="button" className="folder-list-item" key={folder.cid} onClick={() => setCid(folder.cid)}><Folder size={18} /><span>{folder.name}</span><ChevronRight size={16} /></Button>) : <p className="muted">暂无子文件夹</p>}
          </div>
        </>}
      </div>
    </Dialog>
  );
}
