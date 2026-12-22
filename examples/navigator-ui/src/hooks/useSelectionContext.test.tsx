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
import { MemoryRouter, MemoryRouterProps, useNavigate } from "react-router-dom";
import { useAppStore, useConnection } from "@/state/appStore";
import { act, renderHook } from "@/test-utils";
import { createMockFile } from "@/test-utils/mockPath";
import { useSelectionContext } from "./useSelectionContext";

const endpoint = "http://storage";
const file = createMockFile(`${endpoint}/folder/file.usd`);

function renderContext(initialEntries: MemoryRouterProps["initialEntries"] = ["/"], searchAvailable = true) {
  return renderHook(
    () => ({
      ...useSelectionContext(useConnection(endpoint), searchAvailable),
      navigate: useNavigate(),
    }),
    {
      wrapper: ({ children }: { children: ReactNode }) => (
        <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
      ),
    }
  );
}

function selectFile() {
  act(() => useAppStore.getState().setSelectedPaths(endpoint, [file]));
}

function selection() {
  return [...useAppStore.getState().connections[endpoint].selectedPaths];
}

describe("useSelectionContext", () => {
  beforeEach(() => {
    useAppStore.setState(useAppStore.getInitialState());
    useAppStore.getState().addConnection(endpoint, { discovery: "http://discovery", auth: null });
    useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/folder/`);
  });

  it("clears selection when navigating to another folder", () => {
    const { result } = renderContext();
    selectFile();

    act(() => useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/other/`));

    expect(result.current.isSearchActive).toBe(false);
    expect(selection()).toEqual([]);
  });

  it.each(["/?query=car", "/?fileType=usd", "/?scope=folder&query=car"])(
    "clears selection when search criteria change to %s and when returning with Back",
    (url) => {
      const { result } = renderContext();
      selectFile();

      act(() => void result.current.navigate(url));
      expect(result.current.isSearchActive).toBe(true);
      expect(selection()).toEqual([]);
      selectFile();

      act(() => void result.current.navigate(-1));
      expect(result.current.isSearchActive).toBe(false);
      expect(selection()).toEqual([]);
    }
  );

  it.each(["/?query=chair", "/?query=car&fileType=usd", "/?query=car&scope=folder"])(
    "clears an existing search selection when changing criteria to %s",
    (url) => {
      const { result } = renderContext(["/?query=car"]);
      selectFile();

      act(() => void result.current.navigate(url));

      expect(result.current.isSearchActive).toBe(true);
      expect(selection()).toEqual([]);
    }
  );

  it("clears selection when the search image changes or history restores another image", () => {
    const { result } = renderContext([{ pathname: "/", state: { searchImage: "QUJD" } }]);
    expect(result.current.isSearchActive).toBe(true);
    selectFile();

    act(() => void result.current.navigate("/", { state: { searchImage: "REVG" } }));
    expect(selection()).toEqual([]);
    selectFile();

    act(() => void result.current.navigate(-1));
    expect(selection()).toEqual([]);
    selectFile();

    act(() => void result.current.navigate("/"));
    expect(result.current.isSearchActive).toBe(false);
    expect(selection()).toEqual([]);
  });

  it.each(["/", "/?query=car&fileType=usd"])("preserves selection when the same view remounts: %s", (url) => {
    const first = renderContext([url]);
    selectFile();
    first.unmount();

    renderContext([url]);

    expect(selection()).toEqual([file]);
  });

  it("preserves selection when unrelated URL state changes or filter params are reordered", () => {
    const { result, rerender } = renderContext(["/?query=car&fileType=usd&tags=vehicle"]);
    selectFile();

    act(() => void result.current.navigate("/?tags=vehicle&fileType=usd&query=car&other=keep#details"));
    rerender();

    expect(selection()).toEqual([file]);
  });

  it.each([false, true])("clears selection on folder changes only for scoped searches (scoped: %s)", (scoped) => {
    renderContext([`/?query=car${scoped ? "&scope=folder" : ""}`]);
    selectFile();

    act(() => useAppStore.getState().setCurrentFolder(endpoint, `${endpoint}/other/`));

    expect(selection()).toEqual(scoped ? [] : [file]);
  });

  it("keeps folder selection when only folder scope or whitespace changes without an active search", () => {
    const { result } = renderContext();
    selectFile();

    act(() => void result.current.navigate("/?query=+++&scope=folder"));

    expect(result.current.isSearchActive).toBe(false);
    expect(selection()).toEqual([file]);
  });

  it("ignores saved search criteria when the connection does not support search", () => {
    const { result } = renderContext(["/?query=car"], false);
    selectFile();

    act(() => void result.current.navigate("/?query=chair&fileType=usd"));

    expect(result.current.isSearchActive).toBe(false);
    expect(selection()).toEqual([file]);
  });
});
