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

import { useFeatureFlag } from "@/hooks/useFeatureFlag";
import { useServiceApiQuery } from "@/hooks/useServiceApiQuery";
import { Connection } from "@/state/appStore";

/**
 * The single read API for search availability. Search is usable only when the deployment flag is
 * enabled and discovery advertises a supported USD Search API, so a disabled flag skips discovery
 * entirely rather than resolving an API the UI would then ignore.
 */
export function useSearchAvailable(connection: Connection | null | undefined): boolean {
  const searchEnabled = useFeatureFlag("usdSearch");
  const { data: searchApi } = useServiceApiQuery(searchEnabled ? connection : undefined, "usdsearch");
  return searchEnabled && !!searchApi;
}
