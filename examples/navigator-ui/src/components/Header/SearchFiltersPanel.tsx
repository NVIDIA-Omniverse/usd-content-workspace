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

import { format } from "date-fns";
import { Button, Group, NumberInput, Select, Stack, TagsInput, TextInput } from "@mantine/core";
import { useForm } from "@mantine/form";
import { DateField, SearchFilters, SizeComparator } from "@/services/searchService";

const SIZE_UNITS = ["KB", "MB", "GB", "TB"] as const;
type SizeUnit = (typeof SIZE_UNITS)[number];

export interface SearchFiltersPanelProps {
  /** Current user's email, for the "Mine" shortcut on Created By / Modified By. Omitted (shortcut hidden) when unknown. */
  currentUserEmail?: string;
  filters: SearchFilters;
  onApply: (filters: SearchFilters) => void;
  onClose: () => void;
}

/**
 * Structured filter form for USD Search, opened from the filter-toggle control in `Header.tsx`.
 * Keeps a local draft in a Mantine form and converts it to API filters only when Apply is clicked.
 * Reset clears the draft; Close discards edits without applying them.
 */
export function SearchFiltersPanel({ currentUserEmail, filters, onApply, onClose }: SearchFiltersPanelProps) {
  const today = format(new Date(), "yyyy-MM-dd");
  const form = useForm({
    mode: "controlled",
    initialValues: createFormValues(filters),
    transformValues: toSearchFilters,
  });

  return (
    <Stack p="md" w={460} gap="sm" role="form" aria-label="Search filters panel">
      <TextInput label="File Name" placeholder="e.g. astronaut*" {...form.getInputProps("fileName")} />

      <TextInput
        label="File Type"
        placeholder="e.g. usd*, fbx"
        description="Wildcards (*, ?) and comma/semicolon separators supported"
        {...form.getInputProps("fileType")}
      />

      <Group align="flex-end" gap="xs" wrap="nowrap">
        <Select
          label="File Size"
          data={[
            { value: "greaterThan", label: "Greater than" },
            { value: "lessThan", label: "Less than" },
          ]}
          {...form.getInputProps("sizeComparator")}
          onChange={(value) => form.setFieldValue("sizeComparator", (value as SizeComparator) ?? "greaterThan")}
          style={{ flex: "1 1 40%" }}
        />
        <NumberInput
          aria-label="Size value"
          min={1}
          {...form.getInputProps("sizeValueAmount")}
          style={{ flex: "1 1 25%" }}
        />
        <Select
          aria-label="Size unit"
          data={SIZE_UNITS}
          {...form.getInputProps("sizeValueUnit")}
          onChange={(value) => form.setFieldValue("sizeValueUnit", (value as SizeUnit) ?? "MB")}
          style={{ flex: "1 1 25%" }}
        />
      </Group>

      <Group align="flex-end" gap="xs" wrap="nowrap">
        <Select
          label="Date"
          data={[
            { value: "created", label: "Created" },
            { value: "modified", label: "Modified" },
          ]}
          {...form.getInputProps("dateField")}
          onChange={(value) => form.setFieldValue("dateField", (value as DateField) ?? "modified")}
          style={{ flex: "1 1 0", minWidth: 110 }}
        />
        <TextInput
          aria-label="From date"
          type="date"
          max={today}
          {...form.getInputProps("dateStart")}
          style={{ flex: "1 1 0", minWidth: 140 }}
        />
        <TextInput
          aria-label="To date"
          type="date"
          max={today}
          {...form.getInputProps("dateEnd")}
          style={{ flex: "1 1 0", minWidth: 140 }}
        />
      </Group>

      <Group align="flex-end" gap="xs" wrap="nowrap" display="none">
        <TextInput
          label="Created By"
          placeholder="e.g. user@example.com"
          {...form.getInputProps("createdBy")}
          style={{ flex: 1, minWidth: 0 }}
        />
        {currentUserEmail && (
          <Button
            variant="default"
            onClick={() => form.setFieldValue("createdBy", currentUserEmail)}
            style={{ flex: "0 0 auto" }}
          >
            Mine
          </Button>
        )}
      </Group>

      <Group align="flex-end" gap="xs" wrap="nowrap" display="none">
        <TextInput
          label="Modified By"
          placeholder="e.g. user@example.com"
          {...form.getInputProps("modifiedBy")}
          style={{ flex: 1, minWidth: 0 }}
        />
        {currentUserEmail && (
          <Button
            variant="default"
            onClick={() => form.setFieldValue("modifiedBy", currentUserEmail)}
            style={{ flex: "0 0 auto" }}
          >
            Mine
          </Button>
        )}
      </Group>

      <TagsInput
        label="Tags"
        placeholder="e.g. red, color=blue"
        description="Use tag=value to match a specific value; a bare tag matches any value"
        {...form.getInputProps("tags")}
      />

      <Group justify="space-between" mt="xs">
        <Button variant="subtle" onClick={() => form.setValues(createFormValues({}))}>
          Reset
        </Button>
        <Group>
          <Button variant="default" onClick={onClose}>
            Close
          </Button>
          <Button onClick={() => onApply(form.getTransformedValues())}>Apply</Button>
        </Group>
      </Group>
    </Stack>
  );
}

interface SearchFiltersFormValues {
  fileName: string;
  fileType: string;
  sizeComparator: SizeComparator;
  sizeValueAmount: number | string;
  sizeValueUnit: SizeUnit;
  dateField: DateField;
  dateStart: string;
  dateEnd: string;
  createdBy: string;
  modifiedBy: string;
  tags: string[];
}

function createFormValues(filters: SearchFilters): SearchFiltersFormValues {
  const [sizeAmount, sizeUnit] = parseSizeValue(filters.sizeValue);
  return {
    fileName: filters.fileName ?? "",
    fileType: filters.fileType ?? "",
    sizeComparator: filters.sizeComparator ?? "greaterThan",
    sizeValueAmount: sizeAmount ?? "",
    sizeValueUnit: sizeUnit ?? "MB",
    dateField: filters.dateField ?? "modified",
    dateStart: filters.dateStart ?? "",
    dateEnd: filters.dateEnd ?? "",
    createdBy: filters.createdBy ?? "",
    modifiedBy: filters.modifiedBy ?? "",
    tags: filters.tags ?? [],
  };
}

function toSearchFilters(values: SearchFiltersFormValues): SearchFilters {
  const sizeValue =
    typeof values.sizeValueAmount === "number" && values.sizeValueAmount > 0
      ? `${Math.round(values.sizeValueAmount)}${values.sizeValueUnit}`
      : undefined;

  return {
    fileName: values.fileName.trim() || undefined,
    fileType: values.fileType.trim() || undefined,
    sizeComparator: sizeValue ? values.sizeComparator : undefined,
    sizeValue,
    dateField: values.dateStart || values.dateEnd ? values.dateField : undefined,
    dateStart: values.dateStart || undefined,
    dateEnd: values.dateEnd || undefined,
    createdBy: values.createdBy.trim() || undefined,
    modifiedBy: values.modifiedBy.trim() || undefined,
    tags: values.tags.length > 0 ? values.tags : undefined,
  };
}

/** Splits a formatted size value (e.g. `"10MB"`) into its numeric amount and unit. */
function parseSizeValue(sizeValue: string | undefined): [number | undefined, SizeUnit | undefined] {
  if (!sizeValue) {
    return [undefined, undefined];
  }
  const match = /^(\d+)([KMGT]B)$/.exec(sizeValue);
  if (!match) {
    return [undefined, undefined];
  }
  return [Number(match[1]), match[2] as SizeUnit];
}
