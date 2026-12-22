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

import { IconClipboardList, IconFileUpload, IconFolderPlus, IconFolderUp } from "@tabler/icons-react";
import { QueryClient, QueryKey, useQuery, useQueryClient } from "@tanstack/react-query";
import { ContextMenuItem } from "mantine-contextmenu";
import { Loader } from "@mantine/core";
import { modals } from "@mantine/modals";
import { useAppConfig } from "@/hooks/useAppConfig";
import { useFileUpload } from "@/hooks/useFileUpload";
import { useFolderContentQuery } from "@/hooks/useFolderContentQuery";
import { useNewFolderMutation } from "@/hooks/useNewFolderMutation";
import { usePathClipboard } from "@/hooks/usePathClipboard";
import { contentMetadataQueryKey, getPathMetadata } from "@/hooks/usePathMetadata";
import { useServiceApi } from "@/hooks/useServiceApi";
import { PathMetadata } from "@/services/storage/metadataService";
import { Connection } from "@/state/slices/connectionSlice";

export interface CurrentFolderContextMenuContentProps {
  connection: Connection;
  onClose: () => void;
}

export function CurrentFolderContextMenuContent({ connection, onClose }: CurrentFolderContextMenuContentProps) {
  const clipboard = usePathClipboard(connection.endpoint);
  const queryClient = useQueryClient();
  const { requestTimeout } = useAppConfig();
  const { createServiceApi } = useServiceApi();
  const { uploadFiles, uploadFolder } = useFileUpload();
  const newFolderMutation = useNewFolderMutation();
  const { isError: listingFailed } = useFolderContentQuery(connection.endpoint, connection.currentFolder, false);

  const { data: metadata, isPending } = useQuery({
    queryKey: [connection.endpoint, connection.currentFolder, "current-folder-context-menu-metadata"],
    queryFn: () =>
      getFreshCachedMetadata(queryClient, contentMetadataQueryKey(connection.endpoint, connection.currentFolder)) ??
      getPathMetadata(connection.currentFolder, connection, { requestTimeout }, createServiceApi),
    enabled: !listingFailed,
    staleTime: 0,
  });

  if (!listingFailed && isPending) {
    return (
      <ContextMenuItem
        disabled
        icon={<Loader size={16} />}
        submenuProps={{}}
        title="Checking permissions…"
        onHide={onClose}
      />
    );
  }

  const disabled = listingFailed || !metadata?.acl.value.includes("write");
  const items = [
    {
      key: "paste",
      title: "Paste",
      icon: <IconClipboardList size={16} />,
      disabled,
      hidden: !clipboard.canPaste(connection.currentFolder),
      onClick: () => {
        modals.openContextModal({
          modal: "copy",
          title: "Paste",
          innerProps: {
            source: clipboard.items,
            destination: connection.currentFolder,
            operation: clipboard.operation,
            onConfirm: (destination, overwrite) => {
              clipboard.paste.mutate({ destination, overwrite });
            },
          },
        });
      },
    },
    {
      key: "new-folder",
      title: "New folder",
      icon: <IconFolderPlus size={16} />,
      disabled,
      onClick: () => {
        modals.openContextModal({
          modal: "newFolder",
          title: "New Folder",
          innerProps: {
            onCreateFolder: newFolderMutation.mutateAsync,
          },
        });
      },
    },
    {
      key: "upload-folder",
      title: "Upload folder",
      icon: <IconFolderUp size={16} />,
      disabled,
      onClick: () => {
        void showDirectoryPicker({ mode: "readwrite" }).then((directoryHandle) => uploadFolder(directoryHandle));
      },
    },
    {
      key: "upload-files",
      title: "Upload files",
      icon: <IconFileUpload size={16} />,
      disabled,
      onClick: () => {
        void showOpenFilePicker({ multiple: true }).then((fileHandles) => uploadFiles(fileHandles));
      },
    },
  ];

  return items.map(({ key, hidden, ...item }) =>
    hidden ? null : <ContextMenuItem key={key} {...item} submenuProps={{}} onHide={onClose} />
  );
}

function getFreshCachedMetadata(queryClient: QueryClient, queryKey: QueryKey): PathMetadata | undefined {
  const query = queryClient.getQueryCache().find<PathMetadata>({ queryKey, exact: true });
  if (!query) {
    return undefined;
  }
  const { staleTime } = queryClient.defaultQueryOptions<PathMetadata>({ queryKey });
  const resolvedStaleTime = typeof staleTime === "function" ? staleTime(query) : staleTime;
  return query.isStaleByTime(resolvedStaleTime) ? undefined : query.state.data;
}
