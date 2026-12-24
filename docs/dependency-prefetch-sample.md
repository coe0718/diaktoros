# Dependency prefetch: the measured sample (#2861)

The sample behind [the design's measured coverage](dependency-prefetch-design.md#measured-coverage),
so each count can be checked. Measured on 2026-12-17 from public data only: each project's lockfile
as committed (read through the GitHub contents API) and the PyPI JSON API. Nothing was installed
or run. The Python wheels were rechecked on 2026-12-24 against a [glibc baseline](#the-glibc-baseline).

Each file is pinned below to the commit that last changed it and to its git blob. To read the exact
bytes that were measured, run `git cat-file -p <blob>` in a clone, or read
`repos/<repo>/git/blobs/<blob>` through the API.

## How the sample was chosen

- **npm.** 40 well-known public repositories were hand-picked from more than 25 organizations.
  They span libraries, frontend and visualization libraries, apps, CLIs and GitHub Actions. The
  root `package-lock.json` was read, or `webapp/package-lock.json` for Mattermost. Every
  repository whose file existed with `lockfileVersion` 2 or 3 was kept.
  - Dropped: vscode, typeorm, firebase-tools, eslint and moment (no root lockfile), and lodash
    (lockfile version 1).
  - That leaves 34.
  - The pick favours projects that commit an npm lockfile, so pnpm and yarn projects are absent.
- **Python.** 46 candidates were hand-picked. For each, the first file found was taken from
  `uv.lock`, `poetry.lock`, `pdm.lock`, then the dev or test requirements file, then
  `requirements.txt`.
  - Dropped 11: no pinned file was found, the lock was empty, or the file had `>=` ranges, not
    pins.
  - That leaves 35: 25 `uv.lock`, 2 `poetry.lock`, 1 `pdm.lock` and 7 requirements files, one of
    them hash-pinned.

## How each project was classified

**npm.**
- **What is counted.** Every `packages` entry under `node_modules/` counts, except workspace
  links (`link: true`) and bundled entries (`inBundle: true`).
- **Install scripts.** An entry with `hasInstallScript` that is `optional` is platform-only and
  does not block. A required one blocks unless it is on the skippable list below.
- **Sources.** A `resolved` URL on registry.npmjs.org is fine. A public-npm mirror tarball URL
  (`/-/….tgz`) is fetchable by name and version. Git, GitHub tarball and private-registry URLs
  block.
- **Integrity.** Whether each entry has an `integrity` is recorded.
- **Columns.**
  - *strict*: no required install script, every entry on the registry with its `integrity`.
  - *scripts skipped*: the same, but skippable scripts allowed.
  - *lockfile's own integrity*: also allows mirror URLs, but every entry must carry `integrity`.
  - *registry integrity filled in*: also allows entries with no `resolved` and no `integrity`,
    taken from the registry's published metadata for that name and version.

**Python.**
- **What is counted.**
  - From a lock: every registry package. The project itself (editable, virtual or directory
    entries) is skipped. So is an entry whose every dependency edge has a marker that can't
    hold on Linux CPython 3.11 or later (1 to 6 per project).
  - Some such entries are counted all the same, because the count did not read their markers: any in
    a `poetry.lock` or `pdm.lock`, and in a `uv.lock` the ones that name `emscripten`,
    `<= '3.11'` or `!= 'CPython'`.
  - From a requirements file: every `name==version` line. `-r` and `-c` includes are not
    followed.
  - Git, URL and other-index sources block.
- **Wheels.** For each pinned version, its files were read from PyPI. A wheel is usable on Linux
  x86_64 CPython 3.v when two things hold:
  - its platform is `any`, or a `manylinux` tag for `x86_64` that needs glibc 2.28 or older:
    `manylinux_2_Y` with Y ≤ 28, `manylinux2014` (2.17), `manylinux2010` (2.12) or `manylinux1`
    (2.5). When a wheel lists several platforms, one that fits is enough;
  - its tags are `py3`, `py2.py3` or `py3N` (N ≤ v) with `none`; `cp3v-cp3v` (not free-threaded);
    or `cp3N-abi3` with N ≤ v.
- **Blocking.**
  - A package with no usable wheel for any of 3.11 to 3.13, but with an sdist, blocks.
  - A package whose only files are non-Linux wheels (such as `pywin32`) blocks too. It is left
    out only when a marker on every edge that pulls it in excludes Linux CPython 3.11 or later;
    such entries are skipped before any count, as above.
  - A package blocks as well when every Linux x86_64 wheel it has needs a newer glibc than the
    baseline and it has no usable `any` wheel.
  - The one package with only non-Linux wheels is `pywin32` in posthog/posthog, pulled in
    by `wmi` with no marker. That project is not covered for other reasons too, so its
    result is the same either way.
- **Hashes.** "Has hashes" is checked per wheel, not per package. For a lock, a counted package
  is served only when the lock lists a usable wheel's file, by name, together with its hash.
  pip installs only files whose hash is listed (`--require-hashes`), so an sdist's hash alone
  would not do. For the hash-pinned requirements file, each pin's listed hashes were compared
  with PyPI's published sha256 of its usable wheels.
  - Every lock counted as covered passes this check for every counted package.
  - So does warehouse's requirements file.
  - The one exception is mitmproxy/mitmproxy on 3.11: seven packages list no usable 3.11 wheel.
    It is already counted as not covered on 3.11.
  - Six of the seven requirements files carry no hashes at all.
- **Columns.**
  - *covered, own hashes*: every dependency has a usable wheel whose hash the file lists, and no
    source blocks.
  - *covered, PyPI hashes filled in*: drops the hash condition, the hash of the wheel to install
    being taken from PyPI's published digest.
  - The per-interpreter columns need every dependency usable on that one interpreter. With the
    files' own hashes the per-interpreter totals are 14 (3.11), 15 (3.12) and 15 (3.13).

### The glibc baseline

A `manylinux` tag names the oldest glibc its wheel runs on, and pip refuses a wheel that needs a
newer one than the system has. The first measurement did not check this (#3183).

**Why 2.28.** It is the default of `Target` in [`deps/markers.py`](../diaktoros/deps/markers.py), the
system the wheel chooser is written against. A real run doesn't rely on it: it asks the seat's
sandbox which glibc it has. On a newer glibc the counts can only go up.

**What changed.** All 35 pinned files were read again. The original rule gave every published count
and result again. The baseline then takes the last usable wheel from three packages:

| package | project | its x86_64 wheels need | effect |
|---|---|---|---|
| `semgrep==1.187.0` | wagtail/wagtail | glibc 2.34 | no longer covered, on any of 3.11 to 3.13 |
| `smolmachines==1.22.2` | pydantic/pydantic-ai | glibc 2.34 | none, already not covered |
| `stpyv8==13.1.201.22` | posthog/posthog | glibc 2.31 | none, already not covered |

- So the totals go from 16/35 to 15/35 with the files' own hashes, and from 18/35 to 17/35 with
  PyPI's filled in.
- The first pair rests only on wheels the pinned files list. The second goes by what PyPI listed on
  2026-12-24, so it holds only if PyPI had not removed a usable wheel that no lock lists.
- On glibc 2.34 or newer, no package loses its last wheel and the earlier totals hold.
- langchain-ai/langchain stays covered. The Linux wheels of `debugpy==1.8.17` need glibc 2.34, but
  its lock also lists the `py2.py3-none-any` one.

**To check it.** [dependency-prefetch-wheels.tsv](dependency-prefetch-wheels.tsv) has a row for each
of the 2,972 package versions behind the 5,463 pins:
- the tag of every wheel it has for Linux x86_64 or any platform, whatever glibc that needs, or `-`
  for none;
- how many other files it has: source distributions, and wheels for other systems;
- the projects that pin it.

`tests/test_prefetch_sample.py` works out the table above and every per-project result below from
that file and the [own-hash audit](#python-own-hash-audit), with no network.
`tools/prefetch_sample.py` makes the file from the 35 pinned files, each checked against its git
blob, and PyPI. With `--check` it compares instead. The pinned files are not in this repository, so
that step needs the network.

**Later uploads play no part.** None of the files PyPI now lists for these versions was uploaded
after 2026-12-17. One version, `boxlite==0.10.7` in pydantic/pydantic-ai, is no longer on PyPI, so
it was judged by the wheels its lock lists.

**Removals were checked only as far as the locks go.** The locks list 20,571 wheels from PyPI, for
2,475 of the versions, and only `boxlite`'s 15 are gone. The other 497 versions are pinned only by a
requirements file or by sentry's mirror, so there is no earlier list to compare. The three packages
in the table above are all in locks that were compared. What this can't show is a wheel that PyPI
had, no lock lists, and PyPI has since removed. Such a wheel could make a package look blocked when
it wasn't.

## Python, own-hash audit

Every Python project counted as covered, and wagtail/wagtail, which was until the glibc baseline,
checked per wheel. Inputs:
- the pinned files in the table below (path, commit and git blob);
- PyPI's published sha256 of every file of each counted package version (JSON API, fetched
  2026-12-18, and again on 2026-12-24 for the baseline).

Population: the same packages the measurement counts, one per name and version. A lock that lists
a package once per extras variant is counted once: pdm.lock has 99 `[[package]]` entries but 94
packages, because `coverage`, `hishel`, `httpx2`, `mkdocstrings` and `pbs-installer` each appear
a second time with an extra. Each project's "checked" below equals its measured total.

Rules:
- A file passes a package on an interpreter when it lists, by filename, a wheel that the wheel
  rule above accepts for that interpreter, and the sha256 it gives for that wheel equals PyPI's
  digest of the same filename. For a lock that is the entry's `hash`; for a requirements file,
  any of the pin's `--hash=sha256:` values.
- Packages left out of the counts (marker-excluded, editable, local) are left out here too.

The package-level result is [dependency-prefetch-audit.tsv](dependency-prefetch-audit.tsv): one
row per project, package and wheel, giving the interpreters it serves and its sha256, and one row
per interpreter a package fails on, with `-` for the wheel. When several wheels pass for an
interpreter, it gives one of them. The counts below are its rows.

"Checked" is the number of packages checked. A cell gives the count of packages with no usable
wheel's hash listed.

| repo | kind | checked | 3.11 | 3.12 | 3.13 |
|---|---|---|---|---|---|
| Textualize/rich | uv.lock | 56 | all listed | all listed | all listed |
| anthropics/anthropic-sdk-python | uv.lock | 96 | all listed | all listed | all listed |
| astral-sh/uv | uv.lock | 99 | all listed | all listed | all listed |
| healthchecks/healthchecks | requirements | — | no hashes in the file | no hashes in the file | no hashes in the file |
| hynek/structlog | uv.lock | 109 | all listed | all listed | all listed |
| langchain-ai/langchain | libs-langchain-uv.lock | 277 | all listed | all listed | all listed |
| mitmproxy/mitmproxy | uv.lock | 110 | 7 missing | all listed | all listed |
| netbox-community/netbox | requirements | — | no hashes in the file | no hashes in the file | no hashes in the file |
| openai/openai-python | uv.lock | 83 | all listed | all listed | all listed |
| pallets/click | uv.lock | 73 | all listed | all listed | all listed |
| pallets/flask | uv.lock | 78 | all listed | all listed | all listed |
| pallets/jinja | uv.lock | 68 | all listed | all listed | all listed |
| pdm-project/pdm | pdm.lock | 94 | all listed | all listed | all listed |
| pypa/warehouse | requirements (hashed) | 47 | all listed | all listed | all listed |
| python-poetry/poetry | poetry.lock | 77 | all listed | all listed | all listed |
| python-poetry/poetry-core | poetry.lock | 48 | all listed | all listed | all listed |
| tiangolo/sqlmodel | uv.lock | 89 | all listed | all listed | all listed |
| wagtail/wagtail | uv.lock | 171 | 1 missing | 1 missing | 1 missing |

mitmproxy/mitmproxy lists no usable 3.11 wheel for seven packages:
`backports-zstd==1.7.0`, `brotli==1.2.1`, `cffi==2.1.1`, `librt==0.11.0`, `markupsafe==3.0.3`,
`mitmproxy-rs==0.12.16` and `pyyaml==6.0.3`. It is already counted as not covered on 3.11.

wagtail/wagtail lists no usable wheel for `semgrep==1.187.0`, whose x86_64 wheel needs glibc 2.34.

The one platform-only package is `pywin32` in posthog/posthog. Its lock pulls it in from five
packages:
- `dagster`, `dlt`, `docker` and `mcp`, each with `sys_platform == 'win32'`;
- `wmi`, with no marker.

The `wmi` edge is what makes it block. posthog is not covered for other reasons.

## npm, per project

| repo | file @ commit | git blob | entries | required install scripts (*skippable*) | sources not on the registry | entries without `integrity` | strict | scripts skipped | lockfile's own integrity | registry integrity filled in |
|---|---|---|---|---|---|---|---|---|---|---|
| actions/checkout | `package-lock.json` @ `3d3c42e5aac5` | `faf0e22120b3` | 586 | - | - | 0 | yes | yes | yes | yes |
| actions/setup-node | `package-lock.json` @ `c51defed3c66` | `5f79ce407165` | 506 | *unrs-resolver* | 1 mirror URL | 0 | no | no | yes | yes |
| actions/toolkit | `package-lock.json` @ `3dedbfceb489` | `a963be6e21c3` | 1173 | *@parcel/watcher*, *nx* | - | 0 | no | yes | yes | yes |
| apache/echarts | `package-lock.json` @ `6dab4568dbd5` | `6c7efba1d573` | 988 | *esbuild* | 1 git/tarball/private; 2 mirror URL | 1 | no | no | no | no |
| axios/axios | `package-lock.json` @ `61ef5ceed175` | `3561abcac26b` | 699 | - | - | 0 | yes | yes | yes | yes |
| bitwarden/clients | `package-lock.json` @ `3ad2c59de244` | `c7a0fd122e27` | 3337 | @compodoc/compodoc, *@parcel/watcher*, *@swc/core*, *bufferutil*, *core-js*, electron-winstaller, *es5-ext*, *esbuild*, *nx*, ttf2woff2, *unrs-resolver*, *utf-8-validate* | - | 0 | no | no | no | no |
| chaijs/chai | `package-lock.json` @ `71a397f80e9c` | `89fddc6c0819` | 522 | *esbuild* | - | 0 | no | yes | yes | yes |
| cheeriojs/cheerio | `package-lock.json` @ `1cc073f4c70c` | `67a817f798a6` | 385 | *esbuild* | - | 0 | no | yes | yes | yes |
| github/docs | `package-lock.json` @ `da9990b4f2da` | `655d42994139` | 1165 | *esbuild*, *protobufjs*, *unrs-resolver* | 127 no `resolved` | 123 | no | no | no | yes |
| highlightjs/highlight.js | `package-lock.json` @ `8c9ed72808fb` | `c443cb904168` | 433 | - | - | 0 | yes | yes | yes | yes |
| ionic-team/ionic-framework | `package-lock.json` @ `576f59c7a7dc` | `6e1d3b8c19f6` | 644 | *@parcel/watcher*, *nx* | - | 0 | no | yes | yes | yes |
| jellyfin/jellyfin-web | `package-lock.json` @ `3ed1159674b4` | `2cdedd8dd0f9` | 1971 | *core-js*, *esbuild*, *unrs-resolver* | 1 git/tarball/private | 0 | no | no | no | no |
| Kong/insomnia | `package-lock.json` @ `4688b590e6e1` | `afa3900a21ea` | 2083 | @getinsomnia/node-libcurl, *@scarf/scarf*, electron-winstaller, *esbuild*, *protobufjs* | 3 git/tarball/private; 2 mirror URL; 5 no `resolved` | 6 | no | no | no | no |
| Leaflet/Leaflet | `package-lock.json` @ `487fe3ceb0d9` | `20cae9b265fc` | 316 | - | - | 0 | yes | yes | yes | yes |
| louislam/uptime-kuma | `package-lock.json` @ `2f591150859b` | `5cdae7ee9f00` | 1282 | *@fortawesome/fontawesome-common-types*, *@fortawesome/fontawesome-svg-core*, *@fortawesome/free-regular-svg-icons*, *@fortawesome/free-solid-svg-icons*, better-sqlite3, *core-js*, *esbuild*, oracledb, *protobufjs*, *ssh2*, vue-demi | - | 0 | no | no | no | no |
| markedjs/marked | `package-lock.json` @ `0b4480e45ad7` | `9f620fc481f3` | 530 | *esbuild* | 1 git/tarball/private | 0 | no | no | no | no |
| mattermost/mattermost | `webapp/package-lock.json` @ `5bff7c4213d8` | `6927207c5097` | 2093 | *@parcel/watcher*, *@swc/core*, *core-js*, *core-js-pure*, lmdb, react-bootstrap, *unrs-resolver* | 2 git/tarball/private | 0 | no | no | no | no |
| microsoft/playwright | `package-lock.json` @ `780888d4ffb6` | `d0d52791fb48` | 666 | *esbuild* | - | 0 | no | yes | yes | yes |
| microsoft/TypeScript | `package-lock.json` @ `f191c11d3475` | `835e377ae3a2` | 358 | @vscode/vsce-sign, dprint, *esbuild* | 111 mirror URL | 0 | no | no | no | no |
| mochajs/mocha | `package-lock.json` @ `38681ba53032` | `d666881d5835` | 742 | *core-js*, *esbuild* | - | 0 | no | yes | yes | yes |
| mozilla/pdf.js | `package-lock.json` @ `9c90cb0f8a10` | `5ba59915af98` | 946 | *core-js*, puppeteer | - | 0 | no | no | no | no |
| mrdoob/three.js | `package-lock.json` @ `3eef2517c827` | `01264bacdb33` | 251 | puppeteer | - | 0 | no | no | no | no |
| nestjs/nest | `package-lock.json` @ `424f1a8a5841` | `7c3e77ac2e73` | 1648 | @apollo/protobufjs, *es5-ext*, *esbuild*, *nx*, *protobufjs* | - | 0 | no | no | no | no |
| netlify/cli | `package-lock.json` @ `179465836517` | `b2f9e565a234` | 1629 | *esbuild* | 711 no `resolved` | 605 | no | no | no | yes |
| nodejs/undici | `package-lock.json` @ `68fb086096ea` | `6509ce150af3` | 639 | @metcoder95/https-pem, *@parcel/watcher*, *unrs-resolver* | - | 0 | no | no | no | no |
| npm/cli | `package-lock.json` @ `7acc37758c66` | `6c36f7d0fb40` | 866 | @npmcli/template-oss | 584 no `resolved` | 497 | no | no | no | no |
| openlayers/openlayers | `package-lock.json` @ `2cfe329f7c42` | `581c15dee442` | 728 | puppeteer | - | 0 | no | no | no | no |
| plotly/plotly.js | `package-lock.json` @ `b5018a3fb574` | `5dd41baa9b62` | 715 | *es5-ext*, *esbuild* | - | 0 | no | yes | yes | yes |
| puppeteer/puppeteer | `package-lock.json` @ `9160eb9947b9` | `b154d2cc09a6` | 2583 | *esbuild* | 1815 no `resolved` | 1 | no | no | no | yes |
| remy/nodemon | `package-lock.json` @ `2c458de9b5d5` | `f92d0cdb7fe4` | 656 | *core-js* | - | 0 | no | yes | yes | yes |
| serverless/serverless | `package-lock.json` @ `7faae8178afc` | `27beb215e894` | 1022 | *@parcel/watcher*, *aws-sdk*, *es5-ext*, *esbuild*, *protobufjs*, *ssh2*, *unrs-resolver* | - | 0 | no | yes | yes | yes |
| socketio/socket.io | `package-lock.json` @ `19a6932ebcfa` | `c987cec070b3` | 1464 | @fails-components/webtransport-transport-http3-quiche, edgedriver, eiows, *esbuild*, geckodriver | 1 git/tarball/private | 1 | no | no | no | no |
| tj/commander.js | `package-lock.json` @ `84effd133d1b` | `839ad2503e64` | 215 | - | - | 0 | yes | yes | yes | yes |
| wekan/wekan | `package-lock.json` @ `78bde37509e2` | `de2e26cf42c6` | 1165 | *@swc/core*, puppeteer | - | 0 | no | no | no | no |

**Totals:** strict 5/34; scripts skipped 14/34; with the lockfile's own integrity 15/34; with the registry's integrity filled in 18/34.

**Skippable install scripts.** These do no work a test needs. A platform binary still arrives
through `optionalDependencies` when the script is skipped.

| package | why skipping its script is harmless |
|---|---|
| `core-js` | postinstall banner only |
| `core-js-pure` | postinstall banner only |
| `esbuild` | postinstall verifies/selects platform binary already installed via optionalDependencies @esbuild/* |
| `fsevents` | macOS-only optional |
| `nodemon` | postinstall banner only |
| `es5-ext` | postinstall message (protestware notice) only |
| `@parcel/watcher` | prebuilt via optional @parcel/watcher-* pkgs; install script is a fallback build |
| `protobufjs` | postinstall version-scheme check (old versions) |
| `husky` | git hook installer (dev convenience) |
| `yorkie` | git hook installer |
| `simple-git-hooks` | git hook installer |
| `spawn-sync` | no-op on modern node |
| `ejs` | postinstall banner (old versions) |
| `styled-components` | postinstall banner (old versions) |
| `@swc/core` | postinstall checks platform binary from optional @swc/core-* |
| `unrs-resolver` | postinstall checks platform binary from optional @unrs/resolver-binding-* |
| `@biomejs/biome` | postinstall checks platform binary from optional @biomejs/cli-* |
| `nx` | postinstall cache/daemon setup; platform binary from optional @nx/nx-* |
| `@sentry/cli` | downloads CLI binary; only needed to run sentry-cli |
| `bufferutil` | optional native speedup for ws (JS fallback) |
| `utf-8-validate` | optional native speedup for ws (JS fallback) |
| `dtrace-provider` | optional native, JS no-op fallback |
| `@fortawesome/fontawesome-common-types` | postinstall attribution banner |
| `@fortawesome/fontawesome-svg-core` | postinstall attribution banner |
| `@fortawesome/free-regular-svg-icons` | postinstall attribution banner |
| `@fortawesome/free-solid-svg-icons` | postinstall attribution banner |
| `aws-sdk` | postinstall node-version / maintenance-mode warning only |
| `@scarf/scarf` | install analytics ping only |
| `ssh2` | install tries to build optional native crypto binding; JS fallback |

## Python, per project

| repo | file @ commit | git blob | kind | hashes | pinned deps checked | no usable wheel (what PyPI has instead) | sources not on PyPI | every dep has a wheel | covered, own hashes | covered, PyPI hashes filled in | 3.11 / 3.12 / 3.13 (filled in) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| aio-libs/aiohttp | `requirements/dev.txt` @ `9d1c5ca7d5c4` | `b5e0784f496b` | requirements | no | 103/103 | forbiddenfruit==0.1.4 (sdist-only) | - | no | no | no | no / no / no |
| anthropics/anthropic-sdk-python | `uv.lock` @ `7258b8c478e7` | `7c018b4973ae` | uv.lock | yes | 96/96 | - | - | yes | yes | yes | yes / yes / yes |
| apache/superset | `requirements/development.txt` @ `9dae2aa4126c` | `8557a5b27b61` | requirements | no | 315/315 | flask-testing==0.8.1 (sdist-only), mysqlclient==2.3.2 (sdist+other-wheels), odfpy==1.4.1 (sdist-only), pydruid==0.6.9 (sdist-only), pyhive==0.7.0 (sdist-only), python-ldap==3.4.8 (sdist-only), wtforms-json==0.3.5 (sdist-only) | - | no | no | no | no / no / no |
| astral-sh/uv | `uv.lock` @ `d5cdcc6f2ac7` | `1e25f9b7dcd9` | uv.lock | yes | 99/99 | - | - | yes | yes | yes | yes / yes / yes |
| encode/httpx | `requirements.txt` @ `7cff5f79bc78` | `60e699e545ff` | requirements | no | 15/15 | mkautodoc==0.2.0 (sdist-only) | - | no | no | no | no / no / no |
| encode/starlette | `uv.lock` @ `c150aac30f59` | `88dba1a73ad2` | uv.lock | yes | 87/87 | forbiddenfruit==0.1.4 (sdist-only) | - | no | no | no | no / no / no |
| fastapi/fastapi | `uv.lock` @ `a28c7cc0e178` | `7e511539251c` | uv.lock | yes | 165/165 | jieba==0.42.1 (sdist-only) | - | no | no | no | no / no / no |
| getsentry/sentry | `uv.lock` @ `d728aee04599` | `3dff1d40571b` | uv.lock [mirror] | yes | 253/253 | avalara==20.9.0 (sdist-only), fido2==0.9.2 (sdist-only), maxminddb==2.3.0 (sdist-only), petname==2.6 (sdist-only), pycountry==17.5.14 (sdist-only), python-u2flib-server==5.0.0 (sdist-only), simplejson==3.17.6 (sdist+other-wheels), zstandard==0.18.0 (sdist+other-wheels) | - | no | no | no | no / no / no |
| healthchecks/healthchecks | `requirements.txt` @ `3bd8b22634da` | `3b5e06fb5086` | requirements | no | 15/15 | - | - | yes | no | yes | yes / yes / yes |
| home-assistant/core | `requirements_test.txt` @ `969047f5a55f` | `bfde77f8ad5a` | requirements | no | 48/48 | mock-open==1.4.0 (sdist-only) | - | no | no | no | no / no / no |
| hynek/structlog | `uv.lock` @ `3403c4e52671` | `b615b6454b21` | uv.lock | yes | 109/109 | - | - | yes | yes | yes | yes / yes / yes |
| langchain-ai/langchain | `libs/langchain/uv.lock` @ `f8ed8217d28e` | `4bf286c8969f` | libs-langchain-uv.lock | yes | 277/277 | - | - | yes | yes | yes | yes / yes / yes |
| litestar-org/litestar | `uv.lock` @ `5eb207fd4303` | `cae991a54553` | uv.lock | yes | 221/221 | sphinx-paramlinks==0.6.0 (sdist-only) | advanced-alchemy (git); litestar-sphinx-theme (git) | no | no | no | no / no / no |
| mitmproxy/mitmproxy | `uv.lock` @ `69ae4b209a88` | `db89d9d94900` | uv.lock | yes | 110/110 | - | - | yes | yes | yes | no / yes / yes |
| netbox-community/netbox | `requirements.txt` @ `7bc9aa6a9edf` | `d56e8a6f4d2e` | requirements | no | 45/45 | - | - | yes | no | yes | yes / yes / yes |
| openai/openai-python | `uv.lock` @ `6b3e45477f9f` | `e26cd3dec73d` | uv.lock | yes | 83/83 | - | - | yes | yes | yes | yes / yes / yes |
| pallets/click | `uv.lock` @ `73686c28ffb3` | `54eda98dd506` | uv.lock | yes | 73/73 | - | - | yes | yes | yes | yes / yes / yes |
| pallets/flask | `uv.lock` @ `7689f98403e2` | `8ac3a448fddd` | uv.lock | yes | 78/78 | - | - | yes | yes | yes | yes / yes / yes |
| pallets/jinja | `uv.lock` @ `b7ce542db1cd` | `df2fe0ac67ce` | uv.lock | yes | 68/68 | - | - | yes | yes | yes | yes / yes / yes |
| paperless-ngx/paperless-ngx | `uv.lock` @ `2cdc28a0fcad` | `55364c1a26bc` | uv.lock | yes | 261/261 | langdetect==1.0.9 (sdist+other-wheels), mysqlclient==2.3.2 (sdist+other-wheels), psycopg-c==3.3.8 (sdist-only) | microsoft-python-type-stubs (git); psycopg-c (git); psycopg-c (git); psycopg-c (git); psycopg-c (git); sqlite-vec (git); sqlite-vec (git); sqlite-vec (git); torch (url); torch (url) | no | no | no | no / no / no |
| pdm-project/pdm | `pdm.lock` @ `a8138c1bcdb6` | `45a792c3d02a` | pdm.lock | yes | 94/94 | - | - | yes | yes | yes | yes / yes / yes |
| posthog/posthog | `uv.lock` @ `585de12ad510` | `1d3900dee204` | uv.lock | yes | 615/615 | bingads==13.0.30.1 (sdist-only), flameprof==0.4 (sdist-only), lzstring==1.0.4 (sdist-only), pywatchman==4.0.0 (sdist+other-wheels), pywin32==312 (other-wheels), stpyv8==13.1.201.22 (sdist+newer-glibc) | infi-clickhouse-orm (git); pytest-split (git); torch (url); torch (url) | no | no | no | no / no / no |
| PrefectHQ/prefect | `uv.lock` @ `28b30f5bf969` | `cc06ed0d6863` | uv.lock | yes | 353/353 | dbt-core-experimental-parser==2.0.8 (sdist-only), testslide==2.7.1 (sdist-only) | python-cli-bench (git) | no | no | no | no / no / no |
| pydantic/pydantic | `uv.lock` @ `f572cc8ddc2c` | `b241b9941d84` | uv.lock | yes | 163/163 | mkdocs-exclude==1.0.2 (sdist-only) | pydantic-docs (git) | no | no | no | no / no / no |
| pydantic/pydantic-ai | `uv.lock` @ `13eb4381468b` | `588ac549b44d` | uv.lock | yes | 449/449 | forbiddenfruit==0.1.4 (sdist-only), smolmachines==1.22.2 (newer-glibc) | strict-no-cover (git) | no | no | no | no / no / no |
| pypa/warehouse | `requirements/tests.txt` @ `16edd157cd93` | `e2ec1f30ed29` | requirements (hashed) | yes | 47/47 | - | - | yes | yes | yes | yes / yes / yes |
| python-poetry/poetry | `poetry.lock` @ `64b38a9fd3a8` | `1fe0d59024e0` | poetry.lock | yes | 77/77 | - | - | yes | yes | yes | yes / yes / yes |
| python-poetry/poetry-core | `poetry.lock` @ `625c5cbe20bb` | `d199a5c1a4e4` | poetry.lock | yes | 48/48 | - | - | yes | yes | yes | yes / yes / yes |
| python-telegram-bot/python-telegram-bot | `uv.lock` @ `59056fe12ebd` | `07115d6f8d75` | uv.lock | yes | 92/92 | sphinx-paramlinks==0.6.0 (sdist-only) | sphinx-build-compatibility (git) | no | no | no | no / no / no |
| readthedocs/readthedocs.org | `requirements/testing.txt` @ `1ed047b762c0` | `d69739c44088` | requirements | no | 147/147 | django-impersonate==1.9.5 (sdist-only), drf-flex-fields==1.0.2 (sdist-only), slumber==0.7.1 (sdist+other-wheels) | - | no | no | no | no / no / no |
| saleor/saleor | `uv.lock` @ `7131a970fdf1` | `8498243b24d5` | uv.lock | yes | 229/229 | promise==2.3 (sdist-only), pybars3==0.9.7 (sdist-only), pymeta3==0.5.1 (sdist-only), pytest-django-queries==1.2.0 (sdist-only), pywatchman==3.0.0 (sdist+other-wheels), rx==1.6.3 (sdist-only) | - | no | no | no | no / no / no |
| Textualize/rich | `uv.lock` @ `bde311ee8c68` | `b621aec34fc1` | uv.lock | yes | 56/56 | - | - | yes | yes | yes | yes / yes / yes |
| tiangolo/sqlmodel | `uv.lock` @ `80d2f2201367` | `e942fb6a368a` | uv.lock | yes | 89/89 | - | - | yes | yes | yes | yes / yes / yes |
| wagtail/wagtail | `uv.lock` @ `e49a3ed0c8c2` | `59cbb27d57a4` | uv.lock | yes | 171/171 | semgrep==1.187.0 (sdist+newer-glibc) | - | no | no | no | no / no / no |
| zulip/zulip | `uv.lock` @ `874761d8ee8a` | `276bd99ba531` | uv.lock | yes | 312/312 | django-bmemcached==0.3.0 (sdist-only), psycopg2==2.9.13 (sdist+other-wheels), pyicu==2.16.2 (sdist-only), pyinotify==0.9.6 (sdist-only), pyoembed==0.1.2 (sdist-only), python-ldap==3.4.8 (sdist-only), pyvips==3.2.0 (sdist-only), uwsgi==2.0.31 (sdist-only) | talon (git); zulint (git); zulip (git); zulip-bots (git) | no | no | no | no / no / no |

**Totals:** with the file's own hashes 15/35; with PyPI's hashes filled in 17/35 (on 3.11 16, 3.12 17, 3.13 17), if PyPI had not removed a usable wheel that [no lock lists](#the-glibc-baseline).
