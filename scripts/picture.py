#!/usr/bin/env python3
"""Picture-side tools for the living-picture skill.

  prepare  re-encode the source picture into a working copy (strips metadata,
           caps the size); every later coordinate refers to this copy
  look     the picture (or a zoomed crop) with a labelled pixel grid, so that
           coordinates can be read off by eye
  cut      run a layer plan: lift layers front to back, fill what they hid,
           write review sheets
  bundle   assemble a scene (scene.json + cut layers) into a playable page
  sheet    lay frames out as one contact sheet, optionally with a motion map or a rhythm chart
  diff     compare two images, e.g. the frame at 0 s against the picture
  measure  rows, blobs (eye centres and ready blink masks) or an outline polygon of what passes a tone/colour rule
  palette  colours at points, or the main colours of a region, ready for like/unlike lists
  inspect  a cut layer over several grounds next to what it uncovers, or each of its pieces alone
  vision   macOS only: Apple Vision starting points (subject/person masks, eyes, heads, joints, text, saliency)
  dewatermark  find and remove a share-platform watermark (e.g. Xiaohongshu) before preparing; writes a review sheet
  rectify  a casual photo of a painting: crop to it, undo perspective and lens, even out light, remove a colour cast

Run any command with --help. Needs Python 3.9+, numpy, scipy, Pillow.
Each prints one JSON object. When it cannot do the job that object is {"error": "..."}, one line saying what is wrong
and what to do, and the exit code is not 0; with stdout redirected the line is on stderr too. LIVING_PICTURE_DEBUG=1
shows the Python traceback instead.
"""
import argparse
import contextlib
import errno
import json
import os
import sys

sys.dont_write_bytecode = True     # the skill folder may be shared or read-only: no __pycache__ inside it
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lp import errors  # noqa: E402  (standard library only: usable before numpy is known to be there)


def _j(o):
    return json.dumps(o, ensure_ascii=False)


def _tell(msg):
    """The line on stderr as well when stdout goes somewhere else (> x.json), or a person at a terminal sees nothing.
    Not when both are one stream (2>&1): whoever reads that wants the JSON alone. Nor in a step of `living-picture new`,
    which says the line itself."""
    try:
        if not (sys.stdout.isatty() or os.environ.get("LIVING_PICTURE_WITHIN") or
                os.path.samestat(os.fstat(sys.stdout.fileno()), os.fstat(sys.stderr.fileno()))):
            sys.stderr.write((msg if msg.startswith("picture.py") else "picture.py: " + msg) + "\n")
            sys.stderr.flush()
    except (OSError, ValueError, AttributeError):      # a stream that is closed, or no file at all
        pass


def _fail(msg, code=2):
    _tell(msg)
    print(_j({"error": msg}))
    sys.exit(code)


def _need():
    if sys.version_info < (3, 9):
        _fail("these tools need Python 3.9 or newer and %s is %s: set LIVING_PICTURE_PYTHON to a newer python3"
              % (sys.executable, sys.version.split()[0]))
    try:
        import numpy  # noqa: F401
        import scipy  # noqa: F401
        import PIL  # noqa: F401
    except Exception as e:
        _fail("this Python (%s) cannot load a package the tools need (%s). `living-picture doctor` gives the command "
              "that installs numpy, scipy and pillow for it" % (sys.executable, e))


class _Parser(errors.Parser):
    def refuse(self, msg):
        _fail(msg)


def _at_least(low, kind=int):
    """An argparse type: a number not below low. Where 0 has always meant "choose for me", low is 0."""
    def read(text):
        try:
            v = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError("%r is not a%s number" % (text, " whole" if kind is int else ""))
        if not v >= low:
            raise argparse.ArgumentTypeError("%s: must be at least %g" % (text, low))
        return v
    return read


def _given(option, text, like, none=False):
    """The JSON given to an option, checked against an example of its shape: [[x, y], ...] and the like, with at least as
    many entries. none: an empty list will do as well."""
    def fits(v, e):
        if isinstance(e, list):
            return isinstance(v, list) and len(v) >= len(e) and all(fits(x, e[min(i, len(e) - 1)]) for i, x in enumerate(v))
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    try:
        v = json.loads(text)
    except ValueError:
        v = None
    if not (none and v == []) and not (v and fits(v, like)):
        raise ValueError("%s must be JSON like %s, not %s" % (option, _j(like), text))
    return v


def _json_file(path, what, needs, hint):
    """A hand-written JSON file as a dict that has the key `needs`; where the typo is, if it is not JSON."""
    try:
        with open(path, encoding="utf-8") as f:
            o = json.load(f)
    except OSError as e:
        _fail("cannot read the %s: %s" % (what, errors.plain(e, path)))
    except UnicodeDecodeError:
        _fail("%s is not a %s: it is not a text file" % (path, what))
    except ValueError as e:               # a typo in hand-written JSON: say where, not a traceback
        _fail("%s is not valid JSON: %s" % (path, e))
    if not isinstance(o, dict) or needs not in o:
        _fail('%s is not a %s: it has no "%s" (%s)' % (path, what, needs, hint))
    return o


@contextlib.contextmanager
def _whole(*paths):
    """Hidden names beside these files, renamed into place when the block has succeeded: a full disk, a crash or a kill
    never leaves half a file under a finished name, nor spoils the one that was there."""
    tmp = [os.path.join(os.path.dirname(os.path.abspath(p)), ".%d-%s" % (os.getpid(), os.path.basename(p))) for p in paths]
    try:
        for p in paths:
            if os.path.isdir(p):
                raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), p)
            os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
        yield tmp
        for t, p in zip(tmp, paths):
            if os.path.exists(t):
                os.replace(t, p)
    except OSError as e:                  # name the file that was asked for
        if e.errno and (e.filename is None or e.filename in tmp):
            e.filename = paths[tmp.index(e.filename)] if e.filename in tmp else paths[0]
        raise
    finally:
        for t in tmp:
            if os.path.exists(t):
                os.remove(t)


def _spare(a, *outs):
    """The pictures a command reads stay as they are, whatever name its result is given; and two results are two files."""
    for p in outs:
        if os.path.exists(p) and any(os.path.samefile(p, i) for i in _inputs(a)):
            raise ValueError("the result would be written over the picture itself (%s): choose another --out" % p)
    if len(set(map(os.path.realpath, outs))) < len(outs):
        raise ValueError("--out and --review are both %s: give each a name of its own" % outs[0])


def cmd_prepare(a):
    from PIL import Image
    from lp import imgops as io
    dst = os.path.join(a.out, "picture.png")
    _spare(a, dst)
    rgb, s = io.load_u8(a.source, a.max)
    if a.crop:
        x0, y0, x1, y1 = [int(round(v * s)) for v in a.crop]
        H, W = rgb.shape[:2]
        rgb = rgb[max(0, y0):max(0, y1), max(0, x0):max(0, x1)]
        if not rgb.size:
            raise ValueError("--crop %g %g %g %g holds nothing of the picture, which is %dx%d px (left top right bottom)"
                             % (tuple(a.crop) + (round(W / s), round(H / s))))
    with _whole(dst) as (tmp,):
        io.save_image(Image.fromarray(rgb), tmp)   # the decoded levels themselves, without a trip through floats
    print(_j({"picture": dst, "size": [rgb.shape[1], rgb.shape[0]], "scale_from_source": s}))


def cmd_look(a):
    from PIL import Image, ImageDraw
    from lp import imgops as io
    out = a.out or (os.path.splitext(a.image)[0] + "-look.jpg")
    _spare(a, out)
    rgb, _ = io.load_rgb(a.image)
    H, W = rgb.shape[:2]
    x0, y0, x1, y1 = (0, 0, W, H) if not a.box else [int(v) for v in a.box]
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(W, x1), min(H, y1)
    crop = rgb[y0:y1, x0:x1]
    cw, ch = x1 - x0, y1 - y0
    if cw < 1 or ch < 1:
        raise ValueError("--box %g %g %g %g holds nothing of the picture, which is %dx%d px (left top right bottom)"
                         % (tuple(a.box) + (W, H)))
    k = a.scale or min(4.0, a.max / float(max(cw, ch)))
    im = Image.fromarray(io.to_u8(crop)).resize((max(1, int(cw * k)), max(1, int(ch * k))),
                                                Image.LANCZOS if k < 1 else Image.BICUBIC)
    step = a.grid
    if not step:
        target = max(cw, ch) / 12.0
        step = min((5, 10, 20, 25, 50, 100, 200, 250, 500), key=lambda c: abs(c - target))
    if not a.plain:
        ov = Image.new("RGBA", im.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(ov)
        fs = max(11, int(min(im.size) / 60))
        gx = (x0 // step + 1) * step if x0 % step else x0
        for x in range(gx, x1, step):
            X = (x - x0) * k
            d.line([(X, 0), (X, im.size[1])], fill=(255, 255, 255, 110), width=1)
            d.line([(X + 1, 0), (X + 1, im.size[1])], fill=(0, 0, 0, 90), width=1)
        gy = (y0 // step + 1) * step if y0 % step else y0
        for y in range(gy, y1, step):
            Y = (y - y0) * k
            d.line([(0, Y), (im.size[0], Y)], fill=(255, 255, 255, 110), width=1)
            d.line([(0, Y + 1), (im.size[0], Y + 1)], fill=(0, 0, 0, 90), width=1)
        im = Image.alpha_composite(im.convert("RGBA"), ov).convert("RGB")
        d = ImageDraw.Draw(im)
        for x in range(gx, x1, step):
            X = (x - x0) * k
            io.label(d, (X + 3, 2), str(x), size=fs)
            io.label(d, (X + 3, im.size[1] - fs - 6), str(x), size=fs)
        for y in range(gy, y1, step):
            Y = (y - y0) * k
            io.label(d, (2, Y + 2), str(y), size=fs)
            io.label(d, (im.size[0] - fs * 3 - 2, Y + 2), str(y), size=fs)
    if a.points:
        d = ImageDraw.Draw(im)
        pts = _given("--points", a.points, [[120, 80]], none=True)
        for i, p in enumerate(pts):
            X, Y = (p[0] - x0) * k, (p[1] - y0) * k
            d.ellipse([X - 5, Y - 5, X + 5, Y + 5], outline=(255, 0, 255), width=2)
            d.ellipse([X - 1, Y - 1, X + 1, Y + 1], fill=(255, 255, 0))
            io.label(d, (X + 7, Y - 7), str(i), size=12, bg=(255, 0, 255))
    if a.poly:
        d = ImageDraw.Draw(im)
        for poly in _given("--poly", a.poly, [[[10, 10], [90, 80]]], none=True):      # two points: a line
            q = [((p[0] - x0) * k, (p[1] - y0) * k) for p in poly]
            d.line(q + q[:1], fill=(255, 0, 255), width=2)
    with _whole(out) as (tmp,):
        if out.lower().endswith(".png"):
            im.save(tmp, "PNG")
        else:
            im.save(tmp, "JPEG", quality=88)
    print(_j({"out": out, "picture_size": [W, H], "shown_box": [x0, y0, x1, y1],
                      "grid_every": step, "zoom": round(k, 3)}))


def cmd_cut(a):
    from lp import layers
    plan = _json_file(a.plan, "plan", "image", 'the picture to cut, normally "image": "work/picture.png"')
    picture = os.path.join(os.path.dirname(os.path.abspath(a.plan)), str(plan["image"]))
    why = errors.picture_problem(picture)
    if why:
        _fail('the plan\'s "image": %s' % why)
    if a.out:
        plan["out"] = a.out
    man = layers.build(plan, os.path.dirname(os.path.abspath(a.plan)), log=lambda m: sys.stderr.write(m + "\n"))
    print(_j({"layers": [l["id"] for l in man["layers"]], "rest_error": man["rest_error"],
              "encoded_rest_error": man.get("encoded_rest_error"), "rest_clusters": (man.get("rest_clusters") or [])[:5]}))


def cmd_bundle(a):
    from lp import bundle
    scene = _json_file(a.scene, "scene", "layers", "the list of cut layers and how they move")
    work = os.path.join(os.path.dirname(os.path.abspath(a.scene)), str(scene.get("work", "work")))
    if not os.path.isfile(os.path.join(work, "layers.json")):
        _fail("%s holds no cut (no layers.json): run `cut` on the plan first" % work)
    print(_j(bundle.bundle(a.scene, a.out, title=a.title, fmt=a.format, quality=a.quality, bg=a.bg, alt=a.alt or "",
                           log=lambda m: sys.stderr.write(m + "\n"))))


def cmd_diff(a):
    import numpy as np
    from PIL import Image
    from lp import imgops as io
    _spare(a, *([a.out] if a.out else []))
    A, _ = io.load_image(a.a)
    B, _ = io.load_image(a.b)
    resampled = A.shape[:2] != B.shape[:2]
    source_b_size = [B.shape[1],B.shape[0]]
    if resampled:
        if not a.resize:
            raise SystemExit("diff: normalized image sizes differ; use --resize only for an explicitly resampled comparison")
        B = np.asarray(io.to_pil(B).resize((A.shape[1],A.shape[0]),Image.LANCZOS),dtype=np.float32)/255
    def premult(pixels):
        alpha = pixels[...,3:4] if pixels.shape[-1]==4 else np.ones(pixels.shape[:2]+(1,),np.float32)
        return np.concatenate([pixels[...,:3]*alpha,alpha],axis=-1)
    d = np.abs(premult(A) - premult(B)).max(-1)
    res = {"max": round(float(d.max()), 4), "mean": round(float(d.mean()), 5), "p99": round(float(np.percentile(d, 99)), 4),
           "share_above_0.04": round(float((d > 0.04).mean()), 4),
           "space":"normalized premultiplied sRGB plus alpha", "resampled":resampled,
           "a_size":[A.shape[1],A.shape[0]],"b_source_size":source_b_size}
    if a.out:
        t = np.clip(d / 0.25, 0, 1)[..., None]
        heat = np.concatenate([t * 2, 1.6 - np.abs(t - 0.55) * 3, 1.2 - t * 3], axis=-1).clip(0, 1) * (t > 0.03)
        k = np.clip(d / 0.04, 0, 1)[..., None] * 0.9
        io.save_image((io.luma(A[...,:3])[..., None] * 0.45 + 0.2) * (1 - k) + heat * k, a.out)
        res["out"] = a.out
    print(_j(res))


def cmd_sheet(a):
    from lp import sheets
    _spare(a, a.out)
    if a.rhythm:
        print(_j(sheets.rhythm(a.frames, a.out, box=a.box)))
        return
    print(_j(sheets.contact(a.frames, a.out, cols=a.cols, max_side=a.max, labels=not a.no_labels,
                                    motion=a.motion, box=a.box, order=a.order, zoom=a.zoom)))


def cmd_measure(a):
    from lp import tools
    near = None
    if a.near:
        try:
            near = [float(v) for v in a.near.split(",")]
        except ValueError:
            near = []
        if len(near) != 3:
            raise ValueError("--near must be a colour as r,g,b from 0 to 255, such as 220,190,60, not %s" % a.near)
    print(_j(tools.measure(a.image, box=a.box, tone=a.tone, level=a.level, near=near, tol=a.tol, rows=a.rows,
                           blobs=a.blobs, outline=a.outline, margin=a.margin, min_area=a.min_area, simplify=a.simplify)))


def cmd_palette(a):
    from lp import tools
    print(_j(tools.palette(a.image, points=_given("--points", a.points, [[120, 80]]) if a.points else None,
                           box=a.box, poly=_given("--poly", a.poly, [[10, 10], [90, 10], [50, 80]]) if a.poly else None,
                           k=a.k)))


def cmd_inspect(a):
    from lp import tools
    out = a.out or os.path.join(a.work, "review", "inspect-%s%s.jpg" % (a.layer, "-pieces" if a.pieces else ""))
    print(_j(tools.inspect(a.work, a.layer, out, grounds=a.grounds.split(","), pieces=a.pieces, box=a.box, zoom=a.zoom)))


def cmd_vision(a):
    from lp import apple
    try:
        print(_j(apple.vision(a.image, a.out, what=[w.strip() for w in a.what.split(",")], box=a.box, zoom=a.zoom,
                              faces=a.face, eyes=_given("--eyes", a.eyes, [[120, 80]]) if a.eyes else None,
                              langs=a.langs.split(",") if a.langs else None, plan_dir=a.plan_dir, force=a.force,
                              log=lambda m: sys.stderr.write(m + "\n"))))
    except apple.Unavailable as e:      # not a Mac, no Swift compiler, no writable cache: say so, the rest still works
        _tell(str(e))
        print(_j({"error": str(e), "available": False}))
        sys.exit(3)
    except RuntimeError as e:           # an --out in use, or what the helper said
        _fail(str(e))


def cmd_dewatermark(a):
    from lp import watermark
    out = a.out
    if os.path.isdir(out) or not os.path.splitext(out)[1]:
        out = os.path.join(out, "clean.png")
    elif os.path.splitext(out)[1].lower() != ".png":
        out = os.path.splitext(out)[0] + ".png"          # the restored picture stays lossless
    review = a.review or os.path.splitext(out)[0] + "-review.jpg"
    _spare(a, out, review)
    with _whole(out, review) as (t_out, t_review):
        rep = watermark.run(a.image, t_out, review=t_review, pill=a.pill, line=a.line, mode=a.mode)
    if rep.get("found"):
        rep.update(written=out, review=review)
    print(_j(rep))
    if not rep.get("found"):
        sys.exit(4)                    # nothing found, nothing written: callers fall back to the picture as received


def cmd_rectify(a):
    from lp import photo
    out = a.out
    if os.path.isdir(out) or not os.path.splitext(out)[1]:
        out = os.path.join(out, "rectified.png")
    elif os.path.splitext(out)[1].lower() != ".png":
        out = os.path.splitext(out)[0] + ".png"          # the corrected picture stays lossless
    review = a.review or os.path.splitext(out)[0] + "-review.jpg"
    _spare(a, out, review)
    with _whole(out, review) as (t_out, t_review):
        code, rep = photo.rectify(a.photo, t_out, review=t_review, corners=a.corners, frame=a.frame, lens=a.lens,
                                  light=a.light, color=a.color, max_side=a.max)
    rep.update((k, final) for k, t, final in (("written", t_out, out), ("review", t_review, review)) if rep.get(k) == t)
    print(_j(rep))
    if code:
        sys.exit(code)                 # 4: nothing to correct or no boundary found; nothing written


def _inputs(a):
    """The pictures a command reads."""
    return [p for n in ("source", "image", "photo", "a", "b") for p in [getattr(a, n, None)] if p is not None] + \
        list(getattr(a, "frames", None) or [])


def _explain(e):
    """An exception from a command as one line: naming the picture when one could not be decoded (lp/imgops.py marks
    that), and the place in the code when it is not a refusal but a fault."""
    broken = (OSError, ValueError, MemoryError, SyntaxError, EOFError)        # what Pillow raises for a broken file
    if getattr(e, "undecoded", None) and isinstance(e, broken) and not getattr(e, "errno", None):
        return errors.read_error(e.undecoded, e)
    said = errors.plain(e)
    tb, at, own = e.__traceback__, None, False
    while tb:
        name = os.path.abspath(tb.tb_frame.f_code.co_filename)
        own = name.startswith(os.path.dirname(os.path.abspath(__file__)))
        at = (os.path.basename(name), tb.tb_lineno) if own else at
        tb = tb.tb_next
    if isinstance(e, (OSError, MemoryError)) or (isinstance(e, ValueError) and own):   # raised here on purpose
        return said
    return ("%s (at %s line %d): a value the tool did not expect, or a fault in it; check the plan, scene or options, and "
            "LIVING_PICTURE_DEBUG=1 shows the whole traceback" % ((said,) + (at or ("?", 0))))


def main():
    ap = _Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("prepare", help="make the working copy of the picture")
    p.add_argument("source")
    p.add_argument("--out", required=True, help="work folder")
    p.add_argument("--max", type=_at_least(0), default=1600, help="cap for the longer side (px; 0 = none)")
    p.add_argument("--crop", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"), help="crop in source pixels")
    p.set_defaults(fn=cmd_prepare)

    p = sub.add_parser("look", help="view with a labelled pixel grid")
    p.add_argument("image")
    p.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"), help="zoom into this region")
    p.add_argument("--grid", type=_at_least(0), help="grid spacing in picture px (auto if omitted or 0)")
    p.add_argument("--scale", type=_at_least(0, float), help="zoom factor (auto if omitted or 0)")
    p.add_argument("--max", type=_at_least(1), default=1500, help="longer side of the output")
    p.add_argument("--plain", action="store_true", help="no grid")
    p.add_argument("--points", help="JSON [[x,y],...] to mark, to verify coordinates")
    p.add_argument("--poly", help="JSON [[[x,y],...],...] outlines (or lines of two points) to draw, to verify a selection")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_look)

    p = sub.add_parser("cut", help="build layers from a plan")
    p.add_argument("plan")
    p.add_argument("--out")
    p.set_defaults(fn=cmd_cut)

    p = sub.add_parser("bundle", help="assemble a scene into a playable page")
    p.add_argument("scene", help="scene.json")
    p.add_argument("--out", required=True, help="output folder (gets index.html and site/)")
    p.add_argument("--title")
    p.add_argument("--alt", help="alt text for the fallback image")
    p.add_argument("--format", default="png", choices=["auto", "webp", "png", "lossless"],
                   help="layer images: png (default, lossless); lossless keeps the same pixels in PNG or WebP, whichever is smaller; auto or webp explicitly allow lossy layers, reported separately from exact original fallback")
    p.add_argument("--quality", type=int, default=92, help="quality of lossy layers")
    p.add_argument("--bg", default="#f3f1ec", help="page background of the demo page")
    p.set_defaults(fn=cmd_bundle)

    p = sub.add_parser("diff", help="compare two images (e.g. the frame at 0 s against the picture)")
    p.add_argument("a")
    p.add_argument("b")
    p.add_argument("--resize", action="store_true", help="explicitly resize b to a; reports resampling and is not a native-size equality test")
    p.add_argument("--out", help="write a picture of where they differ")
    p.set_defaults(fn=cmd_diff)

    p = sub.add_parser("sheet", help="contact sheet from frames")
    p.add_argument("frames", nargs="+")
    p.add_argument("--out", required=True)
    p.add_argument("--cols", type=_at_least(0), default=0)
    p.add_argument("--max", type=_at_least(1), default=1800)
    p.add_argument("--no-labels", action="store_true")
    p.add_argument("--motion", action="store_true", help="append a map of where and how much things moved")
    p.add_argument("--box", type=float, nargs=4, help="crop every frame to this region first")
    p.add_argument("--zoom", type=_at_least(0, float), default=1.0, help="enlarge each (cropped) frame by this factor, for small regions")
    p.add_argument("--order", action="store_true",
                   help="show, for each step between frames, where the picture changed (to read the order things are reached in)")
    p.add_argument("--rhythm", action="store_true",
                   help="instead of a sheet, chart how much changes from frame to frame over time (rests and events)")
    p.set_defaults(fn=cmd_sheet)

    p = sub.add_parser("measure", help="rows / blobs / outline of the pixels passing a tone or colour rule")
    p.add_argument("image", help="usually work/picture.png")
    p.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"))
    p.add_argument("--tone", choices=["light", "dark"], default="light", help="pass pixels lighter (or darker) than --level")
    p.add_argument("--level", type=float, default=150, help="luma threshold 0..255")
    p.add_argument("--near", help="pass pixels near this colour instead: r,g,b (0..255)")
    p.add_argument("--tol", type=float, default=0.08, help="colour distance for --near (Lab, 0..1 scale)")
    p.add_argument("--rows", type=_at_least(0), default=0, help="list passing segments every N rows")
    p.add_argument("--blobs", action="store_true", help="separate marks: centre, size, axis, and a ready blink entry")
    p.add_argument("--outline", action="store_true", help="outline polygon of the largest passing area, grown by --margin")
    p.add_argument("--margin", type=float, default=3.0)
    p.add_argument("--simplify", type=float, default=1.0, help="outline tolerance in px")
    p.add_argument("--min-area", type=int, default=6)
    p.set_defaults(fn=cmd_measure)

    p = sub.add_parser("palette", help="colour samples for like / unlike lists")
    p.add_argument("image")
    p.add_argument("--points", help='JSON [[x,y],...]: 3x3 means at these points')
    p.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"))
    p.add_argument("--poly", help="JSON [[x,y],...] limiting the region")
    p.add_argument("--k", type=_at_least(1), default=6, help="how many main colours")
    p.set_defaults(fn=cmd_palette)

    p = sub.add_parser("inspect", help="a cut layer over several grounds, or each of its pieces alone")
    p.add_argument("work", help="the cut's output folder (with layers.json)")
    p.add_argument("--layer", required=True)
    p.add_argument("--grounds", default="#3fa0a0,#f0ede8,#2b2b2f", help="comma-separated hex colours")
    p.add_argument("--pieces", action="store_true", help="each connected piece alone on each ground (for released marks)")
    p.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"))
    p.add_argument("--zoom", type=_at_least(0, float))
    p.add_argument("--out")
    p.set_defaults(fn=cmd_inspect)

    p = sub.add_parser("vision", help="macOS only: Apple Vision starting points to check by eye")
    p.add_argument("image", help="usually work/picture.png")
    p.add_argument("--out", required=True,
                   help="folder for this run's vision.json, masks and review.jpg (e.g. work/vision; one folder per --box)")
    p.add_argument("--what", default=",".join(("subjects", "persons", "faces", "pose", "saliency", "text")),
                   help="comma list of subjects, persons, faces, pose, saliency, text")
    p.add_argument("--box", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"),
                   help="look only here, enlarged (small faces and figures); results stay in picture pixels")
    p.add_argument("--zoom", type=float, help="enlargement (default with --box: up to 4x, longer side about 1280 px)")
    p.add_argument("--face", type=float, nargs=4, action="append", metavar=("X0", "Y0", "X1", "Y1"),
                   help="a face you can see that detection missed: fit face landmarks inside this box (repeatable)")
    p.add_argument("--eyes", help="JSON [[x,y] or [x,y,r],...]: eyes you can see; blink entries from the painted marks there")
    p.add_argument("--langs", help="text languages in order of preference, e.g. zh-Hans,en-US (default: detect)")
    p.add_argument("--plan-dir", help="folder of plan.json, for mask paths in the suggestions (default: the job folder above work/)")
    p.add_argument("--force", action="store_true",
                   help="replace an earlier run in --out even if its masks change (plan.json may point at them)")
    p.set_defaults(fn=cmd_vision)

    p = sub.add_parser("dewatermark", help="find and remove a share-platform watermark before preparing")
    p.add_argument("image", help="the picture as received (left unchanged)")
    p.add_argument("--out", required=True, help="restored picture, PNG (e.g. <job>/clean.png); prepare from it afterwards")
    p.add_argument("--review", help="before | after | repaired sheet (default: next to --out, *-review.jpg)")
    p.add_argument("--pill", type=int, nargs=4, metavar=("X0", "Y0", "X1", "Y1"),
                   help="rough box round the logo pill, when detection misses it")
    p.add_argument("--line", type=int, nargs=4, metavar=("X0", "Y0", "X1", "Y1"),
                   help="rough box round the ID text line, when detection misses it")
    p.add_argument("--mode", default="auto", choices=["auto", "untint", "fill", "hybrid"],
                   help="under the pill: untint recovers the lightened paint, fill repaints from round it; auto picks by the ground's texture")
    p.set_defaults(fn=cmd_dewatermark)

    p = sub.add_parser("rectify", help="a casual photo of a painting: crop, perspective, lens, uneven light, colour cast")
    p.add_argument("photo", help="the photo as received (left unchanged)")
    p.add_argument("--out", required=True, help="corrected picture, PNG (e.g. <job>/rectified.png); prepare from it afterwards")
    p.add_argument("--review", help="photo with the boundary | result | light change (default: next to --out, *-review.jpg)")
    p.add_argument("--corners", help='the artwork\'s corners in photo pixels, "x,y;x,y;x,y;x,y" (any order); skips detection')
    p.add_argument("--frame", default="auto", choices=["auto", "keep", "remove"],
                   help="auto: keep the painted surface inside a plain frame and its mat (a sheet's own paper margin "
                        "stays); keep: keep them; remove: also cut away an ornate or uneven frame")
    p.add_argument("--lens", default="auto", choices=["auto", "off"], help="radial lens distortion, from the sides' straightness")
    p.add_argument("--light", default="auto", choices=["auto", "off"], help="even out lamp falloff, a hotspot, vignetting")
    p.add_argument("--color", default="auto", choices=["auto", "off"], help="remove a warm or cool light's colour cast")
    p.add_argument("--max", type=_at_least(0), default=4096,
                   help="cap for the output's longer side (px; 0 = none); never enlarged beyond the work's own detail")
    p.set_defaults(fn=cmd_rectify)

    a = ap.parse_args()                # --help works even before the numeric dependencies are installed
    if not getattr(a, "fn", None):
        ap.print_help()
        sys.exit(1)
    _need()
    try:
        for p in _inputs(a):
            why = errors.picture_problem(p)
            if why:
                _fail(why)
        a.fn(a)
        sys.stdout.flush()
    except KeyboardInterrupt:
        sys.stderr.write("stopped\n")
        sys.exit(130)
    except BrokenPipeError:            # whoever read the JSON left early (| head): nothing to say to
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)
    except SystemExit as e:
        if isinstance(e.code, str):    # a tool's own refusal
            _fail(e.code, 1)
        raise
    except Exception as e:
        if os.environ.get("LIVING_PICTURE_DEBUG"):
            raise
        _fail(_explain(e))


if __name__ == "__main__":
    main()
