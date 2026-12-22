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
import { MemoryRouter, MemoryRouterProps, useLocation, useNavigate } from "react-router-dom";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { useSearchImage } from "@/hooks/useSearchImage";
import { act, renderHook } from "@/test-utils";

function wrapper(initialEntries: MemoryRouterProps["initialEntries"] = ["/"]) {
  return ({ children }: { children: ReactNode }) => (
    <MemoryRouter initialEntries={initialEntries}>{children}</MemoryRouter>
  );
}

describe("useSearchImage", () => {
  it.each([undefined, null, 42, "", "not-base64", "a", "QU=J", "data:image/jpeg;base64,QUJD"])(
    "treats a missing or malformed image as absent: %s",
    (searchImage) => {
      const { result } = renderHook(() => useSearchImage(), {
        wrapper: wrapper([{ pathname: "/", state: { searchImage } }]),
      });

      expect(result.current.image).toBeNull();
    }
  );

  it("does not restore an image from a URL payload", () => {
    const { result } = renderHook(() => useSearchImage(), { wrapper: wrapper(["/?image=QUJD"]) });

    expect(result.current.image).toBeNull();
  });

  it("shares the image across readers without putting its base64 payload in the URL", () => {
    const base64 = "++//AA==";
    const { result } = renderHook(
      () => ({ image: useSearchImage(), otherReader: useSearchImage(), location: useLocation() }),
      { wrapper: wrapper(["/?query=red+car&fileType=usd&scope=folder&other=keep"]) }
    );

    act(() => result.current.image.setImage(base64));

    expect(result.current.location.search).toBe("?query=red+car&fileType=usd&scope=folder&other=keep");
    expect(result.current.otherReader.image).toEqual({ base64, thumbnailUrl: `data:image/jpeg;base64,${base64}` });

    act(() => result.current.image.clearImage());

    expect(result.current.location.search).toBe("?query=red+car&fileType=usd&scope=folder&other=keep");
    expect(result.current.otherReader.image).toBeNull();
  });

  it("retains the image when applying or clearing filters", () => {
    const { result } = renderHook(
      () => ({ image: useSearchImage(), filters: useSearchFiltersParam(), location: useLocation() }),
      { wrapper: wrapper(["/?query=asset"]) }
    );
    act(() => result.current.image.setImage("QUJD"));

    act(() => result.current.filters.setFilters({ fileType: "usd" }, true));
    expect(result.current.image.image?.base64).toBe("QUJD");

    act(() => result.current.filters.clearFilters());
    expect(result.current.location.search).toBe("?query=asset");
    expect(result.current.image.image?.base64).toBe("QUJD");
  });

  it("restores distinct images through back and forward navigation and clears them when leaving search", () => {
    const { result } = renderHook(() => ({ ...useSearchImage(), navigate: useNavigate() }), {
      wrapper: wrapper(),
    });

    act(() => result.current.setImage("QUJD"));
    act(() => result.current.setImage("REVG"));
    expect(result.current.image?.base64).toBe("REVG");

    act(() => void result.current.navigate(-1));
    expect(result.current.image?.base64).toBe("QUJD");

    act(() => void result.current.navigate(1));
    expect(result.current.image?.base64).toBe("REVG");

    act(() => void result.current.navigate("/other-connection/path/"));
    expect(result.current.image).toBeNull();

    act(() => void result.current.navigate(-1));
    expect(result.current.image?.base64).toBe("REVG");
  });

  it("restores an image when remounting the current history entry", () => {
    const { result, unmount } = renderHook(() => ({ ...useSearchImage(), location: useLocation() }), {
      wrapper: wrapper(),
    });
    act(() => result.current.setImage("QUJD"));
    const entry = result.current.location;
    unmount();

    const restored = renderHook(() => useSearchImage(), { wrapper: wrapper([entry]) });
    expect(restored.result.current.image?.base64).toBe("QUJD");
  });

  it("preserves the latest URL and other navigation state when setting an image", () => {
    const { result } = renderHook(() => ({ ...useSearchImage(), navigate: useNavigate(), location: useLocation() }), {
      wrapper: wrapper(),
    });
    const setImage = result.current.setImage;
    act(() => void result.current.navigate("/folder?query=asset&image=QUJD#details", { state: { other: "keep" } }));
    act(() => setImage("REVG"));

    expect(result.current.location).toMatchObject({
      pathname: "/folder",
      search: "?query=asset&image=QUJD",
      hash: "#details",
      state: { other: "keep" },
    });
    expect(result.current.image?.base64).toBe("REVG");

    act(() => result.current.clearImage());
    expect(result.current.location.state).toMatchObject({ other: "keep" });
    expect(result.current.image).toBeNull();
  });
});
