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

import { useSearchParams } from "react-router-dom";

// The URL search param USD Search's query text is stored in, e.g.
// `/<endpoint>/path/<folder>?query=astronaut`. Kept as a query param on the existing
// `/:endpoint/path/:path` route (rather than a dedicated `/search` route) so the current
// folder/tree selection survives searching, reloading, or sharing the link.
export const SEARCH_QUERY_PARAM = "query";

/**
 * Reads the active USD Search query from the URL. The URL is the sole source of truth for
 * query text -- there is no separate app-state copy to keep in sync, so navigating (back
 * button, a shared link, a page reload) always reflects the right search.
 */
export function useSearchQueryParam(): string {
  const [searchParams] = useSearchParams();
  return searchParams.get(SEARCH_QUERY_PARAM) ?? "";
}
