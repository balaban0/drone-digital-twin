"""Checkerboard calibration of the drone camera: focal length, principal point and lens distortion.

Record the board in the SAME video mode as the flights (1920x1080 24p for the Phantom 3 Pro config).
Photo mode and other video modes use a different crop of the sensor and give different intrinsics.

Print a checkerboard and tape it flat to something stiff (cardboard bends). Film it from about 0.5-2 m
while moving slowly. Tilt the board in different directions (up to ~45 deg) and bring it into every
part of the image, especially the corners, where the wide lens distorts most. Fast motion blurs frames.

    python python/calibrate_camera.py calib.mp4 --cols 9 --rows 6 --square 25
    python python/calibrate_camera.py calib_photos/ --preview data/calib_preview --no-write

--cols / --rows count INNER corners: a board of 10 x 7 squares has 9 x 6. The square size only scales
the board poses. The intrinsics do not depend on it.

The result (OpenCV model, distortion k1 k2 p1 p2 k3) is written into the camera config that Unity
reads. The values it replaces are kept under "previous".
"""
import argparse
import datetime
import json
import math
import sys
from pathlib import Path

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config" / "cameras" / "phantom3pro_fc300x_1080p.json"
VIDEO_EXT = {".mp4", ".mov", ".avi", ".mkv", ".m4v"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".bmp", ".tif", ".tiff"}
CALIBRATED_KEYS = ("image_size", "focal_length_px", "principal_point_px", "skew", "radial_distortion",
                   "tangential_distortion", "hfov_deg", "vfov_deg", "focal_length_px_95ci", "source", "_comment")


def frames(inputs, every):
    """Yields (name, BGR image) from images and from videos (one frame every `every` seconds)."""
    for inp in inputs:
        p = Path(inp)
        if not p.exists():
            sys.exit(f"not found: {p}")
        files = sorted(f for f in p.iterdir() if f.suffix.lower() in VIDEO_EXT | IMAGE_EXT) if p.is_dir() else [p]
        for f in files:
            if f.suffix.lower() in IMAGE_EXT:
                img = cv2.imread(str(f))
                if img is None:
                    print(f"  cannot read {f}", file=sys.stderr)
                else:
                    yield f.name, img
                continue
            cap = cv2.VideoCapture(str(f))
            if not cap.isOpened():
                print(f"  cannot open {f}", file=sys.stderr)
                continue
            fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
            step, i = max(1, round(every * fps)), 0
            while cap.grab():
                if i % step == 0:
                    ok, img = cap.retrieve()
                    if ok:
                        yield f"{f.name}@{i / fps:.1f}s", img
                i += 1
            cap.release()


def find_corners(gray, size):
    """Inner corners (N x 2, row by row) or None if the whole board is not visible."""
    # Most video frames show no complete board, so reject them cheaply on a small copy first.
    s = 640.0 / gray.shape[1]
    small = cv2.resize(gray, None, fx=s, fy=s, interpolation=cv2.INTER_AREA) if s < 1 else gray
    flags = cv2.CALIB_CB_FAST_CHECK | cv2.CALIB_CB_ADAPTIVE_THRESH | cv2.CALIB_CB_NORMALIZE_IMAGE
    if not cv2.findChessboardCorners(small, size, flags=flags)[0]:
        return None
    ok, c = cv2.findChessboardCornersSB(gray, size, flags=cv2.CALIB_CB_EXHAUSTIVE | cv2.CALIB_CB_ACCURACY)
    return c.reshape(-1, 2).astype(np.float32) if ok else None


def calibrate(obj, pts, size, flags):
    rms, K, D, rvecs, _, std, _, per_view = cv2.calibrateCameraExtended(
        [obj] * len(pts), pts, size, None, None, flags=flags,
        criteria=(cv2.TERM_CRITERIA_COUNT | cv2.TERM_CRITERIA_EPS, 200, 1e-10))
    return rms, K, D.ravel()[:5], rvecs, std.ravel(), per_view.ravel()


def fov_deg(K, D, w, h):
    """(pinhole HFOV, VFOV) from the focal length, and the true HFOV with distortion (edge midpoints)."""
    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    pin = (math.degrees(math.atan(cx / fx) + math.atan((w - cx) / fx)),
           math.degrees(math.atan(cy / fy) + math.atan((h - cy) / fy)))
    edge = cv2.undistortPoints(np.array([[[0, cy]], [[w, cy]]], np.float64), K, D).reshape(-1, 2)
    true_h = math.degrees(math.atan(-edge[0, 0]) + math.atan(edge[1, 0]))
    return pin, true_h


def coverage(pts, w, h, n=3):
    grid = np.zeros((n, n), int)
    for p in pts:
        ix = np.clip((p[:, 0] / w * n).astype(int), 0, n - 1)
        iy = np.clip((p[:, 1] / h * n).astype(int), 0, n - 1)
        np.add.at(grid, (iy, ix), 1)
    return grid


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="videos, images, or folders of them")
    ap.add_argument("--cols", type=int, default=9, help="inner corners per row (default 9)")
    ap.add_argument("--rows", type=int, default=6, help="inner corners per column (default 6)")
    ap.add_argument("--square", type=float, default=25.0, help="square size in mm (default 25)")
    ap.add_argument("--every", type=float, default=0.5, help="seconds between sampled video frames (default 0.5)")
    ap.add_argument("--min-move", type=float, default=0.03,
                    help="skip a view whose corners moved less than this fraction of the image diagonal "
                         "from an accepted view (default 0.03)")
    ap.add_argument("--max-views", type=int, default=80, help="use at most this many views (default 80)")
    ap.add_argument("--fix-k3", action="store_true", help="fit only k1 k2 (use with few or poorly spread views)")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="camera config to update")
    ap.add_argument("--out", type=Path, help="write here instead of overwriting --config")
    ap.add_argument("--no-write", action="store_true", help="only print the result")
    ap.add_argument("--preview", type=Path, help="folder for undistorted views with the detected corners")
    a = ap.parse_args()

    pattern = (a.cols, a.rows)
    obj = np.zeros((a.cols * a.rows, 3), np.float32)
    obj[:, :2] = np.mgrid[0:a.cols, 0:a.rows].T.reshape(-1, 2) * a.square

    cfg = json.loads(a.config.read_text(encoding="utf-8")) if a.config.exists() else {}
    size = None
    names, pts, previews = [], [], []
    seen = found = 0
    for name, img in frames(a.inputs, a.every):
        h, w = img.shape[:2]
        if size is None:
            size = (w, h)
            want = cfg.get("image_size")
            if want and list(size) != list(want) and not a.out:
                sys.exit(f"frames are {w}x{h} but {a.config.name} is for {want[0]}x{want[1]}. "
                         "Record in that video mode, or pass --out for a new config.")
        elif (w, h) != size:
            print(f"  {name}: {w}x{h}, not {size[0]}x{size[1]}, skipped", file=sys.stderr)
            continue
        seen += 1
        c = find_corners(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY), pattern)
        if c is None:
            continue
        found += 1
        diag = math.hypot(w, h)
        if any(np.linalg.norm(c - q, axis=1).mean() < a.min_move * diag for q in pts):
            continue
        names.append(name)
        pts.append(c)
        if a.preview:
            previews.append(cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1])
        print(f"  view {len(pts):3d}: {name}")

    print(f"{seen} frame(s), board found in {found}, {len(pts)} distinct view(s)")
    if len(pts) < 10:
        sys.exit("need at least 10 distinct views: move the board around more, or lower --min-move")

    keep = list(range(len(pts)))
    if len(keep) > a.max_views:
        keep = [keep[round(i)] for i in np.linspace(0, len(keep) - 1, a.max_views)]

    flags = cv2.CALIB_FIX_K3 if a.fix_k3 else 0
    w, h = size
    # Drop views that fit much worse than the rest (blur, a bent board, a wrong detection) and refit.
    for _ in range(3):
        rms, K, D, rvecs, std, err = calibrate(obj, [pts[i] for i in keep], size, flags)
        limit = max(2.5 * float(np.median(err)), 1.0)
        bad = [keep[j] for j in range(len(keep)) if err[j] > limit]
        if not bad or len(keep) - len(bad) < 10:
            break
        for i in bad:
            print(f"  dropped {names[i]} (error {err[keep.index(i)]:.2f} px)")
        keep = [i for i in keep if i not in bad]

    fx, fy, cx, cy = K[0, 0], K[1, 1], K[0, 2], K[1, 2]
    k1, k2, p1, p2, k3 = D
    (hfov, vfov), true_hfov = fov_deg(K, D, w, h)
    tilt = [math.degrees(math.acos(abs(cv2.Rodrigues(r)[0][2, 2]))) for r in rvecs]

    print(f"\nviews used      {len(keep)}")
    print(f"RMS error       {rms:.3f} px   (per view: median {np.median(err):.3f}, max {err.max():.3f})")
    print(f"focal length    fx {fx:.1f} +- {1.96 * std[0]:.1f}   fy {fy:.1f} +- {1.96 * std[1]:.1f} px (95%)")
    print(f"principal point cx {cx:.1f} +- {1.96 * std[2]:.1f}   cy {cy:.1f} +- {1.96 * std[3]:.1f} px")
    print(f"distortion      k1 {k1:.5f}  k2 {k2:.5f}  p1 {p1:.5f}  p2 {p2:.5f}  k3 {k3:.5f}")
    print(f"field of view   pinhole {hfov:.1f} x {vfov:.1f} deg, with distortion {true_hfov:.1f} deg horizontal")
    print(f"board tilt      {min(tilt):.0f} to {max(tilt):.0f} deg")
    grid = coverage([pts[i] for i in keep], w, h)
    print("corner coverage (3 x 3 image grid, share of all corners):")
    for row in grid:
        print("   " + "  ".join(f"{v / grid.sum():5.1%}" for v in row))

    if max(tilt) < 20:
        print("WARNING: the board was almost always facing the camera; the focal length is poorly constrained. "
              "Tilt it more.")
    if min(grid[0, 0], grid[0, -1], grid[-1, 0], grid[-1, -1]) < 0.01 * grid.sum():
        print("WARNING: few corners near the image corners; the distortion there is extrapolated.")
    if rms > 1.0:
        print("WARNING: RMS above 1 px. Check for blur, a bent board, or a wrong --cols/--rows.")

    if a.preview:
        a.preview.mkdir(parents=True, exist_ok=True)
        for i in [keep[0], keep[len(keep) // 2], keep[-1]]:
            img = cv2.imdecode(previews[i], cv2.IMREAD_COLOR)
            cv2.drawChessboardCorners(img, pattern, pts[i].reshape(-1, 1, 2), True)
            both = np.hstack([img, cv2.undistort(img, K, D)])
            out = a.preview / (names[i].replace("@", "_").replace(".", "_") + ".jpg")
            cv2.imwrite(str(out), cv2.resize(both, None, fx=0.5, fy=0.5))
        print(f"previews (left original, right undistorted) in {a.preview}")

    if a.no_write:
        return
    previous = {k: cfg[k] for k in CALIBRATED_KEYS if k in cfg}
    cfg.update({
        "_comment": "Checkerboard calibration, see source. Written by python/calibrate_camera.py.",
        "image_size": [w, h],
        "focal_length_px": [round(fx, 1), round(fy, 1)],
        "principal_point_px": [round(cx, 1), round(cy, 1)],
        "skew": 0,
        "radial_distortion": [round(float(k1), 6), round(float(k2), 6), round(float(k3), 6)],
        "tangential_distortion": [round(float(p1), 6), round(float(p2), 6)],
        "hfov_deg": round(hfov, 1),
        "vfov_deg": round(vfov, 1),
        "focal_length_px_95ci": [round(fx - 1.96 * std[0], 1), round(fx + 1.96 * std[0], 1)],
        "source": {
            "method": "OpenCV calibrateCamera, model k1 k2 p1 p2 k3" + (" (k3 fixed at 0)" if a.fix_k3 else "")
                      + ". Views fitting worse than 2.5x the median error were dropped.",
            "date": datetime.date.today().isoformat(),
            "inputs": [Path(p).name for p in a.inputs],
            "board": f"{a.cols} x {a.rows} inner corners, {a.square:g} mm squares",
            "views": len(keep),
            "rms_px": round(float(rms), 3),
            "board_tilt_deg": [round(min(tilt)), round(max(tilt))],
            "hfov_with_distortion_deg": round(true_hfov, 1),
            "note": "hfov_deg / vfov_deg are pinhole values from the focal length. The real field of view "
                    "is wider because of the barrel distortion.",
        },
    })
    if previous:
        cfg["previous"] = previous
    out = a.out or a.config
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    print(f"written to {out}")


if __name__ == "__main__":
    main()
