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

import { z } from "zod";
import { FeatureFlag, FeatureFlags, FeatureFlagsSchema } from "@/services/appConfigService";
import { useFeatureFlagStore } from "@/state/featureFlagStore";

interface FeatureFlagStatus {
  configured: boolean;
  override: boolean | undefined;
  effective: boolean;
}

export interface FeatureFlagConsole {
  list: () => Record<FeatureFlag, FeatureFlagStatus>;
  set: (name: FeatureFlag, enabled: boolean) => void;
  reset: (name?: FeatureFlag) => void;
}

declare global {
  interface Window {
    navigatorFeatures?: FeatureFlagConsole;
  }
}

/** Installs the console API in local and deployed builds after configuration has loaded. */
export function registerFeatureFlagConsole(features: FeatureFlags): () => void {
  const names = FeatureFlagsSchema.keyof();
  const api: FeatureFlagConsole = {
    list: () => {
      const { overrides } = useFeatureFlagStore.getState();
      return Object.fromEntries(
        names.options.map((name) => [
          name,
          {
            configured: features[name],
            override: overrides[name],
            effective: overrides[name] ?? features[name],
          },
        ])
      ) as Record<FeatureFlag, FeatureFlagStatus>;
    },
    set: (name, enabled) => {
      useFeatureFlagStore.getState().setOverride(names.parse(name), z.boolean().parse(enabled));
    },
    reset: (name) => {
      useFeatureFlagStore.getState().reset(name === undefined ? undefined : names.parse(name));
    },
  };
  window.navigatorFeatures = api;
  return () => {
    if (window.navigatorFeatures === api) {
      delete window.navigatorFeatures;
    }
  };
}
