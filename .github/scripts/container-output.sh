#!/usr/bin/env bash
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

# Files that come out of a container are untrusted. A container, or the image it was
# created from, can leave a symlink that points at a file on the runner; a host step that
# then reads or uploads it would disclose that file. Host steps use these helpers before
# they read or upload anything a container produced.

# Removes everything under the given paths that is not a regular file or a directory.
drop_non_regular_files() {
  local path entry
  for path in "$@"; do
    [[ -e "$path" || -L "$path" ]] || continue
    while IFS= read -r -d '' entry; do
      echo "::warning::Ignoring ${entry}: container output that is not a regular file." >&2
      rm -f -- "$entry"
    done < <(find "$path" ! -type f ! -type d -print0)
  done
}

# docker cp CONTAINER:PATH DESTINATION, keeping only regular files and directories.
# docker cp copies a symlink as a symlink.
docker_cp_regular() {
  local source="${1:?container path is required}" destination="${2:?destination is required}"
  docker cp "$source" "$destination" || return
  drop_non_regular_files "$destination"
}
