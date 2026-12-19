// Production C++17 Native Audio Codec Engine for SourceAddonOptimizer (GMOA v2.1 + MS-ADPCM7)
// Static CRT (/O2 /MT), thread-safe (std::call_once read-only tables, zero mutable globals).

#define _USE_MATH_DEFINES
#include "gmoa_native.h"

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <mutex>
#include <vector>

namespace {

constexpr double PI = 3.1415926535897932384626433832795;

// Band modes (2 bits each)
constexpr uint8_t BM_ZERO   = 0;
constexpr uint8_t BM_PNS    = 1;
constexpr uint8_t BM_CODED  = 2;
constexpr uint8_t BM_IS_PAN = 3;

static inline uint16_t rd_u16(const uint8_t* p) {
    return uint16_t(p[0] | (uint16_t(p[1]) << 8));
}
static inline uint32_t rd_u32(const uint8_t* p) {
    return uint32_t(p[0]) | (uint32_t(p[1]) << 8) | (uint32_t(p[2]) << 16) | (uint32_t(p[3]) << 24);
}
static inline void wr_u16(std::vector<uint8_t>& b, uint16_t v) {
    b.push_back(uint8_t(v & 0xFF));
    b.push_back(uint8_t((v >> 8) & 0xFF));
}
static inline void wr_u32(std::vector<uint8_t>& b, uint32_t v) {
    b.push_back(uint8_t(v & 0xFF));
    b.push_back(uint8_t((v >> 8) & 0xFF));
    b.push_back(uint8_t((v >> 16) & 0xFF));
    b.push_back(uint8_t((v >> 24) & 0xFF));
}

// ============================================================ Radix-2 FFT & MDCT
static void fft_radix2(std::vector<double>& re, std::vector<double>& im, bool inverse) {
    const int n = int(re.size());
    for (int i = 1, j = 0; i < n; ++i) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) {
            std::swap(re[i], re[j]);
            std::swap(im[i], im[j]);
        }
    }
    const double sign = inverse ? 1.0 : -1.0;
    for (int len = 2; len <= n; len <<= 1) {
        const double ang = sign * 2.0 * PI / len;
        const double wlr = std::cos(ang), wli = std::sin(ang);
        const int half = len >> 1;
        for (int i = 0; i < n; i += len) {
            double wr = 1.0, wi = 0.0;
            for (int k = 0; k < half; ++k) {
                const double ur = re[i + k], ui = im[i + k];
                const double vr = re[i + k + half] * wr - im[i + k + half] * wi;
                const double vi = re[i + k + half] * wi + im[i + k + half] * wr;
                re[i + k] = ur + vr;
                im[i + k] = ui + vi;
                re[i + k + half] = ur - vr;
                im[i + k + half] = ui - vi;
                const double nwr = wr * wlr - wi * wli;
                wi = wr * wli + wi * wlr;
                wr = nwr;
            }
        }
    }
}

struct MdctEngine {
    int N = 0, M = 0;
    std::vector<double> tw_re, tw_im, win;

    void init(int n) {
        N = n;
        M = n / 2;
        tw_re.resize(M);
        tw_im.resize(M);
        for (int p = 0; p < M; ++p) {
            const double a = PI * (p + 0.125) / double(N);
            tw_re[p] = std::cos(a);
            tw_im[p] = std::sin(a);
        }
        win.resize(2 * N);
        for (int i = 0; i < 2 * N; ++i) {
            const double s = std::sin(PI * (i + 0.5) / double(2 * N));
            win[i] = std::sin(0.5 * PI * s * s);
        }
    }

    void dct4(const double* in, double* out) const {
        std::vector<double> re(M), im(M);
        for (int p = 0; p < M; ++p) {
            const double a = in[2 * p], b = -in[N - 1 - 2 * p];
            re[p] = a * tw_re[p] - b * tw_im[p];
            im[p] = a * tw_im[p] + b * tw_re[p];
        }
        fft_radix2(re, im, true);
        for (int q = 0; q < M; ++q) {
            out[2 * q] = re[q] * tw_re[q] - im[q] * tw_im[q];
            out[N - 1 - 2 * q] = re[q] * tw_im[q] + im[q] * tw_re[q];
        }
    }

    void mdct(const double* xw, double* X) const {
        std::vector<double> u(N);
        for (int m = 0; m < M; ++m) u[m] = -xw[3 * M - 1 - m] - xw[3 * M + m];
        for (int m = M; m < N; ++m) u[m] = xw[m - M] - xw[3 * M - 1 - m];
        dct4(u.data(), X);
    }

    void imdct(const double* X, double* y) const {
        std::vector<double> c4(N);
        dct4(X, c4.data());
        const double sc = 2.0 / double(N);
        for (int n = 0; n < M; ++n) y[n] = sc * c4[n + M];
        for (int n = M; n < 3 * M; ++n) y[n] = -sc * c4[3 * M - 1 - n];
        for (int n = 3 * M; n < 2 * N; ++n) y[n] = -sc * c4[n - 3 * M];
    }
};

static std::vector<double> make_window(int N, bool ls, bool rs) {
    const int S = N / 4, pad = (N - S) / 2;
    std::vector<double> w(2 * N, 0.0);
    auto vwin = [](int i, int L) {
        const double s = std::sin(PI * (i + 0.5) / double(L));
        return std::sin(0.5 * PI * s * s);
    };
    if (!ls) {
        for (int i = 0; i < N; ++i) w[i] = vwin(i, 2 * N);
    } else {
        for (int i = 0; i < S; ++i) w[pad + i] = vwin(i, 2 * S);
        for (int i = pad + S; i < N; ++i) w[i] = 1.0;
    }
    if (!rs) {
        for (int i = 0; i < N; ++i) w[N + i] = vwin(N + i, 2 * N);
    } else {
        for (int i = 0; i < pad; ++i) w[N + i] = 1.0;
        for (int i = 0; i < S; ++i) w[N + pad + i] = vwin(S + i, 2 * S);
    }
    return w;
}

// ============================================================ Resamplers
static std::vector<float> resample_decimate(const std::vector<float>& in, int ch, int factor) {
    if (factor == 1) return in;
    const int frames = int(in.size()) / ch;
    const int out_frames = std::max(1, (frames + factor / 2) / factor);
    const int half = 24 * factor;
    std::vector<double> h(2 * half + 1);
    const double fc = 0.455 / factor;
    double sum = 0.0;
    for (int i = -half; i <= half; ++i) {
        const double sinc = (i == 0) ? 2.0 * fc : std::sin(2.0 * PI * fc * i) / (PI * i);
        h[i + half] = sinc * (0.54 + 0.46 * std::cos(PI * i / double(half)));
        sum += h[i + half];
    }
    for (double& v : h) v /= sum;
    std::vector<float> out(size_t(out_frames) * ch, 0.0f);
    for (int f = 0; f < out_frames; ++f) {
        const int ctr = f * factor;
        for (int c = 0; c < ch; ++c) {
            double acc = 0.0;
            for (int k = -half; k <= half; ++k) {
                const int idx = std::max(0, std::min(frames - 1, ctr + k));
                acc += in[size_t(idx) * ch + c] * h[k + half];
            }
            out[size_t(f) * ch + c] = float(acc);
        }
    }
    return out;
}

static std::vector<float> resample_upsample(const std::vector<float>& in, int ch, int factor, int target_frames) {
    if (factor == 1) {
        if (int(in.size()) == target_frames * ch) return in;
        std::vector<float> out(size_t(target_frames) * ch, 0.0f);
        const size_t ncopy = std::min(out.size(), in.size());
        if (ncopy) std::memcpy(out.data(), in.data(), ncopy * sizeof(float));
        return out;
    }
    const int frames = int(in.size()) / ch;
    const int half = 24;
    std::vector<std::vector<double>> poly(factor, std::vector<double>(2 * half + 1));
    const double fc = 0.475;
    for (int ph = 0; ph < factor; ++ph) {
        const double frac = double(ph) / double(factor);
        double sum = 0.0;
        for (int k = -half; k <= half; ++k) {
            const double x = double(k) - frac;
            const double sinc = (std::abs(x) < 1e-12) ? 2.0 * fc : std::sin(2.0 * PI * fc * x) / (PI * x);
            poly[ph][k + half] = sinc * (0.54 + 0.46 * std::cos(PI * x / double(half + 1)));
            sum += poly[ph][k + half];
        }
        for (double& v : poly[ph]) v /= sum;
    }
    std::vector<float> out(size_t(target_frames) * ch, 0.0f);
    for (int f = 0; f < target_frames; ++f) {
        const int base = f / factor, ph = f % factor;
        const auto& tap = poly[ph];
        for (int c = 0; c < ch; ++c) {
            double acc = 0.0;
            for (int k = -half; k <= half; ++k) {
                const int idx = std::max(0, std::min(frames - 1, base + k));
                acc += in[size_t(idx) * ch + c] * tap[k + half];
            }
            out[size_t(f) * ch + c] = float(acc);
        }
    }
    return out;
}

// ============================================================ Fast Exact PEAQ-like EarModel
struct EarModel {
    int fs = 44100, n = 2048, hop = 1024, nb = 0;
    double res = 0.25, scale = 0.0;
    std::vector<double> win, ear_w, fc, pthres, gm, alpha, bs;
    std::vector<std::vector<double>> group, low_sp, low_sp_04;
    std::vector<int> grp_lo, grp_hi;

    void init(int fs_, int n_, double res_) {
        fs = fs_; n = n_; hop = n_ / 2; res = res_;
        win.resize(n);
        for (int i = 0; i < n; ++i) win[i] = 0.5 - 0.5 * std::cos(2.0 * PI * i / (n - 1));
        scale = std::pow(10.0, 92.0 / 20.0) / (n / 4.0);
        const int nbins = n / 2 + 1;
        ear_w.resize(nbins);
        const double df = double(fs) / n;
        for (int b = 0; b < nbins; ++b) {
            const double f = std::max(b * df, 1.0) / 1000.0;
            const double wdb = -0.6 * 3.64 * std::pow(f, -0.8)
                             + 6.5 * std::exp(-0.6 * (f - 3.3) * (f - 3.3))
                             - 1e-3 * std::pow(f, 3.6);
            ear_w[b] = std::pow(10.0, wdb / 20.0);
        }
        auto bark = [](double hz) { return 7.0 * std::asinh(hz / 650.0); };
        auto hz = [](double z) { return 650.0 * std::sinh(z / 7.0); };
        const double zl = bark(80.0), zu = bark(std::min(18000.0, fs / 2.0));
        nb = int(std::ceil((zu - zl) / res));
        fc.resize(nb); pthres.resize(nb); gm.resize(nb); alpha.resize(nb);
        group.assign(nb, std::vector<double>(nbins, 0.0));
        grp_lo.assign(nb, nbins); grp_hi.assign(nb, 0);
        for (int i = 0; i < nb; ++i) {
            const double lo = hz(zl + res * i), hi = hz(std::min(zl + res * (i + 1), zu));
            fc[i] = hz(std::min(zl + res * (i + 0.5), zu));
            for (int b = 0; b < nbins; ++b) {
                const double elo = (b - 0.5) * df, ehi = elo + df;
                const double ov = std::min(hi, ehi) - std::max(lo, elo);
                if (ov > 0.0) {
                    group[i][b] = ov / df;
                    grp_lo[i] = std::min(grp_lo[i], b);
                    grp_hi[i] = std::max(grp_hi[i], b + 1);
                }
            }
            pthres[i] = std::pow(10.0, 0.4 * 0.364 * std::pow(fc[i] / 1000.0, -0.8)) * (res / 0.25);
            const double mdb = (i <= int(12.0 / res)) ? 3.0 : 0.25 * i * res;
            gm[i] = std::pow(10.0, -mdb / 10.0);
            const double tau = 0.008 + (100.0 / fc[i]) * (0.030 - 0.008);
            alpha[i] = std::exp(-double(hop) / (fs * tau));
        }
        low_sp.assign(nb, std::vector<double>(nb, 0.0));
        low_sp_04.assign(nb, std::vector<double>(nb, 0.0));
        for (int i = 0; i < nb; ++i) {
            for (int j = i + 1; j < nb; ++j) {
                const double d = (i - j) * res;
                low_sp[i][j] = std::pow(10.0, 27.0 * d / 10.0);
                low_sp_04[i][j] = std::pow(low_sp[i][j], 0.4);
            }
        }
        std::vector<double> ones(nb, 1.0);
        bs = spread_frame(ones);
    }

    std::vector<double> spread_frame(const std::vector<double>& pp) const {
        static constexpr double LN10_OVER_10 = 0.23025850929940457;
        std::vector<double> acc(nb, 0.0);
        for (int j = 0; j < nb; ++j) {
            const double ldb = 10.0 * std::log10(std::max(pp[j], 1e-30));
            const double su = -24.0 - 230.0 / fc[j] + 0.2 * ldb;
            const double step = std::exp(res * LN10_OVER_10 * su);
            double nrm = 0.0;
            for (int i = 0; i < j; ++i) nrm += low_sp[i][j];
            double v = 1.0;
            for (int i = j; i < nb; ++i) { nrm += v; v *= step; }
            const double p04 = std::pow(pp[j] / std::max(nrm, 1e-30), 0.4);
            const double step04 = std::pow(step, 0.4);
            for (int i = 0; i < j; ++i) acc[i] += p04 * low_sp_04[i][j];
            double v04 = p04;
            for (int i = j; i < nb; ++i) { acc[i] += v04; v04 *= step04; }
        }
        std::vector<double> out(nb);
        for (int i = 0; i < nb; ++i) out[i] = std::pow(acc[i], 2.5);
        return out;
    }

    std::vector<std::vector<double>> spectrum(const std::vector<double>& x) const {
        const int len = int(x.size()), pad_len = std::max(len, n), count = 1 + (pad_len - n) / hop;
        std::vector<std::vector<double>> out(count, std::vector<double>(n / 2 + 1));
        std::vector<double> re(n), im(n);
        for (int t = 0; t < count; ++t) {
            const int st = t * hop;
            for (int i = 0; i < n; ++i) {
                re[i] = (st + i < len ? x[st + i] : 0.0) * win[i];
                im[i] = 0.0;
            }
            fft_radix2(re, im, false);
            for (int b = 0; b <= n / 2; ++b) out[t][b] = std::hypot(re[b], im[b]) * scale * ear_w[b];
        }
        return out;
    }

    std::vector<std::vector<double>> mask(const std::vector<std::vector<double>>& mags) const {
        const int T = int(mags.size());
        std::vector<std::vector<double>> sm(T, std::vector<double>(nb));
        std::vector<double> prev(nb, 0.0), pp(nb);
        for (int t = 0; t < T; ++t) {
            const auto& mag = mags[t];
            for (int i = 0; i < nb; ++i) {
                double e = 0.0;
                const auto& g = group[i];
                for (int b = grp_lo[i]; b < grp_hi[i]; ++b) e += mag[b] * mag[b] * g[b];
                pp[i] = std::max(e, 1e-12) + pthres[i];
            }
            auto es = spread_frame(pp);
            for (int i = 0; i < nb; ++i) {
                es[i] /= bs[i];
                prev[i] = alpha[i] * prev[i] + (1.0 - alpha[i]) * es[i];
                sm[t][i] = gm[i] * std::max(prev[i], es[i]);
            }
        }
        return sm;
    }

    void eval_nmr(const std::vector<float>& ref, const std::vector<float>& cand, int ch,
                  double& avg_db, double& p95_db) const {
        const int frames = int(ref.size()) / ch, cframes = int(cand.size()) / ch;
        std::vector<double> fr;
        for (int c = 0; c < ch; ++c) {
            std::vector<double> xr(frames), xc(frames, 0.0);
            for (int i = 0; i < frames; ++i) {
                xr[i] = ref[size_t(i) * ch + c];
                if (i < cframes) xc[i] = cand[size_t(i) * ch + c];
            }
            auto mr = spectrum(xr), mc = spectrum(xc);
            auto mk = mask(mr);
            const int T = int(mr.size());
            if (c == 0) fr.assign(T, 0.0);
            for (int t = 0; t < T; ++t) {
                double sr_acc = 0.0;
                for (int i = 0; i < nb; ++i) {
                    double ne = 0.0;
                    const auto& g = group[i];
                    for (int b = grp_lo[i]; b < grp_hi[i]; ++b) {
                        const double d = mr[t][b] - mc[t][b];
                        ne += d * d * g[b];
                    }
                    sr_acc += ne / mk[t][i];
                }
                fr[t] += (sr_acc / nb) / ch;
            }
        }
        double mean_r = 0.0;
        for (double v : fr) mean_r += v;
        mean_r /= std::max(1, int(fr.size()));
        std::sort(fr.begin(), fr.end());
        const double p95_r = fr.empty() ? 0.0 : fr[std::min(int(fr.size()) - 1, int(0.95 * (fr.size() - 1)))];
        avg_db = 10.0 * std::log10(std::max(mean_r, 1e-12));
        p95_db = 10.0 * std::log10(std::max(p95_r, 1e-12));
    }
};

static void eval_product_metrics(const std::vector<float>& ref, const std::vector<float>& cand, int ch,
                                 double& sdr_db, double& segsnr_db, double& lsd_val) {
    const size_t n = ref.size();
    double sig = 0.0, err = 0.0;
    for (size_t i = 0; i < n; ++i) {
        const double r = ref[i], c = (i < cand.size()) ? cand[i] : 0.0, d = r - c;
        sig += r * r;
        err += d * d;
    }
    sdr_db = 10.0 * std::log10((sig + 1e-30) / (err + 1e-30));
    const int frames = int(n) / ch;
    double seg_sum = 0.0;
    int seg_cnt = 0;
    for (int s = 0; s < frames; s += 2048) {
        const int e = std::min(frames, s + 2048);
        double ss = 0.0, ee = 0.0;
        for (int i = s * ch; i < e * ch; ++i) {
            const double r = ref[i], c = (i < int(cand.size())) ? cand[i] : 0.0, d = r - c;
            ss += r * r;
            ee += d * d;
        }
        if (ss < 1e-10) continue;
        seg_sum += std::max(-10.0, std::min(60.0, 10.0 * std::log10((ss + 1e-30) / (ee + 1e-30))));
        seg_cnt++;
    }
    segsnr_db = seg_cnt ? seg_sum / seg_cnt : sdr_db;
    int sz = 1;
    while (sz * 2 <= std::min(2048, frames)) sz *= 2;
    if (sz < 64) { lsd_val = 0.0; return; }
    const int count = std::min(32, std::max(1, frames / sz)), last = std::max(0, frames - sz);
    std::vector<double> hann(sz);
    for (int i = 0; i < sz; ++i) hann[i] = 0.5 - 0.5 * std::cos(2.0 * PI * i / (sz - 1));
    double lsd_sum = 0.0;
    int lsd_cnt = 0;
    std::vector<double> ra(sz), ia(sz), rb(sz), ib(sz);
    for (int o = 0; o < count; ++o) {
        const int st = (count == 1) ? 0 : int(std::llround(double(o) * last / (count - 1)));
        double sq = 0.0;
        int kept = 0;
        for (int c = 0; c < ch; ++c) {
            for (int i = 0; i < sz; ++i) {
                const int idx = (st + i) * ch + c;
                ra[i] = ref[idx] * hann[i];
                ia[i] = 0.0;
                rb[i] = (idx < int(cand.size()) ? cand[idx] : 0.0) * hann[i];
                ib[i] = 0.0;
            }
            fft_radix2(ra, ia, false);
            fft_radix2(rb, ib, false);
            std::vector<double> adb(sz / 2 + 1), bdb(sz / 2 + 1);
            double amax = -1e9;
            for (int b = 0; b <= sz / 2; ++b) {
                adb[b] = 20.0 * std::log10(std::max(1e-7, std::hypot(ra[b], ia[b]) / sz));
                bdb[b] = 20.0 * std::log10(std::max(1e-7, std::hypot(rb[b], ib[b]) / sz));
                if (adb[b] > amax) amax = adb[b];
            }
            for (int b = 0; b <= sz / 2; ++b) {
                if (adb[b] >= amax - 60.0) {
                    const double d = adb[b] - bdb[b];
                    sq += d * d;
                    kept++;
                }
            }
        }
        if (kept > 0) { lsd_sum += std::sqrt(sq / kept); lsd_cnt++; }
    }
    lsd_val = lsd_cnt ? lsd_sum / lsd_cnt : 0.0;
}

// ============================================================ Thread-safe Immutable Global Tables
struct GlobalTables {
    double POW43[256];
    double STEP_LUT[256];
    EarModel ear_l;
    EarModel ear_s;
};

static const GlobalTables& get_tables() {
    static std::once_flag once;
    static GlobalTables g;
    std::call_once(once, []() {
        for (int i = 0; i < 256; ++i) {
            g.POW43[i] = std::pow(double(i), 4.0 / 3.0);
            g.STEP_LUT[i] = std::pow(2.0, double(i - 128) / 6.0);
        }
        g.ear_l.init(44100, 2048, 0.25);
        g.ear_s.init(44100, 256, 1.0);
    });
    return g;
}

static inline double step_of(const GlobalTables& g, int8_t sf) {
    return g.STEP_LUT[int(sf) + 128];
}
static inline double dequant_34(const GlobalTables& g, int q, double step) {
    if (q == 0) return 0.0;
    const int a = q < 0 ? -q : q;
    const double m = (a < 256) ? g.POW43[a] : std::pow(double(a), 4.0 / 3.0);
    return (q < 0 ? -m : m) * step;
}
static inline int quant_34(double val, double step, double dz) {
    const double a = std::abs(val) / step;
    if (a <= 1e-12) return 0;
    int q = int(std::floor(std::pow(a, 0.75) + dz));
    if (q > 8191) q = 8191;
    return val < 0.0 ? -q : q;
}
static inline uint32_t lcg_next(uint32_t& st) {
    st = uint32_t(uint64_t(1664525ULL) * st + 1013904223ULL);
    return st;
}

static std::vector<int> make_sfb_edges(int N, int sr) {
    const double df = double(sr) / (2.0 * N);
    auto bark = [](double hz) { return 7.0 * std::asinh(hz / 650.0); };
    std::vector<int> edges = {0};
    int cur = 0;
    const double step_bark = (N >= 512) ? 0.85 : (N >= 256 ? 1.1 : 1.8);
    while (cur < N) {
        const double b0 = bark(cur * df);
        int nxt = cur + std::max(2, (N >= 512 ? 4 : 2));
        while (nxt < N && bark(nxt * df) - b0 < step_bark) nxt++;
        if (N - nxt < 4) nxt = N;
        edges.push_back(nxt);
        cur = nxt;
    }
    return edges;
}

struct BandDecision {
    std::vector<uint8_t> mode;
    std::vector<int8_t> param;
};

static void analyze_bands(const GlobalTables& g, const double* X, const double* X_mid_rec, const uint8_t* mid_modes,
                          int N, int sr, const std::vector<int>& edges,
                          bool is_side, const GmoaEncodeOpts& cfg, double q_db,
                          const std::vector<double>* prev_e, std::vector<double>* cur_e_out,
                          const std::vector<double>* mid_mask_spl, std::vector<double>* mask_spl_out,
                          BandDecision& dec) {
    const int nb = int(edges.size()) - 1;
    const double df = double(sr) / (2.0 * N);
    const double norm_e = 1.0 / (double(N) * double(N) * 0.125);
    const double spl_scale = std::pow(10.0, 92.0 / 10.0);
    auto bark = [](double hz) { return 7.0 * std::asinh(hz / 650.0); };

    std::vector<double> band_e(nb), band_fc(nb), band_bark(nb), band_ear_p(nb), band_ath(nb);
    std::vector<double> raw_sum(nb), raw_max(nb), band_sfm(nb);
    for (int b = 0; b < nb; ++b) {
        const int b0 = edges[b], b1 = edges[b + 1], W = b1 - b0;
        const double f = std::max(0.5 * (b0 + b1) * df, 20.0);
        band_fc[b] = f;
        band_bark[b] = bark(f);
        const double fk = f / 1000.0;
        const double wdb = -0.6 * 3.64 * std::pow(fk, -0.8)
                         + 6.5 * std::exp(-0.6 * (fk - 3.3) * (fk - 3.3))
                         - 1e-3 * std::pow(fk, 3.6);
        band_ear_p[b] = std::pow(10.0, wdb / 10.0);
        const double ath_db = 3.64 * std::pow(fk, -0.8)
                            - 6.5 * std::exp(-0.6 * (fk - 3.3) * (fk - 3.3))
                            + 1e-3 * std::pow(fk, 4.0);
        band_ath[b] = std::pow(10.0, (ath_db - 4.0) / 10.0);
        double s = 0.0, mx = 0.0, log_sum = 0.0;
        for (int k = b0; k < b1; ++k) {
            const double p = X[k] * X[k];
            s += p;
            if (p > mx) mx = p;
            log_sum += std::log(p + 1e-24);
        }
        raw_sum[b] = s;
        raw_max[b] = mx;
        const double arith = s / std::max(1, W);
        const double geom = std::exp(log_sum / std::max(1, W));
        band_sfm[b] = (arith > 1e-24) ? (geom / arith) : 0.0;
        band_e[b] = s * norm_e * spl_scale * band_ear_p[b];
    }
    if (cur_e_out) *cur_e_out = band_e;

    std::vector<double> spread(nb, 0.0);
    for (int j = 0; j < nb; ++j) {
        const double pj = band_e[j];
        if (pj <= 1e-12) continue;
        const double ldb = 10.0 * std::log10(pj);
        const double su = std::min(-8.0, -24.0 - 230.0 / band_fc[j] + 0.2 * ldb);
        for (int i = 0; i < nb; ++i) {
            const double dz = band_bark[i] - band_bark[j];
            spread[i] += pj * ((dz < 0.0) ? std::pow(10.0, 27.0 * dz / 10.0) : std::pow(10.0, su * dz / 10.0));
        }
    }
    if (prev_e && int(prev_e->size()) == nb) {
        for (int i = 0; i < nb; ++i) spread[i] = std::max(spread[i], 0.15 * (*prev_e)[i]);
    }

    if (mask_spl_out) mask_spl_out->resize(nb);
    dec.mode.assign(nb, BM_ZERO);
    dec.param.assign(nb, 0);
    const double q_lin = std::pow(10.0, q_db / 10.0);

    for (int b = 0; b < nb; ++b) {
        const int b0 = edges[b], b1 = edges[b + 1], W = b1 - b0;
        const double sfm = band_sfm[b];
        const double tonality = std::max(0.0, std::min(1.0, (0.30 - sfm) / 0.24));
        double smr_db = 10.0 + 11.0 * tonality;
        if (band_fc[b] > 10000.0) smr_db -= 3.0;
        double mask_spl = std::max(spread[b] * std::pow(10.0, -smr_db / 10.0), band_ath[b]);
        if (is_side && mid_mask_spl && int(mid_mask_spl->size()) == nb) {
            mask_spl = std::max(mask_spl, (*mid_mask_spl)[b] * 0.45);
        }
        if (mask_spl_out) (*mask_spl_out)[b] = mask_spl;

        const double allowed_e = (mask_spl * q_lin) / (norm_e * spl_scale * std::max(band_ear_p[b], 1e-12));

        // 1. Completely masked / silent band -> BM_ZERO
        if (raw_sum[b] <= allowed_e * 0.85) {
            dec.mode[b] = BM_ZERO;
            dec.param[b] = 0;
            continue;
        }

        // 2. Side channel in M/S: Intensity Stereo (IS_PAN) only when Mid is BM_CODED & |alpha| <= 0.75
        if (is_side && X_mid_rec && mid_modes && mid_modes[b] == BM_CODED && band_fc[b] >= cfg.is_start_hz) {
            double ms = 0.0, mm = 0.0;
            for (int k = b0; k < b1; ++k) {
                ms += X_mid_rec[k] * X[k];
                mm += X_mid_rec[k] * X_mid_rec[k];
            }
            if (mm > 1e-18) {
                const double alpha = ms / mm;
                if (std::abs(alpha) <= 0.75) {
                    const int pan_q = std::max(-24, std::min(24, int(std::lrint(alpha * 32.0))));
                    const double a_q = pan_q / 32.0;
                    double resid_e = 0.0;
                    for (int k = b0; k < b1; ++k) {
                        const double d = X[k] - a_q * X_mid_rec[k];
                        resid_e += d * d;
                    }
                    if (resid_e <= allowed_e * 1.8 || (band_fc[b] >= 3500.0 && resid_e <= raw_sum[b] * (1.0 - cfg.is_min_corr))) {
                        dec.mode[b] = BM_IS_PAN;
                        dec.param[b] = int8_t(pan_q);
                        continue;
                    }
                }
            }
        }

        // 3. Perceptual Noise Substitution (PNS) gated by SFM
        const double pns_hz = (cfg.pns_start_hz >= 50000.0)
                            ? 99999.0
                            : (is_side ? std::max(1600.0, cfg.pns_start_hz * 0.72) : cfg.pns_start_hz);
        double min_sfm = is_side ? (cfg.pns_min_sfm * 0.80) : cfg.pns_min_sfm;
        if (band_fc[b] >= 6500.0) min_sfm *= 0.80;
        if (band_fc[b] >= 9500.0) min_sfm *= 0.75;
        if (band_fc[b] >= pns_hz && sfm >= min_sfm && W >= 4) {
            const double rms = std::sqrt(raw_sum[b] / W);
            const int sf_rms = std::max(-120, std::min(96, int(std::lrint(6.0 * std::log2(std::max(rms, 1e-7))))));
            dec.mode[b] = BM_PNS;
            dec.param[b] = int8_t(sf_rms);
            continue;
        }

        // 4. Full CODED MDCT band with 3/4-power companding
        const double rms_bin = std::sqrt(raw_sum[b] / W);
        const double target_err_rms = std::sqrt(allowed_e / W);
        double step;
        if (rms_bin > target_err_rms * 2.0) {
            step = std::pow(target_err_rms / (0.36 * std::pow(rms_bin, 0.25)), 4.0 / 3.0);
        } else {
            step = target_err_rms * 2.6;
        }
        const double min_step_peak = std::sqrt(raw_max[b]) / std::pow(4000.0, 4.0 / 3.0);
        step = std::max(step, std::max(min_step_peak, 1e-6));
        const int sf = std::max(-96, std::min(96, int(std::lrint(6.0 * std::log2(step)))));

        const double real_step = step_of(g, int8_t(sf));
        bool any_nz = false;
        for (int k = b0; k < b1; ++k) {
            if (quant_34(X[k], real_step, cfg.deadzone) != 0) {
                any_nz = true;
                break;
            }
        }
        if (!any_nz) {
            if (cfg.pns_start_hz < 50000.0 && raw_sum[b] > allowed_e * 1.5 && band_fc[b] >= 1800.0) {
                const double rms = std::sqrt(raw_sum[b] / W);
                const int sf_rms = std::max(-120, std::min(96, int(std::lrint(6.0 * std::log2(std::max(rms, 1e-7))))));
                dec.mode[b] = BM_PNS;
                dec.param[b] = int8_t(sf_rms);
            } else {
                dec.mode[b] = BM_ZERO;
                dec.param[b] = 0;
            }
        } else {
            dec.mode[b] = BM_CODED;
            dec.param[b] = int8_t(sf);
        }
    }
}

static void write_mag_sign_nibbles(std::vector<uint8_t>& out, const std::vector<int16_t>& vals) {
    std::vector<uint8_t> esc8;
    std::vector<uint16_t> esc16;
    std::vector<uint8_t> signs;
    uint8_t sbyte = 0;
    int sbit = 0;

    const size_t n = vals.size();
    wr_u32(out, uint32_t(n));
    for (size_t i = 0; i < n; i += 2) {
        auto enc4 = [&](int16_t v) -> uint8_t {
            const uint16_t a = uint16_t(v < 0 ? -v : v);
            if (a > 0) {
                if (v < 0) sbyte |= uint8_t(1u << sbit);
                if (++sbit == 8) { signs.push_back(sbyte); sbyte = 0; sbit = 0; }
            }
            if (a <= 14) return uint8_t(a);
            if (a < 255) { esc8.push_back(uint8_t(a)); return 15; }
            esc8.push_back(255);
            esc16.push_back(a);
            return 15;
        };
        const uint8_t lo = enc4(vals[i]);
        const uint8_t hi = (i + 1 < n) ? enc4(vals[i + 1]) : 0;
        out.push_back(uint8_t(lo | (hi << 4)));
    }
    if (sbit > 0) signs.push_back(sbyte);
    wr_u32(out, uint32_t(esc8.size()));
    out.insert(out.end(), esc8.begin(), esc8.end());
    wr_u32(out, uint32_t(esc16.size()));
    for (uint16_t v : esc16) wr_u16(out, v);
    wr_u32(out, uint32_t(signs.size()));
    out.insert(out.end(), signs.begin(), signs.end());
}

static bool read_mag_sign_nibbles(const uint8_t* d, size_t len, size_t& pos, std::vector<int16_t>& vals) {
    if (pos + 4 > len) return false;
    const uint32_t n = rd_u32(d + pos); pos += 4;
    if (n > 100000000u) return false;
    const uint32_t nbytes = (n + 1) / 2;
    if (pos + nbytes > len) return false;
    vals.resize(n);
    std::vector<uint32_t> esc_idx;
    for (uint32_t i = 0; i < nbytes; ++i) {
        const uint8_t pk = d[pos++];
        const uint8_t lo = pk & 0x0F, hi = (pk >> 4) & 0x0F;
        const uint32_t i0 = 2 * i;
        if (lo == 15) { esc_idx.push_back(i0); vals[i0] = 1; } else vals[i0] = lo;
        if (i0 + 1 < n) {
            if (hi == 15) { esc_idx.push_back(i0 + 1); vals[i0 + 1] = 1; } else vals[i0 + 1] = hi;
        }
    }
    if (pos + 4 > len) return false;
    const uint32_t ne8 = rd_u32(d + pos); pos += 4;
    if (ne8 != esc_idx.size() || pos + ne8 > len) return false;
    std::vector<uint32_t> esc16_idx;
    for (uint32_t i = 0; i < ne8; ++i) {
        const uint8_t b = d[pos++];
        const uint32_t idx = esc_idx[i];
        if (b == 255) esc16_idx.push_back(idx);
        else vals[idx] = b;
    }
    if (pos + 4 > len) return false;
    const uint32_t ne16 = rd_u32(d + pos); pos += 4;
    if (ne16 != esc16_idx.size() || pos + size_t(ne16) * 2 > len) return false;
    for (uint32_t i = 0; i < ne16; ++i) {
        const uint16_t a = rd_u16(d + pos); pos += 2;
        vals[esc16_idx[i]] = int16_t(a);
    }
    if (pos + 4 > len) return false;
    const uint32_t nsign = rd_u32(d + pos); pos += 4;
    if (pos + nsign > len) return false;
    const uint8_t* sp = d + pos;
    pos += nsign;
    size_t sidx = 0;
    for (uint32_t i = 0; i < n; ++i) {
        if (vals[i] > 0) {
            if ((sidx >> 3) >= nsign) return false;
            if ((sp[sidx >> 3] >> (sidx & 7)) & 1) vals[i] = -vals[i];
            sidx++;
        }
    }
    return true;
}

static int auto_sample_rate(const std::vector<float>& samples, int frames, int ch, int sr) {
    if (sr <= 11025) return 11025;
    if (sr != 44100 && sr != 22050) return 44100;
    const int sz = 1024;
    if (frames < sz) return sr;
    const int nw = std::min(24, std::max(1, frames / sz));
    std::vector<double> hann(sz), re(sz), im(sz);
    for (int i = 0; i < sz; ++i) hann[i] = 0.5 - 0.5 * std::cos(2.0 * PI * i / (sz - 1));
    double max_e5 = 0.0, max_e10 = 0.0;
    const double df = double(sr) / sz;
    for (int k = 0; k < nw; ++k) {
        const int st = (nw == 1) ? 0 : int(double(k) * (frames - sz) / (nw - 1));
        for (int c = 0; c < ch; ++c) {
            for (int i = 0; i < sz; ++i) {
                re[i] = samples[size_t(st + i) * ch + c] * hann[i];
                im[i] = 0.0;
            }
            fft_radix2(re, im, false);
            double tot = 1e-12, e5 = 0.0, e10 = 0.0;
            for (int b = 0; b <= sz / 2; ++b) {
                const double p = re[b] * re[b] + im[b] * im[b];
                tot += p;
                if (b * df >= 5200.0) e5 += p;
                if (b * df >= 10500.0) e10 += p;
            }
            if (tot > 1e-4) {
                max_e5 = std::max(max_e5, e5 / tot);
                max_e10 = std::max(max_e10, e10 / tot);
            }
        }
    }
    if (max_e5 < 0.0005) return 11025;
    if (sr == 44100 && max_e10 < 0.002) return 22050;
    return sr;
}

struct EncodedBlob {
    std::vector<uint8_t> raw;
    int coded_sr = 44100;
    int out_ch = 1;
    int ch_mode = 0;
    int out_frames = 0;
    int n_frames = 0;
    int n_short = 0;
    uint32_t coded_loop_start = 0;
    int pct_zero = 0, pct_pns = 0, pct_coded = 0, pct_is = 0;
};

static EncodedBlob encode_once(const GlobalTables& g, const std::vector<float>& samples,
                               int orig_frames, int orig_ch, int orig_sr,
                               bool has_loop, uint32_t loop_start, const GmoaEncodeOpts& cfg,
                               bool force_lr = false) {
    EncodedBlob res;
    res.out_ch = orig_ch;

    int target_sr = (cfg.force_sr > 0) ? cfg.force_sr : auto_sample_rate(samples, orig_frames, orig_ch, orig_sr);
    if (target_sr > orig_sr) target_sr = orig_sr;
    const int factor = (orig_sr % target_sr == 0) ? (orig_sr / target_sr) : 1;
    const int sr = orig_sr / factor;
    res.coded_sr = sr;

    auto work = resample_decimate(samples, orig_ch, factor);
    const int frames = int(work.size()) / orig_ch;
    res.out_frames = frames;
    uint32_t coded_ls = has_loop ? uint32_t(loop_start / uint32_t(factor)) : 0u;
    if (has_loop && coded_ls >= uint32_t(frames)) coded_ls = 0u;
    res.coded_loop_start = coded_ls;

    // Channel mode detection
    int ch_mode = 0;
    std::vector<std::vector<double>> ch_sig;
    if (orig_ch == 1) {
        ch_mode = 0;
        ch_sig.assign(1, std::vector<double>(frames));
        for (int i = 0; i < frames; ++i) ch_sig[0][i] = work[i];
    } else {
        double lmax = 0, rmax = 0, mid_e = 0, side_e = 0, le = 0, re_e = 0, lr = 0;
        bool severe_imbalance = false;
        const int chk = 2048;
        for (int s = 0; s < frames; s += chk) {
            const int e = std::min(frames, s + chk);
            double cl = 0, cr = 0;
            for (int i = s; i < e; ++i) {
                const double l = work[2 * i], r = work[2 * i + 1];
                cl += l * l; cr += r * r;
            }
            const double mx = std::max(cl, cr), mn = std::min(cl, cr);
            if (mx > 1e-3 * (e - s) && mn < 0.02 * mx) severe_imbalance = true;
        }
        for (int i = 0; i < frames; ++i) {
            const double l = work[2 * i], r = work[2 * i + 1];
            lmax = std::max(lmax, std::abs(l));
            rmax = std::max(rmax, std::abs(r));
            le += l * l; re_e += r * r; lr += l * r;
            const double m = 0.5 * (l + r), s = 0.5 * (l - r);
            mid_e += m * m; side_e += s * s;
        }
        const double sm_db = 10.0 * std::log10((side_e + 1e-24) / (mid_e + 1e-24));
        const double corr = lr / std::max(std::sqrt(le * re_e), 1e-24);
        if (lmax == 0.0 && rmax > 0.0) {
            ch_mode = 3; // RIGHT_ONLY
            ch_sig.assign(1, std::vector<double>(frames));
            for (int i = 0; i < frames; ++i) ch_sig[0][i] = work[2 * i + 1];
        } else if (rmax == 0.0 && lmax > 0.0) {
            ch_mode = 2; // LEFT_ONLY
            ch_sig.assign(1, std::vector<double>(frames));
            for (int i = 0; i < frames; ++i) ch_sig[0][i] = work[2 * i];
        } else if (sm_db <= -40.0) {
            ch_mode = 1; // DUAL_MONO
            ch_sig.assign(1, std::vector<double>(frames));
            for (int i = 0; i < frames; ++i) ch_sig[0][i] = 0.5 * (work[2 * i] + work[2 * i + 1]);
        } else if (!force_lr && !severe_imbalance && corr >= 0.20) {
            ch_mode = 4; // STEREO_MS
            ch_sig.assign(2, std::vector<double>(frames));
            for (int i = 0; i < frames; ++i) {
                ch_sig[0][i] = 0.5 * (work[2 * i] + work[2 * i + 1]);
                ch_sig[1][i] = 0.5 * (work[2 * i] - work[2 * i + 1]);
            }
        } else {
            ch_mode = 5; // STEREO_LR (zero crosstalk for ^ distance-variant stereo!)
            ch_sig.assign(2, std::vector<double>(frames));
            for (int i = 0; i < frames; ++i) {
                ch_sig[0][i] = work[2 * i];
                ch_sig[1][i] = work[2 * i + 1];
            }
        }
    }
    res.ch_mode = ch_mode;
    const int coded_ch = int(ch_sig.size());

    const int N = (sr >= 44100) ? 1024 : (sr >= 22050 ? 512 : 256);
    const int S = N / 4;
    MdctEngine eng_long, eng_short;
    eng_long.init(N);
    eng_short.init(S);

    const bool circular = has_loop && coded_ls == 0 && frames >= N;
    const int n_frames = (frames + N - 1) / N + 1;
    res.n_frames = n_frames;
    const int pad_len = (n_frames + 1) * N;

    std::vector<std::vector<double>> padded(coded_ch, std::vector<double>(pad_len, 0.0));
    for (int c = 0; c < coded_ch; ++c) {
        for (int i = 0; i < pad_len; ++i) {
            const int si = i - N;
            if (si >= 0 && si < frames) padded[c][i] = ch_sig[c][si];
            else if (circular) padded[c][i] = ch_sig[c][((si % frames) + frames) % frames];
        }
    }

    // Transient detection (checks f = 0 sample-0 onsets for non-circular SFX too!)
    std::vector<uint8_t> is_short(n_frames, 0);
    int n_short = 0;
    if (cfg.use_short && n_frames >= 3) {
        const int n_sub = pad_len / S;
        std::vector<double> sub_e(n_sub, 0.0);
        for (int s = 0; s < n_sub; ++s) {
            double e = 0.0;
            const int base = s * S;
            for (int c = 0; c < coded_ch; ++c) {
                for (int i = 2; i < S; ++i) {
                    const double hp = padded[c][base + i] - 2.0 * padded[c][base + i - 1] + padded[c][base + i - 2];
                    e += hp * hp;
                }
            }
            sub_e[s] = e / (S * coded_ch);
        }
        const int f_start = circular ? 1 : 0;
        for (int f = f_start; f < n_frames - 1; ++f) {
            const int s0 = f * 4 + 2;
            for (int k = 0; k < 4; ++k) {
                if (s0 + k >= n_sub) break;
                const double cur = sub_e[s0 + k];
                const double prev = (s0 + k > 0) ? sub_e[s0 + k - 1] : 0.0;
                if (cur > 1e-6 && cur > 10.0 * (prev + 1e-8)) {
                    is_short[f] = 1;
                    n_short++;
                    break;
                }
            }
        }
    }
    res.n_short = n_short;
    const int n_long = n_frames - n_short;

    auto sfb_long = make_sfb_edges(N, sr);
    auto sfb_short = make_sfb_edges(S, sr);
    const int nb_long = int(sfb_long.size()) - 1;
    const int nb_short = int(sfb_short.size()) - 1;

    auto w_ll = make_window(N, false, false), w_ls = make_window(N, false, true);
    auto w_sl = make_window(N, true, false), w_ss = make_window(N, true, true);

    struct ChBlockData {
        std::vector<uint8_t> bmode;
        std::vector<int8_t> param;
    };
    ChBlockData long_data[2], short_data[2];
    std::vector<std::vector<std::vector<int16_t>>> long_fq[2], short_fq[2];
    for (int c = 0; c < coded_ch; ++c) {
        long_data[c].bmode.assign(size_t(n_long) * nb_long, 0);
        long_data[c].param.assign(size_t(n_long) * nb_long, 0);
        long_fq[c].resize(nb_long);
        short_data[c].bmode.assign(size_t(n_short * 4) * nb_short, 0);
        short_data[c].param.assign(size_t(n_short * 4) * nb_short, 0);
        short_fq[c].resize(nb_short);
    }

    std::vector<double> xw(2 * N), X_ch[2], X_mid_rec(N), xws(2 * S), Xs_ch[2], Xs_mid_rec(S);
    X_ch[0].resize(N); X_ch[1].resize(N);
    Xs_ch[0].resize(S); Xs_ch[1].resize(S);
    std::vector<double> prev_e[2], cur_e[2], mid_mask;
    BandDecision dec;
    int cnt_mode[4] = {0, 0, 0, 0};

    int lf = 0, sfi = 0;
    for (int f = 0; f < n_frames; ++f) {
        const int base = f * N;
        if (!is_short[f]) {
            const bool ls = (f > 0 && is_short[f - 1]);
            const bool rs = (f + 1 < n_frames && is_short[f + 1]);
            const auto& win = (!ls && !rs) ? w_ll : (!ls && rs ? w_ls : (ls && !rs ? w_sl : w_ss));
            for (int c = 0; c < coded_ch; ++c) {
                for (int i = 0; i < 2 * N; ++i) xw[i] = padded[c][base + i] * win[i];
                eng_long.mdct(xw.data(), X_ch[c].data());
            }
            for (int c = 0; c < coded_ch; ++c) {
                const bool is_ms_side = (ch_mode == 4 && c == 1);
                const double q_db = cfg.quality_db + (is_ms_side ? 2.0 : 0.0);
                const uint8_t* mid_m_ptr = is_ms_side ? &long_data[0].bmode[size_t(lf) * nb_long] : nullptr;
                analyze_bands(g, X_ch[c].data(), is_ms_side ? X_mid_rec.data() : nullptr, mid_m_ptr,
                              N, sr, sfb_long, is_ms_side, cfg, q_db,
                              prev_e[c].empty() ? nullptr : &prev_e[c], &cur_e[c],
                              is_ms_side ? &mid_mask : nullptr, (ch_mode == 4 && c == 0) ? &mid_mask : nullptr, dec);
                prev_e[c] = cur_e[c];
                for (int b = 0; b < nb_long; ++b) {
                    const uint8_t m = dec.mode[b];
                    const int8_t prm = dec.param[b];
                    long_data[c].bmode[size_t(lf) * nb_long + b] = m;
                    long_data[c].param[size_t(lf) * nb_long + b] = prm;
                    cnt_mode[m]++;
                    const int b0 = sfb_long[b], b1 = sfb_long[b + 1], W = b1 - b0;
                    if (m == BM_CODED) {
                        const double st = step_of(g, prm);
                        std::vector<int16_t> qv(W);
                        for (int k = 0; k < W; ++k) {
                            const int q = quant_34(X_ch[c][b0 + k], st, cfg.deadzone);
                            qv[k] = int16_t(q);
                            if (c == 0) X_mid_rec[b0 + k] = dequant_34(g, q, st);
                        }
                        long_fq[c][b].push_back(std::move(qv));
                    } else if (c == 0) {
                        for (int k = b0; k < b1; ++k) X_mid_rec[k] = (m == BM_PNS) ? X_ch[0][k] : 0.0;
                    }
                }
            }
            lf++;
        } else {
            const int pad = (N - S) / 2;
            for (int j = 0; j < 4; ++j) {
                const int srow = sfi * 4 + j;
                const int sb = base + pad + j * S;
                for (int c = 0; c < coded_ch; ++c) {
                    for (int i = 0; i < 2 * S; ++i) xws[i] = padded[c][sb + i] * eng_short.win[i];
                    eng_short.mdct(xws.data(), Xs_ch[c].data());
                }
                for (int c = 0; c < coded_ch; ++c) {
                    const bool is_ms_side = (ch_mode == 4 && c == 1);
                    const double q_db = cfg.quality_db + 3.0 + (is_ms_side ? 2.0 : 0.0);
                    const uint8_t* mid_m_ptr = is_ms_side ? &short_data[0].bmode[size_t(srow) * nb_short] : nullptr;
                    analyze_bands(g, Xs_ch[c].data(), is_ms_side ? Xs_mid_rec.data() : nullptr, mid_m_ptr,
                                  S, sr, sfb_short, is_ms_side, cfg, q_db, nullptr, nullptr,
                                  is_ms_side ? &mid_mask : nullptr, (ch_mode == 4 && c == 0) ? &mid_mask : nullptr, dec);
                    for (int b = 0; b < nb_short; ++b) {
                        const uint8_t m = dec.mode[b];
                        const int8_t prm = dec.param[b];
                        short_data[c].bmode[size_t(srow) * nb_short + b] = m;
                        short_data[c].param[size_t(srow) * nb_short + b] = prm;
                        cnt_mode[m]++;
                        const int b0 = sfb_short[b], b1 = sfb_short[b + 1], W = b1 - b0;
                        if (m == BM_CODED) {
                            const double st = step_of(g, prm);
                            std::vector<int16_t> qv(W);
                            for (int k = 0; k < W; ++k) {
                                const int q = quant_34(Xs_ch[c][b0 + k], st, cfg.deadzone);
                                qv[k] = int16_t(q);
                                if (c == 0) Xs_mid_rec[b0 + k] = dequant_34(g, q, st);
                            }
                            short_fq[c][b].push_back(std::move(qv));
                        } else if (c == 0) {
                            for (int k = b0; k < b1; ++k) Xs_mid_rec[k] = (m == BM_PNS) ? Xs_ch[0][k] : 0.0;
                        }
                    }
                }
            }
            sfi++;
        }
    }

    const int tot_b = std::max(1, cnt_mode[0] + cnt_mode[1] + cnt_mode[2] + cnt_mode[3]);
    res.pct_zero = (100 * cnt_mode[0]) / tot_b;
    res.pct_pns = (100 * cnt_mode[1]) / tot_b;
    res.pct_coded = (100 * cnt_mode[2]) / tot_b;
    res.pct_is = (100 * cnt_mode[3]) / tot_b;

    // Serialize GMOA v2.1 header
    auto& out = res.raw;
    out.push_back(2); // version = 2
    const uint8_t flags = uint8_t((circular ? 1 : 0) | (n_short > 0 ? 2 : 0) | 4 | (has_loop ? 8 : 0));
    out.push_back(flags);
    out.push_back(uint8_t(ch_mode));
    out.push_back(uint8_t(sr == 11025 ? 0 : (sr == 22050 ? 1 : 2)));
    wr_u16(out, uint16_t(N));
    wr_u32(out, uint32_t(frames));
    wr_u32(out, uint32_t(n_frames));
    wr_u16(out, uint16_t(nb_long));
    wr_u16(out, uint16_t(nb_short));
    if (has_loop) wr_u32(out, coded_ls);
    if (n_short > 0) {
        for (int f = 0; f < n_frames; ++f) out.push_back(is_short[f]);
    }

    auto write_block_set = [&](int nF, int nb, const std::vector<int>& edges, ChBlockData* bd,
                               std::vector<std::vector<std::vector<int16_t>>>* fq) {
        if (nF == 0) return;
        for (int c = 0; c < coded_ch; ++c) {
            std::vector<uint8_t> bm_flat(size_t(nb) * nF);
            for (int b = 0; b < nb; ++b)
                for (int f = 0; f < nF; ++f)
                    bm_flat[size_t(b) * nF + f] = bd[c].bmode[size_t(f) * nb + b];
            for (size_t i = 0; i < bm_flat.size(); i += 4) {
                uint8_t v = bm_flat[i];
                if (i + 1 < bm_flat.size()) v |= uint8_t(bm_flat[i + 1] << 2);
                if (i + 2 < bm_flat.size()) v |= uint8_t(bm_flat[i + 2] << 4);
                if (i + 3 < bm_flat.size()) v |= uint8_t(bm_flat[i + 3] << 6);
                out.push_back(v);
            }
            for (int b = 0; b < nb; ++b) {
                int8_t prev = 0;
                for (int f = 0; f < nF; ++f) {
                    if (bd[c].bmode[size_t(f) * nb + b] != BM_ZERO) {
                        const int8_t cur = bd[c].param[size_t(f) * nb + b];
                        out.push_back(uint8_t(int8_t(cur - prev)));
                        prev = cur;
                    }
                }
            }
            std::vector<int16_t> all_q;
            for (int b = 0; b < nb; ++b) {
                const auto& frames_q = fq[c][b];
                if (frames_q.empty()) continue;
                const int W = edges[b + 1] - edges[b];
                for (int k = 0; k < W; ++k)
                    for (size_t fi = 0; fi < frames_q.size(); ++fi)
                        all_q.push_back(frames_q[fi][k]);
            }
            write_mag_sign_nibbles(out, all_q);
        }
    };

    write_block_set(n_long, nb_long, sfb_long, long_data, long_fq);
    if (n_short > 0) write_block_set(n_short * 4, nb_short, sfb_short, short_data, short_fq);
    return res;
}

static bool decode_blob(const GlobalTables& g, const uint8_t* d, size_t len,
                        std::vector<float>& out_pcm, int& out_sr, int& out_ch, int& out_frames,
                        uint8_t& out_has_loop, uint32_t& out_loop_start) {
    if (!d || len < 18) return false;
    size_t pos = 0;
    const uint8_t ver = d[pos++];
    if (ver != 2) return false;
    const uint8_t flags = d[pos++];
    const uint8_t ch_mode = d[pos++];
    const uint8_t sr_code = d[pos++];
    if (ch_mode > 5 || sr_code > 2) return false;
    const int N = int(rd_u16(d + pos)); pos += 2;
    if (N != 256 && N != 512 && N != 1024) return false;
    out_frames = int(rd_u32(d + pos)); pos += 4;
    const int n_frames = int(rd_u32(d + pos)); pos += 4;
    const int nb_long = int(rd_u16(d + pos)); pos += 2;
    const int nb_short = int(rd_u16(d + pos)); pos += 2;
    if (out_frames < 0 || n_frames <= 0 || n_frames > 2000000) return false;

    out_has_loop = (flags & 8) ? 1 : 0;
    out_loop_start = 0;
    if (out_has_loop) {
        if (pos + 4 > len) return false;
        out_loop_start = rd_u32(d + pos);
        pos += 4;
    }

    out_sr = (sr_code == 0) ? 11025 : (sr_code == 1 ? 22050 : 44100);
    out_ch = (ch_mode == 0) ? 1 : 2;
    const int coded_ch = (ch_mode == 4 || ch_mode == 5) ? 2 : 1;
    const bool has_short = (flags & 2) != 0;

    std::vector<uint8_t> is_short(n_frames, 0);
    int n_short = 0;
    if (has_short) {
        if (pos + size_t(n_frames) > len) return false;
        for (int f = 0; f < n_frames; ++f) {
            is_short[f] = d[pos++];
            if (is_short[f]) n_short++;
        }
    }
    const int n_long = n_frames - n_short;
    const int S = N / 4;

    MdctEngine eng_long, eng_short;
    eng_long.init(N);
    eng_short.init(S);
    auto sfb_long = make_sfb_edges(N, out_sr);
    auto sfb_short = make_sfb_edges(S, out_sr);
    if (nb_long != int(sfb_long.size()) - 1 || nb_short != int(sfb_short.size()) - 1) return false;
    auto w_ll = make_window(N, false, false), w_ls = make_window(N, false, true);
    auto w_sl = make_window(N, true, false), w_ss = make_window(N, true, true);

    struct DecBlockSet {
        std::vector<uint8_t> bmode;
        std::vector<int8_t> param;
        std::vector<int16_t> all_q;
        std::vector<size_t> band_q_off;
        std::vector<size_t> band_cf_cnt;
    };

    auto read_block_set = [&](int nF, int nb, const std::vector<int>& edges, DecBlockSet* ds) -> bool {
        if (nF == 0) return true;
        for (int c = 0; c < coded_ch; ++c) {
            ds[c].bmode.assign(size_t(nF) * nb, 0);
            ds[c].param.assign(size_t(nF) * nb, 0);
            const size_t tot = size_t(nb) * nF;
            const size_t nbytes = (tot + 3) / 4;
            if (pos + nbytes > len) return false;
            std::vector<uint8_t> bm_flat(tot);
            for (size_t i = 0; i < nbytes; ++i) {
                const uint8_t v = d[pos++];
                if (4 * i < tot) bm_flat[4 * i] = v & 3;
                if (4 * i + 1 < tot) bm_flat[4 * i + 1] = (v >> 2) & 3;
                if (4 * i + 2 < tot) bm_flat[4 * i + 2] = (v >> 4) & 3;
                if (4 * i + 3 < tot) bm_flat[4 * i + 3] = (v >> 6) & 3;
            }
            for (int b = 0; b < nb; ++b)
                for (int f = 0; f < nF; ++f)
                    ds[c].bmode[size_t(f) * nb + b] = bm_flat[size_t(b) * nF + f];
            ds[c].band_cf_cnt.assign(nb, 0);
            for (int b = 0; b < nb; ++b) {
                int8_t prev = 0;
                for (int f = 0; f < nF; ++f) {
                    const uint8_t m = ds[c].bmode[size_t(f) * nb + b];
                    if (m != BM_ZERO) {
                        if (pos >= len) return false;
                        prev = int8_t(prev + int8_t(d[pos++]));
                        ds[c].param[size_t(f) * nb + b] = prev;
                        if (m == BM_CODED) ds[c].band_cf_cnt[b]++;
                    }
                }
            }
            if (!read_mag_sign_nibbles(d, len, pos, ds[c].all_q)) return false;
            ds[c].band_q_off.assign(nb, 0);
            size_t off = 0;
            for (int b = 0; b < nb; ++b) {
                ds[c].band_q_off[b] = off;
                off += ds[c].band_cf_cnt[b] * size_t(edges[b + 1] - edges[b]);
            }
            if (off != ds[c].all_q.size()) return false;
        }
        return true;
    };

    DecBlockSet long_ds[2], short_ds[2];
    if (!read_block_set(n_long, nb_long, sfb_long, long_ds)) return false;
    if (n_short > 0 && !read_block_set(n_short * 4, nb_short, sfb_short, short_ds)) return false;

    const int pad_len = (n_frames + 1) * N;
    std::vector<std::vector<double>> ch_out(coded_ch, std::vector<double>(pad_len, 0.0));
    std::vector<size_t> long_cf_cur[2], short_cf_cur[2];
    for (int c = 0; c < coded_ch; ++c) {
        long_cf_cur[c].assign(nb_long, 0);
        short_cf_cur[c].assign(nb_short, 0);
    }

    std::vector<double> X_mid(N), X_cur(N), y(2 * N), Xs_mid(S), Xs_cur(S), ys(2 * S);
    uint32_t rng[2] = {0x12345678u, 0x12345678u ^ 2654435761u};
    const double SQRT3 = std::sqrt(3.0);

    auto synth_spec = [&](int c, int fidx, int nb, const std::vector<int>& edges,
                          const DecBlockSet& ds, std::vector<size_t>& cf_cur,
                          const std::vector<double>& ref_mid, std::vector<double>& X_out) {
        std::fill(X_out.begin(), X_out.end(), 0.0);
        for (int b = 0; b < nb; ++b) {
            const uint8_t m = ds.bmode[size_t(fidx) * nb + b];
            if (m == BM_ZERO) continue;
            const int b0 = edges[b], b1 = edges[b + 1], W = b1 - b0;
            const int8_t prm = ds.param[size_t(fidx) * nb + b];
            if (m == BM_CODED) {
                const double st = step_of(g, prm);
                const size_t cfi = cf_cur[b]++;
                const size_t cnt = ds.band_cf_cnt[b];
                const size_t boff = ds.band_q_off[b];
                for (int k = 0; k < W; ++k) {
                    const int16_t q = ds.all_q[boff + size_t(k) * cnt + cfi];
                    if (q != 0) X_out[b0 + k] = dequant_34(g, q, st);
                }
            } else if (m == BM_PNS) {
                const double amp = step_of(g, prm) * SQRT3;
                for (int k = b0; k < b1; ++k) {
                    const double u = (double(lcg_next(rng[c])) / 4294967296.0) * 2.0 - 1.0;
                    X_out[k] = u * amp;
                }
            } else if (m == BM_IS_PAN) {
                const double alpha = double(prm) / 32.0;
                for (int k = b0; k < b1; ++k) X_out[k] = alpha * ref_mid[k];
            }
        }
    };

    int lf = 0, sfi = 0;
    for (int f = 0; f < n_frames; ++f) {
        const int base = f * N;
        if (!is_short[f]) {
            const bool ls = (f > 0 && is_short[f - 1]);
            const bool rs = (f + 1 < n_frames && is_short[f + 1]);
            const auto& win = (!ls && !rs) ? w_ll : (!ls && rs ? w_ls : (ls && !rs ? w_sl : w_ss));
            synth_spec(0, lf, nb_long, sfb_long, long_ds[0], long_cf_cur[0], X_mid, X_mid);
            eng_long.imdct(X_mid.data(), y.data());
            for (int i = 0; i < 2 * N; ++i) ch_out[0][base + i] += y[i] * win[i];
            if (coded_ch == 2) {
                synth_spec(1, lf, nb_long, sfb_long, long_ds[1], long_cf_cur[1], X_mid, X_cur);
                eng_long.imdct(X_cur.data(), y.data());
                for (int i = 0; i < 2 * N; ++i) ch_out[1][base + i] += y[i] * win[i];
            }
            lf++;
        } else {
            const int pad = (N - S) / 2;
            for (int j = 0; j < 4; ++j) {
                const int srow = sfi * 4 + j, sb = base + pad + j * S;
                synth_spec(0, srow, nb_short, sfb_short, short_ds[0], short_cf_cur[0], Xs_mid, Xs_mid);
                eng_short.imdct(Xs_mid.data(), ys.data());
                for (int i = 0; i < 2 * S; ++i) ch_out[0][sb + i] += ys[i] * eng_short.win[i];
                if (coded_ch == 2) {
                    synth_spec(1, srow, nb_short, sfb_short, short_ds[1], short_cf_cur[1], Xs_mid, Xs_cur);
                    eng_short.imdct(Xs_cur.data(), ys.data());
                    for (int i = 0; i < 2 * S; ++i) ch_out[1][sb + i] += ys[i] * eng_short.win[i];
                }
            }
            sfi++;
        }
    }

    if (N + out_frames > pad_len) return false;
    out_pcm.resize(size_t(out_frames) * out_ch);
    auto clamp16 = [](double v) { return float(std::max(-1.0, std::min(32767.0 / 32768.0, v))); };
    for (int i = 0; i < out_frames; ++i) {
        const int p = N + i;
        if (ch_mode == 0) out_pcm[i] = clamp16(ch_out[0][p]);
        else if (ch_mode == 1) { const float v = clamp16(ch_out[0][p]); out_pcm[2 * i] = v; out_pcm[2 * i + 1] = v; }
        else if (ch_mode == 2) { out_pcm[2 * i] = clamp16(ch_out[0][p]); out_pcm[2 * i + 1] = 0.0f; }
        else if (ch_mode == 3) { out_pcm[2 * i] = 0.0f; out_pcm[2 * i + 1] = clamp16(ch_out[0][p]); }
        else if (ch_mode == 4) { out_pcm[2 * i] = clamp16(ch_out[0][p] + ch_out[1][p]); out_pcm[2 * i + 1] = clamp16(ch_out[0][p] - ch_out[1][p]); }
        else { out_pcm[2 * i] = clamp16(ch_out[0][p]); out_pcm[2 * i + 1] = clamp16(ch_out[1][p]); }
    }
    return true;
}

// ============================================================ 7-Predictor Beam-Search MS-ADPCM (Source-safe loop fix)
static constexpr int64_t MS_COEF1[7] = {256, 512, 0, 192, 240, 460, 392};
static constexpr int64_t MS_COEF2[7] = {0, -256, 0, 64, 0, -208, -232};
static constexpr int64_t MS_ADAPT[16] = {230, 230, 230, 230, 307, 409, 512, 614, 768, 614, 512, 409, 307, 230, 230, 230};

static inline int64_t cdiv256(int64_t v) {
    return (v < 0) ? -((-v) >> 8) : (v >> 8);
}

static inline int spb_of(int align, int ch) {
    return 2 + ((align - 7 * ch) * 2) / ch;
}

static double ms_greedy(const std::vector<int64_t>& x, int64_t c1, int64_t c2, int64_t delta,
                        std::vector<int8_t>& nib, int64_t& dend) {
    const int n = int(x.size());
    nib.assign(n, 0);
    int64_t s2 = x[0], s1 = x[1];
    double err = 0.0;
    for (int i = 2; i < n; ++i) {
        const int64_t pred = cdiv256(s1 * c1 + s2 * c2);
        const int64_t d = x[i] - pred;
        int64_t q = int64_t(std::floor(double(d) / double(delta) + 0.5));
        if (q > 7) q = 7;
        else if (q < -8) q = -8;
        int64_t v = pred + q * delta;
        if (v > 32767) v = 32767;
        else if (v < -32768) v = -32768;
        const double e = double(x[i] - v);
        err += e * e;
        nib[i] = int8_t(q);
        s2 = s1;
        s1 = v;
        delta = (MS_ADAPT[q & 15] * delta) >> 8;
        if (delta < 16) delta = 16;
    }
    dend = delta;
    return err;
}

static double ms_beam(const std::vector<int64_t>& x, int64_t c1, int64_t c2, int64_t delta0, int K,
                      std::vector<int8_t>& nib, int64_t& dend) {
    const int n = int(x.size());
    K = std::max(1, std::min(K, 32));
    struct State { int64_t s1, s2, dl; double er; int16_t par; int8_t ch; };
    std::vector<State> cur(1);
    cur[0] = {x[1], x[0], delta0, 0.0, 0, 0};
    std::vector<int16_t> parent(size_t(n) * K, 0);
    std::vector<int8_t> choice(size_t(n) * K, 0);
    std::vector<State> cands;
    cands.reserve(size_t(K) * 3);

    for (int i = 2; i < n; ++i) {
        cands.clear();
        for (int k = 0; k < int(cur.size()); ++k) {
            const int64_t pred = cdiv256(cur[k].s1 * c1 + cur[k].s2 * c2);
            const int64_t d = x[i] - pred;
            const int64_t q0 = int64_t(std::floor(double(d) / double(cur[k].dl) + 0.5));
            for (int dq = -1; dq <= 1; ++dq) {
                int64_t q = q0 + dq;
                if (q > 7 || q < -8) {
                    if (dq != 0) continue;
                    q = (q > 7) ? 7 : -8;
                }
                int64_t v = pred + q * cur[k].dl;
                if (v > 32767) v = 32767;
                else if (v < -32768) v = -32768;
                const double e = double(x[i] - v);
                int64_t nd = (MS_ADAPT[q & 15] * cur[k].dl) >> 8;
                if (nd < 16) nd = 16;
                cands.push_back({v, cur[k].s1, nd, cur[k].er + e * e, int16_t(k), int8_t(q)});
            }
        }
        const int alive = std::min(K, int(cands.size()));
        std::partial_sort(cands.begin(), cands.begin() + alive, cands.end(),
                          [](const State& a, const State& b) { return a.er < b.er; });
        cur.assign(cands.begin(), cands.begin() + alive);
        for (int k = 0; k < alive; ++k) {
            parent[size_t(i) * K + k] = cur[k].par;
            choice[size_t(i) * K + k] = cur[k].ch;
        }
    }
    nib.assign(n, 0);
    int k = 0;
    dend = cur[0].dl;
    const double best_err = cur[0].er;
    for (int i = n - 1; i >= 2; --i) {
        nib[i] = choice[size_t(i) * K + k];
        k = parent[size_t(i) * K + k];
    }
    return best_err;
}

} // namespace

// ============================================================ Exported C ABI

extern "C" {

GMOA_API uint32_t gmoa_abi_version(void) {
    return GMOA_ABI_VERSION;
}

GMOA_API void gmoa_free_buffer(void* ptr) {
    std::free(ptr);
}

GMOA_API int32_t gmoa_encode_pcm16(
    const int16_t* pcm,
    uint32_t n_frames,
    uint32_t orig_ch,
    uint32_t orig_sr,
    uint8_t has_loop,
    uint32_t loop_start,
    const GmoaEncodeOpts* opts,
    uint8_t** out_buf,
    size_t* out_len,
    GmoaEncodeStats* out_stats
) {
    if (!pcm || n_frames == 0 || (orig_ch != 1 && orig_ch != 2) ||
        (orig_sr != 11025 && orig_sr != 22050 && orig_sr != 44100) ||
        !out_buf || !out_len) {
        return -1;
    }
    *out_buf = nullptr;
    *out_len = 0;

    GmoaEncodeOpts cfg_in{};
    if (opts) {
        cfg_in = *opts;
    } else {
        cfg_in.quality_db = -1.0;
        cfg_in.pns_start_hz = 5500.0;
        cfg_in.pns_min_sfm = 0.22;
        cfg_in.is_start_hz = 2000.0;
        cfg_in.is_min_corr = 0.80;
        cfg_in.target_nmr = -9.0;
        cfg_in.deadzone = 0.4054;
        cfg_in.force_sr = 0;
        cfg_in.use_short = 1;
        cfg_in.eval_nmr = 1;
    }
    if (cfg_in.pns_min_sfm <= 0.0) cfg_in.pns_min_sfm = 0.22;
    if (cfg_in.is_start_hz <= 0.0) cfg_in.is_start_hz = 2000.0;
    if (cfg_in.is_min_corr <= 0.0) cfg_in.is_min_corr = 0.80;
    if (cfg_in.deadzone <= 0.0) cfg_in.deadzone = 0.4054;

    const auto& g = get_tables();
    std::vector<float> samples(size_t(n_frames) * orig_ch);
    for (size_t i = 0; i < samples.size(); ++i) samples[i] = pcm[i] / 32768.0f;

    const int ref_up = (orig_sr == 22050) ? 2 : (orig_sr == 11025 ? 4 : 1);
    std::vector<float> ref44;
    if (cfg_in.eval_nmr) {
        ref44 = resample_upsample(samples, int(orig_ch), ref_up, int(n_frames) * ref_up);
    }

    GmoaEncodeOpts cfg = cfg_in;
    int cur_sr = (cfg.force_sr > 0) ? cfg.force_sr : auto_sample_rate(samples, int(n_frames), int(orig_ch), int(orig_sr));
    if (cur_sr > int(orig_sr)) cur_sr = int(orig_sr);

    EncodedBlob enc;
    std::vector<float> rec, eval_rec;
    int dsr = 0, dch = 0, dfr = 0;
    uint8_t dhl = 0;
    uint32_t dls = 0;
    double nmr = 0, p95 = 0, snmr = 0, sp95 = 0, sdr = 0, seg = 0, lsd = 0;

    bool force_lr = false;
    int max_attempts = 3;
    for (int attempt = 0; attempt < max_attempts; ++attempt) {
        cfg.force_sr = cur_sr;
        enc = encode_once(g, samples, int(n_frames), int(orig_ch), int(orig_sr), has_loop != 0, loop_start, cfg, force_lr);
        if (!cfg_in.eval_nmr && !out_stats) break;

        if (!decode_blob(g, enc.raw.data(), enc.raw.size(), rec, dsr, dch, dfr, dhl, dls)) {
            return -2;
        }
        std::vector<float> rec_q = rec;
        for (float& v : rec_q) {
            const int q = int(std::lrint(std::max(-32768.0, std::min(32767.0, double(v) * 32768.0))));
            v = q / 32768.0f;
        }
        const int up_f = (int(orig_sr) > dsr && int(orig_sr) % dsr == 0) ? (int(orig_sr) / dsr) : 1;
        eval_rec = resample_upsample(rec_q, dch, up_f, int(n_frames));
        if (!cfg_in.eval_nmr) break;

        auto rec44 = resample_upsample(eval_rec, int(orig_ch), ref_up, int(n_frames) * ref_up);
        g.ear_l.eval_nmr(ref44, rec44, int(orig_ch), nmr, p95);
        g.ear_s.eval_nmr(ref44, rec44, int(orig_ch), snmr, sp95);
        if (cfg_in.target_nmr >= 0.0 || (nmr <= cfg_in.target_nmr && snmr <= cfg_in.target_nmr + 4.0)) {
            break;
        }
        if (cur_sr < int(orig_sr)) {
            cur_sr = (cur_sr == 11025 && orig_sr >= 22050) ? 22050 : int(orig_sr);
        } else if (enc.ch_mode == 4 && !force_lr && (nmr > 0.0 || snmr > 2.0)) {
            force_lr = true;
            max_attempts = 4;
        } else {
            cfg.quality_db -= 3.5;
            if (nmr > -3.0 || snmr > -1.0) cfg.pns_start_hz = std::min(16000.0, cfg.pns_start_hz * 2.0);
        }
    }

    if (out_stats) {
        if (!eval_rec.empty()) {
            eval_product_metrics(samples, eval_rec, int(orig_ch), sdr, seg, lsd);
        }
        out_stats->raw_bytes = uint32_t(enc.raw.size());
        out_stats->coded_sr = uint32_t(enc.coded_sr);
        out_stats->out_ch = uint32_t(enc.out_ch);
        out_stats->ch_mode = uint32_t(enc.ch_mode);
        out_stats->out_frames = uint32_t(enc.out_frames);
        out_stats->n_frames = uint32_t(enc.n_frames);
        out_stats->n_short = uint32_t(enc.n_short);
        out_stats->coded_loop_start = enc.coded_loop_start;
        out_stats->pct_zero = enc.pct_zero;
        out_stats->pct_pns = enc.pct_pns;
        out_stats->pct_coded = enc.pct_coded;
        out_stats->pct_is = enc.pct_is;
        out_stats->nmr = nmr;
        out_stats->nmr_p95 = p95;
        out_stats->snmr = snmr;
        out_stats->snmr_p95 = sp95;
        out_stats->sdr = sdr;
        out_stats->segsnr = seg;
        out_stats->lsd = lsd;
    }

    uint8_t* mem = static_cast<uint8_t*>(std::malloc(enc.raw.size()));
    if (!mem) return -3;
    std::memcpy(mem, enc.raw.data(), enc.raw.size());
    *out_buf = mem;
    *out_len = enc.raw.size();
    return 0;
}

GMOA_API int32_t gmoa_decode_mem(
    const uint8_t* blob,
    size_t blob_len,
    int16_t** out_pcm,
    uint32_t* out_frames,
    uint32_t* out_ch,
    uint32_t* out_sr,
    uint8_t* out_has_loop,
    uint32_t* out_loop_start
) {
    if (!blob || blob_len == 0 || !out_pcm || !out_frames || !out_ch || !out_sr) return -1;
    *out_pcm = nullptr;
    const auto& g = get_tables();
    std::vector<float> pcm;
    int sr = 0, ch = 0, frames = 0;
    uint8_t hl = 0;
    uint32_t ls = 0;
    if (!decode_blob(g, blob, blob_len, pcm, sr, ch, frames, hl, ls)) return -2;

    int16_t* mem = static_cast<int16_t*>(std::malloc(pcm.size() * sizeof(int16_t)));
    if (!mem) return -3;
    for (size_t i = 0; i < pcm.size(); ++i) {
        const int q = int(std::lrint(std::max(-32768.0, std::min(32767.0, double(pcm[i]) * 32768.0))));
        mem[i] = int16_t(q);
    }
    *out_pcm = mem;
    *out_frames = uint32_t(frames);
    *out_ch = uint32_t(ch);
    *out_sr = uint32_t(sr);
    if (out_has_loop) *out_has_loop = hl;
    if (out_loop_start) *out_loop_start = ls;
    return 0;
}

GMOA_API int32_t gmoa_eval_nmr_pcm16(
    const int16_t* ref_pcm,
    uint32_t ref_frames,
    const int16_t* test_pcm,
    uint32_t test_frames,
    uint32_t ch,
    uint32_t sr,
    GmoaQualityMetrics* out_metrics
) {
    if (!ref_pcm || !test_pcm || ref_frames == 0 || test_frames == 0 ||
        (ch != 1 && ch != 2) || (sr != 11025 && sr != 22050 && sr != 44100) || !out_metrics) {
        return -1;
    }
    const auto& g = get_tables();
    std::vector<float> ref_f(size_t(ref_frames) * ch), test_f(size_t(test_frames) * ch);
    for (size_t i = 0; i < ref_f.size(); ++i) ref_f[i] = ref_pcm[i] / 32768.0f;
    for (size_t i = 0; i < test_f.size(); ++i) test_f[i] = test_pcm[i] / 32768.0f;

    const int up = (sr == 22050) ? 2 : (sr == 11025 ? 4 : 1);
    auto ref44 = resample_upsample(ref_f, int(ch), up, int(ref_frames) * up);
    auto test44 = resample_upsample(test_f, int(ch), up, int(ref_frames) * up);

    double nmr = 0, p95 = 0, snmr = 0, sp95 = 0, sdr = 0, seg = 0, lsd = 0;
    g.ear_l.eval_nmr(ref44, test44, int(ch), nmr, p95);
    g.ear_s.eval_nmr(ref44, test44, int(ch), snmr, sp95);
    eval_product_metrics(ref_f, test_f, int(ch), sdr, seg, lsd);

    out_metrics->nmr = nmr;
    out_metrics->nmr_p95 = p95;
    out_metrics->snmr = snmr;
    out_metrics->snmr_p95 = sp95;
    out_metrics->sdr = sdr;
    out_metrics->segsnr = seg;
    out_metrics->lsd = lsd;
    return 0;
}

GMOA_API int32_t gmoa_encode_msadpcm_wav(
    const int16_t* pcm,
    uint32_t n_frames,
    uint32_t ch,
    uint32_t sr,
    uint8_t has_loop,
    uint32_t loop_start,
    int32_t beam_width,
    uint8_t** out_wav,
    size_t* out_len
) {
    if (!pcm || n_frames < 2 || (ch != 1 && ch != 2) ||
        (sr != 11025 && sr != 22050 && sr != 44100) || !out_wav || !out_len) {
        return -1;
    }
    *out_wav = nullptr;
    *out_len = 0;

    // Pick block size (per channel) that can reach loop_start with Source's byte-offset restart formula
    const int per_ch_opts[5] = {1024, 2048, 512, 4096, 256};
    int align = int(1024 * ch);
    int64_t cue_written = -1;
    if (has_loop) {
        uint32_t ls = (loop_start < n_frames) ? loop_start : 0u;
        for (int p : per_ch_opts) {
            const int a = p * int(ch);
            const int spb = spb_of(a, int(ch));
            const uint32_t q = ls / uint32_t(spb);
            const uint32_t r = ls % uint32_t(spb);
            if (int(r) < a) {
                align = a;
                cue_written = int64_t(q) * a + r;
                break;
            }
        }
        if (cue_written < 0) return -4; // unreachable loop_start (caller keeps PCM16)
    }

    const int spb = spb_of(align, int(ch));
    const int blocks = int((n_frames + uint32_t(spb) - 1) / uint32_t(spb));
    std::vector<uint8_t> data(size_t(blocks) * align, 0);
    int64_t carried[2] = {16, 16};
    std::vector<int64_t> x(spb);
    std::vector<int8_t> nibs[2];
    nibs[0].resize(spb);
    nibs[1].resize(spb);

    const int K = std::max(1, std::min(beam_width, 16));
    for (int b = 0; b < blocks; ++b) {
        const size_t base = size_t(b) * align;
        for (uint32_t c = 0; c < ch; ++c) {
            for (int i = 0; i < spb; ++i) {
                uint32_t f = uint32_t(b * spb + i);
                if (f >= n_frames) f = n_frames - 1;
                x[i] = pcm[size_t(f) * ch + c];
            }
            double best_err = 1e300;
            int best_p = 0;
            int64_t best_d0 = 16, best_dend = 16;
            std::vector<int8_t> best_nib, tmp_nib;
            for (int p = 0; p < 7; ++p) {
                const int m = std::min(spb, 34);
                double acc = 0.0;
                for (int i = 2; i < m; ++i) {
                    const int64_t pred = cdiv256(x[i - 1] * MS_COEF1[p] + x[i - 2] * MS_COEF2[p]);
                    acc += std::abs(double(x[i] - pred));
                }
                const double ma = acc / std::max(1, m - 2);
                const int64_t cands[4] = {
                    carried[c],
                    std::max<int64_t>(16, int64_t(ma * 0.5)),
                    std::max<int64_t>(16, int64_t(ma * 0.25)),
                    std::max<int64_t>(16, int64_t(ma))
                };
                for (int ci = 0; ci < 4; ++ci) {
                    const int64_t d0 = std::min<int64_t>(32767, cands[ci]);
                    int64_t dend = 16;
                    const double err = ms_greedy(x, MS_COEF1[p], MS_COEF2[p], d0, tmp_nib, dend);
                    if (err < best_err) {
                        best_err = err;
                        best_p = p;
                        best_d0 = d0;
                        best_dend = dend;
                        best_nib = tmp_nib;
                    }
                }
            }
            if (K > 1) {
                int64_t dend = 16;
                const double err = ms_beam(x, MS_COEF1[best_p], MS_COEF2[best_p], best_d0, K, tmp_nib, dend);
                if (err < best_err) {
                    best_dend = dend;
                    best_nib = tmp_nib;
                }
            }
            carried[c] = best_dend;
            nibs[c] = best_nib;
            data[base + c] = uint8_t(best_p);
            const size_t od = base + ch + 2 * c;
            data[od] = uint8_t(best_d0 & 0xFF);
            data[od + 1] = uint8_t((best_d0 >> 8) & 0xFF);
            const size_t o1 = base + 3 * ch + 2 * c;
            const uint16_t v1 = uint16_t(int16_t(x[1]));
            data[o1] = uint8_t(v1 & 0xFF);
            data[o1 + 1] = uint8_t(v1 >> 8);
            const size_t o2 = base + 5 * ch + 2 * c;
            const uint16_t v0 = uint16_t(int16_t(x[0]));
            data[o2] = uint8_t(v0 & 0xFF);
            data[o2 + 1] = uint8_t(v0 >> 8);
        }
        size_t pos = base + 7 * ch;
        if (ch == 1) {
            for (int i = 2; i < spb; i += 2) {
                data[pos++] = uint8_t(((nibs[0][i] & 15) << 4) | (nibs[0][i + 1] & 15));
            }
        } else {
            for (int i = 2; i < spb; ++i) {
                data[pos++] = uint8_t(((nibs[0][i] & 15) << 4) | (nibs[1][i] & 15));
            }
        }
    }

    // Short last block truncation (eliminates Source Engine MS-ADPCM end-of-loop silence gap!)
    const uint32_t full = n_frames / uint32_t(spb);
    const uint32_t rem = n_frames % uint32_t(spb);
    size_t keep = data.size();
    if (rem > 0) {
        const uint32_t nib_cnt = (rem > 2 ? (rem - 2) : 0) * ch;
        keep = size_t(full) * align + 7 * ch + (nib_cnt + 1) / 2;
        if (keep > data.size()) keep = data.size();
    }
    data.resize(keep);

    // Build RIFF WAVE (50-byte fmt + fact + data + optional cue)
    std::vector<uint8_t> body;
    body.reserve(128 + data.size());
    body.insert(body.end(), {'W','A','V','E','f','m','t',' '});
    wr_u32(body, 50);
    wr_u16(body, 2); // WAVE_FORMAT_ADPCM
    wr_u16(body, uint16_t(ch));
    wr_u32(body, sr);
    wr_u32(body, uint32_t((uint64_t(sr) * align) / spb));
    wr_u16(body, uint16_t(align));
    wr_u16(body, 4);
    wr_u16(body, 32);
    wr_u16(body, uint16_t(spb));
    wr_u16(body, 7);
    for (int p = 0; p < 7; ++p) {
        wr_u16(body, uint16_t(int16_t(MS_COEF1[p])));
        wr_u16(body, uint16_t(int16_t(MS_COEF2[p])));
    }
    body.insert(body.end(), {'f','a','c','t'});
    wr_u32(body, 4);
    wr_u32(body, n_frames);
    body.insert(body.end(), {'d','a','t','a'});
    wr_u32(body, uint32_t(data.size()));
    body.insert(body.end(), data.begin(), data.end());
    if (data.size() & 1) body.push_back(0);
    if (has_loop && cue_written >= 0) {
        body.insert(body.end(), {'c','u','e',' '});
        wr_u32(body, 28);
        wr_u32(body, 1);
        wr_u32(body, 1);
        wr_u32(body, uint32_t(cue_written));
        body.insert(body.end(), {'d','a','t','a'});
        wr_u32(body, 0);
        wr_u32(body, 0);
        wr_u32(body, uint32_t(cue_written));
    }

    const size_t total = 8 + body.size();
    uint8_t* mem = static_cast<uint8_t*>(std::malloc(total));
    if (!mem) return -3;
    std::memcpy(mem, "RIFF", 4);
    const uint32_t rsz = uint32_t(body.size());
    mem[4] = uint8_t(rsz & 0xFF);
    mem[5] = uint8_t((rsz >> 8) & 0xFF);
    mem[6] = uint8_t((rsz >> 16) & 0xFF);
    mem[7] = uint8_t((rsz >> 24) & 0xFF);
    std::memcpy(mem + 8, body.data(), body.size());
    *out_wav = mem;
    *out_len = total;
    return 0;
}

} // extern "C"
