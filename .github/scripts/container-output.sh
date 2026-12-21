#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

# Files that come out of a container are untrusted. A container, or the image it was
# created from, can leave a symlink that points at a file on the runner; a host step that
# then reads or uploads it would disclose that file. Host steps use these helpers before
# they read or upload anything a container produced.

# Leaves only regular files and directories under PATH, all of them readable and writable by
# the runner. Fails when that cannot be verified; PATH must then not be used. Warnings name the
# removed entries under LABEL, by default PATH.
sanitize_container_output() {
  local path="${1:?path is required}" label="${2:-$1}" entry remaining
  if [[ -L "$path" ]]; then
    printf '::warning::Ignoring %q: container output that is not a regular file.\n' "$label" >&2
    rm -f -- "$path" || return
    return 0
  fi
  [[ -e "$path" ]] || return 0
  # The container chose the modes: a directory without read permission hides its entries
  # from find, and one without write permission keeps them from being removed.
  chmod -R u+rwX -- "$path" || return
  while IFS= read -r -d '' entry; do
    # %q keeps a line break in a name the container chose from starting a workflow command.
    printf '::warning::Ignoring %q: container output that is not a regular file.\n' "${label}${entry#"$path"}" >&2
    rm -f -- "$entry"
  done < <(find "$path" ! -type f ! -type d -print0)
  # Check the result instead of each step: find fails on anything it could not list.
  remaining=$(find "$path" ! -type f ! -type d -print -quit) && [[ -z "$remaining" ]]
}

# docker cp CONTAINER:PATH DESTINATION, keeping only regular files and directories; docker cp
# copies a symlink as a symlink. A directory is copied as its contents, as CONTAINER:DIR/. is,
# and a file to DESTINATION, or into it when it is a directory.
#
# The copy is made and checked outside DESTINATION, so nothing unchecked ever reaches it, also
# when docker cp fails partway: what it copied by then is kept, and the failure is returned.
docker_cp_regular() {
  local source="${1:?container path is required}" destination="${2:?destination is required}"
  local staging target status=0
  staging=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/container-output.XXXXXX") || return
  docker cp "$source" "$staging/output" || status=$?
  if ! sanitize_container_output "$staging/output" "${source%/.}"; then
    echo "::error::The output copied from container ${source%%:*} could not be checked and was discarded." >&2
    status=1
  elif [[ -d "$staging/output" ]]; then
    { mkdir -p -- "$destination" && cp -R -- "$staging/output/." "$destination/"; } || status=1
  elif [[ -f "$staging/output" ]]; then
    target=$destination
    if [[ -d "$destination" ]]; then
      target="$destination/${source##*/}"
    fi
    cp -- "$staging/output" "$target" || status=1
  fi
  rm -rf -- "$staging" || true
  return "$status"
}
