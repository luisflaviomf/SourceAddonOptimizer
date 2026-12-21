// GMOS v9 Production Native C++17 Codec Engine (static CRT /MT, C-ABI DLL)
//
// Provides both encode and decode kernels for GMOS v9 geometry groups:
//   1. Welded-position dual-graph DFS traversal (C/E/L/R/LRU8/FAR/SEED/BND) + inline parallelogram position prediction
//   2. Single-pass directed-edge manifold pairing (exact same vid=0..nP-1 d_head order as runtime.lua — zero second hash map!)
//   3. Exact double+floor continuous octahedral normal encoding/decoding (0.000 deg bit-exact C++/LuaJIT parity)
//   4. Per-group auto-selected normal weighting (angle / area / unweighted) on Source-CW outward face normals
//   5. 1-bit UV seam edges + 3D-guided conformal UV prediction (with parallelogram fallback) and UV-free zeroing
//
// Build (MSVC x64 static CRT):
//   cl /O2 /MT /std:c++17 /LD /EHsc /W3 gmos_v9_native.cpp /Fe:tools\models\gmos_v9_native.dll

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <unordered_map>
#include <vector>

#if defined(_WIN32)
#  define GMOS_V9_EXPORT __declspec(dllexport)
#elif defined(__GNUC__) || defined(__clang__)
#  define GMOS_V9_EXPORT __attribute__((visibility("default")))
#else
#  define GMOS_V9_EXPORT
#endif

namespace {

constexpr int32_t GMOS_V9_ABI = 1;

inline uint64_t edge_key(int32_t a, int32_t b) {
    return (static_cast<uint64_t>(static_cast<uint32_t>(a)) << 32) |
           static_cast<uint32_t>(b);
}

struct EdgeRef {
    int32_t ti;
    int32_t le;
    int32_t opp;
};

struct UF {
    std::vector<int32_t> p;
    explicit UF(int32_t n) : p(n) {
        for (int32_t i = 0; i < n; ++i) p[i] = i;
    }
    int32_t find(int32_t x) {
        while (p[x] != x) {
            p[x] = p[p[x]];
            x = p[x];
        }
        return x;
    }
    void unite(int32_t a, int32_t b) {
        a = find(a);
        b = find(b);
        if (a != b) {
            if (a < b) p[b] = a;
            else p[a] = b;
        }
    }
};

// Exact IEEE-754 float64 + std::floor PackNormal_UBYTE4 -> continuous octahedral (ox, oy) in [-63, 63].
// Matches runtime.lua vec_to_oct() bit-for-bit so deadzone=0 achieves 0.000 deg parity!
inline void vec_to_oct_f64(double nx, double ny, double nz, int32_t& ox, int32_t& oy) {
    double xs = nx < 0.0 ? -1.0 : 1.0;
    double ys = ny < 0.0 ? -1.0 : 1.0;
    double zs = nz < 0.0 ? -1.0 : 1.0;
    double ax = xs * nx, ay = ys * ny, az = zs * nz;
    double s = ax + ay + az;
    int32_t cx = 192, cy = 192;
    if (s > 0.0 && std::isfinite(s)) {
        double xb = (ax / s) * 63.0 * xs - 0.5 * (1.0 - xs) + 64.0;
        double yb = (ay / s) * 63.0 * ys - 0.5 * (1.0 - ys) + 64.0;
        cx = static_cast<int32_t>(std::floor(xb * zs - 0.5 * (1.0 - zs) + 128.0));
        cy = static_cast<int32_t>(std::floor(yb + 128.0));
    }
    int32_t zsi = cx < 128 ? 1 : 0;
    int32_t tsi = cy < 128 ? 1 : 0;
    int32_t axi = std::abs(cx - 128) - zsi;
    int32_t ayi = std::abs(cy - 128) - tsi;
    int32_t xsi = axi < 64 ? 1 : 0;
    int32_t ysi = ayi < 64 ? 1 : 0;
    int32_t px = std::abs(axi - 64) - xsi;
    int32_t py = std::abs(ayi - 64) - ysi;
    if (zsi) {
        ox = xsi ? -(63 - py) : (63 - py);
        oy = ysi ? -(63 - px) : (63 - px);
    } else {
        ox = xsi ? -px : px;
        oy = ysi ? -py : py;
    }
}

inline void oct_to_vec_f64(int32_t ox, int32_t oy, double& nx, double& ny, double& nz) {
    if (ox < -63) ox = -63; else if (ox > 63) ox = 63;
    if (oy < -63) oy = -63; else if (oy > 63) oy = 63;
    int32_t ax = std::abs(ox), ay = std::abs(oy);
    int32_t z = 63 - ax - ay;
    int32_t vx, vy;
    if (z < 0) {
        vx = ox < 0 ? -(63 - ay) : (63 - ay);
        vy = oy < 0 ? -(63 - ax) : (63 - ax);
    } else {
        vx = ox;
        vy = oy;
    }
    double fx = static_cast<double>(vx);
    double fy = static_cast<double>(vy);
    double fz = static_cast<double>(z);
    double l = std::sqrt(fx * fx + fy * fy + fz * fz);
    if (l > 1e-12) { nx = fx / l; ny = fy / l; nz = fz / l; }
    else { nx = 0.0; ny = 0.0; nz = 1.0; }
}

inline int32_t round_half_away(double v) {
    return v >= 0.0 ? static_cast<int32_t>(std::floor(v + 0.5))
                    : -static_cast<int32_t>(std::floor(-v + 0.5));
}

struct GroupOut {
    int32_t nT = 0;
    int32_t nP = 0;
    int32_t nFans = 0;
    int32_t nUVFans = 0;
    int32_t norm_mode = 0;  // 0=angle, 1=area, 2=unweighted
    std::vector<uint8_t> opcodes;
    std::vector<uint32_t> extra_idx;
    std::vector<int32_t> p_res;       // 3 * nP
    std::vector<uint8_t> n_edge_bits; // raw 0/1
    std::vector<int32_t> n_res_x;
    std::vector<int32_t> n_res_y;
    std::vector<uint8_t> uv_edge_bits;
    std::vector<int32_t> uv_res_u;
    std::vector<int32_t> uv_res_v;
};

struct DecOut {
    int32_t nT = 0;
    int32_t nP = 0;
    std::vector<float> pos;     // 3 * nP
    std::vector<float> nrm;     // 9 * nT (per corner)
    std::vector<float> uv;      // 6 * nT (per corner)
    std::vector<int32_t> tris;  // 3 * nT (pos indices)
};

// Flat singly-linked directed-edge graph indexed by emitted vertex id (0..nP-1).
// Identical push-to-front LIFO structure in both C++ and runtime.lua so manifold edge
// pairing iterates in 100% identical deterministic order without a second hash table!
struct DirGraph {
    std::vector<int32_t> head;
    std::vector<int32_t> next;
    std::vector<int32_t> to;
    std::vector<int32_t> ti;
    std::vector<int32_t> k;

    explicit DirGraph(int32_t nP_cap, int32_t nE_cap) : head(nP_cap, -1) {
        next.reserve(nE_cap);
        to.reserve(nE_cap);
        ti.reserve(nE_cap);
        k.reserve(nE_cap);
    }

    void ensure(int32_t u) {
        if (u >= static_cast<int32_t>(head.size())) head.resize(static_cast<size_t>(u) + 1, -1);
    }

    bool has(int32_t u, int32_t v) const {
        if (u < 0 || u >= static_cast<int32_t>(head.size())) return false;
        for (int32_t e = head[u]; e >= 0; e = next[e]) {
            if (to[e] == v) return true;
        }
        return false;
    }

    void add(int32_t u, int32_t v, int32_t tri_idx, int32_t edge_k) {
        ensure(u);
        int32_t id = static_cast<int32_t>(to.size());
        to.push_back(v);
        ti.push_back(tri_idx);
        k.push_back(edge_k);
        next.push_back(head[u]);
        head[u] = id;
    }

    // Count occurrences of directed edge (u -> v) and return the edge index if unique.
    int32_t find_unique(int32_t u, int32_t v) const {
        int32_t found = -1;
        for (int32_t e = head[u]; e >= 0; e = next[e]) {
            if (to[e] == v) {
                if (found >= 0) return -2; // duplicate directed edge (non-manifold)
                found = e;
            }
        }
        return found;
    }
};

}  // namespace

extern "C" {

GMOS_V9_EXPORT int32_t gmos_v9_abi_version(void) {
    return GMOS_V9_ABI;
}

GMOS_V9_EXPORT void* gmos_v9_encode_group(
    int32_t nP_in, const int32_t* P_uniq,
    int32_t nV_in, const int32_t* ox_l, const int32_t* oy_l,
    const int32_t* u_l, const int32_t* v_l,
    int32_t nT_in, const int32_t* T_p, const int32_t* T_v,
    double pos_q, int32_t uv_free, int32_t normal_deadzone)
{
    (void)nV_in;
    auto* out = new GroupOut();
    out->nT = nT_in;
    if (nT_in <= 0) return out;

    // 1. Build input directed edge -> triangles map
    std::unordered_map<uint64_t, std::vector<EdgeRef>> edge_to_tris;
    edge_to_tris.reserve(static_cast<size_t>(nT_in) * 3);
    for (int32_t ti = 0; ti < nT_in; ++ti) {
        int32_t p0 = T_p[ti * 3 + 0];
        int32_t p1 = T_p[ti * 3 + 1];
        int32_t p2 = T_p[ti * 3 + 2];
        edge_to_tris[edge_key(p0, p1)].push_back({ti, 0, p2});
        edge_to_tris[edge_key(p1, p2)].push_back({ti, 1, p0});
        edge_to_tris[edge_key(p2, p0)].push_back({ti, 2, p1});
    }

    // Spatially sort seed candidates by min-vertex (x, y, z)
    std::vector<int32_t> seed_order(nT_in);
    for (int32_t i = 0; i < nT_in; ++i) seed_order[i] = i;
    std::sort(seed_order.begin(), seed_order.end(), [&](int32_t a, int32_t b) {
        int32_t pa = T_p[a * 3], pb = T_p[b * 3];
        int32_t ax = P_uniq[pa * 3 + 0], bx = P_uniq[pb * 3 + 0];
        if (ax != bx) return ax < bx;
        int32_t ay = P_uniq[pa * 3 + 1], by = P_uniq[pb * 3 + 1];
        if (ay != by) return ay < by;
        return P_uniq[pa * 3 + 2] < P_uniq[pb * 3 + 2];
    });

    // Directed-edge & open-boundary stacks indexed by EMITTED vertex id (0..nP-1),
    // matching runtime.lua bit-for-bit!
    DirGraph dg(nP_in, nT_in * 3);
    std::vector<std::vector<int32_t>> open_out(nP_in), open_in(nP_in);

    auto mark_edge_vid = [&](int32_t u, int32_t v, int32_t emit_ti, int32_t edge_k) {
        bool had_rev = dg.has(v, u);
        dg.add(u, v, emit_ti, edge_k);
        if (had_rev) {
            // LIFO removal from back matches Lua's singly-linked list removal from front!
            auto& oo = open_out[v];
            for (int32_t i = static_cast<int32_t>(oo.size()) - 1; i >= 0; --i) {
                if (oo[i] == u) { oo.erase(oo.begin() + i); break; }
            }
            auto& oi = open_in[u];
            for (int32_t i = static_cast<int32_t>(oi.size()) - 1; i >= 0; --i) {
                if (oi[i] == v) { oi.erase(oi.begin() + i); break; }
            }
        } else {
            open_out[u].push_back(v);
            open_in[v].push_back(u);
        }
    };

    std::vector<uint8_t> visited_t(nT_in, 0);
    std::vector<int32_t> p_to_id(nP_in, -1);
    std::vector<int32_t> id_to_p;
    id_to_p.reserve(nP_in);
    out->p_res.reserve(static_cast<size_t>(nP_in) * 3);

    struct TriEmit {
        int32_t ti;
        int32_t rot;
        int32_t p_emit;
        int32_t cb, ca, copp;
    };
    std::vector<TriEmit> tri_order;
    tri_order.reserve(nT_in);

    int32_t lru[8];
    int32_t lru_len = 0;
    auto touch_lru = [&](int32_t vid) {
        int32_t pos = -1;
        for (int32_t i = 0; i < lru_len; ++i) {
            if (lru[i] == vid) { pos = i; break; }
        }
        if (pos == 0) return;
        if (pos > 0) {
            for (int32_t i = pos; i > 0; --i) lru[i] = lru[i - 1];
            lru[0] = vid;
        } else {
            int32_t end = lru_len < 8 ? lru_len++ : 7;
            for (int32_t i = end; i > 0; --i) lru[i] = lru[i - 1];
            lru[0] = vid;
        }
    };

    int32_t prev_p[3] = {0, 0, 0};
    auto emit_new_p = [&](int32_t p_raw, int32_t px0, int32_t py0, int32_t pz0) -> int32_t {
        int32_t vid = static_cast<int32_t>(id_to_p.size());
        p_to_id[p_raw] = vid;
        id_to_p.push_back(p_raw);
        int32_t vx = P_uniq[p_raw * 3 + 0];
        int32_t vy = P_uniq[p_raw * 3 + 1];
        int32_t vz = P_uniq[p_raw * 3 + 2];
        out->p_res.push_back(vx - px0);
        out->p_res.push_back(vy - py0);
        out->p_res.push_back(vz - pz0);
        prev_p[0] = vx; prev_p[1] = vy; prev_p[2] = vz;
        touch_lru(vid);
        return vid;
    };

    struct StackItem {
        int32_t pa_raw, pb_raw, popp_raw;
        int32_t va, vb, vopp;
        int32_t p_emit, ca, cb, copp;
    };
    std::vector<StackItem> stack;
    stack.reserve(nT_in);

    for (int32_t seed_t : seed_order) {
        if (visited_t[seed_t]) continue;
        visited_t[seed_t] = 1;
        int32_t p0 = T_p[seed_t * 3 + 0];
        int32_t p1 = T_p[seed_t * 3 + 1];
        int32_t p2 = T_p[seed_t * 3 + 2];
        out->opcodes.push_back(14); // SEED
        int32_t pp3[3] = {p0, p1, p2};
        int32_t vv3[3];
        for (int32_t k = 0; k < 3; ++k) {
            int32_t pp = pp3[k];
            if (p_to_id[pp] >= 0) {
                int32_t vid = p_to_id[pp];
                out->extra_idx.push_back(static_cast<uint32_t>((static_cast<int32_t>(id_to_p.size()) - 1 - vid) + 1));
                touch_lru(vid);
                vv3[k] = vid;
            } else {
                out->extra_idx.push_back(0);
                vv3[k] = emit_new_p(pp, prev_p[0], prev_p[1], prev_p[2]);
            }
        }
        int32_t emit_ti = static_cast<int32_t>(tri_order.size());
        tri_order.push_back({seed_t, 0, -1, 0, 0, 0});
        mark_edge_vid(vv3[0], vv3[1], emit_ti, 0);
        mark_edge_vid(vv3[1], vv3[2], emit_ti, 1);
        mark_edge_vid(vv3[2], vv3[0], emit_ti, 2);
        stack.push_back({p2, p0, p1, vv3[2], vv3[0], vv3[1], emit_ti, 2, 0, 1});
        stack.push_back({p1, p2, p0, vv3[1], vv3[2], vv3[0], emit_ti, 1, 2, 0});
        stack.push_back({p0, p1, p2, vv3[0], vv3[1], vv3[2], emit_ti, 0, 1, 2});

        while (!stack.empty()) {
            StackItem it = stack.back();
            stack.pop_back();
            if (dg.has(it.vb, it.va)) continue;
            auto map_it = edge_to_tris.find(edge_key(it.pb_raw, it.pa_raw));
            int32_t ti2 = -1, le2 = 0, px_raw = -1;
            if (map_it != edge_to_tris.end()) {
                for (const auto& er : map_it->second) {
                    if (!visited_t[er.ti]) {
                        ti2 = er.ti; le2 = er.le; px_raw = er.opp;
                        break;
                    }
                }
            }
            if (ti2 < 0) {
                out->opcodes.push_back(0); // BND
                continue;
            }
            visited_t[ti2] = 1;
            int32_t l_cand = open_out[it.vb].empty() ? -1 : open_out[it.vb].back();
            int32_t r_cand = open_in[it.va].empty() ? -1 : open_in[it.va].back();
            int32_t vx;
            if (p_to_id[px_raw] < 0) {
                out->opcodes.push_back(1); // C
                int32_t prx = P_uniq[it.pa_raw * 3 + 0] + P_uniq[it.pb_raw * 3 + 0] - P_uniq[it.popp_raw * 3 + 0];
                int32_t pry = P_uniq[it.pa_raw * 3 + 1] + P_uniq[it.pb_raw * 3 + 1] - P_uniq[it.popp_raw * 3 + 1];
                int32_t prz = P_uniq[it.pa_raw * 3 + 2] + P_uniq[it.pb_raw * 3 + 2] - P_uniq[it.popp_raw * 3 + 2];
                vx = emit_new_p(px_raw, prx, pry, prz);
            } else {
                vx = p_to_id[px_raw];
                if (vx == l_cand && vx == r_cand) {
                    out->opcodes.push_back(2); // E
                } else if (vx == l_cand) {
                    out->opcodes.push_back(3); // L
                } else if (vx == r_cand) {
                    out->opcodes.push_back(4); // R
                } else {
                    int32_t lpos = -1;
                    for (int32_t i = 0; i < lru_len; ++i) {
                        if (lru[i] == vx) { lpos = i; break; }
                    }
                    if (lpos >= 0) {
                        out->opcodes.push_back(static_cast<uint8_t>(5 + lpos));
                    } else {
                        out->opcodes.push_back(13); // FAR
                        out->extra_idx.push_back(static_cast<uint32_t>(static_cast<int32_t>(id_to_p.size()) - 1 - vx));
                    }
                }
                touch_lru(vx);
            }
            int32_t emit_ti2 = static_cast<int32_t>(tri_order.size());
            tri_order.push_back({ti2, le2, it.p_emit, it.cb, it.ca, it.copp});
            mark_edge_vid(it.vb, it.va, emit_ti2, 0);
            mark_edge_vid(it.va, vx, emit_ti2, 1);
            mark_edge_vid(vx, it.vb, emit_ti2, 2);
            stack.push_back({it.pa_raw, px_raw, it.pb_raw, it.va, vx, it.vb, emit_ti2, 1, 2, 0});
            stack.push_back({px_raw, it.pb_raw, it.pa_raw, vx, it.vb, it.va, emit_ti2, 2, 0, 1});
        }
    }

    int32_t nP = static_cast<int32_t>(id_to_p.size());
    out->nP = nP;
    std::vector<int32_t> out_p_uniq(static_cast<size_t>(nP) * 3);
    for (int32_t i = 0; i < nP; ++i) {
        int32_t raw = id_to_p[i];
        out_p_uniq[i * 3 + 0] = P_uniq[raw * 3 + 0];
        out_p_uniq[i * 3 + 1] = P_uniq[raw * 3 + 1];
        out_p_uniq[i * 3 + 2] = P_uniq[raw * 3 + 2];
    }

    std::vector<int32_t> out_tp(static_cast<size_t>(nT_in) * 3);
    std::vector<int32_t> Tv_ord(static_cast<size_t>(nT_in) * 3);
    for (int32_t i = 0; i < nT_in; ++i) {
        int32_t ti = tri_order[i].ti;
        int32_t rot = tri_order[i].rot;
        for (int32_t c = 0; c < 3; ++c) {
            int32_t rc = (rot + c) % 3;
            Tv_ord[i * 3 + c] = T_v[ti * 3 + rc];
            out_tp[i * 3 + c] = p_to_id[T_p[ti * 3 + rc]];
        }
    }

    // 2. Face normals (Source Engine CW outward = cross(C-A, B-A)) and corner angles
    std::vector<double> fnx(nT_in), fny(nT_in), fnz(nT_in);
    std::vector<double> fux(nT_in), fuy(nT_in), fuz(nT_in);
    std::vector<double> ang(static_cast<size_t>(nT_in) * 3);
    for (int32_t i = 0; i < nT_in; ++i) {
        int32_t a = out_tp[i * 3 + 0];
        int32_t b = out_tp[i * 3 + 1];
        int32_t c = out_tp[i * 3 + 2];
        double ax = out_p_uniq[a * 3 + 0] * pos_q, ay = out_p_uniq[a * 3 + 1] * pos_q, az = out_p_uniq[a * 3 + 2] * pos_q;
        double bx = out_p_uniq[b * 3 + 0] * pos_q, by = out_p_uniq[b * 3 + 1] * pos_q, bz = out_p_uniq[b * 3 + 2] * pos_q;
        double cx = out_p_uniq[c * 3 + 0] * pos_q, cy = out_p_uniq[c * 3 + 1] * pos_q, cz = out_p_uniq[c * 3 + 2] * pos_q;
        double e01x = bx - ax, e01y = by - ay, e01z = bz - az;
        double e12x = cx - bx, e12y = cy - by, e12z = cz - bz;
        double e20x = ax - cx, e20y = ay - cy, e20z = az - cz;
        double nx = (-e20y) * e01z - (-e20z) * e01y;
        double ny = (-e20z) * e01x - (-e20x) * e01z;
        double nz = (-e20x) * e01y - (-e20y) * e01x;
        fnx[i] = nx; fny[i] = ny; fnz[i] = nz;
        double nl = std::sqrt(nx * nx + ny * ny + nz * nz);
        if (nl > 1e-12) { fux[i] = nx / nl; fuy[i] = ny / nl; fuz[i] = nz / nl; }
        else { fux[i] = 0.0; fuy[i] = 0.0; fuz[i] = 1.0; }
        double l01 = std::max(1e-12, std::sqrt(e01x*e01x + e01y*e01y + e01z*e01z));
        double l12 = std::max(1e-12, std::sqrt(e12x*e12x + e12y*e12y + e12z*e12z));
        double l20 = std::max(1e-12, std::sqrt(e20x*e20x + e20y*e20y + e20z*e20z));
        auto clamp1 = [](double x) { return x < -1.0 ? -1.0 : (x > 1.0 ? 1.0 : x); };
        ang[i * 3 + 0] = std::acos(clamp1((e01x * (-e20x) + e01y * (-e20y) + e01z * (-e20z)) / (l01 * l20)));
        ang[i * 3 + 1] = std::acos(clamp1((e12x * (-e01x) + e12y * (-e01y) + e12z * (-e01z)) / (l12 * l01)));
        ang[i * 3 + 2] = std::acos(clamp1((e20x * (-e12x) + e20y * (-e12y) + e20z * (-e12z)) / (l20 * l12)));
    }

    // 3. Single-pass manifold edge pairing directly over dg (u = 0..nP-1, walking dg.head[u] for v > u).
    //    EXACT SAME ORDER in runtime.lua: zero second edge hash map!
    UF ufn(nT_in * 3), ufu(nT_in * 3);
    for (int32_t u = 0; u < nP; ++u) {
        for (int32_t e1 = dg.head[u]; e1 >= 0; e1 = dg.next[e1]) {
            int32_t v = dg.to[e1];
            if (v <= u) continue;
            if (dg.find_unique(u, v) != e1) continue; // non-manifold duplicate (u->v)
            int32_t e2 = dg.find_unique(v, u);
            if (e2 < 0) continue; // boundary or non-manifold duplicate (v->u)

            int32_t t1 = dg.ti[e1], k1 = dg.k[e1];
            int32_t t2 = dg.ti[e2], k2 = dg.k[e2];
            int32_t c1_a = k1, c1_b = (k1 + 1) % 3;
            int32_t c2_a = (k2 + 1) % 3, c2_b = k2; // e2 runs v->u, so u is (k2+1)%3 and v is k2!
            int32_t v1a = Tv_ord[t1 * 3 + c1_a], v1b = Tv_ord[t1 * 3 + c1_b];
            int32_t v2a = Tv_ord[t2 * 3 + c2_a], v2b = Tv_ord[t2 * 3 + c2_b];
            bool same_n = (ox_l[v1a] == ox_l[v2a] && oy_l[v1a] == oy_l[v2a] &&
                           ox_l[v1b] == ox_l[v2b] && oy_l[v1b] == oy_l[v2b]);
            out->n_edge_bits.push_back(same_n ? 0 : 1);
            if (same_n) {
                ufn.unite(t1 * 3 + c1_a, t2 * 3 + c2_a);
                ufn.unite(t1 * 3 + c1_b, t2 * 3 + c2_b);
            }
            if (!uv_free) {
                bool same_u = (u_l[v1a] == u_l[v2a] && v_l[v1a] == v_l[v2a] &&
                               u_l[v1b] == u_l[v2b] && v_l[v1b] == v_l[v2b]);
                out->uv_edge_bits.push_back(same_u ? 0 : 1);
                if (same_u) {
                    ufu.unite(t1 * 3 + c1_a, t2 * 3 + c2_a);
                    ufu.unite(t1 * 3 + c1_b, t2 * 3 + c2_b);
                }
            }
        }
    }

    // 4. Smoothing-fan continuous octahedral normal prediction (auto-select best among angle/area/unweighted)
    std::vector<int32_t> fan_id(nT_in * 3, -1);
    std::vector<int32_t> fan_first_corner;
    fan_first_corner.reserve(nP);
    std::vector<int32_t> root_to_fid(nT_in * 3, -1);
    for (int32_t c = 0; c < nT_in * 3; ++c) {
        int32_t r = ufn.find(c);
        if (root_to_fid[r] < 0) {
            root_to_fid[r] = static_cast<int32_t>(fan_first_corner.size());
            fan_first_corner.push_back(c);
        }
        fan_id[c] = root_to_fid[r];
    }
    int32_t nFans = static_cast<int32_t>(fan_first_corner.size());
    out->nFans = nFans;

    int64_t best_cost = (1LL << 62);
    int32_t best_mode = 0;
    std::vector<int32_t> best_rx(nFans), best_ry(nFans);
    std::vector<double> ax(nFans), ay(nFans), az(nFans);
    std::vector<int32_t> rx(nFans), ry(nFans);

    // Evaluate fast modes first (1=area: zero acos/sqrt in LuaJIT, 2=unweighted: zero acos),
    // and only select 0=angle when it saves > 8% residual cost (keeps 0.000 deg exact parity
    // while cutting LuaJIT normal-fan decode time dramatically!).
    static constexpr int32_t MODE_ORDER[3] = {1, 2, 0};
    for (int32_t mi_ord = 0; mi_ord < 3; ++mi_ord) {
        int32_t mode = MODE_ORDER[mi_ord];
        std::fill(ax.begin(), ax.end(), 0.0);
        std::fill(ay.begin(), ay.end(), 0.0);
        std::fill(az.begin(), az.end(), 0.0);
        for (int32_t c = 0; c < nT_in * 3; ++c) {
            int32_t ti = c / 3;
            int32_t fid = fan_id[c];
            if (mode == 0) {
                double w = ang[c];
                ax[fid] += fux[ti] * w; ay[fid] += fuy[ti] * w; az[fid] += fuz[ti] * w;
            } else if (mode == 1) {
                ax[fid] += fnx[ti]; ay[fid] += fny[ti]; az[fid] += fnz[ti];
            } else {
                ax[fid] += fux[ti]; ay[fid] += fuy[ti]; az[fid] += fuz[ti];
            }
        }
        int64_t cost = 0;
        for (int32_t f = 0; f < nFans; ++f) {
            double l = std::sqrt(ax[f]*ax[f] + ay[f]*ay[f] + az[f]*az[f]);
            double pxn = l > 1e-12 ? ax[f] / l : 0.0;
            double pyn = l > 1e-12 ? ay[f] / l : 0.0;
            double pzn = l > 1e-12 ? az[f] / l : 1.0;
            int32_t pox, poy;
            vec_to_oct_f64(pxn, pyn, pzn, pox, poy);
            int32_t tv = Tv_ord[fan_first_corner[f]];
            int32_t dx = ox_l[tv] - pox;
            int32_t dy = oy_l[tv] - poy;
            if (normal_deadzone > 0 && std::abs(dx) <= normal_deadzone && std::abs(dy) <= normal_deadzone) {
                dx = 0; dy = 0;
            }
            rx[f] = dx; ry[f] = dy;
            cost += (dx == 0 ? 1 : (3 + std::abs(dx))) + (dy == 0 ? 1 : (3 + std::abs(dy)));
        }
        bool better = (mode == 0) ? (cost * 100 < best_cost * 92) : (cost < best_cost);
        if (better) {
            best_cost = cost;
            best_mode = mode;
            best_rx = rx;
            best_ry = ry;
        }
    }
    out->norm_mode = best_mode;
    out->n_res_x = std::move(best_rx);
    out->n_res_y = std::move(best_ry);

    // 5. UV-island roots + 3D-guided conformal prediction
    if (!uv_free) {
        std::vector<int32_t> uv_id(nT_in * 3, -1);
        std::vector<int32_t> root_to_uid(nT_in * 3, -1);
        int32_t nUF = 0;
        for (int32_t c = 0; c < nT_in * 3; ++c) {
            int32_t r = ufu.find(c);
            if (root_to_uid[r] < 0) root_to_uid[r] = nUF++;
            uv_id[c] = root_to_uid[r];
        }
        out->nUVFans = nUF;
        out->uv_res_u.reserve(nUF);
        out->uv_res_v.reserve(nUF);
        std::vector<uint8_t> uv_seen(nUF, 0);
        std::vector<int32_t> uv_val_u(nUF, 0), uv_val_v(nUF, 0);
        int32_t prev_u = 0, prev_v = 0;

        for (int32_t ti = 0; ti < nT_in; ++ti) {
            const auto& te = tri_order[ti];
            for (int32_t c = 0; c < 3; ++c) {
                int32_t uid = uv_id[ti * 3 + c];
                if (uv_seen[uid]) continue;
                uv_seen[uid] = 1;
                int32_t tv = Tv_ord[ti * 3 + c];
                int32_t au = u_l[tv], av = v_l[tv];
                int32_t pu = prev_u, pv = prev_v;
                if (c == 2 && te.p_emit >= 0) {
                    int32_t r0 = uv_id[ti * 3 + 0], r1 = uv_id[ti * 3 + 1];
                    int32_t pr0 = uv_id[te.p_emit * 3 + te.cb];
                    int32_t pr1 = uv_id[te.p_emit * 3 + te.ca];
                    int32_t pro = uv_id[te.p_emit * 3 + te.copp];
                    if (r0 == pr0 && r1 == pr1 && uv_seen[pro]) {
                        int32_t ua = uv_val_u[r0], va = uv_val_v[r0];
                        int32_t ub = uv_val_u[r1], vb = uv_val_v[r1];
                        int32_t uo = uv_val_u[pro], vo = uv_val_v[pro];
                        int32_t pa = out_tp[ti * 3 + 0];
                        int32_t pb = out_tp[ti * 3 + 1];
                        int32_t px = out_tp[ti * 3 + 2];
                        double e3x = (out_p_uniq[pb*3+0] - out_p_uniq[pa*3+0]) * pos_q;
                        double e3y = (out_p_uniq[pb*3+1] - out_p_uniq[pa*3+1]) * pos_q;
                        double e3z = (out_p_uniq[pb*3+2] - out_p_uniq[pa*3+2]) * pos_q;
                        double e3_l2 = e3x*e3x + e3y*e3y + e3z*e3z;
                        if (e3_l2 > 1e-12) {
                            double vx = (out_p_uniq[px*3+0] - out_p_uniq[pa*3+0]) * pos_q;
                            double vy = (out_p_uniq[px*3+1] - out_p_uniq[pa*3+1]) * pos_q;
                            double vz = (out_p_uniq[px*3+2] - out_p_uniq[pa*3+2]) * pos_q;
                            double alpha = (vx*e3x + vy*e3y + vz*e3z) / e3_l2;
                            double pxx = vx - alpha * e3x, pxy = vy - alpha * e3y, pxz = vz - alpha * e3z;
                            double lx = std::sqrt(pxx*pxx + pxy*pxy + pxz*pxz);
                            double du = static_cast<double>(ub - ua), dv = static_cast<double>(vb - va);
                            double uor = static_cast<double>(uo - ua), vor = static_cast<double>(vo - va);
                            double cross_o = du * vor - dv * uor;
                            double dupx = cross_o < 0.0 ? -dv : dv;
                            double dupy = cross_o < 0.0 ? du : -du;
                            double sc = lx / std::sqrt(e3_l2);
                            pu = round_half_away(ua + alpha * du + sc * dupx);
                            pv = round_half_away(va + alpha * dv + sc * dupy);
                        } else {
                            pu = ua + ub - uo;
                            pv = va + vb - vo;
                        }
                    }
                }
                out->uv_res_u.push_back(au - pu);
                out->uv_res_v.push_back(av - pv);
                uv_val_u[uid] = au; uv_val_v[uid] = av;
                prev_u = au; prev_v = av;
            }
        }
    }
    return out;
}

GMOS_V9_EXPORT void gmos_v9_get_sizes(void* h, int32_t* sizes_out) {
    auto* g = static_cast<GroupOut*>(h);
    sizes_out[0] = g->nT;
    sizes_out[1] = g->nP;
    sizes_out[2] = g->nFans;
    sizes_out[3] = g->nUVFans;
    sizes_out[4] = g->norm_mode;
    sizes_out[5] = static_cast<int32_t>(g->opcodes.size());
    sizes_out[6] = static_cast<int32_t>(g->extra_idx.size());
    sizes_out[7] = static_cast<int32_t>(g->n_edge_bits.size());
    sizes_out[8] = static_cast<int32_t>(g->uv_edge_bits.size());
}

GMOS_V9_EXPORT void gmos_v9_copy_out(
    void* h, uint8_t* opcodes, uint32_t* extra_idx, int32_t* p_res,
    uint8_t* n_bits, int32_t* n_rx, int32_t* n_ry,
    uint8_t* uv_bits, int32_t* uv_ru, int32_t* uv_rv)
{
    auto* g = static_cast<GroupOut*>(h);
    if (!g->opcodes.empty()) std::memcpy(opcodes, g->opcodes.data(), g->opcodes.size());
    if (!g->extra_idx.empty()) std::memcpy(extra_idx, g->extra_idx.data(), g->extra_idx.size() * 4);
    if (!g->p_res.empty()) std::memcpy(p_res, g->p_res.data(), g->p_res.size() * 4);
    if (!g->n_edge_bits.empty()) std::memcpy(n_bits, g->n_edge_bits.data(), g->n_edge_bits.size());
    if (!g->n_res_x.empty()) std::memcpy(n_rx, g->n_res_x.data(), g->n_res_x.size() * 4);
    if (!g->n_res_y.empty()) std::memcpy(n_ry, g->n_res_y.data(), g->n_res_y.size() * 4);
    if (!g->uv_edge_bits.empty()) std::memcpy(uv_bits, g->uv_edge_bits.data(), g->uv_edge_bits.size());
    if (!g->uv_res_u.empty()) std::memcpy(uv_ru, g->uv_res_u.data(), g->uv_res_u.size() * 4);
    if (!g->uv_res_v.empty()) std::memcpy(uv_rv, g->uv_res_v.data(), g->uv_res_v.size() * 4);
}

GMOS_V9_EXPORT void gmos_v9_free(void* h) {
    delete static_cast<GroupOut*>(h);
}

// Fast native decoder (used by model_stream/geometry.py and encoder.decode() — mirrors runtime.lua!)
GMOS_V9_EXPORT void* gmos_v9_decode_group(
    int32_t nT, int32_t nP, int32_t nF, int32_t nUF,
    int32_t norm_mode, int32_t uv_free, double pos_q, double uv_q,
    int32_t nop, const uint8_t* op,
    int32_t nex, const uint32_t* ex,
    const int32_t* px_r, const int32_t* py_r, const int32_t* pz_r,
    int32_t nnb, const uint8_t* nb,
    const int32_t* nrx, const int32_t* nry,
    int32_t nub, const uint8_t* ub,
    const int32_t* uru, const int32_t* urv,
    int32_t want_normals)
{
    (void)nF; (void)nUF; (void)nex; (void)nnb; (void)nub;
    auto* out = new DecOut();
    out->nT = nT;
    out->nP = nP;
    if (nT <= 0 || nP <= 0) return out;

    std::vector<int32_t> IX(nP), IY(nP), IZ(nP);
    std::vector<double> PX(nP), PY(nP), PZ(nP);
    std::vector<int32_t> T0(nT), T1(nT), T2(nT);
    std::vector<int32_t> p_emit(nT, -1), p_cb(nT, 0), p_ca(nT, 0), p_copp(nT, 0);

    DirGraph dg(nP, nT * 3);
    std::vector<std::vector<int32_t>> open_out(nP), open_in(nP);
    auto mark_edge = [&](int32_t u, int32_t v, int32_t ti, int32_t ek) {
        bool had_rev = dg.has(v, u);
        dg.add(u, v, ti, ek);
        if (had_rev) {
            auto& oo = open_out[v];
            for (int32_t i = static_cast<int32_t>(oo.size()) - 1; i >= 0; --i) {
                if (oo[i] == u) { oo.erase(oo.begin() + i); break; }
            }
            auto& oi = open_in[u];
            for (int32_t i = static_cast<int32_t>(oi.size()) - 1; i >= 0; --i) {
                if (oi[i] == v) { oi.erase(oi.begin() + i); break; }
            }
        } else {
            open_out[u].push_back(v);
            open_in[v].push_back(u);
        }
    };

    int32_t lru[8];
    int32_t lru_len = 0;
    auto touch_lru = [&](int32_t vid) {
        int32_t pos = -1;
        for (int32_t i = 0; i < lru_len; ++i) if (lru[i] == vid) { pos = i; break; }
        if (pos == 0) return;
        if (pos > 0) {
            for (int32_t i = pos; i > 0; --i) lru[i] = lru[i - 1];
            lru[0] = vid;
        } else {
            int32_t end = lru_len < 8 ? lru_len++ : 7;
            for (int32_t i = end; i > 0; --i) lru[i] = lru[i - 1];
            lru[0] = vid;
        }
    };

    struct Stk { int32_t pa, pb, popp, pe, ca, cb, co; };
    std::vector<Stk> stk;
    stk.reserve(nT);

    int32_t op_c = 0, ex_c = 0, p_c = 0, next_v = 0, t_c = 0;
    int32_t prevx = 0, prevy = 0, prevz = 0;
    while (op_c < nop) {
        uint8_t code = op[op_c++];
        if (code == 14) {
            int32_t vv[3];
            for (int32_t k = 0; k < 3; ++k) {
                uint32_t ec = ex[ex_c++];
                int32_t vid;
                if (ec == 0) {
                    vid = next_v++;
                    int32_t vx = prevx + px_r[p_c];
                    int32_t vy = prevy + py_r[p_c];
                    int32_t vz = prevz + pz_r[p_c];
                    ++p_c;
                    IX[vid] = vx; IY[vid] = vy; IZ[vid] = vz;
                    PX[vid] = vx * pos_q; PY[vid] = vy * pos_q; PZ[vid] = vz * pos_q;
                    prevx = vx; prevy = vy; prevz = vz;
                } else {
                    vid = next_v - static_cast<int32_t>(ec);
                }
                touch_lru(vid);
                vv[k] = vid;
            }
            int32_t ti = t_c++;
            T0[ti] = vv[0]; T1[ti] = vv[1]; T2[ti] = vv[2];
            mark_edge(vv[0], vv[1], ti, 0);
            mark_edge(vv[1], vv[2], ti, 1);
            mark_edge(vv[2], vv[0], ti, 2);
            stk.push_back({vv[2], vv[0], vv[1], ti, 2, 0, 1});
            stk.push_back({vv[1], vv[2], vv[0], ti, 1, 2, 0});
            stk.push_back({vv[0], vv[1], vv[2], ti, 0, 1, 2});
            while (!stk.empty()) {
                Stk it = stk.back(); stk.pop_back();
                if (dg.has(it.pb, it.pa)) continue;
                uint8_t op2 = op[op_c++];
                if (op2 == 0) continue;
                int32_t vx;
                if (op2 == 1) {
                    vx = next_v++;
                    int32_t rx = IX[it.pa] + IX[it.pb] - IX[it.popp] + px_r[p_c];
                    int32_t ry = IY[it.pa] + IY[it.pb] - IY[it.popp] + py_r[p_c];
                    int32_t rz = IZ[it.pa] + IZ[it.pb] - IZ[it.popp] + pz_r[p_c];
                    ++p_c;
                    IX[vx] = rx; IY[vx] = ry; IZ[vx] = rz;
                    PX[vx] = rx * pos_q; PY[vx] = ry * pos_q; PZ[vx] = rz * pos_q;
                    prevx = rx; prevy = ry; prevz = rz;
                } else if (op2 == 2 || op2 == 3) {
                    vx = open_out[it.pb].back();
                } else if (op2 == 4) {
                    vx = open_in[it.pa].back();
                } else if (op2 <= 12) {
                    vx = lru[op2 - 5];
                } else {
                    vx = next_v - 1 - static_cast<int32_t>(ex[ex_c++]);
                }
                touch_lru(vx);
                int32_t ti2 = t_c++;
                T0[ti2] = it.pb; T1[ti2] = it.pa; T2[ti2] = vx;
                p_emit[ti2] = it.pe; p_cb[ti2] = it.cb; p_ca[ti2] = it.ca; p_copp[ti2] = it.co;
                mark_edge(it.pb, it.pa, ti2, 0);
                mark_edge(it.pa, vx, ti2, 1);
                mark_edge(vx, it.pb, ti2, 2);
                stk.push_back({it.pa, vx, it.pb, ti2, 1, 2, 0});
                stk.push_back({vx, it.pb, it.pa, ti2, 2, 0, 1});
            }
        }
    }

    out->pos.resize(static_cast<size_t>(nP) * 3);
    for (int32_t i = 0; i < nP; ++i) {
        out->pos[i * 3 + 0] = static_cast<float>(PX[i]);
        out->pos[i * 3 + 1] = static_cast<float>(PY[i]);
        out->pos[i * 3 + 2] = static_cast<float>(PZ[i]);
    }
    out->tris.resize(static_cast<size_t>(nT) * 3);
    for (int32_t i = 0; i < nT; ++i) {
        out->tris[i * 3 + 0] = T0[i];
        out->tris[i * 3 + 1] = T1[i];
        out->tris[i * 3 + 2] = T2[i];
    }

    int32_t nC = nT * 3;
    UF ufn(want_normals ? nC : 1), ufu(uv_free ? 1 : nC);
    int32_t nb_c = 0, ub_c = 0;
    if (want_normals || !uv_free) {
        for (int32_t u = 0; u < nP; ++u) {
            for (int32_t e1 = dg.head[u]; e1 >= 0; e1 = dg.next[e1]) {
                int32_t v = dg.to[e1];
                if (v <= u) continue;
                if (dg.find_unique(u, v) != e1) continue;
                int32_t e2 = dg.find_unique(v, u);
                if (e2 < 0) continue;
                int32_t t1 = dg.ti[e1], k1 = dg.k[e1];
                int32_t t2 = dg.ti[e2], k2 = dg.k[e2];
                int32_t c1_a = k1, c1_b = (k1 + 1) % 3;
                int32_t c2_a = (k2 + 1) % 3, c2_b = k2;
                if (want_normals) {
                    if (nb[nb_c] == 0) {
                        ufn.unite(t1 * 3 + c1_a, t2 * 3 + c2_a);
                        ufn.unite(t1 * 3 + c1_b, t2 * 3 + c2_b);
                    }
                    ++nb_c;
                }
                if (!uv_free) {
                    if (ub[ub_c] == 0) {
                        ufu.unite(t1 * 3 + c1_a, t2 * 3 + c2_a);
                        ufu.unite(t1 * 3 + c1_b, t2 * 3 + c2_b);
                    }
                    ++ub_c;
                }
            }
        }
    }

    if (want_normals) {
        std::vector<double> fnx(nT), fny(nT), fnz(nT), fux(nT), fuy(nT), fuz(nT);
        std::vector<double> ang(norm_mode == 0 ? nC : 1);
        for (int32_t i = 0; i < nT; ++i) {
            int32_t a = T0[i], b = T1[i], c = T2[i];
            double e01x = PX[b] - PX[a], e01y = PY[b] - PY[a], e01z = PZ[b] - PZ[a];
            double e20x = PX[a] - PX[c], e20y = PY[a] - PY[c], e20z = PZ[a] - PZ[c];
            double nx = (-e20y) * e01z - (-e20z) * e01y;
            double ny = (-e20z) * e01x - (-e20x) * e01z;
            double nz = (-e20x) * e01y - (-e20y) * e01x;
            fnx[i] = nx; fny[i] = ny; fnz[i] = nz;
            double nl = std::sqrt(nx*nx + ny*ny + nz*nz);
            if (nl > 1e-12) { fux[i] = nx / nl; fuy[i] = ny / nl; fuz[i] = nz / nl; }
            else { fux[i] = 0.0; fuy[i] = 0.0; fuz[i] = 1.0; }
            if (norm_mode == 0) {
                double e12x = PX[c] - PX[b], e12y = PY[c] - PY[b], e12z = PZ[c] - PZ[b];
                double l01 = std::max(1e-12, std::sqrt(e01x*e01x + e01y*e01y + e01z*e01z));
                double l12 = std::max(1e-12, std::sqrt(e12x*e12x + e12y*e12y + e12z*e12z));
                double l20 = std::max(1e-12, std::sqrt(e20x*e20x + e20y*e20y + e20z*e20z));
                auto clamp1 = [](double x) { return x < -1.0 ? -1.0 : (x > 1.0 ? 1.0 : x); };
                ang[i * 3 + 0] = std::acos(clamp1((e01x * (-e20x) + e01y * (-e20y) + e01z * (-e20z)) / (l01 * l20)));
                ang[i * 3 + 1] = std::acos(clamp1((e12x * (-e01x) + e12y * (-e01y) + e12z * (-e01z)) / (l12 * l01)));
                ang[i * 3 + 2] = std::acos(clamp1((e20x * (-e12x) + e20y * (-e12y) + e20z * (-e12z)) / (l20 * l12)));
            }
        }
        std::vector<int32_t> root_to_fid(nC, -1), fid_of_c(nC);
        std::vector<double> ax, ay, az;
        for (int32_t c = 0; c < nC; ++c) {
            int32_t r = ufn.find(c);
            int32_t fid = root_to_fid[r];
            if (fid < 0) {
                fid = static_cast<int32_t>(ax.size());
                root_to_fid[r] = fid;
                ax.push_back(0.0); ay.push_back(0.0); az.push_back(0.0);
            }
            fid_of_c[c] = fid;
            int32_t ti = c / 3;
            if (norm_mode == 0) { double w = ang[c]; ax[fid] += fux[ti]*w; ay[fid] += fuy[ti]*w; az[fid] += fuz[ti]*w; }
            else if (norm_mode == 1) { ax[fid] += fnx[ti]; ay[fid] += fny[ti]; az[fid] += fnz[ti]; }
            else { ax[fid] += fux[ti]; ay[fid] += fuy[ti]; az[fid] += fuz[ti]; }
        }
        int32_t nf = static_cast<int32_t>(ax.size());
        std::vector<float> fx(nf), fy(nf), fz(nf);
        for (int32_t f = 0; f < nf; ++f) {
            double l = std::sqrt(ax[f]*ax[f] + ay[f]*ay[f] + az[f]*az[f]);
            double pxn = l > 1e-12 ? ax[f] / l : 0.0;
            double pyn = l > 1e-12 ? ay[f] / l : 0.0;
            double pzn = l > 1e-12 ? az[f] / l : 1.0;
            int32_t pox, poy;
            vec_to_oct_f64(pxn, pyn, pzn, pox, poy);
            double dx, dy, dz;
            oct_to_vec_f64(pox + nrx[f], poy + nry[f], dx, dy, dz);
            fx[f] = static_cast<float>(dx); fy[f] = static_cast<float>(dy); fz[f] = static_cast<float>(dz);
        }
        out->nrm.resize(static_cast<size_t>(nC) * 3);
        for (int32_t c = 0; c < nC; ++c) {
            int32_t f = fid_of_c[c];
            out->nrm[c * 3 + 0] = fx[f]; out->nrm[c * 3 + 1] = fy[f]; out->nrm[c * 3 + 2] = fz[f];
        }
    }

    out->uv.resize(static_cast<size_t>(nC) * 2);
    if (uv_free) {
        for (int32_t ti = 0; ti < nT; ++ti) {
            int32_t pp[3] = {T0[ti], T1[ti], T2[ti]};
            for (int32_t k = 0; k < 3; ++k) {
                int32_t c = ti * 3 + k;
                out->uv[c * 2 + 0] = static_cast<float>((PX[pp[k]] + PY[pp[k]]) * 0.05);
                out->uv[c * 2 + 1] = static_cast<float>(PZ[pp[k]] * 0.05);
            }
        }
    } else {
        std::vector<int32_t> root_to_uid(nC, -1), uid_of_c(nC);
        int32_t nuf = 0;
        for (int32_t c = 0; c < nC; ++c) {
            int32_t r = ufu.find(c);
            if (root_to_uid[r] < 0) root_to_uid[r] = nuf++;
            uid_of_c[c] = root_to_uid[r];
        }
        std::vector<uint8_t> seen(nuf, 0);
        std::vector<int32_t> u_v(nuf, 0), v_v(nuf, 0);
        int32_t prev_u = 0, prev_v = 0, uf_c = 0;
        for (int32_t ti = 0; ti < nT; ++ti) {
            int32_t pe = p_emit[ti];
            for (int32_t c = 0; c < 3; ++c) {
                int32_t uid = uid_of_c[ti * 3 + c];
                if (seen[uid]) continue;
                seen[uid] = 1;
                int32_t pu = prev_u, pv = prev_v;
                if (c == 2 && pe >= 0) {
                    int32_t r0 = uid_of_c[ti * 3 + 0], r1 = uid_of_c[ti * 3 + 1];
                    int32_t pr0 = uid_of_c[pe * 3 + p_cb[ti]];
                    int32_t pr1 = uid_of_c[pe * 3 + p_ca[ti]];
                    int32_t pro = uid_of_c[pe * 3 + p_copp[ti]];
                    if (r0 == pr0 && r1 == pr1 && seen[pro]) {
                        int32_t ua = u_v[r0], va = v_v[r0], ub = u_v[r1], vb = v_v[r1], uo = u_v[pro], vo = v_v[pro];
                        int32_t pa = T0[ti], pb = T1[ti], px = T2[ti];
                        double e3x = PX[pb] - PX[pa], e3y = PY[pb] - PY[pa], e3z = PZ[pb] - PZ[pa];
                        double e3_l2 = e3x*e3x + e3y*e3y + e3z*e3z;
                        if (e3_l2 > 1e-12) {
                            double vx = PX[px] - PX[pa], vy = PY[px] - PY[pa], vz = PZ[px] - PZ[pa];
                            double alpha = (vx*e3x + vy*e3y + vz*e3z) / e3_l2;
                            double pxx = vx - alpha*e3x, pxy = vy - alpha*e3y, pxz = vz - alpha*e3z;
                            double lx = std::sqrt(pxx*pxx + pxy*pxy + pxz*pxz);
                            double du = static_cast<double>(ub - ua), dv = static_cast<double>(vb - va);
                            double cross_o = du * (vo - va) - dv * (uo - ua);
                            double dupx = cross_o < 0.0 ? -dv : dv;
                            double dupy = cross_o < 0.0 ? du : -du;
                            double sc = lx / std::sqrt(e3_l2);
                            pu = round_half_away(ua + alpha * du + sc * dupx);
                            pv = round_half_away(va + alpha * dv + sc * dupy);
                        } else {
                            pu = ua + ub - uo; pv = va + vb - vo;
                        }
                    }
                }
                int32_t au = pu + uru[uf_c], av = pv + urv[uf_c];
                ++uf_c;
                u_v[uid] = au; v_v[uid] = av;
                prev_u = au; prev_v = av;
            }
        }
        for (int32_t c = 0; c < nC; ++c) {
            int32_t uid = uid_of_c[c];
            out->uv[c * 2 + 0] = static_cast<float>(u_v[uid] * uv_q);
            out->uv[c * 2 + 1] = static_cast<float>(v_v[uid] * uv_q);
        }
    }
    return out;
}

GMOS_V9_EXPORT void gmos_v9_decode_copy(
    void* h, float* pos_out, int32_t* tris_out, float* nrm_out, float* uv_out)
{
    auto* d = static_cast<DecOut*>(h);
    if (pos_out && !d->pos.empty()) std::memcpy(pos_out, d->pos.data(), d->pos.size() * sizeof(float));
    if (tris_out && !d->tris.empty()) std::memcpy(tris_out, d->tris.data(), d->tris.size() * sizeof(int32_t));
    if (nrm_out && !d->nrm.empty()) std::memcpy(nrm_out, d->nrm.data(), d->nrm.size() * sizeof(float));
    if (uv_out && !d->uv.empty()) std::memcpy(uv_out, d->uv.data(), d->uv.size() * sizeof(float));
}

GMOS_V9_EXPORT void gmos_v9_decode_free(void* h) {
    delete static_cast<DecOut*>(h);
}

}  // extern "C"
