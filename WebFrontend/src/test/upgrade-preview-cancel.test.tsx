import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { UpgradeRunDetail } from "../features/upgrades/components/UpgradeRunDetail";
import type { UpgradeRun, UpgradeItem } from "../features/upgrades/model/upgradeModel";

afterEach(cleanup);

it("真实预览的未执行项可取消，已取消项不再显示候选入口或伪造待办", () => {
  const item = (id: string, state: string, version: number | null): UpgradeItem => ({
    id, asset_id: id, path: id+".strm", candidate:null, file_id:id, version_id:id,
    reason:state, state, stale:0, cancellablePlanVersion:version,
  });
  const result: UpgradeRun = {
    id:"run-a", version:2, state:"preview", writesEnabled:false, acquisitionEnabled:false,
    rule_id:null, policy:{kind:"tv",tmdbId:1} as UpgradeRun["policy"],
    items:[item("remaining","review",2), item("cancelled","cancelled",null)],
  };
  const onSend=vi.fn();
  const ask=vi.fn();
  const confirmation={ask} as unknown as Parameters<typeof UpgradeRunDetail>[0]["confirmation"];
  const client=new QueryClient({defaultOptions:{queries:{retry:false}}});
  render(<QueryClientProvider client={client}><MemoryRouter><UpgradeRunDetail run="run-a" result={result}
    item="" hasTarget={false} canonical params={new URLSearchParams()} busy={false} isAcquiring={false}
    acquisitionBlocked={false} selection={[]} confirmed={[]} setSelection={vi.fn()} onSubmitAcquisition={vi.fn()}
    onSend={onSend} confirmation={confirmation}/></MemoryRouter></QueryClientProvider>);
  expect(screen.getAllByRole("button",{name:"取消换版"})).toHaveLength(1);
  expect(screen.queryByRole("link",{name:"处理待办"})).toBeNull();
  expect(screen.getAllByText("查看资源库候选")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button",{name:"取消换版"}));
  expect(onSend).not.toHaveBeenCalled();
  ask.mock.calls[0][0].onConfirm();
  expect(onSend).toHaveBeenCalledWith("organize-plans/remaining/cancel",expect.objectContaining({version:2,runId:"run-a"}));
});
