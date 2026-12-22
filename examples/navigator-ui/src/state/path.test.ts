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

import { describe, expect, it } from "vitest";
import { SearchResult } from "@/services/searchService";
import { formatDate } from "@/util/date";
import { createSearchResultListItem, PathType } from "./path";

describe("createSearchResultListItem", () => {
  it("maps a fully-populated search result to a SearchResultItem row", () => {
    const result: SearchResult = {
      url: "omniverse://server/bucket/folder/asset.usd",
      score: 0.87,
      metadata: {
        created: "2024-01-01T00:00:00Z",
        createdBy: "alice",
        modified: "2024-02-01T00:00:00Z",
        modifiedBy: "bob",
        size: 2048,
        etag: "etag-1",
      },
      image: "base64image",
    };

    const item = createSearchResultListItem(result);

    expect(item.type).toBe(PathType.File);
    expect(item.isFolderLike).toBe(false);
    expect(item.name).toBe("asset.usd");
    expect(item.location).toBe("/bucket/folder/");
    expect(item.resourceAddress).toBe(result.url);
    expect(item.resourceIdentity).toBeUndefined();
    expect(item.score).toBe(0.87);
    expect(item.bytes).toBe(2048);
    expect(item.size).toBe("2 KiB");
    expect(item.modified).toBe(formatDate(result.metadata!.modified!));
    expect(item.displayedType).toBe("USD");
  });

  it("handles a search result with no metadata gracefully", () => {
    const result: SearchResult = {
      url: "omniverse://server/bucket/asset.usd",
      score: 0.5,
    };

    const item = createSearchResultListItem(result);

    expect(item.type).toBe(PathType.File);
    expect(item.name).toBe("asset.usd");
    expect(item.location).toBe("/bucket/");
    expect(item.bytes).toBe(0);
    expect(item.size).toBe("");
    expect(item.modified).toBe("");
    expect(item.score).toBe(0.5);
  });

  it("uses only the parent path for location, not the blob storage scheme/host", () => {
    const result: SearchResult = {
      url: "https://ovc2sevan.blob.core.windows.net/ovc2sevan/fidot/migration-upload/sbx-1/Projects/mipgencache/astronaut_04_bootsS_BaseColor_1_1_1628008921_14619189.ovtex.2",
      score: 16.5,
    };

    const item = createSearchResultListItem(result);

    expect(item.location).toBe("/ovc2sevan/fidot/migration-upload/sbx-1/Projects/mipgencache/");
    // Keep the full resource address for opening the asset and resolving its storage identity.
    expect(item.resourceAddress).toBe(result.url);
  });

  it("does not throw when the URL has no parent path (bare scheme://host, no path segments)", () => {
    const result: SearchResult = {
      url: "omniverse://asset.usd",
      score: 1,
    };

    expect(() => createSearchResultListItem(result)).not.toThrow();
    expect(createSearchResultListItem(result).location).toBe("/");
  });

  it("handles a search result with null metadata fields gracefully", () => {
    const result: SearchResult = {
      url: "omniverse://server/bucket/asset.usd",
      score: 0.5,
      metadata: {
        size: null,
        modified: null,
      },
      image: null,
    };

    const item = createSearchResultListItem(result);

    expect(item.bytes).toBe(0);
    expect(item.size).toBe("");
    expect(item.modified).toBe("");
  });
});
