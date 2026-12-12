"""SM120 (consumer Blackwell) FP8 GEMM on the native block-scaled MMA.

Why this exists:
  On GeForce Blackwell (RTX 50xx, SM120) the legacy Ada-style
  ``mma.sync.m16n8k32.f32.e4m3.e4m3.f32`` runs at half rate.  cuBLASLt only
  switches to its native SM120 kernels (``nvjet_sm120``) at large M; for the
  M~520 rows of a frame turn it picks ``sm89_xmma`` kernels and reaches about
  75 TFLOPS on an RTX 5060 Ti.

  ``tl.dot_scaled`` lowers to ``mma.sync...kind::mxf8f6f4.block_scale``, which
  runs at full rate with FP32 accumulation.  With every E8M0 block scale set to
  127 (2^0) it is exactly an FP8 x FP8 -> FP32 GEMM: products are exact and the
  only difference from cuBLAS is FP32 summation order.  It reaches 105-135
  TFLOPS on the shapes below (1.4-1.8x cuBLAS).

  Outputs: raw unscaled FP32 (or BF16), or ``(acc * sa[m]) * sb[n]`` cast to
  BF16, the same expression and order as ``fp8_epilogue_scale``.
"""
from __future__ import annotations

import os

import torch
import triton
import triton.language as tl


@triton.jit(do_not_specialize=["M"])
def _bs_fp8_gemm_kernel(
    A, B, C, SA, SB, ACC,
    M, N, K,
    s_am, s_bn, s_cm,
    BM: tl.constexpr, BN: tl.constexpr, BK: tl.constexpr, GM: tl.constexpr,
    SCALED: tl.constexpr, SA_SCALAR: tl.constexpr, SB_SCALAR: tl.constexpr,
    EVEN_K: tl.constexpr, EVEN_N: tl.constexpr, HAS_ACC: tl.constexpr = False,
):
    pid = tl.program_id(0)
    npm = tl.cdiv(M, BM)
    npn = tl.cdiv(N, BN)
    g = GM * npn
    gid = pid // g
    fm = gid * GM
    gs = tl.minimum(npm - fm, GM)
    pm = fm + ((pid % g) % gs)
    pn = (pid % g) // gs

    rm = pm * BM + tl.arange(0, BM)
    rn = pn * BN + tl.arange(0, BN)
    rk = tl.arange(0, BK)
    mm = rm < M
    nm = rn < N
    a_p = A + rm[:, None].to(tl.int64) * s_am + rk[None, :]
    b_p = B + rn[None, :].to(tl.int64) * s_bn + rk[:, None]

    # E8M0 127 == 2^0: the block-scaled MMA becomes a plain FP8 GEMM.
    ua = tl.full((BM, BK // 32), 127, tl.uint8)
    ub = tl.full((BN, BK // 32), 127, tl.uint8)
    acc = tl.zeros((BM, BN), dtype=tl.float32)
    for k in range(0, tl.cdiv(K, BK)):
        if EVEN_K:
            a = tl.load(a_p, mask=mm[:, None], other=0.0)
            if EVEN_N:
                b = tl.load(b_p)
            else:
                b = tl.load(b_p, mask=nm[None, :], other=0.0)
        else:
            km = (k * BK + rk) < K
            a = tl.load(a_p, mask=mm[:, None] & km[None, :], other=0.0)
            b = tl.load(b_p, mask=nm[None, :] & km[:, None], other=0.0)
        acc = tl.dot_scaled(a, ua, "e4m3", b, ub, "e4m3", acc)
        a_p += BK
        b_p += BK

    if SCALED:
        if SA_SCALAR:
            sa = tl.load(SA).to(tl.float32)
        else:
            sa = tl.load(SA + rm, mask=mm, other=0.0).to(tl.float32)[:, None]
        if SB_SCALAR:
            sb = tl.load(SB).to(tl.float32)
        else:
            sb = tl.load(SB + rn, mask=nm, other=0.0).to(tl.float32)[None, :]
        acc = acc * sa * sb
    c_p = C + rm[:, None].to(tl.int64) * s_cm + rn[None, :]
    if HAS_ACC:
        acc = tl.load(ACC + rm[:, None].to(tl.int64) * s_cm + rn[None, :],
                      mask=mm[:, None] & nm[None, :], other=0.0) + acc
    tl.store(c_p, acc.to(C.dtype.element_ty), mask=mm[:, None] & nm[None, :])


# (K, N) -> (BM, BN, BK, num_warps, num_stages), swept on an RTX 5060 Ti at M~520
# (TP2 shards of Qwen3.5-9B) and M=2040 (ViT fc2 of a 960x540 frame).
_TABLE = {
    (4096, 12288): (128, 128, 64, 4, 3),   # gate_up
    (6144, 4096): (64, 256, 64, 4, 3),     # down
    (4096, 5120): (64, 128, 64, 4, 3),     # full-attention qkv
    (4096, 6176): (64, 128, 128, 4, 3),    # GDN in_proj (qkv, z, b, a)
    (2048, 4096): (64, 256, 64, 4, 3),     # o_proj / GDN out_proj
    (4608, 4608): (128, 128, 64, 4, 3),    # ViT merger fc1
    (4608, 4096): (128, 128, 64, 4, 3),    # ViT merger fc2
    (4352, 1152): (128, 128, 64, 4, 3),    # ViT fc2 (K padded 4304 -> 4352)
}
# Shapes where this kernel also beats cuBLAS at M >= 1024.
_LARGE_M_OK = {(4352, 1152)}


def _cfg(M: int, K: int, N: int):
    if M <= 16:
        return (16, 128, 128, 4, 4)
    if M <= 160:
        return (128, 64, 128, 4, 3)
    return _TABLE.get((K, N), (64, 128, 64, 4, 3))


def enabled_for_device(device) -> bool:
    if os.environ.get("SM120_BS_GEMM", "1") in ("0", "false", "off", "no"):
        return False
    try:
        return torch.cuda.get_device_capability(device) == (12, 0)
    except Exception:
        return False


def bs_gemm_ok(M: int, K: int, N: int) -> bool:
    """Shapes routed to this kernel: below M=1024 cuBLAS's nvjet kernels are not chosen."""
    return M < 1024 or (K, N) in _LARGE_M_OK


def bs_fp8_gemm(
    x2d: torch.Tensor,
    w_fp8: torch.Tensor,
    scale_a: torch.Tensor | None = None,
    scale_b: torch.Tensor | None = None,
    out_dtype: torch.dtype = torch.float32,
    accum: torch.Tensor | None = None,
) -> torch.Tensor:
    """``x2d [M, K] fp8 @ w_fp8[N, K].T``.  Without scales: raw sums in ``out_dtype``.
    With scales: ``(acc * scale_a) * scale_b`` in ``out_dtype``; each scale is a scalar,
    a per-row ``[M]``/``[M, 1]`` (a) or a per-column ``[N]``/``[1, N]`` (b) tensor.
    ``accum`` ([M, N] FP32, same layout as the output): the result is ``accum + that``."""
    M, K = x2d.shape
    N = w_fp8.shape[0]
    if w_fp8.shape[1] != K:
        raise ValueError(f"bs_fp8_gemm: K mismatch ({K} vs {w_fp8.shape[1]})")
    if x2d.stride(1) != 1:
        x2d = x2d.contiguous()
    if w_fp8.stride(1) != 1:
        w_fp8 = w_fp8.contiguous()
    out = torch.empty((M, N), dtype=out_dtype, device=x2d.device)
    if accum is not None:
        assert accum.shape == (M, N) and accum.dtype == torch.float32 and accum.is_contiguous()
    if M == 0:
        return out
    scaled = scale_a is not None
    sa = scale_a.reshape(-1) if scaled else out
    sb = scale_b.reshape(-1) if scaled else out
    BM, BN, BK, nw, ns = _cfg(M, K, N)
    grid = (triton.cdiv(M, BM) * triton.cdiv(N, BN),)
    _bs_fp8_gemm_kernel[grid](
        x2d, w_fp8, out, sa, sb, accum if accum is not None else out,
        M, N, K,
        x2d.stride(0), w_fp8.stride(0), out.stride(0),
        BM=BM, BN=BN, BK=BK, GM=8,
        SCALED=scaled,
        SA_SCALAR=(not scaled) or sa.numel() == 1,
        SB_SCALAR=(not scaled) or sb.numel() == 1,
        EVEN_K=(K % BK == 0), EVEN_N=(N % BN == 0), HAS_ACC=accum is not None,
        num_warps=nw, num_stages=ns,
    )
    return out
