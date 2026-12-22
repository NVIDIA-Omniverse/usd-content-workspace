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

import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { logger } from "@/util/logger";
import { AppConfigError, fetchAppConfig } from "./appConfigService";

describe("appConfigService", () => {
  const server = setupServer();

  beforeAll(() => {
    server.listen();
  });

  afterEach(() => {
    server.resetHandlers();
  });

  afterAll(() => {
    server.close();
  });

  it("parses a valid config.json", async () => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ defaultDiscovery: "https://stack.example/" })));

    const config = await fetchAppConfig();
    expect(config.defaultDiscovery).toBe("https://stack.example/");
  });

  it("reports a missing config instead of re-enabling features through defaults", async () => {
    server.use(http.get("*/config.json", () => new HttpResponse(null, { status: 404 })));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      message: expect.stringContaining("404"),
    });
  });

  it("reports a network failure instead of re-enabling features through defaults", async () => {
    server.use(http.get("*/config.json", () => HttpResponse.error()));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      message: expect.stringContaining("could not be loaded"),
    });
  });

  it("throws with the status when config.json fails to load for a non-404 reason", async () => {
    server.use(http.get("*/config.json", () => new HttpResponse(null, { status: 500 })));

    await expect(fetchAppConfig()).rejects.toBeInstanceOf(AppConfigError);
    await expect(fetchAppConfig()).rejects.toMatchObject({ message: expect.stringContaining("500") });
  });

  it("applies the default for a missing field", async () => {
    server.use(http.get("*/config.json", () => HttpResponse.json({})));

    const config = await fetchAppConfig();
    expect(config.defaultDiscovery).toBe("");
  });

  it.each([{}, { features: {} }, { features: { archiveService: true } }])(
    "enables existing features when flags are omitted (%j)",
    async (config) => {
      server.use(http.get("*/config.json", () => HttpResponse.json(config)));

      expect((await fetchAppConfig()).features).toEqual({ archiveService: true, usdSearch: true });
    }
  );

  it.each([true, false])("preserves the configured archiveService flag (%s)", async (archiveService) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ features: { archiveService } })));

    expect((await fetchAppConfig()).features.archiveService).toBe(archiveService);
  });

  it.each(["false", "true", 0, 1, null])("rejects a non-boolean Archive service flag (%j)", async (archiveService) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ features: { archiveService } })));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      issues: expect.arrayContaining([expect.stringContaining("features.archiveService")]),
    });
  });

  it.each([true, false])(
    "preserves the configured usdSearch flag independently of search settings (%s)",
    async (usdSearch) => {
      server.use(
        http.get("*/config.json", () =>
          HttpResponse.json({ features: { usdSearch }, usdSearch: { cutoffThreshold: 0 } })
        )
      );

      const config = await fetchAppConfig();
      expect(config.features).toEqual({ archiveService: true, usdSearch });
      expect(config.usdSearch?.cutoffThreshold).toBe(0);
    }
  );

  it.each(["false", "true", 0, 1, null])("rejects a non-boolean usdSearch flag (%j)", async (usdSearch) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ features: { usdSearch } })));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      issues: expect.arrayContaining([expect.stringContaining("features.usdSearch")]),
    });
  });

  it.each(["thumbnails", "archiveServce"])("ignores unsupported feature names with a warning (%s)", async (name) => {
    const warn = vi.spyOn(logger, "warn").mockImplementation(() => undefined);
    server.use(
      http.get("*/config.json", () => HttpResponse.json({ features: { archiveService: false, [name]: false } }))
    );

    expect((await fetchAppConfig()).features).toEqual({ archiveService: false, usdSearch: true });
    expect(warn).toHaveBeenCalledWith(expect.stringContaining(name));
    warn.mockRestore();
  });

  it("does not warn when only supported feature flags are configured", async () => {
    const warn = vi.spyOn(logger, "warn").mockImplementation(() => undefined);
    server.use(
      http.get("*/config.json", () => HttpResponse.json({ features: { archiveService: false, usdSearch: false } }))
    );

    await fetchAppConfig();
    expect(warn).not.toHaveBeenCalled();
    warn.mockRestore();
  });

  it.each([null, false, [], "archiveService"])("rejects a malformed features object (%j)", async (features) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ features })));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      issues: expect.arrayContaining([expect.stringContaining("features")]),
    });
  });

  it("parses configured reference links", async () => {
    server.use(
      http.get("*/config.json", () =>
        HttpResponse.json({
          references: [
            { label: "Docs", url: "https://docs.example/", icon: "book" },
            { label: "Support", url: "https://support.example/" },
          ],
        })
      )
    );

    const config = await fetchAppConfig();
    expect(config.references).toEqual([
      { label: "Docs", url: "https://docs.example/", icon: "book" },
      { label: "Support", url: "https://support.example/" },
    ]);
  });

  it.each([0, 1.5, 1.6])("parses a custom search cutoff of %s", async (cutoffThreshold) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ usdSearch: { cutoffThreshold } })));

    const config = await fetchAppConfig();
    expect(config.usdSearch?.cutoffThreshold).toBe(cutoffThreshold);
  });

  it.each([0, 1.5, null])("warns when ignoring a legacy search cutoff of %j", async (cutoffThreshold) => {
    const warn = vi.spyOn(logger, "warn").mockImplementation(() => undefined);
    server.use(http.get("*/config.json", () => HttpResponse.json({ search: { cutoffThreshold } })));

    const config = await fetchAppConfig();

    expect(config.usdSearch).toBeUndefined();
    expect(config).not.toHaveProperty("search");
    expect(warn).toHaveBeenCalledExactlyOnceWith(
      "Ignoring legacy search.cutoffThreshold in config.json; use usdSearch.cutoffThreshold instead."
    );
    warn.mockRestore();
  });

  it("preserves the current cutoff while warning about an ignored legacy cutoff", async () => {
    const warn = vi.spyOn(logger, "warn").mockImplementation(() => undefined);
    server.use(
      http.get("*/config.json", () =>
        HttpResponse.json({ search: { cutoffThreshold: 1.5 }, usdSearch: { cutoffThreshold: 0 } })
      )
    );

    const config = await fetchAppConfig();

    expect(config.usdSearch?.cutoffThreshold).toBe(0);
    expect(warn).toHaveBeenCalledExactlyOnceWith(
      "Ignoring legacy search.cutoffThreshold in config.json; use usdSearch.cutoffThreshold instead."
    );
    warn.mockRestore();
  });

  it.each([{}, { search: {} }, { search: null }, { search: "legacy" }, { usdSearch: { cutoffThreshold: 0 } }])(
    "does not warn when the legacy cutoff is absent (%j)",
    async (input) => {
      const warn = vi.spyOn(logger, "warn").mockImplementation(() => undefined);
      server.use(http.get("*/config.json", () => HttpResponse.json(input)));

      await fetchAppConfig();

      expect(warn).not.toHaveBeenCalled();
      warn.mockRestore();
    }
  );

  it.each([{}, { usdSearch: {} }])("allows the search cutoff to be omitted in %j", async (input) => {
    server.use(http.get("*/config.json", () => HttpResponse.json(input)));

    const config = await fetchAppConfig();
    expect(config.usdSearch?.cutoffThreshold).toBeUndefined();
  });

  it.each([-1, "1.6", null, true])("rejects an invalid search cutoff of %j", async (cutoffThreshold) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ usdSearch: { cutoffThreshold } })));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      issues: expect.arrayContaining([expect.stringContaining("usdSearch.cutoffThreshold")]),
    });
  });

  it("accepts http and root-relative reference urls", async () => {
    server.use(
      http.get("*/config.json", () =>
        HttpResponse.json({
          references: [
            { label: "Insecure", url: "http://docs.example/" },
            { label: "Local", url: "/help" },
          ],
        })
      )
    );

    const config = await fetchAppConfig();
    expect(config.references.map((reference) => reference.url)).toEqual(["http://docs.example/", "/help"]);
  });

  it.each([
    ["script scheme", "javascript" + ":alert(1)"],
    ["data scheme", "data:text/html,<script>alert(1)</script>"],
    ["protocol-relative path", "//evil.example/"],
    ["malformed url", "not a url"],
  ])("rejects an unsafe or malformed reference url (%s)", async (_label, url) => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ references: [{ label: "Bad", url }] })));

    await expect(fetchAppConfig()).rejects.toBeInstanceOf(AppConfigError);
    await expect(fetchAppConfig()).rejects.toMatchObject({
      issues: expect.arrayContaining([expect.stringContaining("references.0.url")]),
    });
  });

  it("defaults references to an empty array when the field is missing", async () => {
    server.use(http.get("*/config.json", () => HttpResponse.json({ defaultDiscovery: "https://stack.example/" })));

    const config = await fetchAppConfig();
    expect(config.references).toEqual([]);
  });

  it("throws a validation error listing offending fields when a reference is malformed", async () => {
    server.use(
      http.get("*/config.json", () =>
        HttpResponse.json({
          defaultDiscovery: "https://stack.example/",
          references: [{ label: "Docs", link: "https://docs.example/" }],
        })
      )
    );

    await expect(fetchAppConfig()).rejects.toBeInstanceOf(AppConfigError);
    await expect(fetchAppConfig()).rejects.toMatchObject({
      issues: expect.arrayContaining([expect.stringContaining("references.0.url")]),
    });
  });

  it("throws a validation error when config.json is not valid JSON", async () => {
    server.use(http.get("*/config.json", () => new HttpResponse("not json", { status: 200 })));

    await expect(fetchAppConfig()).rejects.toBeInstanceOf(AppConfigError);
  });

  it("reports a missing file when an SPA fallback serves index.html instead", async () => {
    server.use(http.get("*/config.json", () => HttpResponse.html("<!DOCTYPE html><html></html>")));

    await expect(fetchAppConfig()).rejects.toMatchObject({
      name: "AppConfigError",
      message: expect.stringContaining("was not found"),
    });
  });
});
