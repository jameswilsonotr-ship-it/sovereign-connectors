#!/usr/bin/env python3
"""
Stage 11 — Olette / CWO2 GitHub Liaison / CWO3 Rclone Config
Smuggler's Cove NTTG 5-Model ONNX Fetcher, <=7.0MB Slicer & SHA256SUMS Builder.

Downloads the 5 compact public ONNX weights required for Vesper's local Cut 05
("Nothing Turns to Glass"), slices any file > 7,000,000 bytes into *.part.NNN
chunks matching Smuggler's Cove's extract_smuggle.py contract, writes
SHA256SUMS.txt + extract_smuggle.py + NTTG_ONNX_PACK_MANIFEST.json, and
prints exact rclone upload commands for Smuggler's Cove/models and
heavy-olette-drive-pipe.
"""

import argparse
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

CHUNK_BYTES = 7_000_000  # 7.0 MB max per shard (< 10 MB Base64 MCP ceiling)

MODELS = [
    {
        "slot": "M1",
        "filename": "face_detection_yunet_2023mar.onnx",
        "role": "YuNet 5-landmark face & mouth ROI tracker for OpenCV 4.11 FaceDetectorYN",
        "urls": [
            "https://huggingface.co/opencv/face_detection_yunet/resolve/main/face_detection_yunet_2023mar.onnx",
            "https://raw.githubusercontent.com/opencv/opencv_zoo/main/models/face_detection_yunet/face_detection_yunet_2023mar.onnx",
            "https://huggingface.co/pollen-robotics/face_detection_yunet_2023mar/resolve/main/face_detection_yunet_2023mar.onnx",
        ],
        "min_bytes": 150_000,
    },
    {
        "slot": "M2",
        "filename": "wav2lip_gan.onnx",
        "role": "Wav2Lip-GAN 96x96 phoneme lip-sync generator for the 9 Lane-B sung shots",
        "urls": [
            "https://huggingface.co/crj/dl-ws/resolve/main/wav2lip_gan.onnx",
            "https://huggingface.co/wanesoft/faceswap_pack/resolve/4dbed346e89a445931da6484452f773c7d8c19b8/wav2lip_gan.onnx",
            "https://huggingface.co/bluefoxcreation/Wav2lip-Onnx/resolve/main/wav2lip.onnx",
        ],
        "min_bytes": 50_000_000,
    },
    {
        "slot": "M3",
        "filename": "depth_anything_v2_vits_int8.onnx",
        "role": "Depth-Anything-V2-Small INT8 monocular depth estimator for 27 Lane-A 3D parallax plates",
        "urls": [
            "https://huggingface.co/onnx-community/depth-anything-v2-small-ONNX/resolve/main/onnx/model_int8.onnx",
            "https://huggingface.co/onnx-community/depth-anything-v2-small-ONNX/resolve/main/onnx/model_q4f16.onnx",
            "https://huggingface.co/onnx-community/depth-anything-v2-small-ONNX/resolve/main/onnx/model_fp16.onnx",
        ],
        "min_bytes": 10_000_000,
    },
    {
        "slot": "M4",
        "filename": "rife_v425_lite.onnx",
        "role": "RIFE v4.25 Lite optical-flow frame interpolator for 25->24fps retiming & slow-motion",
        "urls": [
            "https://huggingface.co/Gaurox/frameshift-models/resolve/main/rife/rife_v425_lite.onnx",
            "https://huggingface.co/archgod94/tellcue-models/resolve/main/rife-v4.17-lite.onnx",
        ],
        "min_bytes": 5_000_000,
    },
    {
        "slot": "M5",
        "filename": "gpen_bfr_256_fp16.onnx",
        "role": "GPEN-BFR-256 FP16 mouth/jaw detail sharpener for 1920x1080 compositing",
        "urls": [
            "https://huggingface.co/netrunner-exe/Face-Upscalers-onnx/resolve/main/GPEN-BFR-256.fp16.onnx",
            "https://huggingface.co/hacksider/deep-live-cam/resolve/main/GFPGANv1.4.onnx",
        ],
        "min_bytes": 10_000_000,
    },
]

EXTRACT_SMUGGLE_CODE = '''#!/usr/bin/env python3
"""Reassemble split files (*.part.NNN) and verify against SHA256SUMS.txt.
Usage: python3 extract_smuggle.py [--remove-parts]
Exits 1 on any checksum mismatch or missing file."""
import glob, hashlib, os, re, sys

def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()

def main():
    os.chdir(os.path.dirname(os.path.abspath(__file__)))
    remove = "--remove-parts" in sys.argv[1:]
    if not os.path.isfile("SHA256SUMS.txt"):
        print("SHA256SUMS.txt not found", file=sys.stderr); return 2
    entries = []
    with open("SHA256SUMS.txt") as f:
        for line in f:
            line = line.rstrip("\\n")
            if not line.strip():
                continue
            s, p = line.split(None, 1)
            entries.append((s.lower(), p.lstrip("*")))
    assembled = 0
    for _, p in entries:
        if os.path.isfile(p):
            continue
        parts = sorted(x for x in glob.glob(glob.escape(p) + ".part.*")
                       if re.search(r"\\.part\\.\\d{3}$", x))
        if parts:
            with open(p + ".tmp", "wb") as out:
                for part in parts:
                    with open(part, "rb") as src:
                        while True:
                            b = src.read(1 << 20)
                            if not b: break
                            out.write(b)
            os.replace(p + ".tmp", p)
            assembled += 1
            print(f"assembled: {p} ({len(parts)} parts)")
    print(f"reassembled {assembled} file(s); verifying...")
    bad = 0
    for s, p in entries:
        if not os.path.isfile(p):
            print(f"MISSING: {p}", file=sys.stderr); bad += 1
        elif sha256(p) != s:
            print(f"MISMATCH: {p}", file=sys.stderr); bad += 1
    if bad:
        print(f"FAILED: {bad} problem(s)", file=sys.stderr); return 1
    print(f"ALL CHECKSUMS OK ({len(entries)} files)")
    if remove:
        for x in glob.glob("**/*.part.[0-9][0-9][0-9]", recursive=True):
            os.remove(x)
        print("parts removed")
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_with_fallback(urls, dest: Path, min_bytes: int, hf_token: str = "") -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    for url in urls:
        print(f"  -> Trying {url} ...")
        tmp = dest.with_suffix(".download")
        if tmp.exists():
            tmp.unlink()
        try:
            if shutil.which("curl"):
                cmd = ["curl", "-fL", "--retry", "3", "--connect-timeout", "20", "-o", str(tmp), url]
                if hf_token and "huggingface.co" in url:
                    cmd[1:1] = ["-H", f"Authorization: Bearer {hf_token}"]
                res = subprocess.run(cmd, check=False)
                ok = (res.returncode == 0)
            else:
                req = urllib.request.Request(url, headers={"User-Agent": "SovereignConnectors-SmugglersCove/1.0"})
                if hf_token and "huggingface.co" in url:
                    req.add_header("Authorization", f"Bearer {hf_token}")
                with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as out:
                    shutil.copyfileobj(resp, out)
                ok = True
            if ok and tmp.exists() and tmp.stat().st_size >= min_bytes:
                tmp.replace(dest)
                return url
            else:
                size_got = tmp.stat().st_size if tmp.exists() else 0
                print(f"     [WARN] Download incomplete or below floor ({size_got} < {min_bytes} B); trying next URL.")
        except Exception as exc:
            print(f"     [WARN] {url} failed: {exc}")
        finally:
            if tmp.exists():
                tmp.unlink()
    raise RuntimeError(f"All candidate URLs failed for {dest.name}")


def slice_file(src: Path, out_dir: Path, chunk_bytes: int = CHUNK_BYTES):
    size = src.stat().st_size
    digest = sha256_file(src)
    shards = []
    if size <= chunk_bytes:
        target = out_dir / src.name
        shutil.copy2(src, target)
        shards.append({"shard": target.name, "bytes": size, "sha256": digest})
        return digest, size, shards

    with src.open("rb") as f:
        idx = 0
        while True:
            buf = f.read(chunk_bytes)
            if not buf:
                break
            part_name = f"{src.name}.part.{idx:03d}"
            part_path = out_dir / part_name
            part_path.write_bytes(buf)
            shards.append({
                "shard": part_name,
                "bytes": len(buf),
                "sha256": hashlib.sha256(buf).hexdigest(),
            })
            idx += 1
    return digest, size, shards


def run_self_test() -> int:
    import tempfile
    print("[SELF-TEST] Verifying <=7.0MB slicer + extract_smuggle.py round-trip...")
    with tempfile.TemporaryDirectory() as td:
        td_path = Path(td)
        raw_dir = td_path / "raw"
        pack_dir = td_path / "pack"
        raw_dir.mkdir()
        pack_dir.mkdir()

        f_small = raw_dir / "yunet_mock.onnx"
        f_large = raw_dir / "depth_mock.onnx"
        f_small.write_bytes(os.urandom(100_000))
        f_large.write_bytes(os.urandom(15_500_000))

        sums = []
        for f in (f_small, f_large):
            digest, sz, shards = slice_file(f, pack_dir, CHUNK_BYTES)
            assert all(s["bytes"] <= CHUNK_BYTES for s in shards), "Shard exceeded 7,000,000 bytes!"
            sums.append(f"{digest}  {f.name}")
            print(f"  sliced {f.name} ({sz} B) -> {len(shards)} shard(s)")

        (pack_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
        extractor = pack_dir / "extract_smuggle.py"
        extractor.write_text(EXTRACT_SMUGGLE_CODE, encoding="utf-8")
        extractor.chmod(0o755)

        res = subprocess.run([sys.executable, str(extractor), "--remove-parts"], capture_output=True, text=True)
        print(res.stdout.strip())
        if res.returncode != 0:
            print(res.stderr, file=sys.stderr)
            return 1
        assert (pack_dir / "yunet_mock.onnx").exists()
        assert (pack_dir / "depth_mock.onnx").stat().st_size == 15_500_000
    print("[SELF-TEST] PASS — 100% compatible with Smuggler's Cove extract_smuggle.py.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Pack NTTG 5-model ONNX suite for Smuggler's Cove (<=7.0MB shards).")
    parser.add_argument("--work-dir", default="/tmp/nttg_smugglers_cove_build", help="Temporary build directory")
    parser.add_argument("--rclone-remote", default="", help="Optional rclone remote name (e.g., gdrive) to auto-upload")
    parser.add_argument("--cove-models-folder-id", default="1Yxj0uM97sGNnpWmLKJULrrWzhXCYS_30", help="Smuggler's Cove/models Drive Folder ID")
    parser.add_argument("--pipe-folder-id", default="1u_1F39n0LLXtattd7cq5jLgFYd0zzd1h", help="heavy-olette-drive-pipe Drive Folder ID")
    parser.add_argument("--self-test", action="store_true", help="Run offline round-trip slicer + extract_smuggle verification")
    args = parser.parse_args()

    if args.self_test:
        return run_self_test()

    hf_token = os.environ.get("HF_TOKEN", "")
    work = Path(args.work_dir).resolve()
    raw_dir = work / "raw_onnx"
    pack_dir = work / "nttg_onnx_pack_20261126"
    if pack_dir.exists():
        shutil.rmtree(pack_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    pack_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "pack_id": "nttg_onnx_pack_20261126",
        "created_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "chunk_ceiling_bytes": CHUNK_BYTES,
        "target_smugglers_cove_models_folder_id": args.cove_models_folder_id,
        "target_olette_pipe_folder_id": args.pipe_folder_id,
        "target_vesper_cut05_folder_id": "1-0qIQdFKiOOO-gHBsV9VWzDr7K0UVwmY",
        "models": [],
    }
    sha_lines = []
    total_bytes = 0
    total_shards = 0

    for m in MODELS:
        print(f"[{m['slot']}] Fetching {m['filename']} ...")
        raw_path = raw_dir / m["filename"]
        if not (raw_path.exists() and raw_path.stat().st_size >= m["min_bytes"]):
            used_url = download_with_fallback(m["urls"], raw_path, m["min_bytes"], hf_token=hf_token)
        else:
            used_url = "cached_local"
        digest, size, shards = slice_file(raw_path, pack_dir, CHUNK_BYTES)
        sha_lines.append(f"{digest}  {m['filename']}")
        total_bytes += size
        total_shards += len(shards)
        manifest["models"].append({
            "slot": m["slot"],
            "filename": m["filename"],
            "role": m["role"],
            "source_url": used_url,
            "full_bytes": size,
            "full_sha256": digest,
            "shard_count": len(shards),
            "shards": shards,
        })
        print(f"     OK: {m['filename']} ({size / 1e6:.2f} MB) -> {len(shards)} shard(s), sha256={digest[:12]}...")

    (pack_dir / "SHA256SUMS.txt").write_text("\n".join(sha_lines) + "\n", encoding="utf-8")
    extractor = pack_dir / "extract_smuggle.py"
    extractor.write_text(EXTRACT_SMUGGLE_CODE, encoding="utf-8")
    extractor.chmod(0o755)
    manifest["total_full_bytes"] = total_bytes
    manifest["total_shard_files"] = total_shards
    (pack_dir / "NTTG_ONNX_PACK_MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    verify_dir = work / "verify_tmp"
    if verify_dir.exists():
        shutil.rmtree(verify_dir)
    shutil.copytree(pack_dir, verify_dir)
    chk = subprocess.run([sys.executable, str(verify_dir / "extract_smuggle.py")], capture_output=True, text=True)
    shutil.rmtree(verify_dir, ignore_errors=True)
    if chk.returncode != 0:
        print(chk.stderr, file=sys.stderr)
        raise RuntimeError("Post-pack extract_smuggle verification failed!")

    print("\n======================================================================")
    print(f"PACK READY: {pack_dir}")
    print(f"Models: {len(MODELS)} | Total Size: {total_bytes / 1e6:.2f} MB | Shards (<=7.0 MB): {total_shards}")
    print("Verification: ALL CHECKSUMS OK")
    print("======================================================================")

    if args.rclone_remote:
        remote = args.rclone_remote.rstrip(":")
        for label, fid in [
            ("Smuggler's Cove/models", args.cove_models_folder_id),
            ("heavy-olette-drive-pipe", args.pipe_folder_id),
        ]:
            print(f"[RCLONE] Uploading to {label} ({fid})...")
            subprocess.run(
                [
                    "rclone", "copy", str(pack_dir),
                    f"{remote},root_folder_id={fid}:nttg_onnx_pack_20261126",
                    "--transfers", "8", "--stats-one-line", "-P",
                ],
                check=True,
            )
    else:
        print("\nNext step (CWO3 Rclone Config) — upload to both Drive folders:")
        print(f"  rclone copy \"{pack_dir}\" \"<REMOTE>,root_folder_id={args.cove_models_folder_id}:nttg_onnx_pack_20261126\" --transfers 8 -P")
        print(f"  rclone copy \"{pack_dir}\" \"<REMOTE>,root_folder_id={args.pipe_folder_id}:nttg_onnx_pack_20261126\" --transfers 8 -P")
    return 0


if __name__ == "__main__":
    sys.exit(main())
