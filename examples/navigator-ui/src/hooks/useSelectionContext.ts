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

import { useEffect } from "react";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { useSearchImage } from "@/hooks/useSearchImage";
import { useSearchQueryParam } from "@/hooks/useSearchQueryParam";
import { hasActiveFilters } from "@/services/searchService";
import { Connection, useAppStore } from "@/state/appStore";
import { toUrlPathname } from "@/util/url";

/** Reports URL-driven browsing changes to the store, which owns selection invalidation. */
export function useSelectionContext(connection: Connection | null, searchAvailable: boolean) {
  const query = useSearchQueryParam();
  const { filters, folderScoped } = useSearchFiltersParam();
  const { image } = useSearchImage();
  const setSelectionContext = useAppStore((state) => state.setSelectionContext);

  // Folder scope alone does not activate search, and unavailable search leaves folder browsing active.
  const isSearchActive = !!connection && searchAvailable && (!!query.trim() || hasActiveFilters(filters) || !!image);
  const endpoint = connection?.endpoint;
  const folder = connection?.currentFolder ?? "";
  // Compare criteria by value. Global searches are independent of the current folder.
  const key = JSON.stringify(
    isSearchActive
      ? ["search", query, filters, folderScoped, folderScoped ? toUrlPathname(folder) : null, image?.base64 ?? null]
      : ["folder", folder]
  );

  useEffect(() => {
    setSelectionContext(endpoint === undefined ? null : { endpoint, key });
  }, [endpoint, key, setSelectionContext]);

  return { isSearchActive };
}
