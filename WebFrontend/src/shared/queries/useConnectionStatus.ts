import { useQuery } from "@tanstack/react-query";
import { timedApi } from "../../api";
import type { components } from "../../generated/api";

export function useConnectionStatus({poll = false, enabled = true} = {}) {
  return useQuery({
    queryKey: ["connection-status"],
    queryFn: ({ signal }) => timedApi<components["schemas"]["ConnectionStatus"]>("/api/v1/system/connections", {signal}),
    staleTime: 10_000, enabled,
    refetchInterval: poll ? () => document.hidden ? false : 15_000 : false,
    refetchOnWindowFocus: true,
  });
}
