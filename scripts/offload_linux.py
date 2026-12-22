#!/usr/bin/env python3
"""Offload SourceAddonOptimizer's full CLI pipeline to a remote Ubuntu Linux host.

Uploads an extracted GMod addon folder to ``<host>:~/gmod-opt-work/<job>/``, runs
``modscreen``, ``texscreen``, ``pnglossless``, and ``audiostream`` remotely with
``--jobs 14`` (configurable), pulls back ONLY the optimized addon folder, and
ALWAYS deletes the remote job directory on exit (even on error or Ctrl+C).

Examples:
    python scripts/offload_linux.py D:\\addons\\my_car_pack --out D:\\addons\\my_car_pack_opt
    python scripts/offload_linux.py ./my_pack --host notebook --jobs 14 --overwrite
"""
from __future__ import annotations

import argparse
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
ALL_STAGES = ("modscreen", "texscreen", "pnglossless", "audiostream")
_SAFE_JOB_RE = re.compile(r"^[A-Za-z0-9._-]{1,96}$")


def _safe_job_id(addon_name: str, explicit: str | None) -> str:
    if explicit:
        if not _SAFE_JOB_RE.fullmatch(explicit) or explicit in (".", ".."):
            raise ValueError(f"Unsafe --job-id {explicit!r}; allowed pattern: {_SAFE_JOB_RE.pattern}")
        return explicit
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", addon_name).strip("._-")[:40] or "addon"
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return f"{slug}_{ts}_{secrets.token_hex(3)}"


def _remote_shell_expr(path: str) -> str:
    """Safely shell-quote a remote path while preserving a leading ``~/`` tilde expansion."""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        rest = path[2:]
        return '"$HOME/"' + shlex.quote(rest)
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


def _ssh_e_string(ssh_opts: list[str]) -> str:
    parts = ["ssh", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
    for opt in ssh_opts:
        parts += ["-o", opt]
    return " ".join(shlex.quote(p) for p in parts)


def _run_checked(cmd: list[str], *, cwd: Path | None = None, label: str = "") -> None:
    if label:
        print(f"== {label} ==", flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    if proc.returncode != 0:
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(cmd)}")


def _pick_transport(requested: str) -> str:
    if requested == "rsync":
        if shutil.which("rsync") is None:
            raise RuntimeError("--transport rsync requested, but 'rsync' was not found on PATH")
        return "rsync"
    if requested == "tar":
        if shutil.which("tar") is None:
            raise RuntimeError("--transport tar requested, but 'tar' was not found on PATH")
        return "tar"
    if shutil.which("rsync") is not None:
        return "rsync"
    if shutil.which("tar") is not None:
        return "tar"
    raise RuntimeError("Neither 'rsync' nor 'tar' found on PATH")


def _upload_dir(
    local_dir: Path,
    host: str,
    remote_addon_expr: str,
    transport: str,
    ssh_opts: list[str],
) -> None:
    if transport == "rsync":
        # Use relative source from local_dir.parent so Windows rsync never chokes on C:\ drive letters.
        remote_target = f"{host}:{remote_addon_expr}/"
        cmd = [
            "rsync",
            "-az",
            "--info=progress2",
            "-e",
            _ssh_e_string(ssh_opts),
            f"./{local_dir.name}/",
            remote_target,
        ]
        # Note: rsync passes remote path directly to remote shell, so expand ~/ without double quotes.
        if remote_addon_expr.startswith('"$HOME/"'):
            plain_remote = "~/" + shlex.split(remote_addon_expr[len('"$HOME/"'):])[0]
            cmd[-1] = f"{host}:{plain_remote}/"
        else:
            plain_remote = shlex.split(remote_addon_expr)[0]
            cmd[-1] = f"{host}:{plain_remote}/"
        _run_checked(cmd, cwd=local_dir.parent, label=f"Upload ({local_dir.name}) via rsync")
        return

    # Streaming tar | ssh fallback (works natively with Windows 10/11 built-in bsdtar + OpenSSH).
    print(f"== Upload ({local_dir.name}) via tar+ssh ==", flush=True)
    remote_cmd = f"mkdir -p {remote_addon_expr} && tar -xf - -C {remote_addon_expr}"
    tar_proc = subprocess.Popen(
        ["tar", "-cf", "-", "-C", str(local_dir), "."],
        stdout=subprocess.PIPE,
    )
    ssh_proc = subprocess.Popen(
        _ssh_base(host, ssh_opts) + [remote_cmd],
        stdin=tar_proc.stdout,
    )
    assert tar_proc.stdout is not None
    tar_proc.stdout.close()
    ssh_rc = ssh_proc.wait()
    tar_rc = tar_proc.wait()
    if tar_rc != 0 or ssh_rc != 0:
        raise RuntimeError(f"tar+ssh upload failed (tar rc={tar_rc}, ssh rc={ssh_rc})")


def _download_dir(
    host: str,
    remote_addon_expr: str,
    local_stage: Path,
    transport: str,
    ssh_opts: list[str],
) -> None:
    local_stage.mkdir(parents=True, exist_ok=True)
    if transport == "rsync":
        if remote_addon_expr.startswith('"$HOME/"'):
            plain_remote = "~/" + shlex.split(remote_addon_expr[len('"$HOME/"'):])[0]
        else:
            plain_remote = shlex.split(remote_addon_expr)[0]
        cmd = [
            "rsync",
            "-az",
            "--delete",
            "--info=progress2",
            "-e",
            _ssh_e_string(ssh_opts),
            f"{host}:{plain_remote}/",
            f"./{local_stage.name}/",
        ]
        _run_checked(cmd, cwd=local_stage.parent, label="Download optimized addon via rsync")
        return

    print("== Download optimized addon via ssh+tar ==", flush=True)
    remote_cmd = f"tar -cf - -C {remote_addon_expr} ."
    ssh_proc = subprocess.Popen(
        _ssh_base(host, ssh_opts) + [remote_cmd],
        stdout=subprocess.PIPE,
    )
    tar_proc = subprocess.Popen(
        ["tar", "-xf", "-", "-C", str(local_stage)],
        stdin=ssh_proc.stdout,
    )
    assert ssh_proc.stdout is not None
    ssh_proc.stdout.close()
    tar_rc = tar_proc.wait()
    ssh_rc = ssh_proc.wait()
    if ssh_rc != 0 or tar_rc != 0:
        raise RuntimeError(f"ssh+tar download failed (ssh rc={ssh_rc}, tar rc={tar_rc})")


def _build_remote_pipeline_script(
    *,
    remote_repo_expr: str,
    remote_python_expr: str,
    remote_bin_expr: str,
    remote_addon_expr: str,
    remote_work_expr: str,
    stages: list[str],
    jobs: int,
    mod_profile: str,
    tex_profile: str,
    audio_profile: str,
    png_mode: str,
) -> str:
    lines = [
        "set -euo pipefail",
        f"REPO={remote_repo_expr}",
        f"PY={remote_python_expr}",
        f"BIN={remote_bin_expr}",
        f"ADDON={remote_addon_expr}",
        f"WORK={remote_work_expr}",
        'export PATH="$BIN:$PATH"',
        'export PYTHONUNBUFFERED=1',
        'mkdir -p "$WORK"',
        'WORKER="$REPO/worker/worker_main.py"',
        'has_subdir() { find "$1" -maxdepth 1 -mindepth 1 -type d -iname "$2" | grep -q .; }',
    ]
    if "modscreen" in stages:
        lines += [
            'if has_subdir "$ADDON" models; then',
            f'    echo "== [remote 1/4] modscreen ({mod_profile}, jobs={jobs}) =="',
            f'    "$PY" "$WORKER" modscreen "$ADDON" --profile {shlex.quote(mod_profile)} '
            f'--in-place --overwrite --jobs {int(jobs)} --work "$WORK/mod"',
            "else",
            '    echo "== [remote 1/4] modscreen skipped (no models/ dir) =="',
            "fi",
        ]
    if "texscreen" in stages:
        lines += [
            'if has_subdir "$ADDON" materials; then',
            f'    echo "== [remote 2/4] texscreen ({tex_profile}, jobs={jobs}) =="',
            f'    "$PY" "$WORKER" texscreen "$ADDON" --profile {shlex.quote(tex_profile)} '
            f'--jobs {int(jobs)} --report "$WORK/tex_report.json"',
            "else",
            '    echo "== [remote 2/4] texscreen skipped (no materials/ dir) =="',
            "fi",
        ]
    if "pnglossless" in stages:
        lines += [
            f'echo "== [remote 3/4] pnglossless ({png_mode}, threads={jobs}) =="',
            f'"$PY" "$WORKER" pnglossless "$ADDON" --work "$WORK/png" '
            f'--report "$WORK/png_report.json" --threads {int(jobs)} --mode {shlex.quote(png_mode)}',
        ]
    if "audiostream" in stages:
        lines += [
            'if has_subdir "$ADDON" sound; then',
            f'    echo "== [remote 4/4] audiostream ({audio_profile}, jobs={jobs}) =="',
            f'    "$PY" "$WORKER" audiostream "$ADDON" --profile {shlex.quote(audio_profile)} '
            f'--jobs {int(jobs)} --work "$WORK/audio" --report "$WORK/audio_report.json"',
            "else",
            '    echo "== [remote 4/4] audiostream skipped (no sound/ dir) =="',
            "fi",
        ]
    return "\n".join(lines) + "\n"


def _cleanup_remote_job(host: str, remote_job_expr: str, ssh_opts: list[str]) -> None:
    print(f"== Cleanup remote job dir on {host} ==", flush=True)
    try:
        proc = subprocess.run(
            _ssh_base(host, ssh_opts) + [f"rm -rf -- {remote_job_expr}"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            print(f"[WARN] Remote cleanup returned rc={proc.returncode}: {proc.stderr.strip()}", file=sys.stderr)
    except Exception as exc:
        print(f"[WARN] Remote cleanup failed: {exc}", file=sys.stderr)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="offload_linux.py",
        description=(
            "Upload an addon folder to a Linux worker host, run modscreen + texscreen + "
            "pnglossless + audiostream remotely, pull back ONLY the optimized output, and "
            "always delete the remote job folder on exit."
        ),
    )
    ap.add_argument("input_dir", help="Local input addon folder to optimize")
    ap.add_argument("--out", default=None, help="Local destination folder (default: <input_dir>_optimized)")
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"SSH host (default: {DEFAULT_HOST})")
    ap.add_argument("--remote-repo", default=DEFAULT_REMOTE_REPO, help=f"Remote repo path (default: {DEFAULT_REMOTE_REPO})")
    ap.add_argument("--remote-python", default=DEFAULT_REMOTE_PYTHON, help=f"Remote venv python (default: {DEFAULT_REMOTE_PYTHON})")
    ap.add_argument("--remote-work-root", default=DEFAULT_REMOTE_WORK_ROOT, help=f"Remote scratch root (default: {DEFAULT_REMOTE_WORK_ROOT})")
    ap.add_argument("--remote-bin", default=DEFAULT_REMOTE_BIN, help=f"Remote extra bin dir for ffmpeg/oxipng (default: {DEFAULT_REMOTE_BIN})")
    ap.add_argument("--jobs", type=int, default=14, help="Parallel worker count on remote Linux host (default: 14)")
    ap.add_argument("--job-id", default=None, help="Optional remote job folder name (alphanumeric/._- only)")
    ap.add_argument("--mod-profile", default="stream", help="modscreen profile (default: stream)")
    ap.add_argument("--tex-profile", default="stream", help="texscreen profile (default: stream)")
    ap.add_argument("--audio-profile", default="ultra_clean", help="audiostream profile (default: ultra_clean)")
    ap.add_argument("--png-mode", choices=["guarded_p256", "lossless"], default="guarded_p256", help="pnglossless mode (default: guarded_p256)")
    ap.add_argument(
        "--stages",
        default=",".join(ALL_STAGES),
        help=f"Comma-separated stages to run (default: {','.join(ALL_STAGES)})",
    )
    ap.add_argument("--transport", choices=["auto", "rsync", "tar"], default="auto", help="File transfer transport (default: auto)")
    ap.add_argument("--overwrite", action="store_true", help="Replace --out if it already exists")
    ap.add_argument("--ssh-option", action="append", default=[], help="Extra ssh -o option (repeatable)")
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    t0 = time.monotonic()

    src = Path(args.input_dir).expanduser().resolve()
    if not src.is_dir():
        print(f"[ERROR] Input addon folder not found: {src}", file=sys.stderr)
        return 2

    out = Path(args.out).expanduser().resolve() if args.out else src.parent / f"{src.name}_optimized"
    if out == src:
        print("[ERROR] --out must differ from input_dir (refusing to overwrite source directly)", file=sys.stderr)
        return 2
    if out.exists() and not args.overwrite:
        print(f"[ERROR] Output already exists: {out} (pass --overwrite to replace)", file=sys.stderr)
        return 2

    stages = [s.strip().lower() for s in args.stages.split(",") if s.strip()]
    unknown = [s for s in stages if s not in ALL_STAGES]
    if not stages or unknown:
        print(f"[ERROR] Invalid --stages {args.stages!r}; allowed: {', '.join(ALL_STAGES)}", file=sys.stderr)
        return 2
    if args.jobs < 1:
        print("[ERROR] --jobs must be >= 1", file=sys.stderr)
        return 2

    work_root = _validate_work_root(args.remote_work_root)
    job_id = _safe_job_id(src.name, args.job_id)
    transport = _pick_transport(args.transport)

    remote_job = f"{work_root}/{job_id}"
    addon_dir_name = re.sub(r"[^A-Za-z0-9._-]+", "_", src.name).strip("._-")[:64] or "addon"
    remote_addon = f"{remote_job}/{addon_dir_name}"
    remote_work = f"{remote_job}/work"

    remote_job_expr = _remote_shell_expr(remote_job)
    remote_addon_expr = _remote_shell_expr(remote_addon)
    remote_work_expr = _remote_shell_expr(remote_work)
    remote_repo_expr = _remote_shell_expr(args.remote_repo)
    remote_python_expr = _remote_shell_expr(args.remote_python)
    remote_bin_expr = _remote_shell_expr(args.remote_bin)

    stage_dir = out.parent / f".{out.name}.offload_tmp_{secrets.token_hex(4)}"
    remote_created = False

    print(f"Input:     {src}", flush=True)
    print(f"Output:    {out}", flush=True)
    print(f"Remote:    {args.host}:{remote_job} (transport={transport}, jobs={args.jobs})", flush=True)
    print(f"Stages:    {','.join(stages)}", flush=True)

    try:
        _run_checked(
            _ssh_base(args.host, args.ssh_option) + [f"mkdir -p {remote_addon_expr} {remote_work_expr}"],
            label="Prepare remote job directory",
        )
        remote_created = True

        _upload_dir(src, args.host, remote_addon_expr, transport, args.ssh_option)

        script = _build_remote_pipeline_script(
            remote_repo_expr=remote_repo_expr,
            remote_python_expr=remote_python_expr,
            remote_bin_expr=remote_bin_expr,
            remote_addon_expr=remote_addon_expr,
            remote_work_expr=remote_work_expr,
            stages=stages,
            jobs=args.jobs,
            mod_profile=args.mod_profile,
            tex_profile=args.tex_profile,
            audio_profile=args.audio_profile,
            png_mode=args.png_mode,
        )
        print("== Running remote optimization pipeline ==", flush=True)
        proc = subprocess.run(
            _ssh_base(args.host, args.ssh_option) + ["bash -s"],
            input=script.encode("utf-8"),
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Remote optimization pipeline failed with exit code {proc.returncode}")

        out.parent.mkdir(parents=True, exist_ok=True)
        _download_dir(args.host, remote_addon_expr, stage_dir, transport, args.ssh_option)

        if out.exists():
            shutil.rmtree(out)
        os.replace(stage_dir, out)

        elapsed = time.monotonic() - t0
        print(f"== Offload complete in {elapsed:.1f}s -> {out} ==", flush=True)
        return 0
    finally:
        if stage_dir.exists():
            shutil.rmtree(stage_dir, ignore_errors=True)
        if remote_created:
            _cleanup_remote_job(args.host, remote_job_expr, args.ssh_option)


if __name__ == "__main__":
    raise SystemExit(main())
