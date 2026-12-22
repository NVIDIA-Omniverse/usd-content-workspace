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

import { fireEvent, render, screen, userEvent } from "@/test-utils";
import { SearchFiltersPanel } from "./SearchFiltersPanel";

describe("SearchFiltersPanel", () => {
  const onApply = vi.fn();
  const onClose = vi.fn();

  beforeEach(() => {
    onApply.mockReset();
    onClose.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("applies an empty filter set unchanged when nothing is edited", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith({
      fileName: undefined,
      fileType: undefined,
      sizeComparator: undefined,
      sizeValue: undefined,
      dateField: undefined,
      dateStart: undefined,
      dateEnd: undefined,
      createdBy: undefined,
      modifiedBy: undefined,
      tags: undefined,
    });
  });

  it("applies file name and file type edits", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    await userEvent.type(screen.getByLabelText("File Name"), "astronaut*");
    await userEvent.type(screen.getByLabelText("File Type"), "usd*");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ fileName: "astronaut*", fileType: "usd*" }));
  });

  it("combines the size amount and unit into the API's formatted string", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    await userEvent.type(screen.getByLabelText("Size value"), "10");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ sizeValue: "10MB", sizeComparator: "greaterThan" }));
  });

  it("omits the date field when no start/end date is set", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(
      expect.objectContaining({ dateField: undefined, dateStart: undefined, dateEnd: undefined })
    );
  });

  it("includes the date field once a start date is set", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    const fromDate = screen.getByLabelText("From date");
    await userEvent.type(fromDate, "2024-01-01");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ dateField: "modified", dateStart: "2024-01-01" }));
  });

  it.each(["From date", "To date"])("allows current and past dates but excludes future dates in %s", (label) => {
    vi.setSystemTime(new Date(2026, 0, 1, 23, 30));
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    const input = screen.getByLabelText(label);
    fireEvent.change(input, { target: { value: "2027-01-01" } });
    expect(input).not.toBeValid();

    fireEvent.change(input, { target: { value: "2026-01-02" } });
    expect(input).not.toBeValid();

    fireEvent.change(input, { target: { value: "2026-01-01" } });
    expect(input).toBeValid();

    fireEvent.change(input, { target: { value: "1999-12-31" } });
    expect(input).toBeValid();
  });

  it("joins tags entered in the tags input", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    const tagsInput = screen.getByRole("combobox", { name: "Tags" });
    await userEvent.type(tagsInput, "red{Enter}vehicle{Enter}");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ tags: ["red", "vehicle"] }));
  });

  it("passes through a name=value tag entry unparsed", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    const tagsInput = screen.getByRole("combobox", { name: "Tags" });
    await userEvent.type(tagsInput, "color=red{Enter}");
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ tags: ["color=red"] }));
  });

  it("pre-fills fields from the initial filters prop", () => {
    render(
      <SearchFiltersPanel
        filters={{ fileName: "astronaut*", createdBy: "alice", tags: ["red"] }}
        onApply={onApply}
        onClose={onClose}
      />
    );

    expect(screen.getByLabelText("File Name")).toHaveValue("astronaut*");
    expect(screen.getByLabelText("Created By")).toHaveValue("alice");
    expect(screen.getByText("red")).toBeVisible();
  });

  it("hides Created By, Modified By, and their Mine shortcuts even when the current user's email is known", () => {
    render(<SearchFiltersPanel filters={{}} currentUserEmail="me@example.com" onApply={onApply} onClose={onClose} />);

    expect(screen.getByLabelText("Created By")).not.toBeVisible();
    expect(screen.getByLabelText("Modified By")).not.toBeVisible();
    for (const button of screen.getAllByText("Mine")) {
      expect(button).not.toBeVisible();
    }
  });

  it("hides the Mine shortcut when the current user's email is unknown", () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    expect(screen.queryByRole("button", { name: "Mine" })).not.toBeInTheDocument();
  });

  it("resets all fields to empty when Reset is clicked", async () => {
    render(
      <SearchFiltersPanel
        filters={{ fileName: "astronaut*", createdBy: "alice" }}
        onApply={onApply}
        onClose={onClose}
      />
    );

    await userEvent.click(screen.getByRole("button", { name: "Reset" }));
    await userEvent.click(screen.getByRole("button", { name: "Apply" }));

    expect(onApply).toHaveBeenCalledWith(expect.objectContaining({ fileName: undefined, createdBy: undefined }));
  });

  it("calls onClose when Close is clicked, without applying", async () => {
    render(<SearchFiltersPanel filters={{}} onApply={onApply} onClose={onClose} />);

    await userEvent.click(screen.getByRole("button", { name: "Close" }));

    expect(onClose).toHaveBeenCalled();
    expect(onApply).not.toHaveBeenCalled();
  });
});
