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
