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

import { QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { ApiName } from "@/hooks/useServiceApi";
import { useServiceApiQuery } from "@/hooks/useServiceApiQuery";
import { Connection, useAppStore } from "@/state/appStore";
import { usdSearchServer as server, testConnection, testUsdSearchDiscovery } from "@/test-utils/msw";
import { createTestQueryClient } from "@/test-utils/utils";

const discoveryUrl = `${testConnection.info.discovery}/api/v2/services`;

const searchApi = { baseUrl: "http://search", versionPath: "/", version: "v3", url: "http://search/" };

function renderServiceApi(connection?: Connection | null, name: ApiName = "usdsearch") {
  const queryClient = createTestQueryClient();
  return {
    ...renderHook(
      ({ connection, name }: { connection?: Connection | null; name: ApiName }) => useServiceApiQuery(connection, name),
      {
        initialProps: { connection, name },
        wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>,
      }
    ),
    queryClient,
  };
}

describe("useServiceApiQuery", () => {
  beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
  beforeEach(() => useAppStore.getState().clearDiscoveryCache());
  afterEach(() => server.resetHandlers());
  afterAll(() => server.close());

  it("resolves the advertised API after discovery completes", async () => {
    const { result } = renderServiceApi(testConnection);

    expect(result.current.data).toBeUndefined();
    await waitFor(() => expect(result.current.data).toEqual(searchApi));
  });

  it.each([undefined, null])("does not start discovery for a %s connection", (connection) => {
    const { result, queryClient } = renderServiceApi(connection);

    expect(result.current.data).toBeUndefined();
    expect(queryClient.isFetching()).toBe(0);
  });

  it.each([
    { name: "USD Search is absent", respond: () => HttpResponse.json({ "schema-version": 2, services: [] }) },
    { name: "only discovery v1 is supported", respond: () => new HttpResponse(null, { status: 404 }) },
    {
      name: "only an unsupported USD Search version is advertised",
      respond: () =>
        HttpResponse.json({
          "schema-version": 2,
          services: [
            {
              name: "usdsearch-api-gateway",
              rest: {
                url: "http://search",
                endpoints: [{ name: "usdsearch", versions: { v2: { path: "/" } } }],
              },
            },
          ],
        }),
    },
  ])("returns null when $name", async ({ respond }) => {
    server.use(http.get(discoveryUrl, respond));
    const { result } = renderServiceApi(testConnection);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBeNull();
  });

  it("exposes discovery failures without returning an API", async () => {
    server.use(
      http.get(discoveryUrl, () => new HttpResponse(null, { status: 503 })),
      http.get(`${testConnection.info.discovery}/api/v1/services`, () => new HttpResponse(null, { status: 503 }))
    );
    const { result } = renderServiceApi(testConnection);

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
  });

  it("immediately resets the API when the connection's discovery changes", async () => {
    const { result, rerender } = renderServiceApi(testConnection);
    await waitFor(() => expect(result.current.data).toEqual(searchApi));

    rerender({
      connection: { ...testConnection, info: { ...testConnection.info, discovery: "http://other-discovery" } },
      name: "usdsearch",
    });

    expect(result.current.data).toBeUndefined();
    await waitFor(() => expect(result.current.data).toBeNull());

    rerender({ connection: testConnection, name: "usdsearch" });
    expect(result.current.data).toEqual(searchApi);

    rerender({ connection: undefined, name: "usdsearch" });
    expect(result.current.data).toBeUndefined();
  });

  it("ignores a late discovery response from the previous connection", async () => {
    let finishDiscovery!: (response: Response) => void;
    const pendingResponse = new Promise<Response>((resolve) => {
      finishDiscovery = resolve;
    });
    const respond = vi.fn(() => pendingResponse);
    server.use(http.get(discoveryUrl, respond));
    const { result, rerender, queryClient } = renderServiceApi(testConnection);
    await waitFor(() => expect(respond).toHaveBeenCalled());

    rerender({
      connection: { ...testConnection, info: { ...testConnection.info, discovery: "http://other-discovery" } },
      name: "usdsearch",
    });
    finishDiscovery(HttpResponse.json(testUsdSearchDiscovery));

    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    await waitFor(() => expect(result.current.data).toBeNull());
  });

  it("keeps results for different service names separate while sharing discovery", async () => {
    const respond = vi.fn(() =>
      HttpResponse.json({
        ...testUsdSearchDiscovery,
        services: [
          ...testUsdSearchDiscovery.services,
          {
            name: "archive-service",
            rest: {
              url: "http://archive",
              endpoints: [{ name: "archive", versions: { v1alpha: { path: "/v1alpha" } } }],
            },
          },
        ],
      })
    );
    server.use(http.get(discoveryUrl, respond));
    const { result, rerender } = renderServiceApi(testConnection);
    await waitFor(() => expect(result.current.data).toEqual(searchApi));

    rerender({ connection: testConnection, name: "archive" });
    expect(result.current.data).toBeUndefined();
    await waitFor(() =>
      expect(result.current.data).toEqual({
        baseUrl: "http://archive",
        versionPath: "/v1alpha",
        version: "v1alpha",
        url: "http://archive/v1alpha",
      })
    );

    rerender({ connection: testConnection, name: "usdsearch" });
    expect(result.current.data).toEqual(searchApi);
    expect(respond).toHaveBeenCalledTimes(1);
  });
});
