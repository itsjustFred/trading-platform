import {
  useMutation,
  useQuery,
  useQueryClient,
  type UseQueryOptions,
} from "@tanstack/react-query";

import {
  getBacktestsAll,
  getLivePositions,
  getLiveQuote,
  getLiveSignalLog,
  getLiveSignalRejections,
  getOptimizations,
  getServiceLogs,
  getServices,
  getStrategies,
  getStrategyDetail,
  getSymbols,
  updateServiceStatus,
} from "./client";
import { BACKTEST_METADATA_QUERY_KEY } from "./queryKeys";
import type {
  BacktestMetadataItem,
  LivePositionsResponse,
  LiveQuoteResponse,
  LiveSignalLogResponse,
  LiveSignalRejectionsResponse,
  LogContent,
  OptimizationSummary,
  Service,
  ServiceStatus,
  ServiceType,
  StrategyDetail,
  StrategyMeta,
} from "./types";

type SymbolsResponse = {
  symbols: string[];
  categories: Record<string, string[]>;
};

export function useStrategies(
  options?: Omit<UseQueryOptions<StrategyMeta[], Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["strategies"],
    queryFn: getStrategies,
    staleTime: 300_000,
    ...options,
  });
}

export function useStrategyDetail(
  name: string,
  options?: Omit<UseQueryOptions<StrategyDetail, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["strategy-detail", name],
    queryFn: () => getStrategyDetail(name),
    enabled: Boolean(name) && (options?.enabled ?? true),
    staleTime: 60_000,
    ...options,
  });
}

export function useSymbols(
  options?: Omit<UseQueryOptions<SymbolsResponse, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["symbols"],
    queryFn: getSymbols,
    staleTime: 60_000,
    ...options,
  });
}

export function useLiveQuotes(
  symbol: string,
  options?: Omit<UseQueryOptions<LiveQuoteResponse, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["live-quotes", symbol],
    queryFn: () => getLiveQuote(symbol),
    enabled: Boolean(symbol) && (options?.enabled ?? true),
    refetchInterval: 30_000,
    staleTime: 30_000,
    ...options,
  });
}

export function useLivePositions(
  accountId: string,
  options?: Omit<UseQueryOptions<LivePositionsResponse, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["live-positions", accountId],
    queryFn: () => getLivePositions(accountId),
    enabled: Boolean(accountId) && (options?.enabled ?? true),
    refetchInterval: 30_000,
    staleTime: 30_000,
    ...options,
  });
}

export function useLiveSignalLog(
  accountId: string,
  limit = 200,
  options?: Omit<UseQueryOptions<LiveSignalLogResponse, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["live-signal-log", accountId, limit],
    queryFn: () => getLiveSignalLog(accountId, limit),
    enabled: Boolean(accountId) && (options?.enabled ?? true),
    refetchInterval: 30_000,
    staleTime: 30_000,
    ...options,
  });
}

export function useLiveSignalRejections(
  accountId: string,
  limit = 100,
  options?: Omit<UseQueryOptions<LiveSignalRejectionsResponse, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["live-signal-rejections", accountId, limit],
    queryFn: () => getLiveSignalRejections(accountId, limit),
    enabled: Boolean(accountId) && (options?.enabled ?? true),
    refetchInterval: 30_000,
    staleTime: 30_000,
    ...options,
  });
}

export function useServices(
  type?: ServiceType,
  options?: Omit<UseQueryOptions<Service[], Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["services", type ?? "all"],
    queryFn: () => getServices(type),
    staleTime: 30_000,
    ...options,
  });
}

export function useServiceLogs(
  serviceId: string,
  lines = 200,
  options?: Omit<UseQueryOptions<LogContent, Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["service-logs", serviceId, lines],
    queryFn: () => getServiceLogs(serviceId, lines),
    enabled: Boolean(serviceId) && (options?.enabled ?? true),
    refetchInterval: 30_000,
    staleTime: 30_000,
    ...options,
  });
}

export function useUpdateServiceStatus() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ serviceId, status }: { serviceId: string; status: ServiceStatus }) =>
      updateServiceStatus(serviceId, status),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ["services"] });
    },
  });
}

/** Unpaged backtest metadata with measured metrics; the strategy detail enriches from it. */
export function useBacktestsAll(
  options?: Omit<UseQueryOptions<BacktestMetadataItem[], Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: BACKTEST_METADATA_QUERY_KEY,
    queryFn: () => getBacktestsAll(),
    ...options,
  });
}

export function useOptimizations(
  options?: Omit<UseQueryOptions<OptimizationSummary[], Error>, "queryKey" | "queryFn">,
) {
  return useQuery({
    queryKey: ["optimizations"],
    queryFn: getOptimizations,
    staleTime: 300_000,
    ...options,
  });
}
