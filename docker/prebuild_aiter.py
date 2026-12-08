# Copyright Advanced Micro Devices, Inc.
# SPDX-License-Identifier: MIT

"""Build the native AITER modules used by xDiT with the installed ROCm and Torch."""

import argparse
from pathlib import Path

from aiter.jit import core


DEFAULT_MODULES = (
    "module_aiter_core",
    # Fixed-length, packed, and mixed-precision attention.
    "module_fmha_v3_fwd",
    "module_fmha_v3_varlen_fwd",
    "module_fmha_v4_fwd",
    "module_mha_v4_quant",
    # Diffusion model norms and the xDiT RMSNorm materialization test.
    "module_groupnorm",
    "module_rmsnorm_quant",
    # Activation and weight quantization.
    "module_quant",
)

# The xDiT quantized attention-output tests use these GEMMs on gfx950.
GFX950_MODULES = (
    "module_gemm_a4w4_asm",
    "module_gemm_a6w6_asm",
    "module_gemm_a6w4_asm",
)


def build(module: str, **variant) -> int:
    recipe = core.get_args_of_build(module)
    if not recipe["srcs"]:
        raise ValueError(f"No AITER build recipe for {module}")
    recipe.update(variant)
    name = recipe["md_name"] or module

    core.build_module(
        md_name=name,
        srcs=recipe["srcs"],
        flags_extra_cc=recipe["flags_extra_cc"],
        flags_extra_hip=recipe["flags_extra_hip"],
        flags_extra_hip_per_source=recipe["flags_extra_hip_per_source"],
        blob_gen_cmd=recipe["blob_gen_cmd"],
        extra_include=recipe["extra_include"],
        extra_ldflags=recipe["extra_ldflags"],
        verbose=recipe["verbose"],
        is_python_module=recipe["is_python_module"],
        is_standalone=recipe["is_standalone"],
        torch_exclude=recipe["torch_exclude"],
        third_party=recipe["third_party"],
    )
    library = Path(core.get_user_jit_dir()) / f"{name}.so"
    size = library.stat().st_size
    print(f"{library.name}: {size:,} bytes", flush=True)
    return size


def build_xdit_ck_fallbacks() -> int:
    """Build the dense and packed BF16 fallbacks with LSE used by xDiT's ring attention."""
    import torch
    from aiter.ops.mha import cmdGenFunc_mha_fwd, cmdGenFunc_mha_varlen_fwd

    # AITER selects its recipe from tensor metadata and call options. No device allocation is needed.
    q = torch.empty((1, 256, 4, 64), dtype=torch.bfloat16, device="meta")
    options = dict(
        dropout_p=0.0,
        softmax_scale=0.125,
        is_causal=False,
        window_size_left=-1,
        window_size_right=-1,
        sink_size=0,
        return_softmax_lse=True,
        return_dropout_randval=False,
    )
    dense = cmdGenFunc_mha_fwd(q, q, q, **options)
    packed = q.flatten(0, 1)
    offsets = torch.empty(2, dtype=torch.int32, device="meta")
    varlen = cmdGenFunc_mha_varlen_fwd(
        packed,
        packed,
        packed,
        offsets,
        offsets,
        max_seqlen_q=256,
        max_seqlen_k=256,
        min_seqlen_q=0,
        logits_soft_cap=0.0,
        zero_tensors=False,
        **options,
    )
    total = build("module_mha_fwd", **dense)
    return total + build("module_mha_varlen_fwd", **varlen)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--profile",
        choices=("runtime", "xdit-tests"),
        default="runtime",
        help="xdit-tests also builds the dense and packed BF16 CK fallbacks.",
    )
    parser.add_argument("modules", nargs="*", help="Replace the default module list with these names.")
    args = parser.parse_args()
    defaults = DEFAULT_MODULES + (GFX950_MODULES if "gfx950" in core.get_gfx_list() else ())
    total = sum(build(module) for module in (args.modules or defaults))
    if args.profile == "xdit-tests":
        total += build_xdit_ck_fallbacks()
    print(f"Total AITER prebuild: {total:,} bytes")
