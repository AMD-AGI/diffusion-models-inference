#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Print the validated MIOpen DB files of a passed tuning run as a GitHub output.

Usage: resolve-db-files.py REPORT >> "$GITHUB_OUTPUT"

Paths are printed relative to the current directory, as actions/upload-artifact
expects workspace-relative paths.
"""

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    if len(argv) != 2:
        raise SystemExit("usage: resolve-db-files.py REPORT")
    # The tuning container writes the report and the files it names, and the paths printed
    # here are uploaded: each must be a regular file of its own inside the workspace.
    root = Path.cwd().resolve()
    report_path = Path(argv[1])
    if report_path.is_symlink() or not report_path.resolve().is_relative_to(root):
        raise SystemExit("MIOpen tuning report is not a regular file in the workspace")
    report = json.loads(report_path.read_text())
    if report["status"] != "passed":
        raise SystemExit("MIOpen tuning report did not pass")
    # The report is written inside the tuning container, where the output directory has a
    # different path. runner.py puts the merged DB in <output directory>/db/merged, and the
    # output directory is copied to where the report now is.
    try:
        written_in = Path(report["db"]["merged"]).parents[1]
        paths = [report_path.parent / Path(path).relative_to(written_in) for path in report["db"]["files"]]
    except (IndexError, TypeError, ValueError) as exc:
        raise SystemExit(f"MIOpen tuning report names DB files outside its output directory: {exc}")
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise SystemExit(f"Validated DB files are missing: {missing}")
    outside = [str(path) for path in paths if path.is_symlink() or not path.resolve().is_relative_to(root)]
    if outside:
        raise SystemExit(f"Validated DB files are symlinks or outside the workspace: {outside}")
    print("paths<<EOF")
    for path in paths:
        print(path.resolve().relative_to(root))
    print("EOF")


if __name__ == "__main__":
    main(sys.argv)
