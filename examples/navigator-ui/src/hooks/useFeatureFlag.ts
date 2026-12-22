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

import { FeatureFlag } from "@/services/appConfigService";
import { useFeatureFlagStore } from "@/state/featureFlagStore";
import { useAppConfig } from "./useAppConfig";

/**
 * The single read API for feature flags. Resolves deployment configuration and tab-local
 * overrides, and rerenders callers whenever the effective value changes.
 */
export function useFeatureFlag(name: FeatureFlag): boolean {
  const { features } = useAppConfig();
  const override = useFeatureFlagStore((state) => state.overrides[name]);
  return override ?? features[name];
}
