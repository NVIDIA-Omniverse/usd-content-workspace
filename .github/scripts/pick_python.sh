#!/usr/bin/env bash
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Prints the CPython version a CI job should give uv (UV_PYTHON).
#
#   pick_python.sh <python> <python-from>
#
# With <python-from>, a Dockerfile path, prints the X.Y.Z of the first
# `FROM ... python:<X.Y.Z>-slim` line in it, so the job tests on the
# interpreter the image is built on. Otherwise prints <python> as given.
set -euo pipefail

python="${1:-}"
python_from="${2:-}"

if [ -n "$python_from" ]; then
  version="$(sed -nE 's/^FROM[[:space:]].*python:([0-9]+\.[0-9]+\.[0-9]+)-slim([[:space:]].*)?$/\1/Ip' "$python_from" | head -n 1)"
  if [ -z "$version" ]; then
    echo "::error file=$python_from::No 'FROM ... python:<X.Y.Z>-slim' line to take the interpreter from." >&2
    exit 1
  fi
  printf '%s\n' "$version"
elif [ -n "$python" ]; then
  printf '%s\n' "$python"
else
  echo "::error::Set either python or python-from for this row." >&2
  exit 1
fi
