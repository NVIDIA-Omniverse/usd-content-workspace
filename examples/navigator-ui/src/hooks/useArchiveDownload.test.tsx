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
import { act, cleanup, renderHook, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MantineProvider } from "@mantine/core";
import { notifications, Notifications } from "@mantine/notifications";
import { AppConfigProvider } from "@/providers/AppConfigProvider";
import { Connection } from "@/state/appStore";
import { createMockFile } from "@/test-utils/mockPath";
import { testConnection } from "@/test-utils/msw";
import { createTestQueryClient } from "@/test-utils/utils";
import { useArchiveDownload } from "./useArchiveDownload";

const mockGetApi = vi.fn();
const mockPrepare = vi.fn();
const mockTriggerFormDownload = vi.fn<(params: unknown) => void>();
const mockIsUsable = vi.fn<(url: string) => boolean>();

vi.mock("./useServiceApi", () => ({
  useServiceApi: () => ({ getApi: mockGetApi, createServiceApi: vi.fn() }),
}));

const mockCreate = vi.fn((_url: string, _options: unknown) => ({}));

vi.mock("@/services/api", () => ({
  create: (url: string, options: unknown) => mockCreate(url, options),
  getApiOptions: (connection: Connection) => ({ endpoint: connection.endpoint }),
}));

vi.mock("@/services/archiveService", () => ({
  archiveService: () => ({ prepare: mockPrepare }),
  triggerFormDownload: (params: unknown) => mockTriggerFormDownload(params),
  isArchiveServiceUsable: (url: string) => mockIsUsable(url),
  toArchiveItems: (paths: { isFolderLike: boolean; resourceAddress: string }[]) =>
    paths.map((path) => ({ type: path.isFolderLike ? "folder" : "file", address: path.resourceAddress })),
}));

const fakeApi = { url: "https://archive.test/v1alpha/", baseUrl: "https://archive.test", versionPath: "/v1alpha/" };
let queryClient = createTestQueryClient();

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>
    <MantineProvider>
      <AppConfigProvider>{children}</AppConfigProvider>
      <Notifications />
    </MantineProvider>
  </QueryClientProvider>
);

describe("useArchiveDownload", () => {
  // Unmount before the shared Zustand reset can restart discovery in mounted hooks.
  afterEach(cleanup);

  beforeEach(() => {
    vi.clearAllMocks();
    queryClient = createTestQueryClient();
    notifications.clean();
    mockGetApi.mockResolvedValue(fakeApi);
    mockIsUsable.mockReturnValue(true);
    mockPrepare.mockResolvedValue({ downloadAction: "/v1alpha/archive/download", expiresAt: "2026-01-01T00:00:00Z" });
  });

  it("is available when discovery advertises a same-site archive service", async () => {
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));
  });

  it("skips discovery and preparation when disabled in deployment configuration", () => {
    queryClient = createTestQueryClient({ features: { archiveService: false, usdSearch: true } });
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });

    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(result.current.available).toBe(false);
    expect(mockGetApi).not.toHaveBeenCalled();
    expect(mockPrepare).not.toHaveBeenCalled();
    expect(mockTriggerFormDownload).not.toHaveBeenCalled();
  });

  it("blocks new downloads when overridden and restores availability on reset", async () => {
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => window.navigatorFeatures!.set("archiveService", false));
    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(result.current.available).toBe(false);
    expect(mockPrepare).not.toHaveBeenCalled();

    act(() => window.navigatorFeatures!.reset("archiveService"));
    await waitFor(() => expect(result.current.available).toBe(true));
    expect(mockGetApi).toHaveBeenCalledOnce();
    act(() => result.current.download([createMockFile("a/file.txt")]));
    await waitFor(() => expect(mockTriggerFormDownload).toHaveBeenCalledOnce());
  });

  it("ignores a discovery result that arrives after disabling the service", async () => {
    const discovery = Promise.withResolvers<typeof fakeApi>();
    mockGetApi.mockReturnValue(discovery.promise);
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });

    act(() => window.navigatorFeatures!.set("archiveService", false));
    await act(async () => {
      discovery.resolve(fakeApi);
      await discovery.promise;
    });

    expect(result.current.available).toBe(false);
    act(() => result.current.download([createMockFile("a/file.txt")]));
    expect(mockPrepare).not.toHaveBeenCalled();
  });

  it("cancels pending preparations and ignores late results when disabled", async () => {
    const preparation = Promise.withResolvers<{ downloadAction: string }>();
    mockPrepare.mockReturnValue(preparation.promise);
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));
    const signal = mockPrepare.mock.calls[0][2] as AbortSignal;
    act(() => window.navigatorFeatures!.set("archiveService", false));

    expect(signal.aborted).toBe(true);
    expect(await screen.findByText("Cancelled because Archive service downloads were turned off.")).toBeVisible();
    await act(async () => {
      preparation.resolve({ downloadAction: "/v1alpha/archive/download" });
      await preparation.promise;
    });
    expect(mockTriggerFormDownload).not.toHaveBeenCalled();
  });

  it("preserves a completed download's manual retry link when the service is disabled", async () => {
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));
    act(() => result.current.download([createMockFile("a/file.txt")]));
    const link = await screen.findByText("click here");
    expect(mockTriggerFormDownload).toHaveBeenCalledOnce();

    act(() => window.navigatorFeatures!.set("archiveService", false));
    await userEvent.click(link);
    expect(mockTriggerFormDownload).toHaveBeenCalledTimes(2);
  });

  it("is unavailable without a connection", async () => {
    const { result } = renderHook(() => useArchiveDownload(undefined), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(false));
    expect(mockGetApi).not.toHaveBeenCalled();
  });

  it("resolves the archive service and sends requests through the given connection", async () => {
    const otherConnection: Connection = {
      ...testConnection,
      endpoint: "http://other-endpoint",
      info: { auth: null, discovery: "http://other-discovery" },
    };
    const { result } = renderHook(() => useArchiveDownload(otherConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(mockGetApi).toHaveBeenCalledWith("http://other-discovery", "archive", { endpoint: "http://other-endpoint" });
    expect(mockCreate).toHaveBeenCalledWith(fakeApi.url, { endpoint: "http://other-endpoint" });
    expect(await screen.findByText(/Download started/)).toBeVisible();
  });

  it("re-resolves the archive service when the connection changes", async () => {
    const otherConnection: Connection = {
      ...testConnection,
      endpoint: "http://other-endpoint",
      info: { auth: null, discovery: "http://other-discovery" },
    };
    const { result, rerender } = renderHook(({ connection }) => useArchiveDownload(connection), {
      wrapper,
      initialProps: { connection: testConnection },
    });
    await waitFor(() => expect(result.current.available).toBe(true));

    rerender({ connection: otherConnection });

    expect(result.current.available).toBe(false);

    await waitFor(() =>
      expect(mockGetApi).toHaveBeenLastCalledWith("http://other-discovery", "archive", {
        endpoint: "http://other-endpoint",
      })
    );
  });

  it("is unavailable when the archive service is not advertised", async () => {
    mockGetApi.mockResolvedValue(null);
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(mockGetApi).toHaveBeenCalled());
    expect(result.current.available).toBe(false);
  });

  it("is unavailable when discovery fails", async () => {
    mockGetApi.mockRejectedValue(new Error("Discovery failed"));
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });

    await waitFor(() => expect(queryClient.isFetching()).toBe(0));
    expect(result.current.available).toBe(false);
  });

  it("is unavailable when the archive service is on a different origin", async () => {
    mockIsUsable.mockReturnValue(false);
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(mockIsUsable).toHaveBeenCalled());
    expect(result.current.available).toBe(false);
  });

  it("starts the native download as soon as preparation finishes", async () => {
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(await screen.findByText(/Download started/)).toBeVisible();
    expect(mockTriggerFormDownload).toHaveBeenCalledTimes(1);
    expect(mockTriggerFormDownload).toHaveBeenCalledWith({
      action: "https://archive.test/v1alpha/archive/download",
      items: [{ type: "file", address: "a/file.txt" }],
      archiveName: "file.txt",
    });
  });

  it("re-triggers the native download when the manual link is clicked", async () => {
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));

    const link = await screen.findByText("click here");
    await userEvent.click(link);

    expect(mockTriggerFormDownload).toHaveBeenCalledTimes(2);
  });

  it("cancels the preparation when the cancel button is clicked", async () => {
    mockPrepare.mockReturnValue(new Promise<never>(() => undefined));
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(await screen.findByText("Preparing archive…")).toBeVisible();

    const cancelButton = await screen.findByRole("button", { name: "Cancel" });
    await userEvent.click(cancelButton);

    expect(await screen.findByText("Cancelled.")).toBeVisible();
    expect(mockTriggerFormDownload).not.toHaveBeenCalled();
  });

  it("shows the failure detail when preparation fails", async () => {
    mockPrepare.mockRejectedValue(new Error("too many items (max 10000)"));
    const { result } = renderHook(() => useArchiveDownload(testConnection), { wrapper });
    await waitFor(() => expect(result.current.available).toBe(true));

    act(() => result.current.download([createMockFile("a/file.txt")]));

    expect(await screen.findByText("too many items (max 10000)")).toBeVisible();
    expect(mockTriggerFormDownload).not.toHaveBeenCalled();
  });
});
