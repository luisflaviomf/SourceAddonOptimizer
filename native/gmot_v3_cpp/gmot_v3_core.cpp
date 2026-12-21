// GMOT v3 Native C++17 Core (Universal x64 SSE2 baseline + Runtime AVX2 Dispatch)
// Compiled WITHOUT /arch:AVX2 so non-AVX2 CPUs can safely probe CPUID and run scalar/SSE2 kernels.

#include "gmot_v3_api.h"
#include "gmot_v3_internal.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <vector>

#if defined(_MSC_VER)
#  include <intrin.h>
#elif defined(__GNUC__) || defined(__clang__)
#  include <cpuid.h>
#  include <immintrin.h>
#endif

namespace gmot3 {

static std::atomic<int> g_force_scalar{0};

static int detect_cpu_features() {
    int feats = GMOT3_CPU_SSE2;
#if defined(_MSC_VER) && (defined(_M_X64) || defined(_M_IX86))
    int info[4] = {0, 0, 0, 0};
    __cpuid(info, 0);
    int max_leaf = info[0];
    if (max_leaf >= 1) {
        __cpuid(info, 1);
        bool osxsave = (info[2] & (1 << 27)) != 0;
        bool avx     = (info[2] & (1 << 28)) != 0;
        bool fma     = (info[2] & (1 << 12)) != 0;
        if (osxsave && avx) {
            unsigned long long xcr0 = _xgetbv(0);
            bool ymm_ok = (xcr0 & 0x6) == 0x6;
            if (ymm_ok) {
                feats |= GMOT3_CPU_AVX;
                if (fma) feats |= GMOT3_CPU_FMA;
                if (max_leaf >= 7) {
                    __cpuidex(info, 7, 0);
                    if (info[1] & (1 << 5)) feats |= GMOT3_CPU_AVX2;
                }
            }
        }
    }
#elif (defined(__GNUC__) || defined(__clang__)) && (defined(__x86_64__) || defined(__i386__))
    unsigned int eax = 0, ebx = 0, ecx = 0, edx = 0;
    if (__get_cpuid(0, &eax, &ebx, &ecx, &edx) && eax >= 1) {
        unsigned int max_leaf = eax;
        __get_cpuid(1, &eax, &ebx, &ecx, &edx);
        bool osxsave = (ecx & (1u << 27)) != 0;
        bool avx     = (ecx & (1u << 28)) != 0;
        bool fma     = (ecx & (1u << 12)) != 0;
        if (osxsave && avx) {
            unsigned int xlo = 0, xhi = 0;
            __asm__ __volatile__("xgetbv" : "=a"(xlo), "=d"(xhi) : "c"(0));
            if ((xlo & 0x6u) == 0x6u) {
                feats |= GMOT3_CPU_AVX;
                if (fma) feats |= GMOT3_CPU_FMA;
                if (max_leaf >= 7) {
                    __get_cpuid_count(7, 0, &eax, &ebx, &ecx, &edx);
                    if (ebx & (1u << 5)) feats |= GMOT3_CPU_AVX2;
                }
            }
        }
    }
#endif
    return feats;
}

static int cached_cpu_features() {
    static int feats = detect_cpu_features();
    return feats;
}

static inline bool use_avx2() {
    return g_force_scalar.load(std::memory_order_relaxed) == 0 &&
           (cached_cpu_features() & GMOT3_CPU_AVX2) != 0;
}

void build_qmat_zz(float qstep_f, int qmat_id, double Q[64], double Qzz[64]) {
    const double qstep = double(qstep_f);
    for (int u = 0; u < 8; ++u) {
        for (int v = 0; v < 8; ++v) {
            int i = u * 8 + v;
            double s = double(u + v), s2 = double(u * u + v * v);
            double qm = 1.0;
            if (qmat_id == 0)      qm = (u == 0 && v == 0) ? 0.50 : (0.60 + 0.20 * s + 0.035 * s2);
            else if (qmat_id == 1) qm = 0.80 + 0.22 * s + 0.030 * s2;
            else if (qmat_id == 2) qm = 0.70 + 0.12 * s + 0.015 * s2;
            else                   qm = 0.75 + 0.24 * s + 0.040 * s2;
            Q[i] = qstep * qm;
        }
    }
    for (int k = 0; k < 64; ++k) Qzz[k] = Q[ZZ8[k]];
}

// Fast separable 8-point orthonormal DCT-II (even/odd symmetry butterfly: 16 muls/1D transform)
static inline void fwd_dct8_1d(const double x[8], double y[8]) {
    const double s0 = x[0] + x[7], s1 = x[1] + x[6], s2 = x[2] + x[5], s3 = x[3] + x[4];
    const double d0 = x[0] - x[7], d1 = x[1] - x[6], d2 = x[2] - x[5], d3 = x[3] - x[4];
    const double a0 = s0 + s3, a1 = s1 + s2;
    const double b0 = s0 - s3, b1 = s1 - s2;
    y[0] = C0 * (a0 + a1);
    y[4] = C0 * (a0 - a1);
    y[2] = C2 * b0 + C6 * b1;
    y[6] = C6 * b0 - C2 * b1;
    y[1] = C1 * d0 + C3 * d1 + C5 * d2 + C7 * d3;
    y[3] = C3 * d0 - C7 * d1 - C1 * d2 - C5 * d3;
    y[5] = C5 * d0 - C1 * d1 + C7 * d2 + C3 * d3;
    y[7] = C7 * d0 - C5 * d1 + C3 * d2 - C1 * d3;
}

static inline void inv_dct8_1d(const double y[8], double x[8]) {
    const double t0 = C0 * (y[0] + y[4]);
    const double t1 = C0 * (y[0] - y[4]);
    const double t2 = C2 * y[2] + C6 * y[6];
    const double t3 = C6 * y[2] - C2 * y[6];
    const double e0 = t0 + t2, e3 = t0 - t2;
    const double e1 = t1 + t3, e2 = t1 - t3;
    const double o0 = C1 * y[1] + C3 * y[3] + C5 * y[5] + C7 * y[7];
    const double o1 = C3 * y[1] - C7 * y[3] - C1 * y[5] - C5 * y[7];
    const double o2 = C5 * y[1] - C1 * y[3] + C7 * y[5] + C3 * y[7];
    const double o3 = C7 * y[1] - C5 * y[3] + C3 * y[5] - C1 * y[7];
    x[0] = e0 + o0; x[7] = e0 - o0;
    x[1] = e1 + o1; x[6] = e1 - o1;
    x[2] = e2 + o2; x[5] = e2 - o2;
    x[3] = e3 + o3; x[4] = e3 - o3;
}

static inline void fwd_dct8x8_scalar(const double in[64], double out[64]) {
    double tmp[64], col[8], dst[8];
    for (int r = 0; r < 8; ++r) fwd_dct8_1d(in + r * 8, tmp + r * 8);
    for (int c = 0; c < 8; ++c) {
        for (int r = 0; r < 8; ++r) col[r] = tmp[r * 8 + c];
        fwd_dct8_1d(col, dst);
        for (int r = 0; r < 8; ++r) out[r * 8 + c] = dst[r];
    }
}

static inline void inv_dct8x8_scalar(const double in[64], double out[64]) {
    double tmp[64], col[8], dst[8];
    for (int r = 0; r < 8; ++r) inv_dct8_1d(in + r * 8, tmp + r * 8);
    for (int c = 0; c < 8; ++c) {
        for (int r = 0; r < 8; ++r) col[r] = tmp[r * 8 + c];
        inv_dct8_1d(col, dst);
        for (int r = 0; r < 8; ++r) out[r * 8 + c] = dst[r];
    }
}

void deblock_8x8_scalar(double* rec, int h, int w, double qstep) {
    const double thr = std::max(4.0, qstep * 0.55);
    const double thr2 = thr * 0.5;
    const double tc = std::max(1.5, qstep * 0.25);
    if (w >= 16) {
        for (int y = 0; y < h; ++y) {
            double* row = rec + y * w;
            for (int x = 8; x < w; x += 8) {
                double p1 = row[x - 2], p0 = row[x - 1], q0 = row[x], q1 = row[x + 1];
                if (std::abs(q0 - p0) < thr && std::abs(p1 - p0) < thr2 && std::abs(q1 - q0) < thr2) {
                    double d = std::clamp((4.0 * (q0 - p0) + (p1 - q1)) / 12.0, -tc, tc);
                    row[x - 1] = p0 + d;
                    row[x]     = q0 - d;
                    row[x - 2] = p1 + d * 0.35;
                    row[x + 1] = q1 - d * 0.35;
                }
            }
        }
    }
    if (h >= 16) {
        for (int y = 8; y < h; y += 8) {
            double* rp1 = rec + (y - 2) * w;
            double* rp0 = rec + (y - 1) * w;
            double* rq0 = rec + y * w;
            double* rq1 = rec + (y + 1) * w;
            for (int x = 0; x < w; ++x) {
                double p1 = rp1[x], p0 = rp0[x], q0 = rq0[x], q1 = rq1[x];
                if (std::abs(q0 - p0) < thr && std::abs(p1 - p0) < thr2 && std::abs(q1 - q0) < thr2) {
                    double d = std::clamp((4.0 * (q0 - p0) + (p1 - q1)) / 12.0, -tc, tc);
                    rp0[x] = p0 + d;
                    rq0[x] = q0 - d;
                    rp1[x] = p1 + d * 0.35;
                    rq1[x] = q1 - d * 0.35;
                }
            }
        }
    }
}

static inline int quant_rdoq_block(
    const double coeff[64], const double Qzz[64], double lam_scale, double lam,
    int16_t qz[64], double dqzz[64]
) {
    double cum = 0.0, best_val = -1e30;
    int best_pos = 0;
    for (int k = 0; k < 64; ++k) {
        const double c = coeff[ZZ8[k]];
        int64_t qv;
        double dqv;
        if (k == 0) {
            qv = int64_t(std::nearbyint(c / Qzz[0]));
            dqv = double(qv) * Qzz[0];
        } else {
            double av = std::floor(std::abs(c) / Qzz[k] + DZ);
            qv = (c < 0.0) ? -int64_t(av) : int64_t(av);
            dqv = (qv == 0) ? 0.0 : ((double(qv) - (qv > 0 ? CENTROID : -CENTROID)) * Qzz[k]);
        }
        if (qv > 32767) qv = 32767;
        else if (qv < -32768) qv = -32768;
        qz[k] = int16_t(qv);
        dqzz[k] = dqv;
        if (lam_scale > 0.0) {
            double dz = dqv * (2.0 * c - dqv);
            if (k == 0 && dz < 0.0) dz = 0.0;
            int64_t aq = std::abs(qv);
            double bits = (aq == 0) ? 0.55 : ((aq == 1) ? 2.5 : (4.5 + std::log2(double(aq))));
            cum += dz - lam * bits;
            if (cum > best_val) { best_val = cum; best_pos = k; }
        }
    }
    int eob = 64;
    if (lam_scale > 0.0) {
        eob = (best_val < lam * 2.0) ? 0 : (best_pos + 1);
        for (int k = eob; k < 64; ++k) { qz[k] = 0; dqzz[k] = 0.0; }
    }
    return eob;
}

int encode_intra8_scalar(
    const double* plane, int h, int w, float qstep_f, int qmat_id, double lam_scale,
    double* rec_out, uint8_t* modes_out, int16_t* qzz_out
) {
    double Q[64], Qzz[64];
    build_qmat_zz(qstep_f, qmat_id, Q, Qzz);
    const double lam = lam_scale * Qzz[1] * Qzz[1];
    static constexpr double mode_bias[6] = { 0.93, 0.98, 0.98, 0.96, 1.03, 1.03 };

    const int bh = h / 8, bw = w / 8;
    double blk[64], pred[6][64], res[64], coeff[64], dq[64], rblk[64], dqzz[64];
    double T[8], L[8], TR[16], DDR[17];

    for (int by = 0; by < bh; ++by) {
        const int by8 = by * 8;
        for (int bx = 0; bx < bw; ++bx) {
            const int bx8 = bx * 8;
            for (int y = 0; y < 8; ++y)
                std::memcpy(blk + y * 8, plane + (by8 + y) * w + bx8, 8 * sizeof(double));

            double TL = 0.0, dc = 0.0;
            if (by > 0) {
                const double* tr = rec_out + (by8 - 1) * w;
                for (int i = 0; i < 8; ++i) T[i] = tr[bx8 + i];
                for (int i = 0; i < 8; ++i) {
                    TR[i] = T[i];
                    int x = bx8 + 8 + i; if (x >= w) x = w - 1;
                    TR[8 + i] = tr[x];
                }
            }
            if (bx > 0) {
                for (int i = 0; i < 8; ++i) L[i] = rec_out[(by8 + i) * w + bx8 - 1];
            }
            if (by == 0 && bx == 0) {
                for (int i = 0; i < 8; ++i) T[i] = L[i] = TR[i] = TR[8 + i] = 0.0;
                TL = dc = 0.0;
            } else if (by == 0) {
                double l0 = L[0], s = 0.0;
                for (int i = 0; i < 8; ++i) { T[i] = TR[i] = TR[8 + i] = l0; s += L[i]; }
                TL = l0; dc = s * 0.125;
            } else if (bx == 0) {
                double t0 = T[0], s = 0.0;
                for (int i = 0; i < 8; ++i) { L[i] = t0; s += T[i]; }
                TL = t0; dc = s * 0.125;
            } else {
                TL = rec_out[(by8 - 1) * w + bx8 - 1];
                double s = 0.0;
                for (int i = 0; i < 8; ++i) s += T[i] + L[i];
                dc = s * 0.0625;
            }
            for (int i = 0; i < 8; ++i) DDR[i] = L[7 - i];
            DDR[8] = TL;
            for (int i = 0; i < 8; ++i) DDR[9 + i] = T[i];

            for (int y = 0; y < 8; ++y) {
                for (int x = 0; x < 8; ++x) {
                    int i = y * 8 + x;
                    pred[0][i] = dc;
                    pred[1][i] = T[x];
                    pred[2][i] = L[y];
                    pred[3][i] = ((7 - x) * L[y] + (x + 1) * T[7] + (7 - y) * T[x] + (y + 1) * L[7]) * 0.0625;
                    pred[4][i] = DDR[8 + x - y];
                    pred[5][i] = TR[std::min(x + y + 1, 15)];
                }
            }
            double best_score = 1e30;
            int best_m = 0;
            for (int m = 0; m < 6; ++m) {
                double sad = 0.0;
                const double* pm = pred[m];
                for (int i = 0; i < 64; ++i) sad += std::abs(blk[i] - pm[i]);
                double sc = sad * mode_bias[m];
                if (sc < best_score) { best_score = sc; best_m = m; }
            }
            modes_out[by * bw + bx] = uint8_t(best_m);
            const double* P = pred[best_m];
            for (int i = 0; i < 64; ++i) res[i] = blk[i] - P[i];

            fwd_dct8x8_scalar(res, coeff);
            int16_t* qz = qzz_out + (by * bw + bx) * 64;
            int eob = quant_rdoq_block(coeff, Qzz, lam_scale, lam, qz, dqzz);

            if (eob == 0) {
                for (int y = 0; y < 8; ++y)
                    std::memcpy(rec_out + (by8 + y) * w + bx8, P + y * 8, 8 * sizeof(double));
            } else if (eob == 1) {
                const double dc_val = dqzz[0] * 0.125;
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    const double* pr = P + y * 8;
                    for (int x = 0; x < 8; ++x) dst[x] = pr[x] + dc_val;
                }
            } else {
                std::memset(dq, 0, sizeof(dq));
                for (int k = 0; k < eob; ++k) dq[ZZ8[k]] = dqzz[k];
                inv_dct8x8_scalar(dq, rblk);
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    const double* pr = P + y * 8;
                    const double* rb = rblk + y * 8;
                    for (int x = 0; x < 8; ++x) dst[x] = pr[x] + rb[x];
                }
            }
        }
    }
    deblock_8x8_scalar(rec_out, h, w, double(qstep_f));
    return 0;
}

int encode_resid8_scalar(
    const double* plane, int h, int w, float qstep_f, int qmat_id, double lam_scale,
    double* rec_out, int16_t* qzz_out
) {
    double Q[64], Qzz[64];
    build_qmat_zz(qstep_f, qmat_id, Q, Qzz);
    const double lam = lam_scale * Qzz[1] * Qzz[1];
    const int bh = h / 8, bw = w / 8;
    double blk[64], coeff[64], dq[64], rblk[64], dqzz[64];

    for (int by = 0; by < bh; ++by) {
        const int by8 = by * 8;
        for (int bx = 0; bx < bw; ++bx) {
            const int bx8 = bx * 8;
            for (int y = 0; y < 8; ++y)
                std::memcpy(blk + y * 8, plane + (by8 + y) * w + bx8, 8 * sizeof(double));
            fwd_dct8x8_scalar(blk, coeff);
            int16_t* qz = qzz_out + (by * bw + bx) * 64;
            int eob = quant_rdoq_block(coeff, Qzz, lam_scale, lam, qz, dqzz);
            if (eob == 0) {
                for (int y = 0; y < 8; ++y)
                    std::memset(rec_out + (by8 + y) * w + bx8, 0, 8 * sizeof(double));
            } else if (eob == 1) {
                const double dc_val = dqzz[0] * 0.125;
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    for (int x = 0; x < 8; ++x) dst[x] = dc_val;
                }
            } else {
                std::memset(dq, 0, sizeof(dq));
                for (int k = 0; k < eob; ++k) dq[ZZ8[k]] = dqzz[k];
                inv_dct8x8_scalar(dq, rblk);
                for (int y = 0; y < 8; ++y)
                    std::memcpy(rec_out + (by8 + y) * w + bx8, rblk + y * 8, 8 * sizeof(double));
            }
        }
    }
    deblock_8x8_scalar(rec_out, h, w, double(qstep_f));
    return 0;
}

static inline int reflect_idx(int i, int n) {
    if (n <= 1) return 0;
    while (i < 0 || i >= n) {
        if (i < 0) i = -i - 1;
        if (i >= n) i = 2 * n - 1 - i;
    }
    return i;
}

static void gauss11_sep_scalar(const double* src, double* tmp, double* dst, int h, int w) {
    for (int y = 0; y < h; ++y) {
        const double* row = src + y * w;
        double* out = tmp + y * w;
        int x = 0;
        for (; x < std::min(5, w); ++x) {
            double s = 0.0;
            for (int k = -5; k <= 5; ++k) s += GAUSS11[k + 5] * row[reflect_idx(x + k, w)];
            out[x] = s;
        }
        int x_end = w - 5;
        for (; x < x_end; ++x) {
            out[x] = GAUSS11[0] * row[x - 5] + GAUSS11[1] * row[x - 4] + GAUSS11[2] * row[x - 3]
                   + GAUSS11[3] * row[x - 2] + GAUSS11[4] * row[x - 1] + GAUSS11[5] * row[x]
                   + GAUSS11[6] * row[x + 1] + GAUSS11[7] * row[x + 2] + GAUSS11[8] * row[x + 3]
                   + GAUSS11[9] * row[x + 4] + GAUSS11[10] * row[x + 5];
        }
        for (; x < w; ++x) {
            double s = 0.0;
            for (int k = -5; k <= 5; ++k) s += GAUSS11[k + 5] * row[reflect_idx(x + k, w)];
            out[x] = s;
        }
    }
    for (int y = 0; y < h; ++y) {
        const double* rows[11];
        for (int k = -5; k <= 5; ++k) rows[k + 5] = tmp + reflect_idx(y + k, h) * w;
        double* out = dst + y * w;
        for (int x = 0; x < w; ++x) {
            out[x] = GAUSS11[0] * rows[0][x] + GAUSS11[1] * rows[1][x] + GAUSS11[2] * rows[2][x]
                   + GAUSS11[3] * rows[3][x] + GAUSS11[4] * rows[4][x] + GAUSS11[5] * rows[5][x]
                   + GAUSS11[6] * rows[6][x] + GAUSS11[7] * rows[7][x] + GAUSS11[8] * rows[8][x]
                   + GAUSS11[9] * rows[9][x] + GAUSS11[10] * rows[10][x];
        }
    }
}

int ssim_psnr_plane_scalar(
    const double* ref_p, const double* rec_p, int h, int w,
    double* out_psnr, double* out_ssim
) {
    const int n = h * w;
    if (n <= 0) return -1;
    double mse = 0.0;
    for (int i = 0; i < n; ++i) {
        double d = ref_p[i] - rec_p[i];
        mse += d * d;
    }
    mse /= double(n);
    if (out_psnr) *out_psnr = (mse <= 1e-12) ? 99.0 : (10.0 * std::log10((255.0 * 255.0) / mse));
    if (!out_ssim) return 0;

    std::vector<double> tmp(n), mu1(n), mu2(n), sq(n), s1(n), s2(n), s12(n);
    gauss11_sep_scalar(ref_p, tmp.data(), mu1.data(), h, w);
    gauss11_sep_scalar(rec_p, tmp.data(), mu2.data(), h, w);
    for (int i = 0; i < n; ++i) sq[i] = ref_p[i] * ref_p[i];
    gauss11_sep_scalar(sq.data(), tmp.data(), s1.data(), h, w);
    for (int i = 0; i < n; ++i) sq[i] = rec_p[i] * rec_p[i];
    gauss11_sep_scalar(sq.data(), tmp.data(), s2.data(), h, w);
    for (int i = 0; i < n; ++i) sq[i] = ref_p[i] * rec_p[i];
    gauss11_sep_scalar(sq.data(), tmp.data(), s12.data(), h, w);

    constexpr double C1s = (0.01 * 255.0) * (0.01 * 255.0);
    constexpr double C2s = (0.03 * 255.0) * (0.03 * 255.0);
    double sum_ssim = 0.0;
    for (int i = 0; i < n; ++i) {
        double m1 = mu1[i], m2 = mu2[i];
        double v1 = std::max(0.0, s1[i] - m1 * m1);
        double v2 = std::max(0.0, s2[i] - m2 * m2);
        double v12 = s12[i] - m1 * m2;
        double num = (2.0 * m1 * m2 + C1s) * (2.0 * v12 + C2s);
        double den = (m1 * m1 + m2 * m2 + C1s) * (v1 + v2 + C2s);
        sum_ssim += num / den;
    }
    *out_ssim = sum_ssim / double(n);
    return 0;
}

} // namespace gmot3

extern "C" {

GMOT3_API int gmot3_abi_version(void) {
    return GMOT3_ABI_VERSION;
}

GMOT3_API int gmot3_cpu_features(void) {
    return gmot3::cached_cpu_features();
}

GMOT3_API void gmot3_set_force_scalar(int force_scalar) {
    gmot3::g_force_scalar.store(force_scalar ? 1 : 0, std::memory_order_relaxed);
}

GMOT3_API int gmot3_encode_intra8(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, uint8_t* out_modes, int16_t* out_qzz
) {
    if (!plane || !out_rec || !out_modes || !out_qzz || h <= 0 || w <= 0 ||
        (h & 7) != 0 || (w & 7) != 0 || qmat_id < 0 || qmat_id > 3 || qstep <= 0.0f) {
        return -1;
    }
    if (gmot3::use_avx2()) {
        return gmot3::encode_intra8_avx2(plane, h, w, qstep, qmat_id, lam_scale, out_rec, out_modes, out_qzz);
    }
    return gmot3::encode_intra8_scalar(plane, h, w, qstep, qmat_id, lam_scale, out_rec, out_modes, out_qzz);
}

GMOT3_API int gmot3_encode_resid8(
    const double* plane, int h, int w, float qstep, int qmat_id, double lam_scale,
    double* out_rec, int16_t* out_qzz
) {
    if (!plane || !out_rec || !out_qzz || h <= 0 || w <= 0 ||
        (h & 7) != 0 || (w & 7) != 0 || qmat_id < 0 || qmat_id > 3 || qstep <= 0.0f) {
        return -1;
    }
    if (gmot3::use_avx2()) {
        return gmot3::encode_resid8_avx2(plane, h, w, qstep, qmat_id, lam_scale, out_rec, out_qzz);
    }
    return gmot3::encode_resid8_scalar(plane, h, w, qstep, qmat_id, lam_scale, out_rec, out_qzz);
}

GMOT3_API int gmot3_deblock_8x8(double* plane, int h, int w, float qstep) {
    if (!plane || h <= 0 || w <= 0 || qstep <= 0.0f) return -1;
    gmot3::deblock_8x8_scalar(plane, h, w, double(qstep));
    return 0;
}

GMOT3_API int gmot3_pack_plane(
    const int16_t* qzz, const uint8_t* modes, int bh, int bw, int has_modes,
    uint8_t* out_buf, int out_cap
) {
    if (!qzz || bh <= 0 || bw <= 0 || !out_buf || out_cap < 1) return -1;
    if (has_modes && !modes) return -1;

    const int nb = bh * bw;
    std::vector<uint8_t> active(nb, 0);
    bool any_all = false;
    for (int b = 0; b < nb; ++b) {
        const int16_t* row = qzz + b * 64;
        bool nz = false;
        for (int k = 0; k < 64; ++k) {
            if (row[k] != 0) { nz = true; break; }
        }
        if (nz) { active[b] = 1; any_all = true; }
    }
    if (!any_all && !has_modes) {
        out_buf[0] = 2; // all-zero residual plane
        return 1;
    }

    std::vector<uint8_t> toks;
    toks.reserve(nb * 8);
    std::vector<int16_t> escs;
    escs.reserve(nb);

    for (int b = 0; b < nb; ++b) {
        if (!active[b]) continue;
        const int16_t* row = qzz + b * 64;
        int prev = -1;
        for (int p = 0; p < 64; ++p) {
            int v = row[p];
            if (v == 0) continue;
            int run = p - prev - 1;
            prev = p;
            while (run >= 15) {
                toks.push_back(0xF0);
                run -= 15;
            }
            int av = std::abs(v);
            if (av <= 7) {
                uint8_t code = uint8_t(v > 0 ? (av * 2 - 1) : (av * 2));
                toks.push_back(uint8_t((run << 4) | code));
            } else {
                toks.push_back(uint8_t((run << 4) | 15));
                escs.push_back(int16_t(v));
            }
        }
        if (prev < 63) toks.push_back(0x00);
    }

    int mbytes = has_modes ? ((nb + 1) / 2) : 0;
    int sbytes = (nb + 7) / 8;
    int n_esc = int(escs.size());
    std::vector<uint8_t> ez(n_esc);
    std::vector<int16_t> big_vals;
    for (int i = 0; i < n_esc; ++i) {
        int v = escs[i];
        int z = 2 * (std::abs(v) - 8) + (v < 0 ? 1 : 0);
        if (z >= 255) {
            ez[i] = 255;
            big_vals.push_back(int16_t(v));
        } else {
            ez[i] = uint8_t(z);
        }
    }
    uint8_t ekind = (n_esc == 0) ? 0 : (big_vals.empty() ? 1 : 2);
    int total = 1 + mbytes + sbytes + 4 + int(toks.size()) + 1 + n_esc
              + (ekind == 2 ? (4 + 2 * int(big_vals.size())) : 0);
    if (total > out_cap) return -total;

    int pos = 0;
    out_buf[pos++] = uint8_t(has_modes ? 1 : 0);
    if (has_modes) {
        for (int i = 0; i < nb; i += 2) {
            uint8_t m0 = modes[i] & 15;
            uint8_t m1 = (i + 1 < nb) ? (modes[i + 1] & 15) : 0;
            out_buf[pos++] = uint8_t(m0 | (m1 << 4));
        }
    }
    std::memset(out_buf + pos, 0, sbytes);
    for (int b = 0; b < nb; ++b) {
        if (active[b]) out_buf[pos + (b >> 3)] |= uint8_t(1u << (b & 7));
    }
    pos += sbytes;
    uint32_t tlen = uint32_t(toks.size());
    std::memcpy(out_buf + pos, &tlen, 4); pos += 4;
    if (tlen > 0) {
        std::memcpy(out_buf + pos, toks.data(), tlen);
        pos += int(tlen);
    }
    out_buf[pos++] = ekind;
    if (n_esc > 0) {
        std::memcpy(out_buf + pos, ez.data(), n_esc);
        pos += n_esc;
        if (ekind == 2) {
            uint32_t nbig = uint32_t(big_vals.size());
            std::memcpy(out_buf + pos, &nbig, 4); pos += 4;
            std::memcpy(out_buf + pos, big_vals.data(), 2 * nbig); pos += 2 * int(nbig);
        }
    }
    return pos;
}

GMOT3_API int gmot3_ssim_psnr_plane(
    const double* ref_p, const double* rec_p, int h, int w,
    double* out_psnr, double* out_ssim
) {
    if (!ref_p || !rec_p || h <= 0 || w <= 0) return -1;
    if (gmot3::use_avx2()) {
        return gmot3::ssim_psnr_plane_avx2(ref_p, rec_p, h, w, out_psnr, out_ssim);
    }
    return gmot3::ssim_psnr_plane_scalar(ref_p, rec_p, h, w, out_psnr, out_ssim);
}

GMOT3_API int gmot3_ssim_psnr_rgb(
    const double* ref_rgb, const double* rec_rgb, int h, int w,
    double* out_psnr, double* out_ssim
) {
    if (!ref_rgb || !rec_rgb || h <= 0 || w <= 0) return -1;
    const int n = h * w;
    double mse = 0.0;
    std::vector<double> y0, y1;
    if (out_ssim) { y0.resize(n); y1.resize(n); }
    for (int i = 0; i < n; ++i) {
        double a0 = ref_rgb[3 * i + 0], a1 = rec_rgb[3 * i + 0];
        double c0 = ref_rgb[3 * i + 1], c1 = rec_rgb[3 * i + 1];
        double d0 = ref_rgb[3 * i + 2], d1 = rec_rgb[3 * i + 2];
        double e0 = a0 - a1, e1 = c0 - c1, e2 = d0 - d1;
        mse += e0 * e0 + e1 * e1 + e2 * e2;
        if (out_ssim) {
            y0[i] = 0.299 * a0 + 0.587 * c0 + 0.114 * d0;
            y1[i] = 0.299 * a1 + 0.587 * c1 + 0.114 * d1;
        }
    }
    mse /= double(3 * n);
    if (out_psnr) *out_psnr = (mse <= 1e-12) ? 99.0 : (10.0 * std::log10((255.0 * 255.0) / mse));
    if (out_ssim) {
        gmot3_ssim_psnr_plane(y0.data(), y1.data(), h, w, nullptr, out_ssim);
    }
    return 0;
}

GMOT3_API int gmot3_normal_error(
    const double* ref_rgb, const double* rec_u, const double* rec_v, int h, int w, int full_oct,
    double* out_psnr, double* out_mean_deg
) {
    if (!ref_rgb || !rec_u || !rec_v || h <= 0 || w <= 0) return -1;
    const int n = h * w;
    double mse = 0.0;
    double deg_sum = 0.0;
    constexpr double RAD2DEG = 180.0 / 3.14159265358979323846;
    for (int i = 0; i < n; ++i) {
        double u = std::clamp(rec_u[i] / 127.5, -1.0, 1.0);
        double v = std::clamp(rec_v[i] / 127.5, -1.0, 1.0);
        double ox, oy, nz;
        if (full_oct == 0) {
            ox = 0.5 * (u + v);
            oy = 0.5 * (u - v);
            nz = std::max(1.0 - std::abs(ox) - std::abs(oy), 0.0);
        } else {
            ox = u; oy = v;
            nz = 1.0 - std::abs(ox) - std::abs(oy);
            if (nz < 0.0) {
                double sx = (ox >= 0.0) ? 1.0 : -1.0;
                double sy = (oy >= 0.0) ? 1.0 : -1.0;
                double nox = (1.0 - std::abs(oy)) * sx;
                double noy = (1.0 - std::abs(ox)) * sy;
                ox = nox; oy = noy;
            }
        }
        double invl = 1.0 / std::sqrt(std::max(ox * ox + oy * oy + nz * nz, 1e-12));
        double nx = ox * invl, ny = oy * invl, nzn = nz * invl;
        double rr = (nx + 1.0) * 127.5, rg = (ny + 1.0) * 127.5, rb = (nzn + 1.0) * 127.5;
        double er = rr - ref_rgb[3 * i + 0];
        double eg = rg - ref_rgb[3 * i + 1];
        double eb = rb - ref_rgb[3 * i + 2];
        mse += er * er + eg * eg + eb * eb;

        // Reference unit vector
        double rx = ref_rgb[3 * i + 0] / 127.5 - 1.0;
        double ry = ref_rgb[3 * i + 1] / 127.5 - 1.0;
        double rz = ref_rgb[3 * i + 2] / 127.5 - 1.0;
        double rl = std::sqrt(std::max(rx * rx + ry * ry + rz * rz, 1e-12));
        double dot = std::clamp((rx * nx + ry * ny + rz * nzn) / rl, -1.0, 1.0);
        deg_sum += std::acos(dot) * RAD2DEG;
    }
    mse /= double(3 * n);
    if (out_psnr) *out_psnr = (mse <= 1e-12) ? 99.0 : (10.0 * std::log10((255.0 * 255.0) / mse));
    if (out_mean_deg) *out_mean_deg = deg_sum / double(n);
    return 0;
}

} // extern "C"
