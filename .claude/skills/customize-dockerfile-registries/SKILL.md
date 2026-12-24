---
name: customize-dockerfile-registries
description: Make Dockerfiles buildable against internal package mirrors and registries (APK, APT, pip, Go, Maven, base images) through build ARGs, with minimal changes and unchanged default builds. Use when asked to support internal/corporate/Artifactory mirrors, replace hardcoded apk or apt repositories, or parameterize registries in Dockerfiles.
---

# Customize external registries in Dockerfiles

Goal: an internal build can redirect package sources with `--build-arg`, while a plain `docker build .` stays
byte-for-byte equivalent in behavior. Keep the diff as small as possible.

## Principles

1. **Minimal change.** Touch only Dockerfiles that are in the requested scope. Do not bump dependencies, fix
   unrelated warnings, or reformat. If the user names images or folders as out of scope, leave them and their
   helper files (for example Gradle files) untouched.
2. **Parameterize only what the internal network cannot reach.** Docker Hub base images stay literal because the
   daemon registry mirror resolves them. Hosts that a corporate proxy already resolves (`github.com`, `ghcr.io`
   when the environment reaches it) stay literal. Add a registry ARG for a `FROM` image only when the user asks for
   it or the host is genuinely unreachable.
3. **Reuse before inventing.** First list the ARGs, ENVs and mirror settings each Dockerfile already has. Reuse
   existing names and defaults. Do not add a second ARG for something an existing ARG already controls, and keep
   names consistent across Dockerfiles in the repo (and across charts or workflows that already pass them).
4. **Every ARG has a default that preserves current behavior.** An empty default means "do nothing".
5. **Build-only values are ARGs only.** Docker exports build args to every `RUN` as environment variables, so
   `pip`, `go` and similar tools see them without further wiring. Do not re-define an ARG as `ENV`: it bakes the
   internal URL into the shipped image and pollutes the runtime environment. Add `ENV` only if the user states the
   value is needed at runtime.

## Scope gate: skip third-party repackaging images

Run this check on every Dockerfile before editing it. **Do not touch a Dockerfile (or its helper files) when both
are true:**

1. It only assembles an image from third-party sources: a third-party base image, OS packages, and downloaded
   upstream artifacts (release tarballs, jars, binaries, an upstream Git checkout).
2. Its directory has no application code to compile or package. Assets that sit next to the Dockerfile do not count
   as code: entrypoint and health shell scripts, config files, and build-config files (for example Gradle files)
   that only drive an upstream build.

If either condition fails, the image is in scope. In scope means the directory has its own Go, Java, Python or
similar source that the Dockerfile builds or installs (an operator, an exporter, a daemon, an extension).

How to check:

- List the directory beside the Dockerfile and read its `COPY`/`ADD` lines. No sources and no compile step
  (`go build`, `mvn`/`gradle` of local code, `pip install .`) means skip.
- Report each skipped Dockerfile with the reason, so the user can override. An explicit request to include it wins.

Examples from `qubership-kafka` (illustrations, not a fixed list):

| Path                                                     | Why it is skipped                                                                                                                                                                                                                                                                                |
| -------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `docker-kafka/3/Dockerfile`, `docker-kafka/4/Dockerfile` | Temurin base plus `apk add`, then downloads the Kafka distribution, async-profiler, kafkactl, the Cruise Control metrics reporter, the JMX exporter and Maven jars. The only local files are entrypoint and health scripts and configs; there are no `.go`, `.java`, `.py` or `.gradle` sources. |
| `docker-cruise-control/`                                 | Builds upstream Cruise Control from Gradle config files and an entrypoint script. There is no application source.                                                                                                                                                                                |

## ARG placement

- **Used in one stage (or a single-stage file):** declare it once, right after `FROM`, with its default. Do not
  also declare it before `FROM`.

  ```dockerfile
  FROM python:3.14.8-alpine3.24
  ARG APK_REPO=""
  ARG PIP_INDEX_URL=https://pypi.org/simple
  ```

- **Used in several stages:** declare a global default before the first `FROM`, then re-declare it bare
  (`ARG APK_REPO`) in each stage that uses it.

  ```dockerfile
  ARG APK_REPO=""
  FROM golang:1.27.2-alpine3.24 AS builder
  ARG APK_REPO
  FROM telegraf:1.40.2-alpine
  ARG APK_REPO
  ```

- **Used in `FROM`:** the global ARG must carry a default (`ARG REGISTRY=ghcr.io`). A valueless one expands to an
  empty string. Do not delete a global ARG that also feeds a `FROM`.
- A global ARG is invisible inside a stage until re-declared. A missed re-declaration silently yields an empty value.
- A stage-local ARG with a default cannot be reused by another stage. Each stage needs its own declaration.

## APK mirror

Rules:

- **One ARG, `APK_REPO`, holding only the mirror base** (for example `https://mirror.example.com/alpine`). Never
  two ARGs (`APK_MAIN_REPO` and `APK_COMMUNITY_REPO`), and no public `dl-cdn` defaults.
- **Delete hardcoded repository overrides.** Where a Dockerfile writes `/etc/apk/repositories` with fixed URLs
  (`echo`/`printf` of `dl-cdn.alpinelinux.org/...`), remove that code. The base image's own repositories then apply,
  or `APK_REPO` does.
- When `APK_REPO` is unset, do nothing: the base image's repositories stay in place.
- Add the block as its own `RUN` before the first `apk` call, in every stage that runs `apk`. Do not chain it into
  the `apk add` command.

```dockerfile
RUN set -eu; \
    if [ -n "$APK_REPO" ]; then \
      alpine_release="$(cat /etc/alpine-release)"; \
      apk_mirror="${APK_REPO%/}/v${alpine_release%.*}"; \
      printf '%s\n' "$apk_mirror/main" "$apk_mirror/community" > /etc/apk/repositories; \
    fi
```

The Alpine version comes from `/etc/alpine-release`, so a base image bump needs no change. The mirror must serve
`<base>/v<major.minor>/{main,community}`. The `%.*` trick is wrong for `edge`.

## APT mirror (Ubuntu and Debian bases)

Same principles as APK, with these differences:

- **One ARG, `APT_REPO`, holding only the mirror base** of the distro archive (for example
  `https://mirror.example.com/artifactory/ubuntu`). Default is `""`, which means do nothing and keep the base
  image's sources. Declare it once after `FROM` (or global plus bare re-declaration when several stages use it).
  No `ENV`. Reuse an existing `ARG DEBIAN_FRONTEND=noninteractive` rather than adding another.
- **Rewrite the host, keep the suites and components.** Use `sed` on the existing source files instead of replacing
  them, so the release codename and components stay as the base image defines them. Put it in its own `RUN` before
  the first `apt-get`.
- **Delete hardcoded overrides.** If a Dockerfile already rewrites the distro sources with fixed hosts, remove that
  code.
- **Leave third-party repos literal** (for example `apt.postgresql.org` and `repo.pigsty.io` lines, their GPG keys
  and `apt` pins). Add an ARG for one only when the user asks for it. If a third-party repo is ever mirrored, update
  its `Pin: origin <host>` entries too, because a pin on the old host stops matching.
- **Source file location depends on the release:** Ubuntu 22.04 and Debian 11 and older use
  `/etc/apt/sources.list`; Ubuntu 24.04 and later use `/etc/apt/sources.list.d/ubuntu.sources`; Debian 12 and later
  use `/etc/apt/sources.list.d/debian.sources`. Check `/etc/os-release` and the files in the actual base image.

Ubuntu (`archive.ubuntu.com` and `security.ubuntu.com`). The `-security` pockets are served from the same archive,
so one base URL covers both:

```dockerfile
ARG APT_REPO=""
RUN set -eu; \
    if [ -n "$APT_REPO" ]; then \
      sed -i -E "s#https?://[A-Za-z0-9.-]*(archive|security)\.ubuntu\.com/ubuntu/?#${APT_REPO%/}/#g" \
        /etc/apt/sources.list $(ls /etc/apt/sources.list.d/*.sources 2>/dev/null || true); \
    fi
```

Debian (`deb.debian.org/debian` and `deb.debian.org/debian-security`). Security lives on a sibling path, so map it
to `${APT_REPO%/}-security`. This assumes the mirror exposes `debian` and `debian-security` as siblings; confirm
that with the user, and add a second ARG only if the mirror is laid out differently:

```dockerfile
ARG APT_REPO=""
RUN set -eu; \
    if [ -n "$APT_REPO" ]; then \
      sed -i -E \
        -e "s#https?://(deb|security)\.debian\.org/debian-security/?#${APT_REPO%/}-security/#g" \
        -e "s#https?://deb\.debian\.org/debian/?#${APT_REPO%/}/#g" \
        /etc/apt/sources.list $(ls /etc/apt/sources.list.d/*.sources 2>/dev/null || true); \
    fi
```

Pitfalls:

- The plain `ubuntu` and `debian` images have no `ca-certificates`. An HTTPS mirror fails on the first
  `apt-get update`, so use an HTTP mirror or install the CA first.
- Keep `apt-get upgrade` and `dist-upgrade` layers unless asked. Removing them silently drops CVE patching.
- Test the `sed` on the exact base image (`docker run --rm <base> cat /etc/apt/sources.list`) before relying on it.
  A pattern that matches nothing fails silently and the build keeps using the public archive.
- In multi-stage files, each stage has its own package manager: Alpine stages use `APK_REPO`, Ubuntu/Debian stages
  use `APT_REPO`. Do not mix them in one stage.

## pip

- Only `PIP_INDEX_URL` (default `https://pypi.org/simple`). It is enough when the mirror is a single group/virtual
  index (for example Artifactory `.../api/pypi/<group>/simple`).
- **Do not add `PIP_EXTRA_INDEX_URL` or `PIP_TRUSTED_HOST`.** Add them only when the user names a real need
  (several indexes, plain-HTTP mirror). Remove them if you find them speculative.
- No `RUN` change and no `ENV`: pip reads the build arg from the environment.
- An existing `pip.conf` with a hardcoded `index-url` can stay. `PIP_INDEX_URL` from the environment takes
  precedence over `pip.conf`, so leave the file alone to keep the diff small unless the user asks otherwise.

## Other ecosystems (only if the Dockerfile already downloads from them)

| Tool              | ARG                  | Notes                                                                                                                     |
| ----------------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| Go                | `GOPROXY`, `GOSUMDB` | Defaults `https://proxy.golang.org,direct` and the Go default. `GOSUMDB=off` drops checksum verification, so document it. |
| Maven             | `MAVEN_REPO_URL`     | Feeds direct jar URLs and a generated `~/.m2/settings.xml` with `<mirrorOf>*</mirrorOf>`.                                 |
| Dev tooling image | `QUAY_REGISTRY`      | Only when the image is not on Docker Hub and the user asks.                                                               |

## Documentation inside the Dockerfile

Add a short header comment: what the ARGs override, that a plain `docker build .` is unchanged, and one internal
build example:

```dockerfile
# Package mirror overrides for internal builds. `docker build .` without arguments is unchanged.
#   docker build --build-arg APK_REPO=https://mirror.example.com/alpine \
#                --build-arg PIP_INDEX_URL=https://mirror.example.com/api/pypi/group/simple .
```

## Procedure

0. Apply the scope gate. Skip third-party repackaging images and report them.
1. Inventory: grep for `apk `, `/etc/apk/repositories`, `dl-cdn`, `apt-get`, `sources.list`, `ubuntu.sources`,
   `pip `, `go mod`/`go build`, `mvn`, `curl`/`wget` in the in-scope Dockerfiles. Note each stage's base image and
   its OS release (`/etc/alpine-release` or `/etc/os-release`).
2. List existing ARG/ENV names and defaults. Decide which ARGs to reuse, add, or remove.
3. Apply the smallest edit per file: remove hardcoded mirrors, add the ARG after `FROM` (or global plus bare
   re-declaration if multi-stage), add the APK or APT `RUN` block, add the header comment.
4. Preserve line endings. Many repos use CRLF in Dockerfiles, so check before scripting edits.
5. Check for behavior regressions where a Dockerfile used to force a repository. If you delete a forced repo, the
   stage now uses the base image's Alpine release. A different release can change package versions (for example
   Python 3.14 to 3.12). Never hardcode an interpreter path such as `/usr/lib/python3.14/...`. Use a glob or
   `rm -f /usr/lib/python3*/EXTERNALLY-MANAGED`.
6. Do not fold a dependency bump into the change. Check for an existing Renovate PR first.

## Verification

- `docker buildx build --check .` catches syntax errors and undefined variables. Pre-existing warnings (`as`
  casing, relative `WORKDIR`) are not part of this change.
- Build without args, then with args. A green build with the mirror args does not prove the plumbing, so use a
  deliberately broken value (for example a bogus `APK_REPO` or `APT_REPO`) and confirm it fails inside `apk`,
  `apt-get update`, `pip` or `go mod download`. For APT, also check the rewritten host with
  `cat /etc/apt/sources.list` (or the `.sources` file) in the built stage.
- Confirm the mirror itself: run `pip download` inside the base image against the real index and check every
  pinned package resolves. Use `--no-cache` for at least one full build, because build args are part of the cache
  key.
- Confirm nothing leaked into the image: `docker image inspect --format '{{json .Config.Env}}' <image>` must not
  list the registry URLs.
- Follow the repository's own rules (for example AGENTS.md may require building every touched Dockerfile and running
  specific integration suites). Report honestly which images were not built.

## Anti-patterns

- Editing Dockerfiles that only repackage third-party artifacts and have no code in their directory, or their helper
  files (see the scope gate).
- Two APK ARGs, or `dl-cdn` defaults.
- A second ARG for the Ubuntu security host, `ENV APT_*`, or replacing the whole `sources.list` when a `sed` of the
  host is enough.
- Parameterizing third-party apt repos (pgdg, pigsty) or editing `pip.conf` without being asked.
- Declaring the same ARG before `FROM` and again after `FROM` when only one stage uses it.
- `ENV X=${X}` for a registry or mirror ARG.
- `PIP_EXTRA_INDEX_URL` / `PIP_TRUSTED_HOST` without a real need.
- A new ARG for something an existing ARG already controls, or renaming existing ARGs.
- Parameterizing Docker Hub base images, `github.com`, or other hosts the environment already reaches.
- Editing out-of-scope images or removing `apk upgrade` layers (that silently drops CVE patching).
- Hardcoding an interpreter version path after changing which Alpine release a stage uses.
