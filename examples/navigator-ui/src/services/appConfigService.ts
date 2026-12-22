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
import { logger } from "@/util/logger";

/**
 * A reference link configured by a system administrator at deployment time.
 * Surfaced to end users in a dropdown menu next to the application menu.
 */
const ReferenceSchema = z.object({
  /** Text shown for the link in the references menu. */
  label: z.string(),
  /**
   * Destination opened in a new tab when the link is activated.
   * Restricted to absolute http(s) URLs or root-relative paths so unsafe schemes
   * (e.g. `javascript:`, `data:`) cannot be injected as an anchor href.
   */
  url: z.string().refine(isSafeReferenceUrl, { message: "must be an http(s) URL or a root-relative path" }),
  /**
   * Tabler webfont icon name (without the `ti-` prefix), e.g. `book` or `external-link`.
   * Rendered as a `ti ti-<icon>` element. When omitted or unknown, no glyph is shown.
   */
  icon: z.string().optional(),
});

export type AppReference = z.infer<typeof ReferenceSchema>;

/**
 * Unknown flag names are stripped rather than rejected, so an older image still starts with a
 * newer chart's configuration. The Helm values schema rejects misspelled flags at install time.
 */
export const FeatureFlagsSchema = z.object({
  archiveService: z.boolean().default(true),
  usdSearch: z.boolean().default(true),
});
export type FeatureFlags = z.infer<typeof FeatureFlagsSchema>;
export type FeatureFlag = keyof FeatureFlags;

/**
 * Runtime configuration for the SPA, delivered as a static `config.json`.
 * In production, the file is rendered by the Helm chart (see `helm/storage-navigator/templates/configmap.yaml`)
 * and mounted into the nginx static root. In development, copy `config.example.json` to `public/config.json`.
 */
const AppConfigSchema = z.object({
  /**
   * Discovery URL or hostname that Navigator should auto-connect to on load.
   * When non-empty, the app enters default-server mode: the manual "Add Connection"
   * UX is hidden and all storage services advertised by this discovery service are
   * surfaced as top-level nodes in the path tree.
   */
  defaultDiscovery: z.string().default(""),
  /**
   * Administrator-configured reference links shown to end users.
   * Defaults to an empty list when omitted; a present-but-malformed list fails validation
   * so deployment mistakes surface instead of being silently dropped.
   */
  references: z.array(ReferenceSchema).default([]),
  /**
   * Timeout in milliseconds for HTTP API requests made by the application.
   * Applies to all requests except file uploads, downloads, and transfers,
   * which always use an unlimited timeout. Defaults to 30000 (30 seconds).
   */
  requestTimeout: z.number().positive().max(300000).default(30000),
  /**
   * Maximum number of items processed in parallel per batch operation (e.g. delete, copy/paste).
   * Lower values reduce server load; higher values increase throughput. Defaults to 25.
   */
  batchSize: z.number().int().positive().max(500).default(25),
  /** Deployment-wide feature switches. Omitted flags preserve existing behavior. */
  features: FeatureFlagsSchema.default({}),
  /** Optional overrides for USD Search requests. */
  usdSearch: z
    .object({
      /** Minimum raw vector score; omitted values preserve the text/image search defaults. */
      cutoffThreshold: z.number().finite().nonnegative().optional(),
    })
    .optional(),
});

export type AppConfig = z.infer<typeof AppConfigSchema>;

export const APP_CONFIG_URL = "/config.json";

/**
 * Raised when `config.json` cannot be loaded, parsed, or validated.
 * Carries human-readable `issues` (one per offending field) for display to operators.
 */
export class AppConfigError extends Error {
  readonly issues: string[];

  constructor(message: string, issues: string[] = []) {
    super(message);
    this.name = "AppConfigError";
    this.issues = issues;
  }
}

/**
 * Fetches and parses the SPA's runtime configuration.
 *
 * Load and validation failures throw {@link AppConfigError}. Falling back to defaults
 * could otherwise re-enable a feature the deployment has explicitly disabled.
 * A valid empty object still uses the built-in defaults.
 */
export async function fetchAppConfig(): Promise<AppConfig> {
  let response: Response;
  try {
    response = await fetch(APP_CONFIG_URL, { cache: "no-store" });
  } catch {
    throw new AppConfigError("Configuration file (config.json) could not be loaded. Check the connection and reload.");
  }

  if (!response.ok) {
    throw new AppConfigError(`Configuration file (config.json) could not be loaded (HTTP ${response.status}).`);
  }

  // SPA fallbacks (the Vite dev server, the chart's nginx `try_files`) answer a missing file with index.html.
  if (response.headers.get("content-type")?.includes("text/html")) {
    throw new AppConfigError("Configuration file (config.json) was not found: the server returned an HTML page.");
  }

  let raw: unknown;
  try {
    raw = await response.json();
  } catch {
    throw new AppConfigError("Configuration file (config.json) is not valid JSON.");
  }

  const result = AppConfigSchema.safeParse(raw);
  if (!result.success) {
    throw new AppConfigError("Configuration file (config.json) failed validation.", formatIssues(result.error));
  }

  warnUnknownFeatureFlags(raw);
  warnLegacySearchCutoff(raw);
  return result.data;
}

function warnUnknownFeatureFlags(raw: unknown) {
  const features = (raw as { features?: object }).features ?? {};
  const known: string[] = FeatureFlagsSchema.keyof().options;
  const unknown = Object.keys(features).filter((name) => !known.includes(name));
  if (unknown.length > 0) {
    logger.warn(`Ignoring unsupported feature flags in config.json: ${unknown.join(", ")}.`);
  }
}

function warnLegacySearchCutoff(raw: unknown) {
  const search = (raw as { search?: unknown }).search;
  if (typeof search === "object" && search !== null && "cutoffThreshold" in search) {
    logger.warn("Ignoring legacy search.cutoffThreshold in config.json; use usdSearch.cutoffThreshold instead.");
  }
}

function formatIssues(error: z.ZodError): string[] {
  return error.issues.map((issue) => `${issue.path.join(".") || "(root)"}: ${issue.message}`);
}

function isSafeReferenceUrl(value: string): boolean {
  if (value.startsWith("/") && !value.startsWith("//")) {
    return true;
  }

  try {
    return ["http:", "https:"].includes(new URL(value).protocol);
  } catch {
    return false;
  }
}
