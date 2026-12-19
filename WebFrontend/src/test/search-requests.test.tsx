import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, expect, it, vi } from 'vitest';
import { ResourcesPage } from '../features/resources/pages/ResourcesPage';
let client: QueryClient;
afterEach(() => { cleanup(); client.clear(); vi.useRealTimers(); vi.unstubAllGlobals(); });
it('连续输入合并为一次查询，新搜索中止旧请求', async () => {
  const response = (body: object) => new Response(JSON.stringify(body), { headers: { 'Content-Type': 'application/json' } });
  let previous: AbortSignal | undefined;
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    if (String(input).includes('query=abc&')) {
      previous = init?.signal as AbortSignal;
      return new Promise<Response>((_resolve, reject) => previous!.addEventListener('abort', () => reject(new DOMException('abort', 'AbortError')), { once: true }));
    }
    return Promise.resolve(response(String(input).startsWith('/api/v1/resources?') ? { items: [], total: 0 } : {}));
  });
  vi.stubGlobal('fetch', fetchMock);
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><MemoryRouter><ResourcesPage /></MemoryRouter></QueryClientProvider>);
  const search = await screen.findByLabelText('标题或分享链接');
  vi.useFakeTimers();
  for (const value of ['a', 'ab', 'abc']) fireEvent.change(search, { target: { value } });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(fetchMock.mock.calls.filter(([url]) => String(url).includes('query=abc&'))).toHaveLength(1);
  expect(fetchMock.mock.calls.some(([url]) => /query=(a|ab)&/.test(String(url)))).toBe(false);
  expect(previous?.aborted).toBe(false);
  fireEvent.change(search, { target: { value: 'abcd' } });
  await act(async () => { await vi.advanceTimersByTimeAsync(300); });
  expect(previous?.aborted).toBe(true);
});
