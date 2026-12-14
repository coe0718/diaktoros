#!/usr/bin/env bash
# Install apt packages on a CI runner, retrying a bad mirror answer (#2678, #2856).
#
# The runner's image ships sources we never install from (packages.microsoft.com and the like). One
# of them refusing, hanging or answering alone used to fail the job before any test ran (#2856), so:
# - apt reads only the runner's Ubuntu source entries: each `deb`/`deb-src` line of sources.list and
#   the sources.list.d `.list` files, and each deb822 stanza of the `.sources` files, whose URI names
#   the Ubuntu archive or its mirror list. They are copied, filtered, into a temporary
#   Dir::Etc::SourceList and Dir::Etc::SourceParts; a file mixing an Ubuntu entry with another
#   keeps only the Ubuntu one (review of #3079, F1). Nothing under /etc/apt is changed. With no
#   Ubuntu entry found at all, apt reads all of its own sources, as before, and says so.
# - An attempt is judged by the packages: every one has a candidate after the update, and the
#   install succeeds. An update that exits nonzero only warns; one that times out fails the attempt.
# - Each attempt is bounded: apt's own timeouts and retries, and `timeout` around every apt and
#   apt-cache command (F3).
# A failed attempt is retried after the next of DELAYS with a ::warning::; the step fails only when
# the last of ATTEMPTS fails, after printing what apt read and its policy (F2).
# tests/test_ci_apt_retry.py runs this file with stubbed sudo, timeout and sleep, against a fixture
# APT_ETC.
set -u

ATTEMPTS=3
DELAYS=(15 45)
APT_ETC=${APT_ETC:-/etc/apt}
APT_TIMEOUT=${APT_TIMEOUT:-300}
UBUNTU='ubuntu\.com|apt-mirrors\.txt'

if [ "$#" -eq 0 ]; then
  echo "usage: apt_install.sh PACKAGE..." >&2
  exit 2
fi

one_line_entries() {   # the Ubuntu `deb`/`deb-src` lines of a one-line-style file, comments aside
  UBUNTU_RE=$UBUNTU awk '
    BEGIN { ubuntu = ENVIRON["UBUNTU_RE"] }
    /^[[:space:]]*#/ { next }
    { line = $0; sub(/\[[^]]*\]/, "", line); n = split(line, f, /[[:space:]]+/); i = (f[1] == "") ? 2 : 1 }
    (f[i] == "deb" || f[i] == "deb-src") && f[i + 1] ~ ubuntu { print }' "$1"
}

deb822_entries() {   # the stanzas of a deb822 file whose URIs name Ubuntu, each kept whole
  UBUNTU_RE=$UBUNTU awk '
    BEGIN { ubuntu = ENVIRON["UBUNTU_RE"] }
    function flush() { if (keep && body != "") printf "%s\n", body; body = ""; keep = 0 }
    /^[[:space:]]*$/ { flush(); next }
    /^[[:space:]]*#/ { next }
    { body = body $0 "\n" }
    tolower($1) == "uris:" && $0 ~ ubuntu { keep = 1 }
    END { flush() }' "$1"
}

entries() {   # how many entries a source file holds: a line, or a stanza in a `.sources` file
  case "$1" in
    *.sources) awk '/^[[:space:]]*#/ { next } /^[[:space:]]*$/ { gap = 1; next }
                    { if (gap || !n) { n++; gap = 0 } } END { print n + 0 }' "$1" ;;
    *) grep -Ecv '^[[:space:]]*(#|$)' "$1" ;;
  esac
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$work/parts"
used=() left=() kept=0
for file in "$APT_ETC/sources.list" "$APT_ETC"/sources.list.d/*.list "$APT_ETC"/sources.list.d/*.sources; do
  [ -f "$file" ] || continue
  name=${file##*/}
  out="$work/parts/$name"
  [ "$file" = "$APT_ETC/sources.list" ] && out="$work/sources.list"
  case "$name" in
    *.sources) deb822_entries "$file" > "$out" ;;
    *) one_line_entries "$file" > "$out" ;;
  esac
  have=$(entries "$file") took=$(entries "$out")
  [ "$took" -gt 0 ] && used+=("$name") && kept=$((kept + took))
  [ "$took" -lt "$have" ] && left+=("$name ($((have - took)) of $have)")
  [ "$took" -gt 0 ] || rm -f "$out"
done
touch "$work/sources.list"

opts=(-o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::Retries=2)
if [ "$kept" -gt 0 ]; then
  chmod -R a+rX "$work"
  opts+=(-o "Dir::Etc::SourceList=$work/sources.list" -o "Dir::Etc::SourceParts=$work/parts")
  echo "apt sources: used ${used[*]}; left out: ${left[*]:-none}"
else
  echo "::warning::no Ubuntu apt source found under $APT_ETC; apt uses all of its sources"
fi

bounded() {   # run one apt command as root under `timeout`; 124 or 137 means it hung
  timeout -k 10 "$APT_TIMEOUT" sudo "$@"
}

hung() { [ "$1" -eq 124 ] || [ "$1" -eq 137 ]; }

missing() {   # the packages with no install candidate, space-separated; 1 when policy hung
  local policy rc pkg candidate out=""
  policy=$(bounded apt-cache "${opts[@]}" policy "$@" 2>/dev/null)
  rc=$?
  if hung "$rc"; then
    return 1
  fi
  for pkg in "$@"; do
    candidate=$(printf '%s\n' "$policy" | awk -v p="$pkg:" '
      $0 == p { found = 1; next }
      found && /^[^ ]/ { exit }
      found && $1 == "Candidate:" { print $2; exit }')
    if [ -z "$candidate" ] || [ "$candidate" = "(none)" ]; then
      out="$out $pkg"
    fi
  done
  echo "${out# }"
}

attempt_once() {   # 0 when every package is installed; otherwise says why
  local rc absent
  bounded apt-get "${opts[@]}" update -q
  rc=$?
  if hung "$rc"; then
    echo "::warning::apt-get update did not finish within ${APT_TIMEOUT}s"
    return 1
  fi
  if [ "$rc" -ne 0 ]; then
    echo "::warning::apt-get update exited $rc (a source failed); going on if the packages resolve"
  fi
  if ! absent=$(missing "$@"); then
    echo "::warning::apt-cache policy did not finish within ${APT_TIMEOUT}s"
    return 1
  fi
  if [ -n "$absent" ]; then
    echo "::warning::the package index does not hold the Ubuntu archive: no candidate for $absent"
    return 1
  fi
  bounded apt-get "${opts[@]}" install -yq "$@"
}

show_sources() {   # each source file apt read, with what it holds
  local file
  for file in "$@"; do
    [ -f "$file" ] || continue
    echo "--- $file"
    grep -Ev '^[[:space:]]*$' "$file"
  done
}

evidence() {   # what apt read and what it made of it, each policy call bounded
  local rc
  if [ "$kept" -gt 0 ]; then
    echo "apt evidence: sources used: ${used[*]}; left out: ${left[*]:-none}. apt read:"
    show_sources "$work/sources.list" "$work"/parts/*
  else
    echo "apt evidence: no Ubuntu source found; apt used all of its sources:"
    show_sources "$APT_ETC/sources.list" "$APT_ETC"/sources.list.d/*.list "$APT_ETC"/sources.list.d/*.sources
  fi
  for args in "" "$*"; do
    # shellcheck disable=SC2086  # the package names are words; "" is the source-wide policy
    bounded apt-cache "${opts[@]}" policy $args
    rc=$?
    if hung "$rc"; then
      echo "apt-cache policy ${args:-(source-wide)} did not finish within ${APT_TIMEOUT}s"
    fi
  done
}

attempt=1
while true; do
  if attempt_once "$@"; then
    exit 0
  fi
  if [ "$attempt" -ge "$ATTEMPTS" ]; then
    evidence "$@"
    echo "::error::apt failed $attempt times; giving up"
    exit 1
  fi
  delay=${DELAYS[$((attempt - 1))]:-${DELAYS[-1]}}
  echo "::warning::apt attempt $attempt of $ATTEMPTS failed; retrying in ${delay}s"
  sleep "$delay"
  attempt=$((attempt + 1))
done
