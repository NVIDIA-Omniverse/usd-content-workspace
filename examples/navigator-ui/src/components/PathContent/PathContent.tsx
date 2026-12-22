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

import { IconFolderOff, IconSearchOff } from "@tabler/icons-react";
import { Alert, Box, Button, Progress } from "@mantine/core";
import { LoaderError } from "@/components/LoaderError";
import { PathContentGrid } from "@/components/PathContentGrid";
import { PathContentTable } from "@/components/PathContentTable";
import { useCurrentFolderContextMenu } from "@/hooks/useCurrentFolderContextMenu";
import { useFolderContentData, useFolderContentQuery } from "@/hooks/useFolderContentQuery";
import { usePathSubscription } from "@/hooks/usePathSubscription";
import { useSearchAvailable } from "@/hooks/useSearchAvailable";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { useSearchImage } from "@/hooks/useSearchImage";
import { useSearchQuery, useSearchResultsData } from "@/hooks/useSearchQuery";
import { useSearchQueryParam } from "@/hooks/useSearchQueryParam";
import { useSelectionContext } from "@/hooks/useSelectionContext";
import { useStorageSubscription } from "@/hooks/useStorageSubscription";
import { useThumbnailSubscription } from "@/hooks/useThumbnailSubscription";
import { hasActiveFilters } from "@/services/searchService";
import { Connection, useActiveConnection, useAppStore } from "@/state/appStore";
import { PathContentView } from "@/state/slices/applicationSlice";
import { getPathName } from "@/util/url";
import { PathContentBar } from "./PathContentBar";
import styles from "./PathContent.module.css";

export function PathContent() {
  const connection = useActiveConnection();
  const searchAvailable = useSearchAvailable(connection);
  const { isSearchActive } = useSelectionContext(connection, searchAvailable);
  if (!connection) {
    return <Box className={styles.root}>No active connection.</Box>;
  }

  if (isSearchActive) {
    return <SearchResultsBody connection={connection} />;
  }

  return <PathContentBody connection={connection} />;
}

function PathContentBody({ connection }: { connection: Connection }) {
  const view = useAppStore((state) => state.viewType);
  const query = useFolderContentQuery(connection.endpoint, connection.currentFolder);
  const { errorDetails } = query;
  const folderNotFound = errorDetails?.reason === "not-found";
  const data = useFolderContentData(query);
  const pathSubscription = usePathSubscription(connection);

  useStorageSubscription(connection, pathSubscription);
  useThumbnailSubscription(connection, pathSubscription);

  const folderName = getPathName(connection.currentFolder || connection.endpoint);
  const handleContextMenu = useCurrentFolderContextMenu(connection);
  return (
    <Box
      aria-label={`${folderName} content`}
      className={styles.view}
      onContextMenu={(event) => void handleContextMenu(event)}
    >
      <Progress
        aria-label={`Loading ${folderName} content`}
        className={`${styles.progress} ${query.isFetching || query.hasNextPage ? styles.progressVisible : styles.progressHidden}`}
        size="xs"
        value={100}
        animated
      />

      {errorDetails ? (
        <LoaderError
          color={folderNotFound ? "gray" : undefined}
          icon={folderNotFound ? <IconFolderOff /> : undefined}
          title={errorDetails.title}
          variant={folderNotFound ? "default" : undefined}
        >
          {errorDetails.message}
        </LoaderError>
      ) : view === PathContentView.Table ? (
        <PathContentTable connection={connection} data={data} />
      ) : (
        <PathContentGrid connection={connection} data={data} />
      )}

      <PathContentBar itemCount={data.length} />
    </Box>
  );
}

function SearchResultsBody({ connection }: { connection: Connection }) {
  const view = useAppStore((state) => state.viewType);
  const query = useSearchQueryParam();
  const { filters } = useSearchFiltersParam();
  const { image } = useSearchImage();
  const searchQuery = useSearchQuery(connection.endpoint);
  const { errorDetails } = searchQuery;
  const searchUnavailable = errorDetails?.reason === "unavailable";
  const data = useSearchResultsData(searchQuery);
  const isLoading = searchQuery.isFetching || (searchQuery.hasNextPage && !searchQuery.isError);
  const hasLoadedPages = !!searchQuery.data?.pages.length;

  return (
    <Box aria-label="Search results content" className={styles.view}>
      <Progress
        aria-hidden={!isLoading}
        aria-label="Loading search results"
        className={`${styles.progress} ${isLoading ? styles.progressVisible : styles.progressHidden}`}
        size="xs"
        value={100}
        animated
      />

      {searchQuery.isError && hasLoadedPages && (
        <Alert color="yellow" title="Some search results could not be loaded" m="sm" style={{ flexShrink: 0 }}>
          The results shown may be incomplete. Try again to load the remaining results.
          <Box mt="xs">
            <Button
              size="xs"
              loading={searchQuery.isFetching}
              onClick={() =>
                void (searchQuery.isFetchNextPageError ? searchQuery.fetchNextPage() : searchQuery.refetch())
              }
            >
              Retry search
            </Button>
          </Box>
        </Alert>
      )}

      {errorDetails && !hasLoadedPages ? (
        <LoaderError
          color={searchUnavailable ? "gray" : undefined}
          icon={searchUnavailable ? <IconSearchOff /> : undefined}
          title={errorDetails.title}
          variant={searchUnavailable ? "default" : undefined}
        >
          {errorDetails.message}
        </LoaderError>
      ) : !isLoading && !searchQuery.isError && data.length === 0 ? (
        <LoaderError color="gray" icon={<IconSearchOff />} variant="default" title="No results found">
          {query.trim() ? (
            <>No assets matched &ldquo;{query}&rdquo;.</>
          ) : hasActiveFilters(filters) ? (
            "No assets matched the active filters."
          ) : image ? (
            "No assets matched the image."
          ) : (
            "No assets found in this folder."
          )}
        </LoaderError>
      ) : view === PathContentView.Table ? (
        <PathContentTable connection={connection} data={data} />
      ) : (
        <PathContentGrid connection={connection} data={data} />
      )}

      <PathContentBar itemCount={data.length} />
    </Box>
  );
}
