"""Look a scene over for settings the player would silently ignore.

The player skips what it does not know: a misspelt "type", a channel nobody defined, a key it never reads. The
picture still plays, only without that motion, which is easy to miss. These are warnings, never errors: extra keys
can be notes to oneself, and a hook may define channels or read settings of its own.
"""
import difflib
import re

MOTIONS = ("sway", "billow", "breathe", "undulate")
RIGIDS = ("swing", "bob", "pose", "swim")
WARPS = ("pose", "blink")
CHANNELS = ("wander", "blink", "pulse", "follow", "osc", "wind", "pointer", "noise", "const")
SPRITES = ("fall", "flit")
# keys that bundle itself reads and takes out, or writes for the player and for people
BUNDLE_KEYS = {"work", "hooks", "from", "format", "assetContract", "note", "notes", "comment", "name", "title"}


def _like(word, known):
    near = difflib.get_close_matches(str(word), sorted(known), 1, 0.6)
    return '; did you mean "%s"?' % near[0] if near else ""


def _dict(v):
    """v when it holds settings, else none: "wind": true is wind with nothing set, to the player too."""
    return v if isinstance(v, dict) else {}


def check(scene, runtime, hooks=""):
    """Warnings for a scene dict, given the player's source and the hook file's. An empty list when all is well."""
    out = []
    try:
        _look(out, scene, runtime, hooks)
    except Exception as e:                  # a check that fails must not cost the bundle
        out.append("the scene could not be looked over to the end (%s: %s): check by eye that everything moves"
                   % (type(e).__name__, " ".join(str(e).split())))
    return out


def _look(out, scene, runtime, hooks):
    channels = _dict(scene.get("channels"))
    code = re.sub(r"/\*.*?\*/|//[^\n]*", " ", runtime, flags=re.S)
    words = set(re.findall(r"""(?:\.|["'])([A-Za-z_]\w*)""", code))      # what it reads: .name or 'name'
    presets = set(re.findall(r"^\s*(\w+):\s*\{", runtime.split("LP.PRESETS = {", 1)[-1].split("\n};", 1)[0], re.M))
    own = set(re.findall(r"[A-Za-z_]\w*", hooks))

    def kind(where, value, known, what):
        if value is not None and value not in known:
            out.append('%s: unknown %s "%s", so it does nothing%s' % (where, what, value, _like(value, known)))

    def channel(where, ref):
        if isinstance(ref, dict):
            channel(where, ref.get("ch"))
            channel(where, ref.get("plus"))
        elif isinstance(ref, (list, tuple)):
            for r in ref:
                channel(where, r)
        elif isinstance(ref, str) and ref not in channels and ref not in own:
            out.append('%s: no channel named "%s", so it stays 0%s' % (where, ref, _like(ref, channels)))

    def keys(where, d):
        if not isinstance(d, dict):
            return
        for k, v in d.items():
            if k not in words and k not in own and k not in BUNDLE_KEYS and not k.startswith("_"):
                out.append('%s: the player never reads "%s"%s' % (where, k, _like(k, words)))

    def each(items):
        return [i for i in (items if isinstance(items, list) else []) if isinstance(i, dict)]

    keys("scene", scene)
    for part in ("camera", "wind", "light", "rest"):
        keys(part, scene.get(part))
    wind, light = _dict(scene.get("wind")), _dict(scene.get("light"))
    keys("wind.gust", wind.get("gust"))
    keys("wind.opening", wind.get("opening"))
    keys("light.shade", light.get("shade"))
    for k in ("exposure", "warmth", "flash"):
        channel("light." + k, light.get(k))
    for i, g in enumerate(each(light.get("glows"))):
        keys("light.glows[%d]" % i, g)
        keys("light.glows[%d].sweep" % i, g.get("sweep"))
        channel("light.glows[%d].power" % i, g.get("power"))
    for name, c in channels.items():
        if not isinstance(c, dict):
            continue
        where = "channel " + name
        kind(where, c.get("type"), CHANNELS, "type")
        keys(where, c)
        for k in ("of", "with", "times"):
            channel("%s.%s" % (where, k), c.get(k))
        plus = c.get("plus")
        if isinstance(plus, (str, list)):
            channel(where + ".plus", plus)
    for L in each(scene.get("layers")):
        where = "layer %s" % L.get("id")
        keys(where, L)
        for k in ("light", "flow", "ripples"):
            keys("%s.%s" % (where, k), L.get(k))
        channel(where + ".fade", L.get("fade"))
        for i, m in enumerate(each(L.get("motion"))):
            at = "%s.motion[%d]" % (where, i)
            kind(at, m.get("type", "sway"), MOTIONS, "type")
            keys(at, m)
            if m.get("type", "sway") == "sway":
                if m.get("preset") not in [None, *presets]:         # a list: the value may be one that has no hash
                    out.append('%s: unknown preset "%s", so plant is used%s' % (at, m["preset"], _like(m["preset"], presets)))
                if m.get("drive") != "wind":
                    channel(at + ".drive", m.get("drive"))
            else:
                channel(at + ".ch", m.get("ch", "breath" if m.get("type") == "breathe" else None))
        for i, w in enumerate(each(L.get("warps"))):
            at = "%s.warps[%d]" % (where, i)
            kind(at, w.get("type", "pose"), WARPS, "type")
            keys(at, w)
            keys(at + ".region", w.get("region"))
            for k in ("angle", "x", "y", "scale"):
                channel("%s.%s" % (at, k), w.get(k))
            if w.get("type") == "blink":
                channel(at + ".closed", w.get("closed", "blink"))
        r = L.get("rigid")
        if isinstance(r, dict):
            at = where + ".rigid"
            kind(at, r.get("type", "(none)"), RIGIDS, "type")
            keys(at, r)
            if r.get("type") == "pose":
                for k in ("angle", "x", "y", "scale"):
                    channel("%s.%s" % (at, k), r.get(k))
        s = L.get("sprites")
        if isinstance(s, dict):
            kind(where + ".sprites", s.get("kind"), SPRITES, "kind")
            keys(where + ".sprites", s)
