# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Resolve source-relative links against the checkout before making site URLs."""

from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from docutils import nodes
from sphinx import addnodes
from sphinx.util import logging

LOGGER = logging.getLogger(__name__)
PRIVATE_PARTS = {".ovplc", "evals"}


def resolve_links(app, doctree):
    docs = Path(app.srcdir).resolve()
    repository = docs.parent
    sources = {
        Path(app.env.doc2path(docname)).resolve(): docname
        for docname in app.env.found_docs
    }
    # MyST records GitHub-compatible heading slugs separately from Docutils'
    # HTML IDs (apostrophes and underscores differ). Publish those aliases
    # too, preserving existing IDs and refusing to overwrite another target.
    for slug, (_, node_id, _) in getattr(doctree, "myst_slugs", {}).items():
        if slug not in doctree.ids and node_id in doctree.ids:
            section = doctree.ids[node_id]
            section["ids"].append(slug)
            doctree.ids[slug] = section
    for node in doctree.findall(nodes.reference):
        uri = node.get("refuri")
        if not uri:
            continue
        parsed = urlsplit(uri)
        if parsed.scheme or parsed.netloc or not parsed.path:
            continue
        source = Path(node.source or app.env.doc2path(app.env.docname)).resolve()
        target = (source.parent / unquote(parsed.path)).resolve()
        if not target.is_relative_to(repository):
            LOGGER.warning("Link escapes repository: %s", uri, location=node)
            continue
        relative = target.relative_to(repository)
        if (PRIVATE_PARTS.intersection(relative.parts)
                or relative.parts[:2] == ("docs", "plc")):
            LOGGER.warning("Link targets private content: %s", uri, location=node)
            continue
        if not target.exists():
            LOGGER.warning("Missing repository link target: %s", uri, location=node)
            continue
        # Keep checkout-specific guides usable before publication and offline.
        # Let Sphinx track and copy only explicitly linked example files.
        example = target.is_relative_to(docs / "getting_started") and target.suffix in {
            ".sh", ".py", ".yaml", ".conf"
        }
        if ((example or target == docs / "requirements.txt")
                and target.is_file() and not parsed.query and not parsed.fragment):
            download = addnodes.download_reference(
                node.rawsource, "", *node.children,
                reftarget="/" + target.relative_to(docs).as_posix(),
            )
            download.source, download.line = node.source, node.line
            node.replace_self(download)
            continue
        docname = sources.get(target)
        if docname is not None:
            path = app.builder.get_relative_uri(app.env.docname, docname)
            node["internal"] = True
        else:
            kind = "tree" if target.is_dir() else "blob"
            revision = quote(app.config.docs_revision, safe="")
            path = (f"https://github.com/{app.config.docs_repository}/{kind}/"
                    f"{revision}/{quote(relative.as_posix(), safe='/')}")
        node["refuri"] = urlunsplit(("", "", path, parsed.query, parsed.fragment))


class HTMLLinks(HTMLParser):
    """Collect links and anchors from the completed HTML, including theme links."""

    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.anchors = set()
        self.links = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.anchors.update(attrs[key] for key in ("id", "name") if key in attrs)
        self.links.extend(attrs[key] for key in ("href", "src") if key in attrs)


def check_output(app, exception):
    if exception is not None or app.builder.format != "html":
        return
    output = Path(app.outdir).resolve()
    pages = {
        path: HTMLLinks(path.read_text(encoding="utf-8"))
        for path in output.rglob("*.html")
        if path.relative_to(output).parts[0] not in {"_static", "_sources"}
    }
    for source, page in pages.items():
        for uri in page.links:
            parsed = urlsplit(uri)
            if parsed.scheme or parsed.netloc:
                continue
            target = (source.parent / unquote(parsed.path)).resolve() if parsed.path else source
            if target.is_dir():
                target /= "index.html"
            if not target.is_relative_to(output) or not target.exists():
                LOGGER.warning("Missing rendered target in %s: %s", source.relative_to(output), uri)
            elif parsed.fragment and target in pages:
                if unquote(parsed.fragment) not in pages[target].anchors:
                    LOGGER.warning("Missing rendered anchor in %s: %s", source.relative_to(output), uri)


def setup(app):
    app.add_config_value("docs_repository", "NVIDIA-Omniverse/usd-content-workspace", "env")
    app.add_config_value("docs_revision", "main", "env")
    # Convert source links before Sphinx collects downloads at priority 500.
    app.connect("doctree-read", resolve_links, priority=400)
    app.connect("build-finished", check_output)
    return {"version": "1", "parallel_read_safe": True, "parallel_write_safe": True}
