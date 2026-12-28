#!/usr/bin/env bash
# Image-build step of the reference suite. For every package listed in
# tests/ros2_reference_packages.txt (one per line, "{distro}" is replaced):
#   * no apt candidate for this distro -> recorded as unreleased, gates may SKIP
#   * a candidate exists               -> installed; any failure fails the build
# apt itself is retried on transient errors; a package that keeps failing to
# install is never turned into a skip.
set -euo pipefail
: "${ROS_DISTRO:?}"
list="${1:?package list}"
unreleased=/opt/ros2-test-unreleased.txt
: > "$unreleased"
retry() {
    local attempt
    for attempt in 1 2 3; do
        if "$@"; then return 0; fi
        echo "[reference-deps] attempt $attempt failed: $*" >&2
        sleep $((attempt * 10))
    done
    return 1
}
retry apt-get update
# The base image is a snapshot of the distro, while the packages below come from
# its current sync. Bring the ROS packages the image already has to that sync
# first: a mixed set fails when a library loads (a new nav2_msgs typesupport
# needs has_buffer_fields_* symbols an older nav_msgs does not export).
mapfile -t installed < <(dpkg-query -W -f='${db:Status-Abbrev} ${Package}\n' "ros-${ROS_DISTRO}-*" 2>/dev/null \
    | awk '$1 == "ii" {print $2}')
if [[ ${#installed[@]} -gt 0 ]]; then
    retry apt-get install -y --no-install-recommends --only-upgrade "${installed[@]}"
fi
wanted=()
while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    line="$(echo "$line" | xargs)"
    [[ -z "$line" ]] && continue
    pkg="${line//\{distro\}/$ROS_DISTRO}"
    candidate="$(apt-cache policy "$pkg" 2>/dev/null | awk '/Candidate:/ {print $2}')"
    if [[ -z "$candidate" || "$candidate" == '(none)' ]]; then
        echo "[reference-deps] $pkg: no candidate for $ROS_DISTRO (recorded as unreleased)"
        printf '%s\n' "$pkg" >> "$unreleased"
    else
        echo "[reference-deps] $pkg: candidate $candidate"
        wanted+=("$pkg")
    fi
done < "$list"
if [[ ${#wanted[@]} -gt 0 ]]; then
    retry apt-get install -y --no-install-recommends "${wanted[@]}"
    for pkg in "${wanted[@]}"; do
        dpkg-query -W -f='${Status}\n' "$pkg" | grep -q 'install ok installed' \
            || { echo "[reference-deps] $pkg did not install" >&2; exit 1; }
    done
fi
rm -rf /var/lib/apt/lists/*
