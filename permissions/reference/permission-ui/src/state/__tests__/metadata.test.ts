// SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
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

import { describe, expect, it } from "vitest";
import {
  validateActionName,
  validateResourceTypeName,
  validateServiceName,
} from "../metadata";

describe("validateServiceName", () => {
  it.each(["storage", "my_svc", "storage.v2", "team/storage", "a-b"])(
    "accepts %s",
    (value) => {
      expect(validateServiceName(value)).toBeUndefined();
    },
  );

  it.each(["a:b", "has space", ""])("rejects %j", (value) => {
    expect(validateServiceName(value)).toBe(
      "Service name must only contain alphanumeric characters, underscores, dots, slashes, and dashes.",
    );
  });

  it("rejects names longer than 255 characters", () => {
    expect(validateServiceName("a".repeat(255))).toBeUndefined();
    expect(validateServiceName("a".repeat(256))).toBe(
      "Service name must be at most 255 characters.",
    );
  });
});

describe("validateActionName", () => {
  it.each(["read", "meta:read", "Read_All", "v1/get", "a.b-c"])(
    "accepts %s",
    (value) => {
      expect(validateActionName(value)).toBeUndefined();
    },
  );

  it.each(["has space", "a@b", ""])("rejects %j", (value) => {
    expect(validateActionName(value)).toBe(
      "Action name must only contain alphanumeric characters, underscores, dots, colons, slashes, and dashes.",
    );
  });

  it("rejects names longer than 255 characters", () => {
    expect(validateActionName("a".repeat(256))).toBe(
      "Action name must be at most 255 characters.",
    );
  });
});

describe("validateResourceTypeName", () => {
  it.each(["Document", "object", "_Private", "My_Type2", "Storage::Folder"])(
    "accepts %s",
    (value) => {
      expect(validateResourceTypeName(value)).toBeUndefined();
    },
  );

  it.each(["3D", "my-type", "a.b", "Ns::", "::T", "Ns:T", ""])(
    "rejects %j",
    (value) => {
      expect(validateResourceTypeName(value)).toMatch(
        /^Resource type must be a Cedar entity type name/,
      );
    },
  );

  it.each([
    ["true", "true"],
    ["if", "if"],
    ["Ns::in", "in"],
    ["__cedar::T", "__cedar"],
  ])("rejects the reserved word in %s", (value, word) => {
    expect(validateResourceTypeName(value)).toBe(
      `Resource type must not use the Cedar reserved word "${word}".`,
    );
  });

  it("accepts reserved words as part of a longer name", () => {
    expect(validateResourceTypeName("Inbox")).toBeUndefined();
    expect(validateResourceTypeName("is_public")).toBeUndefined();
  });

  it("rejects names longer than 255 characters", () => {
    expect(validateResourceTypeName("A".repeat(256))).toBe(
      "Resource type must be at most 255 characters.",
    );
  });
});
