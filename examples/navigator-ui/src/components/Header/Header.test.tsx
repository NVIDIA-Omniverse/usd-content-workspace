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

import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, MemoryRouterProps, useLocation, useNavigate } from "react-router-dom";
import { beforeEach } from "vitest";
import { Header } from "@/components/Header/Header";
import { constructPathNavLink } from "@/hooks/usePathNavigation";
import { useServiceApiQuery } from "@/hooks/useServiceApiQuery";
import { useAppStore } from "@/state/appStore";
import { useFeatureFlagStore } from "@/state/featureFlagStore";
import { render, userEvent } from "@/test-utils";
import { testConnection } from "@/test-utils/msw";

vi.mock("@/hooks/useAppConfig", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/hooks/useAppConfig")>();
  return {
    ...actual,
    useAppConfig: () => ({ defaultDiscovery: "", references: [], features: { archiveService: true, usdSearch: true } }),
  };
});

const imageMocks = vi.hoisted(() => ({
  prepareSearchImage: vi.fn(),
  notify: vi.fn(),
}));

vi.mock("@/util/image", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/util/image")>();
  return { ...actual, prepareSearchImage: imageMocks.prepareSearchImage };
});

vi.mock("@/hooks/useNotification", () => ({
  useNotification: () => ({ show: imageMocks.notify }),
}));

const searchApi = { baseUrl: "http://search", versionPath: "/", version: "v3", url: "http://search/" };

vi.mock("@/hooks/useServiceApiQuery", () => ({
  useServiceApiQuery: vi.fn(),
}));

// Text and filters live in the URL; the image stays in navigation state. Render the current
// location's search string so tests can assert on it.
function LocationSearch() {
  const location = useLocation();
  const navigate = useNavigate();
  return (
    <>
      <div data-testid="location-search">{location.search}</div>
      <button type="button" onClick={() => void navigate(-1)}>
        Back
      </button>
      <button type="button" onClick={() => void navigate(1)}>
        Forward
      </button>
    </>
  );
}

describe("Header", () => {
  const component = (initialEntries?: MemoryRouterProps["initialEntries"]) => (
    <MemoryRouter initialEntries={initialEntries}>
      <Header />
      <LocationSearch />
    </MemoryRouter>
  );

  const getLocationSearch = () => screen.getByTestId("location-search").textContent;

  beforeEach(() => {
    vi.mocked(useServiceApiQuery, { partial: true }).mockImplementation((_connection, name) => ({
      data: name === "usdsearch" ? searchApi : null,
    }));
    act(() => {
      useAppStore.setState(useAppStore.getInitialState());
    });
  });

  it("displays breadcrumbs", async () => {
    render(component());

    act(() => {
      useAppStore.setState({
        connections: {
          [testConnection.endpoint]: testConnection,
        },
        endpoints: new Set([testConnection.endpoint]),
        activeConnection: testConnection.endpoint,
      });
    });

    const connection: HTMLAnchorElement = await screen.findByRole("link", { name: "test-endpoint" });
    expect(connection).toBeVisible();
    expect(connection.href).toBe(window.location.origin + constructPathNavLink(testConnection.endpoint));

    act(() => {
      useAppStore.setState({
        connections: {
          [testConnection.endpoint]: {
            ...testConnection,
            currentFolder: "http://test-server/bucket/folder/subfolder",
          },
        },
      });
    });

    const bucket: HTMLAnchorElement = await screen.findByRole("link", { name: "bucket" });
    expect(bucket).toBeVisible();
    expect(bucket.href).toBe(
      window.location.origin + constructPathNavLink(testConnection.endpoint, "http://test-server/bucket")
    );

    const folder: HTMLAnchorElement = await screen.findByRole("link", { name: "folder" });
    expect(folder).toBeVisible();
    expect(folder.href).toBe(
      window.location.origin + constructPathNavLink(testConnection.endpoint, "http://test-server/bucket/folder")
    );

    const subfolder: HTMLAnchorElement = await screen.findByRole("link", { name: "subfolder" });
    expect(subfolder).toBeVisible();
    expect(subfolder.href).toBe(
      window.location.origin +
        constructPathNavLink(testConnection.endpoint, "http://test-server/bucket/folder/subfolder")
    );
  });

  describe("search input", () => {
    it("hides all search controls when the search flag is disabled", () => {
      useFeatureFlagStore.getState().setOverride("usdSearch", false);
      useAppStore.setState({
        connections: { [testConnection.endpoint]: testConnection },
        activeConnection: testConnection.endpoint,
      });

      render(component(["/?query=asset&fileType=usd*&scope=folder"]));

      expect(screen.getByRole("link", { name: "test-endpoint" })).toBeVisible();
      expect(screen.queryByRole("textbox", { name: "Search" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Submit search" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Search filters" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Search by image" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Limit search to current folder" })).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Search image file")).not.toBeInTheDocument();
      expect(useServiceApiQuery).toHaveBeenCalledWith(undefined, "usdsearch");
    });

    it("hides open search filters immediately and restores controls when search is re-enabled", async () => {
      useAppStore.setState({
        connections: { [testConnection.endpoint]: testConnection },
        activeConnection: testConnection.endpoint,
      });
      render(component(["/?query=asset"]));
      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));
      expect(screen.getByLabelText("Search filters panel")).toBeVisible();

      act(() => useFeatureFlagStore.getState().setOverride("usdSearch", false));

      expect(screen.queryByRole("textbox", { name: "Search" })).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Search filters panel")).not.toBeInTheDocument();
      expect(getLocationSearch()).toBe("?query=asset");

      act(() => useFeatureFlagStore.getState().reset("usdSearch"));

      expect(screen.getByRole("textbox", { name: "Search" })).toHaveValue("asset");
    });

    it("hides all search controls when USD Search is unavailable", () => {
      vi.mocked(useServiceApiQuery, { partial: true }).mockReturnValue({ data: null });
      useAppStore.setState({
        connections: { [testConnection.endpoint]: testConnection },
        activeConnection: testConnection.endpoint,
      });

      render(component(["/?query=asset&fileType=usd*&scope=folder"]));

      expect(screen.getByRole("link", { name: "test-endpoint" })).toBeVisible();
      expect(screen.queryByRole("textbox", { name: "Search" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Submit search" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Search filters" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Search by image" })).not.toBeInTheDocument();
      expect(screen.queryByRole("button", { name: "Limit search to current folder" })).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Search image file")).not.toBeInTheDocument();
    });

    it("hides the search controls and open filters when switching to an unsupported connection", async () => {
      vi.mocked(useServiceApiQuery, { partial: true }).mockImplementation((connection, name) => ({
        data: name === "usdsearch" && connection?.info.discovery === testConnection.info.discovery ? searchApi : null,
      }));
      useAppStore.setState({
        connections: { [testConnection.endpoint]: testConnection },
        activeConnection: testConnection.endpoint,
      });
      render(component());
      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));
      expect(screen.getByLabelText("Search filters panel")).toBeVisible();

      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: {
              ...testConnection,
              info: { ...testConnection.info, discovery: "http://other-discovery" },
            },
          },
        });
      });

      expect(screen.queryByRole("textbox", { name: "Search" })).not.toBeInTheDocument();
      expect(screen.queryByLabelText("Search filters panel")).not.toBeInTheDocument();
    });

    it("is hidden without an active connection", () => {
      render(component());
      expect(screen.queryByRole("textbox", { name: "Search" })).not.toBeInTheDocument();
    });

    it("pre-fills from an existing ?query= URL param, e.g. a bookmarked or shared search link", () => {
      render(component(["/test-endpoint/path/?query=asset"]));

      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      expect(screen.getByRole("textbox", { name: "Search" })).toHaveValue("asset");
    });

    it("is visible with an active connection", () => {
      render(component());

      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      expect(screen.getByRole("textbox", { name: "Search" })).toBeVisible();
    });

    it("does not update the URL's query param while typing", async () => {
      render(component());
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      const search = screen.getByRole("textbox", { name: "Search" });
      await userEvent.type(search, "asset");

      expect(getLocationSearch()).toBe("");
    });

    it("triggers the search when Enter is pressed", async () => {
      render(component());
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      const search = screen.getByRole("textbox", { name: "Search" });
      await userEvent.type(search, "asset{Enter}");

      expect(getLocationSearch()).toBe("?query=asset");
    });

    it("triggers the search when the input loses focus", async () => {
      render(component());
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      const search = screen.getByRole("textbox", { name: "Search" });
      await userEvent.type(search, "asset");
      expect(getLocationSearch()).toBe("");

      await userEvent.tab();

      expect(getLocationSearch()).toBe("?query=asset");
    });

    describe("search history", () => {
      beforeEach(() => {
        useAppStore.setState({
          connections: { [testConnection.endpoint]: testConnection },
          activeConnection: testConnection.endpoint,
        });
      });

      it.each(["Enter", "repeated Enter", "submit button"])(
        "adds one history entry for %s followed by blur",
        async (submission) => {
          const previousSearch = "?query=first&fileType=usd&scope=folder";
          const nextSearch = "?query=asset&fileType=usd&scope=folder";
          render(
            component(["/?query=earlier", { pathname: "/", search: previousSearch, state: { searchImage: "QUJD" } }])
          );

          const search = screen.getByRole("textbox", { name: "Search" });
          await userEvent.clear(search);
          await userEvent.type(search, "asset");
          if (submission === "submit button") {
            await userEvent.click(screen.getByRole("button", { name: "Submit search" }));
          } else {
            await userEvent.keyboard(submission === "Enter" ? "{Enter}" : "{Enter}{Enter}");
          }
          await userEvent.tab();
          expect(getLocationSearch()).toBe(nextSearch);
          expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

          await userEvent.click(screen.getByRole("button", { name: "Back" }));
          expect(getLocationSearch()).toBe(previousSearch);
          expect(search).toHaveValue("first");
          expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

          await userEvent.click(screen.getByRole("button", { name: "Forward" }));
          expect(getLocationSearch()).toBe(nextSearch);
          expect(search).toHaveValue("asset");
          expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

          await userEvent.click(screen.getByRole("button", { name: "Back" }));
          await userEvent.click(screen.getByRole("button", { name: "Back" }));
          expect(getLocationSearch()).toBe("?query=earlier");
        }
      );

      it.each([
        { name: "an empty query", currentSearch: "?fileType=usd", draft: "" },
        { name: "an unchanged query", currentSearch: "?query=asset&fileType=usd", draft: "asset" },
        { name: "whitespace without an active query", currentSearch: "?fileType=usd", draft: "   " },
      ])("leaves history unchanged when blurring $name", async ({ currentSearch, draft }) => {
        render(component(["/?query=earlier", `/${currentSearch}`]));
        const search = screen.getByRole("textbox", { name: "Search" });
        await userEvent.clear(search);
        if (draft) {
          await userEvent.type(search, draft);
        }
        await userEvent.tab();
        expect(getLocationSearch()).toBe(currentSearch);

        await userEvent.click(screen.getByRole("button", { name: "Back" }));
        expect(getLocationSearch()).toBe("?query=earlier");
      });

      it("leaves history unchanged when clearing a whitespace draft without an active query", async () => {
        render(component(["/?query=earlier", "/?fileType=usd"]));
        const search = screen.getByRole("textbox", { name: "Search" });
        await userEvent.type(search, "   ");
        await userEvent.click(screen.getByRole("button", { name: "Clear search" }));
        expect(search).toHaveValue("");
        expect(getLocationSearch()).toBe("?fileType=usd");

        await userEvent.click(screen.getByRole("button", { name: "Back" }));
        expect(getLocationSearch()).toBe("?query=earlier");
      });
    });

    it("clears the search text and the URL's query param when the clear button is clicked", async () => {
      render(component());
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

      const search: HTMLInputElement = screen.getByRole("textbox", { name: "Search" });
      await userEvent.type(search, "asset{Enter}");
      expect(getLocationSearch()).toBe("?query=asset");

      const clearButton = screen.getByRole("button", { name: "Clear search" });
      await userEvent.click(clearButton);

      expect(search.value).toBe("");
      expect(getLocationSearch()).toBe("");
    });
  });

  describe("folder scope toggle", () => {
    beforeEach(() => {
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });
    });

    it("is hidden without an active connection", () => {
      act(() => {
        useAppStore.setState(useAppStore.getInitialState());
      });
      render(component());
      expect(screen.queryByRole("button", { name: "Limit search to current folder" })).not.toBeInTheDocument();
    });

    it("writes scope=folder to the URL when toggled on, and removes it when toggled off", async () => {
      render(component());

      const toggle = screen.getByRole("button", { name: "Limit search to current folder" });
      await userEvent.click(toggle);

      expect(getLocationSearch()).toBe("?scope=folder");

      await userEvent.click(toggle);

      expect(getLocationSearch()).toBe("");
    });
  });

  describe("search filters", () => {
    beforeEach(() => {
      act(() => {
        useAppStore.setState({
          connections: {
            [testConnection.endpoint]: testConnection,
          },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });
    });

    it("is hidden without an active connection", () => {
      act(() => {
        useAppStore.setState(useAppStore.getInitialState());
      });
      render(component());
      expect(screen.queryByRole("button", { name: "Search filters" })).not.toBeInTheDocument();
    });

    it("opens the filter panel from the filter-toggle control", async () => {
      render(component());

      expect(screen.queryByLabelText("Search filters panel")).not.toBeInTheDocument();

      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));

      expect(screen.getByLabelText("Search filters panel")).toBeVisible();
    });

    it("writes an applied filter to the URL and closes the panel", async () => {
      render(component());

      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));
      await userEvent.type(screen.getByLabelText("File Type"), "usd*");
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));

      expect(getLocationSearch()).toBe("?fileType=usd*");
      expect(screen.queryByLabelText("Search filters panel")).not.toBeInTheDocument();
    });

    it("closes the filter panel via Close without changing the URL", async () => {
      render(component());

      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));
      await userEvent.click(screen.getByRole("button", { name: "Close" }));

      expect(screen.queryByLabelText("Search filters panel")).not.toBeInTheDocument();
      expect(getLocationSearch()).toBe("");
    });

    it("pre-fills the panel from existing filter URL params, e.g. a bookmarked or shared search link", async () => {
      render(component(["/test-endpoint/path/?fileType=usd*&createdBy=alice"]));

      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));

      expect(screen.getByLabelText("File Type")).toHaveValue("usd*");
      expect(screen.getByLabelText("Created By")).toHaveValue("alice");
    });
  });
  describe("search image", () => {
    const connect = () =>
      act(() => {
        useAppStore.setState({
          connections: { [testConnection.endpoint]: testConnection },
          endpoints: new Set([testConnection.endpoint]),
          activeConnection: testConnection.endpoint,
        });
      });

    const png = () => new File(["x"], "box.png", { type: "image/png" });

    beforeEach(() => {
      vi.clearAllMocks();
      imageMocks.prepareSearchImage.mockResolvedValue("QUJD");
    });

    it("shows the camera and search controls, and the natural-language placeholder", () => {
      render(component());
      connect();

      expect(screen.getByRole("button", { name: "Search by image" })).toBeVisible();
      expect(screen.getByRole("button", { name: "Submit search" })).toBeVisible();
      expect(screen.getByPlaceholderText("Search assets with natural language…")).toBeVisible();
    });

    it("hides the image controls without an active connection", () => {
      render(component());

      expect(screen.queryByRole("button", { name: "Search by image" })).not.toBeInTheDocument();
    });

    it("keeps a picked image out of the URL and does not include it when the link is shared", async () => {
      const { unmount } = render(component(["/?query=asset&fileType=usd&scope=folder"]));
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());

      expect(await screen.findByRole("img", { name: "Search reference" })).toHaveAttribute(
        "src",
        "data:image/jpeg;base64,QUJD"
      );
      const sharedSearch = getLocationSearch();
      expect(sharedSearch).toBe("?query=asset&fileType=usd&scope=folder");

      unmount();
      render(component([`/${sharedSearch}`]));

      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
      expect(screen.getByRole("textbox", { name: "Search" })).toHaveValue("asset");
    });

    it("attaches an image dropped onto the search box", async () => {
      render(component());
      connect();

      const wrapper = screen.getByRole("textbox", { name: "Search" }).parentElement as HTMLElement;
      fireEvent.drop(wrapper, { dataTransfer: { files: [png()] } });

      expect(await screen.findByRole("img", { name: "Search reference" })).toBeVisible();
      expect(getLocationSearch()).toBe("");
    });

    it("attaches a pasted image without changing the URL", async () => {
      render(component());
      connect();

      fireEvent.paste(screen.getByRole("textbox", { name: "Search" }), { clipboardData: { files: [png()] } });

      expect(await screen.findByRole("img", { name: "Search reference" })).toBeVisible();
      expect(getLocationSearch()).toBe("");
    });

    it("removes the image with the thumbnail's remove badge", async () => {
      render(component(["/?query=asset&fileType=usd&scope=folder"]));
      connect();
      await userEvent.upload(screen.getByLabelText("Search image file"), png());

      await userEvent.click(await screen.findByRole("button", { name: "Remove search image" }));

      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
      expect(getLocationSearch()).toBe("?query=asset&fileType=usd&scope=folder");

      await userEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();
      await userEvent.click(screen.getByRole("button", { name: "Forward" }));
      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
    });

    it("notifies and attaches nothing when the file is not a supported image", async () => {
      imageMocks.prepareSearchImage.mockRejectedValue(new Error("unsupported"));
      render(component());
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());

      await waitFor(() => expect(imageMocks.notify).toHaveBeenCalledWith(expect.objectContaining({ type: "error" })));
      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
      expect(getLocationSearch()).toBe("");
    });

    it("keeps text and folder scope changes made while an image is being prepared", async () => {
      let finishImage!: (image: string) => void;
      const pendingImage = new Promise<string>((resolve) => {
        finishImage = resolve;
      });
      imageMocks.prepareSearchImage.mockReturnValue(pendingImage);
      render(component(["/?fileType=usd"]));
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());
      await userEvent.type(screen.getByRole("textbox", { name: "Search" }), "asset{Enter}");
      await userEvent.click(screen.getByRole("button", { name: "Limit search to current folder" }));
      await act(async () => {
        finishImage("QUJD");
        await pendingImage;
      });

      expect(getLocationSearch()).toBe("?fileType=usd&query=asset&scope=folder");
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();
    });

    it.each(["Back", "Forward"])(
      "ignores an image that finishes preparing after same-path %s navigation",
      async (direction) => {
        let finishImage!: (image: string) => void;
        const pendingImage = new Promise<string>((resolve) => {
          finishImage = resolve;
        });
        imageMocks.prepareSearchImage.mockReturnValueOnce(pendingImage);
        const first = "?query=first&fileType=usd";
        const second = "?query=second&scope=folder";
        render(
          component([
            { pathname: "/folder", search: first, state: { searchImage: "REVG" } },
            { pathname: "/folder", search: second, state: { searchImage: "R0hJ" } },
          ])
        );
        connect();
        if (direction === "Forward") {
          await userEvent.click(screen.getByRole("button", { name: "Back" }));
        }

        await userEvent.upload(screen.getByLabelText("Search image file"), png());
        await userEvent.click(screen.getByRole("button", { name: direction }));
        const expectedSearch = direction === "Back" ? first : second;
        expect(getLocationSearch()).toBe(expectedSearch);

        await act(async () => {
          finishImage("QUJD");
          await pendingImage;
        });

        expect(getLocationSearch()).toBe(expectedSearch);
        expect(screen.getByRole("img", { name: "Search reference" })).toHaveAttribute(
          "src",
          `data:image/jpeg;base64,${direction === "Back" ? "REVG" : "R0hJ"}`
        );
        expect(imageMocks.notify).not.toHaveBeenCalled();

        // Finishing the old upload must not add a history entry or discard forward history.
        await userEvent.click(screen.getByRole("button", { name: direction === "Back" ? "Forward" : "Back" }));
        expect(getLocationSearch()).toBe(direction === "Back" ? second : first);

        // A new image selected after history navigation should still attach normally.
        await userEvent.upload(screen.getByLabelText("Search image file"), png());
        await waitFor(() =>
          expect(screen.getByRole("img", { name: "Search reference" })).toHaveAttribute(
            "src",
            "data:image/jpeg;base64,QUJD"
          )
        );
      }
    );

    it("ignores a pending image after a history round trip between identical URLs", async () => {
      let finishImage!: (image: string) => void;
      const pendingImage = new Promise<string>((resolve) => {
        finishImage = resolve;
      });
      imageMocks.prepareSearchImage.mockReturnValueOnce(pendingImage);
      render(component(["/folder?query=asset", "/folder?query=asset"]));
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());
      await userEvent.click(screen.getByRole("button", { name: "Back" }));
      await userEvent.click(screen.getByRole("button", { name: "Forward" }));
      await act(async () => {
        finishImage("QUJD");
        await pendingImage;
      });

      expect(getLocationSearch()).toBe("?query=asset");
      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
    });

    it("ignores a pending image error after same-path history navigation", async () => {
      let failImage!: (error: Error) => void;
      const pendingImage = new Promise<string>((_resolve, reject) => {
        failImage = reject;
      });
      imageMocks.prepareSearchImage.mockReturnValueOnce(pendingImage);
      render(component(["/folder?query=first", "/folder?query=second"]));
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());
      await userEvent.click(screen.getByRole("button", { name: "Back" }));
      await act(async () => {
        failImage(new Error("unsupported"));
        await pendingImage.catch(() => undefined);
      });

      expect(getLocationSearch()).toBe("?query=first");
      expect(imageMocks.notify).not.toHaveBeenCalled();
      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
    });

    it("keeps the image when submitting or clearing text and changing filters or scope", async () => {
      render(component());
      connect();
      await userEvent.upload(screen.getByLabelText("Search image file"), png());

      await userEvent.type(screen.getByRole("textbox", { name: "Search" }), "asset{Enter}");
      expect(getLocationSearch()).toBe("?query=asset");
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

      await userEvent.click(screen.getByRole("button", { name: "Search filters" }));
      await userEvent.type(screen.getByLabelText("File Type"), "usd");
      await userEvent.click(screen.getByRole("button", { name: "Apply" }));
      expect(getLocationSearch()).toBe("?query=asset&fileType=usd");
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

      await userEvent.click(screen.getByRole("button", { name: "Limit search to current folder" }));
      expect(getLocationSearch()).toBe("?query=asset&fileType=usd&scope=folder");
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();

      await userEvent.click(screen.getByRole("button", { name: "Clear search" }));
      expect(getLocationSearch()).toBe("?fileType=usd&scope=folder");
      expect(screen.getByRole("img", { name: "Search reference" })).toBeVisible();
    });

    it("ignores an image that finishes preparing after navigating to another folder", async () => {
      let finishImage!: (image: string) => void;
      const pendingImage = new Promise<string>((resolve) => {
        finishImage = resolve;
      });
      imageMocks.prepareSearchImage.mockReturnValue(pendingImage);
      render(component(["/first-folder?query=first", "/second-folder?query=second"]));
      connect();

      await userEvent.upload(screen.getByLabelText("Search image file"), png());
      await userEvent.click(screen.getByRole("button", { name: "Back" }));
      await act(async () => {
        finishImage("QUJD");
        await pendingImage;
      });

      expect(getLocationSearch()).toBe("?query=first");
      expect(screen.queryByRole("img", { name: "Search reference" })).not.toBeInTheDocument();
    });

    it("runs the search when the search icon is activated", async () => {
      render(component());
      connect();

      await userEvent.type(screen.getByRole("textbox", { name: "Search" }), "asset");
      await userEvent.click(screen.getByRole("button", { name: "Submit search" }));

      expect(getLocationSearch()).toBe("?query=asset");
    });
  });
});
