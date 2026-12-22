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

import { ChangeEvent, ClipboardEvent, DragEvent, useEffect, useRef, useState } from "react";
import { IconCamera, IconFolder, IconSearch, IconX } from "@tabler/icons-react";
import { NavigationType, useLocation, useNavigationType, useSearchParams } from "react-router-dom";
import { ActionIcon, Group, TextInput, Tooltip } from "@mantine/core";
import { useNotification } from "@/hooks/useNotification";
import { useSearchFiltersParam } from "@/hooks/useSearchFiltersParam";
import { useSearchImage } from "@/hooks/useSearchImage";
import { SEARCH_QUERY_PARAM, useSearchQueryParam } from "@/hooks/useSearchQueryParam";
import { Connection } from "@/state/appStore";
import { prepareSearchImage } from "@/util/image";
import { toUrlPathname } from "@/util/url";
import { SearchFiltersPopover } from "./SearchFiltersPopover";
import styles from "./SearchControls.module.css";

export interface SearchControlsProps {
  connection: Connection;
}

export function SearchControls({ connection }: SearchControlsProps) {
  const activeSearchQuery = useSearchQueryParam();
  const [, setSearchParams] = useSearchParams();
  const [searchInput, setSearchInput] = useState(activeSearchQuery);

  const { filters, folderScoped, setFilters } = useSearchFiltersParam();
  const { image, setImage, clearImage } = useSearchImage();
  const notifications = useNotification();
  const imageInputRef = useRef<HTMLInputElement>(null);
  const imageRequestRef = useRef(0);
  const { key: locationKey, pathname, state } = useLocation();
  const navigationType = useNavigationType();
  useEffect(() => {
    // Ignore pending work when leaving this folder or unmounting.
    return () => {
      imageRequestRef.current += 1;
    };
  }, [pathname]);
  useEffect(() => {
    // Text/filter edits can keep a pending image, but Back/Forward restores a separate search.
    // The location key also distinguishes history entries with identical URLs.
    if (navigationType === NavigationType.Pop) {
      imageRequestRef.current += 1;
    }
  }, [locationKey, navigationType]);

  // Keep the input in sync with Back/Forward navigation, shared links, and clearing search elsewhere.
  useEffect(() => {
    setSearchInput(activeSearchQuery);
  }, [activeSearchQuery]);

  function handleToggleFolderScoped() {
    setFilters(filters, !folderScoped);
  }

  const updateSearchQuery = (input: string) => {
    const query = input.trim() ? input : "";
    // Enter can be followed by blur or a submit click. Preserve history when the query is unchanged.
    if (query === activeSearchQuery) {
      return;
    }
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (query) {
          next.set(SEARCH_QUERY_PARAM, query);
        } else {
          next.delete(SEARCH_QUERY_PARAM);
        }
        return next;
      },
      { state }
    );
  };

  // Commit on Enter, blur, or submit, rather than on every keystroke.
  const triggerSearch = () => updateSearchQuery(searchInput);

  const attachImage = async (file: File | undefined) => {
    if (!file) {
      return;
    }
    const request = ++imageRequestRef.current;
    try {
      const base64 = await prepareSearchImage(file);
      if (request === imageRequestRef.current) {
        setImage(base64);
      }
    } catch {
      if (request !== imageRequestRef.current) {
        return;
      }
      notifications.show({
        type: "error",
        title: "Unsupported image",
        message: "That file couldn't be used as a search image. Try a JPEG, PNG, or WebP image.",
      });
    }
  };

  const handleClearImage = () => {
    imageRequestRef.current += 1;
    clearImage();
  };

  const handleImageSelected = (event: ChangeEvent<HTMLInputElement>) => {
    const file = event.currentTarget.files?.[0];
    // Reset so choosing the same file again after removing it still fires onChange.
    event.currentTarget.value = "";
    void attachImage(file);
  };

  const handleImageDrop = (event: DragEvent) => {
    const file = Array.from(event.dataTransfer.files).find((candidate) => candidate.type.startsWith("image/"));
    event.preventDefault();
    void attachImage(file ?? event.dataTransfer.files[0]);
  };

  const handleImagePaste = (event: ClipboardEvent) => {
    const file = Array.from(event.clipboardData.files).find((candidate) => candidate.type.startsWith("image/"));
    // Plain-text pastes fall through to the input untouched.
    if (file) {
      event.preventDefault();
      void attachImage(file);
    }
  };

  const handleClearSearch = () => {
    setSearchInput("");
    updateSearchQuery("");
  };

  return (
    <Group gap={4} wrap="nowrap">
      <Tooltip
        events={{ hover: true, focus: true, touch: false }}
        label={
          folderScoped
            ? "Search all folders"
            : `Limit search to current folder (${toUrlPathname(connection.currentFolder)})`
        }
        position="bottom"
        withArrow
      >
        <ActionIcon
          aria-label="Limit search to current folder"
          aria-pressed={folderScoped}
          variant={folderScoped ? "filled" : "default"}
          onClick={handleToggleFolderScoped}
        >
          <IconFolder size={16} />
        </ActionIcon>
      </Tooltip>
      <TextInput
        aria-label="Search"
        placeholder="Search assets with natural language…"
        w={375}
        value={searchInput}
        rightSectionWidth={(searchInput ? 24 : 0) + (image ? 36 : 0) + 60}
        rightSectionPointerEvents="all"
        rightSection={
          <Group gap={4} wrap="nowrap">
            {searchInput ? (
              <ActionIcon aria-label="Clear search" size="sm" variant="subtle" color="gray" onClick={handleClearSearch}>
                <IconX size={14} />
              </ActionIcon>
            ) : null}
            {image ? (
              <div className={styles.searchImage}>
                <img src={image.thumbnailUrl} alt="Search reference" className={styles.searchImageThumbnail} />
                <ActionIcon
                  aria-label="Remove search image"
                  className={styles.searchImageRemove}
                  size={14}
                  radius="xl"
                  variant="filled"
                  color="dark"
                  onClick={handleClearImage}
                >
                  <IconX size={10} />
                </ActionIcon>
              </div>
            ) : null}
            <Tooltip
              events={{ hover: true, focus: true, touch: false }}
              label="Choose an image to find similar assets"
              position="bottom"
              withArrow
            >
              <ActionIcon
                aria-label="Search by image"
                size="sm"
                variant="subtle"
                color="gray"
                onClick={() => imageInputRef.current?.click()}
              >
                <IconCamera size={18} />
              </ActionIcon>
            </Tooltip>
            <ActionIcon aria-label="Submit search" size="sm" variant="subtle" color="gray" onClick={triggerSearch}>
              <IconSearch size={18} />
            </ActionIcon>
          </Group>
        }
        wrapperProps={{ onDrop: handleImageDrop, onDragOver: (event: DragEvent) => event.preventDefault() }}
        onChange={(event) => setSearchInput(event.currentTarget.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            triggerSearch();
          }
        }}
        onPaste={handleImagePaste}
        onBlur={triggerSearch}
      />
      <input
        ref={imageInputRef}
        type="file"
        accept="image/*"
        aria-label="Search image file"
        hidden
        onChange={handleImageSelected}
      />
      <SearchFiltersPopover connection={connection} />
    </Group>
  );
}
