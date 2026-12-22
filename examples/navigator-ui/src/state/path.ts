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

import { SearchResult } from "@/services/searchService";
import { ListItem } from "@/services/storage";
import { formatDate } from "@/util/date";
import { formatBytes } from "@/util/file";
import { ensureFolderPath, getFileExtension, getParentPath, getPathName, toUrlPathname } from "@/util/url";

export const enum PathType {
  File = "File",
  Folder = "Folder",
  TopLevelAddress = "Top-level address",
}

export type Path = TopLevelAddressItem | FolderListItem | FileListItem | SearchResultItem;
export interface PathShortInfo {
  type: PathType;
  resourceAddress: string;
}
export type TopLevelAddressItem = Omit<ListItem, "metadata" | "resourceIdentity"> & {
  name: string;
  type: PathType.TopLevelAddress;
  displayedType: "Bucket";
  isFolderLike: true;
};

export type FolderListItem = Omit<ListItem, "metadata" | "resourceIdentity"> & {
  name: string;
  type: PathType.Folder;
  isFolderLike: true;
  displayedType: "Folder";
};
export type FileListItem = ListItem & {
  name: string;
  type: PathType.File;
  displayedType: string;
  isFolderLike: false;
  bytes: number;
  size: string;
  modified: string;
};

export type SearchResultItem = Omit<FileListItem, "resourceIdentity"> & {
  // Search results have no storage identity; resolve it by address before identity-based operations.
  resourceIdentity?: string;
  // Parent folder path shown in the search result's Name tooltip.
  location: string;
  // USD Search relevance score for this result.
  score: number;
};

export function createFileListItem(file: ListItem): FileListItem {
  return {
    name: getPathName(file.resourceAddress),
    type: PathType.File,
    isFolderLike: false,
    bytes: file.metadata.dataObjectSize,
    size: formatBytes(file.metadata.dataObjectSize),
    displayedType: getFileExtension(file.resourceAddress),
    modified: formatDate(file.metadata.lastModifiedTimestamp),
    ...file,
  };
}

export function createFolderListItem(resourceAddress: string): FolderListItem {
  return {
    name: getPathName(resourceAddress),
    type: PathType.Folder,
    displayedType: "Folder",
    isFolderLike: true,
    resourceAddress,
  };
}

export function createTopLevelAddressListItem(resourceAddress: string): TopLevelAddressItem {
  return {
    name: getPathName(resourceAddress),
    type: PathType.TopLevelAddress,
    displayedType: "Bucket",
    isFolderLike: true,
    resourceAddress,
  };
}

/**
 * Maps a USD Search `SearchResult` into a `SearchResultItem` row so search results can be
 * rendered through the existing `PathContentTable`/`PathContentGrid`/`PathContentTile` components.
 *
 * All of `SearchResult`'s fields besides `url`/`score` are optional/nullable per the USD Search
 * API, so size/modified/etc. are rendered blank rather than throwing when absent.
 *
 * USD Search does not return a storage `resourceIdentity`. Leave it unset so operations such as
 * copying can resolve the real identity from storage using `resourceAddress` when needed.
 */
export function createSearchResultListItem(result: SearchResult): SearchResultItem {
  const size = result.metadata?.size ?? undefined;
  const modified = result.metadata?.modified ?? undefined;

  return {
    name: getPathName(result.url),
    // The Name tooltip shows just the path within the storage backend, not the full blob
    // storage URL -- `result.url` is a fully qualified URL (e.g. base_key from the wire), so its
    // scheme/host is stripped and a trailing slash added, matching how folder locations display
    // elsewhere in the app. `getParentPath` returns undefined for a bare `scheme://host` URL with
    // no path segments (no real parent to show); fall back to "" so this never throws.
    location: ensureFolderPath(toUrlPathname(getParentPath(result.url) ?? "")),
    type: PathType.File,
    isFolderLike: false,
    resourceAddress: result.url,
    bytes: size ?? 0,
    size: size != null ? formatBytes(size) : "",
    displayedType: getFileExtension(result.url),
    modified: formatDate(modified),
    score: result.score,
    metadata: {
      dataObjectSize: size ?? 0,
      lastModifiedTimestamp: modified,
    },
  };
}
