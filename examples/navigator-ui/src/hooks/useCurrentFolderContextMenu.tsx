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
import { useContextMenu } from "mantine-contextmenu";
import { CurrentFolderContextMenuContent } from "@/components/PathContextMenu";
import { Connection, rootFolderPath } from "@/state/slices/connectionSlice";

export function useCurrentFolderContextMenu(connection: Connection) {
  const contextMenu = useContextMenu();

  return (event: React.MouseEvent) => {
    event.persist();
    event.preventDefault();
    event.stopPropagation();

    const isTopLevelAddress = connection.currentFolder === rootFolderPath;
    if (isTopLevelAddress) {
      return;
    }

    return contextMenu.showContextMenu((close) => (
      <CurrentFolderContextMenuContent connection={connection} onClose={close} />
    ))(event);
  };
}
