// SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

import { useEffect, useMemo } from "react";
import { InfiniteData, QueryClient, QueryKey, useInfiniteQuery } from "@tanstack/react-query";
import { useAppConfig } from "@/hooks/useAppConfig";
import { useSearchAvailable } from "@/hooks/useSearchAvailable";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { useSearchImage } from "@/hooks/useSearchImage";
import { useSearchQueryParam } from "@/hooks/useSearchQueryParam";
import { CreateServiceApi, useServiceApi } from "@/hooks/useServiceApi";
import { getApiOptions } from "@/services/api";
import { AppConfig } from "@/services/appConfigService";
import {
  describeSearchError,
  hasActiveFilters,
  SearchFilters,
  searchService,
  toSearchResults,
} from "@/services/searchService";
import { Connection, useConnection } from "@/state/appStore";
import { createSearchResultListItem, SearchResultItem } from "@/state/path";
import { toUrlPathname } from "@/util/url";

/**
 * Hook that queries USD Search for the active connection's storage instance and returns
 * normalized `SearchResultItem[]` rows. Automatically fetches all pages using USD Search's
 * continuation cursor, matching folder browsing while displaying results as they arrive.
 *
 * Reads text, filters, and folder scope from the URL, and the image from navigation state.
 * When USD Search is available, text, filters, or an image enable the query;
 * folder scope alone does not start a search.
 *
 * @param endpoint - The endpoint whose connection auth/discovery info is used for the request
 * @param enabled - Whether the query should be enabled (defaults to true)
 */
export function useSearchQuery(endpoint: string, enabled = true) {
  const connection = useConnection(endpoint);
  const query = useSearchQueryParam();
  const { filters, folderScoped } = useSearchFiltersParam();
  const { image } = useSearchImage();
  const { requestTimeout, usdSearch } = useAppConfig();
  const { createServiceApi } = useServiceApi();
  const hasQuery = query.trim().length > 0 || hasActiveFilters(filters) || !!image;
  const searchAvailable = useSearchAvailable(enabled && hasQuery ? connection : undefined);
  const queryEnabled = searchAvailable && enabled && !!connection && hasQuery;
  // Resolve the scope once so the cache key and request use the same path. Empty/root folders
  // have no subpath to scope to; fully qualified folder URLs contribute only their pathname.
  const searchPath = folderScoped && connection?.currentFolder ? toUrlPathname(connection.currentFolder) : undefined;

  const result = useInfiniteQuery<
    SearchContent,
    Error,
    InfiniteData<SearchContent, string | null>,
    QueryKey,
    string | null
  >({
    queryKey: searchQueryKey(endpoint, query, filters, searchPath, image?.base64, usdSearch?.cutoffThreshold),
    queryFn: async ({ pageParam }) => {
      return fetchSearchContent(
        connection,
        query,
        filters,
        searchPath,
        pageParam,
        { requestTimeout, usdSearch },
        createServiceApi,
        image?.base64
      );
    },
    initialPageParam: null,
    getNextPageParam: (lastPage) => (lastPage.hasMore ? (lastPage.nextCursor ?? null) : null),
    enabled: queryEnabled,
    staleTime: 0,
    refetchOnWindowFocus: false,
  });

  useEffect(() => {
    if (queryEnabled && result.isSuccess && result.hasNextPage) {
      void result.fetchNextPage({ cancelRefetch: false });
    }
  }, [queryEnabled, result]);

  return {
    ...result,
    errorDetails: result.isError ? describeSearchError(result.error) : null,
  };
}

export interface SearchContent {
  items: SearchResultItem[];
  nextCursor: string | null;
  hasMore: boolean;
}

export async function fetchSearchContent(
  connection: Connection,
  query: string,
  filters: SearchFilters | undefined,
  searchPath: string | undefined,
  cursor: string | null,
  config: Pick<AppConfig, "requestTimeout" | "usdSearch">,
  createServiceApi: CreateServiceApi,
  imageBase64?: string
): Promise<SearchContent> {
  const options = getApiOptions(connection, config);
  const api = await createServiceApi(connection.info.discovery, "usdsearch", options);
  if (!api) {
    throw new Error("USD Search API is not available.");
  }
  const response = await searchService(api).search(
    { text: query, filters, searchPath, imageBase64, cutoffThreshold: config.usdSearch?.cutoffThreshold },
    cursor
  );
  const items = toSearchResults(response).map(createSearchResultListItem);

  return {
    items,
    nextCursor: response.nextCursor ?? null,
    hasMore: response.hasMore,
  };
}

export function useSearchResultsData(searchContent: ReturnType<typeof useSearchQuery>): SearchResultItem[] {
  return useMemo(() => {
    return searchContent.data?.pages.flatMap((page) => page.items) ?? [];
  }, [searchContent.data]);
}

export function searchQueryKey(
  endpoint: string,
  query: string,
  filters?: SearchFilters,
  searchPath?: string,
  imageBase64?: string,
  cutoffThreshold?: number
) {
  // TanStack Query keys are compared by deep-equality, not reference, so a plain object (rather
  // than a serialized string) is fine here and keeps the key readable in devtools -- no need to
  // hand-roll stable stringification.
  // Use the image content, since restored URLs have no session-local image ID.
  return [
    ...searchQueryKeyPrefix(endpoint),
    query,
    filters ?? {},
    searchPath ?? null,
    imageBase64 ?? null,
    cutoffThreshold ?? null,
  ] as const;
}

// Invalidate every search variant for this endpoint, including text, filters, scope, and images.
export function invalidateSearchQueries(queryClient: QueryClient, endpoint: string) {
  return queryClient.invalidateQueries({ queryKey: searchQueryKeyPrefix(endpoint) });
}

function searchQueryKeyPrefix(endpoint: string) {
  return [endpoint, "usd-search"] as const;
}
