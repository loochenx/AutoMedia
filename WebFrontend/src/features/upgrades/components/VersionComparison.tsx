import { Button } from "@/components/ui/button";
import { type ReactNode, useId, useState } from "react";

export function VersionComparison({ count, children }: { count: number; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const panelId = useId();
  return (
    <div className="upgrade-version-comparison">
      <Button
        type="button"
        variant="outline"
        aria-expanded={open}
        aria-controls={panelId}
        onClick={() => setOpen(value => !value)}
      >
        对比当前版本和 {count} 个候选
      </Button>
      <div id={panelId} hidden={!open}>
        {children}
      </div>
    </div>
  );
}
