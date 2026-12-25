"""What went wrong, in one plain line for a person: what is wrong and what to do about it. Standard library only,
because the `living-picture` command says these lines before it knows which Python has numpy.

  picture_problem  why a path cannot be a picture: missing, a folder, empty, not readable, or another kind of file
  read_error       why a picture that is there could not be decoded
  plain            any exception
  Parser           argparse whose complaint about a wrong option is one line too
"""
import argparse
import difflib
import errno
import os
import sys

# How a file that is not a picture begins, and what to do with it.
_OTHER = ((b"%pdf", "is a PDF, not a picture: open it and export the page as PNG"),
          (b"<svg", "is an SVG drawing, not a picture made of pixels: export it as PNG"),
          (b"<!doctype html", "is a web page, not a picture: open it in a browser and save the picture itself"),
          (b"<html", "is a web page, not a picture: open it in a browser and save the picture itself"),
          (b"pk\3\4", "is a zip or Office file, not a picture: open it and export or copy out the picture as PNG"))
_VIDEO = (b"qt  ", b"isom", b"iso2", b"mp41", b"mp42", b"avc1", b"M4V ")

NO_ACCESS = ("; check who owns it and its permissions" if sys.platform != "darwin" else
             "; check its permissions in Finder (Get Info), or let this app reach the folder: System Settings > "
             "Privacy & Security > Files and Folders")


def picture_problem(path):
    """Why path cannot be read as a picture, or None when it may be one; nothing is decoded."""
    if not path:
        return "no picture was named"
    if os.path.isdir(path):
        return "%s is a folder: name the picture file inside it" % path
    if not os.path.exists(path):
        if os.path.islink(path):
            return "%s is a link to %s, which is not there" % (path, os.readlink(path))
        near = close_names(path)
        return "no such picture: %s%s" % (path, " (there is %s)" % near if near else "")
    if not os.path.isfile(path):
        return "%s is not a file" % path
    try:
        if not os.path.getsize(path):
            return "%s is empty (0 bytes): the download or copy did not finish; get the file again" % path
        with open(path, "rb") as f:
            f.read(1)
    except OSError as e:
        return plain(e, path)
    return None


def close_names(path):
    """The file in the same folder whose name is nearly path's, or None: a slip in the name, or another ending."""
    folder, name = os.path.split(os.path.abspath(path))
    try:
        stems = {os.path.splitext(n)[0].lower(): n for n in sorted(os.listdir(folder))}
    except OSError:
        return None
    found = difflib.get_close_matches(os.path.splitext(name)[0].lower(), stems, 1, 0.8)
    return stems[found[0]] if found else None


def read_error(path, e):
    """Why the picture at path could not be decoded, given the exception."""
    if isinstance(e, MemoryError) or getattr(e, "errno", None):
        return plain(e, path)
    why = picture_problem(path)
    if why:
        return why
    try:
        with open(path, "rb") as f:
            head = f.read(512)
    except OSError as e2:
        return plain(e2, path)
    low = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    for start, what in _OTHER:
        if low.startswith(start) or (start == b"<svg" and low.startswith(b"<?xml") and b"<svg" in low):
            return "%s %s" % (path, what)
    if head[4:8] == b"ftyp" and head[8:12] in _VIDEO:
        return "%s is a video, not a picture: save one frame of it as PNG" % path
    said = " ".join(str(e).split())
    if said.startswith("cannot identify image file"):      # Pillow's words, also for a sound HEIC
        return ("cannot read %s: it is not in a format that can be read here, or its beginning is damaged. Open it in "
                "an image program and save it as PNG" % path)
    if path in said:                       # already a whole sentence about this file (lp/imgops.py)
        return said
    return ("cannot read %s (%s): the file looks damaged or incomplete. Get it again, or open it in an image program "
            "and save it as PNG" % (path, said))


def plain(e, path=None):
    """Any exception as one line."""
    path = path or getattr(e, "filename", None)
    code = getattr(e, "errno", None)
    if isinstance(e, MemoryError):
        return "not enough memory%s: close other programs, or use a smaller copy of the picture" % (
            " for %s" % path if path else "")
    where = path if path else "the output folder"
    if code in (errno.EACCES, errno.EPERM):
        return "no permission to read or write %s%s" % (where, NO_ACCESS)
    if code == errno.EROFS:
        return "cannot write %s: that disk is read-only; choose another folder" % where
    if code in (errno.ENOSPC, errno.EDQUOT):
        return "the disk is full%s: free some space, or choose a folder on another disk, and run this again" % (
            " (writing %s)" % path if path else "")
    if code == errno.ENOENT:
        return "no such file or folder: %s" % where
    if code == errno.EISDIR:
        return "%s is a folder, not a file" % where
    if code in (errno.EEXIST, errno.ENOTDIR):
        return "%s cannot be used as a folder: there is a file in the way; choose another folder" % where
    if code == errno.ENAMETOOLONG:
        return "the name is too long: %s" % where
    said = " ".join(str(e).split())
    if isinstance(e, (OSError, ValueError, SystemExit)) and said:
        return said
    return "%s%s" % (type(e).__name__, ": " + said if said else "")


class Parser(argparse.ArgumentParser):
    """argparse without the page of usage: one line that names the wrong option and the one probably meant. A subclass
    says in refuse(message) how a command ends."""

    def refuse(self, msg):
        raise NotImplementedError

    def parse_args(self, args=None, namespace=None):
        self.given = list(sys.argv[1:] if args is None else args)
        return super().parse_args(args, namespace)

    def error(self, message):
        given, known = getattr(self, "given", sys.argv[1:]), []
        parsers = [self] + [p for a in self._actions if isinstance(a, argparse._SubParsersAction)
                            for name, p in a.choices.items() if name in given[:1]]
        for p in parsers:
            known += [o for a in p._actions for o in a.option_strings if o.startswith("--")]
        words = [w.split("=")[0] for w in given[:given.index("--")] if w.startswith("--")] if "--" in given else \
            [w.split("=")[0] for w in given if w.startswith("--")]
        wrong = next((w for w in words if not any(o.startswith(w) for o in known)), None)
        if wrong:
            near = difflib.get_close_matches(wrong, known, 1)
            message = "unknown option %s%s" % (wrong, " (did you mean %s?)" % near[0] if near else "")
        elif message.startswith("unrecognized arguments"):
            message = "one thing too many: %s (a path with spaces needs quotes round it)" % message.split(": ", 1)[1]
        self.refuse("%s: %s. --help lists the options" % (self.prog, " ".join(message.split())))
