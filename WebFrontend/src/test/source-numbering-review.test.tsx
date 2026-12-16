import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { SourceNumberingReview } from "../components/SourceNumberingReview";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("previews a finite range, sends only its token, and reports the matched task count", async () => {
  const writes: unknown[] = [];
  let saved = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "PUT") {
      writes.push([String(input), JSON.parse(String(init.body))]);
      saved = true;
      return Response.json({ confirmed: 3, rematched: 1, transferAuthorized: false });
    }
    return Response.json({ reviews: [], proposals: [{
      token: "opaque", releaseLabel: "Example", resourceId: "origin-resource", statementId: "statement",
      sourceSeason: 2, pairs: [12, 13, 14].map(n => ({
        sourceEpisode: n, targetSeason: 1, targetEpisode: n + 53, alreadyConfirmed: saved,
        releaseDate: "2026-07-11", airDate: "2026-07-10",
      })),
    }] });
  }));
  const client = new QueryClient({defaultOptions: {queries: { retry: false }}});
  render(<QueryClientProvider client={client}><MemoryRouter>
    <SourceNumberingReview tmdbId={21} readOnly={false} />
  </MemoryRouter></QueryClientProvider>);
  fireEvent.click(screen.getByText("来源编号核对"));
  const button = await screen.findByRole("button", {name:"确认这 3 集的编号"});
  expect(writes).toHaveLength(0);
  fireEvent.click(button);
  const dialog = await screen.findByRole("dialog", {name:"确认这段来源编号"});
  fireEvent.click(within(dialog).getByRole("button",{name:"确认编号"}));
  expect(await screen.findByText("已确认 3 集编号，更新 1 个缺集任务。未提交转存。")).toBeInTheDocument();
  expect(writes).toEqual([[ "/api/v1/resources/origin-resource/source-numbering-review", {statementId:"statement",token:"opaque"}]]);
});
