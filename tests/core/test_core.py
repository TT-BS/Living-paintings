"""Fast checks for the core picture tools. Run: python3 -m unittest discover -s tests/core

They pin the promises the speed work relies on: the cropped morphology equals the full-frame
transform, and the patch fill is deterministic and matches a plain reference of its distance.
"""
import fcntl
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest import mock

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
from lp import imgops as io  # noqa: E402
from lp import bundle, inpaint, layers, photo, scenecheck, segment, watermark  # noqa: E402


def _reference_dist(pad, cpad, half, ty, tx, sy, sx, offs):
    """The original 2-D indexed patch distance, kept as the reference."""
    d = np.zeros(len(ty), dtype=np.float32)
    wsum = np.zeros(len(ty), dtype=np.float32)
    for dy, dx in offs:
        yy, xx = ty + half + dy, tx + half + dx
        df = pad[yy, xx] - pad[sy + half + dy, sx + half + dx]
        w = cpad[yy, xx]
        d += (df * df).sum(-1) * w
        wsum += w
    return d / np.maximum(wsum, 1e-6)


class Morphology(unittest.TestCase):
    def test_cropped_equals_full_frame(self):
        rng = np.random.default_rng(1)
        for _ in range(300):
            H, W = rng.integers(3, 60, 2)
            m = np.zeros((H, W), bool)
            for _ in range(rng.integers(0, 4)):
                y, x = rng.integers(0, H), rng.integers(0, W)
                m[y:y + rng.integers(1, 15), x:x + rng.integers(1, 15)] = True
            if rng.random() < 0.3:
                m |= rng.random((H, W)) < 0.03
            r = float(rng.choice([0.5, 1, 1.5, 2, 3.7, 7, 12]))
            np.testing.assert_array_equal(io.dilate(m, r), ndi.distance_transform_edt(~m) <= r)
            np.testing.assert_array_equal(io.erode(m, r), ndi.distance_transform_edt(m) > r)


class PatchFill(unittest.TestCase):
    def _picture(self):
        rng = np.random.default_rng(7)
        y, x = np.mgrid[0:96, 0:128].astype(np.float32)
        img = np.stack([np.sin(x / 9) * 0.3 + 0.5, np.cos(y / 7) * 0.3 + 0.5, (x + y) / 224], -1).astype(np.float32)
        img += rng.random(img.shape).astype(np.float32) * 0.05
        hole = np.zeros((96, 128), bool)
        hole[30:60, 40:80] = True
        return img, hole

    def _patches(self, dtype):
        img, hole = self._picture()
        half = 3
        pad = np.pad(img, ((half, half), (half, half), (0, 0)), mode="edge").astype(dtype)
        cpad = np.pad(np.where(hole, 0.3, 1.0).astype(np.float32), ((half, half), (half, half)), mode="edge")
        P = np.zeros((pad.shape[0] * pad.shape[1], 4), dtype)
        P[:, :3] = pad.reshape(-1, 3)
        rng = np.random.default_rng(3)
        n = 2 * inpaint._BLOCK + 500             # more than one block, the last one short
        at = [rng.integers(0, m, n) for m in (96, 128, 96, 128, 96, 128)]
        flat = [(y + half) * pad.shape[1] + x + half for y, x in zip(at[::2], at[1::2])]
        return half, pad, cpad, P, cpad.reshape(-1), at, flat

    def test_distance_matches_reference(self):
        for dtype in (np.float32, np.float64):
            half, pad, cpad, P, C, at, (t, now, cand) = self._patches(dtype)
            for step in (1, 2):
                offs = inpaint._offsets(half, step)
                flat = [dy * pad.shape[1] + dx for dy, dx in offs]
                want = _reference_dist(pad, cpad, half, at[0], at[1], at[2], at[3], offs)
                best, weight = inpaint._dist(P, C, t, now, flat)
                np.testing.assert_array_equal(best, want)
                # giving up early on a losing candidate never changes who wins, or the winner's score
                full = _reference_dist(pad, cpad, half, at[0], at[1], at[4], at[5], offs)
                won, score = inpaint._improve(P, C, t, cand, flat, weight, best)
                np.testing.assert_array_equal(won, np.flatnonzero(full < want))
                np.testing.assert_array_equal(score, full[won])

    def test_fill_is_deterministic_and_keeps_known_paint(self):
        img, hole = self._picture()
        a = inpaint.fill(img, hole, seed=0)
        b = inpaint.fill(img, hole, seed=0)
        np.testing.assert_array_equal(a, b)
        np.testing.assert_array_equal(a[~hole], img[~hole])
        self.assertTrue(np.isfinite(a).all())


class Cut(unittest.TestCase):
    """A small plan through the whole cut: the cache and the crops must not show in the result."""

    def _cut(self, folder):
        plan = {"image": "in.png", "out": "work", "base": "back", "layers": [
            {"id": "red", "parts": [{"poly": [[30, 30], [70, 28], [72, 66], [32, 68]]}]},
            {"id": "blue", "feather": 2, "parts": [{"poly": [[60, 50], [110, 52], [108, 84], [62, 80]]}],
             "fill": {"method": "smooth", "avoid": ["red"]}}]}
        man = layers.build(plan, folder, log=lambda m: None)
        files = {}
        for base, _, names in os.walk(os.path.join(folder, "work")):
            for name in names:
                if not name.endswith(".npz"):
                    with open(os.path.join(base, name), "rb") as f:
                        files[name] = f.read()
        return man, files

    def test_cold_equals_warm_and_rest_is_the_picture(self):
        y, x = np.mgrid[0:96, 0:128].astype(np.float32)
        img = np.stack([x / 160, y / 120, 0.4 + 0.2 * np.sin(x / 9)], -1)
        img[30:68, 30:72] = (0.8, 0.2, 0.2)
        img[52:82, 60:110] = (0.2, 0.2, 0.8)
        with tempfile.TemporaryDirectory() as folder:
            io.save_image(img, os.path.join(folder, "in.png"))
            man, cold = self._cut(folder)
            _, warm = self._cut(folder)
        self.assertEqual(cold, warm)
        self.assertIn("layer-blue.jpg", cold)
        self.assertLess(man["rest_error"]["mean"], 0.005)

    def test_tiny_and_thin_pictures(self):
        def cut(w, h, part, **fill):
            with tempfile.TemporaryDirectory() as folder:
                pic = np.random.default_rng(3).integers(0, 255, (h, w, 3), np.uint8)
                Image.fromarray(pic).save(os.path.join(folder, "in.png"))
                plan = {"image": "in.png", "layers": [{"id": "a", "feather": 0, "min_area": 0, "fill": fill,
                                                       "parts": [{"rect": part, "mode": "exact"}]}]}
                return layers.build(plan, folder, log=lambda m: None)
        for size in ((2000, 1), (1, 2000), (3000, 2)):              # a review sheet of these is less than a pixel high
            self.assertEqual(cut(*size, [0, 0, max(1, size[0] // 3), max(1, size[1] // 3)])["rest_error"]["max"], 0)
        for method in ("patch", "smooth"):
            for size in ((8, 8), (3, 2)):
                with self.assertRaisesRegex(ValueError, "layer a: .*leaves no paint.*none"):
                    cut(*size, [0, 0, *size], method=method)
        self.assertEqual(cut(3, 2, [0, 0, 3, 2], method="none")["rest_error"]["max"], 0)


class Selection(unittest.TestCase):
    """What a selector may lift: the thing and its real edge, not the grain of the ground beside it."""

    @staticmethod
    def _ground(base, grain, seed):
        rng = np.random.default_rng(seed)
        n = ndi.gaussian_filter(rng.standard_normal((120, 160)).astype(np.float32), (0.8, 4))
        return np.clip(np.asarray(base, np.float32) + grain * (n / n.std())[..., None], 0, 1)

    def test_a_tone_key_leaves_the_grain_of_the_ground(self):
        region = np.ones((120, 160), bool)
        line = np.zeros((120, 160), bool)
        line[10:110, 79:82] = True
        away = ~io.dilate(line, 4)
        for grain in (0.03, 0.0):
            img = self._ground((0.75, 0.8, 0.85), grain, 3)
            img[line] = (0.15, 0.2, 0.1)
            a = segment.key_tone(img, region, tone="dark", radius=6)
            self.assertGreater(a[line].min(), 0.9)
            self.assertLess((a[away] > 0.004).mean(), 0.05 if grain else 1e-9)      # it was 0.40 on the grain
            self.assertLess(a[away].mean(), 0.001)

    def test_a_feather_follows_a_fading_edge_and_leaves_a_crisp_one(self):
        y, x = np.mgrid[0:120, 0:160].astype(np.float32)
        disc = (np.hypot(x - 80, y - 60) < 32).astype(np.float32)
        ground, paint = self._ground((0.92, 0.9, 0.84), 0.012, 4), self._ground((0.6, 0.22, 0.36), 0.03, 5)
        for blur, fades in ((5.0, True), (0.6, False)):
            truth = ndi.gaussian_filter(disc, blur)
            img = paint * truth[..., None] + ground * (1 - truth[..., None])
            a = segment.soften(img, truth > 0.5, 1.0)
            out = ndi.distance_transform_edt(truth <= 0.5)
            ring = (out > 5) & (out <= 7)                # beyond what a feather of 1 reaches (3 px)
            if fades:
                self.assertGreater(truth[ring].mean(), 0.1)
                self.assertLess(np.abs(a - truth)[ring].mean(), 0.05)
                self.assertEqual(float(a[out > 17].max()), 0.0)
            else:
                self.assertEqual(float(a[out > 3].max()), 0.0)

    @staticmethod
    def _painted(ground, *coats):
        """A 120 x 160 picture: `ground` (a colour or a picture), then (coverage, colour) coats, the last on top."""
        img = np.broadcast_to(np.asarray(ground, np.float32), (120, 160, 3))
        for cover, colour in coats:
            img = img * (1 - cover[..., None]) + np.asarray(colour, np.float32) * cover[..., None]
        return img

    def test_a_ring_a_shadow_or_a_graded_ground_is_not_a_fading_edge(self):
        """Each of these went with the disc at 0.3 to 0.7 alpha while coverage beyond the feather was all it took."""
        y, x = np.mgrid[0:120, 0:160].astype(np.float32)
        far = np.hypot(x - 80, y - 60)
        disc = lambda radius: np.clip(radius + 0.5 - far, 0, 1)
        soft = ndi.gaussian_filter((far < 26).astype(np.float32), 6)
        paper, green, dark, red = (0.92, 0.9, 0.86), (0.27, 0.43, 0.24), (0.16, 0.14, 0.15), (0.47, 0.24, 0.2)
        cream, moon = (0.98, 0.96, 0.92), (0.98, 0.96, 0.78)
        sky = np.float32((0.16, 0.24, 0.47)) + np.clip((y - 20) / 80, 0, 1)[..., None] * np.float32((0.82, 0.64, 0.27))
        cases = {
            "petals round a flower's centre": (green, (disc(28), (0.94, 0.84, 0.47)), (disc(20), cream)),
            "an iris round a pupil": (cream, (disc(30), (0.59, 0.41, 0.24)), (disc(20), (0.12, 0.1, 0.09))),
            "a contour line": (cream, (disc(23), (0.08, 0.08, 0.08)), (disc(20), (0.78, 0.2, 0.16))),
            "bands of colour": (green, (disc(32), (0.67, 0.59, 0.39)), (disc(28), (0.78, 0.71, 0.51)),
                                (disc(24), (0.9, 0.82, 0.67)), (disc(20), cream)),
            "a graded sky": (sky, (disc(20), (0.59, 0.47, 0.43))),
            "a soft shadow": (paper, (soft * 0.6, dark), (disc(20), dark)),
            "a glow": ((0.08, 0.1, 0.2), (soft * 0.5, moon), (disc(20), moon)),
            "a crisp edge, then a ramp": (paper, (0.85 * np.clip(1 - (far - 20) / 14, 0, 1), red), (disc(20), red)),
        }
        mask = disc(20) > 0.5
        out = ndi.distance_transform_edt(~mask)
        for name, coats in cases.items():
            img = self._painted(*coats)
            for blur in (0.0, 1.0):                      # as painted, and as a slightly soft photo of it
                with self.subTest(name, blur=blur):
                    a = segment.soften(ndi.gaussian_filter(img, (blur, blur, 0)) if blur else img, mask, 1.0)
                    self.assertEqual(float(a[out > 3].max()), 0.0)          # a feather of 1 reaches 3 px, and no more

    def test_a_hard_side_and_a_fading_side_of_one_object(self):
        y, x = np.mgrid[0:120, 0:160].astype(np.float32)
        disc = (np.hypot(x - 80, y - 60) < 32).astype(np.float32)
        truth = np.where(x < 96, ndi.gaussian_filter(disc, 0.5), ndi.gaussian_filter(disc, 5.0))    # a third fades
        ground, paint = self._ground((0.92, 0.9, 0.84), 0.012, 4), self._ground((0.6, 0.22, 0.36), 0.03, 5)
        img = paint * truth[..., None] + ground * (1 - truth[..., None])
        a = segment.soften(img, truth > 0.5, 1.0)
        out = ndi.distance_transform_edt(truth <= 0.5)
        ring = (out > 5) & (out <= 7)
        self.assertEqual(float(a[(out > 3) & (x < 84)].max()), 0.0)                 # the hard side keeps its feather
        self.assertGreater(truth[ring & (x > 108)].mean(), 0.1)
        self.assertLess(np.abs(a - truth)[ring & (x > 108)].mean(), 0.05)           # the fading side is followed

    def test_a_brushy_ground_keeps_the_feather(self):
        """Repainting a wider band of strong brushwork costs more than the pale outline it would remove."""
        y, x = np.mgrid[0:120, 0:160].astype(np.float32)
        truth = ndi.gaussian_filter((np.hypot(x - 80, y - 60) < 32).astype(np.float32), 5.0)
        ground, paint = self._ground((0.5, 0.55, 0.5), 0.12, 4), self._ground((0.6, 0.22, 0.36), 0.03, 5)
        a = segment.soften(paint * truth[..., None] + ground * (1 - truth[..., None]), truth > 0.5, 1.0)
        self.assertEqual(float(a[ndi.distance_transform_edt(truth <= 0.5) > 3].max()), 0.0)

    def test_a_shrunk_selection_keeps_the_plain_feather(self):
        """`grow: -N` on a wash: following the fade out again would give back part of what was taken off."""
        y, x = np.mgrid[0:120, 0:160].astype(np.float32)
        cover = ndi.gaussian_filter(np.clip(40.5 - np.hypot(x - 80, y - 60), 0, 1), 5.0)[..., None]
        img = np.float32((0.24, 0.2, 0.18)) * cover + np.float32((0.92, 0.9, 0.86)) * (1 - cover)
        spec = {"parts": [{"mode": "wand", "wand": [[80, 60]], "tol": 0.3}]}
        whole = layers.layer_alpha(img, spec, 1.0)
        less = layers.layer_alpha(img, dict(spec, grow=-4), 1.0)
        hard = io.erode(whole > 0.5, 4)
        np.testing.assert_array_equal(less, segment.soften(img, hard, 1.0, fade=False))
        self.assertEqual(float(less[~io.dilate(hard, 3)].max()), 0.0)
        self.assertGreater(float(whole[~io.dilate(whole > 0.5, 3)].max()), 0.1)     # unshrunk, the fade is followed


class Watermark(unittest.TestCase):
    def test_median_on_tiles_equals_the_plain_filter(self):
        rng = np.random.default_rng(3)
        for shape in ((40, 60), (97, 200), (3, 80), (193, 96)):
            L = rng.random(shape).astype(np.float32)
            wanted = np.zeros(shape, bool)
            wanted[shape[0] // 2:, :shape[1] // 3] = True
            for size in (3, 7, 11):
                got = watermark._median_near(L, wanted, size)
                np.testing.assert_array_equal(got[wanted], ndi.median_filter(L, size=size)[wanted])

    def test_opening_by_distance_equals_the_disc(self):
        rng = np.random.default_rng(4)
        for k in (2, 3, 5, 8):
            disc = np.hypot(*np.mgrid[-k:k + 1, -k:k + 1]) <= k
            for share in (0.4, 0.55, 0.9):
                blob = ndi.gaussian_filter(rng.random((70, 90)), 3) < np.quantile(
                    ndi.gaussian_filter(rng.random((70, 90)), 3), share)
                np.testing.assert_array_equal(watermark._open_disc(blob, k), ndi.binary_opening(blob, structure=disc))

    def test_transparency_is_kept(self):
        y, x = np.mgrid[0:200, 0:300]
        pic = np.dstack([40 + x // 5, 60 + y // 4, 90 + x // 10, np.where(x < 40, 0, 255)]).astype(np.uint8)
        pic[140:162, 210:262, :3] = 235                             # the pill, and strokes of white type under it
        pic[146:156, 220:252:6, :3] = 80
        for left in range(186, 262, 6):
            pic[168:178, left:left + 2, :3] = 250
        with tempfile.TemporaryDirectory() as folder:
            src, dst = os.path.join(folder, "in.png"), os.path.join(folder, "out.png")
            Image.fromarray(pic).save(src)
            watermark.run(src, dst, pill=[204, 134, 268, 166], line=[180, 164, 266, 182])
            with Image.open(dst) as im:
                self.assertEqual(im.mode, "RGBA")
                np.testing.assert_array_equal(np.asarray(im)[..., 3], pic[..., 3])


class Bundle(unittest.TestCase):
    def test_lossless_layers_and_escaped_text(self):
        y, x = np.mgrid[0:60, 0:80]
        pic = np.dstack([x * 3, y * 4, x + y]).astype(np.uint8)
        layer = np.dstack([pic, np.where(x > 40, 255, 0)]).astype(np.uint8)
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "work", "layers"))
            Image.fromarray(pic).save(os.path.join(folder, "work", "picture.png"))
            Image.fromarray(layer).save(os.path.join(folder, "work", "layers", "a.png"))
            with open(os.path.join(folder, "work", "layers.json"), "w") as f:
                json.dump({"size": [80, 60], "layers": [{"id": "a", "src": "layers/a.png", "rect": [0, 0, 80, 60]}]}, f)
            with open(os.path.join(folder, "scene.json"), "w") as f:
                json.dump({"layers": [{"id": "a", "note": "</script><b>"}]}, f)
            out = os.path.join(folder, "out")
            for fmt in ("png", "lossless", "png"):          # one folder, formats changing: no second copy stays behind
                rep = bundle.bundle(os.path.join(folder, "scene.json"), out, title="<i>T</i>", alt='a "b"', fmt=fmt,
                                    log=lambda m: None)
                self.assertTrue(rep["asset_contract"]["all_layer_encodings_lossless"])
                files = os.listdir(os.path.join(out, "site", "layers"))
                self.assertEqual(len(files), 1)
                with Image.open(os.path.join(out, "site", "layers", files[0])) as im:
                    np.testing.assert_array_equal(np.asarray(im.convert("RGBA")), layer)
            with open(os.path.join(out, "index.html"), encoding="utf-8") as f:
                page = f.read()
        self.assertNotIn("</script><b>", page)
        self.assertNotIn("<i>T</i>", page)
        self.assertIn('alt="a &quot;b&quot;"', page)

    def test_a_pillow_that_cannot_write_webp_gives_png(self):
        with tempfile.TemporaryDirectory() as folder:
            pic = np.random.default_rng(2).integers(0, 255, (24, 32, 3), np.uint8)
            Image.fromarray(pic).save(os.path.join(folder, "p.png"))
            plan = {"image": "p.png", "format": "webp",
                    "layers": [{"id": "a", "parts": [{"rect": [8, 8, 20, 18], "mode": "exact"}]}]}
            with open(os.path.join(folder, "scene.json"), "w") as f:
                json.dump({"layers": [{"id": "base"}, {"id": "a"}]}, f)
            Image.init()
            with mock.patch.dict(Image.SAVE):
                del Image.SAVE["WEBP"]
                log = []
                layers.build(plan, folder, log=log.append)
                self.assertEqual(sum("cannot write WebP" in line for line in log), 1)
                for fmt in ("lossless", "auto", "webp"):
                    log, out = [], os.path.join(folder, fmt)
                    rep = bundle.bundle(os.path.join(folder, "scene.json"), out, fmt=fmt, log=log.append)
                    self.assertEqual(sum("cannot write WebP" in line for line in log), 1)
                    self.assertTrue(rep["asset_contract"]["all_layer_encodings_lossless"])
                    self.assertEqual(sorted(os.listdir(os.path.join(out, "site", "layers"))), ["a.png", "base.png"])

    def test_page_needs_neither_aspect_ratio_nor_an_inline_script(self):
        with tempfile.TemporaryDirectory() as folder:
            os.makedirs(os.path.join(folder, "work"))
            Image.new("RGB", (80, 60), (9, 99, 199)).save(os.path.join(folder, "work", "picture.png"))
            with open(os.path.join(folder, "work", "layers.json"), "w") as f:
                json.dump({"size": [80, 60], "layers": [{"id": "a", "src": "picture.png", "rect": [0, 0, 80, 60]}]}, f)
            with open(os.path.join(folder, "scene.json"), "w") as f:
                json.dump({"layers": [{"id": "a"}]}, f)
            bundle.bundle(os.path.join(folder, "scene.json"), os.path.join(folder, "out"), log=lambda m: None)
            pages = []
            for name in ("index.html", os.path.join("site", "index.html")):
                with open(os.path.join(folder, "out", name), encoding="utf-8") as f:
                    pages.append(f.read())
        for page in pages:                                  # Safari 14: the box must have a height of its own
            self.assertIn("height: min(94vh, calc(94vw * 60 / 80))", page.split("</style>")[0])
        # a site's Content-Security-Policy may forbid inline scripts: every script comes from a file
        self.assertIn('data-living-picture="scene.json"', pages[1])
        self.assertEqual(pages[1].count("<script"), pages[1].count("<script src="))


def _cells(lo, hi, colour, light=None, mat=False):
    """Evidence cells of one plain material in the ring lo..hi round the work (work coordinates, the work is -1..1),
    as rectify hands them to _light_colour; light(uv) scales them."""
    t = np.linspace(-hi, hi, 19)
    uv = np.array([(u, v) for u in t for v in t if lo <= max(abs(u), abs(v))])
    side = np.where(np.abs(uv[:, 1]) >= np.abs(uv[:, 0]), np.where(uv[:, 1] < 0, 0, 2), np.where(uv[:, 0] > 0, 1, 3))
    lit = np.ones(len(uv)) if light is None else light(uv)
    return {"uv": uv, "rgb": np.asarray(colour, float)[None] * lit[:, None], "side": side,
            "clip": np.zeros(len(uv), bool), "mat": mat}


def _painting(h, w, seed=3):
    """A plain synthetic painting: soft dark and mid-tone colours, and a pale blue and a pale cream patch."""
    rng = np.random.default_rng(seed)
    a = np.stack([ndi.gaussian_filter(rng.standard_normal((h, w)), 18) for _ in range(3)], -1)
    a = 0.38 + 0.12 * a / a.std()
    y, x = np.mgrid[0:h, 0:w]
    for cy, cx, colour in ((0.3, 0.3, (0.74, 0.84, 0.95)), (0.65, 0.7, (0.93, 0.90, 0.80))):
        t = np.exp(-(((y - cy * h) ** 2 + (x - cx * w) ** 2) / (0.12 * h) ** 2) ** 2)[..., None]
        a = a * (1 - t) + t * np.array(colour)
    return np.clip(a, 0.12, 0.97)


def _shot(folder, wall, rings, art, light=None, phone=False):
    """A photo (640 x 480) of art on a plain wall inside rings of flat colour [(sRGB, width px), ...], outermost
    first, seen a little from the side; light(x, y) scales it, x and y running 0..1 over the wall."""
    H, W = 480, 640
    flat = np.empty((H, W, 3))
    flat[:] = wall
    h, w = art.shape[:2]
    y, x, d = (H - h) // 2, (W - w) // 2, sum(r[1] for r in rings)
    for colour, width in rings:
        flat[y - d:y + h + d, x - d:x + w + d] = colour
        d -= width
    flat[y:y + h, x:x + w] = art
    lin = photo._lin_f(flat)
    if light is not None:
        gy, gx = np.mgrid[0:H, 0:W]
        lin = lin * np.broadcast_to(light(gx / W, gy / H), (H, W))[..., None]
    flat = np.clip(photo._srgb_f(np.clip(ndi.gaussian_filter(lin, (0.6, 0.6, 0)), 0, 1)), 0, 1)
    flat = np.uint8(np.round(255 * flat + np.random.default_rng(1).normal(0, 0.8, flat.shape)).clip(0, 255))
    see = photo._hom(np.array([[12, 8], [W - 4, -6], [W - 22, H + 10], [-6, H - 4]], float),
                     np.array([[0, 0], [W, 0], [W, H], [0, H]], float))
    pic = Image.fromarray(flat).transform((W, H), Image.PERSPECTIVE, tuple((see / see[2, 2]).ravel()[:8]),
                                          Image.BICUBIC, fillcolor=tuple(int(round(255 * c)) for c in wall))
    path, exif = os.path.join(folder, "photo.png"), Image.Exif()
    if phone:
        exif[0x8769] = {0xA405: 26}
    pic.save(path, exif=exif)
    return path


class PhotoLight(unittest.TestCase):
    """A margin or mat is believed about light, colour and whiteness only as far as the wall round the work agrees."""
    WHITE, WALL, CREAM = np.array([0.86, 0.86, 0.85]), np.array([0.80, 0.80, 0.79]), np.array([0.85, 0.77, 0.57])
    LAMP = np.array([1.27, 0.96, 0.56])            # a warm lamp the white balance left in
    GRID = np.array([(u, v) for u in np.linspace(-0.96, 0.96, 24) for v in np.linspace(-0.96, 0.96, 24)])

    def _decide(self, margin, wall=None, kind="margin", **kw):
        said = []
        out = photo._light_colour(margin, kind, self.GRID, "auto", "auto", False, True, said.append, wall, **kw)
        return out + (said,)

    def _rectify(self, *shot, **kw):
        with tempfile.TemporaryDirectory() as folder:
            return photo.rectify(_shot(folder, *shot, **kw), None)

    def test_a_tint_the_wall_does_not_share_is_not_a_cast(self):
        # a cream mat on a white wall under neutral light: nothing to remove, and it is said
        _, gains, _, _, crep, said = self._decide(_cells(0.85, 0.98, self.CREAM, mat=True), _cells(1.1, 1.5, self.WALL))
        self.assertIsNone(gains)
        self.assertIn("tint", crep["why"])
        self.assertTrue(any("tinted" in w for w in said))
        # a white mat and a white wall under a warm lamp: the cast is removed as before
        _, lamp, _, _, _, _ = self._decide(_cells(0.85, 0.98, self.WHITE * self.LAMP, mat=True),
                                           _cells(1.1, 1.5, self.WALL * self.LAMP))
        self.assertGreater(lamp[2], 1.5)
        self.assertLess(lamp[0], 0.8)
        # the cream mat under that lamp: only the cast the wall shares goes
        _, both, _, _, _, said = self._decide(_cells(0.85, 0.98, self.CREAM * self.LAMP, mat=True),
                                              _cells(1.1, 1.5, self.WALL * self.LAMP))
        np.testing.assert_allclose(both, lamp, rtol=0.03)
        self.assertTrue(any("only the cast the two share" in w for w in said))
        # with no wall to ask, a mat alone is still used, and that is said; a sheet's own margin is white paper
        _, alone, _, _, _, said = self._decide(_cells(0.85, 0.98, self.WHITE * self.LAMP, mat=True))
        np.testing.assert_allclose(alone, lamp, rtol=0.03)
        self.assertTrue(any("mat alone" in w for w in said))
        _, paper, _, _, _, said = self._decide(_cells(0.85, 0.98, self.WHITE * self.LAMP))
        np.testing.assert_allclose(paper, lamp, rtol=0.03)
        self.assertEqual([w for w in said if "alone" in w], [])

    def test_no_paint_is_whiter_than_white(self):
        # a cream mat with no wall to ask: taking its tint out would push the pale blue passage past white
        blue = np.tile(photo._lin_f(np.array([[0.80, 0.88, 0.97]])), (50, 1))
        dark = np.tile([[0.10, 0.12, 0.08]], (950, 1))
        field, gains, expo, lrep, crep, said = self._decide(
            _cells(0.85, 0.98, self.CREAM, mat=True), paint=lambda field: np.r_[blue, dark])
        self.assertIsNone(gains)
        self.assertEqual(crep["gains"], [1.0, 1.0, 1.0])
        self.assertIn("past white", crep["why"])
        self.assertEqual(len(said), 1)                          # and nothing about a cast that was not removed
        _, gains, _, _, _, _ = self._decide(_cells(0.85, 0.98, self.CREAM, mat=True), paint=lambda field: dark)
        self.assertIsNotNone(gains)                             # no light colours to check it by

    def test_a_gradient_the_wall_does_not_share_is_the_works_own(self):
        fade = lambda uv: 1.0 - 0.15 * (uv[:, 1] + 1.0)          # 30% darker towards the bottom
        field, _, _, lrep, _, said = self._decide(_cells(0.85, 0.98, self.WHITE, fade), _cells(1.1, 1.5, self.WALL))
        self.assertIsNone(field)
        self.assertTrue(lrep.get("own_tones"))
        self.assertTrue(any("own tones" in w for w in said))
        field, _, _, lrep, _, _ = self._decide(_cells(0.85, 0.98, self.WHITE, fade), _cells(1.1, 1.5, self.WALL, fade))
        self.assertIsNotNone(field)                             # the wall fades with it: a lamp, evened out
        self.assertLess(lrep["variation_after"], 0.02)
        # planks are no witness: their tones differ from one to the next
        planks = lambda uv: np.where(np.floor(uv[:, 1] / 0.4) % 3 == 0, 1.2, 1.0) * (1.0 + 0.03 * np.sin(97 * uv[:, 1]))
        planks = _cells(1.1, 1.5, self.WALL, planks)
        field, _, _, lrep, _, said = self._decide(_cells(0.85, 0.98, self.WHITE, fade), planks)
        self.assertIsNotNone(field, lrep.get("why"))
        self.assertEqual(said, [])
        # a wall that shows on three sides only is not asked about the fourth, where its light is a guess
        lamp = lambda uv: 1.0 / (1.0 + 0.25 * (uv[:, 0] - 0.4) ** 2 + 0.6 * np.clip(uv[:, 1] - 0.3, 0, None) ** 2)
        wall = _cells(1.1, 1.5, self.WALL, lamp)
        k = wall["side"] != 2
        wall = dict(wall, uv=wall["uv"][k], rgb=wall["rgb"][k], side=wall["side"][k], clip=wall["clip"][k])
        field, _, _, lrep, _, _ = self._decide(_cells(0.85, 0.98, self.WHITE, lamp), wall)
        self.assertIsNotNone(field, lrep.get("why"))

    def test_a_mat_is_made_paper_white_only_if_something_says_it_is_white(self):
        grey = np.array([0.39, 0.39, 0.39])
        for wall in (_cells(1.1, 1.5, self.WALL), _cells(1.1, 1.5, [0.03, 0.04, 0.09]), None):
            _, _, expo, lrep, _, _ = self._decide(_cells(0.85, 0.98, grey, mat=True), wall)
            self.assertIsNone(expo)                             # a lighter wall, a darker wall, no wall
            self.assertIn("exposure_why", lrep)
        dim = 0.6                              # a white mat and a white or light grey wall in a dark photo
        for wall in (self.WALL, 0.7 * self.WALL):
            _, _, expo, _, _, said = self._decide(_cells(0.85, 0.98, self.WHITE * dim, mat=True),
                                                  _cells(1.1, 1.5, wall * dim))
            self.assertAlmostEqual(expo, photo.PAPER_WHITE / float(self.WHITE * dim @ photo.LUM), delta=0.02)
            self.assertEqual(said, [])
        # under a lamp the mat alone comes back to where its brightest channel stood, no further
        _, _, expo, _, _, _ = self._decide(_cells(0.85, 0.98, self.WHITE * self.LAMP * 0.68, mat=True))
        self.assertAlmostEqual(expo, 1.27 / float(self.LAMP @ photo.LUM), delta=0.03)
        # a sheet's own paper margin is taken as white paper, as before
        _, _, expo, _, _, _ = self._decide(_cells(0.85, 0.98, self.WHITE * dim))
        self.assertGreater(expo, 1.5)

    def test_a_hard_shadow_is_refused_not_half_corrected(self):
        band = lambda uv: np.where(np.abs(uv[:, 0] + 0.6 * uv[:, 1] - 0.3) < 0.25, 0.7, 1.0)     # crisp, diagonal
        field, _, _, lrep, _, said = self._decide(_cells(0.85, 0.98, self.WHITE, band))
        self.assertIsNone(field)
        self.assertIn("cannot follow", lrep["why"])
        self.assertTrue(any("hard edge" in w for w in said))

    def test_a_soft_shadow_over_part_of_the_sheet_is_followed(self):
        # the photographer's own shadow over the lower part, its edge soft: a robust cubic sets every shaded cell
        # aside, and the field it leaves is one the work never had
        shade = lambda uv: 1.0 - 0.28 / (1.0 + np.exp(-(uv[:, 1] - 0.25 + 0.2 * uv[:, 0]) / 0.07))
        field, _, _, lrep, _, said = self._decide(_cells(0.75, 0.98, self.WHITE, shade))
        self.assertIsNotNone(field, lrep.get("why"))
        self.assertEqual(said, [])
        left = np.log(shade(self.GRID)) - field[0](self.GRID)
        self.assertLess(np.ptp(np.percentile(left, [2, 98])), 0.16)      # of 0.33; 0.21 with the shaded cells set aside

    def test_what_lies_along_the_work_is_no_hard_shadow(self):
        # wall evidence with more than a tenth of it off the field, all of it beside the work: the sheet's own margin
        # outside a boundary drawn too tight (all round), or a white desk below it (one side). A lamp's fall-off is
        # still evened out from the rest.
        lamp = lambda uv: 1.0 - 0.15 * uv[:, 0]
        rim = lambda uv: lamp(uv) * np.where(np.abs(uv).max(1) < 1.14, 1.2, 1.0)
        desk = lambda uv: lamp(uv) * np.where(uv[:, 1] > 1.35, 1.25, 1.0)
        for light in (rim, desk):
            cells = _cells(1.05, 1.6, self.WALL, light)
            self.assertGreater((light(cells["uv"]) / lamp(cells["uv"]) > 1.1).mean(), 0.1)
            field, _, _, lrep, _, said = self._decide(cells, kind="surround")
            self.assertIsNotNone(field, lrep.get("why"))
            self.assertEqual(said, [])
            across = field[0](np.array([[-0.9, 0.0], [0.9, 0.0]]))
            self.assertAlmostEqual(float(across[0] - across[1]), np.log(1.135 / 0.865), delta=0.03)

    def test_light_wood_is_not_paper_and_a_black_frame_is_one_frame(self):
        wood, wall = photo._lin_f(np.array([0.80, 0.66, 0.48])), photo._lin_f(np.array([0.905, 0.902, 0.893]))
        lab = lambda c: io.rgb_to_lab(photo._srgb_f(c).reshape(1, 1, 3).astype(np.float32))[0, 0] * 100
        self.assertTrue(photo._papery(lab(wood), wood))                      # alone it could be paper under a lamp
        self.assertFalse(photo._papery(lab(wood), wood, wall))               # beside a white wall it is wood
        self.assertTrue(photo._papery(lab(wood), wood, wall * [0.03, 0.04, 0.1]))   # a navy wall says nothing
        cream = photo._lin_f(np.array([0.93, 0.89, 0.78]))
        self.assertTrue(photo._papery(lab(cream), cream, wall))
        # the sides of a thin black frame under a warm lamp, as an 8-bit photo holds them
        self.assertTrue(photo._same_material(np.array([0.0108, 0.0081, 0.0046]), np.array([0.0071, 0.0048, 0.0024])))
        self.assertFalse(photo._same_material(np.array([0.40, 0.25, 0.14]), np.array([0.40, 0.30, 0.20])))

    def test_a_light_wood_frame_is_removed_and_never_the_white_reference(self):
        code, rep = self._rectify((0.905, 0.902, 0.893), [((0.80, 0.66, 0.48), 18)], _painting(260, 360))
        self.assertEqual(code, 0)
        self.assertTrue(rep["frame"]["removed"])
        self.assertFalse(rep["color"]["applied"])

    def test_a_plain_border_in_a_whole_camera_frame_is_not_the_works_paper(self):
        # a painting whose edges fade into the wall, under a lamp: not found, so the photo is left alone and says why
        wall, fade = (0.905, 0.902, 0.893), np.zeros((400, 560))
        fade[70:-70, 70:-70] = 1
        fade = ndi.gaussian_filter(fade, 14)[..., None]
        code, rep = self._rectify(wall, [], _painting(400, 560) * fade + np.array(wall) * (1 - fade),
                                  light=lambda x, y: 0.95 - 0.35 * x, phone=True)
        self.assertEqual(code, 4)
        self.assertFalse(rep["color"]["applied"] or rep["light"]["applied"])
        self.assertTrue(any("plain border" in w for w in rep["warnings"]), rep["warnings"])


class Photo(unittest.TestCase):
    def test_spline_in_bands_equals_the_whole(self):
        plane = np.random.default_rng(5).random((130, 210)).astype(np.float32)
        want = ndi.spline_filter(plane, order=3, output=np.float32, mode="mirror")
        with ThreadPoolExecutor(3) as pool:
            np.testing.assert_array_equal(photo._spline(plane.copy(), pool, chunk=50), want)

    def test_reading_in_rows_equals_the_whole(self):
        for shape in ((600, 7, 3), (300, 5, 4), (1, 1, 3)):
            pic = np.random.default_rng(6).integers(0, 256, shape).astype(np.uint8)
            np.testing.assert_array_equal(io._pixels(Image.fromarray(pic)), pic)

    def test_a_sheet_is_found_whichever_way_it_leans(self):
        # upright sides on either side of plumb: their direction wraps from 180 degrees to 0
        for lean in (-9, -4, 0, 4, 9):
            quad = np.array([[160 + lean, 90], [640 + lean, 100], [640 - lean, 520], [160 - lean, 510]], float)
            pic = np.full((600, 800, 3), 0.35, np.float32)
            pic[io.poly_mask((600, 800), quad)] = 0.85
            pic = ndi.gaussian_filter(pic, (0.8, 0.8, 0))
            mag, ang, edges, t = photo._edge_maps(pic)
            found = photo._edge_quads(pic, mag, ang, edges, t)
            self.assertTrue(found, "nothing found at lean %d" % lean)
            self.assertLess(np.abs(found[0]["quad"] - quad).max(), 2.0)


class PhotoBoundary(unittest.TestCase):
    """The work's outline in small drawn scenes (flat colours, a little blur), on any system: Apple Vision's answer is
    self.vision, nothing unless a test sets it."""
    SHEET = [[150, 110], [650, 130], [640, 500], [140, 480]]
    PAINTED = [[190, 148], [612, 165], [604, 464], [181, 447]]       # the painted area on SHEET
    PAINT = (0.25, 0.45, 0.65)

    def setUp(self):
        self.vision = []
        patch = mock.patch.object(photo, "_vision_quads", lambda path, size: (self.vision, None))
        patch.start()
        self.addCleanup(patch.stop)

    def scene(self, back, *shapes, texture=0.0):
        """8-bit picture of (quad, colour) shapes, one over the other, on a plain or rough wall."""
        pic = np.full((600, 800, 3), back, np.float32)
        rough = np.random.default_rng(3).standard_normal((600, 800, 1))
        pic += texture * ndi.gaussian_filter(rough, (1, 1, 0)).astype(np.float32)
        for quad, colour in shapes:
            pic[io.poly_mask((600, 800), np.array(quad, float))] = colour
        return np.clip(ndi.gaussian_filter(pic, (0.8, 0.8, 0)) * 255 + 0.5, 0, 255).astype(np.uint8)

    def find(self, rgb):
        small, sc = photo._small(rgb)
        return photo._boundary(None, rgb, small, sc, photo._edge_maps(small), None)[0]

    def assertQuad(self, found, quad, tol=2.0):
        self.assertLess(np.abs(np.asarray(found) - np.array(quad, float)).max(), tol)

    def test_a_faint_sheet_on_rough_plaster(self):
        best = self.find(self.scene(0.62, (self.SHEET, 0.66), (self.PAINTED, self.PAINT), texture=0.1))[0]
        self.assertGreaterEqual(best["conf"], photo.MIN_CONF)
        self.assertQuad(best["quad"], self.SHEET)

    def test_a_steep_view(self):
        steep = [[300, 150], [540, 90], [520, 560], [305, 380]]     # top and bottom 45 degrees apart
        best = self.find(self.scene(0.75, (steep, (0.2, 0.25, 0.4))))[0]
        self.assertGreaterEqual(best["conf"], photo.MIN_CONF)
        self.assertQuad(best["quad"], steep)

    def test_sides_bowed_by_the_lens(self):
        k, c, R = -0.12, (400.0, 300.0), 500.0
        t = np.linspace(0, 1, 50)[:, None]
        q = np.array([[60, 40], [740, 50], [730, 560], [70, 550]], float)
        ring = np.concatenate([q[i] + t * (q[(i + 1) % 4] - q[i]) for i in range(4)])
        small = self.scene(0.35, (np.c_[photo._distort(ring[:, 0], ring[:, 1], k, c, R)], 0.6)) / np.float32(255)
        maps = photo._edge_maps(small)
        bowed = photo._edge_quads(small, *maps, k=k)
        self.assertQuad(bowed[0]["quad"], np.c_[photo._distort(q[:, 0], q[:, 1], k, c, R)])
        self.assertGreater(bowed[0]["support"], 0.95)

    def test_corners_drawn_from_two_things_are_not_real(self):
        rgb = self.scene(0.45, (self.SHEET, 0.9), (self.PAINTED, self.PAINT))
        self.assertEqual(photo._refine(rgb, self.SHEET, 5.0)["corners"], [True] * 4)
        self.assertEqual(photo._refine(rgb, self.PAINTED, 5.0)["corners"], [True] * 4)
        # the sheet's top and sides with the painted area's lower edge drawn out to them
        mixed = [self.SHEET[0], self.SHEET[1], [641, 465.5], [141, 445.5]]
        self.assertEqual(photo._refine(rgb, mixed, 5.0)["corners"], [True, True, False, False])

    def test_a_work_cut_off_by_the_photo(self):
        whole = [[150, 90], [660, 70], [690, 700], [140, 680]]              # the picture ends at 600
        inside = [[195, 130], [618, 113], [640, 547], [188, 562]]
        # on a sheet the painted area is not the work, and the sheet is not all there
        found = self.find(self.scene(0.6, (whole, 0.9), (inside, self.PAINT)))
        self.assertEqual(found[0]["cut_off"], ["bottom"])
        self.assertLess(found[0]["conf"], photo.MIN_CONF)
        self.assertQuad(found[1]["quad"], inside)
        # in a frame the picture is, whatever is missing of the frame
        best = self.find(self.scene(0.6, (whole, (0.25, 0.15, 0.08)), (inside, self.PAINT)))[0]
        self.assertEqual(best["frame_cut"], ["bottom"])
        self.assertGreaterEqual(best["conf"], photo.MIN_CONF)
        self.assertQuad(best["quad"], inside)

    def test_the_painted_area_of_a_sheet_is_not_the_work(self):
        lower = [self.SHEET[0], self.SHEET[1], [641, 465.5], [141, 445.5]]      # its lower side on the painted area
        for back, paper, texture in ((0.45, 0.9, 0.0), (0.62, 0.66, 0.1)):      # plain wall; faint on rough plaster
            rgb = self.scene(back, (self.SHEET, paper), (self.PAINTED, self.PAINT), texture=texture)
            small, sc = photo._small(rgb)
            self.assertIsNone(photo._sheet_round(small, np.array(self.SHEET) * sc))
            for quad, sides in ((self.PAINTED, [0, 1, 2, 3]), (lower, [2])):
                inner, sheet = photo._sheet_round(small, np.array(quad) * sc)[:2]
                self.assertEqual(inner, sides)
                self.assertQuad(sheet / sc, self.SHEET, 4.0)
            # found alone, the painted area gives way to the sheet round it
            with mock.patch.object(photo, "_edge_quads", lambda *a, **k: [{"quad": np.array(self.PAINTED) * sc}]):
                found = self.find(rgb)
            self.assertGreaterEqual(found[0]["conf"], photo.MIN_CONF)
            self.assertQuad(found[0]["quad"], self.SHEET)
            self.assertQuad(found[1]["quad"], self.PAINTED)

    def test_wall_round_a_work_is_no_margin(self):
        shadow = ([[x + 25, y + 25] for x, y in self.SHEET], 0.55)              # hard, down to the right
        beside = (([[20, 100], [110, 104], [104, 470], [14, 466]], (0.5, 0.2, 0.2)),
                  ([[690, 132], [790, 136], [780, 506], [680, 502]], (0.2, 0.5, 0.2)))
        canvas, sheet = ((self.SHEET, self.PAINT),), ((self.SHEET, 0.9), (self.PAINTED, self.PAINT))
        frame = ((self.SHEET, (0.25, 0.15, 0.08)), (self.PAINTED, self.PAINT))
        for shapes in ((shadow,) + canvas, (shadow,) + sheet, beside + canvas, beside + sheet, frame):
            small, sc = photo._small(self.scene(0.85, *shapes))
            self.assertIsNone(photo._sheet_round(small, np.array(self.SHEET) * sc))
        inner, outline = photo._sheet_round(small, np.array(self.PAINTED) * sc)[:2]     # the picture in the frame
        self.assertEqual(inner, [0, 1, 2, 3])
        self.assertQuad(outline / sc, self.SHEET, 4.0)

    def test_a_margin_whose_end_does_not_show(self):
        # smeared sideways, on a wall nearly of the paper's colour: the sheet's top and bottom show, its sides do not
        rgb = self.scene(0.80, (self.SHEET, 0.86), (self.PAINTED, self.PAINT))
        small, sc = photo._small(ndi.uniform_filter1d(rgb, 31, axis=1))
        sides = [[191.1, 111.6], [613, 128.5], [603.1, 498.5], [180, 481.6]]    # the sheet's lines, the painted area's
        inner, sheet = photo._sheet_round(small, np.array(sides) * sc)[:2]
        self.assertEqual(inner, [1, 3])
        self.assertQuad(sheet / sc, self.SHEET, 8.0)
        # with the margin inside one side only, the other three are doubted in a blurred photo and in no other
        sides[2:] = [[604.3, 464.0], [181.0, 447.0]]
        self.assertIsNone(photo._sheet_round(small, np.array(sides) * sc))
        inner, sheet = photo._sheet_round(small, np.array(sides) * sc, blurred=True)[:2]
        self.assertEqual(inner, [1, 2, 3])
        self.assertQuad(sheet / sc, self.SHEET, 8.0)

    def test_three_sides_on_the_painted_area_and_one_on_something_else(self):
        P, S = np.array(self.PAINTED, float), np.array(self.SHEET, float)
        line = lambda a, b: photo._fit_line(np.array([a, b]))

        def under(top):             # the painted area's right, bottom and left lines under another top line
            ls = [top, line(P[1], P[2]), line(P[2], P[3]), line(P[3], P[0])]
            return np.array([photo._meet(ls[i - 1], ls[i]) for i in range(4)])
        rail, edge = under(line(S[0] - [0, 60], S[1] - [0, 60])), under(line(S[0], S[1]))
        bar = [rail[0] - [0, 6], rail[1] - [0, 6], rail[1], rail[0]]            # a dark rail on the wall over the sheet
        rgb = self.scene(0.62, (self.SHEET, 0.66), (self.PAINTED, self.PAINT), (bar, 0.2), texture=0.1)
        small, sc = photo._small(rgb)
        inner, _, _, whole = photo._sheet_round(small, rail * sc)               # no margin at the rail, in or out
        self.assertEqual((inner, whole), ([1, 2, 3], False))
        inner, sheet, _, whole = photo._sheet_round(small, edge * sc)           # under the sheet's own top edge
        self.assertEqual((inner, whole), ([1, 2, 3], True))
        self.assertQuad(sheet / sc, self.SHEET, 4.0)
        with mock.patch.object(photo, "_edge_quads", lambda *a, **k: [{"quad": rail * sc}]):
            found = self.find(rgb)
        self.assertEqual(found[0]["margin"], ["right", "bottom", "left"])       # not taken, whatever its top is
        self.assertLess(found[0]["conf"], photo.MIN_CONF)

    def test_a_sheet_whose_edge_cannot_be_placed(self):
        # paper on a rough wall of its own colour: where the smooth margin ends shows, but no edge to hold on to
        rgb = self.scene(0.62, (self.SHEET, 0.62), (self.PAINTED, self.PAINT), texture=0.1)
        found = self.find(rgb)
        self.assertEqual(found[0]["margin"], ["top", "right", "bottom", "left"])
        self.assertLess(found[0]["conf"], photo.MIN_CONF)
        self.assertQuad(found[0]["quad"], self.SHEET, 4.0)
        self.assertQuad(found[1]["quad"], self.PAINTED)
        with tempfile.TemporaryDirectory() as tmp:          # the painted area is not cropped to, and it says why
            path = os.path.join(tmp, "sheet.png")
            Image.fromarray(rgb).save(path)
            code, rep = photo.rectify(path, os.path.join(tmp, "out.png"))
            self.assertEqual((code, rep["changed"], rep["quad"]["corners"]), (4, False, None))
            self.assertEqual(os.listdir(tmp), ["sheet.png"])
        self.assertIn("only a part of the work", " ".join(rep["warnings"]))
        self.assertQuad(rep["alternatives"][1]["corners"], self.PAINTED)

    LEFT = [[90, 180], [380, 170], [385, 420], [95, 430]]
    RIGHT = [[430, 168], [720, 158], [725, 408], [435, 418]]         # its top and bottom in line with LEFT's

    def test_two_works_side_by_side(self):
        rgb = self.scene(0.8, (self.LEFT, (0.5, 0.2, 0.2)), (self.RIGHT, (0.2, 0.3, 0.5)))
        both = [self.LEFT[0], self.RIGHT[1], self.RIGHT[2], self.LEFT[3]]
        found = self.find(rgb)
        self.assertEqual(found[0]["several"], 2)            # about equal: kept together, the single ones next
        self.assertQuad(found[0]["quad"], both)
        self.assertQuad(found[1]["quad"], self.LEFT)
        self.assertQuad(found[2]["quad"], self.RIGHT)
        with tempfile.TemporaryDirectory() as tmp:          # one picture of both, and it says so
            path = os.path.join(tmp, "two.png")
            Image.fromarray(rgb).save(path)
            code, rep = photo.rectify(path, os.path.join(tmp, "out.png"))
            self.assertEqual((code, rep["changed"]), (0, True))
            with mock.patch.object(photo, "_works", lambda *a, **k: []):        # as the outline gives by itself
                alone = photo.rectify(path, os.path.join(tmp, "alone.png"))[1]
            with open(os.path.join(tmp, "out.png"), "rb") as a, open(os.path.join(tmp, "alone.png"), "rb") as b:
                self.assertEqual(a.read(), b.read())
        self.assertQuad(rep["quad"]["corners"], both)
        for key in ("quad", "size_out", "frame", "lens", "perspective", "light", "color", "exposure"):
            self.assertEqual(rep[key], alone[key])
        said = [w for w in rep["warnings"] if w not in alone["warnings"]]
        self.assertEqual(len(said), 1)
        self.assertIn("2 works seem to hang side by side", said[0])
        self.assertIn("--corners", said[0])
        self.assertQuad(rep["alternatives"][0]["corners"], self.LEFT)
        self.assertQuad(rep["alternatives"][1]["corners"], self.RIGHT)

    def test_a_light_stripe_down_one_canvas_is_no_wall_between_two(self):
        # a band painted from top to bottom of one canvas leaves holes in its top and bottom edges and clean edges
        # between, as the wall between two works does; but past the canvas's edge the wall is another tone or hue
        canvas = [self.LEFT[0], self.RIGHT[1], self.RIGHT[2], self.LEFT[3]]
        band = [self.LEFT[1], self.RIGHT[0], self.RIGHT[3], self.LEFT[2]]
        for colour in (0.86, (0.84, 0.8, 0.7)):             # lighter than the wall; cream
            best = self.find(self.scene(0.8, (canvas, (0.5, 0.2, 0.2)), (band, colour)))[0]
            self.assertNotIn("several", best)
            self.assertNotIn("beside", best)
            self.assertQuad(best["quad"], canvas)
        # of exactly the wall's colour it cannot be told from two works: kept together all the same
        best = self.find(self.scene(0.8, (canvas, (0.5, 0.2, 0.2)), (band, 0.8)))[0]
        self.assertEqual(best["several"], 2)
        self.assertQuad(best["quad"], canvas)

    def test_where_a_cast_shadow_fades_out_is_not_the_sheets_edge(self):
        # below and beside a white sheet its shadow fades into the wall: no edge to the fine look, one to the coarse
        # look, and a find with it would be the outermost
        pic = np.full((600, 800, 3), 0.72, np.float32)
        cast = io.poly_mask((600, 800), np.array(self.SHEET, float) + [2, 4]).astype(np.float32)
        pic *= 1 - 0.15 * ndi.gaussian_filter(cast, 3)[..., None]
        pic[io.poly_mask((600, 800), np.array(self.SHEET, float))] = 0.96
        pic[io.poly_mask((600, 800), np.array(self.PAINTED, float))] = self.PAINT
        rgb = np.clip(ndi.gaussian_filter(pic, (0.8, 0.8, 0)) * 255 + 0.5, 0, 255).astype(np.uint8)
        best = self.find(rgb)[0]
        self.assertQuad(best["quad"], self.SHEET, 1.5)                # 4.5 px out on the shadow's sides otherwise
        self.assertFalse(best["coarse"])

    def test_the_clearly_larger_of_two_works(self):
        small = [[430, 168], [560, 163.5], [565, 413.5], [435, 418]]
        found = self.find(self.scene(0.8, (self.LEFT, (0.5, 0.2, 0.2)), (small, (0.2, 0.3, 0.5))))
        self.assertEqual(found[0]["beside"], 2)
        self.assertQuad(found[0]["quad"], self.LEFT)

    def test_thumbs_on_a_sheet_do_not_split_it(self):
        skin = (0.8, 0.6, 0.5)
        best = self.find(self.scene(0.35, (self.SHEET, 0.85), ([[100, 270], [190, 275], [188, 330], [98, 325]], skin),
                                    ([[610, 290], [700, 295], [698, 350], [608, 345]], skin)))[0]
        self.assertNotIn("several", best)
        self.assertNotIn("beside", best)
        self.assertQuad(best["quad"], self.SHEET)

    def test_a_vision_quad_near_the_truth_is_taken(self):
        rgb = self.scene(0.62, (self.SHEET, 0.66), (self.PAINTED, self.PAINT), texture=0.1)
        for off in (0.0, 4.0):
            quad = np.array(self.SHEET, float) + [[off, -off], [-off, off], [off, off], [-off, -off]]
            self.vision = [{"quad": quad, "confidence": 0.9, "kind": "document"}]
            best = self.find(rgb)[0]
            self.assertGreaterEqual(best["conf"], photo.MIN_CONF)
            self.assertQuad(best["quad"], self.SHEET)


class SceneCheck(unittest.TestCase):
    def _check(self, scene, hooks=""):
        return scenecheck.check(scene, bundle.runtime_js(), hooks)

    def test_the_example_is_clean(self):
        with open(os.path.join(bundle.SKILL, "examples", "night-house", "scene.json"), encoding="utf-8") as f:
            self.assertEqual(self._check(json.load(f)), [])

    def test_what_the_player_would_ignore_is_named(self):
        scene = {"channels": {"tilt": {"type": "wander"}, "x": {"type": "wonder"}},
                 "layers": [{"id": "a", "opacty": 1, "fade": "tlt", "rigid": {"type": "bobb"},
                             "motion": [{"type": "sway", "preset": "tre", "frequency": 1}]}]}
        said = "\n".join(self._check(scene))
        for word in ("wonder", "opacty", '"tlt"', "bobb", '"tre"', "frequency"):
            self.assertIn(word, said)
        self.assertEqual(len(self._check(scene)), 6)
        # a hook may define the channel and read the key itself
        self.assertEqual(len(self._check(scene, "world.ch.add('tlt', {}); layer.def.opacty")), 4)

    def test_a_value_of_another_kind_is_no_settings_and_a_failure_is_one_warning(self):
        for odd in (True, 1, "x", [1], [{}], [[1]]):
            for part in ("wind", "light", "channels", "camera"):
                self.assertEqual(self._check({part: odd, "layers": [{"id": "a"}]}), [], (part, odd))
        said = self._check({"layers": [{"id": "a", "motion": [{"preset": ["tree"]}]}]})
        self.assertEqual(["unknown preset" in w for w in said], [True])
        # whatever goes wrong in here, the bundle goes on
        said = scenecheck.check({"layers": []}, None)
        self.assertEqual(["could not be looked over" in w for w in said], [True])


ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
CLI = os.path.join(ROOT, "bin", "living-picture")
# A Python for the tools that stays at `rectify` for as long as the file HOLD is there, with a program of its own under it.
SLOW = """#!/bin/sh
if [ "$2" = rectify ] && [ -e "$HOLD" ]; then : > "$HOLD.busy"; while [ -e "$HOLD" ]; do sleep 0.05; done; fi
exec "$REAL_PYTHON" "$@"
"""
# The command as a machine with this hardware id and name runs it. The third word is "shares" when it only shares the folder
# with the machine that ran before: a lock is known only to the machine that took it.
MACHINE = """import fcntl, os, runpy, sys, types
uid, name, how, cli = sys.argv[1:5]
if how == "shares":
    fcntl.flock = lambda *a: None
os.uname = lambda: types.SimpleNamespace(nodename=name)
cmd = runpy.run_path(cli, run_name="cli")["run"].__globals__
cmd["hardware_id"] = lambda: uid
sys.exit(cmd["run"](sys.argv[5:]))
"""
OLD_CLAIM = """# 工作笔记：p

<!-- living-picture new 正在准备这个工作目录（2026-01-01 10:00）。如果它停在这里没有完成：确认没有别的运行在用这个目录，删掉本文件再运行一次。 -->

## 原图身份
- 原图：/tmp/p.png
- sha256：%s
""" % ("0" * 64)


class CommandLine(unittest.TestCase):
    """bin/living-picture and picture.py as a person meets them: odd names, bad files, a run that is stopped."""

    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="lp 测试 'q' [a] "))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.hold, slow = os.path.join(self.d, "hold"), os.path.join(self.d, "slow-python")
        with open(slow, "w") as f:
            f.write(SLOW)
        os.chmod(slow, 0o755)
        self.env = dict(os.environ, HOME=self.d, HOLD=self.hold, REAL_PYTHON=sys.executable, LIVING_PICTURE_PYTHON=slow,
                        OMP_NUM_THREADS="1")
        self.pic = os.path.join(self.d, "我的 画.png")
        Image.fromarray(np.random.default_rng(1).integers(0, 255, (24, 32, 3), np.uint8)).save(self.pic)
        self.job = os.path.join(self.d, "job")

    def new(self, *more):
        return [sys.executable, CLI, "new", self.pic, "--job", self.job, "--keep-watermark"] + list(more)

    def run_(self, cmd, **env):
        r = subprocess.run(cmd, capture_output=True, text=True, env=dict(self.env, **env), timeout=60)
        self.assertNotIn("Traceback", r.stderr + r.stdout)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {}, r.stderr

    def held_new(self, cmd=None):
        """A `new` that has reached rectify and waits there."""
        open(self.hold, "w").close()
        p = subprocess.Popen(cmd or self.new(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env,
                             preexec_fn=lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP)])
        self.addCleanup(lambda: [f.close() for f in (p.stdout, p.stderr)])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.addCleanup(lambda: os.path.exists(self.hold) and os.remove(self.hold))
        end = time.time() + 30
        while not os.path.exists(self.hold + ".busy") and time.time() < end:
            time.sleep(0.02)
        self.assertTrue(os.path.exists(self.hold + ".busy"))
        os.remove(self.hold + ".busy")
        return p

    def free(self):
        """Whether no process holds the job folder any more."""
        fd = os.open(self.job, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            os.close(fd)

    def test_a_stopped_new_takes_back_what_it_made(self):
        os.mkdir(self.job)
        with open(os.path.join(self.job, "mine.txt"), "w") as f:
            f.write("mine")
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            p = self.held_new()
            p.send_signal(sig)
            out, err = p.communicate(timeout=20)
            self.assertEqual(p.returncode, 128 + sig)
            self.assertIn("stopped", json.loads(out)["error"])
            self.assertNotIn("Traceback", err)
            self.assertEqual(os.listdir(self.job), ["mine.txt"])
            self.assertTrue(self.free())             # the tool and what it had started are gone too

    def test_a_killed_new_is_live_while_its_tool_runs_and_cleared_after(self):
        p = self.held_new()
        with open(os.path.join(self.job, "mine.txt"), "w") as f:
            f.write("mine")
        code, said, _ = self.run_(self.new("--as-is"))         # two at once: the second is refused
        self.assertEqual((code, "right now" in said["error"]), (2, True))
        p.kill()
        p.wait()
        code, said, _ = self.run_(self.new("--as-is"))         # its tool is still at work in there
        self.assertEqual((code, "right now" in said["error"]), (2, True))
        os.remove(self.hold)
        end = time.time() + 30
        while not self.free() and time.time() < end:
            time.sleep(0.05)
        code, said, _ = self.run_(self.new("--as-is"))
        self.assertEqual((code, "cut off" in said["warnings"][0]), (0, True))
        self.assertEqual(sorted(os.listdir(self.job)), ["look.jpg", "mine.txt", "notes.md", "work"])

    def test_a_run_on_another_machine_is_not_cleared_away(self):
        there = self.on("f00d", "other-mac.local", "--as-is", how="shares")
        p = self.held_new()
        before = self.everything()
        code, said, _ = self.run_(there)
        self.assertEqual((code, "another machine" in said["error"]), (2, True))
        self.assertEqual(self.everything(), before)
        os.remove(self.hold)
        out, _ = p.communicate(timeout=30)
        self.assertEqual((p.returncode, "error" in json.loads(out)), (0, False))
        with open(os.path.join(self.job, "notes.md"), encoding="utf-8") as f:
            self.assertNotIn("机器", f.read())                 # the machine's name went with the placeholder
        shutil.rmtree(self.job)
        self.killed_new()                                     # one that is over: cleared there after an hour, not before
        self.assertEqual(self.run_(there)[0], 2)
        for path in list(self.everything()) + [self.job]:
            os.utime(path, (time.time() - 7200,) * 2)
        self.assertEqual(self.run_(there)[0], 0)

    def on(self, uid, name, *more, how=""):
        return [sys.executable, "-c", MACHINE, uid, name, how] + self.new(*more)[1:]

    def test_a_machine_is_known_again_by_its_id_whatever_its_name(self):
        for uid, before, after in (("cafe", "MacBook-Pro.local", "dhcp-10-1-2-3.uni.edu"), ("", "localhost", "localhost")):
            self.killed_new(self.on(uid, before))
            with open(os.path.join(self.job, "notes.md"), encoding="utf-8") as f:
                text = f.read()
            self.assertEqual([w in text for w in ("机器 #", "没有可识别的编号", "cafe", "MacBook")], [bool(uid), not uid, False, False])
            code, said, _ = self.run_(self.on(uid, after, "--as-is"))
            self.assertEqual((code, "cut off" in said["warnings"][0]), (0, True))
            shutil.rmtree(self.job)

    def test_what_a_machine_says_of_a_claim_that_may_not_be_its_own(self):
        cmd = runpy.run_path(CLI, run_name="cli")["run"].__globals__
        a, b = ("cafe", "mac.local"), ("f00d", "mac.local")   # two machines of one name
        no_id, renamed, nothing = ("", "mac.local"), ("", "dhcp-7"), ("", "localhost")

        def on(machine):
            cmd["machines"].cache_clear()
            cmd["hardware_id"] = lambda: machine[0]
            return mock.patch.object(os, "uname", lambda: types.SimpleNamespace(nodename=machine[1]))
        for then, now, why in ((a, a, ""), (a, b, "on another machine"), (a, no_id, "whose machine id cannot be read now"),
                               (a, nothing, "whose machine id cannot be read now"), (no_id, a, ""), (no_id, no_id, ""),
                               (no_id, renamed, "before its name changed"), (no_id, ("f00d", "x"), "before its name changed"),
                               (no_id, nothing, "before its name changed"), (nothing, nothing, ""),
                               (nothing, a, "this one or another"), (nothing, no_id, "this one or another")):
            with on(then):
                claim = "# 工作笔记：p\n\n<!-- %s（2026-01-01 10:00%s）。如果它停在这里没有完成：%s。 -->\n" % (
                    cmd["PENDING"], cmd["machine_note"](), cmd["LOCKED_THEN"])
            with on(now):
                said = cmd["doubt"](claim, 9)
                self.assertEqual((bool(said), why in said), (bool(why), True), (then, now, said))
                self.assertIn("no file locks", cmd["doubt"](claim, None))
                self.assertIn("older version", cmd["doubt"](OLD_CLAIM, 9))

    def test_where_the_id_of_a_machine_is_read(self):
        cmd = runpy.run_path(CLI, run_name="cli")["run"].__globals__
        for platform, text, uid in (
                ("darwin", '  {\n    "IOPlatformSerialNumber" = "C02X"\n    "IOPlatformUUID" = "564D9A5F-0000-1111-2222-333344445555"\n  }',
                 "564D9A5F-0000-1111-2222-333344445555"), ("darwin", "", ""),        # none in time
                ("linux", "0123456789abcdef0123456789abcdef\n", "0123456789abcdef0123456789abcdef"),
                ("linux", "uninitialized\n", ""), ("linux", "", "")):
            cmd["probe"], cmd["read_text"] = lambda *a, **k: (0, text, ""), lambda path: text
            with mock.patch.object(sys, "platform", platform):
                self.assertEqual(cmd["hardware_id"](), uid)

    def test_an_old_claim_is_respected_until_it_is_idle(self):
        hidden = os.path.join(self.job, ".living-picture-new-abcd1234")
        os.makedirs(os.path.join(hidden, "work"))
        for p in ("notes.md", ".living-picture-new-abcd1234/work/picture.png"):
            with open(os.path.join(self.job, p), "w", encoding="utf-8") as f:
                f.write(OLD_CLAIM)
        self.assertEqual(self.run_(self.new("--as-is"))[0], 2)
        for base, dirs, files in os.walk(self.job):
            for n in dirs + files:
                os.utime(os.path.join(base, n), (time.time() - 7200,) * 2)
        with open(os.path.join(self.job, "notes.md"), "a", encoding="utf-8") as f:
            f.write("a line of my own\n")
        os.utime(os.path.join(self.job, "notes.md"), (time.time() - 7200,) * 2)
        self.assertEqual(self.run_(self.new("--as-is"))[0], 0)
        self.assertEqual(sorted(os.listdir(self.job)), ["look.jpg", "notes-unfinished.md", "notes.md", "work"])

    def killed_new(self, cmd=None):
        """The job as a `new` leaves it that is killed outright while rectify runs."""
        p = self.held_new(cmd)
        p.kill()
        p.wait()
        os.remove(self.hold)
        while not self.free():
            time.sleep(0.05)

    def everything(self):
        """{path: content} of the job folder; None for a folder."""
        out = {}
        for base, dirs, files in os.walk(self.job):
            out.update((os.path.join(base, n), None) for n in dirs)
            for n in files:
                with open(os.path.join(base, n), "rb") as f:
                    out[os.path.join(base, n)] = f.read()
        return out

    def test_files_half_moved_in_are_taken_back_but_not_changed_ones(self):
        self.killed_new()
        hidden = next(n for n in os.listdir(self.job) if n.startswith(".living-picture-new-"))
        sha = "c3ab8ff13720e8ad9047dd39466b3c8974e592c2fa383d4a3960714caef0c4f2"          # of b"foobar"
        with open(os.path.join(self.job, hidden, "moving.json"), "w") as f:
            json.dump({"files": {"look.jpg": sha, "clean.png": sha}, "made_work": True}, f)
        for n, text in (("look.jpg", "foobar"), ("clean.png", "changed since")):
            with open(os.path.join(self.job, n), "w") as f:
                f.write(text)
        before = self.everything()
        code, said, _ = self.run_(self.new("--as-is"))
        self.assertEqual((code, "no record of clean.png. Nothing was changed" in said["error"]), (2, True))
        self.assertEqual(self.everything(), before)
        os.rename(os.path.join(self.job, "clean.png"), os.path.join(self.d, "clean.png"))
        self.assertEqual(self.run_(self.new("--as-is"))[0], 0)
        self.assertEqual(sorted(os.listdir(self.job)), ["look.jpg", "notes.md", "work"])

    def test_a_job_gone_on_with_by_hand_is_left_alone(self):
        self.killed_new()
        notes, tool = os.path.join(self.job, "notes.md"), os.path.join(ROOT, "scripts", "picture.py")
        prepare = [sys.executable, tool, "prepare", self.pic, "--out", os.path.join(self.job, "work")]
        self.assertEqual(self.run_(prepare)[0], 0)
        with open(notes, "a", encoding="utf-8") as f:
            f.write("my reading of the picture\n")
        before = self.everything()
        for more in ([], ["--reprepare"]):
            code, said, _ = self.run_(self.new("--as-is", *more))
            self.assertEqual((code, "no record of work/picture.png. Nothing was changed" in said["error"]), (2, True))
            self.assertEqual(self.everything(), before)
        self.assertIn("without --reprepare", said["error"])
        # the way to a complete job that the message gives, to the letter
        os.rename(os.path.join(self.job, "work", "picture.png"), os.path.join(self.d, "mine.png"))
        again = [sys.executable, CLI, "new", self.pic, "--job", self.job]
        code, said, _ = self.run_(again)
        self.assertEqual((code, said["watermark"]["search"], said["rectify"]["run"]), (0, "none found", "nothing to correct"))
        with open(notes, encoding="utf-8") as f:
            text = f.read()
        for heading in ("画意", "资产处理", "工作尺寸", "交付说明"):
            self.assertRegex(text, r"(?m)^## .*%s" % heading)
        with open(os.path.join(self.job, "notes-unfinished.md"), encoding="utf-8") as f:
            self.assertIn("my reading of the picture\n", f.read())
        shutil.copyfile(self.pic, os.path.join(self.job, "clean.png"))
        code, said, _ = self.run_(again + ["--reprepare"])
        self.assertEqual((code, said["prepared_from"]), (0, os.path.join(self.job, "clean.png")))

    def test_files_from_before_a_killed_new_are_not_work_done_since(self):
        mine = {"package.json": "{}", "out/x/index.html": "x", "garden.json": "[]", "work/mine -->.txt": "m", "work/layers/a.png": "a"}
        for n, text in mine.items():
            os.makedirs(os.path.dirname(os.path.join(self.job, n)), exist_ok=True)
            with open(os.path.join(self.job, n), "w") as f:
                f.write(text)
        self.killed_new()
        open(os.path.join(self.job, "out", ".DS_Store"), "w").close()
        self.assertEqual(self.run_(self.new("--as-is"))[0], 0)
        for n, text in mine.items():
            with open(os.path.join(self.job, n)) as f:
                self.assertEqual(f.read(), text)
        self.assertEqual(sorted(n for n in os.listdir(self.job) if "notes" in n or n.startswith(".")), ["notes.md"])
        os.remove(os.path.join(self.job, "notes.md"))         # and once more, with changes after the kill
        for n in ("look.jpg", "work/picture.png"):
            os.remove(os.path.join(self.job, n))
        self.killed_new()
        for n in ("out/x/index.html", "plan.json"):
            with open(os.path.join(self.job, n), "a") as f:
                f.write("more")
        before = self.everything()
        code, said, _ = self.run_(self.new("--as-is"))
        self.assertEqual((code, "no record of plan.json, out (changed since). Nothing" in said["error"]), (2, True))
        self.assertEqual(self.everything(), before)

    def test_a_claim_cut_short_makes_every_file_count(self):
        os.mkdir(self.job)
        with open(os.path.join(self.job, "package.json"), "w") as f:
            f.write("{}")
        self.killed_new()
        with open(os.path.join(self.job, "notes.md"), encoding="utf-8") as f:
            text = f.read()
        for cut in (text[:text.index("{") + 5], text[:text.rindex("<!--")]):
            with open(os.path.join(self.job, "notes.md"), "w", encoding="utf-8") as f:
                f.write(cut)
            before = self.everything()
            code, said, _ = self.run_(self.new("--as-is"))
            self.assertEqual((code, "left no list" in said["error"], "no record of package.json. Nothing" in said["error"]),
                             (2, True, True))
            self.assertEqual(self.everything(), before)

    def test_a_refusal_leaves_the_leftovers_of_a_finished_job_too(self):
        self.assertEqual(self.run_(self.new("--as-is"))[0], 0)
        hidden = os.path.join(self.job, ".living-picture-new-abcd1234")
        os.mkdir(hidden)
        os.utime(hidden, (time.time() - 7200,) * 2)
        code, said, _ = self.run_(self.new("--as-is"))
        self.assertEqual((code, "Nothing was changed" in said["error"], os.path.isdir(hidden)), (2, True, True))
        self.assertEqual(self.run_(self.new("--reprepare"))[0], 0)
        self.assertFalse(os.path.isdir(hidden))

    def test_a_tool_that_hangs_is_ended_and_named(self):
        open(self.hold, "w").close()
        code, said, _ = self.run_(self.new(), LIVING_PICTURE_STEP_MINUTES="0.02")
        self.assertEqual((code, said["rectify"]["run"]), (0, "failed"))
        self.assertIn("LIVING_PICTURE_STEP_MINUTES", said["rectify"]["detail"])

    def test_new_does_not_write_over_files_that_are_there(self):
        os.mkdir(self.job)
        with open(os.path.join(self.job, "look.jpg"), "w") as f:
            f.write("mine")
        code, said, _ = self.run_(self.new("--as-is"))
        self.assertEqual((code, os.listdir(self.job)), (2, ["look.jpg"]))
        with open(os.path.join(self.job, "look.jpg")) as f:
            self.assertEqual(f.read(), "mine")

    def test_a_size_change_is_refused_in_a_folder_with_brackets_too(self):
        self.job = os.path.join(self.d, "job [1]")
        self.assertEqual(self.run_(self.new("--as-is"))[0], 0)
        with open(os.path.join(self.job, "plan.json"), "w") as f:
            f.write("{}")
        code, said, _ = self.run_(self.new("--reprepare", "--max", "16"))
        self.assertEqual((code, "plan.json" in said["error"]), (2, True))

    def test_bad_input_is_one_line_with_a_reason(self):
        with open(self.pic, "rb") as f:
            whole = f.read()
        for name, data in (("empty.jpg", b""), ("a.pdf", b"%PDF-1.4"), ("page.png", b"<!DOCTYPE html><p>"), ("folder.png", None),
                           ("cut.png", whole[:900])):
            path = os.path.join(self.d, name)
            if data is None:
                os.mkdir(path)
            else:
                with open(path, "wb") as f:
                    f.write(data)
        said = {}
        for name in ("empty.jpg", "a.pdf", "page.png", "folder.png", "cut.png", "我的 画.jpg"):
            path = os.path.join(self.d, name)
            code, o, err = self.run_([sys.executable, CLI, "new", path, "--job", self.job])
            self.assertEqual((code, len(err.strip().splitlines()), os.path.exists(self.job)), (2, 1, False), name)
            self.assertIn(path, o["error"])
            said[name] = o["error"]
        for name, word in (("empty.jpg", "0 bytes"), ("a.pdf", "PDF"), ("page.png", "web page"), ("folder.png", "folder"),
                           ("cut.png", "damaged"), ("我的 画.jpg", "there is 我的 画.png")):
            self.assertIn(word, said[name])

    def test_picture_tools_refuse_in_json(self):
        tool = [sys.executable, os.path.join(ROOT, "scripts", "picture.py")]
        out = os.path.join(self.d, "o.jpg")
        with open(os.path.join(self.d, "plan.json"), "w") as f:
            f.write("{}")
        for args, word in ((["look", self.pic, "--boxx", "1"], "--box"), (["look", self.pic, "--out", out, "--points", "1,2"], "--points"),
                           (["look", self.pic, "--out", out, "--box", "90", "90", "99", "99"], "32x24"),
                           (["prepare", self.pic, "--out", out, "--max", "-5"], "at least 0"),
                           (["measure", self.pic, "--near", "red"], "r,g,b"), (["palette", self.pic, "--points", "[[99,99]]"], "outside"),
                           (["cut", os.path.join(self.d, "plan.json")], '"image"'), (["prepare", self.pic, "--out", self.pic], "in the way")):
            code, o, _ = self.run_(tool + args)
            self.assertEqual(code, 2, args)
            self.assertIn(word, o["error"])
            self.assertFalse(os.path.exists(out))

    def test_look_takes_a_line_and_nothing_to_mark(self):
        tool, out = [sys.executable, os.path.join(ROOT, "scripts", "picture.py")], os.path.join(self.d, "o.png")

        def look(*args):
            code, said, _ = self.run_(tool + ["look", self.pic, "--out", out, *args])
            self.assertEqual((code, said.get("grid_every")), (0, 5), args)
            with Image.open(out) as im:
                return np.asarray(im).astype(int)
        plain = look()
        for args in (["--points", "[]"], ["--poly", "[]"], ["--grid", "0"], ["--scale", "0"]):
            self.assertTrue((look(*args) == plain).all(), args)
        self.assertEqual((look("--poly", "[[[4,4],[28,20]]]")[48, 64] - [255, 0, 255]).tolist(), [0, 0, 0])
        self.assertEqual(self.run_(tool + ["sheet", self.pic, "--out", out, "--zoom", "0"])[0], 0)
        self.assertEqual(self.run_(tool + ["palette", self.pic, "--poly", "[[4,4],[28,20]]"])[0], 2)

    def test_the_picture_that_is_read_is_never_written_over(self):
        tool = [sys.executable, os.path.join(ROOT, "scripts", "picture.py")]
        own, link = os.path.join(self.d, "picture.png"), os.path.join(self.d, "link.png")
        shutil.copyfile(self.pic, own)
        os.symlink(own, link)
        with open(own, "rb") as f:
            before = f.read()
        for args in (["prepare", own, "--out", self.d, "--max", "8"], ["prepare", link, "--out", self.d],
                     ["look", own, "--out", own], ["rectify", own, "--out", own], ["dewatermark", own, "--out", own],
                     ["sheet", self.pic, own, "--out", own], ["diff", self.pic, own, "--out", own], ["rectify", self.pic, "--out", link, "--review", own]):
            code, said, _ = self.run_(tool + args)
            self.assertEqual((code, "written over" in said["error"] or "of its own" in said["error"]), (2, True), args)
            with open(own, "rb") as f:
                self.assertEqual(f.read(), before)

    def test_a_redirected_error_is_still_seen_once(self):
        cmd = [sys.executable, os.path.join(ROOT, "scripts", "picture.py"), "look", self.pic, "--grod", "5"]
        code, said, err = self.run_(cmd)
        self.assertEqual((code, err), (2, said["error"] + "\n"))
        merged = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=self.env).stdout
        self.assertEqual(json.loads(merged), said)

    def test_only_a_picture_that_did_not_decode_is_called_damaged(self):
        import picture
        heic, cut = os.path.join(self.d, "photo.heic"), os.path.join(self.d, "cut.png")
        with open(heic, "wb") as f:
            f.write(b"\0\0\0\x18ftypheic" + bytes(100))
        with open(self.pic, "rb") as f, open(cut, "wb") as g:
            g.write(f.read()[:900])
        with open(os.path.join(self.d, "plan.json"), "w") as f:
            json.dump({"image": self.pic, "layers": [{"id": "a", "parts": [{"mode": "mask", "image": "cut.png"}]}]}, f)
        sound = Image.open(self.pic).convert("RGB")
        out = os.path.join(self.d, "o.png")

        def said(*args):
            o = StringIO()
            with mock.patch.object(sys, "argv", ["picture.py"] + list(args)), self.assertRaises(SystemExit) as end, \
                    mock.patch.object(io, "_via_imageio", lambda path, why: sound), redirect_stdout(o), \
                    redirect_stderr(StringIO()):
                picture.main()
            self.assertEqual(end.exception.code, 2)
            return json.loads(o.getvalue())["error"]
        # a photo that only ImageIO reads (a Mac's), and an option that is wrong
        self.assertTrue(said("rectify", heic, "--corners", "1,2;3,4", "--out", out).startswith("--corners"))
        self.assertTrue(said("look", heic, "--box", "90", "90", "99", "99", "--out", out).startswith("--box"))
        self.assertIn("not in a format", said("sheet", self.pic, heic, "--out", out))
        for args in (["look", cut], ["sheet", self.pic, cut], ["diff", self.pic, cut],
                     ["cut", os.path.join(self.d, "plan.json")]):
            what = said(*args, "--out", out)
            self.assertIn("cannot read %s (" % cut, what)
            self.assertIn("damaged", what)

    def test_a_write_that_fails_leaves_the_old_file(self):
        import picture
        path = os.path.join(self.d, "keep.png")
        with open(path, "w") as f:
            f.write("old")
        with self.assertRaises(OSError):
            with picture._whole(path) as (tmp,):
                with open(tmp, "w") as f:
                    f.write("half")
                raise OSError(28, "No space left on device")
        with open(path) as f:
            self.assertEqual(f.read(), "old")
        self.assertFalse([n for n in os.listdir(self.d) if n.endswith("-keep.png")])

    @unittest.skipUnless(shutil.which("node"), "needs Node")
    def test_capture_refuses_what_it_would_have_ignored(self):
        page = os.path.join(self.d, "index.html")
        open(page, "w").close()
        out = os.path.join(self.d, "frames")
        for args, word in ((["--tmies", "0"], "--times"), (["--width", "abc"], "--width"), (["--times"], "needs a value"),
                           (["--pointer", "orbti:1-3"], "--pointer"), (["--fps", "29.97"], "use 30"), (["--video", "-1"], "--video"), (["--chrome", "/nope"], "/nope")):
            code, o, err = self.run_(["node", os.path.join(ROOT, "scripts", "capture.mjs"), page, "--out", out] + args)
            self.assertEqual((code, len(err.strip().splitlines()), os.path.exists(out)), (2, 1, False), args)
            self.assertIn(word, o["error"])

    def test_capture_says_why_the_browser_ended(self):
        page, browser = os.path.join(self.d, "p.html"), os.path.join(self.d, "browser")
        open(page, "w").close()
        noise = "[1:2:0101/1.2:ERROR:dbus/bus.cc:405] Failed to connect to the bus\n"
        for said, want, no in (
                ("[7:7:0101/1.2:ERROR:zygote_host_impl_linux.cc:117] Running as root without --no-sandbox is not supported.\n" + noise,
                 ("Running as root", "ordinary user", '--no-sandbox "$@"'), "zygote"),
                (noise + "[7:7:0101/1.2:FATAL:x.cc:1] The disk said no.\n#0 0x55 base::Trace()\n", ("The disk said no",), "Trace"),
                ("chrome: error while loading shared libraries: libnss3.so\n" + noise, ("libnss3.so",), "dbus"),
                ("", ("code 1",), "undefined")):
            with open(browser, "w") as f:
                f.write("#!/bin/sh\ncat >&2 <<'END'\n%sEND\nexit 1\n" % said)
            os.chmod(browser, 0o755)
            code, o, err = self.run_(["node", os.path.join(ROOT, "scripts", "capture.mjs"), page, "--out", self.d,
                                      "--chrome", browser])
            self.assertEqual((code, len(err.strip().splitlines())), (1, 1))
            for word in want:
                self.assertIn(word, o["error"])
            self.assertNotIn(no, o["error"])

    def test_the_installer_says_what_it_did_not_do(self):
        sh = ["bash", os.path.join(ROOT, "scripts", "install.sh")]
        env = dict(self.env, CDPATH=".:/tmp", CLAUDE_CONFIG_DIR=os.path.join(self.d, ".claude"), CODEX_HOME=os.path.join(self.d, ".codex"))

        def install(*args):
            r = subprocess.run(sh + list(args), capture_output=True, text=True, env=env, cwd=ROOT)
            return r.returncode, r.stdout, r.stderr
        os.makedirs(os.path.join(self.d, ".claude", "skills"))
        link = os.path.join(self.d, ".claude", "skills", "living-picture")
        for _ in range(2):
            self.assertEqual(install("--apply", "--with-cli")[0], 0)
            self.assertEqual(os.path.realpath(link), os.path.realpath(ROOT))
        os.remove(link)
        os.symlink("/gone/living-picture", link)
        code, out, err = install("--apply")
        self.assertEqual((code, os.readlink(link)), (1, "/gone/living-picture"))
        self.assertIn("rm '", out)
        self.assertNotIn("In Claude Code", out)
        self.assertEqual(install("--aply")[0], 2)


if __name__ == "__main__":
    unittest.main()
