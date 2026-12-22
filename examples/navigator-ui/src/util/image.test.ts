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

import { prepareSearchImage, SEARCH_IMAGE_MAX_EDGE, UnsupportedImageError } from "./image";

const drawImage = vi.fn();
const toBlob = vi.fn((callback: BlobCallback) => callback(new Blob(["jpeg-bytes"], { type: "image/jpeg" })));

function mockBitmap(width: number, height: number) {
  const close = vi.fn();
  vi.stubGlobal(
    "createImageBitmap",
    vi.fn(() => Promise.resolve({ width, height, close }))
  );
  return close;
}

describe("prepareSearchImage", () => {
  let canvasSize = { width: 0, height: 0 };

  beforeEach(() => {
    vi.clearAllMocks();
    canvasSize = { width: 0, height: 0 };
    vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockImplementation(function (this: HTMLCanvasElement) {
      canvasSize = { width: this.width, height: this.height };
      return { fillRect: vi.fn(), drawImage, fillStyle: "" } as unknown as CanvasRenderingContext2D;
    });
    vi.spyOn(HTMLCanvasElement.prototype, "toBlob").mockImplementation(toBlob);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("rejects a non-image file", async () => {
    await expect(prepareSearchImage(new Blob(["x"], { type: "text/plain" }))).rejects.toBeInstanceOf(
      UnsupportedImageError
    );
  });

  it("rejects an image the browser cannot decode", async () => {
    vi.stubGlobal(
      "createImageBitmap",
      vi.fn(() => Promise.reject(new Error("bad image")))
    );

    await expect(prepareSearchImage(new Blob(["x"], { type: "image/png" }))).rejects.toBeInstanceOf(
      UnsupportedImageError
    );
  });

  it("downscales a large image so its longest edge is the maximum", async () => {
    const close = mockBitmap(2048, 1024);

    await prepareSearchImage(new Blob(["x"], { type: "image/png" }));

    expect(canvasSize).toEqual({ width: SEARCH_IMAGE_MAX_EDGE, height: SEARCH_IMAGE_MAX_EDGE / 2 });
    expect(close).toHaveBeenCalled();
  });

  it("does not upscale a small image", async () => {
    mockBitmap(100, 50);

    await prepareSearchImage(new Blob(["x"], { type: "image/png" }));

    expect(canvasSize).toEqual({ width: 100, height: 50 });
  });

  it("returns base64 without a data: prefix", async () => {
    mockBitmap(10, 10);

    const result = await prepareSearchImage(new Blob(["x"], { type: "image/png" }));

    expect(result).toBe(btoa("jpeg-bytes"));
    expect(result).not.toContain("data:");
  });
});
