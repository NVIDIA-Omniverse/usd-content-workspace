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

import { useMemo } from "react";
import { ApiInstance, ApiOptions, create } from "@/services/api";
import {
  DiscoveryDocument,
  DiscoveryStackInfo,
  DiscoveryV2Info,
  fetchDiscoveryDocument,
  resolveDiscoveryUrls,
} from "@/services/discoveryService";
import { useAppStore } from "@/state/appStore";
import { join } from "@/util/url";

export interface ServiceApi {
  /**
   * Resolves a storage API through discovery, returning its base and versioned URLs,
   * or null when the deployment does not advertise it.
   */
  getApi: (discovery: string, name: ApiName, options?: ApiOptions) => Promise<DiscoveredApi | null>;

  /**
   * Resolves a storage API through discovery and builds an ApiInstance against its full URL,
   * or null when the deployment does not advertise it.
   */
  createServiceApi: (discovery: string, name: ApiName, options?: ApiOptions) => Promise<VersionedApiInstance | null>;

  /**
   * Lists all services advertised by discovery, in discovery document order.
   */
  getServices: (discovery: string, options?: ApiOptions) => Promise<DiscoveredService[]>;
}

// The store-bound `createServiceApi`, passed to imperative (non-hook) helpers so they can resolve
// storage APIs without accessing the discovery cache directly.
export type CreateServiceApi = ServiceApi["createServiceApi"];

/**
 * Hook that exposes service discovery bound to the per-session discovery cache in the store.
 * Use `useServiceApiQuery` when rendering depends on a service's availability or resolved URLs.
 *
 * The discovery document is fetched once per deployment and cached in the store, so resolution
 * closes over the store resolver here rather than reaching into global state from a service module.
 * The v2 probe wins when the deployment advertises a valid v2 document; otherwise the v1 stack
 * listing is used as a fallback.
 */
export function useServiceApi(): ServiceApi {
  const resolve = useAppStore((state) => state.resolveDiscoveryDocument);

  return useMemo(() => {
    async function getApi(discovery: string, name: ApiName, options?: ApiOptions): Promise<DiscoveredApi | null> {
      const document = await resolveDocument(discovery, options);

      const registry = API_REGISTRY[name];
      if (document.schemaVersion === 2) {
        return findV2Api(document.services, name, registry.versions);
      }
      return findV1Api(document.services, registry);
    }

    function resolveDocument(discovery: string, options?: ApiOptions): Promise<DiscoveryDocument> {
      const { v1Url, v2Url } = resolveDiscoveryUrls(discovery);
      return resolve(v1Url, () => fetchDiscoveryDocument(create(v1Url, options), create(v2Url, options)));
    }

    async function createServiceApi(
      discovery: string,
      name: ApiName,
      options?: ApiOptions
    ): Promise<VersionedApiInstance | null> {
      const api = await getApi(discovery, name, options);
      return api ? { ...create(api.url, options), apiVersion: api.version } : null;
    }

    async function getServices(discovery: string, options?: ApiOptions): Promise<DiscoveredService[]> {
      const document = await resolveDocument(discovery, options);
      if (document.schemaVersion === 2) {
        return document.services.services.map((service) => ({ name: service.name, version: service.version }));
      }
      return document.services.services.map((entry) => ({ name: entry.name }));
    }

    return { getApi, createServiceApi, getServices };
  }, [resolve]);
}

// Resolves an API from the v2 document, honouring the registry's version preference order: the
// first version the deployment advertises wins. A deployment that only advertises the older
// version therefore keeps working, and one that dual-serves is used through the newer API.
function findV2Api(document: DiscoveryV2Info, name: ApiName, versions: readonly string[]): DiscoveredApi | null {
  for (const version of versions) {
    for (const service of document.services) {
      const endpoint = service.rest?.endpoints.find((candidate) => candidate.name === name);
      const versionPath = endpoint?.versions[version]?.path;
      if (service.rest && versionPath) {
        return { baseUrl: service.rest.url, versionPath, version, url: join(service.rest.url, versionPath) };
      }
    }
  }
  return null;
}

function findV1Api(document: DiscoveryStackInfo, registry: ApiRegistryEntry): DiscoveredApi | null {
  const fallback = registry.v1;
  if (!fallback) {
    return null;
  }
  const entry = document.services.find((service) => service.type === fallback.type && !!service.rest);
  if (!entry?.rest) {
    return null;
  }
  return {
    baseUrl: entry.rest,
    versionPath: fallback.path,
    version: fallback.version,
    url: join(entry.rest, fallback.path),
  };
}

// Result of resolving a single API through discovery.
// `url` is the full base to create an ApiInstance against (baseUrl + versionPath),
// `baseUrl` is passed to clients that append the version path themselves.
export interface DiscoveredApi {
  url: string;
  baseUrl: string;
  versionPath: string;
  // API version this instance was resolved for, e.g. "v1alpha". Clients that speak more than one
  // version of the same API (see `metadataService`) branch on it.
  version: string;
}

// A discovered service and its software version, when the deployment reports one.
export interface DiscoveredService {
  name: string;
  version?: string;
}

// An ApiInstance tagged with the API version discovery resolved it to.
export type VersionedApiInstance = ApiInstance & { apiVersion: string };

export type ApiName =
  | "capabilities"
  | "filefolder"
  | "fileobject"
  | "metadata"
  | "versioning"
  | "notifications-consumer"
  | "permission"
  | "userinfo"
  | "thumbnail"
  | "archive"
  | "usdsearch";

interface ApiRegistryEntry {
  // Accepted v2 versions in preference order; the first one the deployment advertises is used.
  versions: readonly string[];
  // Omitted for APIs that are only advertised through discovery v2.
  v1?: {
    type: string;
    path: string;
    version: string;
  };
}

// Single source of truth for how each API is found:
// - v2: matched by endpoint `name` inside a service's rest endpoints, then by the first
//   advertised version from `versions`
// - v1: matched by service `type`, with a hardcoded path appended to the base URL, if configured
const API_REGISTRY: Record<ApiName, ApiRegistryEntry> = {
  capabilities: { versions: ["v1alpha"], v1: { type: "storage", path: "/v1alpha", version: "v1alpha" } },
  filefolder: { versions: ["v1alpha"], v1: { type: "storage", path: "/v1alpha", version: "v1alpha" } },
  fileobject: { versions: ["v1alpha"], v1: { type: "storage", path: "/v1alpha", version: "v1alpha" } },
  // The storage service dual-serves metadata: the top-level v1beta API is preferred and the
  // v1alpha API remains the fallback for deployments that do not advertise it yet.
  metadata: { versions: ["v1beta", "v1alpha"], v1: { type: "storage", path: "/v1alpha", version: "v1alpha" } },
  versioning: { versions: ["v1alpha"], v1: { type: "storage", path: "/v1alpha", version: "v1alpha" } },
  "notifications-consumer": {
    versions: ["v1beta"],
    v1: { type: "notification-consumer", path: "/api/v1beta", version: "v1beta" },
  },
  permission: { versions: ["v1beta"], v1: { type: "permission", path: "/v1beta/", version: "v1beta" } },
  userinfo: { versions: ["v1alpha"], v1: { type: "userinfo", path: "/api/v1alpha/", version: "v1alpha" } },
  thumbnail: { versions: ["v1alpha"], v1: { type: "thumbnail", path: "/v1alpha", version: "v1alpha" } },
  archive: { versions: ["v1alpha"], v1: { type: "archive", path: "/v1alpha/", version: "v1alpha" } },
  usdsearch: { versions: ["v3"] },
};
