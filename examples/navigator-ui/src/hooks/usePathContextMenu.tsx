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

import React, { useCallback } from "react";
import { useContextMenu } from "mantine-contextmenu";
import { useNavigate } from "react-router-dom";
import { useCallbackRef } from "@mantine/hooks";
import { modals } from "@mantine/modals";
import { PathContextMenuContent } from "@/components/PathContextMenu";
import { useArchiveDownload } from "@/hooks/useArchiveDownload";
import { useDeletePathMutation } from "@/hooks/useDeletePathMutation";
import { useFileDownload } from "@/hooks/useFileDownload";
import { usePathClipboard } from "@/hooks/usePathClipboard";
import { constructPathNavLink } from "@/hooks/usePathNavigation";
import { Connection } from "@/state/appStore";
import { Path } from "@/state/path";
import { getParentPath } from "@/util/url";

export function usePathContextMenu(connection: Connection | undefined) {
  const contextMenu = useContextMenu();
  const navigate = useNavigate();
  const clipboard = usePathClipboard(connection?.endpoint ?? "");
  const { download } = useFileDownload(connection);
  const archive = useArchiveDownload(connection);
  const deleteMutation = useDeletePathMutation(connection);

  // An open context menu retains this handler; use the latest render's download hooks, whose
  // `archive.available` already reflects the Archive service feature flag.
  const handleDownload = useCallbackRef((paths: Path[]) => {
    if (archive.available) {
      archive.download(paths);
      return;
    }
    void showDirectoryPicker({ mode: "readwrite" }).then((directoryHandle) => {
      void download(paths, directoryHandle);
    });
  });

  const onRename = useCallback(
    (path: Path) => {
      modals.openContextModal({
        modal: "rename",
        title: "Rename",
        innerProps: {
          initial: path.name,
          onSubmit: (newName: string) => {
            clipboard.cut([path]);
            clipboard.paste.mutate({ destination: getParentPath(path.resourceAddress), newName });
          },
        },
      });
    },
    [clipboard]
  );

  return useCallback(
    (paths: Path[]) => (event: React.MouseEvent) => {
      if (!connection || !paths || paths.length === 0) {
        return;
      }

      event.preventDefault();
      event.stopPropagation();

      void contextMenu.showContextMenu((close) => {
        return (
          <PathContextMenuContent
            clipboard={clipboard}
            connection={connection}
            paths={paths}
            onClose={close}
            onDelete={(p: Path[]) => deleteMutation.mutate(p)}
            onDownload={handleDownload}
            onOpenFileLocation={(path) => {
              void navigate(constructPathNavLink(connection.endpoint, getParentPath(path.resourceAddress)));
            }}
            onRename={onRename}
          />
        );
      })(event);
    },
    [connection, contextMenu, deleteMutation, handleDownload, onRename, clipboard, navigate]
  );
}
