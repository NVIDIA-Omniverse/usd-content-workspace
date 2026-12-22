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

import { describe, expect, it, vi } from "vitest";
import {
  buildSearchBody,
  describeSearchError,
  hasActiveFilters,
  SearchFilters,
  searchService,
  toSearchResults,
} from "@/services/searchService";
import { createTestHttpError } from "@/test-utils/msw";
import type { ApiInstance } from "./api";

describe("searchService", () => {
  const mockPost = vi.fn();
  const mockApi: ApiInstance = {
    post: mockPost,
  } as unknown as ApiInstance;

  beforeEach(() => {
    mockPost.mockReset();
  });

  describe("error descriptions", () => {
    it.each([500, 503])("describes HTTP %s as temporarily unavailable", (status) => {
      expect(describeSearchError(createTestHttpError({ status }))).toEqual({
        reason: "unavailable",
        title: "Search is temporarily unavailable",
        message: "USD Search couldn't process this query right now. Try again in a few minutes.",
      });
    });

    it.each([400, 404])("preserves HTTP %s details without treating it as temporary unavailability", (status) => {
      const error = createTestHttpError({ status });

      expect(describeSearchError(error)).toEqual({
        reason: "failed",
        title: "Failed to search",
        message: `${error.name}: ${error.message}`,
      });
    });

    it.each([new Error("Connection lost"), "Stream closed"])("describes non-HTTP failures: %s", (error) => {
      expect(describeSearchError(error)).toEqual({
        reason: "failed",
        title: "Failed to search",
        message: String(error),
      });
    });
  });

  describe("search", () => {
    it("sends hybrid_text_query alongside a siglip2-embedding vector_queries leg", async () => {
      mockPost.mockResolvedValueOnce({
        json: () => Promise.resolve({ hits: [], next_cursor: null, has_more: false }),
      });

      const service = searchService(mockApi);
      await service.search({ text: "red car" }, null);

      expect(mockPost).toHaveBeenCalledWith("search_hybrid", {
        json: {
          hybrid_text_query: "red car",
          vector_queries: [{ field_name: "siglip2-embedding.embedding", query_type: "text", query: "red car" }],
          scoring_config: {
            rrf_config: { rank_constant: 60, query_rank_constants: {} },
            vector_text_expansion: { enabled: false },
            vector_fields: {
              "siglip2-embedding.embedding": {
                enabled: true,
                weight: 1,
                field_name: "siglip2-embedding.embedding",
                dimension: 1536,
              },
            },
          },
          embedding_knn_search_method: "exact",
          cutoff_threshold: 1.1432,
          return_images: false,
          return_metadata: true,
        },
      });
    });

    it("passes a cursor when paging", async () => {
      mockPost.mockResolvedValueOnce({
        json: () => Promise.resolve({ hits: [], next_cursor: null, has_more: false }),
      });

      const service = searchService(mockApi);
      await service.search({ text: "red car" }, "cursor-1");

      expect(mockPost).toHaveBeenCalledWith(
        "search_hybrid",
        expect.objectContaining({ json: expect.objectContaining({ cursor: "cursor-1" }) })
      );
    });

    it("parses a full response with hits and metadata", async () => {
      mockPost.mockResolvedValueOnce({
        json: () =>
          Promise.resolve({
            hits: [
              {
                score: 0.87,
                source: {
                  url: "omniverse://server/bucket/folder/asset.usd",
                  name: "asset.usd",
                  path: "omniverse://server/bucket/folder",
                  created: "2024-01-01T00:00:00Z",
                  created_by: "alice",
                  modified: "2024-02-01T00:00:00Z",
                  modified_by: "bob",
                  size: 2048,
                  etag: "etag-1",
                  image: "base64image",
                },
              },
            ],
            next_cursor: "cursor-2",
            has_more: true,
          }),
      });

      const service = searchService(mockApi);
      const result = await service.search({ text: "asset" }, null);

      expect(result.hasMore).toBe(true);
      expect(result.nextCursor).toBe("cursor-2");
      expect(result.hits).toHaveLength(1);
      expect(result.hits[0].score).toBe(0.87);
      expect(result.hits[0].source).toEqual(
        expect.objectContaining({
          url: "omniverse://server/bucket/folder/asset.usd",
          size: 2048,
          modified: "2024-02-01T00:00:00Z",
          image: "base64image",
        })
      );
    });

    it("tolerates hits with missing/null optional metadata fields", async () => {
      mockPost.mockResolvedValueOnce({
        json: () =>
          Promise.resolve({
            hits: [
              {
                score: 0.5,
                source: {
                  url: "omniverse://server/bucket/asset2.usd",
                  size: null,
                  modified: null,
                  image: null,
                },
              },
            ],
            has_more: false,
          }),
      });

      const service = searchService(mockApi);
      const result = await service.search({ text: "asset" }, null);

      expect(result.hits).toHaveLength(1);
      expect(result.hits[0].source?.size).toBeNull();
      expect(result.hits[0].source?.image).toBeNull();
      expect(result.nextCursor).toBeUndefined();
    });

    it("parses this deployment's actual wire shape (base_key/modified_timestamp, no url field)", async () => {
      mockPost.mockResolvedValueOnce({
        json: () =>
          Promise.resolve({
            hits: [
              {
                score: 18.77,
                source: {
                  ext: "usd",
                  path: "fidot/migration-upload/sbx-1/Users/brianh%40nvidia.com/Astronaut/Astronaut.usd",
                  size: 28560591,
                  name: "Astronaut.usd",
                  base_key:
                    "https://ovc2sevan.blob.core.windows.net/ovc2sevan/fidot/migration-upload/sbx-1/Astronaut.usd",
                  on_mount: false,
                  modified_timestamp: "2026-05-07T17:44:58",
                },
              },
            ],
            has_more: true,
          }),
      });

      const service = searchService(mockApi);
      const result = await service.search({ text: "astronaut" }, null);

      expect(result.hits[0].source).toEqual(
        expect.objectContaining({
          baseKey: "https://ovc2sevan.blob.core.windows.net/ovc2sevan/fidot/migration-upload/sbx-1/Astronaut.usd",
          modifiedTimestamp: "2026-05-07T17:44:58",
        })
      );
    });

    it("defaults hits to an empty array and has_more to false when omitted", async () => {
      mockPost.mockResolvedValueOnce({
        json: () => Promise.resolve({}),
      });

      const service = searchService(mockApi);
      const result = await service.search({ text: "asset" }, null);

      expect(result.hits).toEqual([]);
      expect(result.hasMore).toBe(false);
    });
  });

  describe("toSearchResults", () => {
    it("flattens hits into flat SearchResult objects", () => {
      const results = toSearchResults({
        hits: [
          {
            score: 0.9,
            source: {
              url: "omniverse://server/asset.usd",
              size: 100,
              modified: "2024-01-01T00:00:00Z",
              createdBy: "alice",
              modifiedBy: "bob",
              created: "2023-01-01T00:00:00Z",
              etag: "etag",
              image: "img",
            },
          },
        ],
        hasMore: false,
      });

      expect(results).toEqual([
        {
          url: "omniverse://server/asset.usd",
          score: 0.9,
          metadata: {
            created: "2023-01-01T00:00:00Z",
            createdBy: "alice",
            modified: "2024-01-01T00:00:00Z",
            modifiedBy: "bob",
            size: 100,
            etag: "etag",
          },
          image: "img",
        },
      ]);
    });

    it("drops hits with no source url", () => {
      const results = toSearchResults({
        hits: [{ score: 0.9, source: null }, { score: 0.5 }],
        hasMore: false,
      });

      expect(results).toEqual([]);
    });

    it("resolves the URL from baseKey, and modified from modifiedTimestamp, when url/modified are absent", () => {
      // This is the actual wire shape this deployment returns -- no `url`/`modified` fields at
      // all (contrary to the OpenAPI spec), just `baseKey`/`modifiedTimestamp`. Regression test
      // for the "No results found" bug: every hit was silently dropped because `source.url` was
      // always undefined.
      const results = toSearchResults({
        hits: [
          {
            score: 18.77,
            source: {
              baseKey: "https://ovc2sevan.blob.core.windows.net/ovc2sevan/Astronaut.usd",
              path: "fidot/migration-upload/sbx-1/Astronaut.usd",
              size: 28560591,
              modifiedTimestamp: "2026-05-07T17:44:58",
            },
          },
        ],
        hasMore: false,
      });

      expect(results).toEqual([
        {
          url: "https://ovc2sevan.blob.core.windows.net/ovc2sevan/Astronaut.usd",
          score: 18.77,
          metadata: {
            created: undefined,
            createdBy: undefined,
            modified: "2026-05-07T17:44:58",
            modifiedBy: undefined,
            size: 28560591,
            etag: undefined,
          },
          image: undefined,
        },
      ]);
    });

    it("prefers asset URLs over a shared folder path when baseKey is absent", () => {
      const results = toSearchResults({
        hits: ["first.usd", "second.usd"].map((name) => ({
          score: 1,
          source: { url: `omniverse://server/folder/${name}`, path: "omniverse://server/folder" },
        })),
        hasMore: false,
      });

      expect(results.map((result) => result.url)).toEqual([
        "omniverse://server/folder/first.usd",
        "omniverse://server/folder/second.usd",
      ]);
    });

    it("prefers baseKey when url and path are also present", () => {
      const results = toSearchResults({
        hits: [{ score: 1, source: { baseKey: "https://storage/asset.usd", url: "other.usd", path: "folder/" } }],
        hasMore: false,
      });

      expect(results[0].url).toBe("https://storage/asset.usd");
    });

    it("falls back to path when baseKey and url are absent", () => {
      const results = toSearchResults({
        hits: [{ score: 1, source: { path: "omniverse://server/asset.usd" } }],
        hasMore: false,
      });

      expect(results[0].url).toBe("omniverse://server/asset.usd");
    });
  });

  describe("hasActiveFilters", () => {
    it.each<SearchFilters | undefined>([
      undefined,
      {},
      { sizeComparator: "lessThan" },
      { dateField: "modified" },
      { sizeComparator: "greaterThan", dateField: "created", fileName: "", sizeValue: "", dateStart: "", tags: [] },
    ])("does not activate search for empty filters or selectors alone: %j", (filters) => {
      expect(hasActiveFilters(filters)).toBe(false);
      expect(buildSearchBody({ text: "", filters }, null)).toEqual({ return_images: false, return_metadata: true });
    });

    it.each<SearchFilters>([
      { fileName: "asset*" },
      { fileType: "usd" },
      { sizeValue: "10MB" },
      { dateStart: "2026-01-01" },
      { dateEnd: "2026-01-31" },
      { createdBy: "alice" },
      { modifiedBy: "bob" },
      { tags: ["color=red"] },
    ])("activates search for a request-backed filter: %j", (filters) => {
      expect(hasActiveFilters(filters)).toBe(true);
    });
  });

  describe("buildSearchBody", () => {
    it("omits hybrid_text_query and vector_queries entirely for a filter-only search, rather than sending an empty string", () => {
      const body = buildSearchBody({ text: "", filters: { fileName: "astronaut*" } }, null);

      expect(body).not.toHaveProperty("hybrid_text_query");
      expect(body).not.toHaveProperty("vector_queries");
      expect(body.file_name).toBe("astronaut*");
    });

    it("maps fileName and fileType filters to file_name and file_extension_include", () => {
      const body = buildSearchBody({ text: "red car", filters: { fileName: "car*", fileType: "usd*" } }, null);

      expect(body).toMatchObject({
        hybrid_text_query: "red car",
        file_name: "car*",
        file_extension_include: "usd*",
      });
    });

    it("layers a siglip2-embedding vector_queries entry alongside hybrid_text_query when there is free text", () => {
      const body = buildSearchBody({ text: "brown box" }, null);

      expect(body.vector_queries).toEqual([
        { field_name: "siglip2-embedding.embedding", query_type: "text", query: "brown box" },
      ]);
    });

    it("enables the siglip2 vector field in scoring_config when there is free text", () => {
      const body = buildSearchBody({ text: "brown box" }, null);

      expect(body.scoring_config).toMatchObject({
        vector_fields: { "siglip2-embedding.embedding": { enabled: true, dimension: 1536 } },
      });
    });

    it("sends an image-only search as an image vector query with no hybrid_text_query", () => {
      const body = buildSearchBody({ text: "", imageBase64: "QUJD" }, null);

      expect(body).not.toHaveProperty("hybrid_text_query");
      expect(body.vector_queries).toEqual([
        { field_name: "siglip2-embedding.embedding", query_type: "image", query: "QUJD" },
      ]);
      expect(body.scoring_config).toMatchObject({
        vector_fields: { "siglip2-embedding.embedding": { enabled: true, dimension: 1536 } },
      });
      expect(body.embedding_knn_search_method).toBe("exact");
    });

    it("sends both a text and an image vector query when both are present", () => {
      const body = buildSearchBody({ text: "brown box", imageBase64: "QUJD" }, null);

      expect(body.hybrid_text_query).toBe("brown box");
      expect(body.vector_queries).toEqual([
        { field_name: "siglip2-embedding.embedding", query_type: "text", query: "brown box" },
        { field_name: "siglip2-embedding.embedding", query_type: "image", query: "QUJD" },
      ]);
    });

    it("combines an image with structured filters", () => {
      const body = buildSearchBody({ text: "", imageBase64: "QUJD", filters: { createdBy: "alice" } }, null);

      expect(body).toMatchObject({ created_by: "alice" });
      expect(body.vector_queries).toHaveLength(1);
    });

    it("uses a stricter cutoff for searches with an image, and omits it for filter-only searches", () => {
      expect(buildSearchBody({ text: "brown box" }, null).cutoff_threshold).toBe(1.1432);
      expect(buildSearchBody({ text: "", imageBase64: "QUJD" }, null).cutoff_threshold).toBe(1.6);
      expect(buildSearchBody({ text: "brown box", imageBase64: "QUJD" }, null).cutoff_threshold).toBe(1.6);
      expect(buildSearchBody({ text: "", filters: { createdBy: "alice" } }, null)).not.toHaveProperty(
        "cutoff_threshold"
      );
    });

    it("omits scoring_config for a filter-only search", () => {
      expect(buildSearchBody({ text: "", filters: { createdBy: "alice" } }, null)).not.toHaveProperty("scoring_config");
    });

    it.each([0, 1.5])("uses a custom cutoff of %s for all vector searches", (cutoffThreshold) => {
      expect(buildSearchBody({ text: "brown box", cutoffThreshold }, null).cutoff_threshold).toBe(cutoffThreshold);
      expect(buildSearchBody({ text: "", imageBase64: "QUJD", cutoffThreshold }, null).cutoff_threshold).toBe(
        cutoffThreshold
      );
      expect(buildSearchBody({ text: "brown box", imageBase64: "QUJD", cutoffThreshold }, null).cutoff_threshold).toBe(
        cutoffThreshold
      );
      expect(buildSearchBody({ text: "", filters: { createdBy: "alice" }, cutoffThreshold }, null)).not.toHaveProperty(
        "cutoff_threshold"
      );
    });

    it("maps a greaterThan size filter to file_size_greater_than", () => {
      const body = buildSearchBody({ text: "", filters: { sizeComparator: "greaterThan", sizeValue: "10MB" } }, null);

      expect(body.file_size_greater_than).toBe("10MB");
      expect(body).not.toHaveProperty("file_size_less_than");
    });

    it("maps a lessThan size filter to file_size_less_than", () => {
      const body = buildSearchBody({ text: "", filters: { sizeComparator: "lessThan", sizeValue: "500KB" } }, null);

      expect(body.file_size_less_than).toBe("500KB");
      expect(body).not.toHaveProperty("file_size_greater_than");
    });

    it("defaults to greaterThan when a size value is set with no comparator", () => {
      const body = buildSearchBody({ text: "", filters: { sizeValue: "1GB" } }, null);

      expect(body.file_size_greater_than).toBe("1GB");
    });

    it("maps a created date range to created_after/created_before", () => {
      const body = buildSearchBody(
        { text: "", filters: { dateField: "created", dateStart: "2024-01-01", dateEnd: "2024-06-01" } },
        null
      );

      expect(body).toMatchObject({ created_after: "2024-01-01", created_before: "2024-06-01" });
      expect(body).not.toHaveProperty("modified_after");
      expect(body).not.toHaveProperty("modified_before");
    });

    it("maps a modified date range to modified_after/modified_before", () => {
      const body = buildSearchBody(
        { text: "", filters: { dateField: "modified", dateStart: "2024-01-01", dateEnd: "2024-06-01" } },
        null
      );

      expect(body).toMatchObject({ modified_after: "2024-01-01", modified_before: "2024-06-01" });
      expect(body).not.toHaveProperty("created_after");
      expect(body).not.toHaveProperty("created_before");
    });

    it("supports an open-ended date range (only start or only end)", () => {
      const body = buildSearchBody({ text: "", filters: { dateField: "created", dateStart: "2024-01-01" } }, null);

      expect(body.created_after).toBe("2024-01-01");
      expect(body).not.toHaveProperty("created_before");
    });

    it("maps createdBy and modifiedBy filters", () => {
      const body = buildSearchBody({ text: "", filters: { createdBy: "alice", modifiedBy: "bob" } }, null);

      expect(body).toMatchObject({ created_by: "alice", modified_by: "bob" });
    });

    it("joins bare tag names into the filter_by_tags key=value format", () => {
      const body = buildSearchBody({ text: "", filters: { tags: ["red", "vehicle"] } }, null);

      expect(body.filter_by_tags).toBe("red=,vehicle=");
    });

    it("maps name=value tag entries to explicit key=value pairs", () => {
      const body = buildSearchBody({ text: "", filters: { tags: ["color=red", "vehicle"] } }, null);

      expect(body.filter_by_tags).toBe("color=red,vehicle=");
    });

    it("splits a name=value tag entry on the first equals sign only", () => {
      const body = buildSearchBody({ text: "", filters: { tags: ["model=PDP11"] } }, null);

      expect(body.filter_by_tags).toBe("model=PDP11");
    });

    it("preserves extra equals signs in the value", () => {
      const body = buildSearchBody({ text: "", filters: { tags: ["query=a=b"] } }, null);

      expect(body.filter_by_tags).toBe("query=a=b");
    });

    it("omits filter_by_tags when tags is an empty array", () => {
      const body = buildSearchBody({ text: "", filters: { tags: [] } }, null);

      expect(body).not.toHaveProperty("filter_by_tags");
    });

    it("includes search_path when a folder scope is resolved", () => {
      const body = buildSearchBody({ text: "asset", searchPath: "/bucket/folder" }, null);

      expect(body.search_path).toBe("/bucket/folder");
    });

    it("omits search_path for a global (unscoped) search", () => {
      const body = buildSearchBody({ text: "asset" }, null);

      expect(body).not.toHaveProperty("search_path");
    });

    it("includes cursor when paging", () => {
      const body = buildSearchBody({ text: "asset" }, "cursor-1");

      expect(body.cursor).toBe("cursor-1");
    });

    it("always sends return_images: false and return_metadata: true", () => {
      const body = buildSearchBody({ text: "asset" }, null);

      expect(body).toMatchObject({ return_images: false, return_metadata: true });
    });

    it("combines free text, filters, and folder scope in a single request", () => {
      const body = buildSearchBody(
        {
          text: "red car",
          filters: {
            fileType: "usd*",
            createdBy: "alice",
            tags: ["vehicle"],
          },
          searchPath: "/bucket/folder",
        },
        "cursor-1"
      );

      expect(body).toMatchObject({
        hybrid_text_query: "red car",
        vector_queries: [{ field_name: "siglip2-embedding.embedding", query_type: "text", query: "red car" }],
        file_extension_include: "usd*",
        created_by: "alice",
        filter_by_tags: "vehicle=",
        search_path: "/bucket/folder",
        cursor: "cursor-1",
      });
    });
  });
});
