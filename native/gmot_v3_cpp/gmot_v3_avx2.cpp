// GMOT v3 Native C++17 AVX2 Kernels (compiled ONLY this TU with /arch:AVX2, dispatched via CPUID+XGETBV)

#include "gmot_v3_internal.h"

#include <immintrin.h>
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <vector>

namespace gmot3 {

// Transpose 4x4 block of doubles in 4 AVX2 registers
static inline void transpose4x4_pd(__m256d& r0, __m256d& r1, __m256d& r2, __m256d& r3) {
    __m256d t0 = _mm256_unpacklo_pd(r0, r1);
    __m256d t1 = _mm256_unpackhi_pd(r0, r1);
    __m256d t2 = _mm256_unpacklo_pd(r2, r3);
    __m256d t3 = _mm256_unpackhi_pd(r2, r3);
    r0 = _mm256_permute2f128_pd(t0, t2, 0x20);
    r1 = _mm256_permute2f128_pd(t1, t3, 0x20);
    r2 = _mm256_permute2f128_pd(t0, t2, 0x31);
    r3 = _mm256_permute2f128_pd(t1, t3, 0x31);
}

// 1D 8-pt forward DCT on 4 parallel columns stored in r0..r7 (__m256d)
static inline void fwd_dct8_4col_avx2(
    __m256d& r0, __m256d& r1, __m256d& r2, __m256d& r3,
    __m256d& r4, __m256d& r5, __m256d& r6, __m256d& r7
) {
    const __m256d vc0 = _mm256_set1_pd(C0);
    const __m256d vc1 = _mm256_set1_pd(C1);
    const __m256d vc2 = _mm256_set1_pd(C2);
    const __m256d vc3 = _mm256_set1_pd(C3);
    const __m256d vc5 = _mm256_set1_pd(C5);
    const __m256d vc6 = _mm256_set1_pd(C6);
    const __m256d vc7 = _mm256_set1_pd(C7);

    __m256d s0 = _mm256_add_pd(r0, r7), d0 = _mm256_sub_pd(r0, r7);
    __m256d s1 = _mm256_add_pd(r1, r6), d1 = _mm256_sub_pd(r1, r6);
    __m256d s2 = _mm256_add_pd(r2, r5), d2 = _mm256_sub_pd(r2, r5);
    __m256d s3 = _mm256_add_pd(r3, r4), d3 = _mm256_sub_pd(r3, r4);

    __m256d a0 = _mm256_add_pd(s0, s3), a1 = _mm256_add_pd(s1, s2);
    __m256d b0 = _mm256_sub_pd(s0, s3), b1 = _mm256_sub_pd(s1, s2);

    r0 = _mm256_mul_pd(vc0, _mm256_add_pd(a0, a1));
    r4 = _mm256_mul_pd(vc0, _mm256_sub_pd(a0, a1));
    r2 = _mm256_add_pd(_mm256_mul_pd(vc2, b0), _mm256_mul_pd(vc6, b1));
    r6 = _mm256_sub_pd(_mm256_mul_pd(vc6, b0), _mm256_mul_pd(vc2, b1));

    r1 = _mm256_add_pd(_mm256_add_pd(_mm256_mul_pd(vc1, d0), _mm256_mul_pd(vc3, d1)),
                       _mm256_add_pd(_mm256_mul_pd(vc5, d2), _mm256_mul_pd(vc7, d3)));
    r3 = _mm256_sub_pd(_mm256_sub_pd(_mm256_mul_pd(vc3, d0), _mm256_mul_pd(vc7, d1)),
                       _mm256_add_pd(_mm256_mul_pd(vc1, d2), _mm256_mul_pd(vc5, d3)));
    r5 = _mm256_add_pd(_mm256_sub_pd(_mm256_mul_pd(vc5, d0), _mm256_mul_pd(vc1, d1)),
                       _mm256_add_pd(_mm256_mul_pd(vc7, d2), _mm256_mul_pd(vc3, d3)));
    r7 = _mm256_add_pd(_mm256_sub_pd(_mm256_mul_pd(vc7, d0), _mm256_mul_pd(vc5, d1)),
                       _mm256_sub_pd(_mm256_mul_pd(vc3, d2), _mm256_mul_pd(vc1, d3)));
}

// 1D 8-pt inverse DCT on 4 parallel columns stored in r0..r7 (__m256d)
static inline void inv_dct8_4col_avx2(
    __m256d& r0, __m256d& r1, __m256d& r2, __m256d& r3,
    __m256d& r4, __m256d& r5, __m256d& r6, __m256d& r7
) {
    const __m256d vc0 = _mm256_set1_pd(C0);
    const __m256d vc1 = _mm256_set1_pd(C1);
    const __m256d vc2 = _mm256_set1_pd(C2);
    const __m256d vc3 = _mm256_set1_pd(C3);
    const __m256d vc5 = _mm256_set1_pd(C5);
    const __m256d vc6 = _mm256_set1_pd(C6);
    const __m256d vc7 = _mm256_set1_pd(C7);

    __m256d t0 = _mm256_mul_pd(vc0, _mm256_add_pd(r0, r4));
    __m256d t1 = _mm256_mul_pd(vc0, _mm256_sub_pd(r0, r4));
    __m256d t2 = _mm256_add_pd(_mm256_mul_pd(vc2, r2), _mm256_mul_pd(vc6, r6));
    __m256d t3 = _mm256_sub_pd(_mm256_mul_pd(vc6, r2), _mm256_mul_pd(vc2, r6));

    __m256d e0 = _mm256_add_pd(t0, t2), e3 = _mm256_sub_pd(t0, t2);
    __m256d e1 = _mm256_add_pd(t1, t3), e2 = _mm256_sub_pd(t1, t3);

    __m256d o0 = _mm256_add_pd(_mm256_add_pd(_mm256_mul_pd(vc1, r1), _mm256_mul_pd(vc3, r3)),
                               _mm256_add_pd(_mm256_mul_pd(vc5, r5), _mm256_mul_pd(vc7, r7)));
    __m256d o1 = _mm256_sub_pd(_mm256_sub_pd(_mm256_mul_pd(vc3, r1), _mm256_mul_pd(vc7, r3)),
                               _mm256_add_pd(_mm256_mul_pd(vc1, r5), _mm256_mul_pd(vc5, r7)));
    __m256d o2 = _mm256_add_pd(_mm256_sub_pd(_mm256_mul_pd(vc5, r1), _mm256_mul_pd(vc1, r3)),
                               _mm256_add_pd(_mm256_mul_pd(vc7, r5), _mm256_mul_pd(vc3, r7)));
    __m256d o3 = _mm256_add_pd(_mm256_sub_pd(_mm256_mul_pd(vc7, r1), _mm256_mul_pd(vc5, r3)),
                               _mm256_sub_pd(_mm256_mul_pd(vc3, r5), _mm256_mul_pd(vc1, r7)));

    r0 = _mm256_add_pd(e0, o0); r7 = _mm256_sub_pd(e0, o0);
    r1 = _mm256_add_pd(e1, o1); r6 = _mm256_sub_pd(e1, o1);
    r2 = _mm256_add_pd(e2, o2); r5 = _mm256_sub_pd(e2, o2);
    r3 = _mm256_add_pd(e3, o3); r4 = _mm256_sub_pd(e3, o3);
}

static inline void fwd_dct8x8_avx2(const double in[64], double out[64]) {
    // Load left 4 cols & right 4 cols
    __m256d l0 = _mm256_loadu_pd(in +  0), r0 = _mm256_loadu_pd(in +  4);
    __m256d l1 = _mm256_loadu_pd(in +  8), r1 = _mm256_loadu_pd(in + 12);
    __m256d l2 = _mm256_loadu_pd(in + 16), r2 = _mm256_loadu_pd(in + 20);
    __m256d l3 = _mm256_loadu_pd(in + 24), r3 = _mm256_loadu_pd(in + 28);
    __m256d l4 = _mm256_loadu_pd(in + 32), r4 = _mm256_loadu_pd(in + 36);
    __m256d l5 = _mm256_loadu_pd(in + 40), r5 = _mm256_loadu_pd(in + 44);
    __m256d l6 = _mm256_loadu_pd(in + 48), r6 = _mm256_loadu_pd(in + 52);
    __m256d l7 = _mm256_loadu_pd(in + 56), r7 = _mm256_loadu_pd(in + 60);

    // Column pass (all 8 columns)
    fwd_dct8_4col_avx2(l0, l1, l2, l3, l4, l5, l6, l7);
    fwd_dct8_4col_avx2(r0, r1, r2, r3, r4, r5, r6, r7);

    // Transpose 8x8 -> (tl=top-left, tr=top-right, bl=bot-left, br=bot-right)
    transpose4x4_pd(l0, l1, l2, l3);
    transpose4x4_pd(r0, r1, r2, r3);
    transpose4x4_pd(l4, l5, l6, l7);
    transpose4x4_pd(r4, r5, r6, r7);
    // After 4x4 transposes:
    // Top 4 rows of transposed matrix: (l0..l3) on left, (l4..l7) on right
    // Bot 4 rows of transposed matrix: (r0..r3) on left, (r4..r7) on right
    fwd_dct8_4col_avx2(l0, l1, l2, l3, r0, r1, r2, r3);
    fwd_dct8_4col_avx2(l4, l5, l6, l7, r4, r5, r6, r7);

    // Transpose back to row-major
    transpose4x4_pd(l0, l1, l2, l3);
    transpose4x4_pd(l4, l5, l6, l7);
    transpose4x4_pd(r0, r1, r2, r3);
    transpose4x4_pd(r4, r5, r6, r7);

    _mm256_storeu_pd(out +  0, l0); _mm256_storeu_pd(out +  4, r0);
    _mm256_storeu_pd(out +  8, l1); _mm256_storeu_pd(out + 12, r1);
    _mm256_storeu_pd(out + 16, l2); _mm256_storeu_pd(out + 20, r2);
    _mm256_storeu_pd(out + 24, l3); _mm256_storeu_pd(out + 28, r3);
    _mm256_storeu_pd(out + 32, l4); _mm256_storeu_pd(out + 36, r4);
    _mm256_storeu_pd(out + 40, l5); _mm256_storeu_pd(out + 44, r5);
    _mm256_storeu_pd(out + 48, l6); _mm256_storeu_pd(out + 52, r6);
    _mm256_storeu_pd(out + 56, l7); _mm256_storeu_pd(out + 60, r7);
}

static inline void inv_dct8x8_avx2(const double in[64], double out[64]) {
    __m256d l0 = _mm256_loadu_pd(in +  0), r0 = _mm256_loadu_pd(in +  4);
    __m256d l1 = _mm256_loadu_pd(in +  8), r1 = _mm256_loadu_pd(in + 12);
    __m256d l2 = _mm256_loadu_pd(in + 16), r2 = _mm256_loadu_pd(in + 20);
    __m256d l3 = _mm256_loadu_pd(in + 24), r3 = _mm256_loadu_pd(in + 28);
    __m256d l4 = _mm256_loadu_pd(in + 32), r4 = _mm256_loadu_pd(in + 36);
    __m256d l5 = _mm256_loadu_pd(in + 40), r5 = _mm256_loadu_pd(in + 44);
    __m256d l6 = _mm256_loadu_pd(in + 48), r6 = _mm256_loadu_pd(in + 52);
    __m256d l7 = _mm256_loadu_pd(in + 56), r7 = _mm256_loadu_pd(in + 60);

    inv_dct8_4col_avx2(l0, l1, l2, l3, l4, l5, l6, l7);
    inv_dct8_4col_avx2(r0, r1, r2, r3, r4, r5, r6, r7);

    transpose4x4_pd(l0, l1, l2, l3);
    transpose4x4_pd(r0, r1, r2, r3);
    transpose4x4_pd(l4, l5, l6, l7);
    transpose4x4_pd(r4, r5, r6, r7);

    inv_dct8_4col_avx2(l0, l1, l2, l3, r0, r1, r2, r3);
    inv_dct8_4col_avx2(l4, l5, l6, l7, r4, r5, r6, r7);

    transpose4x4_pd(l0, l1, l2, l3);
    transpose4x4_pd(l4, l5, l6, l7);
    transpose4x4_pd(r0, r1, r2, r3);
    transpose4x4_pd(r4, r5, r6, r7);

    _mm256_storeu_pd(out +  0, l0); _mm256_storeu_pd(out +  4, r0);
    _mm256_storeu_pd(out +  8, l1); _mm256_storeu_pd(out + 12, r1);
    _mm256_storeu_pd(out + 16, l2); _mm256_storeu_pd(out + 20, r2);
    _mm256_storeu_pd(out + 24, l3); _mm256_storeu_pd(out + 28, r3);
    _mm256_storeu_pd(out + 32, l4); _mm256_storeu_pd(out + 36, r4);
    _mm256_storeu_pd(out + 40, l5); _mm256_storeu_pd(out + 44, r5);
    _mm256_storeu_pd(out + 48, l6); _mm256_storeu_pd(out + 52, r6);
    _mm256_storeu_pd(out + 56, l7); _mm256_storeu_pd(out + 60, r7);
}

static inline double sad64_avx2(const double a[64], const double b[64]) {
    const __m256d sign_mask = _mm256_set1_pd(-0.0);
    __m256d acc0 = _mm256_setzero_pd(), acc1 = _mm256_setzero_pd();
    for (int i = 0; i < 64; i += 8) {
        __m256d d0 = _mm256_andnot_pd(sign_mask, _mm256_sub_pd(_mm256_loadu_pd(a + i), _mm256_loadu_pd(b + i)));
        __m256d d1 = _mm256_andnot_pd(sign_mask, _mm256_sub_pd(_mm256_loadu_pd(a + i + 4), _mm256_loadu_pd(b + i + 4)));
        acc0 = _mm256_add_pd(acc0, d0);
        acc1 = _mm256_add_pd(acc1, d1);
    }
    acc0 = _mm256_add_pd(acc0, acc1);
    __m128d lo = _mm256_castpd256_pd128(acc0);
    __m128d hi = _mm256_extractf128_pd(acc0, 1);
    __m128d s = _mm_add_pd(lo, hi);
    return _mm_cvtsd_f64(_mm_add_sd(s, _mm_unpackhi_pd(s, s)));
}

static inline int quant_rdoq_block_avx2(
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

int encode_intra8_avx2(
    const double* plane, int h, int w, float qstep_f, int qmat_id, double lam_scale,
    double* rec_out, uint8_t* modes_out, int16_t* qzz_out
) {
    double Q[64], Qzz[64];
    build_qmat_zz(qstep_f, qmat_id, Q, Qzz);
    const double lam = lam_scale * Qzz[1] * Qzz[1];
    static constexpr double mode_bias[6] = { 0.93, 0.98, 0.98, 0.96, 1.03, 1.03 };

    const int bh = h / 8, bw = w / 8;
    alignas(32) double blk[64], pred[6][64], res[64], coeff[64], dq[64], rblk[64], dqzz[64];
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
                double sc = sad64_avx2(blk, pred[m]) * mode_bias[m];
                if (sc < best_score) { best_score = sc; best_m = m; }
            }
            modes_out[by * bw + bx] = uint8_t(best_m);
            const double* P = pred[best_m];
            for (int i = 0; i < 64; i += 4) {
                _mm256_storeu_pd(res + i, _mm256_sub_pd(_mm256_loadu_pd(blk + i), _mm256_loadu_pd(P + i)));
            }

            fwd_dct8x8_avx2(res, coeff);
            int16_t* qz = qzz_out + (by * bw + bx) * 64;
            int eob = quant_rdoq_block_avx2(coeff, Qzz, lam_scale, lam, qz, dqzz);

            if (eob == 0) {
                for (int y = 0; y < 8; ++y)
                    std::memcpy(rec_out + (by8 + y) * w + bx8, P + y * 8, 8 * sizeof(double));
            } else if (eob == 1) {
                const __m256d vdc = _mm256_set1_pd(dqzz[0] * 0.125);
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    const double* pr = P + y * 8;
                    _mm256_storeu_pd(dst,     _mm256_add_pd(_mm256_loadu_pd(pr),     vdc));
                    _mm256_storeu_pd(dst + 4, _mm256_add_pd(_mm256_loadu_pd(pr + 4), vdc));
                }
            } else {
                std::memset(dq, 0, sizeof(dq));
                for (int k = 0; k < eob; ++k) dq[ZZ8[k]] = dqzz[k];
                inv_dct8x8_avx2(dq, rblk);
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    const double* pr = P + y * 8;
                    const double* rb = rblk + y * 8;
                    _mm256_storeu_pd(dst,     _mm256_add_pd(_mm256_loadu_pd(pr),     _mm256_loadu_pd(rb)));
                    _mm256_storeu_pd(dst + 4, _mm256_add_pd(_mm256_loadu_pd(pr + 4), _mm256_loadu_pd(rb + 4)));
                }
            }
        }
    }
    deblock_8x8_scalar(rec_out, h, w, double(qstep_f));
    return 0;
}

int encode_resid8_avx2(
    const double* plane, int h, int w, float qstep_f, int qmat_id, double lam_scale,
    double* rec_out, int16_t* qzz_out
) {
    double Q[64], Qzz[64];
    build_qmat_zz(qstep_f, qmat_id, Q, Qzz);
    const double lam = lam_scale * Qzz[1] * Qzz[1];
    const int bh = h / 8, bw = w / 8;
    alignas(32) double blk[64], coeff[64], dq[64], rblk[64], dqzz[64];

    for (int by = 0; by < bh; ++by) {
        const int by8 = by * 8;
        for (int bx = 0; bx < bw; ++bx) {
            const int bx8 = bx * 8;
            for (int y = 0; y < 8; ++y)
                std::memcpy(blk + y * 8, plane + (by8 + y) * w + bx8, 8 * sizeof(double));
            fwd_dct8x8_avx2(blk, coeff);
            int16_t* qz = qzz_out + (by * bw + bx) * 64;
            int eob = quant_rdoq_block_avx2(coeff, Qzz, lam_scale, lam, qz, dqzz);
            if (eob == 0) {
                for (int y = 0; y < 8; ++y)
                    std::memset(rec_out + (by8 + y) * w + bx8, 0, 8 * sizeof(double));
            } else if (eob == 1) {
                const __m256d vdc = _mm256_set1_pd(dqzz[0] * 0.125);
                for (int y = 0; y < 8; ++y) {
                    double* dst = rec_out + (by8 + y) * w + bx8;
                    _mm256_storeu_pd(dst, vdc);
                    _mm256_storeu_pd(dst + 4, vdc);
                }
            } else {
                std::memset(dq, 0, sizeof(dq));
                for (int k = 0; k < eob; ++k) dq[ZZ8[k]] = dqzz[k];
                inv_dct8x8_avx2(dq, rblk);
                for (int y = 0; y < 8; ++y)
                    std::memcpy(rec_out + (by8 + y) * w + bx8, rblk + y * 8, 8 * sizeof(double));
            }
        }
    }
    deblock_8x8_scalar(rec_out, h, w, double(qstep_f));
    return 0;
}

static inline int reflect_idx_avx(int i, int n) {
    if (n <= 1) return 0;
    while (i < 0 || i >= n) {
        if (i < 0) i = -i - 1;
        if (i >= n) i = 2 * n - 1 - i;
    }
    return i;
}

static void gauss11_sep_avx2(const double* src, double* tmp, double* dst, int h, int w) {
    __m256d vg[11];
    for (int k = 0; k < 11; ++k) vg[k] = _mm256_set1_pd(GAUSS11[k]);

    for (int y = 0; y < h; ++y) {
        const double* row = src + y * w;
        double* out = tmp + y * w;
        int x = 0;
        for (; x < std::min(5, w); ++x) {
            double s = 0.0;
            for (int k = -5; k <= 5; ++k) s += GAUSS11[k + 5] * row[reflect_idx_avx(x + k, w)];
            out[x] = s;
        }
        int x_vec = w - 9;
        for (; x <= x_vec; x += 4) {
            __m256d acc = _mm256_mul_pd(vg[0], _mm256_loadu_pd(row + x - 5));
            for (int k = 1; k < 11; ++k) {
                acc = _mm256_add_pd(acc, _mm256_mul_pd(vg[k], _mm256_loadu_pd(row + x + k - 5)));
            }
            _mm256_storeu_pd(out + x, acc);
        }
        for (; x < w; ++x) {
            double s = 0.0;
            for (int k = -5; k <= 5; ++k) s += GAUSS11[k + 5] * row[reflect_idx_avx(x + k, w)];
            out[x] = s;
        }
    }
    for (int y = 0; y < h; ++y) {
        const double* rows[11];
        for (int k = -5; k <= 5; ++k) rows[k + 5] = tmp + reflect_idx_avx(y + k, h) * w;
        double* out = dst + y * w;
        int x = 0;
        for (; x <= w - 4; x += 4) {
            __m256d acc = _mm256_mul_pd(vg[0], _mm256_loadu_pd(rows[0] + x));
            for (int k = 1; k < 11; ++k) {
                acc = _mm256_add_pd(acc, _mm256_mul_pd(vg[k], _mm256_loadu_pd(rows[k] + x)));
            }
            _mm256_storeu_pd(out + x, acc);
        }
        for (; x < w; ++x) {
            double s = 0.0;
            for (int k = 0; k < 11; ++k) s += GAUSS11[k] * rows[k][x];
            out[x] = s;
        }
    }
}

int ssim_psnr_plane_avx2(
    const double* ref_p, const double* rec_p, int h, int w,
    double* out_psnr, double* out_ssim
) {
    const int n = h * w;
    if (n <= 0) return -1;
    __m256d vmse = _mm256_setzero_pd();
    int i = 0;
    for (; i <= n - 4; i += 4) {
        __m256d d = _mm256_sub_pd(_mm256_loadu_pd(ref_p + i), _mm256_loadu_pd(rec_p + i));
        vmse = _mm256_add_pd(vmse, _mm256_mul_pd(d, d));
    }
    __m128d lo = _mm256_castpd256_pd128(vmse);
    __m128d hi = _mm256_extractf128_pd(vmse, 1);
    __m128d sv = _mm_add_pd(lo, hi);
    double mse = _mm_cvtsd_f64(_mm_add_sd(sv, _mm_unpackhi_pd(sv, sv)));
    for (; i < n; ++i) {
        double d = ref_p[i] - rec_p[i];
        mse += d * d;
    }
    mse /= double(n);
    if (out_psnr) *out_psnr = (mse <= 1e-12) ? 99.0 : (10.0 * std::log10((255.0 * 255.0) / mse));
    if (!out_ssim) return 0;

    std::vector<double> tmp(n), mu1(n), mu2(n), sq(n), s1(n), s2(n), s12(n);
    gauss11_sep_avx2(ref_p, tmp.data(), mu1.data(), h, w);
    gauss11_sep_avx2(rec_p, tmp.data(), mu2.data(), h, w);
    for (int k = 0; k < n; ++k) sq[k] = ref_p[k] * ref_p[k];
    gauss11_sep_avx2(sq.data(), tmp.data(), s1.data(), h, w);
    for (int k = 0; k < n; ++k) sq[k] = rec_p[k] * rec_p[k];
    gauss11_sep_avx2(sq.data(), tmp.data(), s2.data(), h, w);
    for (int k = 0; k < n; ++k) sq[k] = ref_p[k] * rec_p[k];
    gauss11_sep_avx2(sq.data(), tmp.data(), s12.data(), h, w);

    constexpr double C1s = (0.01 * 255.0) * (0.01 * 255.0);
    constexpr double C2s = (0.03 * 255.0) * (0.03 * 255.0);
    const __m256d vc1 = _mm256_set1_pd(C1s);
    const __m256d vc2 = _mm256_set1_pd(C2s);
    const __m256d vtwo = _mm256_set1_pd(2.0);
    const __m256d vzero = _mm256_setzero_pd();
    __m256d vsum = _mm256_setzero_pd();
    int k = 0;
    for (; k <= n - 4; k += 4) {
        __m256d m1 = _mm256_loadu_pd(mu1.data() + k);
        __m256d m2 = _mm256_loadu_pd(mu2.data() + k);
        __m256d m1sq = _mm256_mul_pd(m1, m1);
        __m256d m2sq = _mm256_mul_pd(m2, m2);
        __m256d m12 = _mm256_mul_pd(m1, m2);
        __m256d v1 = _mm256_max_pd(vzero, _mm256_sub_pd(_mm256_loadu_pd(s1.data() + k), m1sq));
        __m256d v2 = _mm256_max_pd(vzero, _mm256_sub_pd(_mm256_loadu_pd(s2.data() + k), m2sq));
        __m256d v12 = _mm256_sub_pd(_mm256_loadu_pd(s12.data() + k), m12);
        __m256d num = _mm256_mul_pd(_mm256_add_pd(_mm256_mul_pd(vtwo, m12), vc1),
                                    _mm256_add_pd(_mm256_mul_pd(vtwo, v12), vc2));
        __m256d den = _mm256_mul_pd(_mm256_add_pd(_mm256_add_pd(m1sq, m2sq), vc1),
                                    _mm256_add_pd(_mm256_add_pd(v1, v2), vc2));
        vsum = _mm256_add_pd(vsum, _mm256_div_pd(num, den));
    }
    lo = _mm256_castpd256_pd128(vsum);
    hi = _mm256_extractf128_pd(vsum, 1);
    sv = _mm_add_pd(lo, hi);
    double sum_ssim = _mm_cvtsd_f64(_mm_add_sd(sv, _mm_unpackhi_pd(sv, sv)));
    for (; k < n; ++k) {
        double m1 = mu1[k], m2 = mu2[k];
        double v1 = std::max(0.0, s1[k] - m1 * m1);
        double v2 = std::max(0.0, s2[k] - m2 * m2);
        double v12 = s12[k] - m1 * m2;
        double num = (2.0 * m1 * m2 + C1s) * (2.0 * v12 + C2s);
        double den = (m1 * m1 + m2 * m2 + C1s) * (v1 + v2 + C2s);
        sum_ssim += num / den;
    }
    *out_ssim = sum_ssim / double(n);
    return 0;
}

} // namespace gmot3
