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

import { useEffect } from "react";
import {
  PathTreeConnectionData,
  PathTreeFolderData,
  PathTreeNodeType,
  PathTreeTopLevelAddressData,
} from "@/components/PathTree/types";
import { useFolderContentQuery } from "@/hooks/useFolderContentQuery";
import { rootFolderPath, useAppStore } from "@/state/appStore";
import { FolderListItem, TopLevelAddressItem } from "@/state/path";
import { folderLikeTreeNode, PathTreeNodeState } from "@/state/slices/pathTreeSlice";

export function usePathTreeNodeQuery(node: PathTreeTopLevelAddressData | PathTreeFolderData | PathTreeConnectionData) {
  const selected = useAppStore((state) => state.selectedNode === node.id);
  const setTreeNodes = useAppStore((state) => state.setTreeNodes);
  const setTreeState = useAppStore((state) => state.setTreeState);

  const endpoint = node.type === PathTreeNodeType.Connection ? node.id : node.endpoint;
  const resourceAddress = node.type === PathTreeNodeType.Connection ? rootFolderPath : node.resourceAddress;
  const query = useFolderContentQuery(endpoint, resourceAddress, selected || !!node.expanded);

  useEffect(() => {
    if (!query.data?.pages.length) {
      return;
    }

    const folders = query.data.pages.flatMap((page) => Array.from(page.folders.values()));
    const orderedFolders = node.type === PathTreeNodeType.Connection ? sortTopLevelAddresses(folders) : folders;

    const updates: Record<string, Partial<PathTreeNodeState>> = {};
    const children = [];
    for (const folder of orderedFolders) {
      const child = folderLikeTreeNode(node.id, folder.resourceAddress);
      children.push(child);
      updates[child] = { data: { resourceAddress: folder.resourceAddress } };
    }

    setTreeNodes(node.id, children);
    setTreeState(updates);
  }, [node.id, node.type, endpoint, query.data, setTreeNodes, setTreeState]);

  return query;
}

function sortTopLevelAddresses(folders: (FolderListItem | TopLevelAddressItem)[]) {
  return folders.sort((a, b) => topLevelAddressCollator.compare(a.resourceAddress, b.resourceAddress));
}

const topLevelAddressCollator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });
