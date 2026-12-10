"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { listModelPrices, listProviderConnections } from "@/lib/api/domains/providers";

type ProviderConnectionQueryOptions = {
  connections: boolean;
  prices: boolean;
};

export function useProviderConnections(
  token: string,
  options: ProviderConnectionQueryOptions,
) {
  const queryClient = useQueryClient();
  const connectionsQuery = useQuery({
    queryKey: ["provider-connections"],
    queryFn: () => listProviderConnections(token),
    enabled: Boolean(token && options.connections),
  });
  const pricesQuery = useQuery({
    queryKey: ["model-prices"],
    queryFn: () => listModelPrices(token),
    enabled: Boolean(token && options.prices),
  });

  return {
    connections: connectionsQuery.data ?? [],
    priceQuotes: pricesQuery.data ?? [],
    loading:
      (options.connections && connectionsQuery.isLoading) ||
      (options.prices && pricesQuery.isLoading),
    error:
      (options.connections ? connectionsQuery.error : null) ??
      (options.prices ? pricesQuery.error : null),
    refreshConnections: async () => {
      await queryClient.invalidateQueries({ queryKey: ["provider-connections"] });
    },
    refreshPrices: async () => {
      await queryClient.invalidateQueries({ queryKey: ["model-prices"] });
    },
  };
}
