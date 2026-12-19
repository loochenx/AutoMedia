import { type ReactNode, useId, useState } from "react";

export function VersionComparison({ count, children }: { count: number; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  return (
    <div className="upgrade-version-comparison">
      <button
        type="button"
        className="button"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen(value => !value)}
      >
        对比当前版本和 {count} 个候选
      </button>
      <div id={panelId} hidden={!open}>
        {children}
      </div>
    </div>
  );
}
