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

import { ReactNode } from "react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { act, renderHook } from "@/test-utils";

function wrapper(initialEntries?: string[]) {
  return ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
  );
}

describe("useSearchFiltersParam", () => {
  it("returns no filters and global scope when no filter params are present", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper() });

    expect(result.current.filters).toEqual({});
    expect(result.current.folderScoped).toBe(false);
  });

  it("parses a fully-populated set of filter params from the URL", () => {
    const search =
      "?fileName=astronaut*&fileType=usd*&sizeValue=10MB&sizeComparator=gt" +
      "&dateField=modified&dateStart=2024-01-01&dateEnd=2024-06-01" +
      "&createdBy=alice&modifiedBy=bob&tags=red,vehicle&scope=folder";

    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper([`/test/path${search}`]) });

    expect(result.current.filters).toEqual({
      fileName: "astronaut*",
      fileType: "usd*",
      sizeValue: "10MB",
      sizeComparator: "greaterThan",
      dateField: "modified",
      dateStart: "2024-01-01",
      dateEnd: "2024-06-01",
      createdBy: "alice",
      modifiedBy: "bob",
      tags: ["red", "vehicle"],
    });
    expect(result.current.folderScoped).toBe(true);
  });

  it("treats an unknown sizeComparator value as absent, defaulting elsewhere to greaterThan", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?sizeValue=10MB&sizeComparator=bogus"]),
    });

    expect(result.current.filters.sizeValue).toBe("10MB");
    expect(result.current.filters.sizeComparator).toBeUndefined();
  });

  it("treats an inherited Object.prototype key as an unknown sizeComparator, not a real value", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?sizeValue=10MB&sizeComparator=constructor"]),
    });

    expect(result.current.filters.sizeValue).toBe("10MB");
    expect(result.current.filters.sizeComparator).toBeUndefined();
  });

  it("treats an unknown dateField value as absent", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?dateStart=2024-01-01&dateField=bogus"]),
    });

    expect(result.current.filters.dateStart).toBe("2024-01-01");
    expect(result.current.filters.dateField).toBeUndefined();
  });

  it("ignores sizeComparator when no sizeValue is present", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?sizeComparator=gt"]),
    });

    expect(result.current.filters.sizeValue).toBeUndefined();
    expect(result.current.filters.sizeComparator).toBeUndefined();
  });

  it("ignores an empty tags param", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?tags="]),
    });

    expect(result.current.filters.tags).toBeUndefined();
  });

  it("scope=folder is the only value that sets folderScoped", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), {
      wrapper: wrapper(["/test/path?scope=bogus"]),
    });

    expect(result.current.folderScoped).toBe(false);
  });

  it("writes filters and folder scope to the URL via setFilters", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper() });

    act(() => {
      result.current.setFilters({ fileType: "usd*", tags: ["red", "vehicle"] }, true);
    });

    expect(result.current.filters).toEqual({ fileType: "usd*", tags: ["red", "vehicle"] });
    expect(result.current.folderScoped).toBe(true);
  });

  it("round-trips a tag containing a literal comma without splitting it into two tags", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper() });

    act(() => {
      result.current.setFilters({ tags: ["foo,bar", "baz"] }, false);
    });

    expect(result.current.filters.tags).toEqual(["foo,bar", "baz"]);
  });

  it("round-trips a sizeValue with no sizeComparator without inventing a default", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper() });

    act(() => {
      result.current.setFilters({ sizeValue: "10MB" }, false);
    });

    expect(result.current.filters).toEqual({ sizeValue: "10MB" });
    expect(result.current.filters.sizeComparator).toBeUndefined();
  });

  it("round-trips an explicit sizeComparator alongside sizeValue", () => {
    const { result } = renderHook(() => useSearchFiltersParam(), { wrapper: wrapper() });

    act(() => {
      result.current.setFilters({ sizeValue: "10MB", sizeComparator: "lessThan" }, false);
    });

    expect(result.current.filters).toEqual({ sizeValue: "10MB", sizeComparator: "lessThan" });
  });

  it("clearFilters removes all filter params and folder scope, leaving other params intact", () => {
    const { result } = renderHook(
      () => ({ searchFilters: useSearchFiltersParam(), searchParams: useSearchParams()[0] }),
      { wrapper: wrapper(["/test/path?query=asset&fileType=usd*&scope=folder"]) }
    );

    expect(result.current.searchFilters.filters.fileType).toBe("usd*");

    act(() => {
      result.current.searchFilters.clearFilters();
    });

    expect(result.current.searchFilters.filters).toEqual({});
    expect(result.current.searchFilters.folderScoped).toBe(false);
    expect(result.current.searchParams.get("query")).toBe("asset");
  });
});
