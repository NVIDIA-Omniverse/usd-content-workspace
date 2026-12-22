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

import { z } from "zod";
import { fromSnakeCaseSchema } from "@/util/schemas";
import { ApiInstance, isHttpError } from "./api";

export function searchService(api: ApiInstance) {
  return {
    async search(params: SearchRequestParams, cursor: string | null): Promise<SearchResponse> {
      const response = await api.post<object>(SEARCH_HYBRID_PATH, {
        json: buildSearchBody(params, cursor),
      });
      const responseObject = await response.json();
      return SearchResponseSchema.parse(responseObject);
    },
  };
}

export interface SearchErrorDetails {
  reason: "unavailable" | "failed";
  title: string;
  message: string;
}

/** Describes a search failure without exposing its transport to the UI. */
export function describeSearchError(error: unknown): SearchErrorDetails {
  if (isHttpError(error) && error.response.status >= 500) {
    return {
      reason: "unavailable",
      title: "Search is temporarily unavailable",
      message: "USD Search couldn't process this query right now. Try again in a few minutes.",
    };
  }

  return {
    reason: "failed",
    title: "Failed to search",
    message: String(error),
  };
}

// Wire shape returned by the storage backend under `hits[].source` (`SearchResultSource` in the
// USD Search OpenAPI spec). All fields besides the ones USD Search documents as always present
// (none, in practice - `SearchResultSource` has no required fields) may be missing or null.
const SearchResultSourceSchema = fromSnakeCaseSchema(
  z.object({
    // `url` is what the OpenAPI spec documents, but this deployment's actual wire shape has no
    // such field -- the resolvable asset location comes back as `base_key` (always a fully
    // qualified URL) with `path` as a redundant, sometimes-relative copy. Both are read here;
    // `toSearchResults` below picks whichever is present, preferring `baseKey`.
    url: z.string().nullish(),
    baseKey: z.string().nullish(),
    name: z.string().nullish(),
    path: z.string().nullish(),
    created: z.string().nullish(),
    createdBy: z.string().nullish(),
    modified: z.string().nullish(),
    // Likewise, `modified` per the spec is not actually present; the real field is
    // `modified_timestamp`.
    modifiedTimestamp: z.string().nullish(),
    modifiedBy: z.string().nullish(),
    size: z.number().nullish(),
    etag: z.string().nullish(),
    image: z.string().nullish(),
  })
);

// A single ranked hit from the USD Search index (`SearchResult` under
// `deepsearch_api__search_backend__models__SearchResult` in the OpenAPI spec). Only `score` and
// `source` are used here; the rest of the wire shape (id, rrf_score, metadata, ags_data, etc.) is
// scoring/debugging detail not needed for v1 result rendering.
const SearchHitSchema = fromSnakeCaseSchema(
  z.object({
    score: z.number(),
    source: SearchResultSourceSchema.nullish(),
  })
);

const SearchResponseSchema = fromSnakeCaseSchema(
  z.object({
    hits: z.array(SearchHitSchema).default([]),
    nextCursor: z.string().nullish(),
    hasMore: z.boolean().default(false),
  })
);

export type SearchResponse = z.infer<typeof SearchResponseSchema>;
export type SearchHit = z.infer<typeof SearchHitSchema>;

/**
 * A single USD Search result, flattened from the wire's `hits[].source` shape into the flat
 * `url`/`score`/`metadata`/`image` shape used elsewhere in this app for mapping into a row
 * (see `createSearchResultListItem` in `@/state/path`).
 */
export interface SearchResult {
  url: string;
  score: number;
  metadata?: {
    created?: string | null;
    createdBy?: string | null;
    modified?: string | null;
    modifiedBy?: string | null;
    size?: number | null;
    etag?: string | null;
  };
  image?: string | null;
}

/**
 * Flattens the raw USD Search hits (`hits[].source.*`) into the `SearchResult` shape consumed by
 * `createSearchResultListItem`. Hits with no resolvable asset location (`baseKey`, `url`, or
 * `path`, in that preference order -- see `SearchResultSourceSchema`) are dropped since
 * there is nowhere for the row to link to.
 */
export function toSearchResults(response: SearchResponse): SearchResult[] {
  return response.hits.flatMap((hit): SearchResult[] => {
    const url = hit.source?.baseKey ?? hit.source?.url ?? hit.source?.path;
    if (!url) {
      return [];
    }
    return [
      {
        url,
        score: hit.score,
        metadata: {
          created: hit.source?.created,
          createdBy: hit.source?.createdBy,
          modified: hit.source?.modified ?? hit.source?.modifiedTimestamp,
          modifiedBy: hit.source?.modifiedBy,
          size: hit.source?.size,
          etag: hit.source?.etag,
        },
        image: hit.source?.image,
      },
    ];
  });
}

// The api-gateway's nginx config has no route for the backend's own `/v3/deepsearch/search` path --
// external clients must hit its public alias `search_hybrid`, which nginx rewrites internally to
// `/v3/deepsearch/search` on the ngsearch REST API. Calling `v3/deepsearch/search` directly 404s.
// See `deepsearch-api-gateway-config` ConfigMap in the usdsearch namespace.
const SEARCH_HYBRID_PATH = "search_hybrid";

const VECTOR_FIELD = "siglip2-embedding.embedding";
const VECTOR_DIMENSION = 1536;
// Minimum raw vector score before rank fusion; higher values reject weaker matches.
// Image searches use a stricter cutoff than the USD Search web UI's text-search baseline.
const TEXT_VECTOR_CUTOFF_THRESHOLD = 1.1432;
const IMAGE_VECTOR_CUTOFF_THRESHOLD = 1.6;

export type SizeComparator = "greaterThan" | "lessThan";
export type DateField = "created" | "modified";

/**
 * Structured filters layered on top of the free-text query. Field shapes mirror what the UI
 * collects (e.g. `sizeValue` is already formatted to match the API's `^\d+[KMGT]B$` pattern,
 * `dateStart`/`dateEnd` are `YYYY-MM-DD` strings) so `buildSearchBody` only has to route values
 * to the right request field, not validate/reformat them.
 */
export interface SearchFilters {
  fileName?: string;
  fileType?: string;
  sizeComparator?: SizeComparator;
  /** Formatted to match the API's `^\d+[KMGT]B$` pattern, e.g. `"10MB"`. */
  sizeValue?: string;
  /** Which pair of date fields `dateStart`/`dateEnd` apply to. */
  dateField?: DateField;
  /** `YYYY-MM-DD` */
  dateStart?: string;
  /** `YYYY-MM-DD` */
  dateEnd?: string;
  createdBy?: string;
  modifiedBy?: string;
  /** Each entry is a bare tag name (matches any value) or `name=value` to match a specific value, e.g. `"color=red"`. */
  tags?: string[];
}

export interface SearchRequestParams {
  text: string;
  filters?: SearchFilters;
  /**
   * Storage-relative directory path (no backend URL prefix, e.g. `/Projects/Vehicles/`) to scope
   * the search to, resolved by the caller from the active connection's current folder. Omitted
   * for a global (whole-storage-instance) search.
   */
  searchPath?: string;
  /** Raw base64 JPEG (no `data:` prefix) to search by visual similarity, alone or alongside `text`. */
  imageBase64?: string;
  /** Override the default minimum raw score for all vector queries in this request. */
  cutoffThreshold?: number;
}

/**
 * Maps `SearchRequestParams` onto the USD Search v3 `DeepSearchSearchRequestV2` request body.
 * Field names/formats are confirmed against the live deployment's own OpenAPI spec (`/docs/openapi.json`).
 * Isolated in its own function so a backend schema change is a one-function fix.
 */
export function buildSearchBody(params: SearchRequestParams, cursor: string | null): Record<string, unknown> {
  const { text, filters, searchPath, imageBase64, cutoffThreshold } = params;

  const body: Record<string, unknown> = {
    return_images: false,
    return_metadata: true,
  };

  // `hybrid_text_query` is nullable on the request schema -- omitted (not sent as `""`) when
  // there's no free text, e.g. a filter-only search. Confirmed against the live endpoint: a
  // request with no `hybrid_text_query` returns results in `filter_only` ranking mode rather than
  // erroring or matching nothing.
  if (text) {
    body.hybrid_text_query = text;
  }

  // Semantic (embedding-based) legs via the siglip2-embedding vector field: the same free-text term
  // as a `text`-type query, and/or the attached image as an `image`-type query. Either alone is
  // enough to run a search.
  const vectorQueries: Record<string, string>[] = [];
  if (text) {
    vectorQueries.push({ field_name: VECTOR_FIELD, query_type: "text", query: text });
  }
  if (imageBase64) {
    vectorQueries.push({ field_name: VECTOR_FIELD, query_type: "image", query: imageBase64 });
  }
  if (vectorQueries.length > 0) {
    body.vector_queries = vectorQueries;
    // Without this the vector leg is sent but not scored: the field must be explicitly enabled
    // (with its embedding dimension) for the semantic hits to contribute to the fused ranking.
    // Mirrors the scoring config the USD Search UI sends for a text or image query.
    body.scoring_config = {
      rrf_config: { rank_constant: 60, query_rank_constants: {} },
      vector_text_expansion: { enabled: false },
      vector_fields: {
        [VECTOR_FIELD]: { enabled: true, weight: 1, field_name: VECTOR_FIELD, dimension: VECTOR_DIMENSION },
      },
    };
    body.embedding_knn_search_method = "exact";
    body.cutoff_threshold =
      cutoffThreshold ?? (imageBase64 ? IMAGE_VECTOR_CUTOFF_THRESHOLD : TEXT_VECTOR_CUTOFF_THRESHOLD);
  }

  if (filters?.fileName) {
    body.file_name = filters.fileName;
  }
  if (filters?.fileType) {
    body.file_extension_include = filters.fileType;
  }
  if (filters?.sizeValue) {
    if (filters.sizeComparator === "lessThan") {
      body.file_size_less_than = filters.sizeValue;
    } else {
      body.file_size_greater_than = filters.sizeValue;
    }
  }
  if (filters?.dateStart || filters?.dateEnd) {
    const isModified = filters.dateField === "modified";
    if (filters.dateStart) {
      body[isModified ? "modified_after" : "created_after"] = filters.dateStart;
    }
    if (filters.dateEnd) {
      body[isModified ? "modified_before" : "created_before"] = filters.dateEnd;
    }
  }
  if (filters?.createdBy) {
    body.created_by = filters.createdBy;
  }
  if (filters?.modifiedBy) {
    body.modified_by = filters.modifiedBy;
  }
  if (filters?.tags && filters.tags.length > 0) {
    // Format documented by the API: comma-separated `key=value` pairs, empty side matches any.
    // Each entry may carry a value via `name=value` syntax (e.g. "color=red"), matching the API's
    // own syntax directly; plain tag names (no `=`) are sent as `tag=` so they match any value.
    body.filter_by_tags = filters.tags.map((tag) => formatTagFilter(tag)).join(",");
  }

  if (searchPath) {
    body.search_path = searchPath;
  }

  if (cursor) {
    body.cursor = cursor;
  }

  return body;
}

/**
 * Formats a single tag filter entry for `filter_by_tags`. Splits on the first `=` only, so a
 * value containing its own `=` round-trips correctly; a bare tag name with no `=` matches any
 * value for that tag.
 */
function formatTagFilter(tag: string): string {
  const separatorIndex = tag.indexOf("=");
  if (separatorIndex === -1) {
    return `${tag}=`;
  }
  const name = tag.slice(0, separatorIndex);
  const value = tag.slice(separatorIndex + 1);
  return `${name}=${value}`;
}

/** Whether any structured filter has a value set -- used to decide whether a search is active/possible without free text. */
export function hasActiveFilters(filters: SearchFilters | undefined): boolean {
  if (!filters) {
    return false;
  }
  return [
    filters.fileName,
    filters.fileType,
    filters.sizeValue,
    filters.dateStart,
    filters.dateEnd,
    filters.createdBy,
    filters.modifiedBy,
    filters.tags,
  ].some((value) => (Array.isArray(value) ? value.length > 0 : Boolean(value)));
}
