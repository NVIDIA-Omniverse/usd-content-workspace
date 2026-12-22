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
import { QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { MemoryRouter, MemoryRouterProps, useLocation, useNavigate } from "react-router-dom";
import { APP_CONFIG_QUERY_KEY } from "@/hooks/useAppConfig";
import { useSearchImage } from "@/hooks/useSearchImage";
import { searchQueryKey, useSearchQuery } from "@/hooks/useSearchQuery";
import { AppConfig } from "@/services/appConfigService";
import { SearchResponse, searchService } from "@/services/searchService";
import { useAppStore } from "@/state/appStore";
import { useFeatureFlagStore } from "@/state/featureFlagStore";
import { act, renderHook, waitFor } from "@/test-utils";
import { createTestHttpError, usdSearchServer as server, testUsdSearchDiscovery } from "@/test-utils/msw";
import { createTestAuth, createTestQueryClient } from "@/test-utils/utils";

const endpoint = "http://storage.local";
const discovery = "https://discovery.example.com";
const mockAuth = createTestAuth();

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    getApiOptions: () => ({
      discovery,
      auth: {
        get: () => mockAuth,
        set: vi.fn(),
      },
    }),
  };
});

const mocks = vi.hoisted(() => ({
  search: vi.fn(),
}));

vi.mock("@/services/searchService", async () => {
  const actual = await vi.importActual<typeof import("@/services/searchService")>("@/services/searchService");
  return {
    ...actual,
    searchService: vi.fn(actual.searchService),
  };
});

function page(hits: number, hasMore: boolean, nextCursor: string | null): SearchResponse {
  return {
    hits: Array.from({ length: hits }, (_, i) => ({ score: 1, source: { url: `omniverse://asset-${i}.usd` } })),
    nextCursor,
    hasMore,
  };
}

function createWrapper(
  initialEntries: MemoryRouterProps["initialEntries"] = ["/?query=asset"],
  queryClient = createTestQueryClient()
) {
  return ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={initialEntries}>
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    </MemoryRouter>
  );
}

describe("useSearchQuery", () => {
  let wrapper: ReturnType<typeof createWrapper>;

  beforeAll(() => server.listen());
  afterEach(() => server.resetHandlers());
  afterAll(() => server.close());

  beforeEach(() => {
    // Reset implementations and queued responses so they cannot leak between tests.
    vi.resetAllMocks();
    wrapper = createWrapper();
    vi.mocked(searchService).mockReturnValue({ search: mocks.search });
    useAppStore.getState().clearDiscoveryCache();
    useAppStore.getState().addConnection(endpoint, { auth: mockAuth, discovery });
  });

  it("sends authenticated searches to the URL advertised by the connection's discovery", async () => {
    const actual = await vi.importActual<typeof import("@/services/searchService")>("@/services/searchService");
    vi.mocked(searchService).mockImplementation(actual.searchService);
    let capturedAuth: string | null = null;
    let capturedBody: unknown;
    server.use(
      http.post("https://search.example.com/search_hybrid", async ({ request }) => {
        capturedAuth = request.headers.get("Authorization");
        capturedBody = await request.json();
        return HttpResponse.json({ hits: [{ score: 1, source: { url: "omniverse://server/asset.usd" } }] });
      })
    );

    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(capturedAuth).toBe(`Bearer ${mockAuth.accessToken}`);
    expect(capturedBody).toEqual(expect.objectContaining({ hybrid_text_query: "asset" }));
    expect(result.current.data?.pages[0].items).toEqual([
      expect.objectContaining({ resourceAddress: "omniverse://server/asset.usd" }),
    ]);
  });

  it.each(["", "?query=asset&fileType=usd"])(
    "sends the attached image in the request body without putting it in the URL (%s)",
    async (otherParams) => {
      const actual = await vi.importActual<typeof import("@/services/searchService")>("@/services/searchService");
      vi.mocked(searchService).mockImplementation(actual.searchService);
      const base64 = "++//AA==";
      let capturedBody: unknown;
      server.use(
        http.post("https://search.example.com/search_hybrid", async ({ request }) => {
          capturedBody = await request.json();
          return HttpResponse.json({ hits: [{ score: 1, source: { url: "omniverse://server/match.usd" } }] });
        })
      );
      const queryClient = createTestQueryClient();
      const { result } = renderHook(
        () => {
          const { setImage } = useSearchImage();
          const search = useSearchQuery(endpoint);
          return { ...search, setImage, location: useLocation() };
        },
        {
          wrapper: createWrapper([`/${otherParams}`], queryClient),
        }
      );

      act(() => result.current.setImage(base64));
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(result.current.location.search).toBe(otherParams);
      expect(capturedBody).toEqual(
        expect.objectContaining({
          vector_queries: expect.arrayContaining([
            { field_name: "siglip2-embedding.embedding", query_type: "image", query: base64 },
          ]),
          ...(otherParams ? { hybrid_text_query: "asset", file_extension_include: "usd" } : {}),
        })
      );
      expect(result.current.data?.pages[0].items[0].resourceAddress).toBe("omniverse://server/match.usd");
    }
  );

  it("keeps the query disabled when discovery does not advertise USD Search", async () => {
    server.use(
      http.get(`${discovery}/api/v2/services`, () => HttpResponse.json({ "schema-version": 2, services: [] }))
    );
    const queryClient = createTestQueryClient();
    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper(["/?query=asset"], queryClient),
    });

    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(result.current.status).toBe("pending");
    expect(result.current.fetchStatus).toBe("idle");
    expect(result.current.isError).toBe(false);
    expect(searchService).not.toHaveBeenCalled();
    expect(mocks.search).not.toHaveBeenCalled();
  });

  it("waits for search availability before starting a query", async () => {
    let finishDiscovery!: (response: Response) => void;
    const pendingDiscovery = new Promise<Response>((resolve) => {
      finishDiscovery = resolve;
    });
    server.use(http.get(`${discovery}/api/v2/services`, () => pendingDiscovery));
    mocks.search.mockResolvedValueOnce(page(1, false, null));
    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    expect(result.current.status).toBe("pending");
    expect(result.current.fetchStatus).toBe("idle");
    expect(mocks.search).not.toHaveBeenCalled();

    act(() => finishDiscovery(HttpResponse.json(testUsdSearchDiscovery)));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mocks.search).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ text: "asset" }), null);
  });

  it("automatically fetches every page until results are exhausted", async () => {
    mocks.search
      .mockResolvedValueOnce(page(1, true, "cursor-1"))
      .mockResolvedValueOnce(page(1, true, "cursor-2"))
      .mockResolvedValueOnce(page(1, false, null));

    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(3));

    expect(mocks.search).toHaveBeenCalledTimes(3);
    expect(mocks.search).toHaveBeenNthCalledWith(1, expect.objectContaining({ text: "asset" }), null);
    expect(mocks.search).toHaveBeenNthCalledWith(2, expect.objectContaining({ text: "asset" }), "cursor-1");
    expect(mocks.search).toHaveBeenNthCalledWith(3, expect.objectContaining({ text: "asset" }), "cursor-2");
    expect(result.current.hasNextPage).toBe(false);
    expect(result.current.errorDetails).toBeNull();
  });

  it("exposes unavailable-search details while retaining the original error", async () => {
    const error = createTestHttpError({ status: 503 });
    mocks.search.mockRejectedValueOnce(error);
    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(result.current.error).toBe(error);
    expect(result.current.errorDetails).toEqual({
      reason: "unavailable",
      title: "Search is temporarily unavailable",
      message: "USD Search couldn't process this query right now. Try again in a few minutes.",
    });
  });

  it("keeps loaded pages after a failure and resumes automatic pagination when retried", async () => {
    mocks.search
      .mockResolvedValueOnce(page(1, true, "cursor-1"))
      .mockRejectedValueOnce(new Error("Page unavailable"))
      .mockResolvedValueOnce(page(1, true, "cursor-2"))
      .mockResolvedValueOnce(page(1, false, null));
    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.isFetchNextPageError).toBe(true));
    expect(result.current.data?.pages).toHaveLength(1);
    expect(result.current.isFetching).toBe(false);
    expect(mocks.search).toHaveBeenCalledTimes(2);
    expect(result.current.errorDetails?.message).toBe("Error: Page unavailable");

    await act(async () => {
      await result.current.fetchNextPage();
    });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(3));
    expect(mocks.search).toHaveBeenCalledTimes(4);
    expect(mocks.search).toHaveBeenNthCalledWith(3, expect.anything(), "cursor-1");
    expect(mocks.search).toHaveBeenNthCalledWith(4, expect.anything(), "cursor-2");
    expect(result.current.hasNextPage).toBe(false);
    expect(result.current.isError).toBe(false);
    expect(result.current.errorDetails).toBeNull();
  });

  it("stops after the first page when results are exhausted", async () => {
    mocks.search.mockResolvedValueOnce(page(1, false, null));

    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    await new Promise((resolve) => setTimeout(resolve, 50));

    expect(mocks.search).toHaveBeenCalledTimes(1);
    expect(result.current.hasNextPage).toBe(false);
  });

  it("continues automatically through empty pages with a continuation cursor", async () => {
    mocks.search
      .mockResolvedValueOnce(page(0, true, "cursor-1"))
      .mockResolvedValueOnce(page(0, true, "cursor-2"))
      .mockResolvedValueOnce(page(1, false, null));

    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(3));
    expect(mocks.search).toHaveBeenCalledTimes(3);
    expect(result.current.data?.pages.flatMap((page) => page.items)).toHaveLength(1);
    expect(result.current.hasNextPage).toBe(false);
  });

  it.each(["/folder-a/", ""])("restarts a scoped search when the current folder changes from '%s'", async (folder) => {
    const queryClient = createTestQueryClient();
    useAppStore.getState().setCurrentFolder(endpoint, folder ? `${endpoint}${folder}` : "");
    const newFolderAsset = `${endpoint}/folder-b/asset.usd`;
    mocks.search
      .mockResolvedValueOnce(page(1, true, "folder-a-cursor-1"))
      .mockResolvedValueOnce(page(1, false, null))
      .mockResolvedValueOnce({
        ...page(0, false, null),
        hits: [{ score: 1, source: { url: newFolderAsset } }],
      });

    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper(["/?query=asset&scope=folder"], queryClient),
    });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(2));
    expect(mocks.search).toHaveBeenNthCalledWith(1, expect.objectContaining({ searchPath: folder || undefined }), null);
    expect(mocks.search).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ searchPath: folder || undefined }),
      "folder-a-cursor-1"
    );

    act(() => {
      useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/folder-b/`);
    });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(1));
    expect(result.current.data?.pages[0].items).toEqual([expect.objectContaining({ resourceAddress: newFolderAsset })]);
    expect(mocks.search).toHaveBeenCalledTimes(3);
    expect(mocks.search).toHaveBeenNthCalledWith(3, expect.objectContaining({ searchPath: "/folder-b/" }), null);
    expect(result.current.hasNextPage).toBe(false);
    queryClient.clear();
  });

  it("keeps global search results when the current folder changes", async () => {
    const queryClient = createTestQueryClient();
    useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/folder-a/`);
    mocks.search.mockResolvedValue(page(1, false, null));

    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper(["/?query=asset"], queryClient),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const initialData = result.current.data;

    act(() => {
      useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/folder-b/`);
    });

    expect(result.current.data).toBe(initialData);
    expect(result.current.isFetching).toBe(false);
    expect(mocks.search).toHaveBeenCalledTimes(1);
    expect(mocks.search).toHaveBeenCalledWith(expect.objectContaining({ searchPath: undefined }), null);
    queryClient.clear();
  });

  describe("enabling the query", () => {
    it("does not enable the query when folderScoped is true alone, with no free text and no structured filters", async () => {
      renderHook(() => useSearchQuery(endpoint), { wrapper: createWrapper(["/?scope=folder"]) });

      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(mocks.search).not.toHaveBeenCalled();
    });

    it("scopes an already-active search (free text) to the current folder once folderScoped is true", async () => {
      mocks.search.mockResolvedValueOnce(page(0, false, null));

      const { result } = renderHook(() => useSearchQuery(endpoint), {
        wrapper: createWrapper(["/?query=asset&scope=folder"]),
      });

      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(mocks.search).toHaveBeenCalledTimes(1);
    });

    it("enables the query when a structured filter is set, even with no free text and folderScoped false", async () => {
      mocks.search.mockResolvedValueOnce(page(0, false, null));

      const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper: createWrapper(["/?fileType=usd*"]) });

      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      expect(mocks.search).toHaveBeenCalledTimes(1);
    });

    it("does not fire a request with no free text, no filters, and folderScoped false", async () => {
      renderHook(() => useSearchQuery(endpoint), { wrapper: createWrapper(["/"]) });

      await new Promise((resolve) => setTimeout(resolve, 50));

      expect(mocks.search).not.toHaveBeenCalled();
    });
  });

  it("runs on an image alone and distinguishes images by their content", async () => {
    mocks.search.mockResolvedValueOnce(page(1, false, null));

    const image = { base64: "QUJD" };
    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper([{ pathname: "/", state: { searchImage: image.base64 } }]),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(mocks.search).toHaveBeenCalledWith(expect.objectContaining({ text: "", imageBase64: "QUJD" }), null);
    expect(searchQueryKey(endpoint, "", undefined, undefined, "QUJD")).toEqual(
      searchQueryKey(endpoint, "", undefined, undefined, image.base64)
    );
    expect(searchQueryKey(endpoint, "", undefined, undefined, "QUJD")).not.toEqual(
      searchQueryKey(endpoint, "", undefined, undefined, "REVG")
    );
  });

  it("does not run without text, filters, or an image", () => {
    renderHook(() => useSearchQuery(endpoint), { wrapper: createWrapper(["/"]) });

    expect(mocks.search).not.toHaveBeenCalled();
  });

  it("does not run when disabled, even with an active search in the URL", () => {
    const { result } = renderHook(() => useSearchQuery(endpoint, false), { wrapper });

    expect(result.current.isFetching).toBe(false);
    expect(mocks.search).not.toHaveBeenCalled();
  });

  it.each([
    { search: "?query=asset" },
    { search: "?fileType=usd*" },
    { state: { searchImage: "QUJD" } },
    { search: "?query=asset&fileType=usd*&scope=folder", state: { searchImage: "QUJD" } },
  ])("does not start a query when the search feature is disabled (%j)", (location) => {
    const queryClient = createTestQueryClient({ features: { archiveService: true, usdSearch: false } });
    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper([{ pathname: "/", ...location }], queryClient),
    });

    expect(result.current.fetchStatus).toBe("idle");
    expect(searchService).not.toHaveBeenCalled();
    expect(mocks.search).not.toHaveBeenCalled();
  });

  it("starts the existing search when the feature is enabled through an override", async () => {
    const queryClient = createTestQueryClient({ features: { archiveService: true, usdSearch: false } });
    mocks.search.mockResolvedValueOnce(page(1, false, null));
    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper(["/?query=asset"], queryClient),
    });
    expect(result.current.fetchStatus).toBe("idle");

    act(() => useFeatureFlagStore.getState().setOverride("usdSearch", true));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mocks.search).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ text: "asset" }), null);
  });

  it("does not paginate a response that arrives after the search feature is disabled", async () => {
    let completePage!: (response: SearchResponse) => void;
    mocks.search.mockReturnValueOnce(
      new Promise<SearchResponse>((resolve) => {
        completePage = resolve;
      })
    );
    const { result } = renderHook(() => useSearchQuery(endpoint), { wrapper });
    await waitFor(() => expect(mocks.search).toHaveBeenCalledOnce());

    act(() => useFeatureFlagStore.getState().setOverride("usdSearch", false));
    act(() => completePage(page(1, true, "cursor-1")));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.hasNextPage).toBe(true);
    expect(result.current.fetchStatus).toBe("idle");
    expect(mocks.search).toHaveBeenCalledOnce();
  });

  it("reads updated search criteria from navigation and restores them on Back", async () => {
    useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/models/`);
    mocks.search.mockResolvedValue(page(1, false, null));
    const { result } = renderHook(() => ({ ...useSearchQuery(endpoint), navigate: useNavigate() }), {
      wrapper: createWrapper([
        { pathname: "/", search: "?query=chair&fileType=usd&scope=folder", state: { searchImage: "QUJD" } },
      ]),
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const firstSearch = {
      text: "chair",
      filters: { fileType: "usd" },
      searchPath: "/models/",
      imageBase64: "QUJD",
    };
    expect(mocks.search).toHaveBeenLastCalledWith(expect.objectContaining(firstSearch), null);

    act(() => void result.current.navigate("/?query=table&createdBy=alice", { state: { searchImage: "REVG" } }));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mocks.search).toHaveBeenLastCalledWith(
      expect.objectContaining({
        text: "table",
        filters: { createdBy: "alice" },
        searchPath: undefined,
        imageBase64: "REVG",
      }),
      null
    );

    act(() => void result.current.navigate(-1));

    await waitFor(() => expect(mocks.search).toHaveBeenCalledTimes(3));
    expect(mocks.search).toHaveBeenLastCalledWith(expect.objectContaining(firstSearch), null);
  });

  it("passes the configured cutoff through pagination and starts fresh when it changes", async () => {
    const queryClient = createTestQueryClient();
    const config: AppConfig = {
      defaultDiscovery: "",
      references: [],
      requestTimeout: 30000,
      batchSize: 25,
      features: { archiveService: true, usdSearch: true },
      usdSearch: { cutoffThreshold: 0 },
    };
    queryClient.setQueryData(APP_CONFIG_QUERY_KEY, config);
    mocks.search
      .mockResolvedValueOnce(page(1, true, "cursor-1"))
      .mockResolvedValueOnce(page(1, false, null))
      .mockResolvedValueOnce(page(1, false, null));

    const { result } = renderHook(() => useSearchQuery(endpoint), {
      wrapper: createWrapper([{ pathname: "/", state: { searchImage: "QUJD" } }], queryClient),
    });

    await waitFor(() => expect(result.current.data?.pages).toHaveLength(2));
    expect(mocks.search).toHaveBeenNthCalledWith(1, expect.objectContaining({ cutoffThreshold: 0 }), null);
    expect(mocks.search).toHaveBeenNthCalledWith(2, expect.objectContaining({ cutoffThreshold: 0 }), "cursor-1");

    act(() => {
      queryClient.setQueryData(APP_CONFIG_QUERY_KEY, { ...config, usdSearch: { cutoffThreshold: 1.5 } });
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.data?.pages).toHaveLength(1));
    expect(mocks.search).toHaveBeenNthCalledWith(3, expect.objectContaining({ cutoffThreshold: 1.5 }), null);
    queryClient.clear();
  });
});
