"""Fill what a lifted layer was hiding, using the picture's own paint.

A patch-based fill (PatchMatch search + patch voting, coarse to fine). It only
ever copies pixels from elsewhere in the same picture, so brushwork, paper
grain and palette stay those of the original. No model, no network.
"""
import numpy as np
from scipy import ndimage as ndi

from . import imgops as io


def diffuse_fill(img, hole, soften=(8.0, 3.0), source=None):
    """Cheap fill: each hole pixel takes its nearest known colour, then the
    result is softened inside the hole. Colours therefore continue inward
    from whichever edge is closest (wall near the wall, floor near the floor)."""
    if not hole.any():
        return img.copy()
    known = ~hole if source is None else (~hole & source.astype(bool))
    if not known.any():
        raise ValueError("fill has no known pixels in its declared background source")
    idx = ndi.distance_transform_edt(~known, return_distances=False, return_indices=True)
    out = np.where(hole[...,None], img[idx[0], idx[1]], img).copy()
    # Only the hole changes, and the blur reads no further than its own kernel.
    at = io.support(hole, int(4 * max(soften) + 0.5) + 1)
    inside, near = hole[at], out[at]
    dist = ndi.distance_transform_edt(inside)
    allowed = (inside | known[at]).astype(np.float32)
    for sigma in soften:
        blur = io.gaussian(near*allowed[...,None], sigma)/np.maximum(io.gaussian(allowed,sigma)[...,None],1e-8)
        t = np.clip(dist / (sigma * 1.5), 0, 1)[..., None]
        near = np.where(inside[..., None], near * (1 - t) + blur * t, near)
    out = out.astype(near.dtype)
    out[at] = near
    return out


def _down(img, hole):
    h, w = hole.shape
    known = (~hole).astype(np.float32)
    k = known.reshape(h // 2, 2, w // 2, 2).sum((1, 3))
    c = (img * known[..., None]).reshape(h // 2, 2, w // 2, 2, 3).sum((1, 3))
    out = c / np.maximum(k, 1e-6)[..., None]
    return out.astype(np.float32), k < 3.5


def _offsets(half, step):
    r = list(range(-half, half + 1, step))
    return [(dy, dx) for dy in r for dx in r]


# Patches are scored a block at a time: all offsets of a few thousand patches stay in
# cache together, which one pass per offset over every patch does not.
_BLOCK = 4096


def _term(P, C, bt, bs, o):
    """One offset's share of the patch distance, and the trust it is weighted by."""
    t = bt + o
    w = C.take(t)
    df = P.take(t, axis=0)
    df -= P.take(bs + o, axis=0)
    df *= df
    e = df[:, 0] + df[:, 1]
    e += df[:, 2]
    e *= w
    return e, w


def _dist(P, C, bt, bs, offs):
    """Patch difference, trusting real paint more than our own guesses.

    P (N x 4: RGB and an unused lane, because four-wide rows gather faster) and C
    (N) are the padded picture and its trust, flattened; bt and bs are flat patch
    centres (target, source) and offs flat offsets. C is 1 on known pixels and
    small inside the hole, so a patch on the hole's edge is matched by the real
    context it touches, and good paint grows inward from the edge instead of an
    early guess reinforcing itself. Returns the distance and the weight it was
    divided by; the weight depends on the target only.
    """
    d = np.zeros(len(bt), dtype=np.float32)
    weight = np.zeros(len(bt), dtype=np.float32)
    for a in range(0, len(bt), _BLOCK):
        b = slice(a, a + _BLOCK)
        t, r, db, wb = bt[b], bs[b], d[b], weight[b]
        for o in offs:
            e, w = _term(P, C, t, r, o)
            db += e
            wb += w
    weight = np.maximum(weight, 1e-6)
    return d / weight, weight


def _improve(P, C, bt, bs, offs, weight, best):
    """Which candidates score strictly below `best`, and their scores.

    The same sum as _dist in the same order, but a candidate is dropped as soon
    as its partial score reaches `best`: every term is nonnegative, so it could
    only grow. The outcome is exactly that of scoring every candidate in full.
    """
    won, score = [], []
    last = len(offs) - 1
    for a in range(0, len(bt), _BLOCK):
        b = slice(a, a + _BLOCK)
        t, r, w, m = bt[b], bs[b], weight[b], best[b]
        sel = np.arange(a, a + len(t))
        d = np.zeros(len(t), dtype=np.float32)
        for k, o in enumerate(offs):
            d += _term(P, C, t, r, o)[0]
            if k == last or k % 4 == 3:
                alive = np.flatnonzero(d / w < m)
                if k == last or len(alive) < 0.85 * len(t):
                    sel, d, w, m, t, r = sel[alive], d[alive], w[alive], m[alive], t[alive], r[alive]
                    if not len(sel):
                        break
        won.append(sel)
        score.append(d / w)
    return np.concatenate(won), np.concatenate(score)


def _level(img, hole, valid_src, nnf, rng, half, iters, target, sharp, step, search):
    """One pyramid level: alternate nearest-patch search and voting."""
    H, W = hole.shape
    ty, tx = np.nonzero(target)
    n = len(ty)
    if n == 0:
        return img, nnf
    vy, vx = np.nonzero(valid_src)
    if len(vy) < 32:
        return img, nnf
    offs = _offsets(half, step)
    full = _offsets(half, 1)

    ny, nx = nnf
    cy, cx = ny[ty, tx].copy(), nx[ty, tx].copy()
    bad = ~valid_src[np.clip(cy, 0, H - 1), np.clip(cx, 0, W - 1)] | (cy < 0) | (cy >= H) | (cx < 0) | (cx >= W)
    if bad.any():
        pick = rng.integers(0, len(vy), int(bad.sum()))
        cy[bad], cx[bad] = vy[pick], vx[pick]
    dist_to_known = ndi.distance_transform_edt(hole)

    for it in range(iters):
        pad = np.pad(img, ((half, half), (half, half), (0, 0)), mode="edge")
        trust = min(0.6, 0.12 + 0.16 * it)
        cpad = np.pad(np.where(hole, trust, 1.0).astype(np.float32), ((half, half), (half, half)), mode="edge")
        Wp = pad.shape[1]
        P = np.zeros((pad.shape[0] * Wp, 4), dtype=pad.dtype)
        P[:, :3] = pad.reshape(-1, 3)
        C = cpad.reshape(-1)
        flat = [dy * Wp + dx for dy, dx in offs]
        origin = half * Wp + half
        bt = ty * Wp + tx + origin
        d, weight = _dist(P, C, bt, cy.astype(np.intp) * Wp + cx + origin, flat)

        def attempt(ok, ay, ax):
            """Move every target in `ok` whose candidate source is strictly better."""
            q = np.flatnonzero(ok)
            if not len(q):
                return
            by, bx = ay[q], ax[q]
            won, dn = _improve(P, C, bt[q], by.astype(np.intp) * Wp + bx + origin, flat, weight[q], d[q])
            sel = q[won]
            cy[sel], cx[sel], d[sel] = by[won], bx[won], dn

        ny[ty, tx], nx[ty, tx] = cy, cx

        # propagation: take a neighbour's match, shifted
        for s in (1, 2, 4, 8, 16):
            if s > max(H, W) // 4:
                break
            for dy, dx in ((0, 1), (1, 0), (0, -1), (-1, 0)):
                qy = np.clip(ty - dy * s, 0, H - 1)
                qx = np.clip(tx - dx * s, 0, W - 1)
                ay = ny[qy, qx] + dy * s
                ax = nx[qy, qx] + dx * s
                ok = (ay >= 0) & (ay < H) & (ax >= 0) & (ax < W)
                ok[ok] = valid_src[ay[ok], ax[ok]]
                # a candidate equal to the current match scores exactly d (same
                # pad, same arithmetic), so it can never win: skip it
                ok &= (ay != cy) | (ax != cx)
                if not ok.any():
                    continue
                attempt(ok, ay, ax)
                ny[ty, tx], nx[ty, tx] = cy, cx

        # random search around the current match, shrinking radius
        rad = float(search)
        while rad >= 1.0:
            ay = cy + rng.integers(-int(rad), int(rad) + 1, n)
            ax = cx + rng.integers(-int(rad), int(rad) + 1, n)
            ok = (ay >= 0) & (ay < H) & (ax >= 0) & (ax < W)
            ok[ok] = valid_src[ay[ok], ax[ok]]
            ok &= (ay != cy) | (ax != cx)
            if ok.any():
                attempt(ok, ay, ax)
            rad *= 0.5
        ny[ty, tx], nx[ty, tx] = cy, cx

        # vote: every patch that covers a hole pixel proposes a colour for it
        last = it == iters - 1
        sig = np.percentile(d, 60) + 1e-6
        wq = np.exp(-d / sig * (4.0 if (sharp and last) else 1.0)).astype(np.float32)
        wq *= np.power(1.25, -np.minimum(dist_to_known[ty, tx], 24)).astype(np.float32)
        wmap = np.zeros((H, W), dtype=np.float32)
        wmap[ty, tx] = wq + 1e-8
        hy, hx = np.nonzero(hole & io.dilate(target, half))
        acc = np.zeros((len(hy), 3), dtype=np.float32)
        wsum = np.zeros(len(hy), dtype=np.float32)
        # Flat gathers; a proposal from outside the image or from a non-target
        # pixel carries weight 0, and adding 0 leaves acc and wsum bit-for-bit
        # unchanged, so no per-offset boolean subsetting is needed.
        wflat, nyf, nxf = wmap.reshape(-1), ny.reshape(-1), nx.reshape(-1)
        imf = img.reshape(-1, 3)
        for dy, dx in full:
            qy, qx = hy - dy, hx - dx
            inside = (qy >= 0) & (qy < H) & (qx >= 0) & (qx < W)
            q = np.clip(qy, 0, H - 1) * W + np.clip(qx, 0, W - 1)
            w = wflat.take(q)
            w[~inside] = 0
            if not w.any():
                continue
            sy = np.clip(nyf.take(q) + dy, 0, H - 1)
            sx = np.clip(nxf.take(q) + dx, 0, W - 1)
            acc += imf.take(sy.astype(np.intp) * W + sx, axis=0) * w[:, None]
            wsum += w
        got = wsum > 0
        img = img.copy()
        img[hy[got], hx[got]] = acc[got] / wsum[got, None]
    return img, (ny, nx)


def fill(img, hole, source=None, patch=7, reach=None, quality=2, seed=0, search=None):
    """Fill `hole` (bool, True = unknown) in `img` (H x W x 3 float).

    source : optional bool mask of where paint may be copied from
    reach  : only the band of this many px inside the hole edge gets the full
             treatment; deeper pixels (never revealed by small motion) get a
             cheaper fill. None = treat the whole hole properly.
    search : how far (px) from a hole pixel paint may be fetched. Default: a
             few hundred px, so the fill uses nearby context first.
    Returns the filled image.
    """
    hole = hole.astype(bool)
    if not hole.any():
        return img.copy()
    H0, W0 = hole.shape
    rng = np.random.default_rng(seed)
    half = patch // 2

    # work on a crop around the hole: nearby paint is the most relevant
    bb = io.bbox(hole)
    span = max(bb[2] - bb[0], bb[3] - bb[1])
    margin = int(search or np.clip(span * 0.75, 96, 420))
    x0, y0 = max(0, bb[0] - margin), max(0, bb[1] - margin)
    x1, y1 = min(W0, bb[2] + margin), min(H0, bb[3] + margin)
    sub = img[y0:y1, x0:x1].astype(np.float32)
    hsub = hole[y0:y1, x0:x1]
    ssub = np.ones_like(hsub) if source is None else source[y0:y1, x0:x1].astype(bool)
    ssub = ssub & ~hsub

    rmax = float(ndi.distance_transform_edt(hsub).max())
    # a shallow pyramid: go too coarse and thin strips of context (a band of wall
    # between two things) vanish, leaving nothing true to copy from
    levels = int(np.clip(np.ceil(np.log2(max(rmax, 1.0) / 6.0)), 0, 3))
    while levels > 0 and min(sub.shape[:2]) / (2 ** levels) < 28:
        levels -= 1
    mult = 2 ** levels
    ph, pw = (-sub.shape[0]) % mult, (-sub.shape[1]) % mult
    real = np.ones(hsub.shape, dtype=bool)
    if ph or pw:
        sub = np.pad(sub, ((0, ph), (0, pw), (0, 0)), mode="edge")
        hsub = np.pad(hsub, ((0, ph), (0, pw)), mode="edge")
        ssub = np.pad(ssub, ((0, ph), (0, pw)), mode="constant")
        real = np.pad(real, ((0, ph), (0, pw)), mode="constant")

    pyr = [(sub, hsub, ssub)]
    for _ in range(levels):
        i, h, s = pyr[-1]
        i2, h2 = _down(i, h)
        s2 = s.reshape(s.shape[0] // 2, 2, s.shape[1] // 2, 2).all((1, 3))
        # A narrow, valid donor strip must not disappear merely because the
        # requested hole suggested a deeper pyramid. Work at the finest level
        # that still has observed donor paint.
        if not (s2 & ~h2).any():
            break
        pyr.append((i2, h2, s2))
    levels = len(pyr)-1

    cur = None
    nnf = None
    for li in range(levels, -1, -1):
        im, h, s = pyr[li]
        Hh, Ww = h.shape
        if cur is None:
            cur = diffuse_fill(im, h, soften=(1.5,), source=s)
            yy, xx = np.mgrid[0:Hh, 0:Ww]
            nnf = (yy.astype(np.int32), xx.astype(np.int32))
        else:
            up = np.repeat(np.repeat(cur, 2, axis=0), 2, axis=1)[:Hh, :Ww]
            cur = np.where(h[..., None], up, im)
            ny = np.repeat(np.repeat(nnf[0] * 2, 2, axis=0), 2, axis=1)[:Hh, :Ww]
            nx = np.repeat(np.repeat(nnf[1] * 2, 2, axis=0), 2, axis=1)[:Hh, :Ww]
            yy, xx = np.mgrid[0:Hh, 0:Ww]
            nnf = ((ny + (yy % 2)).astype(np.int32), (nx + (xx % 2)).astype(np.int32))
        half = (patch // 2) if li < max(2, levels) else max(1, patch // 2 - 1)
        inner = np.zeros_like(h)
        inner[half:Hh - half, half:Ww - half] = True
        valid = ndi.minimum_filter(s, size=2*half+1, mode="constant", cval=0).astype(bool) & inner & ~io.dilate(h, half + 0.5)
        target = io.dilate(h, half) & inner
        scale = 2 ** li
        if reach is not None and li <= 1:
            band = ndi.distance_transform_edt(h) <= max(reach / scale, half + 2)
            target &= io.dilate(band & h, half)
        n_t = int(target.sum())
        if li == 0:
            iters = {1: 1, 2: 2, 3: 3}.get(quality, 2)
        elif li == 1:
            iters = {1: 2, 2: 3, 3: 4}.get(quality, 3)
        else:
            iters = {1: 3, 2: 5, 3: 7}.get(quality, 5)
        step = 1 if n_t < 50000 else 2
        cur, nnf = _level(cur, h, valid, nnf, rng, half, iters, target, sharp=(li == 0),
                          step=step, search=max(Hh, Ww) / 2.0)

    cur = cur[:sub.shape[0] - ph if ph else None, :sub.shape[1] - pw if pw else None]
    out = img.copy()
    region = hole[y0:y1, x0:x1]
    patch_out = out[y0:y1, x0:x1]
    patch_out[region] = cur[region]
    return out
