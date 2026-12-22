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

import { IconCheck } from "@tabler/icons-react";
import { List, Loader, Stack, Text, Title } from "@mantine/core";
import { LoaderError } from "@/components/LoaderError";
import { useConnectionServicesQuery } from "@/hooks/useConnectionServicesQuery";
import { getDiscoveryDisplayName } from "@/services/discoveryService";
import { Connection } from "@/state/slices/connectionSlice";

export interface ConnectionServicesProps {
  connection: Connection;
}

/** Lists the services advertised by discovery for a connection, with their versions. */
export function ConnectionServices({ connection }: ConnectionServicesProps) {
  const deployment = getDiscoveryDisplayName(connection.info.discovery);

  return (
    <Stack gap="xs" mt="lg" w="100%">
      <Stack gap={0}>
        <Title order={4}>Services</Title>
        <Text c="dimmed" fz="xs" truncate title={deployment}>
          {deployment}
        </Text>
      </Stack>
      <ServiceList connection={connection} />
    </Stack>
  );
}

function ServiceList({ connection }: ConnectionServicesProps) {
  const query = useConnectionServicesQuery(connection);

  if (query.isLoading) {
    return <Loader size="sm" aria-label="Loading services" />;
  }

  if (query.isError) {
    return <LoaderError title="Failed to load services">{query.error.message}</LoaderError>;
  }

  if (!query.data?.length) {
    return (
      <Text c="dimmed" fz="sm">
        No services found.
      </Text>
    );
  }

  return (
    <List spacing={4} icon={<IconCheck size={16} color="var(--mantine-color-green-filled)" />} center>
      {query.data.map((service) => (
        <List.Item key={service.name}>
          <Text span>{service.name}</Text>
          {service.version && (
            <Text span c="dimmed" ml="xs">
              {service.version}
            </Text>
          )}
        </List.Item>
      ))}
    </List>
  );
}
