# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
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

ARG SERVE_IMAGE=nvcr.io/nvidia/omniverse/simple-nginx:1.1.8

FROM node:22-alpine AS build

# Install project dependencies
WORKDIR /app
COPY package.json .
COPY package-lock.json .

RUN --mount=type=secret,id=npmrc,target=/root/.npmrc npm install --ignore-scripts --loglevel verbose

# Build the project
COPY public public
COPY src src
COPY index.html .
COPY postcss.config.cjs .
COPY tsconfig.json .
COPY vite.config.mjs .
COPY vitest.setup.mjs .

ARG APP_VERSION
ENV APP_VERSION=${APP_VERSION}
RUN npm run build

# This Dockerfile is provided for reference: it shows how NVIDIA builds the
# published image. The serve stage can use any nginx image that serves
# /var/www/html with the nginx config provided by the Helm chart; set
# SERVE_IMAGE to choose it (and SERVE_USER below to a user it defines).
FROM ${SERVE_IMAGE} AS serve
COPY --from=build /app/dist /var/www/html
COPY ATTRIBUTIONS.md /var/www/html/ATTRIBUTIONS.md

# Run nginx as an unprivileged user. "nvs" is the user defined by the default
# base image; set SERVE_USER to match the user of another SERVE_IMAGE.
ARG SERVE_USER=nvs
USER ${SERVE_USER}

EXPOSE 8080
