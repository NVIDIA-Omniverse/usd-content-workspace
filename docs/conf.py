# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Build the workspace documentation from the repository checkout."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

project = "NVIDIA usd-content-workspace"
author = "NVIDIA Corporation"
copyright = "2026, NVIDIA Corporation"
extensions = ["myst_parser", "repository_links"]
source_suffix = {".rst": "restructuredtext", ".md": "markdown"}
root_doc = "index"
exclude_patterns = ["plc", "_build", ".venv"]
myst_heading_anchors = 6
# The repository_links extension resolves both Markdown and reST links.
myst_all_links_external = True

html_theme = "nvidia_sphinx_theme"
html_show_sourcelink = False
html_copy_source = False
html_static_path = ["_static"]
html_css_files = ["mobile.css"]
html_js_files = ["prompts.js", "navigation.js"]
# Start with the same branches open on every page, including Quickstart.
html_theme_options = {"navigation_depth": 5, "show_nav_level": 3}
templates_path = ["_templates"]
html_sidebars = {"**": ["workspace-nav.html"]}
