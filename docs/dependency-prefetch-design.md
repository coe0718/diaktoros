# Dependency prefetch for Node and Python: threat model and decision

Design for #2861, ahead of #669's code. Rust ([`deps/rust.py`](../diaktoros/deps/rust.py)), npm
([`deps/npm_prefetch.py`](../diaktoros/deps/npm_prefetch.py), #3200) and Python
([`deps/python_prefetch.py`](../diaktoros/deps/python_prefetch.py), #3202) are built. How they work today is in
Security, for [npm](security.md#npm-packages) and for [Python](security.md#python-packages).

## The problem

A seat's sandbox has no network, so a project's dependencies have to be in the sandbox before
the turn starts. The host has the network; the sandbox doesn't. For Rust the host reads
`Cargo.lock` as data, writes a manifest of its own that pins exactly those crates, and runs
`cargo fetch`. That downloads and unpacks, and compiles or runs nothing.

Node and Python differ in one way that matters: their normal install commands run code chosen by
the pull request, on whatever machine runs the install.

- **npm.** Lifecycle scripts (`preinstall`, `install`, `postinstall`, `prepare`) of the project
  and of every dependency, and native addons built by `node-gyp` during install.
- **Python.** A source distribution (sdist) is installed by running its build backend
  (`setup.py`, or a PEP 517 backend the sdist names). A pinned version with no wheel for the
  platform is an sdist. So is any dependency given as a git URL or a local path.

The pull request controls the lockfile. It therefore chooses every package and version, and
through them every script and build backend. An install on the host is code execution on the host,
by the pull request's author, with the host's credentials in reach. That is a sandbox escape by
design, whatever the intent.

## Threat model

**What is at stake on the host.** The tokens the loop holds (the reader's, the hook admin's, App
private keys), the model logins in the seats' Hermes profiles, the run ledger, and the host's
other repositories and processes. The sandbox exists so a seat, or a pull request, reaches none
of these.

**The adversary.** The author of a pull request the loop reviews, who controls:
- the lockfile: names, versions, resolved URLs, integrity hashes, and entries the format allows
  but a fetcher may not expect;
- the manifests (`package.json`, `pyproject.toml`, `setup.cfg`, `.npmrc`, `pip.conf`), including
  registry URLs, scripts and build settings;
- packages they publish to the public registries, so a pinned package can itself be hostile.

They do not control the registries' own integrity: a tarball is what its hash says it is.

**Attacks, and what stops each in the fetch-only design.**

| Attack | Stopped by |
| --- | --- |
| A lifecycle script or build backend runs on the host | The host never installs. It only downloads, and nothing downloaded is executed, imported or unpacked by code that interprets it (the npm tarball and the wheel stay as files) |
| A script runs in the sandbox during the offline install | Allowed: that is the sandbox's job. `npm ci --ignore-scripts` still runs none, so the result matches what the host fetched |
| A lockfile names a git, file, http or private-registry source | Refused by name: only `https://registry.npmjs.org/` tarballs and `https://files.pythonhosted.org/` wheels, matched by strict patterns, never a URL taken as given |
| A registry URL in `.npmrc`, `pip.conf` or the lockfile points the fetch at the host's network (SSRF) | The fetcher builds every URL from a name and version itself, against a fixed host. A wheel's URL can't be built that way (it contains a hash of the file), so PyPI's own index is asked for the version's files, and only an answer on `files.pythonhosted.org` is used. It never follows a lockfile URL. It refuses redirects off the fixed hosts and any private or loopback address |
| A swapped tarball (a man in the middle, or a compromised mirror) | A hash checked before the file enters the cache: the lockfile's (npm `integrity`, sha512; `--hash`, `uv.lock`, `poetry.lock`), or, for an entry without one, the registry's published hash for that name and version. Never a hash from anywhere the pull request chose |
| The lockfile names 50,000 packages or 20 GB | Bounds per fetch (packages, bytes, time) and a capped cache, enforced while the fetch runs, as for Rust |
| A hostile file name in the cache (`../`) or a symlink | Cache names come from the fetcher (hash and name patterns), never from the archive. Nothing is unpacked on the host |
| A malicious package that installs cleanly | Not this design's concern. It runs only in the sandbox, which holds no credentials, as any test the pull request adds does |
| Credentials leak through the fetch | The fetch runs from a private empty directory, with an environment built from scratch: no token, no proxy or credential variables, a throwaway `HOME`. Registries are fetched anonymously |

**What the design does not claim.** A cache that is served read-only into the sandbox can't be
changed by the seat, but the seat sees every package in it. That is fine, since it's public code.
A package with an install script installed with `--ignore-scripts` may not work; the tests then
fail in the sandbox, and the seat is told which packages had scripts it did not run.

## Directions

1. **Fetch only, never install.** Download exactly the artifacts the lockfile pins, verified by
   hash, into a read-only cache. The install runs inside the seat's sandbox, from that cache, with
   no network. The host keeps the artifacts as plain files.
   - **npm.** The host stores each tarball where npm's cache looks for it by its hash, so no
     `npm cache add` is needed (#3200; the design first had the sandbox run it). The sandbox runs
     `npm ci --offline --ignore-scripts` against a copy of the lockfile in which every entry
     names its registry URL (`https://registry.npmjs.org/<name>/-/<file>.tgz`) and an
     `integrity`. The host writes that copy, and the original is put back after the install.
   - **Python.** The host turns the lock into a requirements list with a `--hash` for every
     file. The sandbox runs `pip install --no-index --find-links <cache> --require-hashes
     --only-binary :all: --no-deps -r <list>`: the list is already complete, and with `--no-deps`
     a package that could not be served does not stop the others (#3202).
   - A package that needs a script or a source build is reported as not available.
2. **Install in a second, network-allowed sandbox** with no credentials and no access to the
   host, and hand its output to the turn's sandbox read-only. It covers packages with scripts
   and sdists. But it is a new sandbox that has network access, which none has today: the egress
   rules, the DNS, the bounds and the proof that it reaches nothing private are all new work.
   And it still runs the pull request's chosen code with network access, which is a host-side
   abuse risk (outbound attacks, mining) even without credentials.
3. **Do nothing, and say so.** Keep Node and Python as "runtime present, dependencies not
   fetched", which is today's state, and tell the seat to judge by reading.

## Measured coverage

Measured on 2026-12-17 against public lockfiles and the PyPI JSON API, for direction 1. The sample
is published in [the measured sample](dependency-prefetch-sample.md). It gives each project's file
pinned to a commit and git blob, how each was classified, and every per-project result, so each
count below can be checked.

- **npm:** 34 well-known public repositories that commit a `package-lock.json` (v2 or v3). They
  span libraries, apps, CLIs and GitHub Actions from more than 25 organizations.
- **Python:** 35 repositories that pin their dependencies: 25 with `uv.lock`, 2 `poetry.lock`,
  1 `pdm.lock` and 7 `requirements*.txt` (one of them hash-pinned).

Dev dependencies were counted, since tests need them.

| | Covered | What it takes |
| --- | --- | --- |
| npm, strict | 5/34 (15%) | No package with an install script at all, every entry `resolved` to the registry with an `integrity` |
| npm, scripts skipped | 14/34 (41%) | The same, but the install scripts that are known to be optional (a native speed-up, a banner) are skipped by `--ignore-scripts`: esbuild (18 projects), unrs-resolver, core-js, @parcel/watcher, protobufjs, nx, es5-ext, @swc/core |
| npm, mirror URLs too | 15/34 (44%) | The same, plus public-npm mirror URLs fetched from the registry by name and version. Every entry still carries its own `integrity` |
| npm, registry integrity filled in | 18/34 (53%) | The same, plus entries with no `resolved` and no `integrity`, verified against the registry's published integrity for that version |
| Python, own hashes | 15/35 (43%) | Every pinned package has a wheel for Linux x86_64 (glibc 2.28) CPython 3.11–3.13 whose own hash the file lists (checked per wheel; every covered lock does, six of the seven requirements files carry no hashes); 14/35 on 3.11 alone |
| Python, PyPI hashes filled in | 17/35 (49%) | The same wheels, with each hash taken from PyPI's published digests (16/35 on 3.11 alone), if PyPI had not since removed a usable wheel that no lock lists |

**The offline install was checked for each case** with npm 12.0.2, pip 26.0.1 and uv 0.12.5,
using a local package and no network:
- **npm.** After `npm cache add <tarball>`, `npm ci --offline --ignore-scripts` installs an entry
  that has a registry `resolved` and an `integrity`. It refuses three other shapes:
  - a mirror URL (`EALLOWREMOTE`: a non-registry URL is a remote fetch);
  - an entry with no `resolved` (`ENOTCACHED`: npm wants the registry's metadata);
  - an entry with no `integrity` (`ENOTCACHED`).

  That is why the install runs against a copy of the lockfile in which every entry has the
  working shape. The bytes are the same, since the integrity is.
- **Python.** `pip install --no-index --find-links <cache> --require-hashes` installs from a
  requirements list with a `--hash` per package, and so does `uv pip install --offline`. It
  refuses a list without hashes ("Hashes are required in --require-hashes mode"). So a
  requirements file with no hashes is served only once the host fills them in.

**What blocks the rest.**
- **npm:**
  - 13 projects need an install script that does real work: puppeteer downloads Chrome (4 projects); electron-winstaller; native addons such as better-sqlite3; and driver downloaders.
  - 6 have git, GitHub-tarball or private-registry sources.
  - 5 lockfiles omit `resolved` on many entries, and usually `integrity` too (github/docs,
    netlify/cli, npm/cli, puppeteer, Kong/insomnia).
- **Python:**
  - Only 54 of 5,463 pinned packages (1.0%) have no usable wheel, but one is enough to block a project. The most common were forbiddenfruit, mysqlclient, python-ldap, sphinx-paramlinks, pywatchman and psycopg2.
  - 8 projects also have git or PyTorch-index sources, mostly for docs or lint tooling.

**Caveats.**
- The Python rows assume glibc 2.28, corrected on 2026-12-24 (#3183). On 2.34 or newer one more
  project is covered: 16/35 and 18/35. See
  [the glibc baseline](dependency-prefetch-sample.md#the-glibc-baseline).
- The samples are hand-picked and lean toward large organizations and modern tooling. pnpm and yarn lockfiles are out by construction.
- Counting dev dependencies cuts both ways:
  - Several blockers are docs or release tooling that tests never import (sphinx-paramlinks, electron-winstaller, dprint), so installing only the test group would cover more.
  - In the other direction, a package that installs without its script can still fail at runtime (a native addon, puppeteer's browser).

## Reading a Python project's pins

[`deps/python_lock.py`](../diaktoros/deps/python_lock.py) reads them, for one Python version and one
system, and [`deps/wheels.py`](../diaktoros/deps/wheels.py) picks each package's wheel (#3201).
[`deps/python_prefetch.py`](../diaktoros/deps/python_prefetch.py) fetches them and serves them to the seat (#3202).

- **Which file.** The first of `uv.lock`, `poetry.lock` and `pdm.lock` at the repository's root. With
  none of them, the first requirements file that pins anything, tests' and developers' files before
  `requirements.txt`. A file it includes with `-r` is not read, and is named as such.
- **Which packages.** Every group and extra, since tests need them. A package whose marker excludes
  the seat's Python or Linux is left out. Groups or extras that `uv.lock` says conflict are left
  out too, and named: they cannot be installed together.
- **Hashes.** The file's own sha256. When it has none, PyPI's published one.
- **Which wheel.** The one pip would pick for the seat's Python, processor and glibc.
- **Not served, each with its reason.** One such package doesn't stop the others:
  - git, URL, local-path and editable requirements;
  - anything from an index that isn't PyPI, and in a requirements file that names one, any pin
    without its own hash: PyPI may have another package of the same name;
  - a requirement not pinned with `==`;
  - a package with only a source distribution, or with no wheel for the seat.

## Decision

**Direction 1, fetch only, never install**, built in #669. It is the only direction that keeps the
rule this plugin holds everywhere else: nothing the pull request chooses runs outside the sandbox.

- **Direction 2 is not taken.** It would cover the install-script and sdist cases, about a third
  of the npm sample and half the blocked Python projects. But it adds a sandbox with network
  access, which the plugin has none of today, and it runs pull-request-chosen code with that
  access.
- **Direction 3 stays the answer for each project direction 1 can't serve.** The seat is told
  which packages weren't served and why, as for Rust today, so "could not install" is never a
  finding.

What the measurement changes in #669's plan:

1. **Fetch by name and version from the fixed registry, and write the install's copy of the
   lockfile.**
   - Verify each tarball against the lockfile's `integrity`. When the lockfile has none, verify it
     against the registry's published integrity for that version (and for Python, PyPI's
     published digest). A hash from the registry is as trustworthy as one from the lockfile: the
     threat is a source the pull request chose, and the registry is fixed.
   - The sandbox's install then runs against a copy of the lockfile, or a requirements list, in
     which every entry has its registry URL and its hash. Those are the shapes checked above.
   - This is the difference between 41% and 53% for npm, and between 43% and 49% for Python.
2. **Serve a project whose install scripts are skipped.** Report each package with a script that
   did not run as a fact for the seat, instead of refusing the project. `--ignore-scripts` is
   what makes the scripts harmless. Refusing them would cut npm coverage from 41% to 15%.
3. **Python: serve what has wheels, and name the rest.** Report coverage per package rather than
   per project. A later step can install only the test dependency group (`uv`'s and Poetry's
   groups) so docs tooling stops blocking.
4. **Python 3.12 and 3.13 first.** Wheels for 3.11 are slightly scarcer in this sample.

Expected coverage after #669, on this sample: about half of npm projects and half of Python
projects, fully. More get partial coverage, with the seat told exactly what is missing.
