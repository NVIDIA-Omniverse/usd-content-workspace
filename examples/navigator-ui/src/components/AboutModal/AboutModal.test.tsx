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

import { act } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { useAppStore } from "@/state/appStore";
import { screen, userEvent } from "@/test-utils";
import { testConnection, testEndpoints } from "@/test-utils/msw";
import { renderModal, TestModalProps } from "@/test-utils/render";

vi.mock("@/hooks/useAppConfig", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/hooks/useAppConfig")>();
  return {
    ...actual,
    useAppConfig: () => ({ defaultDiscovery: "", requestTimeout: 30000, batchSize: 25 }),
  };
});

const onClose = vi.fn();

const modal: TestModalProps<"about"> = {
  modal: "about",
  innerProps: {},
  onClose,
};

describe("AboutModal", () => {
  afterEach(() => {
    onClose.mockClear();
  });

  it("displays the application name", async () => {
    await renderModal(modal);

    expect(screen.getByText("Storage Navigator")).toBeVisible();
  });

  it("displays the version number", async () => {
    await renderModal(modal);

    expect(screen.getByText(__APP_VERSION__)).toBeVisible();
  });

  it("displays the logo", async () => {
    await renderModal(modal);

    const logo = screen.getByRole("img");
    expect(logo).toBeVisible();
  });

  it("displays a link to third-party licenses", async () => {
    await renderModal(modal);

    const link: HTMLAnchorElement = screen.getByRole("link", { name: "Third-party licenses" });
    expect(link).toBeVisible();
    expect(link.href).toContain("/ATTRIBUTIONS.md");
    expect(link.target).toBe("_blank");
  });

  it("does not display services without a connection", async () => {
    await renderModal(modal);

    expect(screen.queryByText("Services")).toBeNull();
  });

  it("displays a close button", async () => {
    await renderModal(modal);

    expect(screen.getByRole("button", { name: "Close" })).toBeVisible();
  });

  it("closes the modal when the close button is clicked", async () => {
    await renderModal(modal);

    await userEvent.click(screen.getByRole("button", { name: "Close" }));

    expect(onClose).toHaveBeenCalledOnce();
  });

  describe("with a connection", () => {
    const server = setupServer(...testEndpoints);

    const connectionModal: TestModalProps<"about"> = {
      ...modal,
      innerProps: { endpoint: testConnection.endpoint },
    };

    beforeAll(() => {
      server.listen();
    });

    afterAll(() => {
      server.close();
    });

    beforeEach(() => {
      act(() => {
        useAppStore.setState(useAppStore.getInitialState());
        useAppStore.setState({
          endpoints: new Set([testConnection.endpoint]),
          connections: { [testConnection.endpoint]: testConnection },
        });
        useAppStore.getState().clearDiscoveryCache();
      });
      vi.spyOn(console, "warn").mockReturnValue(undefined);
    });

    afterEach(() => {
      server.resetHandlers(...testEndpoints);
      vi.restoreAllMocks();
    });

    it("displays the discovery deployment under the services heading", async () => {
      await renderModal(connectionModal);

      expect(screen.getByRole("heading", { name: "Services" })).toBeVisible();
      expect(screen.getByText("discovery")).toBeVisible();
      expect(screen.queryByText("test-endpoint")).toBeNull();
    });

    it("displays all services with their versions from discovery v2", async () => {
      server.use(
        http.get("http://discovery/api/v2/services", () =>
          HttpResponse.json({
            "schema-version": 2,
            services: [
              { name: "storage-service", version: "1.2.5-hf.6" },
              { name: "usdsearch-api-gateway", version: "1.29.5" },
              { name: "static-service" },
            ],
          })
        )
      );

      await renderModal(connectionModal);

      expect(await screen.findByText("storage-service")).toBeVisible();
      expect(screen.getByText("1.2.5-hf.6")).toBeVisible();
      expect(screen.getByText("usdsearch-api-gateway")).toBeVisible();
      expect(screen.getByText("1.29.5")).toBeVisible();
      expect(screen.getByText("static-service").closest("li")).toHaveTextContent(/^static-service$/);
    });

    it("displays service names without versions on the discovery v1 fallback", async () => {
      await renderModal(connectionModal);

      const service = await screen.findByText("Storage Service");
      expect(service.closest("li")).toHaveTextContent(/^Storage Service$/);
    });

    it("displays an error when discovery fails", async () => {
      server.use(
        http.get("http://discovery/api/v2/services", () => new HttpResponse(null, { status: 404 })),
        http.get("http://discovery/api/v1/services", () => new HttpResponse(null, { status: 500 }))
      );

      await renderModal(connectionModal);

      expect(await screen.findByText("Failed to load services")).toBeVisible();
    });

    it("does not display services when the connection no longer exists", async () => {
      await renderModal({ ...modal, innerProps: { endpoint: "http://removed-endpoint" } });

      expect(screen.queryByText("Services")).toBeNull();
    });
  });
});
