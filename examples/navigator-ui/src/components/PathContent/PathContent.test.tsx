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
import { act, waitFor } from "@testing-library/react";
import { MemoryRouter, MemoryRouterProps } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { FolderContent } from "@/hooks/useFolderContentQuery";
import { useServiceApiQuery } from "@/hooks/useServiceApiQuery";
import { PathMetadata } from "@/services/storage/metadataService";
import { Connection, useAppStore } from "@/state/appStore";
import { useFeatureFlagStore } from "@/state/featureFlagStore";
import { createFolderListItem, createSearchResultListItem } from "@/state/path";
import { render, screen, userEvent } from "@/test-utils";
import { mockGetBoundingClientRect } from "@/test-utils/element";
import { testConnection } from "@/test-utils/msw";
import { createTestQueryClient } from "@/test-utils/utils";
import { PathContent } from "./PathContent";

const mocks = vi.hoisted(() => {
  return {
    useActiveConnection: vi.fn(),
    useConnection: vi.fn(),
    useFolderContentQuery: vi.fn(),
    useSearchQuery: vi.fn(),
    useNotifications: vi.fn(),
    useClipboard: vi.fn(),
    useSetSelectedPaths: vi.fn(() => vi.fn()),
    useApi: vi.fn(),
    useFileDownload: vi.fn(),
    getPathMetadata: vi.fn(() => {
      return {
        acl: {
          value: ["read", "write"],
          etag: "",
        },
        tags: {
          value: {},
          etag: "",
        },
        thumbnails: [],
      } satisfies PathMetadata;
    }),
  };
});

vi.mock("@/state/appStore", async (importOriginal) => {
  const appStore = await importOriginal<typeof import("@/state/appStore")>();
  return {
    ...appStore,
    useActiveConnection: mocks.useActiveConnection,
    useConnection: mocks.useActiveConnection,
    useSetSelectedPaths: mocks.useSetSelectedPaths,
  };
});

vi.mock("@/hooks/useFolderContentQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useFolderContentQuery: mocks.useFolderContentQuery,
}));

vi.mock("@/hooks/useSearchQuery", async (importOriginal) => ({
  ...(await importOriginal()),
  useSearchQuery: mocks.useSearchQuery,
}));

const searchApi = { baseUrl: "http://search", versionPath: "/", version: "v3", url: "http://search/" };

vi.mock("@/hooks/useServiceApiQuery", () => ({
  useServiceApiQuery: vi.fn(),
}));

vi.mock("@/hooks/useNotifications", () => ({
  useNotifications: mocks.useNotifications,
}));

vi.mock("@mantine/hooks", async (importOriginal) => {
  const hooks = await importOriginal<typeof import("@mantine/hooks")>();
  return {
    ...hooks,
    useClipboard: mocks.useClipboard,
  };
});

vi.mock("@/hooks/useFileDownload", () => ({
  useFileDownload: mocks.useFileDownload,
}));

vi.mock("@/hooks/usePathMetadata", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/hooks/usePathMetadata")>()),
  getPathMetadata: mocks.getPathMetadata,
}));

describe("PathContent", () => {
  const mockConnection: Partial<Connection> = {
    ...testConnection,
    currentFolder: "test-folder",
  };

  const mockShow = vi.fn();
  const mockStorageApi = {
    download: vi.fn(),
  };

  const component = (initialEntries?: MemoryRouterProps["initialEntries"], usdSearch = true) => (
    <MemoryRouter initialEntries={initialEntries}>
      <QueryClientProvider client={createTestQueryClient({ features: { archiveService: true, usdSearch } })}>
        <PathContent />
      </QueryClientProvider>
    </MemoryRouter>
  );

  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(useServiceApiQuery, { partial: true }).mockImplementation((_connection, name) => ({
      data: name === "usdsearch" ? searchApi : null,
    }));

    mocks.useNotifications.mockReturnValue({
      show: mockShow,
    });

    mocks.useApi.mockReturnValue(mockStorageApi);
    mocks.useFileDownload.mockReturnValue({
      enqueue: vi.fn(),
      isInQueue: vi.fn(() => false),
    });

    mockGetBoundingClientRect((element) => element.getAttribute("aria-label") === "Folder content");
  });

  afterEach(() => {
    const initialState = useAppStore.getInitialState();
    useAppStore.setState(initialState, true);
  });

  it("shows message when there is no active connection", () => {
    mocks.useActiveConnection.mockReturnValue(null);
    render(component());
    expect(screen.getByText("No active connection.")).toBeVisible();
  });

  it("shows loading indicator when fetching data", () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isFetching: true,
      isFetchingNextPage: false,
      data: { pages: [] },
    });
    render(component());
    expect(screen.getByRole("progressbar", { name: /Loading test-folder content/i })).toBeInTheDocument();
  });

  it("shows error message when fetching fails", () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isError: true,
      isFetching: false,
      data: { pages: [] },
      errorDetails: { reason: "failed", title: "Failed to load test-folder content", message: "Test error." },
    });
    render(component());
    expect(screen.getByText("Failed to load test-folder content")).toBeVisible();
    expect(screen.getByText("Test error.")).toBeVisible();
  });

  it("renders the missing-folder details provided by the query", () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isError: true,
      isFetching: false,
      data: { pages: [] },
      errorDetails: {
        reason: "not-found",
        title: "Folder not found",
        message: "test-folder no longer exists or has been removed.",
      },
    });
    render(component());
    expect(screen.getByText("Folder not found")).toBeVisible();
    expect(screen.getByText("test-folder no longer exists or has been removed.")).toBeVisible();
  });

  it("disables the main content context menu when the folder is not found", async () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isError: true,
      isFetching: false,
      data: { pages: [] },
      errorDetails: {
        reason: "not-found",
        title: "Folder not found",
        message: "test-folder no longer exists or has been removed.",
      },
    });
    useAppStore
      .getState()
      .copyToClipboard(testConnection.endpoint, "/source/", [createFolderListItem("/source/folder/")]);
    render(component());

    expect(screen.getByText("Folder not found")).toBeVisible();
    await userEvent.pointer({ keys: "[MouseRight]", target: screen.getByLabelText("test-folder content") });

    for (const name of ["Paste", "New folder", "Upload folder", "Upload files"]) {
      expect(await screen.findByRole("button", { name })).toBeDisabled();
    }
    expect(mocks.getPathMetadata).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "New folder" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("displays a new folder modal", async () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isLoading: false,
      data: {
        pages: [
          {
            files: new Map(),
            folders: new Map(),
          } as FolderContent,
        ],
      },
      fetchNextPage: vi.fn(),
      hasNextPage: false,
      isSuccess: true,
    });

    render(component());

    const folderContent = await screen.findByLabelText("test-folder content");
    await userEvent.pointer({ keys: "[MouseRight>]", target: folderContent });

    const newFolderOption = await screen.findByText("New folder");
    await userEvent.click(newFolderOption);

    const newFolderModal = await screen.findByRole("dialog", { name: "New Folder" });
    await waitFor(() => expect(newFolderModal).toBeVisible());
  });

  it("does not display folder context menu when viewing connection content", async () => {
    mocks.useActiveConnection.mockReturnValue({
      currentFolder: "",
      endpoint: "test-endpoint",
      info: {
        discovery: "http://discovery",
        auth: null,
      },
    });

    mocks.useFolderContentQuery.mockReturnValue({
      isLoading: false,
      data: {
        pages: [
          {
            isRoot: true,
            files: new Map(),
            folders: new Map(),
          } as FolderContent,
        ],
      },
    });

    render(component());

    const table = await screen.findByRole("table");
    await userEvent.pointer({ keys: "[MouseRight>]", target: table });

    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
  });

  it("changes layout", async () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isLoading: false,
      data: {
        pages: [
          {
            isRoot: true,
            files: new Map(),
            folders: new Map(),
          } as FolderContent,
        ],
      },
    });
    render(component());

    const changeLayout = await screen.findByRole("button", { name: "Change view layout to grid" });

    await userEvent.click(changeLayout);
    const grid = await screen.findByRole("grid");
    expect(grid).toBeVisible();

    await userEvent.click(changeLayout);
    const table = await screen.findByRole("table");
    expect(table).toBeVisible();
  });

  it("toggles detail panel", async () => {
    mocks.useActiveConnection.mockReturnValue(mockConnection);
    mocks.useFolderContentQuery.mockReturnValue({
      isLoading: false,
      data: {
        pages: [
          {
            isRoot: true,
            files: new Map(),
            folders: new Map(),
          } as FolderContent,
        ],
      },
    });
    render(component());

    const toggleDetails = await screen.findByRole("button", { name: "Hide details panel" });

    await userEvent.click(toggleDetails);
    expect(useAppStore.getState().detailsPanel).toBe(false);

    await userEvent.click(toggleDetails);
    expect(useAppStore.getState().detailsPanel).toBe(true);
  });

  describe("search", () => {
    beforeEach(() => {
      mocks.useActiveConnection.mockReturnValue(mockConnection);
      mocks.useFolderContentQuery.mockReturnValue({
        isFetching: false,
        hasNextPage: false,
        data: { pages: [{ files: new Map(), folders: new Map() } as FolderContent] },
      });
    });

    it.each([
      { search: "?query=asset" },
      { search: "?fileType=usd*" },
      { state: { searchImage: "QUJD" } },
      { search: "?query=asset&fileType=usd*&scope=folder", state: { searchImage: "QUJD" } },
    ])("keeps folder browsing active when search is disabled (%j)", (location) => {
      render(component([{ pathname: "/", ...location }], false));

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
      expect(mocks.useSearchQuery).not.toHaveBeenCalled();
      expect(useServiceApiQuery).toHaveBeenCalledWith(undefined, "usdsearch");
    });

    it("returns to folder browsing immediately when search is disabled and restores results when enabled", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });
      render(component(["/?query=asset"]));
      expect(screen.getByLabelText("Search results content")).toBeVisible();

      act(() => useFeatureFlagStore.getState().setOverride("usdSearch", false));

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();

      act(() => useFeatureFlagStore.getState().reset("usdSearch"));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
      expect(screen.queryByLabelText("test-folder content")).not.toBeInTheDocument();
    });

    it.each(["/?query=asset", "/?fileType=usd*", "/?query=asset&fileType=usd*&scope=folder"])(
      "keeps folder browsing available for %s when discovery does not advertise USD Search",
      (url) => {
        vi.mocked(useServiceApiQuery, { partial: true }).mockReturnValue({ data: null });

        render(component([url]));

        expect(screen.getByLabelText("test-folder content")).toBeVisible();
        expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
        expect(mocks.useSearchQuery).not.toHaveBeenCalled();
      }
    );

    it("ignores an attached search image on a connection without USD Search", () => {
      vi.mocked(useServiceApiQuery, { partial: true }).mockReturnValue({ data: null });
      render(component(["/?image=QUJD"]));

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
      expect(mocks.useSearchQuery).not.toHaveBeenCalled();
    });

    it("renders PathContentBody when there is no search query", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component());

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
    });

    it("renders SearchResultsBody when a search query is active", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?query=asset"]));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
      expect(screen.queryByLabelText("test-folder content")).not.toBeInTheDocument();
    });

    it("renders SearchResultsBody when a structured filter is active with no free-text query", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?fileType=usd*"]));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
      expect(mocks.useSearchQuery).toHaveBeenCalledWith(mockConnection.endpoint);
    });

    it("renders PathContentBody, not search results, when folder scope alone is active with no query or filters", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?scope=folder"]));

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
    });

    it("renders search results for combined text, filters, and folder scope", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?query=asset&createdBy=alice&scope=folder"]));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
      expect(mocks.useSearchQuery).toHaveBeenCalledWith(mockConnection.endpoint);
    });

    it("renders an image-only search from navigation state", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });
      render(component([{ pathname: "/", state: { searchImage: "QUJD" } }]));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
      expect(mocks.useSearchQuery).toHaveBeenCalledWith(mockConnection.endpoint);
      expect(screen.getByText("No assets matched the image.")).toBeVisible();
    });

    it("shows a filter-specific empty-results message when there is no free-text query", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?fileType=usd*"]));

      expect(screen.getByText("No results found")).toBeVisible();
      expect(screen.getByText("No assets matched the active filters.")).toBeVisible();
    });

    it("keeps the search results view active after the query is cleared, as long as a filter remains", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?createdBy=alice"]));

      expect(screen.getByLabelText("Search results content")).toBeVisible();
    });

    it("returns to the folder listing once both the query and all filters are cleared", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/"]));

      expect(screen.getByLabelText("test-folder content")).toBeVisible();
      expect(screen.queryByLabelText("Search results content")).not.toBeInTheDocument();
    });

    it.each([
      { isFetching: true, hasNextPage: false },
      { isFetching: false, hasNextPage: true },
    ])("keeps loading without an empty-results message while pages remain (%j)", (loadingState) => {
      mocks.useSearchQuery.mockReturnValue({ ...loadingState, data: { pages: [] } });

      render(component(["/?query=asset"]));

      expect(screen.getByRole("progressbar", { name: /Loading search results/i })).toBeInTheDocument();
      expect(screen.queryByText("No results found")).not.toBeInTheDocument();
    });

    it("shows an empty-results state distinct from the error state", () => {
      mocks.useSearchQuery.mockReturnValue({ isFetching: false, hasNextPage: false, data: { pages: [] } });

      render(component(["/?query=asset"]));

      expect(screen.getByText("No results found")).toBeVisible();
      expect(screen.getByText((text) => text.includes("asset"))).toBeVisible();
    });

    it("shows an error state when the search fails", () => {
      mocks.useSearchQuery.mockReturnValue({
        isFetching: false,
        isError: true,
        hasNextPage: false,
        data: { pages: [] },
        errorDetails: { reason: "failed", title: "Failed to search", message: "Search backend unavailable" },
      });

      render(component(["/?query=asset"]));

      expect(screen.getByText("Failed to search")).toBeVisible();
      expect(screen.getByText("Search backend unavailable")).toBeVisible();
      expect(screen.queryByText("No results found")).not.toBeInTheDocument();
    });

    it("renders the unavailable-search details provided by the query", () => {
      mocks.useSearchQuery.mockReturnValue({
        isFetching: false,
        isError: true,
        hasNextPage: false,
        data: { pages: [] },
        errorDetails: {
          reason: "unavailable",
          title: "Search is temporarily unavailable",
          message: "USD Search couldn't process this query right now. Try again in a few minutes.",
        },
      });

      render(component(["/?query=asset"]));

      expect(screen.getByText("Search is temporarily unavailable")).toBeVisible();
      expect(
        screen.getByText("USD Search couldn't process this query right now. Try again in a few minutes.")
      ).toBeVisible();
      expect(screen.queryByText("Failed to search")).not.toBeInTheDocument();
    });

    it.each([true, false])(
      "keeps loaded rows and retries after a search error (next page: %s)",
      async (isFetchNextPageError) => {
        const fetchNextPage = vi.fn();
        const refetch = vi.fn();
        mocks.useSearchQuery.mockReturnValue({
          isFetching: false,
          isError: true,
          isFetchNextPageError,
          hasNextPage: true,
          data: { pages: [{ items: [createSearchResultListItem({ url: "test-folder/asset.usd", score: 1 })] }] },
          errorDetails: { reason: "failed", title: "Failed to search", message: "Search backend unavailable" },
          fetchNextPage,
          refetch,
        });

        render(component(["/?query=asset"]));

        expect(screen.getByRole("row", { name: "asset.usd" })).toBeVisible();
        expect(screen.getByText("1 item")).toBeVisible();
        expect(screen.getByRole("alert")).toHaveTextContent("Some search results could not be loaded");
        expect(screen.queryByRole("progressbar", { name: "Loading search results" })).not.toBeInTheDocument();
        expect(screen.queryByText("Failed to search")).not.toBeInTheDocument();
        await userEvent.click(screen.getByRole("button", { name: "Retry search" }));
        expect(isFetchNextPageError ? fetchNextPage : refetch).toHaveBeenCalledOnce();
        expect(isFetchNextPageError ? refetch : fetchNextPage).not.toHaveBeenCalled();
      }
    );

    it("offers retry when an empty page was followed by an error", () => {
      mocks.useSearchQuery.mockReturnValue({
        isFetching: false,
        isError: true,
        isFetchNextPageError: true,
        hasNextPage: true,
        data: { pages: [{ items: [] }] },
        errorDetails: { reason: "failed", title: "Failed to search", message: "Search backend unavailable" },
      });

      render(component(["/?query=asset"]));

      expect(screen.getByRole("button", { name: "Retry search" })).toBeVisible();
      expect(screen.queryByText("No results found")).not.toBeInTheDocument();
    });

    it("renders search result rows when results are returned", () => {
      mocks.useSearchQuery.mockReturnValue({
        isFetching: false,
        hasNextPage: false,
        data: {
          pages: [
            {
              items: [
                {
                  name: "asset.usd",
                  location: "test-folder",
                  type: "File",
                  isFolderLike: false,
                  displayedType: "USD",
                  bytes: 100,
                  size: "100 Bytes",
                  modified: "",
                  resourceAddress: "test-folder/asset.usd",
                  resourceIdentity: "test-folder/asset.usd",
                  metadata: { dataObjectSize: 100 },
                },
              ],
            },
          ],
        },
      });

      render(component(["/?query=asset"]));

      expect(screen.getByRole("row", { name: "asset.usd" })).toBeVisible();
      expect(screen.getByText("1 item")).toBeVisible();
    });
  });
});
