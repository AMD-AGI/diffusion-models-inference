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
      # %q keeps a line break in a name the container chose from starting a workflow command.
      printf '::warning::Ignoring %q: container output that is not a regular file.\n' "$entry" >&2
      rm -f -- "$entry"
    done < <(find "$path" ! -type f ! -type d -print0)
  done
}

# docker cp CONTAINER:PATH DESTINATION, keeping only regular files and directories.
# docker cp copies a symlink as a symlink.
docker_cp_regular() {
  local source="${1:?container path is required}" destination="${2:?destination is required}" status=0
  docker cp "$source" "$destination" || status=$?
  # A copy that fails partway has still written some entries, and later steps read them.
  drop_non_regular_files "$destination"
  return "$status"
}
