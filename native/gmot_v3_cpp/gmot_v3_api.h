#pragma once

#include <stdint.h>

#ifdef _WIN32
#  ifdef GMOT3_BUILDING_DLL
#    define GMOT3_API __declspec(dllexport)
#  else
#    define GMOT3_API __declspec(dllimport)
#  endif
#else
#  define GMOT3_API __attribute__((visibility("default")))
#endif

#define GMOT3_ABI_VERSION 1

// CPU feature flags returned by gmot3_cpu_features()
#define GMOT3_CPU_SSE2 (1 << 0)
#define GMOT3_CPU_AVX  (1 << 1)
#define GMOT3_CPU_AVX2 (1 << 2)
#define GMOT3_CPU_FMA  (1 << 3)

#ifdef __cplusplus
extern "C" {
#endif

GMOT3_API int gmot3_abi_version(void);
GMOT3_API int gmot3_cpu_features(void);

// Allow tests to force scalar/SSE2 path (force_scalar=1) or auto-dispatch (force_scalar=0)
GMOT3_API void gmot3_set_force_scalar(int force_scalar);

// Closed-loop 6-mode directional Intra-DCT8 + CSF + EOB-RDOQ + MMSE + 2px deblocking.
// h and w must be positive multiples of 8.
GMOT3_API int gmot3_encode_intra8(
    const double* plane,
    int h,
    int w,
    float qstep,
    int qmat_id,
    double lam_scale,
    double* out_rec,
    uint8_t* out_modes,
    int16_t* out_qzz);

// 8x8 Residual DCT8 (no intra prediction) + CSF + EOB-RDOQ + MMSE + 2px deblocking.
// h and w must be positive multiples of 8.
GMOT3_API int gmot3_encode_resid8(
    const double* plane,
    int h,
    int w,
    float qstep,
    int qmat_id,
    double lam_scale,
    double* out_rec,
    int16_t* out_qzz);

// Exact 2px in-loop deblocking filter (in-place on plane[h*w]).
GMOT3_API int gmot3_deblock_8x8(
    double* plane,
    int h,
    int w,
    float qstep);

// Pack quantized 8x8 zigzag blocks + optional 4-bit modes into GMOT v3 plane bitstream.
// Returns bytes written on success, or negative required capacity if out_cap is too small.
GMOT3_API int gmot3_pack_plane(
    const int16_t* qzz,
    const uint8_t* modes,
    int bh,
    int bw,
    int has_modes,
    uint8_t* out_buf,
    int out_cap);

// Fast 11x11 Gaussian (sigma=1.5, reflect boundary) SSIM + PSNR on interleaved RGB float64 [h*w*3].
GMOT3_API int gmot3_ssim_psnr_rgb(
    const double* ref_rgb,
    const double* rec_rgb,
    int h,
    int w,
    double* out_psnr,
    double* out_ssim);

// Fast 11x11 Gaussian (sigma=1.5, reflect boundary) SSIM + PSNR on single plane float64 [h*w].
GMOT3_API int gmot3_ssim_psnr_plane(
    const double* ref_p,
    const double* rec_p,
    int h,
    int w,
    double* out_psnr,
    double* out_ssim);

// Reconstruct unit normals from Hemisphere-Oct (full_oct=0) or Full-Sphere-Oct (full_oct=1) planes
// and compute RGB PSNR + mean angular error in degrees against unit reference RGB [h*w*3].
GMOT3_API int gmot3_normal_error(
    const double* ref_rgb,
    const double* rec_u,
    const double* rec_v,
    int h,
    int w,
    int full_oct,
    double* out_psnr,
    double* out_mean_deg);

#ifdef __cplusplus
}
#endif
