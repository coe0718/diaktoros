#!/usr/bin/env bash
# Install apt packages on a CI runner, retrying a bad mirror answer (#2678, #2856).
#
# The runner's image ships sources we never install from (packages.microsoft.com and the like). One
# of them refusing, hanging or answering alone used to fail the job before any test ran (#2856), so:
# - apt reads only the runner's Ubuntu sources: the main sources.list, and the sources.list.d files
#   that name the Ubuntu archive or its mirror list, passed as Dir::Etc::SourceParts. Nothing under
#   /etc/apt is changed. With no Ubuntu source found at all, apt reads its own as before.
# - An attempt is judged by the packages: every one has a candidate after the update, and the
#   install succeeds. An update that exits nonzero only warns; one that times out fails the attempt.
# - Each attempt is bounded: apt's own timeouts and retries, and `timeout` around each command.
# A failed attempt is retried after the next of DELAYS with a ::warning::; the step fails only when
# the last of ATTEMPTS fails, after printing what apt saw. tests/test_ci_apt_retry.py runs this file
# with stubbed sudo, timeout and sleep, against a fixture APT_ETC.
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

names_ubuntu() {   # whether a source file names the Ubuntu archive, comments aside
  [ -f "$1" ] && grep -Ev '^[[:space:]]*#' "$1" | grep -Eq "$UBUNTU"
}

opts=(-o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30 -o Acquire::Retries=2)
parts=$(mktemp -d)
trap 'rm -rf "$parts"' EXIT
used=() left=()
for file in "$APT_ETC"/sources.list.d/*.list "$APT_ETC"/sources.list.d/*.sources; do
  [ -f "$file" ] || continue
  if names_ubuntu "$file"; then
    cp "$file" "$parts/" && used+=("${file##*/}")
  else
    left+=("${file##*/}")
  fi
done
if [ "${#used[@]}" -gt 0 ] || names_ubuntu "$APT_ETC/sources.list"; then
  chmod 755 "$parts"
  opts+=(-o "Dir::Etc::SourceParts=$parts")
  echo "apt sources: sources.list ${used[*]:-}; left out: ${left[*]:-none}"
else
  echo "::warning::no Ubuntu apt source found under $APT_ETC; apt uses all of its sources"
fi

missing() {   # the packages with no install candidate in apt's index, space-separated
  local policy pkg candidate out=""
  policy=$(sudo apt-cache "${opts[@]}" policy "$@" 2>/dev/null)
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
  timeout -k 10 "$APT_TIMEOUT" sudo apt-get "${opts[@]}" update -q
  rc=$?
  if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
    echo "::warning::apt-get update did not finish within ${APT_TIMEOUT}s"
    return 1
  fi
  if [ "$rc" -ne 0 ]; then
    echo "::warning::apt-get update exited $rc (a source failed); going on if the packages resolve"
  fi
  absent=$(missing "$@")
  if [ -n "$absent" ]; then
    echo "::warning::the package index does not hold the Ubuntu archive: no candidate for $absent"
    return 1
  fi
  timeout -k 10 "$APT_TIMEOUT" sudo apt-get "${opts[@]}" install -yq "$@"
}

attempt=1
while true; do
  if attempt_once "$@"; then
    exit 0
  fi
  if [ "$attempt" -ge "$ATTEMPTS" ]; then
    echo "apt evidence: sources used: sources.list ${used[*]:-}; left out: ${left[*]:-none}"
    sudo apt-cache "${opts[@]}" policy "$@"
    echo "::error::apt failed $attempt times; giving up"
    exit 1
  fi
  delay=${DELAYS[$((attempt - 1))]:-${DELAYS[-1]}}
  echo "::warning::apt attempt $attempt of $ATTEMPTS failed; retrying in ${delay}s"
  sleep "$delay"
  attempt=$((attempt + 1))
done
