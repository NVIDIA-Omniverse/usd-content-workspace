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

// Longest edge, in pixels, of the image sent to USD Search. SigLIP2 resizes its input internally, so
// more resolution only inflates the request body.
export const SEARCH_IMAGE_MAX_EDGE = 512;
const SEARCH_IMAGE_JPEG_QUALITY = 0.85;

export class UnsupportedImageError extends Error {
  constructor(message = "The file is not a supported image.") {
    super(message);
    this.name = "UnsupportedImageError";
  }
}

/**
 * Decodes an image file, downscales it so its longest edge is at most `SEARCH_IMAGE_MAX_EDGE`, and
 * returns a base64 JPEG without a `data:` prefix. Rejects non-images and files the browser can't decode with
 * `UnsupportedImageError`.
 */
export async function prepareSearchImage(file: Blob): Promise<string> {
  if (!file.type.startsWith("image/")) {
    throw new UnsupportedImageError();
  }

  let bitmap: ImageBitmap;
  try {
    bitmap = await createImageBitmap(file, { imageOrientation: "from-image" });
  } catch {
    throw new UnsupportedImageError();
  }

  try {
    const scale = Math.min(1, SEARCH_IMAGE_MAX_EDGE / Math.max(bitmap.width, bitmap.height));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(bitmap.width * scale));
    canvas.height = Math.max(1, Math.round(bitmap.height * scale));

    const context = canvas.getContext("2d");
    if (!context) {
      throw new UnsupportedImageError();
    }
    // JPEG has no alpha channel; without a backdrop transparent pixels would encode as black.
    context.fillStyle = "#fff";
    context.fillRect(0, 0, canvas.width, canvas.height);
    context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);

    const blob = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, "image/jpeg", SEARCH_IMAGE_JPEG_QUALITY)
    );
    if (!blob) {
      throw new UnsupportedImageError();
    }

    return await blobToBase64(blob);
  } finally {
    bitmap.close();
  }
}

function blobToBase64(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const result = typeof reader.result === "string" ? reader.result : "";
      resolve(result.slice(result.indexOf(",") + 1));
    };
    reader.onerror = () => reject(reader.error ?? new UnsupportedImageError());
    reader.readAsDataURL(blob);
  });
}
