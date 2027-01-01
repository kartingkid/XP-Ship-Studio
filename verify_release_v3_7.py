#!/usr/bin/env python3
"""Release gate: real browser regression suite and isolated SeaTraffic export."""
from pathlib import Path
import hashlib
import math
import sys
import tempfile
import unittest

import tkinter
import numpy as np
from PIL import Image, __version__ as pillow_version
import xp_ship_studio as studio
from seatraffic_export import CATEGORIES, export_vessel


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def sha256(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run_browser_suite():
    suite = unittest.defaultTestLoader.loadTestsFromName("test_fsx_integration")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    require(result.wasSuccessful(), "Browser regression suite failed")
    require(result.testsRun >= 79, "Accepted O2.7 regression tests are missing")
    require(not result.skipped,
            "Release gate requires all browser and real exporter tests. Run from a desktop terminal.")
    print(f"PASS: All {result.testsRun} regression tests, no skips")


def run_export_smoke():
    """Use an existing original sample vessel; never scan or export to user assets."""
    with tempfile.TemporaryDirectory(prefix="xp-ship-studio-v37-test-") as tmp:
        root = Path(tmp)
        component_dir = root / "source"
        incoming = root / "incoming"
        incoming.mkdir()
        source = Path(studio.generate_ship("arrow", str(component_dir))).resolve()
        originals = {p.name: sha256(p) for p in component_dir.iterdir() if p.is_file()}
        require(source.is_file(), "Sample component missing")
        source_scene = studio.Scene()
        source_scene.add(str(source))
        require(len(source_scene.objs) == 1 and len(source_scene.objs[0].tris) > 0,
                "Original sample source preview empty")
        category = "veh/big" if "veh/big" in CATEGORIES else next(iter(CATEGORIES))
        model, meta = export_vessel([str(source)], str(incoming), "Release Smoke Test",
                                    category, "negative", 0.0, {},
                                    day_gamma=1.0, source_uv="top", thumbnail=True)
        model = Path(model).resolve()
        require(model.is_file() and model.is_relative_to(incoming),
                "Export not saved in isolated incoming folder")
        scene, info = studio.load_final_preview(model)
        require(info["triangles"] > 0 and meta["triangles"] == info["triangles"],
                "Final preview triangle counts do not agree")
        require(all(math.isfinite(info[k]) and info[k] > 0 for k in ("length_m", "beam_m")),
                "Invalid vessel dimensions")
        require(abs(info["bow_z"]) <= 0.001, "Final exported bow not at Z=0")
        require(abs(float(meta["day_gamma"]) - 1.0) < 0.001, "Wrong saved gamma")
        require(info["counterclockwise"] == 0, "Final OBJ8 contains incorrectly wound faces")
        require(bool(meta.get("thumbnail")), f"Final thumbnail missing: {meta.get('thumbnail_warning', '')}")
        reference = Path(meta["thumbnail"])
        candidates = (reference,) if reference.is_absolute() else (model.parent/reference, incoming/reference, reference)
        thumbnail = next((p.resolve() for p in candidates if p.is_file()
                          and p.resolve().is_relative_to(incoming)), None)
        require(thumbnail is not None, "Final thumbnail is not in the isolated incoming folder")
        with Image.open(thumbnail) as im:
            im.verify()
        camera = studio.Camera()
        center, size = scene.bounds()
        camera.target = center.astype(np.float64)
        camera.dist = max(15.0, size * 1.25)
        for mode in ("day", "night"):
            image, stats = studio.render(scene, camera, 480, 300, mode=mode,
                                         budget=2_000_000)
            require(image.shape == (300, 480, 3) and stats["visible_pixels"] > 0,
                    f"Empty {mode} final preview")
        require(originals == {p.name: sha256(p) for p in component_dir.iterdir() if p.is_file()},
                "Export changed original source component files")
        print(f"PASS: Sample generation -> source preview -> SeaTraffic OBJ8 -> day/night final preview")
        print(f"PASS: {info['triangles']:,} triangles, {info['length_m']:.2f} m length; final thumbnail verified")
        print("PASS: Original sample files unchanged; all outputs isolated in a temporary directory")


def main():
    require(studio.APP_VERSION == "3.7", "Incorrect application version")
    print(f"XP Ship Studio {studio.APP_VERSION}; Python {sys.version.split()[0]}")
    print(f"Tk {tkinter.TkVersion}; NumPy {np.__version__}; Pillow {pillow_version}")
    run_browser_suite()
    run_export_smoke()
    print("PASS: v3.7 release regression gate")


if __name__ == "__main__":
    main()
