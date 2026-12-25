"""Turn a rough outline into a precise mask.

The agent can see what a thing is and roughly where its outline runs, but it
cannot paint a pixel-accurate mask. These functions close that gap:

  snap()  - GrabCut-style graph cut started from a rough polygon
  key()   - soft matte for thin or wispy things (twigs, hair, lettering)
  wand()  - flood selection for flat-colour art
  soften()- edge-aware soft alpha from a hard mask
"""
import numpy as np
from scipy import ndimage as ndi
from scipy import sparse
from scipy.sparse import csgraph

from . import imgops as io


# ---------------------------------------------------------------- colour models

def _kmeans(x, k, rng, iters=8):
    n = len(x)
    if n <= k:
        return np.arange(n) % k
    cent = x[rng.choice(n, k, replace=False)].copy()
    lab = np.zeros(n, dtype=np.int64)
    for _ in range(iters):
        d = ((x[:, None, :] - cent[None]) ** 2).sum(-1)
        lab = d.argmin(1)
        for j in range(k):
            sel = lab == j
            if sel.any():
                cent[j] = x[sel].mean(0)
            else:
                cent[j] = x[rng.integers(n)]
    return lab


class _GMM(object):
    def __init__(self, x, k, rng):
        if len(x) > 6000:
            x = x[rng.choice(len(x), 6000, replace=False)]
        k = max(1, min(k, len(x) // 8 or 1))
        lab = _kmeans(x, k, rng)
        self.w, self.mu, self.icov, self.logdet = [], [], [], []
        for j in range(k):
            pts = x[lab == j]
            if len(pts) < 4:
                continue
            mu = pts.mean(0)
            cov = np.cov((pts - mu).T) + np.eye(3) * 2e-4
            self.w.append(len(pts) / float(len(x)))
            self.mu.append(mu)
            self.icov.append(np.linalg.inv(cov))
            self.logdet.append(np.log(np.linalg.det(cov)))
        if not self.w:
            mu = x.mean(0)
            self.w, self.mu = [1.0], [mu]
            self.icov, self.logdet = [np.eye(3) / 0.01], [np.log(0.01 ** 3)]

    def nll(self, x):
        """Negative log likelihood per row of x (N x 3)."""
        best = None
        for w, mu, icov, ld in zip(self.w, self.mu, self.icov, self.logdet):
            d = x - mu
            m = np.einsum("ni,ij,nj->n", d, icov, d)
            ll = np.log(w) - 0.5 * ld - 0.5 * m
            best = ll if best is None else np.logaddexp(best, ll)
        return -best


# ---------------------------------------------------------------- graph cut

def _min_cut(cost_fg, cost_bg, img, hard_fg, hard_bg, gamma):
    """Label each pixel fg/bg minimising unary + contrast-sensitive smoothness."""
    h, w = cost_fg.shape
    n = h * w
    idx = np.arange(n).reshape(h, w)
    S = 1000.0
    BIG = int(1e8)

    rows, cols, caps = [], [], []
    diffs = []
    pairs = [((slice(None), slice(0, w - 1)), (slice(None), slice(1, w)), 1.0),
             ((slice(0, h - 1), slice(None)), (slice(1, h), slice(None)), 1.0),
             ((slice(0, h - 1), slice(0, w - 1)), (slice(1, h), slice(1, w)), 1.4142),
             ((slice(0, h - 1), slice(1, w)), (slice(1, h), slice(0, w - 1)), 1.4142)]
    for a, b, _ in pairs:
        diffs.append(((img[a] - img[b]) ** 2).sum(-1))
    mean_d = np.concatenate([d.ravel() for d in diffs]).mean() + 1e-8
    beta = 1.0 / (2.0 * mean_d)
    for (a, b, dist), d in zip(pairs, diffs):
        wgt = gamma * np.exp(-beta * d) / dist
        c = np.maximum((wgt * S).astype(np.int64), 1).ravel()
        ia, ib = idx[a].ravel(), idx[b].ravel()
        rows += [ia, ib]
        cols += [ib, ia]
        caps += [c, c]

    src, snk = n, n + 1
    cs = np.clip(cost_bg * S, 0, 5e6).astype(np.int64).ravel()   # source -> p : pay if p ends up background
    ct = np.clip(cost_fg * S, 0, 5e6).astype(np.int64).ravel()   # p -> sink   : pay if p ends up foreground
    hf, hb = hard_fg.ravel(), hard_bg.ravel()
    cs[hf], ct[hf] = BIG, 0
    cs[hb], ct[hb] = 0, BIG
    allp = np.arange(n)
    rows += [np.full(n, src), allp]
    cols += [allp, np.full(n, snk)]
    caps += [cs, ct]

    r = np.concatenate(rows)
    c = np.concatenate(cols)
    v = np.concatenate(caps).astype(np.int32)
    keep = v > 0
    g = sparse.csr_matrix((v[keep], (r[keep], c[keep])), shape=(n + 2, n + 2), dtype=np.int32)
    res = csgraph.maximum_flow(g, src, snk)
    resid = (g - res.flow).tocsr()
    resid.data[resid.data < 0] = 0
    resid.eliminate_zeros()
    reach = csgraph.breadth_first_order(resid, src, directed=True, return_predecessors=False)
    lab = np.zeros(n + 2, dtype=bool)
    lab[reach] = True
    return lab[:n].reshape(h, w)


def snap(rgb, init, keep=None, drop=None, tol=None, iters=3, work=380, gamma=30.0,
         prior=0.6, seed=0):
    """Refine a rough mask to the object's real edge.

    rgb   : H x W x 3 float image
    init  : H x W bool, the rough outline filled in
    keep  : H x W bool, pixels that are certainly the object (optional)
    drop  : H x W bool, pixels that are certainly not (optional)
    tol   : how far (px) the true edge may be from the rough outline.
            Default scales with the object's size.
    Returns a bool mask at full resolution.
    """
    H, W = init.shape
    bb = io.bbox(init)
    if bb is None:
        return init.copy()
    x0, y0, x1, y1 = bb
    diag = float(np.hypot(x1 - x0, y1 - y0))
    if tol is None:
        tol = float(np.clip(0.035 * diag, 5, 36))
    pad = int(tol * 2 + 8)
    x0, y0, x1, y1 = max(0, x0 - pad), max(0, y0 - pad), min(W, x1 + pad), min(H, y1 + pad)
    sub = rgb[y0:y1, x0:x1]
    m0 = init[y0:y1, x0:x1]
    k_ = keep[y0:y1, x0:x1] if keep is not None else np.zeros_like(m0)
    d_ = drop[y0:y1, x0:x1] if drop is not None else np.zeros_like(m0)

    sh, sw = m0.shape
    s = min(1.0, work / float(max(sh, sw)))
    if s < 1.0:
        size = (max(8, int(round(sw * s))), max(8, int(round(sh * s))))
        sub_s = io.resize(sub, size, io.Image.BILINEAR)
        m_s = io.resize(m0, size, io.Image.NEAREST)
        k_s = io.resize(k_, size, io.Image.NEAREST) if k_.any() else np.zeros(size[::-1], bool)
        d_s = io.resize(d_, size, io.Image.NEAREST) if d_.any() else np.zeros(size[::-1], bool)
    else:
        sub_s, m_s, k_s, d_s = sub, m0, k_, d_
    t = max(2.0, tol * s)

    din = ndi.distance_transform_edt(m_s)
    dout = ndi.distance_transform_edt(~m_s)
    sure_fg = (din > t) | k_s
    sure_bg = ((dout > t) | d_s) & ~k_s
    sure_fg &= ~d_s
    signed = np.where(m_s, din, -dout) / t          # +1 well inside .. -1 well outside

    lab_img = io.rgb_to_lab(sub_s)
    x = lab_img.reshape(-1, 3).astype(np.float64)
    rng = np.random.default_rng(seed)
    cur = m_s.copy()
    cur[sure_fg] = True
    cur[sure_bg] = False
    for _ in range(iters):
        fg_px, bg_px = x[cur.ravel()], x[~cur.ravel()]
        if len(fg_px) < 16 or len(bg_px) < 16:
            break
        gf, gb = _GMM(fg_px, 5, rng), _GMM(bg_px, 5, rng)
        cf = gf.nll(x).reshape(cur.shape)
        cb = gb.nll(x).reshape(cur.shape)
        # weak pull toward the rough outline where colour cannot decide
        cf = cf + prior * np.clip(-signed, 0, 1.5)
        cb = cb + prior * np.clip(signed, 0, 1.5)
        base = np.minimum(cf, cb)
        new = _min_cut(cf - base, cb - base, lab_img, sure_fg, sure_bg, gamma)
        if (new != cur).mean() < 0.002:
            cur = new
            break
        cur = new

    if s < 1.0:
        up = io.resize(cur.astype(np.float32), (sw, sh), io.Image.BILINEAR)
        g = io.guided_filter(io.luma(sub), up, max(2, int(round(1.5 / s))), 1e-3)
        cur_full = g > 0.5
    else:
        cur_full = cur
    cur_full = (cur_full | k_) & ~d_
    out = np.zeros((H, W), dtype=bool)
    out[y0:y1, x0:x1] = cur_full
    return out


# ---------------------------------------------------------------- other selectors

def wand(rgb, seeds, tol=0.08, limit=None, contiguous=True):
    """Flood selection: everything within `tol` (Lab distance) of the seed colours.

    Suits flat-colour illustration. `limit` optionally confines it to a region.
    """
    lab = io.rgb_to_lab(rgb)
    h, w = lab.shape[:2]
    close = np.zeros((h, w), dtype=bool)
    pts = []
    for sx, sy in seeds:
        sx, sy = int(np.clip(round(sx), 0, w - 1)), int(np.clip(round(sy), 0, h - 1))
        # the median of the 3x3 around the seed: a seed on a thin line still reads the line's colour
        ref = np.median(lab[max(0, sy - 1):sy + 2, max(0, sx - 1):sx + 2].reshape(-1, 3), axis=0)
        close |= np.sqrt(((lab - ref) ** 2).sum(-1)) <= tol
        pts.append((sx, sy))
    if limit is not None:
        close &= limit
    if not contiguous:
        return close
    lab_, _ = ndi.label(close, structure=np.ones((3, 3)))
    ids = set(int(lab_[y, x]) for x, y in pts if lab_[y, x] > 0)
    return np.isin(lab_, list(ids)) if ids else np.zeros((h, w), dtype=bool)


def key_tone(rgb, region, tone="dark", radius=10, gain=1.0, floor=0.04):
    """Soft matte for thin structures that are darker or lighter than what is
    behind them (bare twigs on sky, white lettering, ripple lines).

    Estimates the local backdrop by a morphological closing/opening of the
    luminance, then measures how far each pixel departs from it.
    Returns float alpha 0..1 (zero outside `region`).
    """
    L = io.luma(rgb)
    size = 2 * int(radius) + 1
    if tone == "dark":
        back = ndi.grey_closing(L, size=(size, size))
        diff = back - L
    else:
        back = ndi.grey_opening(L, size=(size, size))
        diff = L - back
    back = io.gaussian(back, radius * 0.5)
    inside = diff[region]
    if inside.size == 0:
        return np.zeros_like(L)
    span = np.percentile(inside, 99.0)
    # A brushy ground departs from its own backdrop too: all over the region, a little. Thin things cover a small
    # part of it, so the median is the ground's grain, and three times that is above nearly all of it (the 99.9th
    # percentile on woven and brushed grounds). Left in, the grain is lifted as a faint veil that travels with the
    # layer and makes the whole region a hole to repaint. Only when the grain is clearly below the strokes: a
    # region that is mostly stroke has no such median, and keeps the plain floor. Flat art has no grain: unchanged.
    grain = 3.0 * float(np.median(inside))
    if grain < 0.25 * span:
        floor = max(floor, grain)
    a = np.clip((diff - floor) / max(span * 0.6 - floor, 1e-3), 0, 1) * gain
    a = np.clip(a, 0, 1)
    a[~region] = 0
    return a.astype(np.float32)


def key_color(rgb, region, like, unlike=None, tol=0.10, soft=0.08, cap=None):
    """Soft matte by colour: pixels resembling the `like` samples.

    A sample is either a point [x, y] in the picture or a colour [r, g, b]
    (0..255). With `unlike` samples the matte is relative: a pixel belongs if
    it is nearer to a like-colour than to any unlike-colour.
    """
    lab = io.rgb_to_lab(rgb)
    h, w = lab.shape[:2]

    def sample(pts):
        out = []
        for p in pts:
            if len(p) == 3:
                out.append(io.rgb_to_lab(np.array([[p]], dtype=np.float32) / 255.0)[0, 0])
                continue
            px, py = int(np.clip(round(p[0]), 0, w - 1)), int(np.clip(round(p[1]), 0, h - 1))
            out.append(lab[max(0, py - 1):py + 2, max(0, px - 1):px + 2].reshape(-1, 3).mean(0))
        return np.array(out)

    def mind(refs):
        d = None
        for r in refs:
            dd = np.sqrt(((lab - r) ** 2).sum(-1))
            d = dd if d is None else np.minimum(d, dd)
        return d

    df = mind(sample(like))
    if unlike:
        db = mind(sample(unlike))
        a = io.smoothstep(0.5 - soft * 2, 0.5 + soft * 2, db / (df + db + 1e-6))
        if cap:                              # and never farther than this from a like-colour
            a = a * (1.0 - io.smoothstep(cap, cap + soft, df))
    else:
        a = 1.0 - io.smoothstep(tol, tol + soft, df)
    a = a.astype(np.float32)
    a[~region] = 0
    return a


def soften(rgb, mask, feather=1.0, radius=None, fade=True):
    """Hard mask -> soft alpha that follows the picture's own edges.

    A guided filter lets the alpha fall off along real edges (so brush hairs
    and deckled watercolour edges keep their shape) instead of a uniform blur.
    With `fade`, an edge that fades out farther than that is followed to its end.
    """
    m = mask.astype(np.float32)
    if feather <= 0:
        return m
    r = int(radius or max(2, round(feather * 2.0)))
    # The result is only kept within r + 1 of the mask, and the filter looks 2r further:
    # a small object in a large picture need not filter the whole picture.
    at = io.support(mask, 3 * r + 2)
    if at is None:
        return m
    a = np.zeros_like(m)
    a[at] = io.guided_filter_color(rgb[at], m[at], r, 2e-3)
    a = np.clip((a - 0.08) / 0.84, 0, 1)
    # never grow far beyond the hard mask, never eat far into it
    grow = io.dilate(mask, r + 1)
    core = io.erode(mask, r + 1)
    a = np.where(grow, a, 0.0)
    a = np.where(core, 1.0, a)
    a = a.astype(np.float32)
    return _fading_edge(rgb, mask, a, r) if fade else a


def _fading_edge(rgb, mask, a, r):
    """Follow an edge that fades out farther than the feather reaches (a wet wash, a soft or blurred edge).

    The feather stops r + 1 px outside the mask. Paint that fades on beyond it stays on the plate as a pale
    outline while the layer leaves with a cut edge. So outside the mask each pixel is placed on the line from the
    bare ground farther out to the solid paint inside; how far it has moved toward the paint is its coverage.
    That alone is no proof of paint: a ring of in-between colour, a shadow, a glow or a graded ground beside a
    crisp edge read as coverage too. So only the stretches of the outline whose coverage is one gradual fall are
    followed (`_fading_stretches`), and everywhere else the alpha stays exactly as it was. Coverage must also
    exceed what the ground's own grain reads as, and it can only fall with distance from the mask, so a neighbour
    of like colour a few px away is not taken along.
    """
    R = 8 * r
    at = io.support(mask, 3 * R)
    m, P, a_in = mask[at], np.asarray(rgb[at], np.float32), a[at]
    dout, near = ndi.distance_transform_edt(~m, return_indices=True)
    din = ndi.distance_transform_edt(m)
    core = din > r + 1
    far = (dout > R) & (dout <= R + 2 * r + 3)
    band = (dout > 0) & (dout <= R)
    if not core.any() or not far.any() or not band.any():
        return a

    def spread(v, w):                     # normalised twice-box average of v where w, reaching 2R
        return io.box(io.box(v * w[..., None] if v.ndim == 3 else v * w, R), R)
    wf, wc = far.astype(np.float32), core.astype(np.float32)
    nf, nc = np.maximum(spread(wf, 1.0), 1e-6), np.maximum(spread(wc, 1.0), 1e-6)
    seen = (nf > 1e-4) & (nc > 1e-4)
    B = spread(P, wf) / nf[..., None]
    F = spread(P, wc) / nc[..., None]
    F -= B
    P = P - B                             # (a new array: P was the picture itself)
    contrast = np.maximum((F * F).sum(-1), 1e-4)
    raw = np.clip((P * F).sum(-1) / contrast, -1, 1.5)
    # how far the bare ground's own texture strays from its mean, in any colour, as a part of paint against ground
    rough = np.sqrt(np.maximum(spread((P * P).sum(-1) / contrast, wf) / nf, 0))
    del B, F, P, contrast
    t = io.gaussian(np.where(seen, np.clip(raw, -1, 1), 0), 1.0)     # a fade is smooth; much of the grain is not
    # The same measure on the bare ground itself says how much of it is only grain (or a neighbour: then it is large)
    noise = 2.5 * np.sqrt(np.maximum(spread(t * t, wf) / nf, 0)) + 0.01
    tail = np.where(seen & band, np.clip(t, 0, 1) * io.smoothstep(1.0, 1.5, t / noise), 0).astype(np.float32)
    del t, noise
    fades = _fading_stretches(raw, tail, rough, seen, m, dout, din, near, r, R)
    if fades is None:
        return a
    # only falling with distance from the mask: what rises again farther out is something else
    limit, grown = np.maximum(tail * fades, m), m.astype(np.float32)
    for _ in range(R + 1):
        grown = np.minimum(limit, ndi.maximum_filter(grown, size=3))
    out = a.copy()
    out[at] = np.where(band, np.maximum(a_in, grown), a_in)
    return out


def _fading_stretches(t, tail, rough, seen, m, dout, din, near, r, R):
    """Where the outline truly fades: 0..1 for every pixel, read at its nearest outline pixel; None if nowhere.

    One object can have a hard side and a fading one, so the outline is judged stretch by stretch. It is divided
    into cells of R/2 px; a stretch is a cell with the eight around it. Every pixel from r + 1 px inside the mask
    out to twice the ring the ground was read from belongs to the cell of its nearest outline pixel, and the
    stretch's coverage is laid out against the distance from the mask, px by px, as the median of its pixels: a
    step stays a step however the outline wanders, which a mean would blur into a ramp. `_one_fall` then says
    whether that profile is a fade. A side fades, not a stretch here and there: a fading stretch counts only
    where most of the stretches about it (5 x 5 cells) fade too.
    """
    c, kin, kout, nl = max(R // 2, 4), r + 1, R + 4 * r + 6, 56
    K = kin + kout + 1
    sd = np.where(m, 1 - din, dout)                  # 0, -1, ... going in from the outline pixel; 1, 2, ... going out
    ys, xs = np.nonzero(seen & (sd > -kin - 0.5) & (sd < kout + 0.5))
    if len(ys) == 0:
        return None
    ch, cw = m.shape[0] // c + 1, m.shape[1] // c + 1
    cell = (near[0][ys, xs] // c) * cw + near[1][ys, xs] // c
    order = np.argsort(cell, kind="stable")
    ys, xs, cell = ys[order], xs[order], cell[order]
    k = np.rint(sd[ys, xs]).astype(np.intp) + kin
    # Only where some pixel just beyond the feather stands clear of the grain is there anything to follow.
    just = (k > kin + r + 1) & (k <= kin + r + 3)
    lit = np.bincount(cell[just & (tail[ys, xs] >= 0.05)], minlength=ch * cw).reshape(ch, cw) > 0
    if not lit.any():
        return None
    lit = ndi.maximum_filter(lit, 3)

    def stretch(v):                                  # a sum over each cell and the eight around it
        return ndi.uniform_filter(v, 3, mode="constant") * 9.0
    # what the ground's own texture reads as where the tail begins
    grain = (stretch(np.bincount(cell[just], rough[ys[just], xs[just]], ch * cw).reshape(ch, cw))
             / np.maximum(stretch(np.bincount(cell[just], minlength=ch * cw).reshape(ch, cw).astype(np.float64)), 1))
    lv = np.clip((t[ys, xs] + 0.2) * 40, 0, nl - 1).astype(np.intp)          # levels 0.025 wide, -0.2 .. 1.2
    fades = np.zeros((ch, cw), bool)
    rows = max(1, 3000000 // (cw * K * nl) - 2)      # a few rows of cells at a time: the histograms are large
    for y0 in range(0, ch, rows):
        y1 = min(y0 + rows, ch)
        if not lit[y0:y1].any():
            continue
        ya, yb = max(y0 - 1, 0), min(y1 + 1, ch)
        lo, hi = np.searchsorted(cell, [ya * cw, yb * cw])
        hist = np.zeros((yb - ya + 2, cw + 2, K, nl), np.float32)
        hist[1:-1, 1:-1] = np.bincount(((cell[lo:hi] - ya * cw) * K + k[lo:hi]) * nl + lv[lo:hi],
                                       minlength=(yb - ya) * cw * K * nl).reshape(yb - ya, cw, K, nl)
        j = y0 - ya + 1
        win = sum(hist[j + dy:j + dy + y1 - y0, 1 + dx:1 + dx + cw] for dy in (-1, 0, 1) for dx in (-1, 0, 1))
        del hist
        win = win.reshape(-1, K, nl)
        cum = np.cumsum(win, -1)
        n = cum[..., -1]
        i = np.minimum((cum < 0.5 * n[..., None]).sum(-1), nl - 1)
        below = np.take_along_axis(cum, np.maximum(i - 1, 0)[..., None], -1)[..., 0] * (i > 0)
        here = np.take_along_axis(win, i[..., None], -1)[..., 0]
        p = -0.2 + (i + (0.5 * n - below) / np.maximum(here, 1)) / 40.0        # the median, straight across its level
        del win, cum
        fades[y0:y1] = _one_fall(p, grain[y0:y1].ravel(), n >= 5, r, R, kin).reshape(y1 - y0, cw)
    used = np.bincount(cell, minlength=ch * cw).reshape(ch, cw) > 0             # the cells the outline runs through
    fades &= lit & used
    if not fades.any():
        return None
    score, used = fades.astype(np.float32), used.astype(np.float32)

    def share(size):                                 # of the cells about a cell that the outline runs through
        both = [ndi.uniform_filter(v, size, mode="constant") for v in (score, used)]
        return both[0] / np.maximum(both[1], 1e-6)
    score *= share(5) > 0.5
    if not score.any():
        return None
    # neighbouring stretches blend into each other along the outline
    return ndi.map_coordinates(share(3), [near[0] / c - 0.5 + 0.5 / c, near[1] / c - 0.5 + 0.5 / c], order=1,
                               mode="nearest").astype(np.float32)


def _one_fall(p, grain, enough, r, R, kin):
    """Which coverage profiles are one gradual fall from the paint to the bare ground: a fading edge.

    A row of p is a stretch of outline: its coverage px by px, from `kin` px inside the mask (column 0) outwards,
    past the band that may be followed (R px) and the ring the ground was read from (2r + 3 px) to as far again.
    `grain` is what the ground's own texture reads as there; `enough` says which columns hold enough pixels.
    Every test keeps out something that is not a fade and was taken for one (see the tests' cases):
    """
    K = p.shape[1]
    ring = kin + R + 1
    ok = enough[:, kin:ring + r + 1].all(1)
    for j in range(kin - 1, -1, -1):                 # a thin part has no depth; the picture's border has no far side
        p[:, j] = np.where(enough[:, j], p[:, j], p[:, j + 1])
    for j in range(ring + r + 1, K):
        p[:, j] = np.where(enough[:, j], p[:, j], p[:, j - 1])
    idx, rows = np.arange(K), np.arange(len(p))
    e = np.where(idx < ring + 2 * r + 3, p, -1)                                # the profile as it falls going out,
    e = np.maximum.accumulate(e[:, ::-1], 1)[:, ::-1]                          # as far as the ground's ring
    top = np.where(e >= 0.85, idx, 0).max(1)                                   # the last px still solid paint
    end = np.where(e < 0.10, idx, K).min(1)                                    # the first px that is ground
    last = np.minimum(end, K - 1)
    long = np.maximum(end - top, 1)
    whole = (e[rows, top] - e[rows, last]) / long                              # the fall's mean rate, per px
    zone = (idx >= top[:, None]) & (idx < end[:, None])
    one = np.zeros_like(e)
    one[:, 1:] = e[:, :-1] - e[:, 1:]
    two = np.zeros_like(e)                                                     # the fall over 2 px: half the noise of 1
    two[:, :-2] = np.where(zone[:, :-2] & zone[:, 1:-1], e[:, :-2] - e[:, 2:], 0)
    left, right = np.maximum.accumulate(two, 1), np.maximum.accumulate(two[:, ::-1], 1)[:, ::-1]
    half = 0.5 * (e[rows, top] + e[rows, last])
    h = np.where(zone & (e >= half[:, None]), idx, 0).max(1)
    halfway = (h + (e[rows, h] - half) / np.maximum(e[rows, h] - e[rows, np.minimum(h + 1, K - 1)], 1e-6) - top) / long
    beyond = p[:, kin + r + 2]
    return np.logical_and.reduce([
        ok,
        # There is paint just beyond the feather, and more of it than the ground's texture: on a brushy ground
        # repainting the wider band costs more than the pale outline it would remove.
        beyond >= 0.05, grain <= beyond,
        # Just inside the mask the paint is mostly there (not: the selection's edge runs through a graded ground).
        # It falls from the mask on, not after a plateau (a rim of like colour), and eases into the fall: no step
        # down from the solid paint (a crisp edge, then a ramp: a filled hole beside it, a glow).
        e[:, 0] >= 0.4, top <= kin + r + 1,
        np.where(idx <= top[:, None] + 1, one, 0).max(1) < np.maximum(1.5 * whole, 0.08),
        # No part of it is twice as steep as the whole (a step with a tail: a crisp edge on a shadow or a graded
        # ground), and half of it is done about halfway out (early: a step first; late: a plateau first).
        0.5 * two.max(1) <= 2.0 * whole, (halfway >= 0.3) & (halfway <= 0.6),
        # It has one steepest place, not two with a flat between (a ring of in-between colour), and never rises again.
        ~(zone[:, :-2] & zone[:, 1:-1] & (two < 0.5 * np.minimum(left, right))[:, :-2]).any(1),
        np.where(idx < ring, e - p, 0).max(1) <= 0.08,
        # It is over well inside the band, with hardly anything left beyond, and the ground past it is level: a
        # ground that goes on changing is graded, or the fade is not over, and neither can be told from paint.
        end <= ring - r - 2, np.where((idx >= end[:, None]) & (idx < ring), p, 0).sum(1) * whole <= 0.06,
        np.abs(p[:, ring:ring + 2 * r + 3].mean(1) - p[:, ring + 2 * r + 3:].mean(1)) <= 0.04])


def shade_match(rgb, samples, tolerance=0.20):
    """Match chromatic direction across lightness/shadow changes.

    This is only an additional seed gate inside a semantic region. It must not
    infer object identity from hue or turn arbitrary unlike colours opaque.
    Near-grey references cannot establish a useful chromatic direction.
    """
    low = rgb.min(-1,keepdims=True)
    span = rgb.max(-1,keepdims=True)-low
    chroma = (rgb-low)/np.maximum(span,1e-6)
    best = np.full(rgb.shape[:2],np.inf,np.float32)
    h,w = rgb.shape[:2]
    for sample in samples:
        if len(sample)==3:
            ref = np.asarray(sample,np.float32)/255
        else:
            x,y = int(np.clip(round(sample[0]),0,w-1)),int(np.clip(round(sample[1]),0,h-1))
            ref = rgb[y,x]
        width = float(np.ptp(ref))
        if width < 0.03:
            continue
        direction = (ref-ref.min())/width
        best = np.minimum(best,np.sqrt(((chroma-direction)**2).sum(-1)))
    confidence = 1-io.smoothstep(tolerance,tolerance+0.10,best)
    return np.where(span[...,0]>=0.015,confidence,0).astype(np.float32)


def matte(rgb, region, initial, keep=None, drop=None, radius=4.0, residual=0.035):
    """Local colour-line matting inside an author-owned semantic region.

    The selector confidence is not physical opacity. Opaque foreground and
    background samples come from the observed source, never the inpainted
    plate. Several spatially local F/B pairs allow different backgrounds.
    keep/drop are definite opaque-foreground/background scribbles. region is
    the maximum support, including anticipated soft edges. A missing leaf or
    a fully translucent object without foreground samples is not inferable.
    """
    from scipy.spatial import cKDTree
    region = np.asarray(region, bool)
    initial = np.clip(initial, 0, 1).astype(np.float32)
    keep = np.zeros_like(region) if keep is None else keep.astype(bool)
    drop = np.zeros_like(region) if drop is None else drop.astype(bool)
    if (keep & drop).any():
        raise ValueError("matte foreground and background seeds overlap")
    initial = np.where(region & ~drop, initial, 0)
    initial[keep & region] = 1
    radius = max(1.0, float(radius))
    footprint = initial > 0.02
    core = io.erode(initial > 0.98, 1.5) | (keep & region)
    if not core.any():
        core = (initial > 0.9) | (keep & region)
    if not core.any():
        return initial
    support = io.dilate(footprint, radius) & region & ~drop
    bg = (~io.dilate(footprint, radius)) | drop
    if not bg.any():
        raise ValueError("matte needs observed background outside its support")
    unknown = support & ~core
    if not unknown.any():
        return np.where(region & ~drop, initial, 0).astype(np.float32)
    fy, fx = np.nonzero(core)
    by, bx = np.nonzero(bg)
    uy, ux = np.nonzero(unknown)
    fcoords = np.stack([fy, fx], -1).astype(np.float32)
    bcoords = np.stack([by, bx], -1).astype(np.float32)
    ftree, btree = cKDTree(fcoords), cKDTree(bcoords)
    out = np.zeros_like(initial)
    out[core] = 1
    offsets = np.array([[0,0],[-radius*2,0],[radius*2,0],[0,-radius*2],[0,radius*2]], np.float32)
    for start in range(0, len(uy), 12000):
        y, x = uy[start:start+12000], ux[start:start+12000]
        q = np.stack([y,x],-1).astype(np.float32)
        _, fi = ftree.query(q[:,None,:] + offsets[None,:,:], k=1)
        _, bi = btree.query(q[:,None,:] + offsets[None,:,:], k=1)
        F, B, P = rgb[fy[fi],fx[fi]], rgb[by[bi],bx[bi]], rgb[y,x]
        best = np.full(len(q), np.inf, np.float32)
        value = initial[y,x].copy()
        best_residual = best.copy()
        for f in range(F.shape[1]):
            for b in range(B.shape[1]):
                delta = F[:,f]-B[:,b]
                contrast = (delta*delta).sum(-1)
                a = np.clip(((P-B[:,b])*delta).sum(-1)/np.maximum(contrast,1e-8),0,1)
                err = ((P-(a[:,None]*F[:,f]+(1-a[:,None])*B[:,b]))**2).mean(-1)
                fd = np.linalg.norm(fcoords[fi[:,f]]-q,axis=-1)
                bd = np.linalg.norm(bcoords[bi[:,b]]-q,axis=-1)
                score = err + 0.00004*(a*fd+(1-a)*bd)/radius
                score += np.where(contrast<0.0025,0.02,0)
                take = score < best
                best[take],value[take],best_residual[take] = score[take],a[take],err[take]
        # Model mismatch is uncertainty, not evidence of opacity.
        reliable = best_residual <= residual*residual
        out[y,x] = np.where(reliable,value,initial[y,x])
    out[drop | ~region] = 0
    return np.clip(out,0,1).astype(np.float32)
