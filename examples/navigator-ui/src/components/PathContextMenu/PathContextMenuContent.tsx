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

import React from "react";
import { IconCopy, IconDownload, IconFolderOpen, IconPencil, IconScissors, IconTrash } from "@tabler/icons-react";
import { useQuery } from "@tanstack/react-query";
import { ContextMenuItem } from "mantine-contextmenu";
import { Loader } from "@mantine/core";
import { modals } from "@mantine/modals";
import { useAppConfig } from "@/hooks/useAppConfig";
import { useFolderContentQuery } from "@/hooks/useFolderContentQuery";
import { useNotification } from "@/hooks/useNotification";
import { usePathClipboard } from "@/hooks/usePathClipboard";
import { getPathMetadata } from "@/hooks/usePathMetadata";
import { CreateServiceApi, useServiceApi } from "@/hooks/useServiceApi";
import { PathMetadata } from "@/services/storage/metadataService";
import { Connection } from "@/state/appStore";
import { Path, PathType, SearchResultItem } from "@/state/path";
import { Batch } from "@/util/batch";

export function PathContextMenuContent({
  clipboard,
  connection,
  paths,
  onClose,
  onDelete,
  onDownload,
  onOpenFileLocation,
  onRename,
}: PathContextMenuContentProps) {
  const notifications = useNotification();
  const { requestTimeout, batchSize } = useAppConfig();
  const { createServiceApi } = useServiceApi();

  // Observe the existing listing so an open menu reflects errors and recovery.
  const { isError: listingFailed } = useFolderContentQuery(connection.endpoint, paths[0]?.resourceAddress ?? "", false);
  const enabled = !(paths.length === 1 && paths[0].isFolderLike && listingFailed);

  const { data: result, isLoading } = useQuery({
    enabled,
    queryKey: [connection.endpoint, connection.currentFolder, paths, "context-menu-metadata"],
    queryFn: async () => {
      try {
        return await fetchPathsMetadata(paths, connection, requestTimeout, batchSize, createServiceApi);
      } catch (e) {
        onClose();
        notifications.show({
          type: "error",
          title: "Error loading permissions",
          message: e instanceof Error ? e.message : "Failed to load permissions.",
        });
        return null;
      }
    },
  });

  if (enabled && isLoading) {
    return (
      <ContextMenuItem
        onHide={onClose}
        submenuProps={{}}
        title="Checking permissions…"
        icon={<Loader size={16} />}
        disabled
      />
    );
  }

  if (enabled && !result) {
    return null;
  }

  const { paths: resultPaths, metadata } = enabled ? result! : { paths, metadata: [] };
  const hasNonTopLevelAddress = resultPaths.some((path) => path.type !== PathType.TopLevelAddress);
  const searchResult = resultPaths.length === 1 && "location" in resultPaths[0] ? resultPaths[0] : undefined;

  return (
    <>
      {searchResult && (
        <ContextMenuItem
          icon={<IconFolderOpen size={16} />}
          submenuProps={{}}
          title="Open file location"
          onClick={() => onOpenFileLocation(searchResult)}
          onHide={onClose}
        />
      )}
      <ContextMenuItem
        onHide={onClose}
        submenuProps={{}}
        title="Download"
        icon={<IconDownload size={16} />}
        disabled={!enabled || metadata.some((meta) => !meta?.acl.value.includes("read"))}
        onClick={() => void onDownload(resultPaths)}
      />
      <ContextMenuItem
        onHide={onClose}
        submenuProps={{}}
        title="Copy"
        icon={<IconCopy size={16} />}
        disabled={!enabled || metadata.some((meta) => !meta?.acl.value.includes("read"))}
        onClick={() => clipboard.copy(resultPaths)}
      />
      {onRename && resultPaths.length === 1 && resultPaths[0].type !== PathType.TopLevelAddress && (
        <ContextMenuItem
          onHide={onClose}
          submenuProps={{}}
          title="Rename"
          icon={<IconPencil size={16} />}
          disabled={!enabled || metadata.some((meta) => !meta?.acl.value.includes("write"))}
          onClick={() => onRename(resultPaths[0])}
        />
      )}
      {hasNonTopLevelAddress && (
        <ContextMenuItem
          onHide={onClose}
          submenuProps={{}}
          title="Cut"
          icon={<IconScissors size={16} />}
          disabled={!enabled || metadata.some((meta) => !meta?.acl.value.includes("write"))}
          onClick={() => clipboard.cut(resultPaths)}
        />
      )}
      {hasNonTopLevelAddress && (
        <ContextMenuItem
          onHide={onClose}
          submenuProps={{}}
          title="Delete"
          icon={<IconTrash size={16} />}
          disabled={!enabled || metadata.some((meta) => !meta?.acl.value.includes("write"))}
          onClick={() => {
            modals.openContextModal({
              modal: "delete",
              title: "Delete",
              innerProps: {
                paths: resultPaths,
                onConfirm: () => onDelete(resultPaths),
              },
            });
          }}
        />
      )}
    </>
  );
}

export interface PathContextMenuContentProps {
  clipboard: ReturnType<typeof usePathClipboard>;
  connection: Connection;
  paths: Path[];
  onClose: () => void;
  onDelete: (paths: Path[]) => void;
  onDownload: (paths: Path[]) => void;
  onOpenFileLocation: (path: SearchResultItem) => void;
  onRename?: (path: Path) => void;
}

export interface GetMetadataResult {
  paths: Path[];
  metadata: PathMetadata[];
}

async function fetchPathsMetadata(
  paths: Path[],
  connection: Connection,
  requestTimeout: number,
  batchSize: number,
  createServiceApi: CreateServiceApi
): Promise<GetMetadataResult> {
  if (paths.length === 1) {
    const metadata = await getPathMetadata(paths[0].resourceAddress, connection, { requestTimeout }, createServiceApi);
    return { paths, metadata: [metadata] };
  }

  const resultsMap = new Map<string, PathMetadata>();
  let rejectBatch: (reason: unknown) => void;
  const batchErrorPromise = new Promise<GetMetadataResult>((_, reject) => {
    rejectBatch = reject;
  });
  const batch = new Batch<Path, PathMetadata>(
    async (path) => getPathMetadata(path.resourceAddress, connection, { requestTimeout }, createServiceApi),
    {
      batchSize,
      onItemSuccess: (item, result) => {
        if (result) {
          resultsMap.set(item.resourceAddress, result);
        }
      },
      onItemError: (_item, error) => {
        rejectBatch(error);
      },
    }
  );
  await batch.add(paths);
  await Promise.race([batch.flush(), batchErrorPromise]);
  return {
    paths,
    metadata: paths.map((p) => resultsMap.get(p.resourceAddress)!),
  };
}
