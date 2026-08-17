import { useQuery } from "@tanstack/react-query";
import { Check, ChevronRight, Folder, RefreshCw } from "lucide-react";
import { useState } from "react";
import { api, ApiError } from "../api";
import { Drawer } from "./Drawer";

type Crumb = { cid: string; name: string };
type FolderItem = { cid: string; name: string; pid: string };
type FolderResponse = {
  currentCid: string;
  folders: FolderItem[];
  crumbs: Crumb[];
  driveId: string;
  driveName: string;
};

function folderPath(crumbs: Crumb[] = []): string {
  const names = crumbs
    .map((item) => item.name.trim())
    .filter((name) => name && name !== "根目录" && name !== "/");
  return names.length ? `/${names.join("/")}` : "";
}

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
  const currentPath = folderPath(folders.data?.crumbs);
  const crumbs = (folders.data?.crumbs || []).filter(
    (item) => item.cid !== "0" && item.name !== "根目录" && item.name !== "/",
  );
  const error = folders.error instanceof ApiError
    ? folders.error.message
    : "无法读取 115 文件夹";

  return (
    <Drawer title={`选择${label}`} onClose={onClose}>
      <div className="folder-picker">
        <p className="muted">{folders.data?.driveName || "默认 115 云盘"}</p>
        <nav className="folder-crumbs" aria-label="当前文件夹">
          <button type="button" className={cid === "0" ? "active" : ""} onClick={() => setCid("0")}>根目录</button>
          {crumbs.map((item) => <span key={item.cid}><ChevronRight size={14} /><button type="button" className={item.cid === cid ? "active" : ""} onClick={() => setCid(item.cid)}>{item.name}</button></span>)}
        </nav>
        {folders.isLoading ? <p className="muted">读取文件夹…</p> : folders.isError ? <div className="inline-error"><p>{error}</p><button type="button" onClick={() => void folders.refetch()}><RefreshCw size={15} />重试</button></div> : <>
          <div className="folder-picker-current">
            <div><span>当前目录</span><strong>{currentPath || "根目录不可选"}</strong></div>
            <button type="button" className="primary" disabled={!currentPath} onClick={() => { onSelect(currentPath); onClose(); }}><Check size={16} />选择此目录</button>
          </div>
          <div className="folder-list" aria-label="子文件夹">
            {folders.data?.folders.length ? folders.data.folders.map((folder) => <button type="button" className="folder-list-item" key={folder.cid} onClick={() => setCid(folder.cid)}><Folder size={18} /><span>{folder.name}</span><ChevronRight size={16} /></button>) : <p className="muted">暂无子文件夹</p>}
          </div>
        </>}
      </div>
    </Drawer>
  );
}
