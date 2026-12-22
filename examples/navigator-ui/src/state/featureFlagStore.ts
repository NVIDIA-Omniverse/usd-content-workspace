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

import { create } from "zustand";
import { FeatureFlag, FeatureFlags } from "@/services/appConfigService";

interface FeatureFlagState {
  overrides: Partial<FeatureFlags>;
  setOverride: (name: FeatureFlag, enabled: boolean) => void;
  reset: (name?: FeatureFlag) => void;
}

/** Console overrides belong to this tab only; never persist them with user preferences. */
export const useFeatureFlagStore = create<FeatureFlagState>((set) => ({
  overrides: {},
  setOverride: (name, enabled) => set((state) => ({ overrides: { ...state.overrides, [name]: enabled } })),
  reset: (name) =>
    set((state) => {
      const overrides = { ...state.overrides };
      if (name === undefined) {
        return { overrides: {} };
      }
      delete overrides[name];
      return { overrides };
    }),
}));
