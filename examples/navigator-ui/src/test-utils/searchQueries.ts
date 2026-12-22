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

import { InfiniteData, QueryClient } from "@tanstack/react-query";
import { SearchContent, searchQueryKey } from "@/hooks/useSearchQuery";
import { createSearchResultListItem } from "@/state/path";

/**
 * Populates the cache with text, folder-filtered, and image searches for an endpoint, plus
 * a search on another endpoint. Mutation tests use the returned keys and data to verify that
 * affected searches are invalidated or refetched while the other endpoint's cache stays untouched.
 */
export function populateSearchCacheForInvalidationTests(queryClient: QueryClient, endpoint: string) {
  const searchKeys = [
    searchQueryKey(endpoint, "asset"),
    searchQueryKey(endpoint, "", { fileType: "usd" }, "/folder/"),
    searchQueryKey(endpoint, "", undefined, undefined, "QUJD", 0.5),
  ];
  const otherEndpointKey = searchQueryKey("https://other-search-endpoint.example", "asset");
  const data: InfiniteData<SearchContent, string | null> = {
    pages: [
      {
        items: [createSearchResultListItem({ url: "https://storage.example/asset.usd", score: 1 })],
        nextCursor: null,
        hasMore: false,
      },
    ],
    pageParams: [null],
  };
  for (const key of [...searchKeys, otherEndpointKey]) {
    queryClient.setQueryData(key, data);
  }
  return { searchKeys, otherEndpointKey, data };
}
