#!/usr/bin/env bash
# Build all 6 Linux x86_64 native shared libraries for SourceAddonOptimizer.
#
# Outputs:
#   tools/models/libgmos_v9_native.so
#   tools/textures/libgmot_v3_native.so
#   tools/audio/libgmoa_native.so
#   tools/meshopt/libmeshopt_simplify.so
#   tools/vtx/libmeshopt_stripify.so
#   tools/vtx/libmeshopt_vcache.so
#
# Usage:
#   bash scripts/build_linux_native.sh
#   MESHOPT_SRC=~/gmod-optimizer/third_party/meshoptimizer bash scripts/build_linux_native.sh
#
# Optional env vars:
#   CXX           C++ compiler (default: g++)
#   MESHOPT_SRC   Path to full meshoptimizer source tree (containing src/stripifier.cpp)
#   MESHOPT_TAG   Git tag to fetch if MESHOPT_SRC is not provided/found (default: v1.2)

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CXX="${CXX:-g++}"
MESHOPT_TAG="${MESHOPT_TAG:-v1.2}"

if ! command -v "$CXX" >/dev/null 2>&1; then
    echo "[ERROR] C++ compiler not found: $CXX (install g++ >= 13)" >&2
    exit 1
fi

echo "== SourceAddonOptimizer Linux native build =="
echo "Repo:     $REPO_ROOT"
echo "Compiler: $("$CXX" --version | head -n 1)"

mkdir -p \
    "$REPO_ROOT/tools/models" \
    "$REPO_ROOT/tools/textures" \
    "$REPO_ROOT/tools/audio" \
    "$REPO_ROOT/tools/meshopt" \
    "$REPO_ROOT/tools/vtx"

BUILD_TMP="$(mktemp -d "${TMPDIR:-/tmp}/gmo_linux_native.XXXXXX")"
trap 'rm -rf "$BUILD_TMP"' EXIT

# Locate full meshoptimizer source tree (needed for stripifier.cpp and optional vcache/simplify).
resolve_meshopt_src() {
    local candidates=()
    if [ -n "${MESHOPT_SRC:-}" ]; then
        candidates+=("$MESHOPT_SRC")
    fi
    candidates+=(
        "$HOME/gmod-optimizer/third_party/meshoptimizer"
        "$REPO_ROOT/third_party/meshoptimizer"
        "$REPO_ROOT/build/meshoptimizer-${MESHOPT_TAG}"
    )
    for d in "${candidates[@]}"; do
        if [ -f "$d/src/stripifier.cpp" ] && [ -f "$d/src/meshoptimizer.h" ]; then
            echo "$d"
            return 0
        fi
    done

    local fetch_dir="$REPO_ROOT/build/meshoptimizer-${MESHOPT_TAG}"
    echo "[meshoptimizer] stripifier.cpp not found locally; fetching ${MESHOPT_TAG} into $fetch_dir ..." >&2
    mkdir -p "$REPO_ROOT/build"
    rm -rf "$fetch_dir"
    git clone --depth 1 --branch "$MESHOPT_TAG" \
        https://github.com/zeux/meshoptimizer.git "$fetch_dir" >&2
    if [ ! -f "$fetch_dir/src/stripifier.cpp" ]; then
        echo "[ERROR] Failed to obtain meshoptimizer stripifier.cpp in $fetch_dir" >&2
        exit 1
    fi
    echo "$fetch_dir"
}

MESHOPT_FULL="$(resolve_meshopt_src)"
echo "meshopt:  $MESHOPT_FULL"

# 1) libgmos_v9_native.so (GMOS v9/v10 geometry stream codec)
echo "[1/6] Building tools/models/libgmos_v9_native.so ..."
"$CXX" -std=c++17 -O3 -shared -fPIC -fvisibility=hidden -Wall \
    "$REPO_ROOT/native/gmos_v9_cpp/gmos_v9_native.cpp" \
    -o "$REPO_ROOT/tools/models/libgmos_v9_native.so" \
    -lm

# 2) libgmot_v3_native.so (GMOT v3 8x8 Intra-DCT + SSIM, two-TU SSE2/AVX2 runtime dispatch)
# NOTE: -ffp-contract=off (and no -mfma) keeps AVX2 and SSE2/NumPy IEEE-754 parity exact.
echo "[2/6] Building tools/textures/libgmot_v3_native.so ..."
"$CXX" -std=c++17 -O3 -fPIC -ffp-contract=off -fvisibility=hidden -DGMOT3_BUILDING_DLL -Wall \
    -I"$REPO_ROOT/native/gmot_v3_cpp" \
    -c "$REPO_ROOT/native/gmot_v3_cpp/gmot_v3_core.cpp" \
    -o "$BUILD_TMP/gmot_v3_core.o"
"$CXX" -std=c++17 -O3 -fPIC -mavx2 -ffp-contract=off -fvisibility=hidden -DGMOT3_BUILDING_DLL -Wall \
    -I"$REPO_ROOT/native/gmot_v3_cpp" \
    -c "$REPO_ROOT/native/gmot_v3_cpp/gmot_v3_avx2.cpp" \
    -o "$BUILD_TMP/gmot_v3_avx2.o"
"$CXX" -shared -fPIC \
    "$BUILD_TMP/gmot_v3_core.o" \
    "$BUILD_TMP/gmot_v3_avx2.o" \
    -o "$REPO_ROOT/tools/textures/libgmot_v3_native.so" \
    -lm

# 3) libgmoa_native.so (GMOA v2.1 MDCT audio codec + PEAQ-NMR + MS-ADPCM)
echo "[3/6] Building tools/audio/libgmoa_native.so ..."
"$CXX" -std=c++17 -O3 -shared -fPIC -fvisibility=hidden -pthread -DGMOA_NATIVE_EXPORTS -Wall \
    -I"$REPO_ROOT/native/gmoa_cpp" \
    "$REPO_ROOT/native/gmoa_cpp/gmoa_native.cpp" \
    -o "$REPO_ROOT/tools/audio/libgmoa_native.so" \
    -lm

# 4) libmeshopt_simplify.so (meshoptimizer simplifier + indexgenerator)
echo "[4/6] Building tools/meshopt/libmeshopt_simplify.so ..."
SIMP_SRC="$REPO_ROOT/third_party/meshoptimizer/src"
if [ ! -f "$SIMP_SRC/simplifier.cpp" ]; then
    SIMP_SRC="$MESHOPT_FULL/src"
fi
SIMP_FILES=(
    "$SIMP_SRC/simplifier.cpp"
    "$SIMP_SRC/indexgenerator.cpp"
)
if [ -f "$SIMP_SRC/allocator.cpp" ]; then
    SIMP_FILES+=("$SIMP_SRC/allocator.cpp")
fi
"$CXX" -std=c++17 -O3 -shared -fPIC -fvisibility=hidden \
    '-DMESHOPTIMIZER_API=__attribute__((visibility("default")))' \
    -I"$SIMP_SRC" \
    "${SIMP_FILES[@]}" \
    -o "$REPO_ROOT/tools/meshopt/libmeshopt_simplify.so" \
    -lm

# 5) libmeshopt_stripify.so (VTX TRI_STRIP wrapper + meshoptimizer stripifier)
echo "[5/6] Building tools/vtx/libmeshopt_stripify.so ..."
STRIP_FILES=(
    "$REPO_ROOT/tools/vtx/meshopt_stripify_wrapper.cpp"
    "$MESHOPT_FULL/src/stripifier.cpp"
)
if [ -f "$MESHOPT_FULL/src/allocator.cpp" ]; then
    STRIP_FILES+=("$MESHOPT_FULL/src/allocator.cpp")
fi
"$CXX" -std=c++17 -O3 -shared -fPIC -fvisibility=hidden \
    -I"$MESHOPT_FULL/src" \
    "${STRIP_FILES[@]}" \
    -o "$REPO_ROOT/tools/vtx/libmeshopt_stripify.so" \
    -lm

# 6) libmeshopt_vcache.so (VTX strip vertex-cache wrapper + meshoptimizer vcacheoptimizer)
echo "[6/6] Building tools/vtx/libmeshopt_vcache.so ..."
if [ -f "$MESHOPT_FULL/src/vcacheoptimizer.cpp" ]; then
    VCACHE_SRC="$MESHOPT_FULL/src"
else
    VCACHE_SRC="$REPO_ROOT/third_party/meshoptimizer-v1.1/src"
fi
VCACHE_FILES=(
    "$REPO_ROOT/tools/vtx/meshopt_vcache_wrapper.cpp"
    "$VCACHE_SRC/vcacheoptimizer.cpp"
)
if [ -f "$VCACHE_SRC/allocator.cpp" ]; then
    VCACHE_FILES+=("$VCACHE_SRC/allocator.cpp")
fi
"$CXX" -std=c++17 -O3 -shared -fPIC -fvisibility=hidden \
    -I"$VCACHE_SRC" \
    "${VCACHE_FILES[@]}" \
    -o "$REPO_ROOT/tools/vtx/libmeshopt_vcache.so" \
    -lm

# Verify all 6 outputs exist and export their required C ABI entry points.
verify_so() {
    local so_path="$1"
    shift
    if [ ! -s "$so_path" ]; then
        echo "[ERROR] Missing or empty shared library: $so_path" >&2
        exit 1
    fi
    if command -v nm >/dev/null 2>&1; then
        local syms
        syms="$(nm -D --defined-only "$so_path" 2>/dev/null || true)"
        for sym in "$@"; do
            if ! printf '%s\n' "$syms" | grep -qE "[[:space:]]${sym}\$"; then
                echo "[ERROR] Expected symbol '${sym}' not exported by $so_path" >&2
                exit 1
            fi
        done
    fi
}

verify_so "$REPO_ROOT/tools/models/libgmos_v9_native.so" gmos_v9_abi_version gmos_v9_encode_group gmos_v9_decode_group
verify_so "$REPO_ROOT/tools/textures/libgmot_v3_native.so" gmot3_abi_version gmot3_encode_intra8 gmot3_ssim_psnr_rgb
verify_so "$REPO_ROOT/tools/audio/libgmoa_native.so" gmoa_abi_version gmoa_encode_pcm16 gmoa_decode_mem gmoa_eval_nmr_pcm16
verify_so "$REPO_ROOT/tools/meshopt/libmeshopt_simplify.so" meshopt_simplifyWithAttributes meshopt_simplifySloppy
verify_so "$REPO_ROOT/tools/vtx/libmeshopt_stripify.so" probe_stripify_bound probe_stripify probe_unstripify_bound probe_unstripify
verify_so "$REPO_ROOT/tools/vtx/libmeshopt_vcache.so" probe_vcache_strip

echo "== Built and verified all 6 Linux shared libraries =="
ls -lh \
    "$REPO_ROOT/tools/models/libgmos_v9_native.so" \
    "$REPO_ROOT/tools/textures/libgmot_v3_native.so" \
    "$REPO_ROOT/tools/audio/libgmoa_native.so" \
    "$REPO_ROOT/tools/meshopt/libmeshopt_simplify.so" \
    "$REPO_ROOT/tools/vtx/libmeshopt_stripify.so" \
    "$REPO_ROOT/tools/vtx/libmeshopt_vcache.so"
