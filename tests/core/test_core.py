"""Fast checks for the core picture tools. Run: python3 -m unittest discover -s tests/core

They pin the promises the speed work relies on: the cropped morphology equals the full-frame
transform, and the patch fill is deterministic and matches a plain reference of its distance.
"""
import json
import os
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import numpy as np
from PIL import Image
from scipy import ndimage as ndi

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "scripts"))
from lp import imgops as io  # noqa: E402
from lp import bundle, inpaint, layers, photo, scenecheck, watermark  # noqa: E402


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

    LEFT = [[90, 180], [380, 170], [385, 420], [95, 430]]
    RIGHT = [[430, 168], [720, 158], [725, 408], [435, 418]]         # its top and bottom in line with LEFT's

    def test_two_works_side_by_side(self):
        rgb = self.scene(0.8, (self.LEFT, (0.5, 0.2, 0.2)), (self.RIGHT, (0.2, 0.3, 0.5)))
        found = self.find(rgb)
        self.assertEqual(found[0]["several"], 2)
        left, right = sorted((c["quad"] for c in found[:2]), key=lambda q: q[0, 0])
        self.assertQuad(left, self.LEFT)
        self.assertQuad(right, self.RIGHT)
        with tempfile.TemporaryDirectory() as tmp:          # nothing is cropped or recoloured, and it says why
            path = os.path.join(tmp, "two.png")
            Image.fromarray(rgb).save(path)
            code, rep = photo.rectify(path, os.path.join(tmp, "out.png"))
            self.assertEqual((code, rep["changed"], rep["quad"]["corners"]), (4, False, None))
            self.assertEqual(os.listdir(tmp), ["two.png"])
        self.assertIn("side by side", " ".join(rep["warnings"]))
        self.assertGreaterEqual(len(rep["alternatives"]), 3)        # the two, then both as one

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


if __name__ == "__main__":
    unittest.main()
