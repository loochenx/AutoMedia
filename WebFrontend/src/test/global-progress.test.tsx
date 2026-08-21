import { QueryClient, QueryClientProvider, useQuery } from "@tanstack/react-query";
import { act, cleanup, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GlobalProgress } from "../components/GlobalProgress";

function Pending({ name }: { name: string }) {
  useQuery({ queryKey: [name], queryFn: () => new Promise(() => {}) });
  return null;
}

function renderWith(client: QueryClient, probe: ReactNode) {
  return render(
    <QueryClientProvider client={client}>
      <GlobalProgress />
      {probe}
    </QueryClientProvider>,
  );
}

function client() {
  return new QueryClient({ defaultOptions: { queries: { retry: false } } });
}

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("全局进度条", () => {
  it("请求拖过 250ms 才出现，之前不闪一下", async () => {
    renderWith(client(), <Pending name="slow" />);
    // 查询要先把「我在取数」这件事播报出去，倒计时才从这一刻起算。
    await act(async () => void (await vi.advanceTimersByTimeAsync(240)));
    expect(screen.queryByRole("progressbar")).toBeNull();

    await act(async () => void (await vi.advanceTimersByTimeAsync(260)));
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
  });

  it("已经有数据的后台轮询不点亮它", async () => {
    // 任务中心每 3 秒轮询一次；按「有请求就亮」来做，这条进度条会一直亮着，
    // 也就不再说明任何事情。
    const queryClient = client();
    queryClient.setQueryData(["polled"], { items: [] });
    renderWith(queryClient, <Pending name="polled" />);

    await act(async () => void (await vi.advanceTimersByTimeAsync(600)));
    expect(screen.queryByRole("progressbar")).toBeNull();
  });
});
