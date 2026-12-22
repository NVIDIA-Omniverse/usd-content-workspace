#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Generate the third-party dependency license inventory.

Run from the repository root (Python 3.11 or later, `cargo` and `uv` on PATH):

    python3 -I docs/licenses/generate_inventory.py [--work-dir DIR] [--date YYYY-MM-DD]

The script reads every tracked lockfile and dependency manifest (`git ls-files`)
without changing the repository, and rewrites `third-party-dependencies.csv` and
`third-party-dependencies.md` next to itself. `cargo metadata` and
`uv pip compile` run on scratch copies in the work directory, which also holds
the HTTP cache. The work directory defaults to
`$XDG_CACHE_HOME/usd-content-workspace-license-inventory` and must stay outside
the repository. Delete it to look every license up again.

Network access: crates.io, registry.npmjs.org, pypi.org and the SPDX license
list on GitHub. `cargo metadata` runs with `--offline` first and falls back to
the network when the local cargo cache is incomplete.

Licenses that package metadata states ambiguously are set in
`license_overrides.json`, keyed `ecosystem:package` or
`ecosystem:package@version`.
"""

import argparse
import csv
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.request
from collections import Counter, defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
CSV_NAME = 'third-party-dependencies.csv'
MD_NAME = 'third-party-dependencies.md'
OVERRIDES_NAME = 'license_overrides.json'
USER_AGENT = 'usd-content-workspace-license-inventory'
REPO_NAME = 'NVIDIA-Omniverse/usd-content-workspace'
RUN_COMMAND = 'python3 -I docs/licenses/generate_inventory.py'
CRATES_IO_SOURCE = 'registry+https://github.com/rust-lang/crates.io-index'
PYPI_INDEX = 'https://pypi.org/simple'
SPDX_LICENSES_URL = 'https://raw.githubusercontent.com/spdx/license-list-data/main/json/licenses.json'
SPDX_EXCEPTIONS_URL = 'https://raw.githubusercontent.com/spdx/license-list-data/main/json/exceptions.json'
CSV_COLUMNS = ['component', 'ecosystem', 'package', 'version', 'scope', 'direct', 'license', 'license_source',
               'copyleft_flag', 'resolution']
RANGE_RESOLUTION = 'declared-ranges (uv pip compile, not a lockfile)'

# Buf Schema Registry modules: license of the published module.
BUF_LICENSES = {
    'buf.build/protocolbuffers/wellknowntypes': 'BSD-3-Clause',
    'buf.build/googleapis/googleapis': 'Apache-2.0',
}
BUF_DESCRIPTIONS = {
    'buf.build/protocolbuffers/wellknowntypes': 'Google protobuf well-known types',
    'buf.build/googleapis/googleapis': 'Google APIs common protos',
}
# Vendored third-party source trees that build as path crates (first-party copies).
VENDORED_DESCRIPTIONS = {
    'storage/reference/externals/azure-sdk': 'NVIDIA fork of the Azure SDK for Rust',
}
# Version-independent notes shown next to flagged packages. A trailing `*` matches a name prefix.
NOTES = {
    'pypi:certifi': 'Mozilla CA bundle, used unmodified',
    'npm:lightningcss*': 'lightningcss ships per-platform binary packages; only the one matching the host is installed',
    'cargo:smartstring': 'statically linked, unmodified',
    'pypi:docutils': ('public domain + BSD-2-Clause + PSF; GPL-3.0-or-later applies only to the sdist-only emacs '
                      'rst.el, which is not in the wheel'),
    'pypi:nvidia-sphinx-theme': ("NVIDIA's own Sphinx theme, published on public PyPI under the NVIDIA License "
                                 'Agreement (proprietary, not an open-source license); used only to build the '
                                 'documentation site, not shipped in any component'),
}
# Packages that earlier reviews asked about: (ecosystem, package, license they were reviewed under).
WATCHED = [
    ('pypi', 'aiostream', 'GPL-3.0-or-later'),
    ('pypi', 'certifi', 'MPL-2.0'),
    ('cargo', 'progenitor', 'MPL-2.0'),
    ('cargo', 'progenitor-client', 'MPL-2.0'),
]
COPYLEFT_FAMILIES = ['AGPL', 'GPL', 'LGPL', 'MPL', 'EPL', 'CDDL', 'SSPL', 'BUSL', 'Commons-Clause']
DEV_PATH_PARTS = {'docs', 'test', 'tests', 'e2e'}

# ---------------------------------------------------------------- license normalization
NORMAL = {
    'mit': 'MIT', 'mit license': 'MIT', 'the mit license': 'MIT', 'mit/x11': 'MIT', 'expat': 'MIT',
    'apache 2.0': 'Apache-2.0', 'apache-2': 'Apache-2.0', 'apache 2': 'Apache-2.0', 'apache2': 'Apache-2.0',
    'apache license 2.0': 'Apache-2.0', 'apache license, version 2.0': 'Apache-2.0', 'apache-2.0': 'Apache-2.0',
    'apache software license': 'Apache-2.0', 'apache license version 2.0': 'Apache-2.0', 'apache': 'Apache-2.0',
    'apache software license 2.0': 'Apache-2.0', 'asl 2': 'Apache-2.0', 'apache license': 'Apache-2.0',
    'bsd-3-clause': 'BSD-3-Clause', 'bsd 3-clause': 'BSD-3-Clause', '3-clause bsd license': 'BSD-3-Clause',
    'new bsd license': 'BSD-3-Clause', 'new bsd': 'BSD-3-Clause', 'modified bsd license': 'BSD-3-Clause',
    'bsd 3-clause license': 'BSD-3-Clause', 'bsd-2-clause': 'BSD-2-Clause', 'simplified bsd': 'BSD-2-Clause',
    'isc': 'ISC', 'isc license': 'ISC', 'isc license (iscl)': 'ISC',
    'psf': 'PSF-2.0', 'psf-2.0': 'PSF-2.0', 'psf license': 'PSF-2.0', 'python software foundation license': 'PSF-2.0',
    'mpl-2.0': 'MPL-2.0', 'mpl 2.0': 'MPL-2.0', 'mozilla public license 2.0 (mpl 2.0)': 'MPL-2.0',
    'unlicense': 'Unlicense', 'the unlicense (unlicense)': 'Unlicense', 'cc0-1.0': 'CC0-1.0', '0bsd': '0BSD',
    'zlib': 'Zlib', 'gnu general public license v3 (gplv3)': 'GPL-3.0-only',
    'gnu general public license v3 or later (gplv3+)': 'GPL-3.0-or-later',
    'gnu lesser general public license v3 (lgplv3)': 'LGPL-3.0-only',
    'gnu lesser general public license v2 or later (lgplv2+)': 'LGPL-2.0-or-later',
    'gnu library or lesser general public license (lgpl)': 'LGPL-2.0-or-later',
    'mozilla public license 1.1 (mpl 1.1)': 'MPL-1.1', 'boost software license 1.0 (bsl-1.0)': 'BSL-1.0',
    'gplv3+': 'GPL-3.0-or-later', 'gpl-3.0+': 'GPL-3.0-or-later', 'lgpl-3.0+': 'LGPL-3.0-or-later',
    'gpl-2.0+': 'GPL-2.0-or-later', 'lgpl-2.1+': 'LGPL-2.1-or-later', 'gpl-3.0': 'GPL-3.0-only',
    'gpl-2.0': 'GPL-2.0-only', 'lgpl-2.1': 'LGPL-2.1-only', 'lgpl-3.0': 'LGPL-3.0-only', 'agpl-3.0': 'AGPL-3.0-only',
}
CLASSIFIER = {
    'MIT License': 'MIT', 'Apache Software License': 'Apache-2.0', 'BSD License': 'BSD',
    'ISC License (ISCL)': 'ISC', 'Python Software Foundation License': 'PSF-2.0',
    'Mozilla Public License 2.0 (MPL 2.0)': 'MPL-2.0', 'The Unlicense (Unlicense)': 'Unlicense',
    'GNU General Public License v3 (GPLv3)': 'GPL-3.0-only',
    'GNU General Public License v3 or later (GPLv3+)': 'GPL-3.0-or-later',
    'GNU General Public License v2 (GPLv2)': 'GPL-2.0-only',
    'GNU Lesser General Public License v3 (LGPLv3)': 'LGPL-3.0-only',
    'GNU Lesser General Public License v2 or later (LGPLv2+)': 'LGPL-2.0-or-later',
    'GNU Library or Lesser General Public License (LGPL)': 'LGPL-2.0-or-later',
    'Historical Permission Notice and Disclaimer (HPND)': 'HPND', 'Zope Public License': 'ZPL-2.1',
    'Boost Software License 1.0 (BSL-1.0)': 'BSL-1.0', 'Mozilla Public License 1.1 (MPL 1.1)': 'MPL-1.1',
    'MIT No Attribution License (MIT-0)': 'MIT-0', 'Universal Permissive License (UPL)': 'UPL-1.0',
    'zlib/libpng License': 'Zlib', 'Eclipse Public License 2.0 (EPL-2.0)': 'EPL-2.0',
    'GNU Affero General Public License v3': 'AGPL-3.0-only',
    'GNU Affero General Public License v3 or later (AGPLv3+)': 'AGPL-3.0-or-later',
    'CEA CNRS Inria Logiciel Libre License, version 2.1 (CeCILL-2.1)': 'CECILL-2.1',
    'Public Domain': 'LicenseRef-Public-Domain',
}
PERMISSIVE = {'MIT', 'MIT-0', 'Apache-2.0', 'BSD-2-Clause', 'BSD-3-Clause', 'BSD-1-Clause', '0BSD', 'ISC',
              'Unicode-DFS-2016', 'Unicode-3.0', 'Zlib', 'CC0-1.0', 'Unlicense', 'BSL-1.0', 'PSF-2.0',
              'Python-2.0', 'Python-2.0.1', 'CDLA-Permissive-2.0', 'OpenSSL', 'BlueOak-1.0.0', 'CC-BY-4.0',
              'CC-BY-3.0', 'WTFPL', 'HPND', 'Artistic-2.0', 'X11', 'NCSA', 'UPL-1.0', 'ZPL-2.1', 'BSD-3-Clause-Clear',
              'Apache-1.1', 'curl', 'MIT-CMU', 'BSD', 'LicenseRef-Public-Domain', 'bzip2-1.0.6', 'ISC-Veillard',
              'Beerware', 'LicenseRef-ring', 'BSD-2-Clause-Patent', 'MIT-Modern-Variant'}
WEAK_PREFIX = ('LGPL', 'MPL', 'EPL', 'CDDL', 'CPL', 'EUPL', 'MS-RL', 'OSL', 'CECILL')
STRONG_PREFIX = ('GPL', 'AGPL', 'SSPL', 'BUSL', 'Commons-Clause', 'RPL', 'SleepyCat')
RANK = {'none': 0, 'weak': 1, 'strong': 2, 'unknown': 3}


def norm_one(s):
    s = s.strip()
    return NORMAL.get(s.lower(), s) if s else s


def normalize(lic):
    """Normalize a license string to an SPDX-style expression."""
    if lic is None:
        return ''
    lic = str(lic).strip()
    if not lic or lic.upper() in ('UNKNOWN', 'NONE', 'NOASSERTION'):
        return ''
    if lic.lower() in NORMAL:
        return NORMAL[lic.lower()]
    lic = lic.replace(' / ', '/')
    if '/' in lic and ' ' not in lic and not lic.startswith('LicenseRef'):  # old cargo style "MIT/Apache-2.0"
        return ' OR '.join(norm_one(p) for p in lic.split('/'))
    out = []
    for t in re.split(r'(\s+|\(|\))', lic):
        if t.upper() in ('OR', 'AND', 'WITH'):
            out.append(t.upper())
        elif t.strip() and t not in ('(', ')'):
            out.append(norm_one(t))
        else:
            out.append(t)
    return ''.join(out).strip()


def tok_category(t):
    if t in PERMISSIVE:
        return 'none'
    if t.startswith(STRONG_PREFIX):
        return 'strong'
    if t.startswith(WEAK_PREFIX):
        return 'weak'
    return 'unknown'


def copyleft(expr):
    """none / weak / strong / unknown; OR takes the most permissive known option, AND the most restrictive."""
    if not expr:
        return 'unknown'
    toks = re.findall(r'\(|\)|[^\s()]+', expr)
    pos = [0]

    def peek():
        return toks[pos[0]] if pos[0] < len(toks) else None

    def atom():
        t = peek()
        pos[0] += 1
        if t == '(':
            v = orexp()
            if peek() == ')':
                pos[0] += 1
            return v
        cat = tok_category(t or '')
        if peek() and peek().upper() == 'WITH':
            pos[0] += 2  # an exception keeps the base category
        return cat

    def andexp():
        v = atom()
        while peek() and peek().upper() == 'AND':
            pos[0] += 1
            v = max(v, atom(), key=lambda c: RANK[c])
        return v

    def orexp():
        v = andexp()
        while peek() and peek().upper() == 'OR':
            pos[0] += 1
            known = [c for c in (v, andexp()) if c != 'unknown']
            v = min(known, key=lambda c: RANK[c]) if known else 'unknown'
        return v

    try:
        return orexp()
    except Exception:
        return 'unknown'


def pynorm(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- HTTP cache
class Http:
    def __init__(self, cache_file):
        self.cache_file = cache_file
        self.lock = threading.Lock()
        self.last_crates = 0.0
        try:
            self.cache = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            self.cache = {}

    def get_json(self, url):
        with self.lock:
            if url in self.cache:
                return self.cache[url]
        if 'crates.io' in url:  # crates.io crawler policy: at most one request per second
            with self.lock:
                wait = 1.0 - (time.time() - self.last_crates)
                if wait > 0:
                    time.sleep(wait)
                self.last_crates = time.time()
        data = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/json'})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = json.loads(r.read())
                break
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    data = {'__404__': True}
                    break
                time.sleep(1 + attempt)
            except (OSError, ValueError):
                time.sleep(1 + attempt)
        if data is not None:
            with self.lock:
                self.cache[url] = data
        return data

    def save(self):
        tmp = self.cache_file.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.cache))
        tmp.replace(self.cache_file)


# ---------------------------------------------------------------- shortest dependency chains
def chains(roots, children):
    """BFS from the first-party roots; returns node -> shortest path of nodes from a root."""
    path = {r: (r,) for r in roots}
    q = deque(roots)
    while q:
        n = q.popleft()
        for c in sorted(children.get(n, ())):
            if c not in path:
                path[c] = path[n] + (c,)
                q.append(c)
    return path


class Inventory:
    def __init__(self, repo, work, python_version):
        self.repo = repo
        self.work = work
        self.python_version = python_version
        self.rows = []          # third-party rows before license resolution
        self.first_party = []   # component, ecosystem, package, version, note
        self.vendored = defaultdict(set)   # (dir, package, version) -> components
        self.vendored_licenses = {}         # dir -> set of declared licenses
        self.chain = {}         # (component, ecosystem, package, version) -> tuple of names
        self.facts = defaultdict(list)   # method notes for the markdown
        self.files = [f for f in subprocess.run(['git', 'ls-files', '-z'], cwd=repo, check=True,
                                                capture_output=True).stdout.decode().split('\0') if f]

    # ---------------------------------------------------------- discovery
    def dirs_with(self, name_re):
        return sorted({os.path.dirname(f) or '.' for f in self.files if re.fullmatch(name_re, os.path.basename(f))})

    def discover(self):
        self.cargo = self.dirs_with(r'Cargo\.lock')
        self.npm = self.dirs_with(r'package-lock\.json')
        self.uv = self.dirs_with(r'uv\.lock')
        self.poetry = self.dirs_with(r'poetry\.lock')
        self.buf = self.dirs_with(r'buf\.lock')
        self.buf_unlocked = [d for d in self.dirs_with(r'buf\.yaml') if d not in self.buf]
        locked_py = set(self.uv) | set(self.poetry)
        self.req_files = defaultdict(list)
        for f in self.files:
            d = os.path.dirname(f) or '.'
            if re.fullmatch(r'requirements[\w.-]*\.txt', os.path.basename(f)) and d not in locked_py:
                self.req_files[d].append(f)
        self.pyproject_ranges = []
        for d in self.dirs_with(r'pyproject\.toml'):
            if d in locked_py or d in self.req_files:
                continue
            pp = tomllib.loads((self.repo / d / 'pyproject.toml').read_text())
            if pp.get('project', {}).get('dependencies') or pp.get('dependency-groups'):
                self.pyproject_ranges.append(d)

    # ---------------------------------------------------------- cargo
    def cargo_scratch(self):
        """Copy the cargo manifests and lockfiles; Rust sources become empty files (enough for target discovery)."""
        roots = {os.path.dirname(f) for f in self.files if os.path.basename(f) == 'Cargo.toml'}

        def under_root(f):
            d = os.path.dirname(f)
            while True:
                if d in roots:
                    return True
                if not d:
                    return False
                d = os.path.dirname(d)

        scratch = Path(tempfile.mkdtemp(prefix='cargo-src-', dir=self.work))
        for f in self.files:
            if not under_root(f) or not f.endswith(('.rs', '.toml', '.lock')):
                continue
            src, dst = self.repo / f, scratch / f
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                os.symlink(os.readlink(src), dst)
            elif f.endswith('.rs'):
                dst.touch()
            elif src.is_file():
                shutil.copyfile(src, dst)
        return scratch

    def cargo_metadata(self, scratch, comp):
        base = ['cargo', 'metadata', '--format-version', '1']
        env = dict(os.environ, CARGO_TERM_COLOR='never')
        for args in (base + ['--offline'], base):
            p = subprocess.run(args, cwd=scratch / comp, env=env, capture_output=True, text=True)
            if p.returncode == 0:
                self.facts['cargo_mode'].append('offline' if '--offline' in args else 'online')
                return json.loads(p.stdout)
            last = p.stderr
        raise SystemExit(f'cargo metadata failed for {comp}:\n{last}')

    def parse_cargo(self, comp, meta):
        lock = tomllib.loads((self.repo / comp / 'Cargo.lock').read_text())
        pkgs = lock['package']
        byname = defaultdict(list)
        for p in pkgs:
            byname[p['name']].append(p['version'])

        def resolve(dep):
            parts = dep.split(' ')
            return (parts[0], parts[1]) if len(parts) >= 2 else (parts[0], byname[parts[0]][0])

        fp_keys = {(p['name'], p['version']) for p in pkgs if 'source' not in p}
        id2nv = {pk['id']: (pk['name'], pk['version']) for pk in meta['packages']}
        vendored = {}
        for pk in meta['packages']:
            m = re.search(r'^(.*?/externals/[^/]+)/', pk['manifest_path'])
            if pk['source'] is None and m:
                vdir = os.path.relpath(m.group(1), str(self.scratch))
                vendored[(pk['name'], pk['version'])] = vdir
                self.vendored_licenses.setdefault(vdir, set()).add(pk.get('license') or '')
        vendored_names = {n for n, _ in vendored}
        for (n, v), vdir in vendored.items():
            self.vendored[(vdir, n, v)].add(comp)
        for k in sorted(fp_keys):
            if k not in vendored:
                self.first_party.append(dict(component=comp, ecosystem='cargo', package=k[0], version=k[1],
                                             note='path/workspace member'))
        direct = set()
        for p in pkgs:
            if (p['name'], p['version']) in fp_keys and p['name'] not in vendored_names:
                direct |= {resolve(d) for d in p.get('dependencies', [])}
        nodes = {n['id']: n for n in meta['resolve']['nodes']}
        roots = meta['workspace_members']

        def reach(kinds):
            seen, q = set(roots), deque(roots)
            while q:
                i = q.popleft()
                for d in nodes[i]['deps']:
                    if {dk['kind'] for dk in d['dep_kinds']} & kinds and d['pkg'] not in seen:
                        seen.add(d['pkg'])
                        q.append(d['pkg'])
            return {id2nv[i] for i in seen}

        r_run, r_build, r_all = reach({None}), reach({None, 'build'}), reach({None, 'build', 'dev'})
        children = defaultdict(set)
        for i, n in nodes.items():
            children[id2nv[i]] |= {id2nv[d['pkg']] for d in n['deps']}
        path = chains([id2nv[r] for r in roots], children)
        for p in pkgs:
            k = (p['name'], p['version'])
            if k in fp_keys:
                continue
            src = p.get('source', '')
            scope = ('runtime' if k in r_run else 'build' if k in r_build else 'dev' if k in r_all else 'unknown')
            resolution = 'lockfile'
            if k[0] in vendored_names:
                resolution = ('lockfile (stale: lock says crates.io but Cargo.toml uses the vendored path; '
                              'cargo --locked fails)')
            if src != CRATES_IO_SOURCE:
                resolution += ' [not crates.io]'
            self.rows.append(dict(component=comp, ecosystem='cargo', package=k[0], version=k[1], scope=scope,
                                  direct='yes' if k in direct else 'no', resolution=resolution,
                                  not_crates_io=src != CRATES_IO_SOURCE))
            if k in path:
                self.chain[(comp, 'cargo') + k] = tuple(n for n, _ in path[k])
        srcs = Counter('crates.io' if p.get('source') == CRATES_IO_SOURCE else
                       'git' if p.get('source', '').startswith('git+') else 'other' for p in pkgs if 'source' in p)
        self.facts['cargo_sources'].append(srcs)

    # ---------------------------------------------------------- npm
    def parse_npm(self, comp):
        d = json.loads((self.repo / comp / 'package-lock.json').read_text())
        self.facts['npm_lockfile_versions'].append(d.get('lockfileVersion'))
        pk = d['packages']
        root = pk.get('', {})
        root_name = root.get('name', comp)
        self.first_party.append(dict(component=comp, ecosystem='npm', package=root_name,
                                     version=root.get('version', ''), note='root package'))
        rootdeps = set()
        for f in ('dependencies', 'devDependencies', 'optionalDependencies', 'peerDependencies'):
            rootdeps |= set(root.get(f, {}))

        def name_of(key, v):
            return v.get('name') or key.rsplit('node_modules/', 1)[1]

        def locate(frm, dep):
            base = frm
            while True:
                cand = (base + '/node_modules/' if base else 'node_modules/') + dep
                if cand in pk:
                    return pk[cand].get('resolved') if pk[cand].get('link') else cand
                if not base:
                    return None
                base = base.rsplit('/node_modules/', 1)[0] if '/node_modules/' in base else ''

        children = defaultdict(set)
        for key, v in pk.items():
            if v.get('link'):
                continue
            for f in ('dependencies', 'optionalDependencies', 'peerDependencies', 'devDependencies'):
                if f == 'devDependencies' and key:
                    continue
                for dep in v.get(f, {}):
                    c = locate(key, dep)
                    if c is not None:
                        children[key].add(c)
        path = chains([''], children)
        hosts = Counter()
        for key, v in pk.items():
            if not key:
                continue
            resolved = v.get('resolved', '')
            if v.get('link') or resolved.startswith('file:') or 'node_modules/' not in key:
                self.first_party.append(dict(component=comp, ecosystem='npm', package=name_of(key, v) if
                                             'node_modules/' in key else v.get('name', key),
                                             version=v.get('version', ''), note='workspace/link/file'))
                continue
            hosts['registry.npmjs.org' if resolved.startswith('https://registry.npmjs.org/') else 'other'] += 1
            name = name_of(key, v)
            top = key.count('node_modules/') == 1
            lic = v.get('license')
            if isinstance(lic, dict):
                lic = lic.get('type')
            self.rows.append(dict(component=comp, ecosystem='npm', package=name, version=v.get('version', ''),
                                  scope='dev' if (v.get('dev') or v.get('devOptional')) else 'runtime',
                                  direct='yes' if (top and name in rootdeps) else 'no',
                                  lockfile_license=normalize(lic) if lic else None, resolution='lockfile'))
            ck = (comp, 'npm', name, v.get('version', ''))
            if key in path and ck not in self.chain:
                self.chain[ck] = (root_name,) + tuple(name_of(p, pk[p]) for p in path[key][1:])
        self.facts['npm_hosts'].append(hosts)

    # ---------------------------------------------------------- uv
    def parse_uv(self, comp):
        lock = tomllib.loads((self.repo / comp / 'uv.lock').read_text())
        pkgs = lock['package']
        byname = defaultdict(list)
        for p in pkgs:
            byname[p['name']].append(p)
        rootp = [p for p in pkgs if any(k in p['source'] for k in ('editable', 'virtual', 'directory'))]
        fpn = {p['name'] for p in rootp}
        self.facts['pypi_sources'].append(Counter(
            'pypi.org' if p['source'].get('registry') == PYPI_INDEX else 'other'
            for p in pkgs if p['name'] not in fpn))
        for p in rootp:
            note = (f"path dep {p['source']['directory']} (first-party)" if 'directory' in p['source']
                    else 'project root (uv)')
            self.first_party.append(dict(component=comp, ecosystem='pypi', package=p['name'],
                                         version=p.get('version', ''), note=note))
            if 'directory' in p['source']:
                self.facts['uv_path_deps'].append((comp, p['name']))

        def key_of(dep):
            cands = byname[dep['name']]
            if 'version' in dep:
                cands = [c for c in cands if c['version'] == dep['version']] or cands
            return cands[0]

        def edges(p, extras=()):
            out = list(p.get('dependencies', []))
            for e in extras:
                out += p.get('optional-dependencies', {}).get(e, [])
            return out

        def bfs(start):
            seen = set()
            q = deque(start)
            while q:
                dep = q.popleft()
                p = key_of(dep)
                k = ((p['name'], p.get('version', '')), tuple(dep.get('extra', [])))
                if k in seen:
                    continue
                seen.add(k)
                q.extend(edges(p, k[1]))
            return {k for k, _ in seen}

        rt_start, dev_start = [], []
        for p in rootp:
            rt_start += p.get('dependencies', [])
            for v in p.get('optional-dependencies', {}).values():
                rt_start += v
            for v in p.get('dev-dependencies', {}).values():
                dev_start += v
        direct = {d['name'] for d in rt_start + dev_start}
        rt, al = bfs(rt_start), bfs(rt_start + dev_start)
        children = defaultdict(set)
        for p in pkgs:
            deps = list(p.get('dependencies', []))
            for v in p.get('optional-dependencies', {}).values():
                deps += v
            for v in p.get('dev-dependencies', {}).values():
                deps += v
            children[p['name']] |= {key_of(d)['name'] for d in deps}
        root_name = next((p['name'] for p in rootp if 'directory' not in p['source']), None)
        path = chains([root_name] if root_name else sorted(fpn), children)
        for p in pkgs:
            if p['name'] in fpn:
                continue
            k = (p['name'], p['version'])
            scope = 'runtime' if k in rt else ('dev' if k in al else 'unknown')
            self.rows.append(dict(component=comp, ecosystem='pypi', package=p['name'], version=p['version'],
                                  scope=scope, direct='yes' if p['name'] in direct else 'no', resolution='lockfile'))
            if p['name'] in path:
                self.chain[(comp, 'pypi') + k] = path[p['name']]

    # ---------------------------------------------------------- poetry
    def parse_poetry(self, comp):
        lock = tomllib.loads((self.repo / comp / 'poetry.lock').read_text())
        pp = tomllib.loads((self.repo / comp / 'pyproject.toml').read_text())
        tp = pp.get('tool', {}).get('poetry', {})
        proj = pp.get('project', {})
        name = proj.get('name') or tp.get('name', comp)
        self.first_party.append(dict(component=comp, ecosystem='pypi', package=name,
                                     version=proj.get('version') or tp.get('version', ''),
                                     note='project root (poetry)'))
        direct = {pynorm(n) for n in tp.get('dependencies', {}) if n != 'python'}
        for g in tp.get('group', {}).values():
            direct |= {pynorm(n) for n in g.get('dependencies', {})}
        direct |= {pynorm(re.split(r'[\[<>=~!; (]', d)[0]) for d in proj.get('dependencies', [])}
        self.facts['pypi_sources'].append(Counter(
            'pypi.org' if 'source' not in p else 'other' for p in lock['package']))
        children = defaultdict(set)
        children[name] = set(direct)
        for p in lock['package']:
            children[pynorm(p['name'])] |= {pynorm(n) for n in p.get('dependencies', {})}
        path = chains([name], children)
        for p in lock['package']:
            groups = p.get('groups', [p.get('category', 'main')])
            self.rows.append(dict(component=comp, ecosystem='pypi', package=p['name'], version=p['version'],
                                  scope='runtime' if 'main' in groups else 'dev',
                                  direct='yes' if pynorm(p['name']) in direct else 'no', resolution='lockfile'))
            if pynorm(p['name']) in path:
                self.chain[(comp, 'pypi', p['name'], p['version'])] = path[pynorm(p['name'])]

    # ---------------------------------------------------------- declared ranges (no lockfile)
    def compile_ranges(self, comp, label, lines, python_version):
        """Resolve requirement lines with `uv pip compile` against PyPI; returns {name: (version, parents)}."""
        d = Path(tempfile.mkdtemp(prefix='resolve-', dir=self.work))
        infile = d / 'requirements.in'
        infile.write_text('\n'.join(lines) + '\n')
        cmd = ['uv', 'pip', 'compile', str(infile), '--no-config', '--index-url', PYPI_INDEX,
               '--python-version', python_version, '--python-platform', 'x86_64-unknown-linux-gnu',
               '--annotation-style', 'line', '--no-header', '--quiet']
        p = subprocess.run(cmd, cwd=d, capture_output=True, text=True)
        if p.returncode != 0:
            raise SystemExit(f'uv pip compile failed for {comp} ({label}):\n{p.stderr}')
        out = {}
        for line in p.stdout.splitlines():
            m = re.match(r'^([A-Za-z0-9_.\-]+)(\[[^\]]*\])?==([^\s;#]+)[^#]*(?:#\s*via\s*(.*))?$', line)
            if m:
                parents = [x.strip() for x in (m.group(4) or '').split(',') if x.strip()]
                out[pynorm(m.group(1))] = (m.group(3), [pynorm(x) for x in parents if not x.startswith('-')])
        return out

    @staticmethod
    def requirement_names(lines):
        return {pynorm(re.split(r'[\[<>=~!; @]', ln)[0]) for ln in lines if ln and not ln.startswith('-')}

    @staticmethod
    def clean_lines(text):
        return [ln.split(' #')[0].split('#')[0].strip() if not ln.lstrip().startswith('#') else ''
                for ln in text.splitlines()]

    def add_ranges(self, comp, label, full, rt, direct, default_scope):
        children = defaultdict(set)
        for n, (_, parents) in full.items():
            for par in parents:
                children[par].add(n)
        children[label] = set(direct)
        path = chains([label], children)
        for n, (v, _) in sorted(full.items()):
            scope = default_scope if rt is None else ('runtime' if n in rt else 'dev')
            self.rows.append(dict(component=comp, ecosystem='pypi', package=n, version=v, scope=scope,
                                  direct='yes' if n in direct else 'no', resolution=RANGE_RESOLUTION))
            if n in path:
                self.chain[(comp, 'pypi', n, v)] = path[n]

    def parse_requirements(self, comp):
        lines = []
        for f in sorted(self.req_files[comp]):
            for ln in self.clean_lines((self.repo / f).read_text()):
                m = re.match(r'^(-[rc])\s*(\S+)$', ln)
                if m:  # make nested requirement/constraint files absolute
                    ln = f'{m.group(1)} {(self.repo / comp / m.group(2)).resolve()}'
                if ln:
                    lines.append(ln)
        scope = 'dev' if DEV_PATH_PARTS & set(comp.split('/')) else 'runtime'
        full = self.compile_ranges(comp, 'requirements', lines, self.python_version)
        label = ', '.join(os.path.basename(f) for f in sorted(self.req_files[comp]))
        self.add_ranges(comp, label, full, None, self.requirement_names(lines), scope)
        self.facts['req'].append((comp, self.python_version, scope))

    def parse_pyproject_ranges(self, comp):
        pp = tomllib.loads((self.repo / comp / 'pyproject.toml').read_text())
        proj = pp.get('project', {})
        m = re.search(r'>=\s*(\d+\.\d+)', proj.get('requires-python', ''))
        pyver = m.group(1) if m else self.python_version
        rt_lines = list(proj.get('dependencies', []))
        dev_lines = [x for x in pp.get('dependency-groups', {}).get('dev', []) if isinstance(x, str)]
        self.first_party.append(dict(component=comp, ecosystem='pypi', package=proj.get('name', comp),
                                     version=proj.get('version', ''), note='project root'))
        rt = self.compile_ranges(comp, 'runtime', rt_lines, pyver)
        full = self.compile_ranges(comp, 'runtime+dev', rt_lines + dev_lines, pyver)
        self.add_ranges(comp, 'pyproject.toml', full, rt, self.requirement_names(rt_lines + dev_lines), None)
        self.facts['pyproject'].append((comp, pyver))

    # ---------------------------------------------------------- buf
    @staticmethod
    def buf_yaml_deps(text):
        deps, in_deps = [], False
        for line in text.splitlines():
            if re.match(r'^deps:\s*$', line):
                in_deps = True
            elif in_deps and re.match(r'^\s+-\s*(\S+)', line):
                deps.append(re.match(r'^\s+-\s*(\S+)', line).group(1))
            elif in_deps and line.strip() and not line.startswith((' ', '\t')):
                in_deps = False
        return deps

    def parse_buf(self, comp):
        deps, cur = [], {}
        for line in (self.repo / comp / 'buf.lock').read_text().splitlines():
            m = re.match(r'^\s*-?\s*(name|commit|remote|owner|repository):\s*(\S+)', line)
            if m:
                if m.group(1) in ('name', 'remote') and cur:
                    deps.append(cur)
                    cur = {}
                cur[m.group(1)] = m.group(2)
        if cur:
            deps.append(cur)
        for d in deps:
            name = d.get('name') or f"{d.get('remote')}/{d.get('owner')}/{d.get('repository')}"
            lic = BUF_LICENSES.get(name, '')
            self.rows.append(dict(component=comp, ecosystem='buf', package=name, version='commit ' + d['commit'],
                                  scope='build', direct='yes', license=lic,
                                  license_source='manual' if lic else 'unknown', resolution='lockfile'))

    # ---------------------------------------------------------- run all parsers
    def collect(self):
        self.discover()
        if self.cargo:
            self.scratch = self.cargo_scratch()
            for c in self.cargo:
                log(f'cargo metadata: {c}')
                self.parse_cargo(c, self.cargo_metadata(self.scratch, c))
        for c in self.npm:
            self.parse_npm(c)
        for c in self.uv:
            self.parse_uv(c)
        for c in self.poetry:
            self.parse_poetry(c)
        for c in sorted(self.req_files):
            log(f'uv pip compile: {c}')
            self.parse_requirements(c)
        for c in self.pyproject_ranges:
            log(f'uv pip compile: {c}')
            self.parse_pyproject_ranges(c)
        for c in self.buf:
            self.parse_buf(c)


# ---------------------------------------------------------------- license lookup
def cargo_home():
    return Path(os.environ.get('CARGO_HOME') or Path.home() / '.cargo')


def cargo_cache_license(name, ver):
    for d in glob.glob(str(cargo_home() / 'registry' / 'src' / '*' / f'{name}-{ver}')):
        f = Path(d) / 'Cargo.toml'
        if f.exists():
            try:
                p = tomllib.loads(f.read_text()).get('package', {})
            except (OSError, ValueError):
                continue
            if isinstance(p.get('license'), str) and p['license']:
                return normalize(p['license'])
            if p.get('license-file'):
                return 'LicenseRef-file:' + str(p['license-file'])
    return None


def crates_license(http, name, ver):
    d = http.get_json(f'https://crates.io/api/v1/crates/{name}/{ver}')
    if d and 'version' in d and d['version'].get('license'):
        return normalize(d['version']['license'])
    return None


def pypi_license(http, name, ver):
    d = http.get_json(f'https://pypi.org/pypi/{name}/{ver}/json') if ver else None
    if not d or '__404__' in d:
        d = http.get_json(f'https://pypi.org/pypi/{name}/json')
    if not d or 'info' not in d:
        return None
    info = d['info']
    if info.get('license_expression'):
        return normalize(info['license_expression'])
    lic = (info.get('license') or '').strip()
    cls = [c.split(' :: ')[-1] for c in info.get('classifiers', []) if c.startswith('License ::')]
    cls = [CLASSIFIER.get(c, c) for c in cls if c != 'OSI Approved']
    if lic and len(lic) < 80 and '\n' not in lic and lic.upper() != 'UNKNOWN':
        n = normalize(lic)
        if n.lower() in ('bsd', 'bsd license'):
            return ' OR '.join(sorted(set(cls))) if cls and cls != ['BSD'] else 'BSD'
        return n
    if cls:
        return ' OR '.join(sorted(set(cls))) if len(set(cls)) > 1 else cls[0]
    if lic:  # full license text in the license field
        low = lic.lower()
        if 'apache license' in low and '2.0' in low:
            return 'Apache-2.0'
        if 'permission is hereby granted, free of charge' in low:
            return 'MIT'
        if 'redistribution and use in source and binary forms' in low:
            return 'BSD-3-Clause' if 'neither the name' in low else 'BSD-2-Clause'
        return 'LicenseRef-see-text'
    return None


def npm_license(http, name, ver):
    d = http.get_json(f'https://registry.npmjs.org/{name.replace("/", "%2F")}/{ver}')
    if d and '__404__' not in d:
        lic = d.get('license')
        if isinstance(lic, dict):
            lic = lic.get('type')
        if not lic and isinstance(d.get('licenses'), list):
            lic = ' OR '.join((x.get('type') if isinstance(x, dict) else str(x)) for x in d['licenses'])
        if lic:
            return normalize(lic)
    return None


def resolve_licenses(inv, http, overrides):
    uniq = defaultdict(list)
    for r in inv.rows:
        uniq[(r['ecosystem'], r['package'], r['version'])].append(r)

    def lookup(key):
        eco, name, ver = key
        rs = uniq[key]
        if eco == 'buf':
            return rs[0]['license'], rs[0]['license_source']
        if eco == 'cargo':
            lic = cargo_cache_license(name, ver)
            if lic and not lic.startswith('LicenseRef-file'):
                return lic, 'cache'
            if rs[0].get('not_crates_io'):
                return (lic or ''), ('cache' if lic else 'unknown')
            l2 = crates_license(http, name, ver)
            if l2:
                return l2, 'crates.io'
            return (lic or ''), ('cache' if lic else 'unknown')
        if eco == 'npm':
            ll = [r['lockfile_license'] for r in rs if r.get('lockfile_license')]
            if ll:
                return ll[0], 'lockfile'
            l2 = npm_license(http, name, ver)
            return (l2, 'npm') if l2 else ('', 'unknown')
        l2 = pypi_license(http, name, ver)
        return (l2, 'pypi') if l2 else ('', 'unknown')

    keys = list(uniq)
    res = {}
    other = [k for k in keys if k[0] != 'cargo']
    with ThreadPoolExecutor(8) as ex:
        res.update(zip(other, ex.map(lookup, other)))
    for k in (k for k in keys if k[0] == 'cargo'):  # sequential: crates.io rate limit
        res[k] = lookup(k)
    used_overrides = {}
    for k in keys:
        okv, ok = f'{k[0]}:{k[1]}@{k[2]}', f'{k[0]}:{k[1]}'
        o = overrides.get(okv) or overrides.get(ok)
        if o:
            res[k] = (o['license'], o.get('source', 'manual'))
            used_overrides[k] = o
    return res, used_overrides


def build_rows(inv, res):
    out, index = [], {}
    for r in inv.rows:
        k = (r['ecosystem'], r['package'], r['version'])
        ck = (r['component'],) + k
        lic, src = res[k]
        if ck in index:  # npm: same name@version nested twice -> merge scope/direct
            prev = index[ck]
            if r['scope'] == 'runtime':
                prev['scope'] = 'runtime'
            if r['direct'] == 'yes':
                prev['direct'] = 'yes'
            continue
        row = dict(component=r['component'], ecosystem=r['ecosystem'], package=r['package'], version=r['version'],
                   scope=r['scope'], direct=r['direct'], license=lic, license_source=src,
                   copyleft_flag=copyleft(lic), resolution=r['resolution'])
        index[ck] = row
        out.append(row)
    out.sort(key=lambda o: (o['component'], o['ecosystem'], o['package'].lower(), o['version']))
    return out


# ---------------------------------------------------------------- markdown
def ascii_only(s):
    return s.encode('ascii', 'replace').decode('ascii')


def wrap_list(items, width=110, indent='  '):
    """Join items with ', ' and wrap into lines of at most `width` characters."""
    lines, cur = [], ''
    for i, it in enumerate(items):
        piece = it + (',' if i < len(items) - 1 else '')
        if cur and len(cur) + 1 + len(piece) > width:
            lines.append(cur)
            cur = indent + piece
        else:
            cur = (cur + ' ' + piece) if cur else piece
    if cur:
        lines.append(cur)
    return lines


def note_for(eco, pkg):
    if f'{eco}:{pkg}' in NOTES:
        return NOTES[f'{eco}:{pkg}']
    for k, v in NOTES.items():
        if k.endswith('*') and f'{eco}:{pkg}'.startswith(k[:-1]):
            return v
    return ''


def write_markdown(inv, rows, used_overrides, spdx, spdx_exc, gen_date):
    U = {(r['ecosystem'], r['package'], r['version']): r for r in rows}

    def is_spdx(expr):
        if not expr:
            return False
        prev_with = False
        for t in re.findall(r'\(|\)|[^\s()]+', expr):
            if t in ('(', ')') or t.upper() in ('AND', 'OR'):
                continue
            if t.upper() == 'WITH':
                prev_with = True
                continue
            if prev_with:
                prev_with = False
                if t not in spdx_exc:
                    return False
                continue
            base = t[:-1] if t.endswith('+') else t
            if base not in spdx and not t.startswith('LicenseRef-'):
                return False
            if t == 'LicenseRef-Public-Domain':
                return False  # treat as non-SPDX for review purposes
        return True

    out = []
    w = out.append
    n_manual = sum(1 for k, o in used_overrides.items() if o.get('source', 'manual') == 'manual' and k[0] != 'buf')
    w('<!-- SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved. -->')
    w('<!-- SPDX-License-Identifier: Apache-2.0 -->')
    w('')
    w(f'> Point-in-time inventory generated on {gen_date} from the lockfiles then in the repository; regenerate it '
      f'with `{RUN_COMMAND}` when component snapshots change.')
    w('')
    w('# Third-party dependency inventory - usd-content-workspace')
    w('')
    w('Source: every tracked lockfile / pinned manifest in the repo (git ls-files).')
    w('Full data: [`third-party-dependencies.csv`](third-party-dependencies.csv) (one row per component x package x '
      'version); first-party')
    w('packages excluded from it are listed at the end of this page. Generator: '
      '[`generate_inventory.py`](generate_inventory.py), with manual license resolutions in')
    w('[`license_overrides.json`](license_overrides.json).')
    w('')
    w('## Inputs and method')
    w('')
    # cargo
    cs = sum(inv.facts['cargo_sources'], Counter())
    w(f'- Cargo.lock ({len(inv.cargo)}): ' + '\n'.join(wrap_list(inv.cargo)) + '.')
    if cs['other'] == 0 and cs['git'] == 0:
        w('  All registry crates come from crates.io and no git sources appear in any Cargo.lock.')
    else:
        w(f"  Registry crates from crates.io: {cs['crates.io']}; from another registry: {cs['other']}; "
          f"git sources: {cs['git']} (marked `[not crates.io]` in the resolution column).")
    mode = 'with `--offline`' if set(inv.facts['cargo_mode']) == {'offline'} else 'online where the cache was incomplete'
    w(f'  Scope (runtime/build/dev) from `cargo metadata` dep-kind reachability on a scratch copy ({mode});')
    w('  direct = dependency of a first-party crate in Cargo.lock. Runtime includes all target platforms in the lock')
    w('  (e.g. r-efi, windows-*), so some runtime crates are never compiled on Linux.')
    # npm
    nh = sum(inv.facts['npm_hosts'], Counter())
    lv = sorted({str(v) for v in inv.facts['npm_lockfile_versions']})
    w(f"- package-lock.json ({len(inv.npm)}, lockfileVersion {', '.join(lv)}): " + '\n'.join(wrap_list(inv.npm)) + '.')
    w('  Scope dev = `dev`/`devOptional` in lock. License from lock, else npm registry. '
      + ('Every package resolves from registry.npmjs.org.' if nh['other'] == 0 else
         f"{nh['other']} packages resolve from a source other than registry.npmjs.org."))
    w('  Packages installed from a local path (`file:`/link) are first-party.')
    # python
    ps = sum(inv.facts['pypi_sources'], Counter())
    path_deps = sorted({n for _, n in inv.facts['uv_path_deps']})
    w(f'- uv.lock ({len(inv.uv)}): ' + '\n'.join(wrap_list(inv.uv)) + '.')
    if path_deps:
        w(f"  Path dependencies locked as first-party ({', '.join(path_deps)}): their declared dependencies are part of")
        w('  the runtime set of the locking project; dev = the project dev group.')
    else:
        w('  Dev = the project dev group.')
    w(f'  poetry.lock ({len(inv.poetry)}): ' + ', '.join(inv.poetry) + ' (scope from poetry `groups`). '
      + ('Every package resolves from pypi.org.' if ps['other'] == 0 else
         f"{ps['other']} packages resolve from an index other than pypi.org."))
    # buf
    buf_rows = sorted({(r['component'], r['package']) for r in rows if r['ecosystem'] == 'buf'})
    w(f'- buf.lock ({len(inv.buf)}): ' + '; '.join(
        f"{c} -> {p} ({BUF_DESCRIPTIONS.get(p, 'Buf module')} from the public Buf Schema Registry; "
        f"{BUF_LICENSES.get(p, 'license unknown')}, recorded manually)" for c, p in buf_rows) + '.')
    if inv.buf_unlocked:
        w('  buf.yaml without a buf.lock (not rows in the CSV, the dependency is unpinned):')
        for d in inv.buf_unlocked:
            deps = inv.buf_yaml_deps((inv.repo / d / 'buf.yaml').read_text())
            w(f'  - {d}: ' + (', '.join(f"{x} ({BUF_LICENSES.get(x, 'license unknown')})" for x in deps)
                             if deps else 'no dependencies') + '.')
    # ranges
    w('- NO LOCKFILE - resolved from declared ranges with `uv pip compile` (PyPI, on the generation date, linux '
      'x86_64), NOT a lockfile;')
    w('  versions are what a fresh install would pick on that date and may differ from what is actually deployed:')
    if inv.facts['req']:
        w('  - requirements.txt: ' + '; '.join(f'{c} (py{v}, {s})' for c, v, s in inv.facts['req']) + '.')
    for c, v in inv.facts['pyproject']:
        w(f'  - pyproject.toml without lock: {c} (py{v}; runtime = [project].dependencies, dev = '
          '[dependency-groups].dev).')
        if any(n == inv_name(inv, c) for _, n in inv.facts['uv_path_deps']):
            w('    Its locked resolution as a path dependency appears in the projects that lock it.')
    w('- License sources: local cargo registry cache (Cargo.toml `license`), crates.io API, package-lock `license`, npm')
    w('  registry, PyPI JSON (license_expression > license > classifiers). Python/cargo entries with ambiguous metadata')
    w(f'  ({n_manual} package versions here) were resolved manually from the shipped LICENSE file '
      '(license_source=manual).')
    w('- copyleft_flag: none / weak / strong / unknown per SPDX identifier; `OR` takes the most permissive known')
    w('  option, `AND` the most restrictive; identifiers that are neither known permissive nor copyleft are `unknown`.')
    w('')

    # ---- totals
    w('## Totals')
    w('')
    eco_u = Counter(k[0] for k in U)
    eco_n = {e: len({k[1].lower() for k in U if k[0] == e}) for e in eco_u}
    w('| ecosystem | unique (package,version) | unique package names | CSV rows (per component) |')
    w('|---|---|---|---|')
    for e in sorted(eco_u):
        w(f'| {e} | {eco_u[e]} | {eco_n[e]} | {sum(1 for r in rows if r["ecosystem"] == e)} |')
    w(f'| **total** | **{len(U)}** | **{sum(eco_n.values())}** | **{len(rows)}** |')
    w('')
    lockonly = {(r['ecosystem'], r['package'], r['version']) for r in rows if r['resolution'].startswith('lockfile')}
    w(f'Deduplicated unique (ecosystem,package,version) across the repo: **{len(U)}** '
      f'({len(lockonly)} from lockfiles only; the rest appear only in range-resolved components).')
    w('')
    w('### Per component (unique packages in that component)')
    w('')
    w('| component | ecosystem | resolution | packages | runtime | build | dev | unknown | direct |')
    w('|---|---|---|---|---|---|---|---|---|')
    by = defaultdict(list)
    for r in rows:
        by[(r['component'], r['ecosystem'])].append(r)
    for (c, e), rs in sorted(by.items()):
        sc = Counter(r['scope'] for r in rs)
        res = 'lockfile' if rs[0]['resolution'].startswith('lockfile') else 'declared ranges'
        w(f'| {c} | {e} | {res} | {len(rs)} | {sc["runtime"]} | {sc["build"]} | {sc["dev"]} | {sc["unknown"]} | '
          f'{sum(1 for r in rs if r["direct"] == "yes")} |')
    w('')

    # ---- license distribution
    w('## License distribution (unique package versions)')
    w('')
    w('| license expression | count |')
    w('|---|---|')
    for lic, n in sorted(Counter(r['license'] or '(unknown)' for r in U.values()).items(), key=lambda x: (-x[1], x[0])):
        w(f'| {ascii_only(lic)} | {n} |')
    w('')
    cf = Counter(r['copyleft_flag'] for r in U.values())
    w('Copyleft flag (unique package versions): ' + ', '.join(f'{k}={cf[k]}' for k in ('none', 'weak', 'strong',
                                                                                         'unknown')))
    w('')

    # ---- copyleft table
    def how_used(pkg, eco, scope, comps, version):
        parts = []
        if scope == 'dev':
            parts.append('dev-only')
        elif scope == 'build':
            parts.append('build-only')
        n = note_for(eco, pkg)
        if n:
            parts.append(n)
        seen = []
        for c in sorted(comps):
            ch = inv.chain.get((c, eco, pkg, version))
            if ch and len(ch) > 1:
                s = ' > '.join(ch)
                if s not in seen:
                    seen.append(s)
        if seen:
            parts.append('via ' + '; '.join(seen[:3]) + ('; ...' if len(seen) > 3 else ''))
        return '; '.join(parts)

    w('## Copyleft packages (strong + weak)')
    w('')
    w('| package | version | license | flag | ecosystem | component | scope | direct | how used |')
    w('|---|---|---|---|---|---|---|---|---|')
    grp = defaultdict(set)
    for r in rows:
        if r['copyleft_flag'] in ('strong', 'weak'):
            grp[(r['copyleft_flag'], r['package'], r['version'], r['license'], r['ecosystem'], r['scope'],
                 r['direct'])].add(r['component'])
    for (f, p, v, lic, e, sc, d), cs_ in sorted(grp.items(), key=lambda x: (
            {'strong': 0, 'weak': 1}[x[0][0]], x[0][1], x[0][2], x[0][5])):
        w(f'| {p} | {v} | {lic} | {f} | {e} | {"; ".join(sorted(cs_))} | {sc} | {d} | '
          f'{ascii_only(how_used(p, e, sc, cs_, v))} |')
    if not grp:
        w('| (none) | | | | | | | | |')
    w('')
    w('### Dual/multi-licensed with a copyleft option (flag=none because a permissive option exists)')
    w('')
    w('| package | version | license | components | scope |')
    w('|---|---|---|---|---|')
    dual = defaultdict(lambda: [set(), set()])
    for r in rows:
        if r['copyleft_flag'] == 'none' and re.search(r'GPL|MPL|EPL|CDDL|SSPL|BUSL', r['license']):
            dd = dual[(r['package'], r['version'], r['license'])]
            dd[0].add(r['component'])
            dd[1].add(r['scope'])
    for (p, v, lic), (cs_, ss) in sorted(dual.items()):
        w(f'| {p} | {v} | {lic} | {len(cs_)}: {", ".join(sorted(cs_))} | {"/".join(sorted(ss))} |')
    w('')

    # ---- unknown / non-SPDX
    w('## Unknown or non-SPDX licenses')
    w('')
    bad = [r for r in U.values() if not is_spdx(r['license']) or r['copyleft_flag'] == 'unknown']
    if not bad:
        w('None.')
    else:
        w('| ecosystem | package | version | license | source | note |')
        w('|---|---|---|---|---|---|')
        for r in sorted(bad, key=lambda r: (r['ecosystem'], r['package'], r['version'])):
            w(f'| {r["ecosystem"]} | {r["package"]} | {r["version"]} | {r["license"] or "(none)"} | '
              f'{r["license_source"]} | {ascii_only(note_for(r["ecosystem"], r["package"]))} |')
    w('')
    notable = []
    for k, o in sorted(used_overrides.items()):
        if o.get('source') == 'cache':
            notable.append(f'{k[1]} {k[2]} declares only a license-file; read from the cargo cache as `{o["license"]}`')
    plus = sorted({(k[1], k[2], r['license']) for k, r in U.items()
                   if re.search(r'[A-Za-z0-9.]\+(\s|\)|$)', r['license'])})
    notable += [f'{p} {v} declares the deprecated `{lic}`' for p, v, lic in plus]
    if notable:
        w('Other non-trivial (valid SPDX, permissive) entries worth noting: ' + '; '.join(notable) + '.')
        w('')

    # ---- specific checks
    w('## Specific checks')
    w('')
    for eco, pkg, claim in WATCHED:
        hits = sorted({(r['version'], r['component'], r['scope'], r['direct'], r['license'])
                       for r in rows if r['ecosystem'] == eco and r['package'].lower() == pkg})
        if not hits:
            w(f'- **{pkg} ({claim})**: ABSENT. It appears in no lockfile or range resolution in this repository.')
            continue
        lics = sorted({h[4] for h in hits})
        verdict = 'CONFIRMED' if lics == [claim] else f'NOT CONFIRMED (found {", ".join(lics)})'
        w(f'- **{pkg} ({claim})**: present, license {verdict}. In {len({h[1] for h in hits})} component(s): '
          + '; '.join(f'{c} {v} {s} direct={d}' for v, c, s, d, _ in hits) + '.')
    flagged = defaultdict(lambda: [set(), set(), set(), set()])  # name -> eco, scopes, comps, licenses
    for r in rows:
        if r['copyleft_flag'] in ('weak', 'strong'):
            f = flagged[r['package']]
            f[0].add(r['ecosystem'])
            f[1].add(r['scope'])
            f[2].add(r['component'])
            f[3].add(f"{r['copyleft_flag']} {r['license']}")
    names = sorted(flagged)
    family = {n: next((m for m in names if m != n and n.startswith(m + '-')), None) for n in names}
    parts = []
    for n in names:
        if family[n]:
            continue
        kids = [m for m in names if family[m] == n]
        e, s, c, lics = flagged[n]
        label = n + (f' and its {len(kids)} per-platform packages' if kids else '')
        parts.append(f"{label} ({', '.join(sorted(e))}, {'/'.join(sorted(s))}, {', '.join(sorted(lics))}; "
                     f"{', '.join(sorted(c))})")
    present = set()
    for r in rows:
        for fam in COPYLEFT_FAMILIES:
            if re.search(r'(^|[\s(])' + re.escape(fam) + r'-', r['license']):
                present.add(fam)
    absent = [f for f in COPYLEFT_FAMILIES if f not in present]
    w('- **GPL/AGPL/LGPL/MPL/EPL/CDDL/SSPL/BUSL/Commons-Clause hits** (weak or strong): '
      + ('; '.join(parts) if parts else 'none') + '.')
    if absent:
        w(f"  No {', '.join(absent)} identifier appears in any license expression.")
    if dual:
        w('  Copyleft appears only as an alternative in dual licenses: '
          + '; '.join(f'{p} {v} ({lic})' for (p, v, lic) in sorted(dual)) + '.')
    w('')

    # ---- first party
    w('## First-party (excluded from the CSV)')
    w('')
    fpc = defaultdict(set)
    for r in inv.first_party:
        fpc[(r['component'], r['ecosystem'])].add(r['package'])
    w('| component | ecosystem | first-party packages (workspace / path members / project roots) |')
    w('|---|---|---|')
    for (c, e), ps_ in sorted(fpc.items()):
        w(f'| {c} | {e} | {", ".join(sorted(ps_))} |')
    w('')
    by_dir = defaultdict(dict)
    for (vdir, n, v), comps in inv.vendored.items():
        by_dir[vdir][f'{n} {v}'] = comps
    for vdir, crates in sorted(by_dir.items()):
        lics = ', '.join(sorted(x for x in inv.vendored_licenses.get(vdir, ()) if x)) or 'unknown'
        w(f'**First-party-vendored third-party: `{vdir}`** - {VENDORED_DESCRIPTIONS.get(vdir, "vendored source tree")}')
        w(f'(declared license: {lics}). Path/[patch.crates-io] crates in use: '
          + '; '.join(f'{k} ({", ".join(sorted(v))})' for k, v in sorted(crates.items())) + '.')
    stale = defaultdict(list)
    for r in rows:
        if 'stale' in r['resolution']:
            stale[r['component']].append(f"{r['package']} {r['version']}")
    if stale:
        w('Note: the committed Cargo.lock of ' + ' and '.join(
            f'{c.rsplit("/", 1)[-1]} ({", ".join(sorted(v))})' for c, v in sorted(stale.items())))
        w('still records those crates as crates.io packages although the Cargo.toml points to the vendored path (the lock')
        w(f'is stale; `cargo --locked` fails); those {sum(len(v) for v in stale.values())} rows are kept in the CSV '
          'and marked "stale" in the resolution column.')
    w('')
    w('CSV extra column `resolution`: `lockfile` or `declared-ranges (uv pip compile, not a lockfile)`.')
    return ascii_only('\n'.join(out)) + '\n'


def inv_name(inv, comp):
    try:
        return tomllib.loads((inv.repo / comp / 'pyproject.toml').read_text())['project']['name']
    except (OSError, KeyError, ValueError):
        return None


# ---------------------------------------------------------------- main
def main():
    xdg = os.environ.get('XDG_CACHE_HOME') or str(Path.home() / '.cache')
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--work-dir', type=Path, default=Path(xdg) / 'usd-content-workspace-license-inventory',
                    help='scratch and HTTP cache directory, outside the repository (default: %(default)s)')
    ap.add_argument('--date', default=datetime.date.today().isoformat(), help='generation date shown in the page')
    ap.add_argument('--python-version', default='3.12',
                    help='Python version for resolving requirements.txt files (default: %(default)s)')
    args = ap.parse_args()

    repo = Path(subprocess.run(['git', 'rev-parse', '--show-toplevel'], cwd=HERE, check=True,
                               capture_output=True, text=True).stdout.strip()).resolve()
    work = args.work_dir.expanduser().resolve()
    if work == repo or repo in work.parents:
        raise SystemExit(f'--work-dir must be outside the repository: {work}')
    work.mkdir(parents=True, exist_ok=True)
    started = time.time()
    http = Http(work / 'http_cache.json')
    overrides = json.loads((HERE / OVERRIDES_NAME).read_text())

    inv = Inventory(repo, work, args.python_version)
    try:
        inv.collect()
        log(f'looking up licenses for {len({(r["ecosystem"], r["package"], r["version"]) for r in inv.rows})} '
            'package versions')
        res, used = resolve_licenses(inv, http, overrides)
        spdx = {x['licenseId'] for x in http.get_json(SPDX_LICENSES_URL)['licenses']}
        spdx_exc = {x['licenseExceptionId'] for x in http.get_json(SPDX_EXCEPTIONS_URL)['exceptions']}
    finally:
        http.save()
        for d in work.glob('cargo-src-*'):
            shutil.rmtree(d, ignore_errors=True)
        for d in work.glob('resolve-*'):
            shutil.rmtree(d, ignore_errors=True)
    rows = build_rows(inv, res)
    with open(HERE / CSV_NAME, 'w', newline='') as f:
        wr = csv.DictWriter(f, fieldnames=CSV_COLUMNS)
        wr.writeheader()
        wr.writerows(rows)
    (HERE / MD_NAME).write_text(write_markdown(inv, rows, used, spdx, spdx_exc, args.date))
    log(f'wrote {len(rows)} rows to {CSV_NAME} and {MD_NAME} in {time.time() - started:.0f}s')


if __name__ == '__main__':
    main()
