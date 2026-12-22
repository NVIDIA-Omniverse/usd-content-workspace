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

import { useMemo, useState } from "react";
import { IconFilter } from "@tabler/icons-react";
import { ActionIcon, Indicator, Popover, Tooltip } from "@mantine/core";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { getUserEmail } from "@/services/auth";
import { hasActiveFilters, SearchFilters } from "@/services/searchService";
import { Connection } from "@/state/appStore";
import { SearchFiltersPanel } from "./SearchFiltersPanel";

export interface SearchFiltersPopoverProps {
  connection: Connection;
}

export function SearchFiltersPopover({ connection }: SearchFiltersPopoverProps) {
  const { filters, folderScoped, setFilters } = useSearchFiltersParam();
  const [filtersOpen, setFiltersOpen] = useState(false);
  // A quick reopen can reuse the dropdown during Mantine's exit transition.
  // Remount the panel on every open to discard any unapplied draft.
  const [filtersOpenKey, setFiltersOpenKey] = useState(0);
  const currentUserEmail = useMemo(() => {
    const idToken = connection.info.auth?.idToken;
    return idToken ? getUserEmail(idToken) : undefined;
  }, [connection]);

  function handleFiltersOpenChange(open: boolean) {
    setFiltersOpen(open);
    if (open) {
      setFiltersOpenKey((key) => key + 1);
    }
  }

  function handleApplyFilters(nextFilters: SearchFilters) {
    setFilters(nextFilters, folderScoped);
    setFiltersOpen(false);
  }

  return (
    <Popover opened={filtersOpen} onChange={handleFiltersOpenChange} position="bottom-end" withArrow shadow="md">
      <Popover.Target>
        <Indicator disabled={!hasActiveFilters(filters)} size={8} offset={4}>
          <Tooltip
            events={{ hover: true, focus: true, touch: false }}
            label="Search filters"
            position="bottom"
            withArrow
          >
            <ActionIcon
              aria-label="Search filters"
              variant={filtersOpen ? "filled" : "default"}
              onClick={() => handleFiltersOpenChange(!filtersOpen)}
            >
              <IconFilter size={16} />
            </ActionIcon>
          </Tooltip>
        </Indicator>
      </Popover.Target>
      <Popover.Dropdown>
        <SearchFiltersPanel
          key={filtersOpenKey}
          currentUserEmail={currentUserEmail}
          filters={filters}
          onApply={handleApplyFilters}
          onClose={() => setFiltersOpen(false)}
        />
      </Popover.Dropdown>
    </Popover>
  );
}
