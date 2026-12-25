"""Turn a casual phone photo of a painting into the flat, evenly lit picture it shows: `picture.py rectify`.

People photograph a painting on the wall, on a table, in their hands, in its frame or mat, at an angle, under a warm
lamp. The working picture should instead be the painting as a flat scan under neutral light would show it. This module
finds the painting in the photo and undoes only what the photo did to it:

  boundary     Apple Vision rectangles (macOS) and an edge finder of its own (Hough lines on colour edges at two scales,
               convex quadrilaterals supported on all four sides, one corner may lie outside the photo), refined to
               sub-pixel edge points along each side, following a gentle lens bow. Of the credible ones the outermost
               whose edges end at its corners is the object; of works hung in line the clearly largest is taken (about
               equal ones stay together, with a warning), and a sheet that runs out of the photo is reported, not
               cropped to its painted area. A find with a sheet's plain margin still outside some of its sides
               gives way to the sheet, or to nothing when the sheet's edge does not hold. A frame, and a mat inside
               it, is a band of material that goes all round and ends at a straight edge; with --frame auto the
               painted surface inside is kept. A light, near-neutral band at the outer edge is the sheet's own
               paper margin and stays, as part of the work.
  lens         one radial coefficient, kept only when it clearly straightens the sides.
  perspective  the rectangle's real proportions from the camera's 35 mm-equivalent focal length (EXIF), else the
               focal length its two vanishing points give, else a phone's 26 mm (Zhang & He's whiteboard method);
               resampled once, bicubic with an anti-ringing clamp, at the detail of the nearest part, in linear light.
  light        a smooth illumination field fitted, in the work's own plane, only to neutral, uniform evidence (paper
               margin or mat, else plain wall or table round the work): a robust cubic where the evidence surrounds
               the work, a smoothing spline on what it leaves when that is clearly more than noise; divided out when
               it clearly exceeds the noise, and never when a hard shadow leaves part of the evidence off it.
  colour       von Kries gains in linear light from the same evidence, only along the warm-cool (Planckian) axis and
               only when the evidence is near-neutral; capped. Never grey-world on the painting itself.
  witnesses    a margin or mat is believed only as far as plain wall round the work agrees: a gradient the wall does
               not share is the work's own tones, a cast it does not share the mat's own tint, and a mat is made
               paper white only beside a light wall. A cast whose removal would push the painting past white
               is refused: no paint reflects more than all the light.

It never sharpens, never boosts saturation or contrast, never guesses a light or colour without neutral evidence and
never paints over glare. A flat scan or screenshot of the artwork alone passes through untouched (exit 4). Every
result is a starting point: look at the review sheet. Nothing leaves the machine.

Coordinates are input pixels after EXIF orientation, continuous: pixel (i, j) covers [i, i+1] x [j, j+1].
Lens model: p_distorted = c + (p - c)(1 + k1 r^2), r = |p - c| / half-diagonal, c the image centre; k1 < 0 is barrel.
"""
import json
import math
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi

from . import imgops as io

DETECT = 1000          # longer side (px) of the copy the boundary is searched on
RUNS_ON = 0.7          # share of the places just past a corner where a side's edge is still found: it runs on
COARSE = 3.0           # scale (px there) of the second, coarser look for edges that fine texture or a smear hides
EDGE_MIN = 0.012       # a step in colour (sRGB, 0..1) across a side below this is no edge: nothing to hold on to
WORK = 1600            # prepare's default cap: blur and size warnings are judged at this working size
FILM_DIAG = 43.2666    # mm: the 36 x 24 mm frame that 35 mm-equivalent focal lengths refer to (by its diagonal)
PHONE_F35 = 26.0       # typical main phone camera, used only to estimate the tilt when the file has no focal length
MIN_CONF = 0.5         # below this the boundary is not trusted: exit 4, the picture stays as it is
PAPER_WHITE = 0.80     # linear level a white paper or mat reference is mapped to (sRGB 231), never clipped
PAPER_TINT = 0.5       # paper and mats are white to cream or beige: at most this far (in ln R/G, ln B/G) from the light
LIGHT_WALL = 0.5       # a wall at least this light (times the mat or margin beside it) may be white itself
FIELD_MIN = 0.06       # light variation below this (relative range over the work) is left alone
LUM = np.array([0.2126, 0.7152, 0.0722], np.float32)


# ---------------------------------------------------------------- camera

def _exif_tags(path):
    """(IFD0, Exif IFD) of the file's EXIF as dicts. Pillow reads JPEG, PNG, TIFF and WebP; for HEIC/AVIF (which
    Pillow cannot open) the Exif block is found inside the file by its TIFF header."""
    ex = None
    try:
        with Image.open(path) as im:
            ex = im.getexif()
    except Exception:
        ex = None
    if not ex:
        try:
            with open(path, "rb") as f:
                data = f.read(64 << 20)
            for mark in (b"Exif\x00\x00MM\x00\x2a", b"Exif\x00\x00II\x2a\x00"):
                i = data.find(mark)
                if i >= 0:
                    ex = Image.Exif()
                    ex.load(data[i:i + (1 << 20)])
                    break
        except Exception:
            ex = None
    if not ex:
        return {}, {}
    try:
        sub = dict(ex.get_ifd(0x8769))
    except Exception:
        sub = {}
    return dict(ex), sub


def _num(v):
    try:
        v = float(v)
        return v if math.isfinite(v) and v > 0 else None
    except Exception:
        return None


def camera(path, size):
    """What the file says about the camera: make, model, 35 mm-equivalent focal length, and the focal length in
    pixels of this picture when it applies (the picture has the shape of the frame the camera recorded)."""
    ifd0, sub = _exif_tags(path)
    f35 = _num(sub.get(0xA405))
    if not f35 and sys.platform == "darwin" and not sub:
        try:      # Spotlight knows it for files it indexed (HEIC from Photos exports, AirDrop)
            p = subprocess.run(["mdls", "-raw", "-name", "kMDItemFocalLength35mm", path],
                               capture_output=True, text=True, timeout=5)
            f35 = _num(p.stdout.strip())
        except Exception:
            f35 = None
    W, H = size
    text = lambda v: (str(v).strip("\x00 ") or None) if v is not None else None
    info = {"make": text(ifd0.get(0x010F)), "model": text(ifd0.get(0x0110)), "focal_35mm": f35,
            "focal_px": None, "focal_note": None,
            "camera_photo": bool(f35 or _num(sub.get(0x920A)))}
    if f35 and 8 <= f35 <= 800:
        ew, eh = _num(sub.get(0xA002)), _num(sub.get(0xA003))
        shape = max(W, H) / float(min(W, H))
        if ew and eh and abs(max(ew, eh) / min(ew, eh) - shape) > 0.015 * shape:
            info["focal_note"] = ("the picture is a crop of the camera frame (EXIF size %dx%d has another shape), "
                                  "so its focal length does not apply" % (ew, eh))
        else:
            info["focal_px"] = f35 / FILM_DIAG * math.hypot(W, H)
    return info


# ---------------------------------------------------------------- colour

_LIN8 = np.arange(256) / 255.0
_LIN8 = np.where(_LIN8 <= 0.04045, _LIN8 / 12.92, ((_LIN8 + 0.055) / 1.055) ** 2.4).astype(np.float32)
_ENC = None


def _to_lin(rgb, rows=256):
    """sRGB as decoded (8-bit levels, or floats 0..1) to linear light, by table, a block of rows at a time (a 48 MP
    photo would otherwise need several full-size temporaries)."""
    if rgb.dtype == np.uint8:
        return _LIN8[rgb]
    out = np.empty(rgb.shape, np.float32)
    for y in range(0, rgb.shape[0], rows):
        out[y:y + rows] = _LIN8[np.clip(np.rint(rgb[y:y + rows] * 255.0), 0, 255).astype(np.uint8)]
    return out


def _to_srgb8(lin, rows=256):
    """Linear light to 8-bit sRGB, by a 16-bit table, a block of rows at a time."""
    global _ENC
    if _ENC is None:
        v = np.linspace(0, 1, 65536)
        _ENC = np.clip(np.rint(255.0 * np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)),
                       0, 255).astype(np.uint8)
    out = np.empty(lin.shape, np.uint8)
    for y in range(0, lin.shape[0], rows):
        out[y:y + rows] = _ENC[np.clip(np.rint(lin[y:y + rows] * 65535.0), 0, 65535).astype(np.int32)]
    return out


def _lin_f(a):
    a = np.clip(np.asarray(a, np.float64), 0, 1)
    return np.where(a <= 0.04045, a / 12.92, ((a + 0.055) / 1.055) ** 2.4)


def _srgb_f(v):
    v = np.clip(np.asarray(v, np.float64), 0, 1)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)


def _chroma(lin_rgb):
    """CIELAB C*ab (standard units) of a linear RGB colour: how far from neutral it looks."""
    lab = io.rgb_to_lab(_srgb_f(np.asarray(lin_rgb, np.float64)).reshape(1, 1, 3).astype(np.float32))[0, 0] * 100
    return float(math.hypot(lab[1], lab[2]))


def _planck(T):
    """Linear sRGB of a black body at T kelvin (Kim et al. 2002 locus), G = 1."""
    if T <= 4000:
        x = -0.2661239e9 / T ** 3 - 0.2343589e6 / T ** 2 + 0.8776956e3 / T + 0.179910
    else:
        x = -3.0258469e9 / T ** 3 + 2.1070379e6 / T ** 2 + 0.2226347e3 / T + 0.240390
    if T <= 2222:
        y = -1.1063814 * x ** 3 - 1.34811020 * x ** 2 + 2.18555832 * x - 0.20219683
    elif T <= 4000:
        y = -0.9549476 * x ** 3 - 1.37418593 * x ** 2 + 2.09137015 * x - 0.16748867
    else:
        y = 3.0817580 * x ** 3 - 5.87338670 * x ** 2 + 3.75112997 * x - 0.37001483
    M = np.array([[3.2406, -1.5372, -0.4986], [-0.9689, 1.8758, 0.0415], [0.0557, -0.2040, 1.0570]])
    rgb = M @ np.array([x / y, 1.0, (1 - x - y) / y])
    return rgb / rgb[1]


def _warm_axis():
    """Unit direction, in (ln R/G, ln B/G) of linear sRGB, along which a lamp (warm) or shade (cool) moves a neutral
    surface: the Planckian locus through 6500 K, nearly straight in this space."""
    ref = np.log(_planck(6500.0))
    temps = (2500, 3000, 3500, 4500, 5500, 7500, 9500, 12000)
    pts = np.array([np.log(_planck(T))[[0, 2]] - ref[[0, 2]] for T in temps])
    u = np.linalg.svd(pts, full_matrices=False)[2][0]
    return u if u[0] > 0 else -u


WARM = _warm_axis()


# ---------------------------------------------------------------- geometry

def _hom(src, dst):
    """3x3 homography taking src points to dst points (4 or more), normalised DLT."""
    src, dst = np.asarray(src, float), np.asarray(dst, float)

    def norm(p):
        m = p.mean(0)
        s = math.sqrt(2) / max(1e-9, np.sqrt(((p - m) ** 2).sum(1)).mean())
        return np.array([[s, 0, -s * m[0]], [0, s, -s * m[1]], [0, 0, 1.0]])
    Ts, Td = norm(src), norm(dst)
    ps = np.c_[src, np.ones(len(src))] @ Ts.T
    pd = np.c_[dst, np.ones(len(dst))] @ Td.T
    A = []
    for (x, y, _), (u, v, _) in zip(ps, pd):
        A.append([-x, -y, -1, 0, 0, 0, u * x, u * y, u])
        A.append([0, 0, 0, -x, -y, -1, v * x, v * y, v])
    h = np.linalg.svd(np.array(A))[2][-1].reshape(3, 3)
    Hm = np.linalg.inv(Td) @ h @ Ts
    return Hm / Hm[2, 2]


def _apply(Hm, p):
    p = np.asarray(p, float).reshape(-1, 2)
    q = np.c_[p, np.ones(len(p))] @ Hm.T
    return q[:, :2] / q[:, 2:3]


def _fit_line(p, w=None):
    """Total least squares line through points: unit normal n and offset c with n.p + c = 0."""
    w = np.ones(len(p)) if w is None else w
    m = (p * w[:, None]).sum(0) / max(1e-12, w.sum())
    n = np.linalg.svd((p - m) * np.sqrt(w)[:, None], full_matrices=False)[2][-1]
    return n, -float(n @ m)


def _robust_line(p, iters=8, floor=0.15):
    """Line through points with Tukey weights; returns (n, c), residuals and their robust scale."""
    w = np.ones(len(p))
    n, c = _fit_line(p, w)
    s = floor
    for _ in range(iters):
        r = p @ n + c
        s = max(floor, 1.4826 * float(np.median(np.abs(r))))
        u = r / (4.685 * s)
        w = np.where(np.abs(u) < 1, (1 - u * u) ** 2, 0.0)
        if w.sum() < 3:
            break
        n, c = _fit_line(p, w)
    return (n, c), p @ n + c, s


def _meet(l1, l2):
    (n1, c1), (n2, c2) = l1, l2
    return np.linalg.solve(np.array([n1, n2]), np.array([-c1, -c2]))


def _order(q):
    """TL, TR, BR, BL order for the corners of a convex quadrilateral (image y down)."""
    q = np.asarray(q, float)
    c = q.mean(0)
    q = q[np.argsort(np.arctan2(q[:, 1] - c[1], q[:, 0] - c[0]))]
    return np.roll(q, -int(np.argmin(q.sum(1))), axis=0)


def _area(q):
    x, y = q[:, 0], q[:, 1]
    return 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))


def _convex(q):
    e = np.roll(q, -1, 0) - q
    z = e[:, 0] * np.roll(e, -1, 0)[:, 1] - e[:, 1] * np.roll(e, -1, 0)[:, 0]
    return bool((z > 0).all() or (z < 0).all())


def _inside(q, outer, margin=0.0):
    """Whether every corner of q lies inside the convex quad outer, at least margin px from its sides."""
    o = _order(outer)
    e0, e1 = o[1] - o[0], o[2] - o[1]
    sign = 1.0 if e0[0] * e1[1] - e0[1] * e1[0] > 0 else -1.0
    for i in range(4):
        a, b = o[i], o[(i + 1) % 4]
        e = b - a
        d = sign * (e[0] * (q[:, 1] - a[1]) - e[1] * (q[:, 0] - a[0])) / max(1e-9, float(np.linalg.norm(e)))
        if (d < margin).any():
            return False
    return True


def _rim(w, h):
    """Width (px) of the strip along the photo's border in which a corner does not count as seen."""
    return max(4.0, 0.003 * min(w, h))


def _off(a, b, p):
    """Signed distances of the points p from the line through a and b."""
    e = (b - a) / max(1e-9, float(np.linalg.norm(b - a)))
    return (np.asarray(p, float) - a) @ np.array([e[1], -e[0]])


def _sides(q):
    return [float(np.linalg.norm(q[(i + 1) % 4] - q[i])) for i in range(4)]     # top, right, bottom, left


def _zhang_he(q, f, c):
    """Width/height of the rectangle seen as quad q (TL, TR, BR, BL) by a camera of focal length f px with principal
    point c (Zhang & He, whiteboard scanning, 2007); also the plane's unit normal, and the focal length the quad
    itself implies (None when its sides are too close to parallel to say)."""
    m1, m2, m4, m3 = [np.array([x, y, 1.0]) for x, y in q]          # TL (0,0), TR (w,0), BR (w,h), BL (0,h)
    k2 = np.dot(np.cross(m1, m4), m3) / np.dot(np.cross(m2, m4), m3)
    k3 = np.dot(np.cross(m1, m4), m2) / np.dot(np.cross(m3, m4), m2)
    n2, n3 = k2 * m2 - m1, k3 * m3 - m1
    u0, v0 = c
    f_self = None
    den = n2[2] * n3[2]
    if abs(den) > 1e-12:
        f2 = -((n2[0] * n3[0] - (n2[0] * n3[2] + n2[2] * n3[0]) * u0 + den * u0 * u0) +
               (n2[1] * n3[1] - (n2[1] * n3[2] + n2[2] * n3[1]) * v0 + den * v0 * v0)) / den
        f_self = math.sqrt(f2) if f2 > 0 else None
    if not f:
        return None, None, f_self
    Ai = np.linalg.inv(np.array([[f, 0, u0], [0, f, v0], [0, 0, 1.0]]))
    r1, r2 = Ai @ n2, Ai @ n3
    nrm = np.cross(r1 / np.linalg.norm(r1), r2 / np.linalg.norm(r2))
    return math.sqrt((r1 @ r1) / (r2 @ r2)), nrm / np.linalg.norm(nrm), f_self


# ---------------------------------------------------------------- lens

def _distort(x, y, k, c, R):
    vx, vy = x - c[0], y - c[1]
    g = 1 + k * (vx * vx + vy * vy) / (R * R)
    return c[0] + vx * g, c[1] + vy * g


def _undistort(x, y, k, c, R):
    if not k:
        return x, y
    vx, vy = x - c[0], y - c[1]
    rd = np.sqrt(vx * vx + vy * vy) / R
    ru = rd.copy()
    for _ in range(6):
        ru = ru - (ru * (1 + k * ru * ru) - rd) / (1 + 3 * k * ru * ru)
    g = np.where(rd > 1e-12, ru / np.maximum(rd, 1e-12), 1.0)
    return c[0] + vx * g, c[1] + vy * g


def _straightness(sides, k, c, R):
    """RMS distance (px) of the edge points of every side from the straight line through them, after undistorting."""
    tot, n = 0.0, 0
    for p in sides:
        x, y = _undistort(p[:, 0], p[:, 1], k, c, R)
        q = np.c_[x, y]
        nrm, cc = _fit_line(q)
        r = q @ nrm + cc
        tot += float((r * r).sum())
        n += len(r)
    return math.sqrt(tot / max(1, n))


def _lens_fit(sides, c, R):
    """The k1 that makes the sides straightest, by a coarse scan and a golden-section search."""
    sides = [p for p in sides if len(p) >= 12]
    if len(sides) < 3:
        return 0.0, None, None
    ks = np.linspace(-0.3, 0.3, 61)
    cs = [_straightness(sides, k, c, R) for k in ks]
    i = int(np.argmin(cs))
    a, b = ks[max(0, i - 1)], ks[min(len(ks) - 1, i + 1)]
    g = (math.sqrt(5) - 1) / 2
    x1, x2 = b - g * (b - a), a + g * (b - a)
    f1, f2 = _straightness(sides, x1, c, R), _straightness(sides, x2, c, R)
    for _ in range(24):
        if f1 < f2:
            b, x2, f2 = x2, x1, f1
            x1 = b - g * (b - a)
            f1 = _straightness(sides, x1, c, R)
        else:
            a, x1, f1 = x1, x2, f2
            x2 = a + g * (b - a)
            f2 = _straightness(sides, x2, c, R)
    k = (a + b) / 2
    return float(k), _straightness(sides, 0.0, c, R), _straightness(sides, k, c, R)


def _bent(k, before, after, size):
    """Whether the lens bend k that _lens_fit found is real: it straightens the sides clearly (px at working size)."""
    return before is not None and abs(k) < 0.29 and after < 0.75 * before and \
        before - after > 0.1 * max(size) / float(WORK)


# ---------------------------------------------------------------- edges on the detection copy

def _shrunk(rgb8, size):
    """The 8-bit RGB picture at another size, Lanczos: a band at a time, since Pillow holds a whole one at 4 bytes a px."""
    return Image.merge("RGB", [Image.fromarray(np.ascontiguousarray(rgb8[..., ch])).resize(size, Image.LANCZOS)
                               for ch in range(3)])


def _small(rgb8):
    """The detection copy (float, longer side DETECT) of the 8-bit working picture, and its scale."""
    H, W = rgb8.shape[:2]
    s = min(1.0, DETECT / float(max(H, W)))
    if s >= 1.0:
        return rgb8.astype(np.float32) / 255.0, 1.0
    size = (max(1, int(round(W * s))), max(1, int(round(H * s))))
    return np.asarray(_shrunk(rgb8, size), np.float32) / 255.0, size[0] / float(W)


def _u8(a, rows=256):
    """8-bit copy of a float picture, a block of rows at a time."""
    out = np.empty(a.shape, np.uint8)
    for y in range(0, a.shape[0], rows):
        out[y:y + rows] = np.clip(a[y:y + rows] * 255.0 + 0.5, 0, 255).astype(np.uint8)
    return out


def _edge_maps(small, sigma=1.2):
    """Colour edge strength (Di Zenzo), its normal direction (0..pi) and thin edges (non-maximum suppressed), at the
    scale sigma (px). The floor of the threshold is what sensor and JPEG noise leave, which falls with the square of
    the scale."""
    lab = io.rgb_to_lab(small)
    Jxx = Jyy = Jxy = 0.0
    for ch, wgt in ((lab[..., 0], 1.0), (lab[..., 1], 0.5), (lab[..., 2], 0.5)):
        g = ndi.gaussian_filter(ch * wgt, sigma)
        gx, gy = ndi.sobel(g, 1) / 8.0, ndi.sobel(g, 0) / 8.0
        Jxx, Jyy, Jxy = Jxx + gx * gx, Jyy + gy * gy, Jxy + gx * gy
    mag = np.sqrt(0.5 * (Jxx + Jyy + np.sqrt((Jxx - Jyy) ** 2 + 4 * Jxy * Jxy)))
    ang = (0.5 * np.arctan2(2 * Jxy, Jxx - Jyy)) % np.pi
    t = max(0.008 * (1.2 / sigma) ** 2, 1.5 * float(np.median(mag)))
    return mag, ang, _thin(mag, ang) & (mag > t), t


def _thin(mag, ang):
    """Non-maximum suppression across the edge (normal angle ang, 0..pi, quantised to 45 degrees)."""
    q = (np.round(ang / (np.pi / 4)) % 4).astype(np.int8)
    P = np.pad(mag, 1)
    h, w = mag.shape
    thin = np.zeros(mag.shape, bool)
    for k, (dy, dx) in enumerate(((0, 1), (1, 1), (1, 0), (1, -1))):
        thin |= (q == k) & (mag >= P[1 + dy:1 + dy + h, 1 + dx:1 + dx + w]) & \
            (mag > P[1 - dy:1 - dy + h, 1 - dx:1 - dx + w])
    return thin


def _span(w, h, k=0.0):
    """Half the length (px) a line can have across the picture, once the lens bend k is taken out of it."""
    r = math.hypot(w, h) / 2.0
    if k:
        x, y = _undistort(np.array([w / 2.0]), np.array([h / 2.0]), k, (0.0, 0.0), r)
        r = float(np.hypot(x, y)[0])
    return int(math.ceil(r)) + 2


def _hough(edges, ang, mag, t, n=60, rim=4, k=0.0):
    """Straight lines (normal angle, offset from the centre, votes) from oriented edge pixels; none within rim px of
    the photo's border. With a lens bend k (k1 about the centre, radius half the diagonal) the lines are straight in
    the picture with that bend taken out, bowed in the photo."""
    h, w = edges.shape
    ys, xs = np.nonzero(edges)
    if len(xs) < 50:
        return []
    wt = np.minimum(1.0, mag[ys, xs] / (3 * t))
    th0 = ang[ys, xs]
    X, Y = xs + 0.5 - w / 2.0, ys + 0.5 - h / 2.0
    if k:
        X, Y = _undistort(X, Y, k, (0.0, 0.0), math.hypot(w, h) / 2.0)
    step = math.radians(0.5)
    nth = int(round(math.pi / step))
    D = _span(w, h, k)
    nr = 2 * D + 1
    acc = np.zeros(nth * nr)
    cos_, sin_ = np.cos(np.arange(nth) * step), np.sin(np.arange(nth) * step)
    for dk in range(-6, 7):                         # +-3 degrees round each pixel's own direction
        ti = np.round(th0 / step + dk).astype(np.int64) % nth
        r = X * cos_[ti] + Y * sin_[ti]
        acc += np.bincount(ti * nr + np.round(r).astype(np.int64) + D, weights=wt * (1 - abs(dk) / 9.0),
                           minlength=nth * nr)
    # a line's votes straddle neighbouring bins: sum them (votes ~ its length in px), then keep local maxima; a
    # frame's mouldings lie 3-5 px apart, so the window is small
    acc = acc.reshape(nth, nr)
    # past 180 degrees the same lines come round again with their offset negated: without that flip an upright line,
    # the most usual side of all, would lose part of its votes to the seam
    acc = np.concatenate([acc[-4:, ::-1], acc, acc[:4, ::-1]])
    acc = ndi.uniform_filter(acc, 3, mode="constant") * 9.0
    mx = ndi.maximum_filter(acc, size=(7, 7), mode="constant")[4:-4]
    acc = acc[4:-4]
    pk = np.argwhere((acc == mx) & (acc >= 0.1 * min(w, h)))
    vals = acc[pk[:, 0], pk[:, 1]]
    lines = []
    for i in np.argsort(-vals):
        th, rho = pk[i, 0] * step, float(pk[i, 1] - D)
        dup = False
        for th2, rho2, _ in lines:                  # the same line found across the 0 / pi wrap, or twice
            if abs(math.sin(th - th2)) < 0.03:
                if abs(rho - (rho2 if math.cos(th - th2) > 0 else -rho2)) < 3:
                    dup = True
                    break
        if not dup:
            lines.append((th, rho, float(vals[i])))
        if len(lines) >= n:
            break
    by_dir = np.argsort(th0)
    lines = [_settle(l, X, Y, th0, wt, by_dir, th0[by_dir]) for l in lines]
    # the photo's own border (a filter's rim, a blurred frame of px) is no edge of anything in it
    return [l for l in lines if not (abs(math.sin(l[0])) < 0.01 and abs(l[1]) > w / 2.0 - rim or
                                     abs(math.cos(l[0])) < 0.01 and abs(l[1]) > h / 2.0 - rim)]


def _settle(line, X, Y, th0, wt, by_dir, dirs):
    """The line fitted to the edge pixels beside it: half a degree, the step of the search, is several px at the ends
    of a long side. Kept only while it stays the same line. by_dir lists the pixels in the order of their directions
    (dirs), so that only the few of the line's own direction are looked at."""
    th, rho, votes = line
    for reach in (2.5, 1.5):
        c, s = math.cos(th), math.sin(th)
        t = th % math.pi
        like = [by_dir[np.searchsorted(dirs, t + turn - 0.101):np.searchsorted(dirs, t + turn + 0.101)]
                for turn in (-math.pi, 0.0, math.pi)]           # directions come round again at 180 degrees
        i = np.sort(np.concatenate(like))
        i = i[(np.abs(X[i] * c + Y[i] * s - rho) < reach) & (np.abs(np.sin(th0[i] - th)) < 0.1)]
        if len(i) < 20:
            return line
        w, x, y = wt[i], X[i], Y[i]
        mx, my = float(np.average(x, weights=w)), float(np.average(y, weights=w))
        dx, dy = x - mx, y - my
        a = 0.5 * math.atan2(2 * float((w * dx * dy).sum()), float((w * dx * dx).sum() - (w * dy * dy).sum()))
        new = a + math.pi / 2                                   # the normal of the main direction
        new += math.pi * round((th - new) / math.pi)
        r = mx * math.cos(new) + my * math.sin(new)
        if abs(new - th) > math.radians(1.0) or abs(mx * c + my * s - rho) > 2.0:
            return line
        th, rho = new, r
    return th, rho, votes


def _supports(lines, edges, ang, shape, reach=1, k=0.0):
    """For each line, the running count of samples along it that sit on an edge of the same direction (within reach
    px of it), and of the samples that are inside the photo (a line of the lens bend k is followed along its bow)."""
    h, w = shape
    D = _span(w, h, k)
    ts = np.arange(-D, D + 1, dtype=float)
    cums, seen = [], []
    for th, rho, _ in lines:
        nx, ny = math.cos(th), math.sin(th)
        px, py = w / 2.0 + rho * nx - ts * ny, h / 2.0 + rho * ny + ts * nx
        hit = np.zeros(len(ts), bool)
        for o in np.arange(-reach, reach + 1.0):
            qx, qy = px + o * nx, py + o * ny
            if k:
                qx, qy = _distort(qx, qy, k, (w / 2.0, h / 2.0), math.hypot(w, h) / 2.0)
            xi, yi = np.floor(qx).astype(int), np.floor(qy).astype(int)
            ok = (xi >= 0) & (xi < w) & (yi >= 0) & (yi < h)
            e = np.zeros(len(ts), bool)
            e[ok] = edges[yi[ok], xi[ok]] & (np.abs(np.sin(ang[yi[ok], xi[ok]] - th)) < 0.21)
            hit |= e
            if o == 0:
                seen.append(np.concatenate([[0], np.cumsum(ok)]))
        cums.append(np.concatenate([[0], np.cumsum(hit)]))
    return (np.array(cums, dtype=np.float64).reshape(len(lines), 2 * D + 2), D,
            np.array(seen, dtype=np.float64).reshape(len(lines), 2 * D + 2))


def _edge_quads(small, mag, ang, edges, t, top=16, k=0.0, coarse=None):
    """Convex quadrilaterals whose four sides are well supported by straight edges, best first (detection px). With a
    lens bend k the sides are sought as that lens bows them; the corners returned are where they are in the photo.
    coarse is _edge_maps(small, COARSE) when the caller has it; a quad is marked coarse when one of its sides is a
    line that only that look found."""
    h, w = small.shape[:2]
    lines = _hough(edges, ang, mag, t, k=k)
    # A second, coarser look for the sides the first cannot see: against rough plaster, canvas weave or noise a
    # sheet's edge is hardly stronger than the texture beside it, and a smeared edge (camera shake) has no steep
    # place at all; over a wider scale the texture averages out and the smear is one edge. The lines the first
    # look did not find are added, and every line is judged on the edges of either scale, whichever hold it better.
    mag2, ang2, edges2, t2 = coarse or _edge_maps(small, COARSE)
    fine = len(lines)
    lines += [l for l in _hough(edges2, ang2, mag2, t2, n=30, rim=4 + 2 * COARSE, k=k)
              if not any(abs(math.sin(l[0] - m[0])) < 0.03 and
                         abs(l[1] - (m[1] if math.cos(l[0] - m[0]) > 0 else -m[1])) < 3 for m in lines)]
    N = len(lines)
    if N < 4:
        return []
    cums, D, seen = _supports(lines, edges, ang, (h, w), k=k)
    cums2 = _supports(lines, edges2, ang2, (h, w), reach=2, k=k)[0]
    th = np.array([l[0] for l in lines])
    rho = np.array([l[1] for l in lines])
    nx, ny = np.cos(th), np.sin(th)
    r = rho + nx * w / 2.0 + ny * h / 2.0
    with np.errstate(divide="ignore", invalid="ignore"):
        det = nx[:, None] * ny[None, :] - ny[:, None] * nx[None, :]
        Px = (r[:, None] * ny[None, :] - ny[:, None] * r[None, :]) / det
        Py = (nx[:, None] * r[None, :] - r[:, None] * nx[None, :]) / det
    T = (Px - w / 2.0) * (-ny[:, None]) + (Py - h / 2.0) * nx[:, None]      # T[i, j]: where j meets i, along i
    mind = min(w, h)
    pairs, pdir, pvote, steep = [], [], [], []
    for i in range(N):
        for j in range(i + 1, N):
            # opposite sides: within 30 degrees of each other, or up to 60 where the view is steep (the two sides that
            # run away from the camera then draw together like rails)
            apart = abs(math.sin(th[i] - th[j]))
            if apart < 0.87:
                s = 1.0 if math.cos(th[i] - th[j]) > 0 else -1.0
                if apart >= 0.5 or abs(rho[i] - s * rho[j]) >= 0.08 * mind:
                    pairs.append((i, j))
                    pdir.append(math.atan2(math.sin(2 * th[i]) + math.sin(2 * th[j]),
                                           math.cos(2 * th[i]) + math.cos(2 * th[j])) / 2)
                    pvote.append(lines[i][2] + lines[j][2])
                    steep.append(apart >= 0.5)
    if len(pairs) < 2:
        return []
    # the strongest of each kind: most steep pairs are chance, and must not crowd out the others
    by_vote, steep = np.argsort(-np.array(pvote)), np.array(steep)
    keep = np.concatenate([by_vote[~steep[by_vote]][:500], by_vote[steep[by_vote]][:120]])
    pairs = [pairs[i] for i in keep]
    pdir = np.array([pdir[i] for i in keep])
    A, B = np.triu_indices(len(pairs), 1)
    sel = np.abs(np.sin(pdir[A] - pdir[B])) > math.sin(math.radians(40))
    A, B = A[sel], B[sel]
    if not len(A):
        return []
    pr = np.array(pairs)
    I, J, K, L = pr[A, 0], pr[A, 1], pr[B, 0], pr[B, 1]
    ok = (I != K) & (I != L) & (J != K) & (J != L)
    I, J, K, L = I[ok], J[ok], K[ok], L[ok]
    C = np.stack([np.stack([Px[a, b], Py[a, b]], -1) for a, b in ((I, K), (I, L), (J, L), (J, K))], 1)  # (n,4,2)
    fin = np.isfinite(C).all((1, 2))
    tol = 1.5
    C = np.where(fin[:, None, None], C, 0.0)
    # where the corners are in the photo (Cp): the same, unless a lens bend was taken out of the lines
    Cp = np.stack(_distort(C[..., 0], C[..., 1], k, (w / 2.0, h / 2.0), math.hypot(w, h) / 2.0), -1) if k else C
    cin = (Cp[..., 0] > -tol) & (Cp[..., 0] < w + tol) & (Cp[..., 1] > -tol) & (Cp[..., 1] < h + tol)
    near = (Cp[..., 0] > -0.25 * w) & (Cp[..., 0] < 1.25 * w) & (Cp[..., 1] > -0.25 * h) & (Cp[..., 1] < 1.25 * h)
    inside = fin & near.all(1) & (cin.sum(1) >= 3)      # one corner may lie outside: a work cut off by the photo
    e = np.roll(C, -1, 1) - C
    z = e[..., 0] * np.roll(e, -1, 1)[..., 1] - e[..., 1] * np.roll(e, -1, 1)[..., 0]
    conv = (z > 0).all(1) | (z < 0).all(1)
    lens = np.linalg.norm(e, axis=2)
    ok = inside & conv & (lens.min(1) > 0.1 * mind)
    if not ok.any():
        return []
    I, J, K, L, C, Cp, lens = I[ok], J[ok], K[ok], L[ok], C[ok], Cp[ok], lens[ok]

    # where each line is inside the picture (its t range), so a side running out of the photo is judged on the part
    # that is in it
    with np.errstate(divide="ignore", invalid="ignore"):
        x0 = w / 2.0 + rho * nx
        y0 = h / 2.0 + rho * ny
        tx = np.sort(np.stack([(x0 - 0) / ny, (x0 - w) / ny], 1), 1)          # x = x0 - t ny
        ty = np.sort(np.stack([(0 - y0) / nx, (h - y0) / nx], 1), 1)          # y = y0 + t nx
        tx[np.abs(ny) < 1e-9] = [-np.inf, np.inf]
        ty[np.abs(nx) < 1e-9] = [-np.inf, np.inf]
    tv0, tv1 = np.maximum(tx[:, 0], ty[:, 0]), np.minimum(tx[:, 1], ty[:, 1])

    def sup(li, ta, tb):
        lo, hi = np.minimum(ta, tb), np.maximum(ta, tb)
        pad = 0.04 * (hi - lo)                      # corners may be rounded, occluded or shadowed
        vlo, vhi = (lo + pad, hi - pad) if k else (np.maximum(lo + pad, tv0[li]), np.minimum(hi - pad, tv1[li]))
        a = np.clip(np.floor(vlo + D).astype(int), 0, 2 * D + 1)
        b = np.clip(np.ceil(vhi + D).astype(int), 0, 2 * D + 1)
        n = seen[li, b] - seen[li, a] if k else b - a        # a bowed line: in sight where its samples are
        s = np.maximum(cums[li, b] - cums[li, a], cums2[li, b] - cums2[li, a]) / np.maximum(1, n)
        return np.where((n if k else vhi - vlo) >= 0.5 * (hi - lo - 2 * pad), s, 0.0)
    S = np.stack([sup(I, T[I, K], T[I, L]), sup(L, T[L, I], T[L, J]), sup(J, T[J, L], T[J, K]),
                  sup(K, T[K, J], T[K, I])], 1)
    x, y = C[..., 0], C[..., 1]
    area = 0.5 * np.abs((x * np.roll(y, -1, 1) - y * np.roll(x, -1, 1)).sum(1)) / float(w * h)
    smin, smean = S.min(1), S.mean(1)
    good = (smin >= 0.4) & (area >= 0.05)
    if not good.any():
        return []
    score = smean * np.sqrt(smin) * area ** 0.25
    idx = np.where(good)[0]
    out, diag = [], math.hypot(w, h)
    # the best supported, and the largest well supported: a frame's outer edge lies only a few px outside its
    # mouldings and the painting's edge, so near-duplicates are suppressed finely
    by_score = idx[np.argsort(-score[idx])]
    by_area = [i for i in idx[np.argsort(-area[idx])] if smin[i] >= 0.6]
    for order, n in ((by_score, top), (by_area, top // 2)):
        added = 0
        for i in order:
            if added >= n:
                break
            q = _order(Cp[i])
            if any(np.abs(q - o["quad"]).max() < 0.005 * diag for o in out):
                continue
            out.append({"quad": q, "support": float(smin[i]), "score": float(score[i]), "area": float(area[i]),
                        "coarse": bool(max(I[i], J[i], K[i], L[i]) >= fine)})
            added += 1
    return out


# ---------------------------------------------------------------- sub-pixel refinement at full resolution

def _sample(img, x, y):
    """Bilinear colour (0..1) at continuous coordinates (any shape), from a float or an 8-bit picture."""
    co = [np.ravel(y) - 0.5, np.ravel(x) - 0.5]
    out = np.stack([ndi.map_coordinates(img[..., c], co, order=1, mode="nearest", output=np.float32)
                    for c in range(3)], -1).reshape(np.shape(x) + (3,))
    return out / np.float32(255.0) if img.dtype == np.uint8 else out


def _side(img, a, b, ctr, win, passes=2):
    """Sub-pixel edge points along the side a-b, its line, and how well the edge holds along it.

    Profiles across the side are projected on the colour difference between its two sides, so a boundary that is a
    change of colour more than of tone still counts, and the polarity stays the same along the side."""
    a, b = np.asarray(a, float), np.asarray(b, float)
    L = float(np.linalg.norm(b - a))
    res = {"pts": np.zeros((0, 2)), "line": None, "support": 0.0, "contrast": 0.0, "resid": None,
           "tpos": np.zeros(0), "visible": 1.0}
    if L < 8:
        return res
    d = (b - a) / L
    n = np.array([d[1], -d[0]])
    if n @ ((a + b) / 2 - ctr) < 0:
        n = -n
    m = int(np.clip(L / 5, 24, 240))
    ts = np.linspace(0.05 * L, 0.95 * L, m)
    base = a + ts[:, None] * d
    h_, w_ = img.shape[:2]
    seen = (base[:, 0] > 2) & (base[:, 0] < w_ - 2) & (base[:, 1] > 2) & (base[:, 1] < h_ - 2)
    m_eff = int(seen.sum())                 # a side running out of the photo is judged on its visible part
    res["visible"] = m_eff / float(m)
    if m_eff < max(8, 0.4 * m):
        return res
    line, curve = None, None
    u_t = (ts - ts.mean()) / max(1e-9, 0.5 * (ts[-1] - ts[0]))          # -1..1 along the side
    base0, n0 = base.copy(), n.copy()
    wide = max(win, 0.015 * L)          # a strongly bowed side (barrel distortion) strays this far from its chord
    it, w = 0, win
    while it < passes:
        if it == 0 and w > win:         # second try of the first pass, wider
            base, n, line, curve = base0.copy(), n0.copy(), None, None
        if it > 0:
            w = 3.0
        if line is not None:            # recentre the samples on the line found by the last pass
            nl, cl = line
            base = base - (base @ nl + cl)[:, None] * nl
            if nl @ n < 0:
                nl = -nl
            n = nl
            if curve is not None:       # and on its gentle bow (lens distortion), so the ends are found too
                base = base + (curve @ np.stack([np.ones(m), u_t, u_t * u_t]))[:, None] * n
        ss = np.arange(-w, w + 0.25, 0.5)
        along = np.array([-1.0, 0.0, 1.0])
        P = base[:, None, None, :] + ss[None, :, None, None] * n + along[None, None, :, None] * d
        col = _sample(img, P[..., 0], P[..., 1]).mean(2)                     # (m, len(ss), 3)
        k = max(1, len(ss) // 4)
        v = np.median(col[:, -k:].mean(1) - col[:, :k].mean(1), axis=0)
        cn = float(np.linalg.norm(v))
        retry = it == 0 and w == win and wide > 1.3 * win
        if cn < EDGE_MIN:
            if retry:
                w = wide
                continue
            return res
        prof = col @ (v / cn)
        der = np.gradient(prof, 0.5, axis=1)
        der = (np.roll(der, 1, 1) + 2 * der + np.roll(der, -1, 1)) / 4
        der[:, 0] = der[:, -1] = -np.inf
        j = np.argmax(der, 1)
        jj = np.clip(j, 1, len(ss) - 2)
        y0, y1, y2 = der[np.arange(m), jj - 1], der[np.arange(m), jj], der[np.arange(m), jj + 1]
        with np.errstate(invalid="ignore", divide="ignore"):
            frac = np.where(np.isfinite(y0 + y2) & (y0 - 2 * y1 + y2 < 0), 0.5 * (y0 - y2) / (y0 - 2 * y1 + y2), 0.0)
        frac = np.clip(frac, -0.5, 0.5)
        sp = ss[jj] + frac * 0.5
        strength = y1
        med = float(np.median(strength[np.isfinite(strength)])) if np.isfinite(strength).any() else 0.0
        valid = np.isfinite(strength) & (strength > max(0.3 * med, 0.004)) & (j > 0) & (j < len(ss) - 1) & seen
        if valid.sum() < max(8, 0.2 * m_eff):
            if retry:
                w = wide
                continue
            return res
        pts = base[valid] + sp[valid, None] * n
        line, r, s = _robust_line(pts)
        inl = np.abs(r) < max(0.8, 3 * s)
        ends = []
        for lo, hi in ((0.0, 0.2), (0.8, 1.0)):           # how far the edge reaches each end of the side (found at
            win_ = seen & (ts >= lo * L) & (ts <= hi * L)    # all, on the line or not: a bowed side still counts)
            ends.append(float(valid[win_].mean()) if win_.any() else None)
        if retry and (inl.sum() < 0.7 * m_eff or min([e for e in ends if e is not None] or [1.0]) < 0.5):
            w = wide                    # the edge left the window over part of the side: look wider once
            continue
        # the edge may bow gently (barrel or pincushion distortion: up to about 1% of the side): follow a quadratic
        # course along the side, at most 2% of its length off straight, so its ends count and the lens fit sees them
        V = np.stack([np.ones(valid.sum()), u_t[valid], u_t[valid] ** 2], 1)
        off = r if line[0] @ n >= 0 else -r              # offsets along the normal the next pass will use
        wq = np.ones(len(r))
        for _ in range(6):
            cq = np.linalg.lstsq(V * wq[:, None], off * wq, rcond=None)[0]
            rq = off - V @ cq
            sq = max(0.15, 1.4826 * float(np.median(np.abs(rq))))
            wq = np.where(np.abs(rq) < 4.685 * sq, (1 - (rq / (4.685 * sq)) ** 2) ** 2, 0.0)
        inq = np.abs(rq) < max(0.8, 3 * sq)
        bowed = abs(cq[2]) <= 0.02 * L and sq < 0.8 * s and inq.sum() >= 0.8 * inl.sum()
        if bowed:
            curve = cq if it < passes - 1 else None
            inl, r = inq, rq
        # the edge's course, to look for it past its ends later (_runs): its line and its bow over the side, and how
        # strong it is along the side
        res["course"] = {"start": a, "along": d, "across": n, "line": line, "bow": cq if bowed else None,
                         "middle": float(ts.mean()), "half": 0.5 * float(ts[-1] - ts[0]), "length": L,
                         "strength": float(np.median(strength[valid]))}
        res.update(pts=pts[inl], line=line, support=float(inl.sum()) / m_eff, contrast=cn,
                   resid=float(np.sqrt(np.mean(r[inl] ** 2))) if inl.any() else None, tpos=ts[valid][inl] / L)
        res["ends"] = ends
        res["normal"], res["axis"] = n, v / cn       # for the edge width, measured later at working size
        it += 1
    return res


def _held(img, sd, t):
    """Share (0..1) of the places at distances t (px) from a side's start, along its course and past its ends too,
    where the side's edge is there; None when fewer than half of them are in the photo or the side has no edge."""
    co = sd.get("course")
    if co is None:
        return None
    h, w = img.shape[:2]
    nl, cl = co["line"]
    p = co["start"] + t[:, None] * co["along"]
    p = p - (p @ nl + cl)[:, None] * nl
    if co["bow"] is not None:
        u = (t - co["middle"]) / max(1e-9, co["half"])
        p = p + (co["bow"] @ np.stack([np.ones(len(t)), u, u * u]))[:, None] * co["across"]
    ss = np.arange(-3.0, 3.25, 0.5)
    P = p[:, None, None, :] + ss[None, :, None, None] * co["across"] + \
        np.array([-1.0, 0.0, 1.0])[None, None, :, None] * co["along"]
    ok = ((P > 0) & (P < np.array([w, h]))).all((1, 2, 3))
    if ok.sum() < 0.5 * len(t):
        return None
    der = np.gradient(_sample(img, P[..., 0], P[..., 1]).mean(2) @ sd["axis"], 0.5, axis=1)
    der = ((np.roll(der, 1, 1) + 2 * der + np.roll(der, -1, 1)) / 4)[:, 1:-1]
    j = np.argmax(der, 1)
    there = (der[np.arange(len(t)), j] > 0.5 * co["strength"]) & (np.abs(ss[1:-1][j]) <= 2.0)
    return float(there[ok].mean())


def _runs(img, sd, corner, end):
    """How much (0..1) of the edge of a side is there just beyond one of its corners, just short of it, and all the way
    from it to the photo's border (1 for a corner that is as good as on the border). An edge that runs on past the
    corner belongs to something longer than the side; one that stops before the corner was drawn out to it. end is 0
    for the corner the side starts at, 1 for the one it ends at. None where the photo does not tell."""
    co = sd.get("course")
    if co is None:
        return None, None, None
    h, w = img.shape[:2]
    sign, L = 1.0 if end else -1.0, co["length"]
    at = float((np.asarray(corner, float) - co["start"]) @ co["along"])
    room = min((size - 4 - c) / e if e > 1e-9 else (4 - c) / e if e < -1e-9 else math.inf
               for c, e, size in zip(corner, sign * co["along"], (w, h)))
    # a paper margin, a mat or a frame is seldom narrower than 5% of the side that crosses it: an outer edge runs on
    # that far at least past the inner line it was joined to
    near, first, last = max(3.0, 0.01 * L), 0.015 * L, min(0.05 * L, room)
    past = _held(img, sd, at + sign * np.linspace(first, last, 12)) if last >= 0.03 * L else None
    border = 1.0
    if room >= 0.02 * L:
        border = _held(img, sd, at + sign * np.linspace(first, room, 12 + int(room / max(4.0, 0.02 * L))))
    return past, _held(img, sd, at - sign * np.linspace(near, near + 0.04 * L, 12)), border


def _rise(prof, step):
    """10-90% rise (in units of step) of the edge at the middle of each profile (n, m): over the derivative's main
    lobe only (where it stays above 15% of its peak) and in the edge's own polarity, so neither a moulding beside
    the edge nor a sharpening halo widens it; a box-shaped lobe (camera shake) counts whole. NaN without an edge."""
    d = ndi.uniform_filter1d(np.gradient(prof, axis=1), 3, axis=1)
    n, m = d.shape
    c = m // 2
    d = np.clip(d * np.sign(d[:, c - 3:c + 4].sum(1, keepdims=True)), 0, None)
    out = np.full(n, np.nan)
    for i in range(n):
        row = d[i]
        k = c - m // 6 + int(np.argmax(row[c - m // 6:c + m // 6 + 1]))
        pk = row[k]
        if pk <= 1e-6:
            continue
        lo, hi = k, k
        while lo > 0 and row[lo - 1] > 0.15 * pk:
            lo -= 1
        while hi < m - 1 and row[hi + 1] > 0.15 * pk:
            hi += 1
        cs = np.r_[0.0, np.cumsum(row[lo:hi + 1])]           # mass up to each sample's edges
        if cs[-1] <= 0.4 * row.sum():
            continue                    # not the profile's main step: a noise ripple on a smooth slope
        xe = np.arange(lo - 0.5, hi + 1.0)
        out[i] = (np.interp(0.9 * cs[-1], cs, xe) - np.interp(0.1 * cs[-1], cs, xe)) * step
    return out


def _side_widths(img, sides, scale, reach=12.0):
    """Width (10-90% rise, working px) of the boundary's edge along each side: the median over up to 64 places,
    profiles reach working px either way. None for a side without edge points."""
    out = []
    for sd in sides or []:
        p = sd.get("pts")
        if p is None or len(p) < 12 or sd.get("normal") is None:
            out.append(None)
            continue
        p = p[np.linspace(0, len(p) - 1, min(64, len(p))).astype(int)]
        ss = np.arange(-reach, reach + 0.01, 0.5) / max(scale, 1e-6)
        Q = p[:, None, :] + ss[None, :, None] * sd["normal"]
        prof = _sample(img, Q[..., 0], Q[..., 1]) @ sd["axis"]
        w = _rise(prof, 0.5)
        w = w[np.isfinite(w)]
        out.append(float(np.median(w)) if len(w) >= 8 else None)
    return out


def _refine(img, quad, win):
    """Refine a quadrilateral on the full-resolution picture: four sides of sub-pixel edge points and their lines;
    corners, which of the four are real (an edge reaches the corner along at least one of its sides: not a point where
    the lines of two different objects, a painting and its neighbour, happen to meet; None for one that is out of the
    photo or on its border, so not seen); open, whether two facing sides run on past the side between them and out of
    the photo."""
    q = np.asarray(quad, float)
    ctr = q.mean(0)
    sides = [_side(img, q[s], q[(s + 1) % 4], ctr, win) for s in range(4)]
    out = {"sides": sides, "quad": q, "support": min(s["support"] for s in sides)}
    if all(s["line"] is not None for s in sides):
        try:
            c = [_meet(sides[(s - 1) % 4]["line"], sides[s]["line"]) for s in range(4)]
            nq = _order(np.array(c))
            if _convex(nq) and np.abs(nq - q).max() < 3 * win + 4:
                out["quad"] = nq
        except np.linalg.LinAlgError:
            pass
    h, w = img.shape[:2]
    rim = _rim(w, h)
    corners, beyond, out_of_photo = [], [], []      # per corner; the last two: of either side that meets there
    for s in range(4):
        x, y = out["quad"][s]
        before, after = sides[s - 1], sides[s]                  # the side that ends here, the one that starts here
        reach = [v for v in ((after.get("ends") or [None, None])[0], (before.get("ends") or [None, None])[1])
                 if v is not None]
        # A real corner is where both edges end. Where one runs on past it and the other stops short of it, or
        # both run on, two lines of different things were drawn out until they met: a sheet's edge and the edge of
        # its painted area, a side and a line inside the painting, two lines of a tiled wall.
        (b_past, b_near, b_border), (a_past, a_near, a_border) = (_runs(img, before, (x, y), 1),
                                                                  _runs(img, after, (x, y), 0))
        b_on, a_on, b_out, a_out = [v is not None and v >= RUNS_ON for v in (b_past, a_past, b_border, a_border)]
        b_short, a_short = [v is not None and v <= 1 - RUNS_ON for v in (b_near, a_near)]
        # too close to the photo's border to be sure that one runs on past the corner: it may if the other stops short
        beyond.append((b_on or b_past is None and b_out and a_short, a_on or a_past is None and a_out and b_short))
        out_of_photo.append((b_out, a_out))
        if not (rim <= x <= w - rim and rim <= y <= h - rim):
            # on the photo's border or outside it: not seen, unless an edge that stops short of it shows that the
            # corner was made up
            corners.append(False if b_short or a_short else None)
        else:
            corners.append(bool(reach) and max(reach) >= 0.3 and
                           not (b_on and a_on or b_on and a_short or a_on and b_short))
    out["open"] = False
    for s in range(4):          # a side both of whose neighbours run on past it lies inside what they bound
        e = (s + 1) % 4
        if beyond[s][0] and beyond[e][1]:
            corners[s], corners[e] = [None if v is None else False for v in (corners[s], corners[e])]
            # and what they bound is cut off by the photo when they run on to its border
            out["open"] |= out_of_photo[s][0] and out_of_photo[e][1]
    out["corners"] = corners
    return out


def _lines_quad(sides, k, c, R):
    """Corners (undistorted coordinates) where the straight lines through each side's undistorted points meet."""
    ls = []
    for s in sides:
        p = s["pts"]
        if len(p) < 6:
            return None
        x, y = _undistort(p[:, 0], p[:, 1], k, c, R)
        ls.append(_robust_line(np.c_[x, y])[0])
    try:
        return _order(np.array([_meet(ls[(i - 1) % 4], ls[i]) for i in range(4)]))
    except np.linalg.LinAlgError:
        return None


# ---------------------------------------------------------------- Apple Vision

def _vision_quads(path, size):
    """Rectangles Apple Vision sees (document and rectangle detectors), or ([], why not)."""
    try:
        from . import apple
    except ImportError as e:
        return [], "Vision not importable (%s)" % e
    try:
        found = apple.quads(path, max_n=8)
    except AttributeError:
        return [], "this apple.py has no quads()"
    except Exception as e:      # apple.Unavailable (not a Mac, no compiler) or a failed run: the edge finder suffices
        return [], "%s: %s" % (type(e).__name__, e)
    W, H = size
    out = []
    for f in found or []:
        try:
            q = _order(np.array(f["corners"], float).reshape(4, 2))
        except Exception:
            continue
        if (q[:, 0] < -0.02 * W).any() or (q[:, 0] > 1.02 * W).any() or (q[:, 1] < -0.02 * H).any() or \
                (q[:, 1] > 1.02 * H).any() or not _convex(q):
            continue
        out.append({"quad": q, "confidence": float(f.get("confidence", 0.5)), "kind": f.get("source", "rectangle")})
    return out, None


# ---------------------------------------------------------------- frame, mat and paper margin

def _rectified(img, quad, size):
    """Bilinear rectification of quad (in img px) to size (w, h); also the map back to img px."""
    w, h = size
    Hm = _hom([[0, 0], [w, 0], [w, h], [0, h]], quad)
    yy, xx = np.mgrid[0:h, 0:w]
    p = _apply(Hm, np.c_[xx.ravel() + 0.5, yy.ravel() + 0.5])
    return _sample(img, p[:, 0], p[:, 1]).reshape(h, w, 3), Hm


def _texture(rows, blocks=1):
    """Per row of a strip: how far its colours stray from a smooth (quadratic) course along it, 80th percentile, dE.
    A lamp's gradient along a mat is smooth and does not count; a painting's marks, even sparse ones, do. With
    blocks, the row is judged in that many pieces and the roughest one is forgiven (a thumb on the margin)."""
    n = rows.shape[1]
    if blocks > 1 and n >= 16 * blocks:
        cut = np.linspace(0, n, blocks + 1).astype(int)
        per = np.stack([_texture(rows[:, a:b]) for a, b in zip(cut[:-1], cut[1:])], 1)
        return np.sort(per, axis=1)[:, blocks - 2]
    t = np.linspace(-1, 1, n)
    V = np.c_[np.ones(n), t, t * t]
    coef = np.einsum("kj,djc->dkc", np.linalg.pinv(V), rows)
    return np.percentile(np.linalg.norm(rows - np.einsum("jk,dkc->djc", V, coef), axis=2), 80, axis=1)


def _segments(rows, tau):
    """Split a strip (row d lies d px in from the side) at straight steps parallel to the side and where it turns
    rough. Returns the segments, each [start row, end row, median Lab colour, uniform, ends at a straight step,
    that step's line (row = a + b k) or None], and the texture of every row."""
    dmax, n = rows.shape[:2]
    u = _texture(rows, 4)
    st = np.zeros((dmax, n))
    st[1:-1] = np.linalg.norm(rows[2:] - rows[:-2], axis=2)
    stw = ndi.maximum_filter1d(st, 5, axis=0)          # a slightly slanted straight edge still counts
    prof = np.median(stw, axis=1)
    peaks = [d for d in range(2, dmax - 2) if prof[d] >= 4.0 and prof[d] == prof[max(0, d - 3):d + 4].max()]
    steps, kk = [], np.arange(n, dtype=float)
    for d in peaks:
        lo, hi = max(1, d - 3), min(dmax - 1, d + 4)
        at = lo + np.argmax(st[lo:hi], axis=0).astype(float)
        A = np.c_[np.ones(n), kk]
        w = np.ones(n)
        for _ in range(4):
            ab = np.linalg.lstsq(A * w[:, None], at * w, rcond=None)[0]
            w = (np.abs(at - A @ ab) <= 1.5).astype(float)
            if w.sum() < 3:
                break
        if w.mean() >= 0.6 and abs(ab[1]) < 0.06:
            steps.append((float(ab[0] + ab[1] * (n - 1) / 2.0), ab))
    cuts = [0] + [int(round(c)) for c, _ in steps] + [dmax]
    segs = []
    for i in range(len(cuts) - 1):
        a, b = cuts[i] + 2, cuts[i + 1] - 1             # keep clear of the blur either side of a step
        if b - a < 2:
            continue
        rough = np.where(u[a:b] > tau)[0]
        end = a + int(rough[0]) if len(rough) else b
        if end - a >= 2:
            segs.append([a, end, np.median(rows[a:end].reshape(-1, 3), axis=0), True, i + 1 < len(cuts) - 1
                         and end == b, steps[i][1] if i < len(steps) and end == b else None])
        if len(rough):
            segs.append([end, b, None, False, False, None])
            break
    return segs, u


def _same_material(ci, cj, tol=0.1):
    """Whether two linear colours can be one material under different amounts of the same light: equal
    chromaticity over the channels neither has clipped (a lamp clips red first near white), lightness within 2.5x.
    Near black the chromaticity is only known to a few 8-bit levels and the wall's flare, so it counts for less
    there: a thin black frame under a warm lamp is one frame, though its sides differ by 0.1 and more."""
    yr = float(ci @ LUM) / float(cj @ LUM)
    if not 0.4 <= yr <= 2.5:
        return False
    ok = (ci < 0.95) & (cj < 0.95)
    if ok.sum() < 2:
        return bool(min(ci @ LUM, cj @ LUM) >= 0.4)            # both clipped white
    k = np.where(ok)[0]
    li, lj = np.log(ci[k]), np.log(cj[k])
    return bool(np.abs((li - li[0]) - (lj - lj[0])).max() <= tol + 0.001 / min(ci[k].min(), cj[k].min()))


def _papery(lab, lin, wall=None):
    """Whether a band's colour (median Lab, and linear) can be paper or a mat: light and near-neutral. A warm lamp
    turns white paper as yellow as light wood, so without more the limit is wide (C* 40). wall: the linear colour
    of plain wall or table round the work, under the same light; when that is light enough to be white itself (a
    navy wall under a warm lamp also looks greyer than white paper does), the more neutral of the two, and the
    band is far more colourful (light wood, kraft board), the band is not paper under any lamp."""
    if not (lab[0] >= 62 and math.hypot(lab[1], lab[2]) <= 40):
        return False
    if wall is None or float(np.asarray(wall, float) @ LUM) < LIGHT_WALL * float(np.asarray(lin, float) @ LUM):
        return True
    cb, cw = (np.log(np.maximum(c, 1e-4)) for c in (np.asarray(lin, float), np.asarray(wall, float)))
    cb, cw = np.array([cb[0] - cb[1], cb[2] - cb[1]]), np.array([cw[0] - cw[1], cw[2] - cw[1]])
    return not (np.linalg.norm(cw) < np.linalg.norm(cb) and np.linalg.norm(cb - cw) > PAPER_TINT)


def _bands(small, quad, aspect, whole=False, wall=None):
    """Look inward from each side of the outer boundary for bands of material that go all round: a frame, a mat, a
    paper margin. Per side: the band depth (fraction of that dimension), whether it ends at a straight edge (and
    that edge), its colour, and the rows of light, near-neutral material (evidence for light and colour). wall:
    the colour of plain wall round the work, if any (see _papery).

    A painting can have a flat area along one edge (a sky) that is as uniform as a mat; it is told apart because
    it does not go all round. Each side's strip is cut at straight steps parallel to the side; the segments'
    colours are grouped across the four sides; a side's band is its outer run of uniform segments whose colour
    group appears on every side. What may be removed is a frame (darker or coloured material at the outer edge)
    and a mat just inside it; a light, near-neutral band at the outer edge is the sheet's own paper margin and
    belongs to the work. whole: the picture's border is the outer edge (no boundary was found)."""
    pw = 560 if aspect >= 1 else max(80, int(round(560 * aspect)))
    ph = max(80, int(round(pw / aspect)))
    R, Hm = _rectified(small, quad, (pw, ph))
    lab = io.rgb_to_lab(R) * 100.0
    lin = _lin_f(R)
    # Each side as a strip whose row d lies d px in from that side (top, right, bottom, left), and the map from
    # strip (row d, column k) back to preview pixels (x, y).
    turn = (lambda a: a, lambda a: np.transpose(a[:, ::-1], (1, 0, 2)), lambda a: a[::-1],
            lambda a: np.transpose(a, (1, 0, 2)))
    to_xy = (lambda d, k: (k, d), lambda d, k: (pw - 1 - d, k), lambda d, k: (k, ph - 1 - d), lambda d, k: (d, k))
    mid = lab[int(ph * 0.3):int(ph * 0.7), int(pw * 0.15):int(pw * 0.85)]
    u_int = float(np.median(np.concatenate([_texture(mid), _texture(np.transpose(mid, (1, 0, 2)))])))
    tau = float(np.clip(0.4 * u_int, 2.0, 5.0))
    per = []
    for s in range(4):
        S, SL = turn[s](lab), turn[s](lin)
        k0, k1 = int(S.shape[1] * 0.15), int(S.shape[1] * 0.85)
        dm = int(S.shape[0] * 0.36)
        rows = S[:dm, k0:k1]
        segs, u = _segments(rows, tau)
        for g in segs:          # the colour as linear light, to compare materials under different light
            g.append(np.median(SL[g[0]:g[1], k0:k1].reshape(-1, 3), axis=0) if g[3] else None)
        per.append((segs, u, rows, k0, k1, S.shape[0]))
    # Group the uniform segments by chromaticity (single linkage); lightness may differ up to 2.5x, as a lamp lights
    # one side more.
    items = [(s, i, np.maximum(g[6], 1e-4)) for s, (segs, *_rest) in enumerate(per)
             for i, g in enumerate(segs) if g[3]]
    parent = list(range(len(items)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if _same_material(items[i][2], items[j][2]):
                parent[root(i)] = root(j)
    members = {}
    for k, (s, i, _) in enumerate(items):
        members.setdefault(root(k), set()).add(s)
    group = {(s, i): root(k) for k, (s, i, _) in enumerate(items)}
    shared = {g for g, m in members.items() if len(m) == 4}
    # the lightest material that goes all round (the mat or paper, not the wood or gilt round it) is the evidence
    light_of = {}
    for k, (s, i, c) in enumerate(items):
        light_of.setdefault(root(k), []).append(float(c @ LUM))
    lightest = max(shared, key=lambda g: np.median(light_of[g])) if shared else None
    if lightest is not None and wall is not None:
        # light wood or kraft board all round, against a wall that shows the light is not that yellow: no reference
        mine = [(per[s][0][i][2], c) for k, (s, i, c) in enumerate(items) if root(k) == lightest]
        if not _papery(np.median([m[0] for m in mine], axis=0), np.median([m[1] for m in mine], axis=0), wall):
            lightest = None
    sides = []
    for s, (segs, u, rows, k0, k1, depth) in enumerate(per):
        band, idx = [], []
        for i, g in enumerate(segs):
            if not g[3] or group.get((s, i)) not in shared:
                if i == 0 and g[3] and g[1] <= max(4, int(0.03 * depth)) and len(segs) > 1:
                    continue       # a sliver of something else first: the frame's cast shadow, taken into this side
                break
            band.append(g)
            idx.append(i)
        info = {"depth": 0.0, "rows": 0, "straight": False, "colour": None, "cells": [], "cols": (k0, k1),
                "edge": None}
        if whole and band and band[-1][1] >= rows.shape[0] - 3:
            band = []              # plain all the way in from the picture's border: a wall round a small work
        if band:
            paper = [_papery(g[2], g[6], wall) for g in band]       # light, near-neutral
            i = 0
            while i < len(band) and not paper[i]:
                i += 1                                          # the frame's mouldings
            if 0 < i < len(band):
                i += 1                                          # and a mat inside them
            frame_part = band[:i]                               # empty: a sheet, its margin is part of the work
            last = frame_part[-1] if frame_part else band[-1]
            end = last[1] if frame_part else 0
            if frame_part and last[4] and last[5] is not None:  # the band ends at a straight step
                ab = last[5]
                n = k1 - k0
                ends = [ab[0] + ab[1] * k for k in (0, n - 1)]
                info["straight"] = True
                info["edge"] = [to_xy[s](e + 0.5, k + k0 + 0.5) for e, k in zip(ends, (0, n - 1))]
                end = int(round(float(np.mean(ends))))
            info["rows"] = end
            info["depth"] = end / float(depth)
            rr = np.concatenate([np.arange(g[0], g[1]) for g in band])
            med = np.median(rows[rr], axis=1)
            info["colour"] = [float(v) for v in np.median(med, axis=0)]
            # evidence: the lightest material all round, if it is light and near-neutral (paper, a mat, a white
            # frame), in blocks along the side and across its depth, so the light's course into the work is seen
            # (a shadow over one edge); a block is kept only where it is smooth and of the material's own colour
            # (a thumb, a pencil mark or a fading wash is not), and not clipped (counted: the light is strongest
            # there). A sheet's plain paper is used to a fifth of the way in, never deeper: a pale wash further in
            # would pass for shade.
            lr = np.concatenate([np.arange(g[0], g[1]) for i, g in zip(idx, band)
                                 if group.get((s, i)) == lightest] or [np.zeros(0, int)]).astype(int)
            lr = lr[lr < max(4, int(0.2 * depth))] if not frame_part else lr
            info["cells"], info["clipped_rows"] = _band_cells(turn[s](lab), turn[s](lin), lr, tau)
            info["mat"] = bool(frame_part)
        sides.append(info)
    return {"sides": sides, "size": (pw, ph), "H": Hm, "to_xy": to_xy, "tau": tau, "u_int": u_int}


def _band_quad(bands):
    """Inner quad (preview px) where the four bands end: the straight edges found, else lines at the band depths."""
    pw, ph = bands["size"]
    lines = []
    for s, info in enumerate(bands["sides"]):
        if info["edge"] is not None:
            p, q = (np.array(v, float) for v in info["edge"])
        else:
            d = info["rows"] + 0.5
            p, q = [(np.array([0, d]), np.array([pw, d])), (np.array([pw - d, 0]), np.array([pw - d, ph])),
                    (np.array([0, ph - d]), np.array([pw, ph - d])), (np.array([d, 0]), np.array([d, ph]))][s]
        n = np.array([q[1] - p[1], p[0] - q[0]], float)
        n /= max(1e-9, float(np.linalg.norm(n)))
        lines.append((n, -float(n @ p)))
    return _order(np.array([_meet(lines[(i - 1) % 4], lines[i]) for i in range(4)]))


def _band_cells(lab, lin, rows, tau, nk=16):
    """Blocks of a side's strip (rows given, ~2.5% of the depth each, by nk pieces along the whole side) that are
    smooth, light, near-neutral and of the material's usual colour: [(row array, k0, k1, clipped)], and how many
    rows are clipped white. A clipped block (white paper in strong light) still says the light there is at least
    that bright: it is kept, marked, as a lower bound."""
    if len(rows) < 2:
        return [], 0
    n, depth = lab.shape[1], lab.shape[0]
    top = np.median(lin[rows], axis=1).max(1)
    clipped = int((top >= 0.98).sum())
    if (top < 0.98).sum() < 2:
        return [], clipped
    ab0 = np.median(lab[rows[top < 0.98], int(0.1 * n):int(0.9 * n), 1:].reshape(-1, 2), axis=0)
    bd = max(2, int(round(0.025 * depth)))
    bins = [rows[(rows // bd) == b] for b in np.unique(rows // bd)]
    ks = np.linspace(int(0.02 * n), int(math.ceil(0.98 * n)), nk + 1).astype(int)
    out = []
    for rr in bins:
        if len(rr) < 2:
            continue
        for a, b in zip(ks[:-1], ks[1:]):
            blk = lab[rr, a:b].reshape(-1, 3)
            med = np.median(blk, axis=0)
            hot = float(np.median(lin[rr, a:b].reshape(-1, 3), axis=0).max()) >= 0.98
            tex = float(np.percentile(np.linalg.norm(blk - med, axis=1), 80))
            if hot and med[0] >= 90 and tex <= tau:
                out.append((rr, a, b, True))
            elif tex <= tau and med[0] >= 62 and math.hypot(med[1], med[2]) <= 40 and \
                    math.hypot(med[1] - ab0[0], med[2] - ab0[1]) <= 8 and lin[rr, a:b].max() < 0.995:
                out.append((rr, a, b, False))
    return out, clipped


def _band_evidence(bands):
    """Groups of sample points (detection px) on light, neutral band material, blocks along and across each side:
    (side, points)."""
    cells = []
    for s, info in enumerate(bands["sides"]):
        for rr, a, b, hot in info["cells"]:
            dd, kk = np.meshgrid(rr, np.arange(a, b), indexing="ij")
            x, y = bands["to_xy"][s](dd, kk)
            cells.append((s, _apply(bands["H"], np.c_[np.ravel(x) + 0.5, np.ravel(y) + 0.5]), hot))
    return cells


# ---------------------------------------------------------------- evidence, fields, gains

def _cells_from(img_lin, pts_list, minpx=6):
    """Median linear colour and centre of each group of sample points (img px), and whether it is clipped."""
    out_xy, out_rgb, out_side, out_clip = [], [], [], []
    for side, p, hot in pts_list:
        if len(p) < minpx:
            continue
        col = _sample(img_lin, p[:, 0], p[:, 1])
        out_xy.append(p.mean(0))
        out_rgb.append(np.median(col, axis=0))
        out_side.append(side)
        out_clip.append(hot)
    if not out_xy:
        return None
    return {"xy": np.array(out_xy), "rgb": np.array(out_rgb), "side": np.array(out_side),
            "clip": np.array(out_clip, bool)}


def _surround_cells(small_lin, mag, quad, cell=10):
    """Cells of plain wall or table round the work: low texture, one dominant near-uniform material."""
    h, w = mag.shape
    q = np.asarray(quad, float)
    size = math.sqrt(_area(q))
    inside = io.poly_mask((h, w), q)
    dist = ndi.distance_transform_edt(~inside)
    ring = (dist > 0.03 * size) & (dist < 0.4 * size)
    calm = ndi.gaussian_filter(mag, 1.5) < 0.02
    ny, nx = h // cell, w // cell
    if ny < 2 or nx < 2:
        return None
    blk = lambda a: a[:ny * cell, :nx * cell].reshape(ny, cell, nx, cell).swapaxes(1, 2).reshape(ny, nx, -1)
    rr, cc = blk(ring), blk(calm)
    ok = (rr.mean(-1) > 0.95) & (cc.mean(-1) > 0.85)
    if ok.sum() < 12:
        return None
    lin = small_lin[:ny * cell, :nx * cell].reshape(ny, cell, nx, cell, 3).swapaxes(1, 2).reshape(ny, nx, -1, 3)
    rgb = np.median(lin[ok], axis=1)
    yy, xx = np.mgrid[0:ny, 0:nx]
    xy = np.c_[(xx[ok] + 0.5) * cell, (yy[ok] + 0.5) * cell]
    good = rgb.min(1) > 0.01
    rgb, xy = rgb[good], xy[good]
    if len(rgb) < 12:
        return None
    lc = np.log(np.maximum(rgb, 1e-4))
    chrom = np.c_[lc[:, 0] - lc[:, 1], lc[:, 2] - lc[:, 1]]
    centre = np.median(chrom, axis=0)
    same = np.linalg.norm(chrom - centre, axis=1) < 0.07
    return {"xy": xy[same], "rgb": rgb[same], "side": _facing(q, xy)[same], "share": float(same.mean()),
            "n_all": int(len(rgb)), "clip": np.zeros(int(same.sum()), bool)}


def _facing(q, xy):
    """Which side of quad q (0 top, 1 right, 2 bottom, 3 left) each point lies nearest to."""
    d = []
    for i in range(4):
        a, b = q[i], q[(i + 1) % 4]
        e = (b - a) / max(1e-9, float(np.linalg.norm(b - a)))
        t = np.clip((xy - a) @ e, 0, np.linalg.norm(b - a))
        d.append(np.linalg.norm(xy - (a + t[:, None] * e), axis=1))
    return np.argmin(np.array(d), axis=0)


def _poly(uv, deg):
    u, v = uv[:, 0], uv[:, 1]
    return np.stack([u ** i * v ** j for i in range(deg + 1) for j in range(deg + 1 - i)], -1)


def _robust_lstsq(A, y, iters=10):
    """Least squares with Tukey weights: coefficients and the robust residual scale."""
    beta = np.linalg.lstsq(A, y, rcond=None)[0]
    s = 0.01
    for _ in range(iters):
        r = y - A @ beta
        s = max(0.004, 1.4826 * float(np.median(np.abs(r - np.median(r)))))
        u = r / (4.685 * s)
        w = np.where(np.abs(u) < 1, (1 - u * u) ** 2, 0.0)
        if (w > 0).sum() < A.shape[1] + 3:
            break
        sw = np.sqrt(w)
        beta = np.linalg.lstsq(A * sw[:, None], y * sw, rcond=None)[0]
    return beta, s


def _tps_kernel(a, b):
    d2 = ((a[:, None, :] - b[None, :, :]) ** 2).sum(-1)
    return 0.5 * d2 * np.log(np.maximum(d2, 1e-20))           # r^2 log r


def _tps(uv, y, lam=0.05, most=300):
    """Thin-plate smoothing spline through (uv, y), at most `most` centres (solved directly: small systems)."""
    k = max(1, int(math.ceil(len(uv) / float(most))))
    c, yc = uv[::k], y[::k]
    n = len(c)
    A = np.zeros((n + 3, n + 3))
    A[:n, :n] = _tps_kernel(c, c) + lam * np.eye(n)
    A[:n, n:] = np.c_[np.ones(n), c]
    A[n:, :n] = A[:n, n:].T
    sol = np.linalg.solve(A, np.r_[yc, np.zeros(3)])
    w, a = sol[:n], sol[n:]

    def f(q):
        q = np.asarray(q, float)
        out = np.empty(len(q))
        for i in range(0, len(q), 4096):          # bounded memory for large queries
            qq = q[i:i + 4096]
            out[i:i + 4096] = _tps_kernel(qq, c) @ w + np.c_[np.ones(len(qq)), qq] @ a
        return out
    return f


def _nn_noise(uv, r):
    """Noise of residuals r measured between nearest neighbours: what no smooth model can explain."""
    from scipy.spatial import cKDTree
    if len(uv) < 8:
        return float(1.4826 * np.median(np.abs(r - np.median(r))))
    _, j = cKDTree(uv).query(uv, k=2)
    return float(1.4826 * np.median(np.abs(r - r[j[:, 1]])) / math.sqrt(2))


SPLINE_LAM = 0.3       # smoothing of the spline on what the cubic leaves (uv spans about -1..1)
SPLINE_GATE = 1.6      # ... used only when the cubic leaves this many times the neighbour-to-neighbour noise
SPLINE_ALL = 0.04      # ... through every cell only if it passes 95% of them this closely (log light; the benchmark's
                       # soft shadows leave 0.02, its hard ones and a second surface beside the work 0.08 and more)


def _light_field(uv, logy, side, top=3, low=None):
    """A smooth model of log light fitted to evidence at uv (work rectangle coordinates, about -1..1 over the work):
    a robust cubic where the evidence surrounds the work, a quadratic with one side missing, a plane with two.
    Light on a wall or a sheet is a smooth function of the position on that plane (a lamp's falloff, a broad
    hotspot, vignetting), which a cubic fitted all round follows to about 1-3% over the work; when it leaves
    structure clearly above the noise between neighbouring cells (the soft edge of a shadow), a smoothing spline
    on its residuals follows that too. The robust fit sets aside what a cubic cannot follow, which may be blemishes or
    the whole of a soft shadow, so when that is more than a twentieth of the cells a cubic and spline through every
    cell is tried: blemishes and hard edges stay off it, the soft shadow does not. low: (uv, log light) of clipped
    evidence, where the light is at least that: added where the model falls short of it (censored data). Returns
    (predict(uv) -> log light, name, scatter, inliers over the unclipped evidence)."""
    beta, s = _robust_lstsq(_poly(uv, 2), logy)
    inl = np.abs(logy - _poly(uv, 2) @ beta) < max(3 * s, 0.015)        # paint marks, a thumb, a nail hole
    seen = len(set(side[inl].tolist()))
    deg = min(top, 3 if seen == 4 and inl.sum() >= 40 else 2 if seen >= 3 and inl.sum() >= 12 else 1)
    u, y = uv[inl], logy[inl]
    beta, s = _robust_lstsq(_poly(u, deg), y)
    if low is not None and len(low[0]):
        for _ in range(3):              # bring the fit up to where clipped paper shows the light at least that bright
            short = _poly(low[0], deg) @ beta < low[1]
            if not short.any():
                break
            beta, s = _robust_lstsq(_poly(np.r_[uv[inl], low[0][short]], deg), np.r_[logy[inl], low[1][short]])
    r = y - _poly(u, deg) @ beta
    keep = np.abs(r) < max(3 * s, 0.015)
    noise = _nn_noise(u[keep], r[keep])
    name = ("plane", "quadratic", "cubic")[deg - 1]
    spl = None
    if deg == 3 and keep.sum() >= 60 and s > max(SPLINE_GATE * noise, 0.006):
        spl = _tps(u[keep], r[keep], lam=SPLINE_LAM)
        r2 = r[keep] - spl(u[keep])
        s = max(0.004, 1.4826 * float(np.median(np.abs(r2 - np.median(r2)))))
        name = "cubic+spline"
    inl[np.where(inl)[0][~keep]] = False

    def pred(q):
        q = np.asarray(q, float).reshape(-1, 2)
        v = _poly(q, deg) @ beta
        return v + spl(q) if spl is not None else v

    if inl.mean() < 0.95 and top == 3 and len(set(side.tolist())) == 4 and len(uv) >= 60 and \
            not (low is not None and len(low[0])) and \
            (np.ptp(pred(uv[inl])) >= FIELD_MIN or (np.abs(logy - pred(uv)) > 0.1).mean() > 0.05):
        # (with even light otherwise, small steps are the material's own, such as the lit and shaded sides of a frame)
        b_all = np.linalg.lstsq(_poly(uv, 3), logy, rcond=None)[0]
        r = logy - _poly(uv, 3) @ b_all
        s_all = _tps(uv, r, lam=SPLINE_LAM)
        r = np.abs(r - s_all(uv))
        if np.percentile(r, 95) <= SPLINE_ALL:
            beta, spl, deg, name, s = b_all, s_all, 3, "cubic+spline", 1.4826 * float(np.median(r))
            inl = r < max(3 * s, 0.015)
    return pred, name, max(s, 0.004), inl


def _spread(v):
    v = np.asarray(v, float)
    return float((np.percentile(v, 95) - np.percentile(v, 5)) / max(1e-9, np.median(v)))


# ---------------------------------------------------------------- resampling

def _lerp_weights(pos, nodes, extent):
    """Linear interpolation weights (len(pos) x nodes) from nodes spread evenly over 0..extent to positions."""
    t = np.clip(np.asarray(pos, float) / float(extent) * (nodes - 1), 0, nodes - 1)
    i = np.minimum(np.floor(t).astype(int), nodes - 2)
    f = (t - i).astype(np.float32)
    M = np.zeros((len(t), nodes), np.float32)
    M[np.arange(len(t)), i] = 1 - f
    M[np.arange(len(t)), i + 1] = f
    return M


def _field_grid(field, size, n=41):
    """The light correction (the field's mean over the work / the field) on a grid of nodes spread over the output
    rectangle edge to edge, so the model is evaluated a few thousand times, not once per pixel of a 48 MP photo;
    the field is smooth, and bilinear interpolation between nodes is exact to well under 0.1%."""
    pred, mean = field
    Wo, Ho = size
    nx, ny = (n, max(9, int(round(n * Ho / Wo)))) if Wo >= Ho else (max(9, int(round(n * Wo / Ho))), n)
    half = 0.5 * max(Wo, Ho)
    gu, gv = np.meshgrid(np.linspace(-Wo / 2.0, Wo / 2.0, nx) / half, np.linspace(-Ho / 2.0, Ho / 2.0, ny) / half)
    return (mean / np.exp(pred(np.c_[gu.ravel(), gv.ravel()]))).reshape(ny, nx).astype(np.float32)


def _spline(plane, pool, chunk=512):
    """ndi.spline_filter(plane, order=3, output=float32, mode="mirror") in place of plane, a band of lines per thread:
    the filter runs along one axis and then the other, and no line depends on its neighbours."""
    h, w = plane.shape

    def down(x):
        plane[:, x:x + chunk] = ndi.spline_filter1d(plane[:, x:x + chunk], 3, 0, np.float32, "mirror")

    def across(y):
        plane[y:y + chunk] = ndi.spline_filter1d(plane[y:y + chunk], 3, 1, np.float32, "mirror")
    list(pool.map(down, range(0, w, chunk)))
    list(pool.map(across, range(0, h, chunk)))
    return plane


def _warp(plane, Hinv, size, k1, c, R, post=None, rows=128, offset=(0.0, 0.0), photo_size=None):
    """Resample linear RGB onto the output rectangle (size w, h) and return it as 8-bit sRGB, with the masks of the
    output px that fall inside the whole photo and of those that went past white. Hinv maps output px to undistorted
    input px.

    Interpolating cubic spline, clamped to the four nearest input pixels so no ringing halo appears; the output is
    sized so that nowhere is the input shrunk, so no prefilter is needed. plane(ch) gives one linear channel, a fresh
    float32 array: one at a time, so a large photo is never in memory whole as floats. post(chunk, y0, ch) gets each
    block of rows (output rows y0...) to apply the light and colour correction. Blocks run in threads (scipy releases
    the GIL). The planes may be a crop of the photo starting at offset."""
    Wo, Ho = size
    ox, oy = offset
    workers = max(1, min(8, os.cpu_count() or 1))
    out = np.empty((Ho, Wo, 3), np.uint8)
    valid = np.ones((Ho, Wo), bool)
    over = np.zeros((Ho, Wo), bool)
    us = np.arange(Wo, dtype=np.float64) + 0.5

    def block(y0):
        y1 = min(Ho, y0 + rows)
        vv, uu = np.meshgrid(np.arange(y0, y1, dtype=np.float64) + 0.5, us, indexing="ij")
        X = Hinv[0, 0] * uu + Hinv[0, 1] * vv + Hinv[0, 2]
        Y = Hinv[1, 0] * uu + Hinv[1, 1] * vv + Hinv[1, 2]
        Z = Hinv[2, 0] * uu + Hinv[2, 1] * vv + Hinv[2, 2]
        xs, ys = X / Z, Y / Z
        if k1:
            xs, ys = _distort(xs, ys, k1, c, R)
        if ch == 0:
            Wp, Hp = photo_size or (w0, h0)
            valid[y0:y1] = (xs > -0.5) & (xs < Wp + 0.5) & (ys > -0.5) & (ys < Hp + 0.5)
        ix, iy = xs - ox - 0.5, ys - oy - 0.5
        fx = np.clip(np.floor(ix).astype(np.int32), 0, w0 - 2)
        fy = np.clip(np.floor(iy).astype(np.int32), 0, h0 - 2)
        v = ndi.map_coordinates(coef, [iy.astype(np.float32), ix.astype(np.float32)], order=3, mode="mirror",
                                prefilter=False, output=np.float32)
        a, b = lin[fy, fx], lin[fy, fx + 1]
        cc, d = lin[fy + 1, fx], lin[fy + 1, fx + 1]
        v = np.clip(v, np.minimum(np.minimum(a, b), np.minimum(cc, d)), np.maximum(np.maximum(a, b), np.maximum(cc, d)))
        if post is not None:
            post(v, y0, ch)
        over[y0:y1] |= v > 1.0
        out[y0:y1, :, ch] = _to_srgb8(v)
    with ThreadPoolExecutor(workers) as pool:
        for ch in range(3):
            lin = plane(ch)
            h0, w0 = lin.shape
            coef = _spline(lin.copy(), pool)
            list(pool.map(block, range(0, Ho, rows)))
            del lin, coef
    return out, valid, over


# ---------------------------------------------------------------- checks

EDGE_PM, EDGE_PW = 50, 5
BLUR_FOCUS = 5.0       # working px (10-90% rise) of the work's boundary above which a photo is out of focus
BLUR_SHAKE = 4.0       # ... the width of the smeared sides that, at twice the others, means camera shake
BLUR_CRISP = 2.6       # ... and the crispest edges anywhere round the work must be at least this wide to agree
                       # (sharp synthetic photos: boundary 1.5-3.5, crispest 1.1-2.5; 3 px of blur: 7.7 and 2.9)


def _edge_widths(rgb, quad, scale):
    """How sharp the photo is round and inside the work, at working size (scale: working px per photo px): the
    10-90% rise of the sharpest edges, per edge direction (normals in 4 bins, 45 degrees apart), in working px;
    None for a direction with too few strong edges. A painting may be soft all over, but the work's own boundary,
    the wall, the frame and any crisp mark give sharp edges in a sharp photo; camera shake widens the edges across
    its direction only, defocus all of them."""
    q = np.asarray(quad, float)
    H, W = rgb.shape[:2]
    pad = 0.06 * max(np.ptp(q[:, 0]), np.ptp(q[:, 1]))
    x0, y0 = max(0, int(q[:, 0].min() - pad)), max(0, int(q[:, 1].min() - pad))
    x1, y1 = min(W, int(q[:, 0].max() + pad) + 1), min(H, int(q[:, 1].max() + pad) + 1)
    if x1 - x0 < 16 or y1 - y0 < 16:
        return [None] * 4
    s = min(1.0, scale)
    im = Image.fromarray(np.ascontiguousarray(rgb[y0:y1, x0:x1])).convert("L")
    if s < 1.0:
        im = im.resize((max(8, int(round((x1 - x0) * s))), max(8, int(round((y1 - y0) * s)))), Image.BOX)
    lum = np.asarray(im, np.float32) / 255.0
    g = ndi.gaussian_filter(lum, 0.7)
    gx, gy = ndi.sobel(g, 1) / 8.0, ndi.sobel(g, 0) / 8.0
    mag = np.hypot(gx, gy)
    th = np.arctan2(gy, gx) % np.pi
    h, w = mag.shape
    R = 14.0
    inner = np.zeros(mag.shape, bool)
    inner[int(R) + 1:h - int(R) - 1, int(R) + 1:w - int(R) - 1] = True
    region = io.poly_mask(mag.shape, (q - [x0, y0]) * [w / float(x1 - x0), h / float(y1 - y0)])
    region = ndi.distance_transform_edt(~region) <= max(2, 0.04 * max(h, w))
    cand = _thin(mag, th) & inner & region
    if cand.sum() < 50:
        return [None] * 4
    t = max(0.01, float(np.percentile(mag[cand], EDGE_PM)))
    ys, xs = np.nonzero(cand & (mag >= t))
    if len(ys) > 6000:
        k = np.random.default_rng(0).choice(len(ys), 6000, replace=False)
        ys, xs = ys[k], xs[k]
    nx_, ny_ = np.cos(th[ys, xs]), np.sin(th[ys, xs])
    ss = np.arange(-R, R + 0.01, 0.5)
    px, py = xs[:, None] + ss[None, :] * nx_[:, None], ys[:, None] + ss[None, :] * ny_[:, None]
    prof = ndi.map_coordinates(lum, [py.ravel(), px.ravel()], order=1, mode="nearest").reshape(px.shape)
    step_ = np.abs(prof[:, -8:].mean(1) - prof[:, :8].mean(1))
    widths = np.where(step_ > 0.04, _rise(prof, 0.5), np.nan)        # a real step of at least 4% of full scale
    b = (np.round(th[ys, xs] / (np.pi / 4)) % 4).astype(int)
    out = []
    for k in range(4):
        v = widths[(b == k) & np.isfinite(widths)]
        out.append(float(np.percentile(v, EDGE_PW)) if len(v) >= 40 else None)
    return out


def _glare(small, quad, sc):
    """Washed-out highlights inside the work, on the detection copy: clipped, colourless spots (every channel near
    white) clearly brighter than the paint around them, beyond the spot's own halo. A clipped region touching the
    work's border is a white paper margin or mat in strong light, not a reflection on the paint, and is left out.
    Returns (share of the work, boxes in photo px)."""
    q = np.asarray(quad, float) * sc
    h, w = small.shape[:2]
    x0, y0 = max(0, int(q[:, 0].min())), max(0, int(q[:, 1].min()))
    x1, y1 = min(w, int(math.ceil(q[:, 0].max()))), min(h, int(math.ceil(q[:, 1].max())))
    sub = small[y0:y1, x0:x1]
    if sub.shape[0] < 8 or sub.shape[1] < 8:
        return 0.0, []
    inside = io.poly_mask(sub.shape, q - [x0, y0])
    area = float(inside.sum())
    hot = (sub.min(-1) >= 0.94) & (sub.max(-1) >= 0.98) & inside
    if not hot.any() or area <= 0:
        return 0.0, []
    rim = inside & ~ndi.binary_erosion(inside, iterations=max(2, int(0.03 * math.sqrt(area))))
    lab, n = ndi.label(hot)
    sizes = ndi.sum(hot, lab, np.arange(1, n + 1))
    lum = io.luma(sub)
    boxes, total = [], 0.0
    for i in np.where(sizes >= max(12, 5e-4 * area))[0]:
        sl = ndi.find_objects((lab == i + 1).astype(np.int8))[0]
        blob = lab[sl] == i + 1
        bh, bw = blob.shape
        if (rim[sl] & blob).any() or sizes[i] < 0.35 * bh * bw or max(bh, bw) > 4 * min(bh, bw):
            continue            # touches the border, or a ring or strip (a white mat, a paper margin), not a spot
        r = math.sqrt(sizes[i] / math.pi)
        g = int(math.ceil(2.5 * r)) + 2
        ys0, ys1 = max(0, sl[0].start - g), min(sub.shape[0], sl[0].stop + g)
        xs0, xs1 = max(0, sl[1].start - g), min(sub.shape[1], sl[1].stop + g)
        m = np.zeros((ys1 - ys0, xs1 - xs0), bool)
        m[sl[0].start - ys0:sl[0].stop - ys0, sl[1].start - xs0:sl[1].stop - xs0] = blob
        dist = ndi.distance_transform_edt(~m)
        ring = (dist > max(2.0, 1.2 * r)) & (dist <= max(4.0, 2.5 * r)) & inside[ys0:ys1, xs0:xs1]
        if ring.sum() >= 8 and float(np.median(lum[ys0:ys1, xs0:xs1][ring])) < 0.8:
            total += sizes[i]
            boxes.append([(x0 + sl[1].start) / sc, (y0 + sl[0].start) / sc, (x0 + sl[1].stop) / sc,
                          (y0 + sl[0].stop) / sc])
    return total / area, boxes


# ---------------------------------------------------------------- review sheet

def _stops_colour(st):
    """Diverging colour for a change in stops: blue darkened, red brightened, white none."""
    t = np.clip(st / 1.0, -1, 1)[..., None]
    red, blue, white = np.array([0.85, 0.2, 0.15]), np.array([0.15, 0.35, 0.85]), np.array([1.0, 1.0, 1.0])
    return np.where(t > 0, white * (1 - t) + red * t, white * (1 + t) - blue * t)


def _review(path, photo, quads, evid, boxes, result, change, rep):
    """photo with the boundary drawn | corrected picture | where and how much light and colour changed."""
    Hh = 560

    def fit(a):
        s = Hh / float(a.shape[0])
        return _shrunk(a, (max(1, int(round(a.shape[1] * s))), Hh)), s
    p1, s1 = fit(photo)
    d = ImageDraw.Draw(p1)
    if evid is not None and len(evid):           # a sample of the evidence cells, so the photo stays visible
        for x, y in evid[::max(1, len(evid) // 300)] * s1:
            d.ellipse([x - 1.5, y - 1.5, x + 1.5, y + 1.5], fill=(60, 220, 90))
    for bx in boxes:
        d.rectangle([v * s1 for v in bx], outline=(255, 40, 40), width=2)
    for q, colr, wd in quads:
        pts = [tuple(v) for v in (np.asarray(q) * s1)]
        d.line(pts + pts[:1], fill=colr, width=wd)
    if quads:
        for name, (x, y) in zip(("TL", "TR", "BR", "BL"), np.asarray(quads[-1][0]) * s1):
            io.label(d, (x + 4, y + 4), name, size=12, bg=(200, 0, 200))
    panels = [(p1, "photo: boundary %s" % (rep["quad"]["source"] or "-"))]
    if result is not None:
        p2, _ = fit(result)
        panels.append((p2, "result %dx%d" % tuple(rep["size_out"])))
        g = io.luma(np.asarray(p2, np.float32) / 255.0)[..., None] * 0.5 + 0.25
        if change is not None:
            ch = np.asarray(Image.fromarray(change.astype(np.float32)).resize(p2.size, Image.BILINEAR))
            col = _stops_colour(ch)
            k = np.clip(np.abs(ch) / 0.15, 0, 1)[..., None] * 0.8
            m = g * (1 - k) + col * k
        else:
            m = np.repeat(g, 3, axis=2)
        p3 = Image.fromarray(io.to_u8(m))
        d3 = ImageDraw.Draw(p3)
        li, co = rep["light"], rep["color"]
        lines = ["light: " + ("%s, variation %.0f%% -> %.0f%%" % (li["reference"], 100 * li["variation_before"],
                                                                   100 * li["variation_after"])
                              if li["applied"] else "unchanged (%s)" % (li.get("why") or "no neutral evidence")),
                 "colour: " + ("R x%.2f  G x%.2f  B x%.2f (%s)" % (tuple(co["gains"]) + (co["reference"],))
                               if co["applied"] else "unchanged (%s)" % (co.get("why") or "no neutral evidence"))]
        if rep.get("exposure"):
            lines.append("exposure x%.2f: %s reference to paper white" % (rep["exposure"], li["reference"]))
        per = max(20, int(p3.size[0] / 7.2))          # characters per line at this label size
        wrapped = []
        for t in lines:
            while len(t) > per:
                cut = t.rfind(" ", 0, per)
                cut = cut if cut > per // 2 else per
                wrapped.append(t[:cut])
                t = "   " + t[cut:].lstrip()
            wrapped.append(t)
        for i, t in enumerate(wrapped):
            io.label(d3, (6, Hh - 20 * (len(wrapped) - i) - 4), t, size=13)
        # legend: -1 .. +1 stop
        bar = _stops_colour(np.linspace(-1, 1, 160)[None, :].repeat(10, 0))
        p3.paste(Image.fromarray(io.to_u8(bar)), (8, 30))
        io.label(d3, (8, 44), "-1 stop", size=11)
        io.label(d3, (128, 44), "+1", size=11)
        panels.append((p3, "light change (blue darker, red brighter)"))
    gap = 8
    Wt = sum(p.size[0] for p, _ in panels) + gap * (len(panels) - 1)
    sheet = Image.new("RGB", (Wt, Hh), (255, 255, 255))
    x = 0
    for p, title in panels:
        sheet.paste(p, (x, 0))
        io.label(ImageDraw.Draw(sheet), (x + 6, 6), title, size=14)
        x += p.size[0] + gap
    if sheet.size[0] > 2400:
        sheet = sheet.resize((2400, int(round(Hh * 2400.0 / sheet.size[0]))), Image.LANCZOS)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    sheet.save(path, "JPEG", quality=88)


# ---------------------------------------------------------------- the command

def _r(v, n=3):
    return None if v is None else round(float(v), n)


def _parse_corners(text):
    try:
        pts = [[float(t) for t in p.split(",")] for p in text.replace(" ", "").split(";") if p]
    except ValueError:
        raise ValueError("--corners wants four points as \"x,y;x,y;x,y;x,y\"")
    if len(pts) != 4 or any(len(p) != 2 for p in pts):
        raise ValueError("--corners wants four points as \"x,y;x,y;x,y;x,y\"")
    q = _order(np.array(pts))
    if not _convex(q):
        raise ValueError("--corners do not make a convex quadrilateral")
    return q


def _plausible(q, min_area, W, H):
    """Whether q could be a rectangle as a phone sees it: big enough, corners between 35 and 145 degrees, opposite
    sides within 3x of each other."""
    if _area(q) < min_area * W * H or not _convex(q):
        return False
    for i in range(4):
        u, v = q[(i - 1) % 4] - q[i], q[(i + 1) % 4] - q[i]
        c = float(u @ v) / max(1e-9, float(np.linalg.norm(u) * np.linalg.norm(v)))
        if abs(c) > math.cos(math.radians(35)):
            return False
    s = _sides(q)
    return max(s[0], s[2]) <= 3 * min(s[0], s[2]) and max(s[1], s[3]) <= 3 * min(s[1], s[3])


def _whole_frame(cam, W, H):
    """Whether the picture is still the whole frame a camera recorded (camera data, no sign of a crop, one of the
    shapes cameras record). Hardly anybody frames a sheet exactly to the edges of a photo by hand, so a plain border
    all round such a photo is taken as wall or table round the work, not as the work's own paper margin."""
    shape = max(W, H) / float(min(W, H))
    return bool(cam["camera_photo"] and not cam["focal_note"] and
                any(abs(shape - r) <= 0.015 * r for r in (1.0, 4 / 3.0, 3 / 2.0, 16 / 9.0)))


def _square_on(q):
    """Every side within 1.5 degrees of horizontal or vertical: no perspective and no turn to undo. In a picture
    without camera data that is a shape painted inside a flat picture, or a flat scan with its paper margin."""
    e = np.roll(q, -1, 0) - q
    ang = np.degrees(np.arctan2(e[:, 1], e[:, 0])) % 90
    return bool(np.minimum(ang, 90 - ang).max() < 1.5)


def _continues(small, q):
    """Sides of q across which the picture seems to go on: alike in colour on both sides, with marks on both, as a
    painted line inside a painting is and the edge of a work against a plain wall, mat or table is not."""
    Hm = _hom([[0, 0], [1, 0], [1, 1], [0, 1]], q)
    h, w = small.shape[:2]
    lab = io.rgb_to_lab(small) * 100.0
    t = np.linspace(0.12, 0.88, 120)
    out = []
    for side, name in enumerate(("top", "right", "bottom", "left")):
        bands = []
        for ds in (np.linspace(-0.05, -0.012, 5), np.linspace(0.012, 0.05, 5)):      # outside, inside
            uv = [(tt, d) if side == 0 else (1 - d, tt) if side == 1 else (tt, 1 - d) if side == 2 else (d, tt)
                  for d in ds for tt in t]
            p = _apply(Hm, np.array(uv, float))
            if (p[:, 0] < 0).any() or (p[:, 0] >= w).any() or (p[:, 1] < 0).any() or (p[:, 1] >= h).any():
                break
            bands.append(_sample(lab, p[:, 0], p[:, 1]).reshape(len(ds), len(t), 3))
        if len(bands) < 2:
            continue
        tex = [float(np.median(_texture(b_))) for b_ in bands]
        diff = float(np.linalg.norm(np.median(bands[0].reshape(-1, 3), 0) - np.median(bands[1].reshape(-1, 3), 0)))
        if diff < 10.0 and max(tex) > 6.0 and min(tex) > 2.5:       # a plain wall or mat scores below 1.5
            out.append(name)
    return out


def _holes(sd):
    """Stretches of a side where its edge is not found, as fractions of its length from its start: at least 2% of
    the side and three times the spacing of the places looked at."""
    t = sd.get("tpos")
    if t is None or len(t) < 8:
        return []
    gap = np.diff(t)
    return [(float(t[i]), float(t[i + 1])) for i in np.where(gap > max(0.02, 3 * float(np.median(gap))))[0]]


def _wall_between(img, strip, clear):
    """Whether the strip between two parts of a find is the wall behind them. strip: its corners, the first two on
    one of the two sides of the find that have the hole, the others on the facing side, going round; clear: px to
    keep off an edge.

    Wall between two works goes on past their top and bottom lines: at either end of the strip, what lies just
    inside the line and what lies just outside it are one surface, side by side under the same light, so no step
    at all shows there (less than _side would take for an edge) and neither is rougher than the other. A light band
    painted across one canvas ends at the canvas's edge: however near the wall's colour, the wall beyond is another
    tone or another texture. A band of exactly the wall's colour cannot be told from wall. Judged at each end that
    has wall in the photo past it; at neither, nothing shows that it is wall."""
    s = np.asarray(strip, float)
    Hm = _hom([[0, 0], [1, 0], [1, 1], [0, 1]], s)
    wide = 0.5 * float(np.linalg.norm(s[1] - s[0]) + np.linalg.norm(s[2] - s[3]))
    long_ = 0.5 * float(np.linalg.norm(s[3] - s[0]) + np.linalg.norm(s[2] - s[1]))
    v = (clear + np.arange(0.5, 2.0 * clear)) / max(1e-9, long_)        # from clear to three times that off the line
    u = np.linspace(0.2, 0.8, int(np.clip(0.6 * wide, 8, 96)))          # off the parts and the cores of their shadows
    h, w = img.shape[:2]
    ends = 0
    for end in (0, 1):
        pair = []
        for vv in (v, -v):          # just inside the line, just outside it
            p = _apply(Hm, np.c_[np.tile(u, len(v)), np.repeat(1 - vv if end else vv, len(u))])
            if ((p > 1) & (p < (w - 1, h - 1))).all():
                pair.append(_sample(img, p[:, 0], p[:, 1]).reshape(len(v), len(u), 3))
        if len(pair) < 2:
            continue
        ends += 1
        step = np.median(pair[0].reshape(-1, 3), axis=0) - np.median(pair[1].reshape(-1, 3), axis=0)
        rough = [float(np.median(_texture(io.rgb_to_lab(a) * 100.0))) for a in pair]
        if float(np.linalg.norm(step)) >= EDGE_MIN or max(rough) > max(1.5, 2.0 * min(rough)):
            return False            # 1.5: what plain wall stays below (as in _continues)
    return ends > 0


def _works(rgb, find, win, judge, depth=0):
    """The separate works that one find spans, as they hang (from the left or the top), each refined and judged; []
    when it is one work.

    Works hung side by side at one height: their top edges are one line and their bottom edges another, so the quad
    round all of them holds on four sides and is the outermost. Its top and bottom then have a hole at the same place
    (the wall between two works), and from hole to hole run the two sides that face each other. A thumb on each side
    of a held sheet makes such holes too, but no edge runs between them; a light stripe painted from top to bottom of
    one canvas makes them with clean edges between, but is not the wall (_wall_between)."""
    q, sides = find["quad"], find["ref"]["sides"]
    for i in (0, 1):                # holes in top and bottom, then in right and left
        facing = [(a1, b1, a2, b2) for a1, b1 in _holes(sides[i]) for a2, b2 in _holes(sides[i + 2])
                  if min(b1, 1 - a2) - max(a1, 1 - b2) > 0.5 * min(b1 - a1, b2 - a2)]
        for a1, b1, a2, b2 in sorted(facing, key=lambda v: v[0] - v[1])[:3]:       # the widest first
            j = (i + 1) % 4
            go, back = q[j] - q[i], q[(i + 3) % 4] - q[i + 2]          # along the side, and along the one facing it
            p1, p2, p3, p4 = q[i] + a1 * go, q[i] + b1 * go, q[i + 2] + a2 * back, q[i + 2] + b2 * back
            if not _wall_between(rgb, [p1, p2, p3, p4], win):
                continue
            # each part's corners, and which of its sides is the new one, facing the other part
            parts = (([q[0], p1, p4, q[3]], 1), ([p2, q[1], q[2], p3], 3)) if i == 0 else \
                (([q[0], q[1], p1, p4], 2), ([p3, p2, q[2], q[3]], 0))
            found = []
            for corners, new in parts:
                ref = _refine(rgb, np.array(corners), win)
                part = {"quad": ref["quad"], "ref": ref, "source": find["source"]}
                judge(part)
                # its edges hold (even if it is too small to be taken for a work itself), and the side that faces
                # the other part is as clean a line as its other three: where a band of a painting has the colour
                # of the wall, the sides have holes too, but the band's border is a painted one
                if ref["support"] >= 0.5 and all(v is True for v in ref["corners"]):
                    off = [sd["resid"] for sd in ref["sides"]]
                    if off[new] <= max(0.4, 2.5 * float(np.median(off[:new] + off[new + 1:]))):
                        found.append(part)
            if len(found) == 2:
                return [w for part in found
                        for w in ((_works(rgb, part, win, judge, depth + 1) if depth < 2 else []) or [part])]
    return []


def _cut_off(best, cands, small, sc):
    """When best is only the inside of something that the photo cuts off: (that candidate, the names of the sides it
    runs out of the photo on, whether the band between the two is paper), else None.

    Such a sheet or frame shows three sides or two, and the rectangle inside it (the painted area, the picture) is
    then the outermost with four. The open boundary lies round it like a margin or a frame does: at an even, small
    distance on the sides it has, on its lines on the others (a table that runs out of the photo lies at no even
    distance round the sheet on it)."""
    q, size = best["quad"], math.sqrt(_area(best["quad"]))
    for c in cands:
        if not c.get("open") or c["area"] < 1.03 * best["area"] or not _inside(q, c["quad"], -0.01 * size):
            continue
        o = c["quad"]
        gap = np.array([np.abs(_off(o[i], o[(i + 1) % 4], q[[i, (i + 1) % 4]])) for i in range(4)]) / size
        away = [i for i in range(4) if gap[i].mean() > 0.01]        # gap: per side, at either end of it
        if not 2 <= len(away) <= 3 or gap[away].max() > min(0.2, 2.5 * gap[away].min()):
            continue
        t = np.linspace(0.15, 0.85, 40)[:, None]
        mid = np.concatenate([(o[i] + q[i]) / 2 + t * ((o[(i + 1) % 4] + q[(i + 1) % 4]) - (o[i] + q[i])) / 2
                              for i in away]) * sc
        L, a, b = np.median(io.rgb_to_lab(_sample(small, mid[:, :1], mid[:, 1:])), axis=(0, 1)) * 100
        return (c, [name for i, name in enumerate(("top", "right", "bottom", "left")) if i not in away],
                bool(L >= 62 and math.hypot(a, b) <= 40))           # light, near-neutral: as in _bands
    return None


def _sheet_round(small, quad, blurred=False):
    """When quad (detection px) is only the painted area of a sheet, or lies on it with some of its sides: (those
    sides, the quad with them moved out to where the sheet ends, the narrowest width of the margin in px, whether
    every side is accounted for), else None.

    A sheet's margin goes all round. Out from a side that lies on the painted area's edge comes plain paper, which
    ends a little further on at a straight step or where rough wall begins; a side on the sheet's own edge has the
    same paper just inside it. So the quad is such a part when every side has the band, outside it or inside, of one
    material and of even, small width (as in _cut_off). Wall is no such band: it ends on one side or two, at a
    neighbour or at the edge of a cast shadow, and the other sides then have no wall inside them. With fewer than
    three sides that have the band outside, each of them must have paint inside it: a white frame's shadow on a
    white wall is the frame's own material in less light. With three that have it outside and a fourth that has it
    on neither side, those three lie on the painted area and the fourth on something else (a line in rough wall):
    not accounted for.
    Where no end shows at all (a smeared photo, paper on a wall of its own colour) but two sides or three have a
    paper margin inside that ends at a straight step, and the others have paint inside and that paper outside, the
    margin is taken to be as wide there: a guess that the caller checks on the photo. In a blurred photo one such
    side is enough: the blur hides a faint edge, and the photo is to be taken again anyway."""
    q = np.asarray(quad, float)
    sd = _sides(q)
    aspect = (sd[0] + sd[2]) / max(1e-9, sd[1] + sd[3])
    pw = 560 if aspect >= 1 else max(80, int(round(560 * aspect)))
    ph = max(80, int(round(pw / aspect)))
    size = math.sqrt(pw * ph)
    lo, hi = max(4.0, 0.01 * size), 0.2 * size
    D = int(hi) + 6
    Hm = _hom([[0, 0], [pw, 0], [pw, ph], [0, ph]], q)
    h, w = small.shape[:2]
    to_xy = (lambda d, k: (k, d), lambda d, k: (pw - 1 - d, k), lambda d, k: (k, ph - 1 - d), lambda d, k: (d, k))

    def strip(x, y):
        p = _apply(Hm, np.c_[np.ravel(x) + 0.5, np.ravel(y) + 0.5])
        R = _sample(small, p[:, 0], p[:, 1]).reshape(np.shape(x) + (3,))
        return io.rgb_to_lab(R) * 100.0, _lin_f(R), ((p > 0) & (p < (w, h))).all(1).reshape(np.shape(x))
    yy, xx = np.mgrid[int(ph * 0.3):int(ph * 0.7):2, int(pw * 0.15):int(pw * 0.85):2]
    mid = strip(xx, yy)[0]
    tau = float(np.clip(0.4 * np.median(np.concatenate([_texture(mid), _texture(np.transpose(mid, (1, 0, 2)))])),
                        2.0, 5.0))                                  # as in _bands
    out, ins, near = [], [], []     # per side, the plain band outside and inside it: (linear colour, Lab colour,
    for s in range(4):              # width or None when it does not end, ends at a straight step); the colour
        n = (pw, ph)[s % 2]         # just inside it. All from 3 px off the side: its own edge, blurred or bowed
        dd, kk = np.mgrid[-D:D, int(0.15 * n):int(0.85 * n)]
        lab, lin, seen = strip(*to_xy[s](dd, kk))
        a, b = D - 3, D + 3
        for keep, rows, rl, ok in ((out, lab[a::-1], lin[a::-1], seen[a::-1]), (ins, lab[b:], lin[b:], seen[b:])):
            m = len(rows) if ok.all() else int(np.argmin(ok.all(1)))        # as far as the photo goes
            segs = _segments(rows[:m], tau)[0] if m >= 8 else []
            g = segs[0] if segs and segs[0][3] and segs[0][0] <= 3 else None
            keep.append(g and (np.median(rl[g[0]:g[1]].reshape(-1, 3), axis=0), g[2],
                               3 + (float(g[5][0] + g[5][1] * (rows.shape[1] - 1) / 2.0) if g[5] is not None else
                                    g[1] + 0.5) if g[1] < m - 3 else None, bool(g[4])))
        near.append(np.median(lin[b:b + max(4, int(lo))].reshape(-1, 3), axis=0))
    same = lambda a, b: _same_material(np.maximum(a, 1e-4), np.maximum(b, 1e-4))
    ends = [s for s in range(4) if out[s] and out[s][2] is not None and lo <= out[s][2] <= hi]
    if ends:
        paper = np.median([out[s][0] for s in ends], axis=0)
        ends = [s for s in ends if same(out[s][0], paper)]      # not a side with wall up to a neighbour outside it
        rest = [s for s in range(4) if s not in ends]
        whole = all(ins[s] and same(ins[s][0], paper) for s in rest)
        if not ends or not whole and len(ends) < 3 or len(ends) < 3 and any(same(near[s], paper) for s in ends):
            return None
        width = {s: out[s][2] for s in ends}
        even = list(width.values()) + [ins[s][2] for s in rest if ins[s] and ins[s][3] and ins[s][2] is not None]
        inner = ends
    else:
        edge = [s for s in range(4) if ins[s] and ins[s][3] and ins[s][2] is not None and lo <= ins[s][2] <= hi and
                _papery(ins[s][1], ins[s][0])]
        inner = [s for s in range(4) if s not in edge]
        if len(edge) < (1 if blurred else 2) or not inner:
            return None
        paper = np.median([ins[s][0] for s in edge], axis=0)
        if not all(same(ins[s][0], paper) for s in edge) or \
                not all(out[s] and same(out[s][0], paper) and not same(near[s], paper) for s in inner):
            return None
        even = [ins[s][2] for s in edge]
        width, whole = {s: float(np.median(even)) for s in inner}, True
    if max(even) > 2.5 * min(even):
        return None
    wd = [width.get(s, 0.0) for s in range(4)]
    box = np.array([[-wd[3], -wd[0]], [pw + wd[1], -wd[0]], [pw + wd[1], ph + wd[2]], [-wd[3], ph + wd[2]]])
    return inner, _apply(Hm, box), min(width.values()) * math.sqrt(_area(q) / (pw * ph)), whole


def _boundary(photo, rgb, small, sc, maps, corners, camera_photo=True):
    """Candidate boundaries, best first: (list, note about Vision)."""
    H, W = rgb.shape[:2]
    diag = math.hypot(W, H)
    if corners is not None:
        q = _parse_corners(corners) if isinstance(corners, str) else _order(np.array(corners, float))
        return [{"quad": q, "ref": _refine(rgb, q, max(4.0, 0.004 * diag)), "source": "given", "conf": 1.0,
                 "area": _area(q) / (W * H)}], None
    mag, ang, edges, thr = maps
    win = 2.0 / sc + 3.0
    vq, note = _vision_quads(photo, (W, H))
    coarse = _edge_maps(small, COARSE)
    quads = _edge_quads(small, mag, ang, edges, thr, coarse=coarse)
    jobs = [(e["quad"] / sc, win) for e in quads]
    jobs += [(v["quad"], max(6.0, 0.006 * diag)) for v in vq]
    with ThreadPoolExecutor(max(1, min(8, os.cpu_count() or 1))) as pool:
        refs = list(pool.map(lambda j: _refine(rgb, j[0], j[1]), jobs))
    ne = len(jobs) - len(vq)
    cands = [{"quad": ref["quad"], "ref": ref, "source": "edges", "coarse": e.get("coarse", False)}
             for e, ref in zip(quads, refs)]
    for v, ref in zip(vq, refs[ne:]):
        same = [c for c in cands if np.abs(c["quad"] - ref["quad"]).max() < 0.015 * diag]
        for c in same:
            c["vision"] = max(c.get("vision", 0.0), v["confidence"])
        if not same:
            cands.append({"quad": ref["quad"], "ref": ref, "source": "vision", "vision": v["confidence"]})
    min_area = 0.05 if camera_photo else 0.10
    full = np.array([[0, 0], [W, 0], [W, H], [0, H]], float)

    def judge(c):
        sup = c["ref"]["support"]
        res = [s["resid"] for s in c["ref"]["sides"] if s["resid"] is not None]
        straight = 1.0 if not res else float(np.clip(1.2 - max(res) / (0.0015 * diag + 0.5), 0, 1))
        # the weakest side decides, eased a little by strong others: a pale sky against a pale wall hides part of one
        # side of a work whose other three are plain to see. Only for one that fills a fair part of the photo: lines
        # inside a painting make small, half-supported quads by chance
        held = sup if sup < 0.45 or _area(c["quad"]) < 0.15 * W * H else 0.7 * sup + 0.3 * float(np.mean([s["support"] for s in c["ref"]["sides"]]))
        conf = float(np.clip((held - 0.3) / 0.5, 0, 1)) * straight
        if c.get("vision"):
            conf = max(conf, 0.5 * conf + 0.5 * c["vision"] * min(1.0, sup / 0.5))
            sups = sorted(s["support"] for s in c["ref"]["sides"])
            if camera_photo and c["vision"] >= 0.8 and sups[1] >= 0.8 and sups[0] < 0.5 and straight > 0.8:
                # three sides hold; Vision placed the fourth where the photo shows no edge (glare, a background
                # as light as the paper): usable, but say so
                conf = max(conf, 0.55)
                c["blind_side"] = ("top", "right", "bottom", "left")[int(np.argmin([s["support"]
                                                                                    for s in c["ref"]["sides"]]))]
        # a corner no edge reaches is where the lines of two objects cross (a painting's top edge running on to
        # its neighbour's side), not a corner of one
        real, whole_edges = c["ref"]["corners"], conf
        conf *= 0.7 ** real.count(False)
        if real.count(True) < 3:
            # one corner may be out of sight (cut off by the photo); with two unseen or made up, the side between
            # them is no side of the work: it runs past the photo there, or is a line inside it
            c["open"] = conf >= MIN_CONF and (None in real or not _inside(c["quad"], full, _rim(W, H))) or \
                whole_edges >= MIN_CONF and c["ref"]["open"]
            conf = min(conf, 0.49)
        if not _plausible(c["quad"], min_area, W, H):
            conf = 0.0
        c["conf"] = conf
        c["area"] = _area(c["quad"]) / (W * H)
        c["score"] = conf * max(c["area"], 1e-6) ** 0.3
        ends = [e for s in c["ref"]["sides"] for e in (s.get("ends") or []) if e is not None]
        c["reach"] = min(ends) if len(ends) >= 6 else 0.0
    for c in cands:
        judge(c)
    # The lens is one for the whole photo: where the sides of the surest find bow, every other side bows with them,
    # and a faint one (a sheet's edge on rough plaster) is then found only along its bow. So the search is run once
    # more with that bend taken out, and what it finds is judged like the rest.
    sure = [c for c in cands if c["conf"] >= MIN_CONF]
    if sure:
        lead = max(sure, key=lambda c: c["conf"])
        k, sb, sa = _lens_fit([sd["pts"] for sd in lead["ref"]["sides"] if sd["support"] >= 0.5], (W / 2.0, H / 2.0),
                              diag / 2.0)
        if abs(k) >= 0.03 and _bent(k, sb, sa, (W, H)):
            more = _edge_quads(small, mag, ang, edges, thr, k=k, coarse=coarse)
            seen = [j[0] for j in jobs] + [c["quad"] for c in cands]
            # the outermost is taken in the end, so nothing smaller than the surest is of use
            more = [e for e in more if _area(e["quad"] / sc) >= 0.97 * _area(lead["quad"]) and
                    not any(np.abs(e["quad"] / sc - s).max() < 0.003 * diag for s in seen)]
            with ThreadPoolExecutor(max(1, min(8, os.cpu_count() or 1))) as pool:
                refs = list(pool.map(lambda e: _refine(rgb, e["quad"] / sc, win), more))
            for e, ref in zip(more, refs):
                if not any(np.abs(ref["quad"] - c["quad"]).max() < 0.002 * diag for c in cands):
                    cands.append({"quad": ref["quad"], "ref": ref, "source": "edges",
                                  "coarse": e.get("coarse", False)})
                    judge(cands[-1])

    cands.sort(key=lambda c: -c["score"])
    # Lines of nested rectangles (frame, mat, painting) combine into many well-supported quads, some mixing an
    # inner side with an outer one. The outermost credible one is the object; the bands inside it are read later.
    # Lines of neighbouring objects combine too (a painting's top and bottom edges running on to its neighbour's
    # side): such a quad has a side whose edge stops well short of a corner, and gives way to quads whose edges
    # reach every corner.
    good = [c for c in cands if c["conf"] >= MIN_CONF]
    if good:
        top = max(c["conf"] for c in good)
        pool = [c for c in good if c["conf"] >= 0.75 * top]
        if any(c["reach"] >= 0.6 for c in pool):
            pool = [c for c in pool if c["reach"] >= 0.6]
        # The coarse look is for sides the fine one cannot see. A find that needed it, with every corner within its
        # reach (three times its scale) of a find the fine look made alone, shows no other side than that one has:
        # just outside a sharp edge the coarse look takes the place where its cast shadow fades out for an edge
        # too, and the outermost would then be the sheet with a strip of its shadow.
        sharp = [c for c in pool if not c.get("coarse")]
        pool = [c for c in pool if not c.get("coarse") or
                not any(np.abs(c["quad"] - f["quad"]).max() < 3 * COARSE / sc for f in sharp)]
        best = max(pool, key=lambda c: c["area"])
        rest = [c for c in cands if c is not best]
        works = _works(rgb, best, win, judge)
        if works:
            # the largest is taken when it is clearly the largest (on the wall: in the photo the nearer one looks
            # larger); otherwise nothing can tell which one is meant (or whether they are one work with a band of
            # the wall's colour across it), and they stay together: the find goes on as one work would
            wall = _hom(best["quad"], [[0, 0], [1, 0], [1, 1], [0, 1]])
            size = [_area(_apply(wall, c["quad"])) for c in works]
            most = int(np.argmax(size))
            rest = [c for c in rest if all(np.abs(c["quad"] - w["quad"]).max() >= 0.003 * diag for w in works)]
            if works[most]["conf"] >= MIN_CONF and size[most] >= 1.4 * sorted(size)[-2]:
                works.insert(0, works.pop(most))
                works[0]["beside"] = len(works)
                return works + [best] + rest, note      # with the find itself, should it be one work after all
        cut = _cut_off(best, rest, small, sc)
        # blurred, by the find's own sides as the warnings judge them: out of focus, or smeared in one direction
        sw = [v for v in _side_widths(rgb, best["ref"]["sides"], min(1.0, WORK / float(max(W, H)))) if v is not None]
        soft = len(sw) >= 3 and (min(sw) >= BLUR_FOCUS or max(sw) >= max(BLUR_SHAKE, 2.0 * min(sw)))
        part = first = None if cut else _sheet_round(small, best["quad"] * sc, soft)
        if part and not part[3]:
            # three sides on a painted area's edge and the fourth on something else: a find that shares those three
            # may have the fourth on the sheet's edge, and then shows the sheet
            lines, close = [best["quad"][[s, (s + 1) % 4]] for s in part[0]], 0.5 * part[2] / sc
            shares = [c for c in rest if c["conf"] >= MIN_CONF and
                      all(np.abs(_off(ab[0], ab[1], c["quad"][[s, (s + 1) % 4]])).max() < close
                          for s, ab in zip(part[0], lines))]
            for c in sorted(shares, key=lambda c: -c["area"])[:3]:
                again = _sheet_round(small, c["quad"] * sc, soft)
                if again and again[3]:
                    part = again
                    break
        if part:
            # best is the painted area of a sheet, or lies on it with some sides, and the sheet is the work: a find
            # on its outline (dropped above because its faint edges do not reach its corners), else that outline
            # refined and judged like any find. When neither holds, nothing shows where the work ends.
            q2, close = part[1] / sc, 0.5 * part[2] / sc
            sheet = [c for c in rest if np.abs(c["quad"] - q2).max() < close]
            if not any(c["conf"] >= MIN_CONF for c in sheet):
                ref = _refine(rgb, q2, win)
                sheet.append({"quad": ref["quad"], "ref": ref, "source": best["source"]})
                judge(sheet[-1])
            sheet = max(sheet, key=lambda c: c["conf"])
            rest = [best] + [c for c in rest if c is not sheet]
            if not part[3] or sheet["conf"] < MIN_CONF:
                sheet["conf"] = min(sheet["conf"], 0.49)
                sheet["margin"] = [("top", "right", "bottom", "left")[s] for s in first[0]]
                return [sheet] + rest, note
            best, cut = sheet, _cut_off(sheet, rest, small, sc)
        cands = [best] + rest
        if cut and cut[2]:
            # a sheet's paper margin is part of the work, so the work itself is cut off
            cut[0]["cut_off"] = cut[1]
            cands = [cut[0], best] + [c for c in rest if c is not cut[0]]
        elif cut:
            best["frame_cut"] = cut[1]      # a frame goes anyway: the picture inside it is all there
        if works and not cands[0].get("cut_off"):
            cands[0]["several"] = len(works)            # kept together; the single ones come next
            cands = cands[:1] + works + cands[1:]
    return cands, note


def _evidence(bands, small_lin, sur, sc):
    """Neutral evidence as cells (input px, median linear colour, side faced): paper margin or mat inside the work
    first, else plain wall or table round it (sur, from _surround_cells). Returns (cells, kind, witness): with a
    margin or mat, the wall or table is kept as a second, independent witness of the same light."""
    if sur is not None:
        sur = dict(sur, xy=sur["xy"] / sc)
    cells = _cells_from(small_lin, _band_evidence(bands))
    if cells is not None and len(set(cells["side"].tolist())) >= 3:
        cells["xy"] = cells["xy"] / sc
        cells["clipped_sides"] = {s for s, info in enumerate(bands["sides"]) if info.get("clipped_rows", 0) >= 2}
        cells["mat"] = any(info.get("mat") and info["cells"] for info in bands["sides"])
        return cells, "margin", sur
    if sur is not None:
        return sur, "surround", None
    return None, "none", None


def _witness(wit):
    """The plain wall or table round the work as a second witness, when the evidence is a margin or mat: it stands
    under the same light, so a gradient, a cast or a whiteness that it does not share is the reference's own (a
    pale painting's edge taken for a margin, a cream or grey mat, a light wood frame). Returns (predict(uv) -> log
    light, sides it was seen on, colour with the light divided out), or None when it is not one evenly lit surface.
    The light is only known where the wall shows: ask predict about no other side."""
    if wit is None or len(wit["uv"]) < 24:
        return None
    Y = wit["rgb"] @ LUM.astype(np.float64)
    k = Y > 0.003
    uv, Y, rgb, side = wit["uv"][k], Y[k], wit["rgb"][k], wit["side"][k]
    if len(Y) < 24:
        return None
    pred, _, s_res, inl = _light_field(uv, np.log(Y), side)
    seen = [s for s in range(4) if (side[inl] == s).sum() >= 4]
    # (planks, tiles, things on the wall or a shadow across it: medians still hold, but not cell by cell)
    if s_res > 0.05 or len(seen) < 3 or (np.abs(np.log(Y) - pred(uv)) > 0.1).mean() > 0.05:
        return None
    return pred, seen, np.median(rgb[inl] / np.exp(pred(uv[inl]))[:, None], axis=0)


def _astray(uv, dev, side, reach):
    """How much of the evidence a hard shadow across the work (or a patch of sun) leaves off the smooth field: the
    share of cells more than 10% off (dev: log light minus the field). The robust fit sets such cells aside, which
    is right for a thumb's shade or a pencil mark, and for other things that lie along the work: a sheet's margin
    outside a boundary drawn too tight, the frame's cast shadow, another surface below it. A shadow that crosses the
    work differs from all of those: it shows on at least two sides, and near the work as well as further off, so the
    smaller of the two shares counts. reach: half the work's width and height in the coordinates uv."""
    off = np.abs(dev) > 0.1
    beside = np.where(side % 2 == 0, np.abs(uv[:, 0]) <= reach[0], np.abs(uv[:, 1]) <= reach[1])
    if sum(off[beside & (side == s)].mean() > 0.1 for s in range(4) if (beside & (side == s)).any()) < 2:
        return 0.0
    away = np.maximum(np.abs(uv[:, 0]) - reach[0], np.abs(uv[:, 1]) - reach[1])
    far = np.zeros(len(uv), bool)
    for s in range(4):
        k = side == s
        if k.any():
            far[k] = away[k] > np.median(away[k])
    return float(min(off[far].mean(), off[~far].mean())) if far.any() else float(off.mean())


def _light_colour(evid, kind, grid_uv, light, color, strict, camera_photo, warn, wit=None, paint=None):
    """Decide the light field, colour gains and exposure from the evidence (positions uv in work rectangle
    coordinates; grid_uv covers the work). wit: the wall or table round a margin or mat, a second witness (see
    _witness). paint(field): linear colours sampled over the painting (no glare), the light divided out. Returns
    (field, gains, exposure, light report, colour report); field is (predict(uv) -> log light, its mean over the
    work) or None."""
    LUM64 = LUM.astype(np.float64)
    wit = _witness(wit) if kind == "margin" else None
    what = "mat" if evid.get("mat") else "paper margin"
    Y = evid["rgb"] @ LUM64
    hot = evid["clip"] & (Y > 0.003)
    low = (evid["uv"][hot], np.log(Y[hot]))               # clipped paper: the light is at least this bright there
    ok = (Y > 0.003) & ~evid["clip"]
    xy, Y, rgb, side = evid["uv"][ok], Y[ok], evid["rgb"][ok], evid["side"][ok]
    lrep = {"applied": False, "reference": kind, "variation_before": None, "variation_after": None}
    crep = {"applied": False, "reference": kind, "gains": [1.0, 1.0, 1.0], "cast_before": None, "cast_after": None}
    if len(Y) < 8:
        lrep["why"] = crep["why"] = "too little evidence"
        return None, None, None, lrep, crep
    sides_seen = set(side.tolist())
    pred, model, s_res, inl = _light_field(xy, np.log(Y), side, low=low)
    fw = np.exp(pred(grid_uv))
    missing = set(range(4)) - sides_seen
    if missing and model != "plane":
        # one side has no evidence: a quadratic may invent a dome or a pit there; keep it only while it stays
        # within the light actually seen round the work (brighter is allowed where that side's mat is clipped
        # white, so the light there is known to be strongest), else fall back to a plane
        fe0 = np.exp(pred(xy))
        bright_ok = missing <= set(evid.get("clipped_sides", ()))
        if (fw.max() > 1.1 * fe0.max() and not bright_ok) or fw.min() < fe0.min() / 1.1:
            pred, model, s_res, inl = _light_field(xy, np.log(Y), side, top=1, low=low)
            fw = np.exp(pred(grid_uv))
    fe = np.exp(pred(xy))
    dev = np.log(Y / fe)
    astray = _astray(xy, dev - np.median(dev[inl]), side, np.abs(grid_uv).max(0) / 0.96)
    rng = float((fw.max() - fw.min()) / fw.mean())
    cov = len(set(side[inl].tolist()))
    vb = _spread(Y[inl])
    lrep.update(variation_before=_r(vb), variation_after=_r(vb), field_range=_r(rng), noise=_r(s_res, 4),
                sides=cov, model=model)
    field = None
    need = (2 if strict else 1) * FIELD_MIN
    if s_res > 0.05 or (strict and cov < 4):
        # not one even material under smooth light (a wall with things on it, a lamp's hot spot, a shadow edge, a
        # small work on a big wall): nothing to measure light or colour against
        lrep["why"] = crep["why"] = ("the evidence is not one even surface (scatter %.0f%%)" % (100 * s_res)
                                     if s_res > 0.05 else "no paper margin on all four sides")
        if s_res > 0.05 and not strict:
            warn("the %s round the work is not evenly lit or not one material (scatter %.0f%%: a shadow edge, a "
                 "lamp's spot, things on the wall?), so light and colour were left as photographed. Reshoot in "
                 "even, indirect light" % ("margin or mat" if kind == "margin" else "wall or table", 100 * s_res))
        return None, None, None, lrep, crep
    apart = rel = None
    if wit is not None:                    # how the wall compares, beside the sides of the work where it shows
        by = np.isin(side[inl], wit[1])
        if by.sum() < 8:
            wit = None
        else:
            wall = np.exp(wit[0](xy[inl][by]))
            apart, rel = _spread(fe[inl][by] / wall), float(np.median(wall / Y[inl][by]))
    if light == "off":
        lrep["why"] = "--light off"
    elif cov < 3:
        lrep["why"] = "evidence on only %d side(s) of the work" % cov
    elif astray > 0.05:
        # more than blemishes: the shadow's cells dropped out as outliers, and the rest would get a dome of light
        # that was never there
        lrep["why"] = "a smooth correction cannot follow this light (%.0f%% of the %s is more than 10%% off it)" % (
            100 * astray, "margin or mat" if kind == "margin" else "wall or table")
        warn("a shadow or a patch of light with a hard edge lies across the work (%.0f%% of the %s round it is "
             "clearly darker or lighter than the rest); a smooth correction cannot remove it, so the light was left "
             "as photographed. Reshoot in even, indirect light with nothing casting a shadow"
             % (100 * astray, "margin or mat" if kind == "margin" else "wall or table"))
    elif rng < need or rng < (6 if strict else 5) * s_res:
        lrep["why"] = "already even (%.0f%% across the work, noise %.1f%%)" % (100 * rng, 100 * s_res)
    elif fw.max() / fw.min() > 4.0:
        lrep["why"] = "too uneven for a smooth correction (x%.1f)" % (fw.max() / fw.min())
        warn("the light across the work changes more than fourfold (a hard shadow or mixed light?); it was left "
             "as photographed. Reshoot in even, indirect light, with no lamp close by and no shadow across it")
    elif _spread(Y[inl] / fe[inl]) > 0.15:
        # a smooth field leaves too much: a hard shadow edge or a narrow hot spot it cannot follow; dividing by
        # it would trade the shadow for gradients the painting never had
        lrep["why"] = "a smooth correction cannot follow this light (%.0f%% left on the evidence)" % (
            100 * _spread(Y[inl] / fe[inl]))
        warn("the light has a hard edge or a hot spot (a shadow across the work, a lamp close by) that a smooth "
             "correction cannot follow, so it was left as photographed. Reshoot in even, indirect light with "
             "nothing casting a shadow")
    elif wit is not None and apart > max(2 * FIELD_MIN, 0.5 * _spread(fe[inl][by])):
        # the wall right beside it does not show this light: then it is not light but the work's own tones (a pale
        # painting whose edge passes for a margin), and dividing it out would flatten the painting
        lrep["why"] = crep["why"] = (
            "the wall or table round the work does not show the light the %s shows (%.0f%% apart): it may be the "
            "work's own tones" % (what, 100 * apart))
        warn("the %s varies by %.0f%% but the wall or table round the work does not vary with it, so this was "
             "taken as the work's own tones, not as uneven light, and left. If the light on the work really is "
             "uneven (something shading only the work), reshoot in even, indirect light" % (what, 100 * rng))
        lrep["own_tones"] = True           # no margin after all: the caller measures against the wall alone
        return None, None, None, lrep, crep
    else:
        field = (pred, float(fw.mean()))
        lrep.update(applied=True, variation_after=_r(_spread(Y[inl] / fe[inl])))
        lift = float(fw.mean() / fw.min())
        if lift > 2.0:
            warn("the darkest part of the work was lifted %.1f stops to even the light, so its noise shows more. "
                 "Even, indirect light gives a cleaner photo" % math.log2(lift))
    # colour: the evidence with its light divided out
    norm = rgb[inl] / fe[inl][:, None]
    ref = np.median(norm, axis=0)
    lc = np.log(np.maximum(ref, 1e-6))
    cast = np.array([lc[0] - lc[1], lc[2] - lc[1]])
    along = float(cast @ WARM)
    perp = float(cast @ np.array([-WARM[1], WARM[0]]))
    unit = lambda c: c / max(1e-9, float(c @ LUM64)) * 0.5
    cb = _chroma(unit(ref))
    crep.update(cast_before=_r(cb, 1), cast_after=_r(cb, 1), warm_cool=_r(along), tint=_r(perp))
    gains = None
    # Lamps can be very warm (2700 K under a 3500 K balance), shade only mildly cool, so a strongly cool reference
    # is more likely blue paint than blue light; walls are a little less trusted than paper for chroma.
    warm_cap, cool_cap, chroma_cap = (1.0, 0.5, 50) if kind == "margin" else (1.0, 0.5, 45)
    # A cream mat under a neutral lamp and a white mat under a warm one look the same; the wall round the work
    # tells them apart when it could itself be white (on the warm-cool axis, not too colourful): light casts both
    # alike, so only the cast the two share is the light's, and what one has beyond the other is its own tint.
    cast_all, along_w, tinted = along, None, False
    if wit is not None:
        lw = np.log(np.maximum(wit[2], 1e-6))
        cw = np.array([lw[0] - lw[1], lw[2] - lw[1]])
        aw, pw = float(cw @ WARM), float(cw @ np.array([-WARM[1], WARM[0]]))
        if abs(pw) <= max(0.04, 0.35 * abs(aw)) and -cool_cap <= aw <= warm_cap and _chroma(unit(wit[2])) <= 45 \
                and rel >= LIGHT_WALL:
            along_w = aw
            crep["warm_cool_wall"] = _r(aw)
            if abs(along - aw) > max(0.06, 0.25 * abs(along)) and (along * aw <= 0 or abs(aw) < abs(along)):
                along, tinted = 0.0 if along * aw <= 0 else aw, True
    if color == "off":
        crep["why"] = "--color off"
    elif strict and not (field is not None or camera_photo):
        crep["why"] = "evenly lit and no camera data: may be a scan, whose paper keeps its own tint"
    elif abs(along) < 0.05 and tinted:
        crep["why"] = ("the %s is %s than the wall or table round it under the same light (warm-cool %+.2f against "
                       "%+.2f): its own tint, not a lamp or shade cast" % (
                           what, "warmer" if cast_all > along_w else "cooler", cast_all, along_w))
        warn("the %s is %s than the wall or table round the work, so it was taken as tinted (cream, beige, wood, "
             "pale blue), not as white under a coloured lamp, and the colours were left as photographed. If it is "
             "the wall that is tinted and the %s really white, the cast is still in the picture"
             % (what, "warmer" if cast_all > along_w else "cooler", what))
    elif abs(along) < 0.05:
        crep["why"] = "already neutral"
    elif abs(perp) > max(0.04, 0.35 * abs(along)):
        crep["why"] = "the reference is tinted off the warm-cool axis (%s): not a lamp or shade cast" % (
            "greenish" if perp < 0 else "magenta")
    elif along > warm_cap or along < -cool_cap or cb > chroma_cap:
        crep["why"] = "the reference is too colourful to be a neutral surface under a %s light (C* %.0f)" % (
            "warm" if along > 0 else "cool", cb)
    else:
        corr = along * WARM                        # only along the axis: a tint of the material itself stays
        g = np.array([math.exp(-corr[0]), 1.0, math.exp(-corr[1])])
        gains = np.clip(g / float(g @ LUM64), 0.5, 2.5)
        # No paint reflects more than all the light: if removing the cast pushes part of the painting past white
        # (pixels that were not clipped in the photo), the lamp was not that coloured, so the reference has a tint of
        # its own (a beige wall, a cream mat) and is no measure of the light at all.
        v = paint(field) if paint is not None else None
        past = float((((v * gains).max(1) > 1.0) & (v.max(1) < 0.95)).mean()) if v is not None and len(v) else 0.0
        if past > 0.01:
            it = what if kind == "margin" else "wall or table"
            tone = "warm" if along > 0 else "cool"
            gains, tinted = None, True
            crep["why"] = ("removing the %s cast the %s shows would push %.0f%% of the painting past white: the %s is "
                           "tinted, not the light" % (tone, it, 100 * past, it))
            warn("removing the %s cast that the %s shows would push %.0f%% of the painting past white, which no paint "
                 "under such a lamp could be, so the %s is taken as tinted itself (cream, beige, pale blue) and the "
                 "colours were left as photographed" % (tone, it, 100 * past, it))
    if gains is not None:
        crep.update(applied=True, gains=[_r(v) for v in gains], cast_after=_r(_chroma(unit(ref * gains)), 1))
        if tinted:
            warn("the %s is %s than the wall or table round the work (warm-cool %+.2f against %+.2f), so only the "
                 "cast the two share was removed and the rest was taken as the %s's own tint"
                 % (what, "warmer" if cast_all > along_w else "cooler", cast_all, along_w, what))
        elif evid.get("mat") and along_w is None:
            # (a sheet's own margin is taken as white paper, as nearly all is: the note says so, no warning)
            warn("the colour was balanced on the mat alone, with no plain, light wall to confirm it; if the mat is "
                 "cream or tinted rather than white, rerun with --color off")
        if gains.max() > 1.8:
            warn("the light was very %s: one colour channel was boosted x%.1f, so its noise may show. Daylight "
                 "from a window gives a cleaner photo" % ("warm" if along > 0 else "cool", gains.max()))
    expo = None
    if kind == "margin" and light != "off" and (not strict or field is not None):
        lvl = Y[inl] * (field[1] / fe[inl] if field is not None else 1.0)
        level = float(np.median(lvl)) * (float((ref * gains) @ LUM64) / float(ref @ LUM64) if gains is not None
                                         else 1.0)
        top = float(np.percentile(rgb[inl].max(1), 95))
        if level >= 0.3 and top < 0.95:            # a light reference, not already clipped
            e = float(np.clip(PAPER_WHITE / level, 0.8, 1.6))
            expo = e if abs(e - 1) >= 0.03 else None
        if expo is not None and expo > 1:
            # Brightening the reference to paper white is right only if it is white. A grey mat and a white mat in
            # a dark photo look the same, so a mat needs the wall to agree: white to light grey walls reflect 0.5 to
            # 1.1 times what a white mat does, and beside a grey mat such a wall would have to be a dark grey one.
            # Without that it is raised only as far as its own brightest channel stood in the photo: removing a cast
            # should not dim the white the camera recorded, and no more is known. A wall clearly lighter than the
            # reference says it is not white, and so does a tint of its own.
            why = None
            if wit is not None and rel > 1.15:
                why = "the wall or table round the work is lighter than the %s (x%.2f), which is then not white" % (
                    what, rel)
            elif tinted:
                why = "the %s has a tint of its own, so it is not white paper" % what
            elif evid.get("mat") and along_w is None:
                own = float(np.median(rgb[inl].max(1) / Y[inl])) if gains is not None else 1.0
                if expo >= 1.25 * own:
                    warn("the mat is darker than white paper would be (it would take x%.2f to make it white) and "
                         "nothing else in the photo shows whether it is a grey mat or a white one in a dark photo, "
                         "so the brightness was %s" % (expo, "left as photographed" if own < 1.03 else
                                                       "raised only x%.2f, as far as the mat's own brightest "
                                                       "colour channel stood" % own))
                if own < min(expo, 1.03):
                    why = "nothing shows whether the mat is white in a dark photo or grey"
                elif own < expo:
                    lrep["exposure_why"] = ("raised only as far as the mat's own brightest colour channel stood: "
                                            "nothing shows whether the mat is white in a dark photo or grey")
                expo = min(expo, own)
            if why:
                lrep["exposure_why"] = why
                expo = None
    return field, gains, expo, lrep, crep


def rectify(photo, out, review=None, corners=None, frame="auto", lens="auto", light="auto", color="auto",
            max_side=4096):
    """Find the artwork in a photo, correct it and write out (PNG). Returns (exit code, report): 0 written,
    4 nothing to correct or no boundary found with confidence (nothing written). max_side caps the output's longer
    side (0: no cap); the output is never upsampled beyond the work's own detail in the photo."""
    t0 = time.time()
    pix, _ = io.load_u8(photo)         # 8-bit levels: a quarter of the memory of floats
    translucent = pix.shape[-1] == 4 and bool((pix[..., 3] < 255).any())
    rgb = pix[..., :3].copy() if pix.shape[-1] == 4 else pix
    del pix
    H, W = rgb.shape[:2]
    cam = camera(photo, (W, H))
    rep = {"changed": False, "written": None, "review": None, "size_in": [W, H], "size_out": None,
           "quad": {"corners": None, "source": None, "confidence": 0.0},
           "lens": {"applied": False, "k1": 0.0, "straightness_px_before": None, "straightness_px_after": None},
           "perspective": {"applied": False, "aspect": None, "aspect_method": None, "tilt_deg": None},
           "light": {"applied": False, "reference": "none", "variation_before": None, "variation_after": None},
           "color": {"applied": False, "reference": "none", "gains": [1.0, 1.0, 1.0], "cast_before": None,
                     "cast_after": None},
           "frame": {"found": False, "removed": False}, "exposure": None,
           "camera": {k: (_r(v, 1) if isinstance(v, float) else v) for k, v in cam.items()},
           "warnings": [], "note": ""}
    warn = rep["warnings"].append

    def done(code, note=None):
        if note:
            rep["note"] = note
        if code == 0 and not rep["changed"]:
            code = 4                   # the contract: exit 0 only when a corrected picture was made (and written)
        rep["seconds"] = _r(time.time() - t0, 2)
        return code, json.loads(json.dumps(rep))
    if translucent and corners is None:
        return done(4, "the picture has transparency, so it is a digital image, not a photo: left as it is")
    small, sc = _small(rgb)
    maps = _edge_maps(small)
    diag = math.hypot(W, H)
    c0, R0 = (W / 2.0, H / 2.0), diag / 2.0
    full = np.array([[0, 0], [W, 0], [W, H], [0, H]], float)

    # ---- 1. the boundary
    cands, vis_note = _boundary(photo, rgb, small, sc, maps, corners, cam["camera_photo"])
    if vis_note:
        rep["vision"] = vis_note
    lead = cands[0] if cands else {"conf": 0.0}
    cut, margin = lead.get("cut_off"), lead.get("margin")              # found, but not to crop to
    works = lead.get("several") or lead.get("beside") or 0
    best = lead if lead["conf"] >= MIN_CONF else None
    flat = False
    if (best or cut or margin) and lead["source"] != "given" and not cam["camera_photo"] and \
            _square_on(lead["quad"]):
        flat, best, cut, margin = True, None, None, None
    rep["alternatives"] = [{"corners": [[_r(x, 1), _r(y, 1)] for x, y in c["quad"]], "source": c["source"],
                            "confidence": _r(c["conf"])} for c in cands[(1 if best else 0):max(4, works + 1)]]
    found = best
    whole = best is None or (best["source"] != "given" and
                             np.abs(best["quad"] - full).max() <= max(3.0, 0.006 * min(W, H)))
    if whole:              # the picture's own edges are the work's: only a paper margin inside could still help
        best = {"quad": full, "ref": None, "source": None, "conf": 1.0}
    outer = best["quad"]

    # ---- 2. frame, mat or paper margin
    asp0 = sum(_sides(outer)[0::2]) / max(1e-9, sum(_sides(outer)[1::2]))
    small_lin = _lin_f(small).astype(np.float32)
    sur = None if whole else _surround_cells(small_lin, maps[0], outer * sc)
    sur = sur if sur is not None and sur["share"] >= 0.6 else None
    bands = _bands(small, outer * sc, asp0, whole, None if sur is None else np.median(sur["rgb"], axis=0))
    bs = bands["sides"]
    dims = (bands["size"][1], bands["size"][0])
    # A band of material that goes all round, ending at a straight edge on at least three sides (the fourth edge
    # is then found by the refinement below, which must hold on all four).
    banded = all(s["rows"] >= max(3, 0.01 * dims[i % 2]) for i, s in enumerate(bs))
    depths = [s["depth"] for s in bs]
    rep["frame"]["found"] = bool(banded and sum(s["straight"] for s in bs) >= 3 and max(depths) <= 0.33)
    if banded:
        rep["frame"]["widths"] = [_r(v) for v in depths]
    art, inner_ref = outer, None
    if rep["frame"]["found"] and frame != "keep" and best["source"] not in (None, "given"):
        iq = _apply(bands["H"], _band_quad(bands)) / sc
        inner_ref = _refine(rgb, iq, 2.0 / sc + 3.0)
        if inner_ref["support"] >= 0.5:
            art = inner_ref["quad"]
            rep["frame"]["removed"] = True
        else:
            inner_ref = None
    if frame == "remove" and not rep["frame"]["removed"] and best["source"] not in (None, "given"):
        # an ornate or uneven frame is no uniform band; take the outermost credible boundary well inside the outer
        margin = 0.01 * math.sqrt(_area(outer))
        inner = [c for c in cands if c is not best and c["conf"] >= MIN_CONF and
                 _area(c["quad"]) >= 0.3 * _area(outer) and _inside(c["quad"], outer, margin)]
        if inner:
            c = max(inner, key=lambda c: _area(c["quad"]))
            art, inner_ref = c["quad"], c["ref"]
            rep["frame"].update(found=True, removed=True)

    # ---- 3. evidence for light and colour
    evid, kind, wit = _evidence(bands, small_lin, sur, sc)
    unsure = None
    if whole and found is None:
        # a likely work inside the photo, not found surely enough to crop: then the even border is the wall, not the
        # work's own paper, and correcting the whole photo by it would only recolour the wall and the work alike
        if cam["camera_photo"]:
            unsure = next((c for c in cands if c["conf"] >= 0.15 and 0.15 <= c["area"] <= 0.9), None)
        if unsure or cut or margin:
            evid, kind, wit = None, "none", None
    walled = whole and found is None and evid is not None and _whole_frame(cam, W, H)
    if walled:
        # no boundary at all in a whole camera frame: the plain border is the wall or table, and the work somewhere
        # inside it was not found; correcting the photo by it would hand back the wall, recoloured, as the work
        evid, kind, wit = None, "none", None

    # ---- 4. lens
    k1 = 0.0
    pts_sides = [s["pts"] for r in (best.get("ref"), inner_ref) if r for s in r["sides"] if s["support"] >= 0.5]
    if pts_sides and lens != "off" and best["source"] is not None:
        k, sb, sa = _lens_fit(pts_sides, c0, R0)
        if sb is not None:
            rep["lens"].update(k1=_r(k, 4), straightness_px_before=_r(sb, 2), straightness_px_after=_r(sb, 2))
            if _bent(k, sb, sa, (W, H)):
                k1 = k
                rep["lens"].update(applied=True, straightness_px_after=_r(sa, 2))
    sides_art = (inner_ref or best.get("ref") or {}).get("sides")
    qu = _lines_quad(sides_art, k1, c0, R0) if (sides_art and best["source"] not in (None, "given")) else None
    if qu is None or np.abs(qu - np.c_[_undistort(art[:, 0], art[:, 1], k1, c0, R0)]).max() > 0.02 * diag:
        qu = np.c_[_undistort(art[:, 0], art[:, 1], k1, c0, R0)]
    art_photo = np.c_[_distort(qu[:, 0], qu[:, 1], k1, c0, R0)]
    if best["source"] is not None:
        rep["quad"] = {"corners": [[_r(x, 1), _r(y, 1)] for x, y in art_photo], "source": best["source"],
                       "confidence": _r(best["conf"])}
        if best.get("several"):
            warn("%d works seem to hang side by side in the photo, about equal in size, so nothing tells which one "
                 "is meant: they were kept together in one picture. If only one of them is the work, pass its corners "
                 "as --corners: the first %d of the alternatives are the single works, in the order they hang" %
                 (best["several"], best["several"]))
        if best.get("beside"):
            warn("%d works are in the photo side by side (or one work with a band of the wall's colour across it); "
                 "the largest was taken. If another is meant, or they are one work, pass its corners as --corners: "
                 "alternatives lists the others, then the outline round them all" % best["beside"])
        if best.get("frame_cut"):
            warn("the frame or mat round the work is cut off by the photo at the %s; the picture inside it was taken. "
                 "If that is only a part of the work, reshoot with all of it in view" % " and ".join(best["frame_cut"]))
        if best.get("blind_side"):
            warn("the %s edge of the work is not visible in the photo (glare, shadow or a background as light as "
                 "the paper); Apple Vision placed it. Check that side on the review sheet, or reshoot against a "
                 "darker background" % best["blind_side"])
    elif cands:
        rep["quad"]["confidence"] = _r(cands[0]["conf"])

    # ---- 5. proportions and output size
    top, right, bottom, left = _sides(qu)
    asp_sides = (top + bottom) / max(1e-9, left + right)
    f, f_src = cam["focal_px"], "exif"
    if not f:
        # No usable focal length in the file: the rectangle's own two vanishing points give it when the view is
        # oblique on both axes (taken only if it holds under corner jitter of 0.05% of the diagonal); otherwise a
        # phone's main camera (26 mm) is assumed. On 100 synthetic photos this cut the error of the mean of opposite
        # sides (which leans towards the near side) from a median 1.5% to 0.2%.
        f_vp = _zhang_he(qu, None, c0)[2]
        jit = np.random.default_rng(1).normal(0, 0.0005 * diag, (8, 4, 2))
        fj = [_zhang_he(qu + j, None, c0)[2] for j in jit] if f_vp else []
        if f_vp and all(fj) and 0.3 * diag < f_vp < 4 * diag and max(fj) / min(fj) < 1.15:
            f, f_src = f_vp, "vanishing points"
        else:
            f, f_src = PHONE_F35 / FILM_DIAG * diag, "assumed %d mm" % PHONE_F35
    asp, nrm, _ = _zhang_he(qu, f, c0)
    method = "focal" if asp and 0.1 < asp < 10 else "sides"
    if method == "sides":
        asp, f_src = asp_sides, None
        _, nrm, _ = _zhang_he(qu, PHONE_F35 / FILM_DIAG * diag, c0)
    tilt = math.degrees(math.acos(min(1.0, abs(float(nrm[2]))))) if nrm is not None else None
    Wo = max(top, bottom)
    Ho = Wo / asp
    if Ho < max(left, right):
        Ho = max(left, right)
        Wo = Ho * asp
    for _ in range(4):                 # grow until no corner of the input is shrunk
        Hinv = _hom([[0, 0], [Wo, 0], [Wo, Ho], [0, Ho]], qu)
        g = 0.0
        for (u, v) in ((0, 0), (Wo, 0), (Wo, Ho), (0, Ho)):
            p0, pu, pv = _apply(Hinv, [[u, v], [u + 1, v], [u, v + 1]])
            g = max(g, np.linalg.norm(pu - p0), np.linalg.norm(pv - p0))
        if g <= 1.01:
            break
        Wo, Ho = Wo * g, Ho * g
    if Wo * Ho > 1.5 * W * H:
        s = math.sqrt(1.5 * W * H / (Wo * Ho))
        Wo, Ho = Wo * s, Ho * s
    Wo, Ho = max(8, int(round(Wo))), max(8, int(round(Ho)))
    Hinv = _hom([[0, 0], [Wo, 0], [Wo, Ho], [0, Ho]], qu)
    identity = bool(np.abs(art_photo - full).max() <= (0.5 if best["source"] == "given" else
                                                       max(3.0, 0.006 * min(W, H))))
    if not identity:
        rep["perspective"].update(applied=True, aspect=_r(asp, 4), aspect_method=method, aspect_sides=_r(asp_sides, 4),
                                  focal=f_src, focal_35mm=_r(f / diag * FILM_DIAG, 1) if f_src else None,
                                  tilt_deg=_r(tilt, 1), focal_note=cam["focal_note"])

    # ---- 6. light and colour, modelled on the work's own plane: work rectangle coordinates (the output's, about
    # -1..1 over its longer side), where a lamp's falloff, a hotspot or a shadow is a smooth function
    field = gains = expo = None
    half = 0.5 * max(Wo, Ho)
    Hfwd = np.linalg.inv(Hinv)
    w_ctr = float((Hfwd @ np.r_[qu.mean(0), 1.0])[2])

    def to_out(p):
        """Photo px -> work rectangle coordinates; NaN behind the vanishing line or far beyond the work."""
        p = np.asarray(p, float).reshape(-1, 2)
        xu, yu = _undistort(p[:, 0], p[:, 1], k1, c0, R0)
        q = np.c_[xu, yu, np.ones(len(p))] @ Hfwd.T
        with np.errstate(divide="ignore", invalid="ignore"):
            uv = np.c_[(q[:, 0] / q[:, 2] - Wo / 2.0) / half, (q[:, 1] / q[:, 2] - Ho / 2.0) / half]
        uv[(q[:, 2] * w_ctr <= 0) | ~(np.abs(uv).max(1) <= 2.5)] = np.nan
        return uv
    if evid is not None:
        uv = to_out(evid["xy"])
        ok = np.isfinite(uv).all(1)
        evid = dict(evid, uv=uv[ok], xy=evid["xy"][ok], rgb=evid["rgb"][ok], side=evid["side"][ok],
                    clip=evid["clip"][ok])
        if wit is not None:
            uvw = to_out(wit["xy"])
            okw = np.isfinite(uvw).all(1)
            wit = dict(wit, uv=uvw[okw], xy=wit["xy"][okw], rgb=wit["rgb"][okw], side=wit["side"][okw],
                       clip=wit["clip"][okw])
        gu, gv = np.meshgrid(np.linspace(0.02, 0.98, 24) * Wo, np.linspace(0.02, 0.98, 24) * Ho)
        guv = np.c_[(gu.ravel() - Wo / 2.0) / half, (gv.ravel() - Ho / 2.0) / half]
        yy, xx = np.nonzero(io.poly_mask(small.shape, art_photo * sc))
        step = max(1, len(yy) // 40000)
        yy, xx = yy[::step], xx[::step]

        def paint(field):
            """The painting's own colours (linear, sampled over the work), the light divided out."""
            v = small_lin[yy, xx]
            if len(v) and field is not None:
                v = v / (np.exp(field[0](np.nan_to_num(to_out(np.c_[xx + 0.5, yy + 0.5] / sc)))) / field[1])[:, None]
            return v

        # glare is no paint, and its soft rim round a clipped core may well be whiter than the light on the paper
        core = ndi.binary_opening(small_lin.max(2) >= 0.95)
        rim = 0.03 * math.sqrt(_area(art_photo)) * sc
        clean = ndi.distance_transform_edt(~core)[yy, xx] > rim if core.any() else slice(None)

        def decide(evid, kind, wit=None):
            return _light_colour(evid, kind, guv, light, color, whole, cam["camera_photo"], warn, wit,
                                 lambda field: paint(field)[clean])
        field, gains, expo, lrep, crep = decide(evid, kind, wit)
        if lrep.get("own_tones"):     # what passed for a margin is the work itself: the wall is the evidence
            evid, kind = wit, "surround"
            field, gains, expo, lrep, crep = decide(evid, kind)
        rep["light"], rep["color"] = lrep, crep
        v = paint(field) if expo is not None else ()
        if expo is not None and len(v):         # never push the painting's own lightest paint into white
            mul = (gains if gains is not None else np.ones(3))
            top_v = float(np.percentile((v * mul).max(1), 99.9))
            if top_v * expo > 0.995:
                expo = max(1.0, 0.995 / max(top_v, 1e-6)) if expo > 1 else expo
                expo = None if abs(expo - 1) < 0.03 else expo
    else:
        why = "no neutral paper margin, mat or plain wall to measure against" if not whole else \
            "no paper margin to measure against"
        rep["light"]["why"] = rep["color"]["why"] = why

    if not (not identity or field is not None or gains is not None or k1 or expo is not None):
        if flat:
            return done(4, "a rectangle was found, but square-on and without camera data, so it is taken as part of "
                           "a flat picture (a shape in the painting, or a scan's paper margin): kept as it is. Pass "
                           "--corners to crop it anyway")
        if whole and found is None:
            hint = ""
            if cut:
                hint = (" The work seems to be cut off by the photo: alternatives[0] is what shows of it, "
                        "alternatives[1] the rectangle inside it.")
                warn("the work seems to be cut off by the photo: its edges run on to the border of the photo past "
                     "the %s of the rectangle inside them, so that rectangle is only a part of it (its painted area, "
                     "or the picture in its mat). Reshoot with the whole work and a little wall or table round it, "
                     "or pass the corners of the second of the alternatives if that part is what you want" %
                     " and ".join(cut))
            elif margin:
                hint = (" The rectangle found seems to be only a part of the work: alternatives[0] is the sheet as far "
                        "as it shows, alternatives[1] that rectangle.")
                warn("the rectangle found seems to be only a part of the work: plain paper like a sheet's margin goes "
                     "on past %s, and the sheet's own edge was not found surely there, so nothing was corrected. "
                     "Look at the first two alternatives (the sheet as far as it shows, then the rectangle found) and "
                     "pass the right one as --corners, or reshoot against a background darker than the paper" %
                     ("its " + " and ".join(margin) if len(margin) < 4 else "all four of its sides"))
            elif walled:
                hint = (" The photo has a plain border all round, which in a whole camera frame is the wall or table, "
                        "not the work's own margin, so light and colour were not measured against it. If the sheet "
                        "does fill the photo, pass the photo's own four corners as --corners.")
                warn("the work was not found in the photo, so nothing was corrected: the plain border all round is "
                     "taken as wall or table, not as the work's own paper margin. Pass the work's corners with "
                     "--corners (the photo's own four corners if the sheet fills it)")
            # a flat picture's painted lines are no hint
            for c in (cands[:3] if cam["camera_photo"] and not (cut or margin) else []):
                sups = [sd["support"] for sd in c["ref"]["sides"]]
                q_ = c["quad"]
                out_ = (q_[:, 0] < 2) | (q_[:, 0] > W - 2) | (q_[:, 1] < 2) | (q_[:, 1] > H - 2)
                if min(sups) >= 0.8 and _area(q_) < 0.05 * W * H and _convex(q_):
                    hint = (" A small rectangle (%.0f%% of the photo) looks like the work: move closer, or pass its "
                            "corners (see alternatives)." % (100 * _area(q_) / (W * H)))
                    warn("too few pixels: the work seems to be a small rectangle (%.0f%% of the photo); move closer "
                         "and reshoot, or pass its corners" % (100 * _area(q_) / (W * H)))
                    break
                if sorted(sups)[1] >= 0.8 and (min(sups) < 0.5 or out_.any()) and _area(q_) >= 0.05 * W * H:
                    side = ("top", "right", "bottom", "left")[int(np.argmin(sups))]
                    hint = (" Three edges of a likely boundary were found but the %s one is not visible (glare, "
                            "shadow, a background like the paper, or cut off); see alternatives." % side)
                    warn("the work may be cut off or partly hidden: three of its edges were found, but not the %s "
                         "one%s. Reshoot with the whole work and a little wall or table round it" % (
                             side, " (a corner lies outside the photo)" if out_.any() else ""))
                    break
            if unsure and not hint:             # nothing better to say about it
                hint = (" A likely boundary was found, but not surely enough to crop to: if alternatives[0] fits the "
                        "work, pass its corners.")
                warn("the work's boundary was found only faintly, so nothing was corrected; check the first of the "
                     "alternatives and pass it as --corners if it fits")
            if cam["camera_photo"]:
                # the photo itself may be why no boundary was found
                ew = [v for v in _edge_widths(rgb, full, min(1.0, WORK / float(max(W, H)))) if v is not None]
                if len(ew) >= 2 and max(ew) >= 2.5 * min(ew) and max(ew) >= BLUR_SHAKE:
                    warn("camera shake: the photo looks smeared in one direction; hold the phone still and reshoot")
                elif len(ew) >= 2 and min(ew) >= 1.3 * BLUR_CRISP:
                    warn("the photo looks out of focus (blur); tap the painting to focus and reshoot")
            return done(4, "no artwork boundary found with confidence: kept as it is.%s If this is a photo of a "
                           "painting, pass --corners \"x,y;x,y;x,y;x,y\" (top-left, top-right, bottom-right, "
                           "bottom-left), or reshoot with some wall or table showing round it" % hint)
        return done(4, "the artwork fills the whole picture and its light is even: nothing to correct" if evid is not None
                    else "the artwork fills the whole picture and has no plain paper margin all round to measure its "
                         "light and colour by: kept as it is")

    # ---- 7. resample and correct, in linear light, at most max_side px on the longer side
    gl = np.ones(3, np.float32) if gains is None else gains.astype(np.float32)
    mul = gl * np.float32(1.0 if expo is None else expo)
    grid = _field_grid(field, (Wo, Ho)) if field is not None else None
    # Only the part of the photo under the work is needed: its box (sides sampled, so a bowed side is inside)
    # plus the cubic spline's reach; a 48 MP photo of a work filling half of it then costs half.
    tt = np.linspace(0, 1, 33)[:, None]
    ring = np.concatenate([qu[i] + tt * (qu[(i + 1) % 4] - qu[i]) for i in range(4)])
    bx, by = _distort(ring[:, 0], ring[:, 1], k1, c0, R0)
    x0, x1 = int(np.clip(math.floor(bx.min()) - 4, 0, W - 2)), int(np.clip(math.ceil(bx.max()) + 5, 2, W))
    y0, y1 = int(np.clip(math.floor(by.min()) - 4, 0, H - 2)), int(np.clip(math.ceil(by.max()) + 5, 2, H))
    if x1 - x0 < 4 or y1 - y0 < 4:
        x0, x1, y0, y1 = 0, W, 0, H
    crop = rgb[y0:y1, x0:x1]
    cw, Rw, s_cap, off, psize = c0, R0, 1.0, (x0, y0), (W, H)
    if max_side and max(Wo, Ho) > max_side:
        # the photo is first reduced in linear light (Lanczos, so nothing aliases), one channel at a time, then
        # resampled as usual: the output still never shrinks the (reduced) photo anywhere
        s_cap = max_side / float(max(Wo, Ho))
        Wr, Hr = max(8, int(round(Wo * s_cap))), max(8, int(round(Ho * s_cap)))
        wi, hi = max(2, int(round((x1 - x0) * s_cap))), max(2, int(round((y1 - y0) * s_cap)))

        def plane(ch):
            lin = np.array(Image.fromarray(_to_lin(np.ascontiguousarray(crop[..., ch]))).resize(
                (wi, hi), Image.LANCZOS), np.float32)
            return np.clip(lin, 0, None, out=lin)
        sx, sy = wi / float(x1 - x0), hi / float(y1 - y0)
        Hinv = np.diag([sx, sy, 1.0]) @ Hinv @ np.diag([Wo / float(Wr), Ho / float(Hr), 1.0])
        cw, Rw = (c0[0] * sx, c0[1] * sy), R0 * math.sqrt(sx * sy)
        off, psize = (x0 * sx, y0 * sy), (W * sx, H * sy)
        Wo, Ho = Wr, Hr
        rep["perspective"]["capped"] = max_side
    else:
        def plane(ch):
            return _to_lin(crop[..., ch])
    if grid is not None:
        Mx = _lerp_weights(np.arange(Wo) + 0.5, grid.shape[1], Wo).T.copy()
        My = _lerp_weights(np.arange(Ho) + 0.5, grid.shape[0], Ho)

    def post(chunk, y0_, ch):
        if grid is not None:
            chunk *= (My[y0_:y0_ + len(chunk)] @ grid) @ Mx
        chunk *= mul[ch]
    a8, valid, over = _warp(plane, Hinv, (Wo, Ho), k1, cw, Rw, post=post, offset=off, photo_size=psize)
    # how sharp the work's boundary is, at the working size (prepare's 1600 px): working px per photo px is the
    # output's own scale (its nearest part keeps the photo's pixels, times the cap) times the working reduction
    work_frac = min(1.0, WORK / float(max(Wo, Ho)))
    scale_w = s_cap * work_frac
    sw = _side_widths(rgb, sides_art, scale_w) if best["source"] is not None else [None] * 4
    known = [v for v in sw if v is not None]
    # trim the blurred rim: about half the edge's 10-90% width beyond the line, in output px
    trim = int(np.clip(round(1 + 0.6 * (float(np.median(known)) / work_frac if known else 1.0)), 1, 4)) \
        if not identity else 0
    if trim and min(Wo, Ho) > 8 * trim:
        a8, valid, over = (m[trim:-trim, trim:-trim] for m in (a8, valid, over))
    else:
        trim = 0
    clipped = float(over.mean())
    Ho2, Wo2 = a8.shape[:2]
    if out is not None:
        if not out.lower().endswith(".png"):
            out = os.path.splitext(out)[0] + ".png"
        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        if not valid.all():            # parts outside the photo stay transparent rather than smeared
            Image.fromarray(np.dstack([a8, (valid * 255).astype(np.uint8)]), "RGBA").save(out, "PNG", compress_level=3)
        else:
            Image.fromarray(a8, "RGB").save(out, "PNG", compress_level=3)
        rep["written"] = out
    rep.update(changed=True, size_out=[Wo2, Ho2], exposure=_r(expo))
    if clipped > 0.002:
        warn("%.1f%% of the corrected picture reached white; check the lightest paint" % (100 * clipped))

    # ---- 8. warnings: when a reshoot would do better than any correction
    if not identity:
        if max(top, bottom, left, right) < 1000 or _area(qu) < 0.5e6:
            warn("too few pixels: the painting covers only about %dx%d px of the photo (low resolution for a %d px "
                 "working picture); fill more of the frame with it, or move closer" % (
                     int(round(max(top, bottom))), int(round(max(left, right))), WORK))
        if tilt is not None and tilt > 20 and f_src and f_src.startswith("assumed"):
            warn("the file has no focal length and the view is oblique, so the proportions assume a phone's main "
                 "camera; with a wide or zoom lens they may be off by a few percent. Check them against the "
                 "painting's real size")
        if tilt is not None and tilt > 35:
            warn("taken at a steep angle (about %d degrees): the far side is stretched from fewer pixels. Reshoot "
                 "more square-on, the phone parallel to the painting" % int(round(tilt)))
        else:
            ratio = min(top / max(bottom, 1e-9), bottom / max(top, 1e-9), left / max(right, 1e-9),
                        right / max(left, 1e-9))
            if ratio < 0.7:
                warn("one side of the painting is %d%% shorter in the photo than its opposite, so its detail there "
                     "is thinner. Reshoot more square-on" % int(round(100 * (1 - ratio))))
        m = max(2.0, 0.004 * min(W, H))
        touch = [nm for nm, hit in (("top", (art_photo[:, 1] < m).any()), ("bottom", (art_photo[:, 1] > H - m).any()),
                                    ("left", (art_photo[:, 0] < m).any()), ("right", (art_photo[:, 0] > W - m).any()))
                 if hit]
        m2 = 0.015 * min(W, H)          # a whole side running along the photo's border: the work may go on past it
        for i in range(4):
            a_, b_ = art_photo[i], art_photo[(i + 1) % 4]
            for nm, hit in (("left", max(a_[0], b_[0]) < m2), ("top", max(a_[1], b_[1]) < m2),
                            ("right", min(a_[0], b_[0]) > W - m2), ("bottom", min(a_[1], b_[1]) > H - m2)):
                if hit and nm not in touch:
                    touch.append(nm)
        if touch:
            warn("the work touches the %s edge of the photo, so part of it may be cut off. Reshoot with a little "
                 "wall or table showing all round" % " and ".join(touch))
    if valid.mean() < 0.9995:
        warn("%.1f%% of the result lies outside the photo (cut off) and is left transparent" % (
            100 * (1 - valid.mean())))
    share, boxes = _glare(small, art_photo, sc)
    if share > 0.001:
        warn("glare: %.1f%% of the painting is washed out by reflections (%d spot%s, clipped to white); the paint "
             "under it cannot be recovered and was not painted over. Reshoot with the light from the side, no "
             "flash, turned a little so the reflection falls outside the work" % (
                 100 * share, len(boxes), "" if len(boxes) == 1 else "s"))
    # Sharpness, at the working size: the boundary's own edge along each side (a known straight edge), and the
    # crispest edges round and inside the work per direction. Either alone can mislead (a frame's bevel, a soft
    # painting on a white wall), so a warning needs both to agree.
    ew = _edge_widths(rgb, art_photo, scale_w)
    kn_e = [v for v in ew if v is not None]
    rep["sharpness"] = {"edge_width_work_px": [_r(v, 2) for v in sw],
                        "crispest_by_direction_work_px": [_r(v, 2) for v in ew]}
    if len(known) >= 3:
        lo, hi = min(known), max(known)
        if hi >= BLUR_SHAKE and hi >= 2.0 * lo and kn_e and max(kn_e) >= 1.6 * min(kn_e):
            soft = [("top", "right", "bottom", "left")[i] for i, v in enumerate(sw)
                    if v is not None and v >= 1.6 * lo]
            warn("camera shake: the photo looks smeared in one direction (the %s edges are %.1f px wide at working "
                 "size, the others %.1f). Hold the phone still, or lean it on something, and reshoot" % (
                     " and ".join(soft), hi, lo))
        elif lo >= BLUR_FOCUS and (not kn_e or min(kn_e) >= BLUR_CRISP):
            warn("the photo looks out of focus (blur): even the work's crisp edges are %.1f px wide at working size; "
                 "fine brushwork may be lost. Tap the painting to focus, hold the phone still, and reshoot" % lo)
    if len(kn_e) >= 2 and not any("shake" in w_ or "out of focus" in w_ for w_ in rep["warnings"]):
        # the crispest edges alone, when the boundary could not tell (not found, or a wrong one): only a strong
        # smear counts (sharp photos: at most 2.5 working px, and within 1.3x across directions)
        if max(kn_e) >= 5.0 and max(kn_e) >= 2.5 * min(kn_e):
            warn("camera shake: the photo looks smeared in one direction (its crispest edges are %.1f px wide across "
                 "one direction, %.1f across another). Hold the phone still and reshoot" % (max(kn_e), min(kn_e)))
        elif min(kn_e) >= 3.5:
            warn("the photo looks out of focus (blur): even its crispest edges are %.1f px wide at working size. "
                 "Tap the painting to focus and reshoot" % min(kn_e))
    if best["source"] not in (None, "given"):
        cont = _continues(small, art_photo * sc)
        if cont:
            warn("beyond the %s edge the picture seems to go on (marks of the same kind on both sides): check on the "
                 "review sheet that this is the real edge of the work; if the work runs past the photo, reshoot it "
                 "whole" % " and ".join(cont))
    if evid is None and not whole:
        warn("light and colour left as photographed: no paper margin, mat or plain wall was found to measure them "
             "against. If the photo looks warm or unevenly lit, reshoot in daylight, or with some plain white wall "
             "or paper showing round the work")
    elif kind == "surround" and gains is not None:
        warn("the colour was balanced on the wall or table round the work; if that surface is not really grey or "
             "white (a cream wall, a wooden table), rerun with --color off")

    # ---- 9. review sheet and note
    if review:
        change = None
        if field is not None or expo is not None:
            pw = min(Wo2, 360)
            ph = max(1, int(round(Ho2 * pw / float(Wo2))))
            m_ = np.full((ph, pw), 1.0 if expo is None else expo)
            if grid is not None:
                m_ = m_ * (_lerp_weights((np.arange(ph) + 0.5) * Ho2 / ph + trim, grid.shape[0], Ho) @ grid @
                           _lerp_weights((np.arange(pw) + 0.5) * Wo2 / pw + trim, grid.shape[1], Wo).T)
            change = np.log2(np.maximum(m_, 1e-6))
        quads = [(outer, (0, 220, 255), 2)] if rep["frame"]["removed"] else []
        if best["source"] is not None:
            quads.append((art_photo, (255, 0, 255), 3))
        _review(review, rgb, quads, evid["xy"] if evid is not None else None, boxes, a8, change, rep)
        rep["review"] = review
    notes = []
    if rep["frame"]["removed"]:
        notes.append("kept the painted surface inside a frame or mat")
    elif rep["frame"]["found"] and best["source"] is not None:
        notes.append("a frame or mat was found and kept")
    if not identity:
        notes.append("perspective corrected (tilt about %s degrees, aspect %.3f from %s)" % (
            "?" if tilt is None else int(round(tilt)), asp,
            {"exif": "the focal length in the file", "vanishing points": "the focal length its vanishing points give",
             None: "the opposite sides"}.get(f_src, "an assumed %d mm phone lens" % PHONE_F35)))
    if k1:
        notes.append("lens distortion removed (k1 %.3f)" % k1)
    if field is not None:
        notes.append("light evened out against the %s" % kind)
    elif light != "off":
        notes.append("light left as photographed (%s)" % (rep["light"].get("why") or "no neutral evidence"))
    if gains is not None:
        notes.append("colour cast removed against the %s%s" % (
            kind, ", taken as white paper (if it is cream, rerun with --color off)"
            if kind == "margin" and not evid.get("mat") and "warm_cool_wall" not in rep["color"] else ""))
    elif color != "off":
        notes.append("colour left as photographed (%s)" % (rep["color"].get("why") or "no neutral evidence"))
    if expo is not None and rep["light"].get("exposure_why"):
        notes.append("exposure x%.2f (%s)" % (expo, rep["light"]["exposure_why"]))
    elif expo is not None:
        notes.append("exposure x%.2f so the %s is paper white" % (expo, kind))
    elif rep["light"].get("exposure_why"):
        notes.append("brightness left as photographed (%s)" % rep["light"]["exposure_why"])
    return done(0, "; ".join(notes) + ". Check the review sheet before animating.")
