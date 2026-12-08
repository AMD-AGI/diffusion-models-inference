#!/usr/bin/env python3
# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT
"""Check the installed ROCm wheels and write their build identity.

install_rocm_wheels runs this script after the wheel install. It reads all
values from the environment:

- ROCM_WHEEL_INDEX, ROCM_WHEEL_VERSION: the wheel index and the TheRock build.
- ROCM_WHEEL_LOCAL_VERSION: the local version of the torch wheels, for example
  +rocm10.3.0a20261108.
- ROCM_WHEEL_TARGETS: the gfx targets, separated by spaces.
- ROCM_WHEEL_TRITON_VERSION: the installed Triton version.
- TORCH_VERSION, TORCHVISION_VERSION, TORCHAUDIO_VERSION: the pinned releases.
- ROCM_WHEEL_BUILD_INFO: the output file, "key<TAB>value" lines.
- ROCM_WHEEL_THEROCK_MANIFEST: the output copy of the TheRock manifest.

docker/README.md ("ROCm and PyTorch provenance") tells how to read the files.
"""

import importlib.metadata as metadata
import json
import os
import re
import shutil
from pathlib import Path

import torch
import torchaudio.version
import torchvision.version
import triton


def check_versions(local_version: str, targets: list[str]) -> None:
    expected = {
        torch: os.environ["TORCH_VERSION"] + local_version,
        torchvision: os.environ["TORCHVISION_VERSION"] + local_version,
        torchaudio: os.environ["TORCHAUDIO_VERSION"] + local_version,
    }
    for module, version in expected.items():
        if module.__version__ != version:
            raise SystemExit(f"{module.__name__} {module.__version__} != {version}")
    if not torch.version.hip:
        raise SystemExit("torch is not a ROCm build")
    for target in targets:
        for name in (f"amd-torch-device-{target}", f"rocm-sdk-device-{target}"):
            metadata.version(name)


def build_info(rocm_version: str, targets: list[str], triton_version: str, manifest: dict) -> dict[str, str]:
    # The Triton wheel has no git_version; its local version holds the short
    # commit, for example 3.9.0+git0a6e13e6.rocm10.3.0a20261108.
    triton_commit = re.search(r"\+git([0-9a-f]+)", triton_version)
    info = {
        "rocm_wheel_index": os.environ["ROCM_WHEEL_INDEX"],
        "rocm_wheel_version": rocm_version,
        "rocm_gfx_targets": " ".join(targets),
        "therock_manifest.rocm_package_version": manifest.get("rocm_package_version", ""),
        "therock_manifest.the_rock_commit": manifest.get("the_rock_commit", ""),
        "therock_manifest.github_run_id": manifest.get("github_run_id", ""),
        "torch.version.git_version": torch.version.git_version,
        "torch.version.hip": torch.version.hip,
        "torchvision.version.git_version": torchvision.version.git_version,
        "torchaudio.version.git_version": torchaudio.version.git_version,
        "triton": triton_version,
        "triton.git_version": triton_commit.group(1) if triton_commit else "",
    }
    # The ROCm components (rocm-systems, rocm-libraries, llvm-project, and
    # others) are submodules of TheRock. Value: "<commit> <repository>", and
    # the number of TheRock patches if there are patches.
    for submodule in manifest.get("submodules", []):
        value = f"{submodule['pin_sha']} {submodule['submodule_url'].removesuffix('.git')}"
        if submodule.get("patches"):
            value += f" (TheRock patches: {len(submodule['patches'])})"
        info[f"therock_manifest.submodule.{submodule['submodule_path']}"] = value
    if info["therock_manifest.rocm_package_version"] != rocm_version:
        raise SystemExit(f"TheRock manifest version {info['therock_manifest.rocm_package_version']} != {rocm_version}")
    return info


def main() -> None:
    rocm_version = os.environ["ROCM_WHEEL_VERSION"]
    targets = os.environ["ROCM_WHEEL_TARGETS"].split()
    check_versions(os.environ["ROCM_WHEEL_LOCAL_VERSION"], targets)

    core = metadata.distribution("rocm-sdk-core")
    manifest_path = Path(core.locate_file("_rocm_sdk_core/share/therock/therock_manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    shutil.copyfile(manifest_path, os.environ["ROCM_WHEEL_THEROCK_MANIFEST"])
    info = build_info(rocm_version, targets, os.environ["ROCM_WHEEL_TRITON_VERSION"], manifest)
    Path(os.environ["ROCM_WHEEL_BUILD_INFO"]).write_text("".join(f"{key}\t{value}\n" for key, value in info.items()))

    print(f"torch {torch.__version__} (git {torch.version.git_version}), HIP {torch.version.hip}")
    print(f"triton {triton.__version__}")
    print(f"torchvision {torchvision.__version__}, torchaudio {torchaudio.__version__}")


if __name__ == "__main__":
    main()
