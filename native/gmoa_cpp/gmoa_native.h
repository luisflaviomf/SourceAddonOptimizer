#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef _WIN32
#  ifdef GMOA_NATIVE_EXPORTS
#    define GMOA_API __declspec(dllexport)
#  else
#    define GMOA_API __declspec(dllimport)
#  endif
#else
#  define GMOA_API __attribute__((visibility("default")))
#endif

#ifdef __cplusplus
extern "C" {
#endif

#define GMOA_ABI_VERSION 1u

typedef struct GmoaEncodeOpts {
    double quality_db;     // Psychoacoustic offset in dB (e.g. -1.0 Ultra-Clean, 0.0 Balanced)
    double pns_start_hz;   // Min Hz for SFM-gated PNS (e.g. 5500.0 Ultra-Clean, 2200.0 Balanced, >=50000 disables PNS)
    double pns_min_sfm;    // SFM threshold (default 0.22)
    double is_start_hz;    // Min Hz for Side Intensity Stereo (default 2000.0)
    double is_min_corr;    // Min variance explained for IS_PAN (default 0.80)
    double target_nmr;     // Closed-loop PEAQ-NMR gate in dB (e.g. -9.0 Ultra-Clean, -4.5 Balanced; >=0 disables)
    double deadzone;       // Quantizer deadzone (default 0.4054)
    int32_t force_sr;      // 0 = auto (11025/22050/44100), else forced target SR
    int32_t use_short;     // 1 = enable short blocks for transients, 0 = long only
    int32_t eval_nmr;      // 1 = evaluate full PEAQ-NMR metrics & gate, 0 = fast encode without NMR
} GmoaEncodeOpts;

typedef struct GmoaEncodeStats {
    uint32_t raw_bytes;
    uint32_t coded_sr;
    uint32_t out_ch;
    uint32_t ch_mode;
    uint32_t out_frames;
    uint32_t n_frames;
    uint32_t n_short;
    uint32_t coded_loop_start;
    int32_t pct_zero;
    int32_t pct_pns;
    int32_t pct_coded;
    int32_t pct_is;
    double nmr;
    double nmr_p95;
    double snmr;
    double snmr_p95;
    double sdr;
    double segsnr;
    double lsd;
} GmoaEncodeStats;

typedef struct GmoaQualityMetrics {
    double nmr;
    double nmr_p95;
    double snmr;
    double snmr_p95;
    double sdr;
    double segsnr;
    double lsd;
} GmoaQualityMetrics;

// Returns GMOA_ABI_VERSION (1).
GMOA_API uint32_t gmoa_abi_version(void);

// Frees any heap buffer allocated by gmoa_* functions.
GMOA_API void gmoa_free_buffer(void* ptr);

// Encodes interleaved PCM16 audio (sr must be 11025, 22050, or 44100; ch 1 or 2) into an
// uncompressed GMOA v2.1 blob. Caller owns *out_buf and must release it with gmoa_free_buffer().
// Returns 0 on success, negative error code on failure.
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
);

// Decodes an uncompressed GMOA v2.1 blob into interleaved PCM16 samples matching the LuaJIT decoder
// within <= 1 LSB. Caller must release *out_pcm with gmoa_free_buffer().
// Returns 0 on success, negative error code on failure.
GMOA_API int32_t gmoa_decode_mem(
    const uint8_t* blob,
    size_t blob_len,
    int16_t** out_pcm,
    uint32_t* out_frames,
    uint32_t* out_ch,
    uint32_t* out_sr,
    uint8_t* out_has_loop,
    uint32_t* out_loop_start
);

// Evaluates PEAQ-NMR (long + short window) and product metrics (SDR, SegSNR, LSD) between two
// interleaved PCM16 signals at sample rate sr (11025, 22050, or 44100).
// Returns 0 on success, negative error code on failure.
GMOA_API int32_t gmoa_eval_nmr_pcm16(
    const int16_t* ref_pcm,
    uint32_t ref_frames,
    const int16_t* test_pcm,
    uint32_t test_frames,
    uint32_t ch,
    uint32_t sr,
    GmoaQualityMetrics* out_metrics
);

// Encodes interleaved PCM16 into a Source-safe 7-predictor beam-search MS-ADPCM RIFF WAV with
// short-last-block truncation and compensated cue loop point (Classic/non-Lua fallback).
// Caller must release *out_wav with gmoa_free_buffer().
// Returns 0 on success, negative error code on failure.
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
);

#ifdef __cplusplus
}
#endif
