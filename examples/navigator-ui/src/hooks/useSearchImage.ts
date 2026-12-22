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

import { useCallback, useMemo, useRef } from "react";
import { Location, useLocation, useNavigate } from "react-router-dom";

interface SearchLocationState {
  searchImage?: unknown;
}

export function useSearchImage() {
  const location: Location<SearchLocationState | null> = useLocation();
  const navigate = useNavigate();
  const base64 = location.state?.searchImage;
  const image = useMemo(() => {
    if (typeof base64 !== "string" || base64.length % 4 !== 0 || !/^[A-Za-z0-9+/]+={0,2}$/.test(base64)) {
      return null;
    }
    return { base64, thumbnailUrl: `data:image/jpeg;base64,${base64}` };
  }, [base64]);

  // Preparing an image is asynchronous. Use the latest location so a completed upload
  // preserves text and filters that changed while the image was being decoded.
  const navigationRef = useRef({ location, navigate });
  navigationRef.current = { location, navigate };

  const setImage = useCallback((imageBase64: string | null) => {
    const { location: currentLocation, navigate: currentNavigate } = navigationRef.current;
    const searchParams = new URLSearchParams(currentLocation.search);
    void currentNavigate(
      { pathname: currentLocation.pathname, search: searchParams.toString(), hash: currentLocation.hash },
      { state: { ...currentLocation.state, searchImage: imageBase64 } }
    );
  }, []);

  const clearImage = useCallback(() => {
    setImage(null);
  }, [setImage]);

  return { image, setImage, clearImage };
}
