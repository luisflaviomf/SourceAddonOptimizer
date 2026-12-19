#pragma once

#include <stdint.h>

namespace gmot3 {

constexpr double CENTROID = 0.14;
constexpr double DZ = 0.36;

// Orthonormal 8-point DCT-II constants:
// c0 = 1/sqrt(8), c_k = 0.5 * cos(k * pi / 16)
constexpr double C0 = 0.35355339059327376220;
constexpr double C1 = 0.49039264020161522456;
constexpr double C2 = 0.46193976625564337806;
constexpr double C3 = 0.41573480615127261854;
constexpr double C5 = 0.27778511650980111237;
constexpr double C6 = 0.19134171618254488586;
constexpr double C7 = 0.09754516100806413392;

// 8x8 zigzag scan table
constexpr int ZZ8[64] = {
     0,  1,  8, 16,  9,  2,  3, 10,
    17, 24, 32, 25, 18, 11,  4,  5,
    12, 19, 26, 33, 40, 48, 41, 34,
    27, 20, 13,  6,  7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36,
    29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46,
    53, 60, 61, 54, 47, 55, 62, 63
};

// 11-tap Gaussian kernel (sigma = 1.5, normalized to sum 1.0)
constexpr double GAUSS11[11] = {
    0.0010283801257022876,
    0.0075987581352375021,
    0.036000772128430439,
    0.10936068950970002,
    0.21300553771127084,
    0.26601172477931779,
    0.21300553771127084,
    0.10936068950970002,
    0.036000772128430439,
    0.0075987581352375021,
    0.0010283801257022876
};

void build_qmat_zz(float qstep, int qmat_id, double Q[64], double Qzz[64]);
void deblock_8x8_scalar(double* plane, int h, int w, double qstep);

// Scalar/SSE2 baseline kernels (in gmot_v3_core.cpp)
int encode_intra8_scalar(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, uint8_t* out_modes, int16_t* out_qzz);
int encode_resid8_scalar(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, int16_t* out_qzz);
int ssim_psnr_plane_scalar(
    const double* ref_p, const double* rec_p, int h, int w,
    double* out_psnr, double* out_ssim);

// AVX2 kernels (in gmot_v3_avx2.cpp, compiled ONLY with /arch:AVX2)
int encode_intra8_avx2(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, uint8_t* out_modes, int16_t* out_qzz);
int encode_resid8_avx2(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, int16_t* out_qzz);
int ssim_psnr_plane_avx2(
    const double* ref_p, const double* rec_p, int h, int w,
    double* out_psnr, double* out_ssim);

} // namespace gmot3
