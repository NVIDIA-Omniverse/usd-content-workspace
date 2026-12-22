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

import { useCallback, useMemo } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { DateField, SearchFilters, SizeComparator } from "@/services/searchService";

// URL search params the structured search filters are stored in, e.g.
// `?query=astronaut&fileType=usd*&createdBy=alice&scope=folder`. Kept on the existing
// `/:endpoint/path/:path` route, alongside `query` (see useSearchQueryParam), for the same
// reason: the URL is the sole source of truth for text and filters, so reload/back-navigation/shared
// links all reflect the right filters with no separate app-state copy to keep in sync.
const FILE_NAME_PARAM = "fileName";
const FILE_TYPE_PARAM = "fileType";
const SIZE_COMPARATOR_PARAM = "sizeComparator";
const SIZE_VALUE_PARAM = "sizeValue";
const DATE_FIELD_PARAM = "dateField";
const DATE_START_PARAM = "dateStart";
const DATE_END_PARAM = "dateEnd";
const CREATED_BY_PARAM = "createdBy";
const MODIFIED_BY_PARAM = "modifiedBy";
const TAGS_PARAM = "tags";
const SCOPE_PARAM = "scope";
const SCOPE_FOLDER_VALUE = "folder";

// Compact wire values for sizeComparator, distinct from SearchFilters' own "greaterThan"/"lessThan"
// so the URL stays short; malformed/unknown values are treated as absent, not an error.
const SIZE_COMPARATOR_WIRE_VALUES: Record<string, SizeComparator> = { gt: "greaterThan", lt: "lessThan" };
const SIZE_COMPARATOR_TO_WIRE: Record<SizeComparator, string> = { greaterThan: "gt", lessThan: "lt" };
const DATE_FIELD_VALUES: DateField[] = ["created", "modified"];

export interface SearchFiltersParam {
  filters: SearchFilters;
  /** Whether the search is scoped to the current folder (`search_path`) rather than global. */
  folderScoped: boolean;
  setFilters: (filters: SearchFilters, folderScoped: boolean) => void;
  clearFilters: () => void;
}

/**
 * Reads/writes the active structured search filters from/to the URL, mirroring how
 * `useSearchQueryParam` treats the free-text `query` param. Malformed or incomplete param
 * combinations (e.g. a size value with no comparator) are parsed defensively -- absent for that
 * filter rather than thrown -- since a user can hand-edit the URL.
 */
export function useSearchFiltersParam(): SearchFiltersParam {
  const [searchParams, setSearchParams] = useSearchParams();
  const { state } = useLocation();

  const filters = useMemo(() => parseFilters(searchParams), [searchParams]);
  const folderScoped = searchParams.get(SCOPE_PARAM) === SCOPE_FOLDER_VALUE;

  const setFilters = useCallback(
    (nextFilters: SearchFilters, nextFolderScoped: boolean) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          writeFilters(next, nextFilters, nextFolderScoped);
          return next;
        },
        { state }
      );
    },
    [setSearchParams, state]
  );

  const clearFilters = useCallback(() => {
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        writeFilters(next, {}, false);
        return next;
      },
      { state }
    );
  }, [setSearchParams, state]);

  return { filters, folderScoped, setFilters, clearFilters };
}

function parseFilters(searchParams: URLSearchParams): SearchFilters {
  const filters: SearchFilters = {};

  const fileName = searchParams.get(FILE_NAME_PARAM);
  if (fileName) {
    filters.fileName = fileName;
  }

  const fileType = searchParams.get(FILE_TYPE_PARAM);
  if (fileType) {
    filters.fileType = fileType;
  }

  const sizeValue = searchParams.get(SIZE_VALUE_PARAM);
  if (sizeValue) {
    filters.sizeValue = sizeValue;
    const sizeComparatorWire = searchParams.get(SIZE_COMPARATOR_PARAM);
    // `Object.hasOwn`, not `in` -- `in` also matches inherited Object.prototype keys (e.g.
    // "constructor", "toString"), which would otherwise let a hand-edited
    // `?sizeComparator=constructor` resolve to the Object constructor function instead of being
    // treated as an unrecognized value.
    if (sizeComparatorWire && Object.hasOwn(SIZE_COMPARATOR_WIRE_VALUES, sizeComparatorWire)) {
      filters.sizeComparator = SIZE_COMPARATOR_WIRE_VALUES[sizeComparatorWire];
    }
  }

  const dateStart = searchParams.get(DATE_START_PARAM);
  const dateEnd = searchParams.get(DATE_END_PARAM);
  if (dateStart || dateEnd) {
    if (dateStart) {
      filters.dateStart = dateStart;
    }
    if (dateEnd) {
      filters.dateEnd = dateEnd;
    }
    const dateField = searchParams.get(DATE_FIELD_PARAM);
    if (dateField && DATE_FIELD_VALUES.includes(dateField as DateField)) {
      filters.dateField = dateField as DateField;
    }
  }

  const createdBy = searchParams.get(CREATED_BY_PARAM);
  if (createdBy) {
    filters.createdBy = createdBy;
  }

  const modifiedBy = searchParams.get(MODIFIED_BY_PARAM);
  if (modifiedBy) {
    filters.modifiedBy = modifiedBy;
  }

  const tags = searchParams.get(TAGS_PARAM);
  if (tags) {
    // Each tag is percent-encoded individually before being comma-joined (see writeFilters), so a
    // literal comma inside a tag round-trips correctly instead of being split into two tags.
    const tagList = tags
      .split(",")
      .map((tag) => safeDecodeURIComponent(tag.trim()))
      .filter(Boolean);
    if (tagList.length > 0) {
      filters.tags = tagList;
    }
  }

  return filters;
}

function writeFilters(params: URLSearchParams, filters: SearchFilters, folderScoped: boolean): void {
  setOrDelete(params, FILE_NAME_PARAM, filters.fileName);
  setOrDelete(params, FILE_TYPE_PARAM, filters.fileType);
  setOrDelete(params, SIZE_VALUE_PARAM, filters.sizeValue);
  // Only write sizeComparator when the caller actually set one -- defaulting an absent comparator
  // to "greaterThan" here (rather than leaving it for buildSearchBody/the UI to default) would make
  // setFilters -> parseFilters add a key that wasn't in the original filters object.
  setOrDelete(
    params,
    SIZE_COMPARATOR_PARAM,
    filters.sizeValue && filters.sizeComparator ? SIZE_COMPARATOR_TO_WIRE[filters.sizeComparator] : undefined
  );
  setOrDelete(params, DATE_START_PARAM, filters.dateStart);
  setOrDelete(params, DATE_END_PARAM, filters.dateEnd);
  setOrDelete(params, DATE_FIELD_PARAM, filters.dateStart || filters.dateEnd ? filters.dateField : undefined);
  setOrDelete(params, CREATED_BY_PARAM, filters.createdBy);
  setOrDelete(params, MODIFIED_BY_PARAM, filters.modifiedBy);
  // Percent-encode each tag before joining with a raw comma, so a tag containing a literal comma
  // (e.g. "foo,bar") survives the round trip instead of being split into two tags on parse.
  setOrDelete(
    params,
    TAGS_PARAM,
    filters.tags && filters.tags.length > 0 ? filters.tags.map((tag) => encodeURIComponent(tag)).join(",") : undefined
  );
  setOrDelete(params, SCOPE_PARAM, folderScoped ? SCOPE_FOLDER_VALUE : undefined);
}

function setOrDelete(params: URLSearchParams, key: string, value: string | undefined): void {
  if (value) {
    params.set(key, value);
  } else {
    params.delete(key);
  }
}

/** decodeURIComponent, tolerant of malformed percent-encoding from a hand-edited URL -- falls back to the raw value instead of throwing. */
function safeDecodeURIComponent(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}
