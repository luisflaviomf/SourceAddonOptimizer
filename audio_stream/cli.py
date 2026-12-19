"""Command-line interface for audio_stream (GMOA v2.1 + Hybrid Audio Optimizer)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import optimize_addon
from .codec import PROFILES


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="audio_stream",
        description="Optimize Garry's Mod addon audio with GMOA v2.1 + Hybrid Native Vorbis-in-WAV",
    )
    ap.add_argument("addon", help="Path to extracted Garry's Mod addon folder")
    ap.add_argument(
        "--profile",
        choices=sorted(PROFILES.keys()),
        default="ultra_clean",
        help="Quality/size profile (default: ultra_clean)",
    )
    ap.add_argument("--work", help="Optional scratch/working directory")
    ap.add_argument("--report", help="Write detailed JSON report to this path")
    ap.add_argument("--ffmpeg", help="Explicit path to ffmpeg executable")
    ap.add_argument(
        "--jobs",
        type=int,
        default=max(1, min(8, os.cpu_count() or 4)),
        help="Parallel worker threads (default: min(8, cpu_count))",
    )
    ap.add_argument(
        "--sibling",
        action="append",
        default=None,
        help="Optional sibling addon folder(s) for cross-addon Lua prefix/SoundDuration scanning",
    )
    ap.add_argument("--no-vorbis-in-wav", action="store_true", help="Force all WAVs through GMOA instead of native Vorbis-in-WAV")
    ap.add_argument("--keep-ogg-mp3", action="store_true", help="Do not re-encode existing .ogg/.mp3 files")

    args = ap.parse_args(argv)
    addon_root = Path(args.addon)
    if not addon_root.is_dir():
        print(f"[audio_stream] ERROR: addon directory not found: {addon_root}", file=sys.stderr)
        return 2

    siblings = [Path(s) for s in args.sibling] if args.sibling else None
    work_dir = Path(args.work) if args.work else None

    summary = optimize_addon(
        addon_root,
        profile=args.profile,
        jobs=args.jobs,
        ffmpeg_exe=args.ffmpeg,
        siblings=siblings,
        work_dir=work_dir,
        allow_vorbis_in_wav=not args.no_vorbis_in_wav,
        reencode_ogg_mp3=not args.keep_ogg_mp3,
    )

    if args.report:
        rp = Path(args.report)
        rp.parent.mkdir(parents=True, exist_ok=True)
        rp.write_text(json.dumps(summary, indent=1), encoding="utf-8")

    MiB = 1048576.0
    if summary.get("skipped"):
        print(f"[audio_stream] {addon_root.name}: skipped ({summary['skipped']})", flush=True)
        return 0

    if summary.get("gmoa_unique_blobs", 0) > 0 and not summary.get("packed", True):
        print(
            '[WARN] addon.json "ignore" leaves the stream files (data_static/gmoa) out of the published addon: '
            "remove that pattern before publishing",
            flush=True,
        )

    pct = (1.0 - summary["after_bytes"] / max(1, summary["before_bytes"])) * 100.0
    prot_s = f", WebProt={summary['web_audio_protected']}f" if summary.get("web_audio_protected") else ""
    print(
        f"[audio_stream] {addon_root.name} ({args.profile}): "
        f"{summary['before_bytes']/MiB:.2f} -> {summary['after_bytes']/MiB:.2f} MiB (-{pct:.1f}%) | "
        f"GMOA={summary['gmoa_files']}f ({summary['gmoa_unique_blobs']} blobs, {summary['gmoa_blobs']/MiB:.2f} MiB; "
        f"C0={summary['gmoa_class0']}, C2={summary.get('gmoa_class2', 0)}, C1={summary['gmoa_class1']}), "
        f"VorbisWAV={summary['vorbis_in_wav_files']}f ({summary['vorbis_in_wav_bytes']/MiB:.2f} MiB){prot_s}, "
        f"OGG={summary['ogg_after']/MiB:.2f} MiB, MP3={summary['mp3_after']/MiB:.2f} MiB, "
        f"Lua={summary['runtime_bytes']/1024:.1f} KiB | {summary['elapsed_s']:.1f}s",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
