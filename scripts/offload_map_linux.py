#!/usr/bin/env python3
"""Offload SourceAddonOptimizer's full Map (.bsp + hybrid loose-asset) pipeline to a remote Linux host.

Uploads an extracted GMod map addon folder to ``<host>:<remote-work-root>/<job>/``, runs:
  1. ``mapscan`` (extract BSP pakfile(s) into staging with cross-platform path safety)
  2. Pakfile asset optimization:
     - ``texscreen`` (built-in NumPy DXT encoder, no VTFCmd.exe required; respects size_bound + skybox/maps)
     - ``optimize_map_models`` (preserves all LODs; drops dead VTXs; vvd_engine_exact + meshopt vcache + TRI_STRIP)
     - ``optimize_map_audio`` (native C++17 compensated-loop MS-ADPCM / Vorbis-in-WAV / PEAQ-NMR MP3/OGG)
     - ``pnglossless``
  3. ``mapbuild`` (``map_fps`` entity optimizations + Valve LZMA lumps + Valve LZMA method-14 pakfile + verify)
  4. Loose addon asset optimization (for hybrid maps like ttt_autohavenwreckers):
     - ``texscreen`` (``strong`` or ``stream`` GMOT v3, strictly shielding materials/maps/ & materials/skybox/ VTFs)
     - ``optimize_map_models`` (preserves all multi-LODs + vcache + TRI_STRIP + vvd_engine_exact; never GMOS on static props)
     - ``optimize_map_audio`` (strictly native Source audio so C++ ambient_generic/soundscape never fail to precache)
     - ``pnglossless``
Pulls back ONLY the optimized addon folder (+ optional JSON report), optionally packs ``.gma`` locally via
``gmad.exe``, and ALWAYS deletes the remote job directory on exit (zero trash).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

DEFAULT_HOST = "luis@192.168.15.25"
DEFAULT_REMOTE_REPO = "~/gmod-optimizer/repo"
DEFAULT_REMOTE_PYTHON = "~/gmod-optimizer/.venv/bin/python"
DEFAULT_REMOTE_WORK_ROOT = "~/gmod-opt-work"
DEFAULT_REMOTE_BIN = "~/gmod-optimizer/bin"
_SAFE_JOB_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")


def _safe_job_id(addon_name: str, explicit: str | None) -> str:
    if explicit:
        if not _SAFE_JOB_RE.fullmatch(explicit) or explicit in (".", ".."):
            raise ValueError(f"Unsafe --job-id {explicit!r}; allowed pattern: {_SAFE_JOB_RE.pattern}")
        return explicit
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", addon_name).strip("._-")[:40] or "map"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"map_{slug}_{ts}_{secrets.token_hex(3)}"


def _remote_shell_expr(path: str) -> str:
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        return '"$HOME/"' + shlex.quote(path[2:])
    return shlex.quote(path)


def _validate_work_root(work_root: str) -> str:
    cleaned = work_root.rstrip("/")
    if not cleaned or cleaned in ("/", "~", "$HOME", ".", ".."):
        raise ValueError(f"Refusing unsafe --remote-work-root: {work_root!r}")
    return cleaned


def _ssh_base(host: str, ssh_opts: list[str]) -> list[str]:
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
    for opt in ssh_opts:
        cmd += ["-o", opt]
    cmd.append(host)
    return cmd


def _run_checked(cmd: list[str], *, cwd: Path | None = None, label: str = "") -> None:
    if label:
        print(f"== {label} ==", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None, stdin=subprocess.DEVNULL)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}")


def _upload_tar_ssh(local_dir: Path, host: str, remote_dir_expr: str, ssh_opts: list[str], label: str) -> None:
    print(f"== {label} ==", flush=True)
    remote_cmd = f"mkdir -p {remote_dir_expr} && tar -xzf - -C {remote_dir_expr}"
    tar_proc = subprocess.Popen(["tar", "-czf", "-", "-C", str(local_dir), "."], stdout=subprocess.PIPE)
    ssh_proc = subprocess.Popen(_ssh_base(host, ssh_opts) + [remote_cmd], stdin=tar_proc.stdout)
    assert tar_proc.stdout is not None
    tar_proc.stdout.close()
    ssh_rc = ssh_proc.wait()
    tar_rc = tar_proc.wait()
    if tar_rc != 0 or ssh_rc != 0:
        raise RuntimeError(f"tar+ssh upload failed (tar rc={tar_rc}, ssh rc={ssh_rc})")


def _download_tar_ssh(host: str, remote_dir_expr: str, local_dir: Path, ssh_opts: list[str], label: str) -> None:
    print(f"== {label} ==", flush=True)
    local_dir.mkdir(parents=True, exist_ok=True)
    remote_cmd = f"tar -cf - -C {remote_dir_expr} ."
    ssh_proc = subprocess.Popen(
        _ssh_base(host, ssh_opts) + [remote_cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
    )
    tar_proc = subprocess.Popen(["tar", "-xf", "-", "-C", str(local_dir)], stdin=ssh_proc.stdout)
    assert ssh_proc.stdout is not None
    ssh_proc.stdout.close()
    tar_rc = tar_proc.wait()
    ssh_rc = ssh_proc.wait()
    if ssh_rc != 0 or tar_rc != 0:
        raise RuntimeError(f"ssh+tar download failed (ssh rc={ssh_rc}, tar rc={tar_rc})")


def _cleanup_remote_job(host: str, remote_job_expr: str, ssh_opts: list[str]) -> None:
    print(f"== Cleanup remote job dir on {host} ==", flush=True)
    try:
        proc = subprocess.run(
            _ssh_base(host, ssh_opts) + [f"rm -rf -- {remote_job_expr}"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            print(f"[WARN] Remote cleanup returned rc={proc.returncode}: {proc.stderr.strip()}", file=sys.stderr)
    except Exception as exc:
        print(f"[WARN] Remote cleanup failed: {exc}", file=sys.stderr)


# Embedded Python driver executed on the remote Linux host inside the job directory.
_REMOTE_DRIVER = r'''
import json
import os
import shutil
import sys
import time
from pathlib import Path


def dir_stats(root: Path) -> dict:
    total = 0
    by_ext = {}
    for p in root.rglob("*"):
        if p.is_file():
            sz = p.stat().st_size
            total += sz
            ext = p.suffix.lower() or "(none)"
            b = by_ext.setdefault(ext, [0, 0])
            b[0] += 1
            b[1] += sz
    return {"total_bytes": total, "by_ext": {k: {"files": v[0], "bytes": v[1]} for k, v in sorted(by_ext.items())}}


def shield_protected_map_vtfs(root: Path, backup_dir: Path) -> list[tuple[Path, Path]]:
    """Temporarily move materials/maps/**/*.vtf and materials/skybox/**/*.vtf out of `root` before running
    GMOT `stream` so cubemaps and skyboxes are 100% guaranteed to stay untouched native VTFs (VMTs stay in
    place so size_bound_refs resolves every patch material!)."""
    mat = next((p for p in root.iterdir() if p.is_dir() and p.name.lower() == "materials"), None)
    if mat is None:
        return []
    moved = []
    for sub_name in ("maps", "skybox"):
        sub = next((p for p in mat.iterdir() if p.is_dir() and p.name.lower() == sub_name), None)
        if sub is None:
            continue
        for vtf in sorted(sub.rglob("*")):
            if vtf.is_file() and vtf.suffix.lower() == ".vtf":
                rel = vtf.relative_to(root)
                dst = backup_dir / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(vtf), str(dst))
                moved.append((dst, vtf))
    return moved


def restore_shielded_vtfs(moved: list[tuple[Path, Path]]) -> None:
    for src, dst in moved:
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))


def run_driver() -> None:
    cfg = json.loads(os.environ["MAP_OFFLOAD_CFG"])
    repo = Path(cfg["repo"]).resolve()
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))

    import batch_scan_map_bsp
    import batch_build_map_bsp
    import map_fps
    from texlab import screen_compress as texscreen
    from png_lossless import cli as png_cli

    t0 = time.monotonic()
    addon_in = Path(cfg["addon_in"]).resolve()
    addon_out = Path(cfg["addon_out"]).resolve()
    work = Path(cfg["work"]).resolve()
    report_path = Path(cfg["report"]).resolve()
    jobs = int(cfg["jobs"])
    pak_tex_profile = cfg["pak_tex_profile"]
    loose_tex_profile = cfg["loose_tex_profile"]
    fps_level = cfg["fps"]
    audio_profile = cfg["audio_profile"]
    png_mode = cfg["png_mode"]
    opt_models = bool(cfg["opt_models"])
    opt_audio = bool(cfg["opt_audio"])

    before_stats = dir_stats(addon_in)
    report = {
        "config": {k: v for k, v in cfg.items() if k not in ("repo", "addon_in", "addon_out", "work", "report")},
        "before": before_stats,
        "pak_stages": [],
        "loose": {},
        "bsps": [],
    }

    # Step 1: mapscan
    scan_work = work / "mapscan"
    print("== [remote 1/4] mapscan ==", flush=True)
    rc = batch_scan_map_bsp.main([str(addon_in), "--work", str(scan_work)])
    if rc != 0:
        raise SystemExit(f"mapscan failed with rc={rc}")
    scan_summary = json.loads((scan_work / batch_scan_map_bsp.SUMMARY_NAME).read_text(encoding="utf-8"))

    # Step 2: Optimize each staged BSP pakfile
    print("== [remote 2/4] Optimize staged pakfiles ==", flush=True)
    for idx, item in enumerate(scan_summary.get("items", []), 1):
        if item.get("staging_status") != "extracted":
            continue
        stage_dir = Path(item["staging_dir"])
        if not stage_dir.is_dir():
            continue
        st_rep = {"relative_path": item["relative_path"], "before_bytes": dir_stats(stage_dir)["total_bytes"]}
        if any(p.is_dir() and p.name.lower() == "materials" for p in stage_dir.iterdir()):
            print(f"  [pak {idx}] texscreen ({pak_tex_profile}, jobs={jobs}) on {item['relative_path']}", flush=True)
            tr = texscreen.run(stage_dir, None, pak_tex_profile, jobs=jobs, report_path=work / f"pak_tex_{idx}.json")
            st_rep["texscreen"] = {
                "files": tr["files"], "before": tr["before"], "after": tr["after"],
                "fallback": len(tr["fallback"]),
            }
        if opt_models and any(p.is_dir() and p.name.lower() == "models" for p in stage_dir.iterdir()):
            print(f"  [pak {idx}] optimize_map_models (jobs={jobs}) on {item['relative_path']}", flush=True)
            st_rep["models"] = batch_build_map_bsp.optimize_map_models(stage_dir, jobs=jobs)
        if opt_audio and any(p.is_dir() and p.name.lower() == "sound" for p in stage_dir.iterdir()):
            print(f"  [pak {idx}] optimize_map_audio ({audio_profile}, jobs={jobs}) on {item['relative_path']}", flush=True)
            st_rep["audio"] = batch_build_map_bsp.optimize_map_audio(stage_dir, jobs=jobs, profile=audio_profile)
        if any(p.is_file() and p.suffix.lower() == ".png" for p in stage_dir.rglob("*")):
            print(f"  [pak {idx}] pnglossless ({png_mode}, threads={jobs})", flush=True)
            png_cli.main([str(stage_dir), "--work", str(work / f"pak_png_{idx}"),
                          "--report", str(work / f"pak_png_{idx}.json"),
                          "--threads", str(jobs), "--mode", png_mode])
            st_rep["png"] = json.loads((work / f"pak_png_{idx}.json").read_text(encoding="utf-8"))
        st_rep["after_bytes"] = dir_stats(stage_dir)["total_bytes"]
        report["pak_stages"].append(st_rep)

    # Step 3: mapbuild (FPS edits + LZMA lumps + Valve LZMA method-14 pakfile + verify)
    print(f"== [remote 3/4] mapbuild (fps={fps_level}, jobs={jobs}) ==", flush=True)
    rc = batch_build_map_bsp.main([
        str(addon_in),
        "--work", str(scan_work),
        "--out", str(addon_out),
        "--jobs", str(jobs),
        "--fps", fps_level,
    ])
    if rc != 0:
        raise SystemExit(f"mapbuild failed with rc={rc}")
    build_summary = json.loads((scan_work / batch_build_map_bsp.SUMMARY_NAME).read_text(encoding="utf-8"))
    report["mapbuild"] = {
        "counts": build_summary.get("counts"),
        "sizes": build_summary.get("sizes"),
        "items": [
            {
                "relative_path": it["relative_path"],
                "status": it["status"],
                "source_bsp_size": it["source_bsp_size"],
                "output_bsp_size": it["output_bsp_size"],
                "original_pak_size": it["original_pak_size"],
                "rebuilt_pak_size": it["rebuilt_pak_size"],
                "fps": it.get("fps", {}),
            }
            for it in build_summary.get("items", [])
        ],
    }

    # Extract landmarks from rebuilt BSP(s) for QA
    for it in build_summary.get("items", []):
        obsp = Path(it.get("output_bsp_path") or "")
        if obsp.is_file():
            report["bsps"].append({
                "relative_path": it["relative_path"],
                "landmarks": map_fps.extract_landmarks(obsp.read_bytes()),
            })

    # Step 4: Optimize loose addon assets outside the BSP(s)
    print("== [remote 4/4] Optimize loose addon assets ==", flush=True)
    if any(p.is_dir() and p.name.lower() == "materials" for p in addon_out.iterdir()):
        print(f"  [loose] texscreen ({loose_tex_profile}, jobs={jobs})", flush=True)
        shield_dir = work / "shield_vtfs"
        moved = shield_protected_map_vtfs(addon_out, shield_dir) if loose_tex_profile in ("stream", "stream_max") else []
        try:
            tr = texscreen.run(addon_out, None, loose_tex_profile, jobs=jobs, report_path=work / "loose_tex.json")
        finally:
            restore_shielded_vtfs(moved)
        report["loose"]["texscreen"] = {
            "profile": loose_tex_profile,
            "shielded_map_skybox_vtfs": len(moved),
            "files": tr["files"],
            "before": tr["before"],
            "after": tr["after"],
            "stream": {k: tr["stream"][k] for k in ("streamed", "blobs", "placeholders", "runtime", "solid_packs", "kept")
                       if k in tr.get("stream", {})} if tr.get("stream") else None,
        }

    if opt_models and any(p.is_dir() and p.name.lower() == "models" for p in addon_out.iterdir()):
        print(f"  [loose] optimize_map_models (jobs={jobs})", flush=True)
        report["loose"]["models"] = batch_build_map_bsp.optimize_map_models(addon_out, jobs=jobs)

    if opt_audio and any(p.is_dir() and p.name.lower() == "sound" for p in addon_out.iterdir()):
        print(f"  [loose] optimize_map_audio ({audio_profile}, jobs={jobs})", flush=True)
        report["loose"]["audio"] = batch_build_map_bsp.optimize_map_audio(addon_out, jobs=jobs, profile=audio_profile)

    if any(p.is_file() and p.suffix.lower() == ".png" for p in addon_out.rglob("*")):
        print(f"  [loose] pnglossless ({png_mode}, threads={jobs})", flush=True)
        png_cli.main([str(addon_out), "--work", str(work / "loose_png"),
                      "--report", str(work / "loose_png.json"),
                      "--threads", str(jobs), "--mode", png_mode])
        report["loose"]["png"] = json.loads((work / "loose_png.json").read_text(encoding="utf-8"))

    report["after"] = dir_stats(addon_out)
    report["elapsed_s"] = round(time.monotonic() - t0, 2)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    b_mb = before_stats["total_bytes"] / 1048576.0
    a_mb = report["after"]["total_bytes"] / 1048576.0
    pct = (1.0 - a_mb / max(b_mb, 1e-9)) * 100.0
    print(f"== Remote map optimization done in {report['elapsed_s']}s: {b_mb:.2f} -> {a_mb:.2f} MiB (-{pct:.1f}%) ==", flush=True)


if __name__ == "__main__":
    run_driver()
'''


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="offload_map_linux.py",
        description="Offload full GMod map (.bsp + loose assets) optimization to a Linux host over SSH.",
    )
    ap.add_argument("input_dir", help="Local extracted map addon folder")
    ap.add_argument("--out", default=None, help="Local output folder (default: <input_dir>_optimized)")
    ap.add_argument("--report", default=None, help="Optional local path to save the JSON metrics report")
    ap.add_argument("--gmad", default=None, help="Optional local gmad.exe path to pack <out>.gma after download")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"SSH host (default: {DEFAULT_HOST})")
    ap.add_argument("--remote-repo", default=DEFAULT_REMOTE_REPO, help=f"Remote repo path (default: {DEFAULT_REMOTE_REPO})")
    ap.add_argument("--remote-python", default=DEFAULT_REMOTE_PYTHON, help=f"Remote venv python (default: {DEFAULT_REMOTE_PYTHON})")
    ap.add_argument("--remote-work-root", default=DEFAULT_REMOTE_WORK_ROOT, help=f"Remote scratch root (default: {DEFAULT_REMOTE_WORK_ROOT})")
    ap.add_argument("--remote-bin", default=DEFAULT_REMOTE_BIN, help=f"Remote extra bin dir (default: {DEFAULT_REMOTE_BIN})")
    ap.add_argument("--jobs", type=int, default=8, help="Parallel worker count on remote Linux host (default: 8)")
    ap.add_argument("--job-id", default=None, help="Optional remote job folder name (alphanumeric/._- only)")
    ap.add_argument("--pak-tex-profile", choices=("exact", "q50", "strong", "max"), default="strong",
                    help="texscreen profile for textures INSIDE BSP pakfiles (default: strong)")
    ap.add_argument("--loose-tex-profile", choices=("exact", "q50", "strong", "max", "stream", "stream_max"), default="strong",
                    help="texscreen profile for loose textures OUTSIDE BSPs (default: strong; use stream for hybrid maps)")
    ap.add_argument("--fps", choices=("none", "balanced", "max"), default="balanced",
                    help="map_fps entity optimization level (default: balanced)")
    ap.add_argument("--audio-profile", choices=("ultra_clean", "balanced"), default="balanced",
                    help="Native map audio quality profile (default: balanced)")
    ap.add_argument("--png-mode", choices=("lossless", "guarded_p256"), default="lossless",
                    help="pnglossless mode (default: lossless)")
    ap.add_argument("--no-opt-models", action="store_true", help="Skip exact map model optimization")
    ap.add_argument("--no-opt-audio", action="store_true", help="Skip native map audio optimization")
    ap.add_argument("--overwrite", action="store_true", help="Replace --out if it already exists")
    ap.add_argument("--ssh-option", action="append", default=[], help="Extra ssh -o option (repeatable)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.monotonic()

    src = Path(args.input_dir).expanduser().resolve()
    if not src.is_dir():
        print(f"[ERROR] Input map addon folder not found: {src}", file=sys.stderr)
        return 2

    out = Path(args.out).expanduser().resolve() if args.out else src.parent / f"{src.name}_optimized"
    if out == src:
        print("[ERROR] --out must differ from input_dir", file=sys.stderr)
        return 2
    if out.exists() and not args.overwrite:
        print(f"[ERROR] Output already exists: {out} (pass --overwrite to replace)", file=sys.stderr)
        return 2

    work_root = _validate_work_root(args.remote_work_root)
    job_id = _safe_job_id(src.name, args.job_id)

    remote_job = f"{work_root}/{job_id}"
    remote_in = f"{remote_job}/in"
    remote_out = f"{remote_job}/out"
    remote_work = f"{remote_job}/work"
    remote_report_dir = f"{remote_job}/report"

    remote_job_expr = _remote_shell_expr(remote_job)
    remote_in_expr = _remote_shell_expr(remote_in)
    remote_out_expr = _remote_shell_expr(remote_out)
    remote_work_expr = _remote_shell_expr(remote_work)
    remote_report_dir_expr = _remote_shell_expr(remote_report_dir)
    remote_repo_expr = _remote_shell_expr(args.remote_repo)
    remote_python_expr = _remote_shell_expr(args.remote_python)
    remote_bin_expr = _remote_shell_expr(args.remote_bin)

    stage_dir = out.parent / f".{out.name}.mapoffload_tmp_{secrets.token_hex(4)}"
    report_tmp = out.parent / f".{out.name}.mapreport_tmp_{secrets.token_hex(4)}"
    remote_created = False

    print(f"Input:     {src}", flush=True)
    print(f"Output:    {out}", flush=True)
    print(f"Remote:    {args.host}:{remote_job} (jobs={args.jobs})", flush=True)
    print(f"Profiles:  pak_tex={args.pak_tex_profile}, loose_tex={args.loose_tex_profile}, "
          f"fps={args.fps}, audio={args.audio_profile}, png={args.png_mode}", flush=True)

    try:
        _run_checked(
            _ssh_base(args.host, args.ssh_option)
            + [f"mkdir -p {remote_in_expr} {remote_work_expr} {remote_report_dir_expr}"],
            label="Prepare remote map job directory",
        )
        remote_created = True

        _upload_tar_ssh(src, args.host, remote_in_expr, args.ssh_option, f"Upload ({src.name}) via tar+ssh")

        cfg_opts_json = json.dumps({
            "jobs": int(args.jobs),
            "pak_tex_profile": args.pak_tex_profile,
            "loose_tex_profile": args.loose_tex_profile,
            "fps": args.fps,
            "audio_profile": args.audio_profile,
            "png_mode": args.png_mode,
            "opt_models": not args.no_opt_models,
            "opt_audio": not args.no_opt_audio,
        })
        cfg_shell = (
            "set -euo pipefail\n"
            f"REPO={remote_repo_expr}\n"
            f"PY={remote_python_expr}\n"
            f"BIN={remote_bin_expr}\n"
            f"IN={remote_in_expr}\n"
            f"OUT={remote_out_expr}\n"
            f"WORK={remote_work_expr}\n"
            f"REP={remote_report_dir_expr}/map_offload_report.json\n"
            'export PATH="$BIN:$PATH"\n'
            'export PYTHONUNBUFFERED=1\n'
            "export MAP_OFFLOAD_OPTS=$(cat <<'OPTSEOF'\n"
            + cfg_opts_json
            + "\nOPTSEOF\n)\n"
            'export MAP_OFFLOAD_CFG="$("$PY" - "$REPO" "$IN" "$OUT" "$WORK" "$REP" <<\'CFGEOF\'\n'
            "import json, os, sys\n"
            "d = json.loads(os.environ['MAP_OFFLOAD_OPTS'])\n"
            "d.update(repo=sys.argv[1], addon_in=sys.argv[2], addon_out=sys.argv[3], work=sys.argv[4], report=sys.argv[5])\n"
            "print(json.dumps(d))\n"
            "CFGEOF\n"
            ')"\n'
            'cat <<\'PYEOF\' > "$WORK/driver.py"\n'
            + _REMOTE_DRIVER
            + '\nPYEOF\n'
            '"$PY" "$WORK/driver.py"\n'
        )
        print("== Running remote map optimization pipeline ==", flush=True)
        proc = subprocess.run(
            _ssh_base(args.host, args.ssh_option) + ["bash -s"],
            input=cfg_shell.replace("\r\n", "\n").encode("utf-8"),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Remote map optimization pipeline failed with exit code {proc.returncode}")

        out.parent.mkdir(parents=True, exist_ok=True)
        _download_tar_ssh(args.host, remote_out_expr, stage_dir, args.ssh_option, "Download optimized map addon")
        if args.report:
            _download_tar_ssh(args.host, remote_report_dir_expr, report_tmp, args.ssh_option, "Download map offload report")
            rep_src = report_tmp / "map_offload_report.json"
            if rep_src.is_file():
                rep_dst = Path(args.report).expanduser().resolve()
                rep_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(rep_src, rep_dst)

        if out.exists():
            shutil.rmtree(out)
        os.replace(stage_dir, out)

        if args.gmad:
            gmad_path = Path(args.gmad).expanduser().resolve()
            sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
            import batch_build_map_bsp
            print(f"== Packing local .gma with {gmad_path.name} ==", flush=True)
            batch_build_map_bsp._pack_gma(out, gmad_path)

        elapsed = time.monotonic() - t0
        print(f"== Map offload complete in {elapsed:.1f}s -> {out} ==", flush=True)
        return 0
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        if report_tmp.exists():
            shutil.rmtree(report_tmp, ignore_errors=True)
        if remote_created:
            _cleanup_remote_job(args.host, remote_job_expr, args.ssh_option)


if __name__ == "__main__":
    raise SystemExit(main())
