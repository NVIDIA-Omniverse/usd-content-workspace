# SPDX-FileCopyrightText: Copyright 2026 NVIDIA CORPORATION & AFFILIATES
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

FROM node:22-alpine AS build

# Install project dependencies
WORKDIR /app
COPY package.json .
COPY package-lock.json .

RUN --mount=type=secret,id=npmrc,target=/root/.npmrc npm ci --ignore-scripts

# Build the project
COPY public public
COPY src src
COPY index.html .
COPY tsconfig.json .
COPY tsconfig.app.json .
COPY tsconfig.node.json .
COPY vite.config.ts .
RUN npm run build

FROM nvcr.io/nvidia/omniverse/simple-nginx:1.1.8 AS serve
COPY --from=build /app/dist /var/www/html
COPY LICENSE.txt .
COPY ATTRIBUTIONS.md .

EXPOSE 8080

USER 1000:1000

CMD ["nginx", "-g", "daemon off;"]

