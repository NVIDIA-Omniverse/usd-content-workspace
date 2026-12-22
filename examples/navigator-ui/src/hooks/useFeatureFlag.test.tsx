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

import { QueryClientProvider } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
import { AppConfigProvider } from "@/providers/AppConfigProvider";
import { AppConfig, FeatureFlag, FeatureFlags } from "@/services/appConfigService";
import { createTestQueryClient } from "@/test-utils/utils";
import { APP_CONFIG_QUERY_KEY } from "./useAppConfig";
import { useFeatureFlag } from "./useFeatureFlag";

// Stated independently of the schema, so an accidental change to the known flags fails here.
const FLAG_NAMES = ["archiveService", "usdSearch"] as const;

/** Deployment configuration enabling every flag, except `name`, which takes `configured`. */
function deployedFlags(name: FeatureFlag, configured: boolean): FeatureFlags {
  return Object.fromEntries(FLAG_NAMES.map((flag) => [flag, flag === name ? configured : true])) as FeatureFlags;
}

/** The console view once `name` is overridden to `!configured`: every other flag is untouched. */
function expectedStatuses(name: FeatureFlag, configured: boolean) {
  return Object.fromEntries(
    FLAG_NAMES.map((flag) => [
      flag,
      flag === name
        ? { configured, override: !configured, effective: !configured }
        : { configured: true, override: undefined, effective: true },
    ])
  );
}

function renderFlag(name: FeatureFlag, configured: boolean) {
  const queryClient = createTestQueryClient({ features: deployedFlags(name, configured) });
  return {
    queryClient,
    ...renderHook(() => useFeatureFlag(name), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={queryClient}>
          <AppConfigProvider>{children}</AppConfigProvider>
        </QueryClientProvider>
      ),
    }),
  };
}

describe.each(FLAG_NAMES)("feature flag console (%s)", (name) => {
  it.each([true, false])("updates the running app without changing the deployed value (%s)", (configured) => {
    const { result, queryClient, unmount } = renderFlag(name, configured);
    expect(result.current).toBe(configured);
    const storageBefore = { ...localStorage };

    act(() => window.navigatorFeatures!.set(name, !configured));

    expect(result.current).toBe(!configured);
    expect(window.navigatorFeatures!.list()).toEqual(expectedStatuses(name, configured));
    expect(queryClient.getQueryData<AppConfig>(APP_CONFIG_QUERY_KEY)?.features[name]).toBe(configured);
    expect({ ...localStorage }).toEqual(storageBefore);

    act(() => window.navigatorFeatures!.reset(name));
    expect(result.current).toBe(configured);
    expect(window.navigatorFeatures!.list()[name].override).toBeUndefined();

    act(() => window.navigatorFeatures!.set(name, !configured));
    act(() => window.navigatorFeatures!.reset());
    expect(result.current).toBe(configured);

    unmount();
    expect(window.navigatorFeatures).toBeUndefined();
  });

  it.each(["false", "true", 0, 1, null, undefined])("rejects non-boolean console values (%j)", (value) => {
    const { result } = renderFlag(name, true);
    const set = window.navigatorFeatures!.set as (name: string, enabled: unknown) => void;

    expect(() => set(name, value)).toThrow();
    expect(result.current).toBe(true);
    expect(window.navigatorFeatures!.list()[name].override).toBeUndefined();
  });

  it.each(["thumbnails", "bulkOperations", "__proto__"])("rejects unknown console flags (%s)", (unknownName) => {
    const { result } = renderFlag(name, true);
    const api = window.navigatorFeatures!;
    const set = api.set as (flag: string, enabled: boolean) => void;
    const reset = api.reset as (flag: string) => void;

    expect(() => set(unknownName, false)).toThrow();
    expect(() => reset(unknownName)).toThrow();
    expect(result.current).toBe(true);
  });
});
