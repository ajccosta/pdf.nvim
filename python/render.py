# render.py: renders PDF pages and edits their comments for pdf.nvim, one JSON
# request per line on stdin, one JSON reply per line on stdout. Kept running,
# so documents stay open and a page drawn once is cut from for each scroll
# step. A request's "op" picks what it does (render when there is none); the
# reply carries its "id", or {"id", "error"}. While no request waits, it
# draws ahead the pages around the last view, so scrolling on finds them drawn.
#
# render: {"file", "page" (0-based), "width", "height" (in pixels), "out"},
# then either
#   {"zoom", "x", "y"}: what a window that size shows. zoom 1 fits the whole
#     page in it ("base" pixels wide of it, when given), "width" fits its
#     width; at more, it shows the page from (x, y), in points from its top
#     left corner;
#   {"scale", "px", "py"}: the part drawn at scale (pixels per point) from
#     (px, py), in pixels.
# With "continuous": true, the document's pages are stacked, "gap" pixels
# apart in "bg" ("#rrggbb"), at the page's scale, and the view goes on into
# the pages around it; py is then from the first page's top. Either way it
# writes a PNG at out, at most width x height. With "select" {"page", "a",
# "b"} ({"x", "y"} on that page, in points; "lines": true for whole lines),
# the text from a to b shows selected, and the reply's "selected" has it;
# with "cursor" {"page", "x", "y"}, the character there shows the cursor.
# They look as "look" says: {"visual": {"fg", "bg"}: selected text's ink and
# paper, "cursor": {"fg", "bg", "shape": "block", "ver" or "hor", "size": of a
# bar, in percent of the character}}, as Vim's Visual and Cursor and the
# 'guicursor' shape; "search": {"fg", "bg", "pattern", "ignore"}: where
# pattern matches (as matches() takes it), in Vim's Search colours; "flash":
# {"fg", "bg"}: of "flash" [{"page", "x0", "y0", "x1", "y1"}, in points], the
# boxes lit a moment (where SyncTeX puts a source line). With
# "strip" {"row": a row's height in pixels, "keep": [y0, y1] or null, the
# pixel rows marked before, as "marked" has them}, the
# image is only the whole rows of the view those and the ones marked now
# cross, and the reply's "strip" [r0, r1] says which rows it is (null: none).
# With "links": {"cols": the text's width, "row": a row's height in pixels,
# "sides": ["left", "right"] or one, "lines": the most rows a comment's text
# takes, or none for all}, each
# comment goes on the side of the page it is on, a line from it to that edge.
#
# The reply: {"id", "count" (pages), "page" (the one at the view's top), "iw",
# "ih" (the image's size), "x", "y" (where in page the view starts, kept in
# the document), "mx", "my" (the most they can be), "vw", "vh" (the window's
# size), "pw", "ph" (page's size), all in points, "zoom", "scale", "px", "py",
# "pxw", "pxh" (all that can show, in pixels), "marked" ([y0, y1]: the pixel
# rows, as py counts them, the selection, the cursor and the flash take, or null), "tops" (continuous, at a zoom:
# each page's top in pixels), "pages" (those the image shows, each {"page",
# "top", "marks"}), "notes" (comments on page), "marks" (page's), "commented"
# (whether any page has one)}. Marks are a page's comments, top to bottom,
# each {"id", "y": just under it, in points, "side": where its text goes,
# "content", "color": "#rrggbb"}.
#
# comments: {"file"}: {"comments": the document's comments, each {"id", "page",
# "type", "content", "rect" (in points), "text" (a highlight's, else ""),
# "order" (where it is in its page's reading order)}}.
#
# at: {"file", "page", "x", "y"}: {"comment": the one there, as comments has
# it, or null; "link": the URL of the page's own link there (link_at), or null}.
#
# move: {"file", "page", "x", "y", "motion", ...}: where a text cursor goes;
# see move.
#
# SyncTeX finds lines; these find a word in them, by the words around it
# lining up (align), "words" a source's words in order, as TeX prints them:
# word_box: {"file", "page", "words", "at", "boxes" [{"x0", "y0", "x1", "y1"}:
# the lines SyncTeX has the source's in, in points]}: {"boxes": [{"page",
# "x0", "y0", "x1", "y1"}]: words[at] on the page, a box per line it is on
# (hyphenated), or null}.
# word_at: {"file", "page", "x", "y", "words"}: {"at": which of words is the
# page's word at (x, y), or null}.
#
# apply: {"file", "changes"}, each {"do": "add", "page", "x", "y", "content",
# "color": "#rrggbb" (optional)} (with "select" as render takes it, a
# highlight of that text, else a note),
# {"do": "set", "id", "content"} or {"do": "delete", "id"}: saves them into
# the PDF, with what other readers need to open each comment (see tidy),
# then replies as comments does, with "added": the new ones' ids.
#
# With PDFNVIM_STORE set to a directory, each PDF's comments are kept there
# too, a JSON file each (see keep), and a PDF opened without some of them (built
# again, or deleted and made anew) has them put back (see put_back).
import getpass
import difflib
import hashlib
import json
import os
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
import zlib

import fitz

# MuPDF's messages (a GIF's unknown extensions) dropped: stdout is the
# replies', stderr shows as an error; a real error raises anyway
fitz.set_messages(path=os.devnull)

docs = {}  # by file: (mtime, document)
readables = {}  # by file: (mtime, document), to read text from (readable())
pages = {}  # (file, mtime, page, links, scale): the whole page drawn
sheets = {}  # (file, mtime, page): the page with its comments baked in, to draw
texts = {}  # (file, mtime, page): its Text
laid = {}  # (file, mtime, page, links, scale): its marks
found = {}  # (file, mtime, page, pattern, ignore): where a search matches on it
facts = {}  # (file, mtime, what): about the whole document, small
MAX_PAGES = 16  # of each cache, the most recently used kept
ahead = []  # what to draw next while idle: functions, the first first
IDLE = 0.15  # seconds without a request before drawing ahead
MAX_PIXELS = 40_000_000  # past this, only the part asked for is drawn
STORE = os.environ.get("PDFNVIM_STORE")  # where each PDF's comments are kept too
SETTLE = 1  # seconds a PDF stays unchanged before its comments are put back
DRIFT = 5  # pages from where it was that a highlight's words are looked for
checked = {}  # by file: the mtime it was last checked against its kept comments
pictures = set()  # the files that are images, not PDFs: shown, never written


def open_document(file):
    """file as a PDF: an image (a photo) made a one-page PDF in memory, as
    its EXIF orientation turns it, so all else goes as for a PDF; one MuPDF
    cannot read (HEIC) converted by macOS's sips first."""
    try:
        doc = fitz.open(file)
    except Exception:
        if not shutil.which("sips"):
            raise
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "image.jpg")
            subprocess.run(["sips", "-s", "format", "jpeg", file, "--out", out], check=True, capture_output=True)
            pictures.add(file)
            return fitz.open(stream=fitz.open(out).convert_to_pdf(), filetype="pdf")
    if doc.is_pdf:
        pictures.discard(file)
        return doc
    pictures.add(file)
    return fitz.open(stream=doc.convert_to_pdf(), filetype="pdf")


def document(file):
    mtime = os.stat(file).st_mtime
    if file not in docs or docs[file][0] != mtime:
        docs[file] = (mtime, open_document(file))
    # not while it may still be being written (a build)
    if STORE and file not in pictures and checked.get(file) != mtime and time.time() - mtime > SETTLE:
        checked[file] = mtime
        put_back(file, *docs[file])
    return docs[file]


def cached(cache, key, make):
    if key in cache:
        cache[key] = cache.pop(key)  # the most recently used last
    else:
        while len(cache) >= MAX_PAGES:
            cache.pop(next(iter(cache)))
        cache[key] = make()
    return cache[key]


def fact(file, mtime, what, make):
    key = (file, mtime, what)
    if key not in facts:
        facts[key] = make()
    return facts[key]


def page_key(file, mtime, p, links, scale):
    return (file, mtime, p.number, links, round(scale, 6))


def whole_page(file, mtime, p, links, sheet, scale):
    return cached(pages, page_key(file, mtime, p, links, scale),
                  lambda: sheet.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False))


class Text:
    """A page's characters in reading order, each its rect as shown, its rect
    on the unrotated page, its char and its line's number; and each line's
    first and past-last character, and block (paragraph)."""

    def __init__(self, p):
        self.chars, self.lines, self.blocks = [], [], []
        self.near = {}  # (x, y): nearest()'s answer, searched once
        for b in p.get_text("rawdict")["blocks"]:
            for l in b.get("lines", []):
                first = len(self.chars)
                across = abs(l["dir"][1]) < 0.01
                for s in l["spans"]:
                    for c in s["chars"]:
                        raw = fitz.Rect(c["bbox"])
                        last = self.chars[-1] if len(self.chars) > first else None
                        # a gap with no space in it (a font's change: "A and"
                        # with A in math) one, as it reads
                        if (across and last and not last[2].isspace() and not c["c"].isspace()
                                and abs(raw.x0 - last[1].x1) > 0.15 * s["size"]):
                            gap = fitz.Rect(min(last[1].x1, raw.x0), last[1].y0, max(last[1].x1, raw.x0), last[1].y1)
                            self.chars.append((gap * p.rotation_matrix, gap, " ", len(self.lines)))
                        self.chars.append((raw * p.rotation_matrix, raw, plain(c["c"]), len(self.lines)))
                if len(self.chars) > first:
                    self.lines.append((first, len(self.chars)))
                    self.blocks.append(b["number"])

    def flat(self):
        """The page's text as one string, its lines joined as joined() joins
        them, and which character each of its letters is (None: a space put
        between lines)."""
        if not hasattr(self, "string"):
            out, owner = [], []
            for a, b in self.lines:
                first = next((c[2] for c in self.chars[a:b] if not c[2].isspace()), "")
                if out and out[-1] == "-" and len(out) > 1 and out[-2].isalpha() and first[:1].islower():
                    out.pop(), owner.pop()  # "sys-" "tems": systems
                elif out:
                    out.append(" "), owner.append(None)
                for k in range(a, b):
                    for ch in self.chars[k][2]:
                        out.append(ch), owner.append(k)
            self.string, self.owner = "".join(out), owner
        return self.string, self.owner

    def nearest(self, pt):
        """The character at pt (a {"x", "y"}), else the one nearest it."""
        key = (pt["x"], pt["y"])
        if key not in self.near:
            self.near[key] = self.search(fitz.Point(key))
        return self.near[key]

    def search(self, pt):
        # in plain numbers: fitz's Rect and Point per character take a tenth
        # of a second a page
        if not hasattr(self, "boxes"):
            self.boxes = [tuple(c[0]) for c in self.chars]
        x, y = pt.x, pt.y

        def distance(i):
            x0, y0, x1, y1 = self.boxes[i]
            dx, dy = max(x0 - x, 0, x - x1), max(y0 - y, 0, y - y1)
            return dx * dx + dy * dy

        return min(range(len(self.boxes)), key=distance)


def page_text(file, mtime, p):
    return cached(texts, (file, mtime, p.number), lambda: Text(readable(file, mtime)[p.number]))


def plain(c):
    """c as text to copy: a ligature as its letters, a math letter (italic
    A, bold x, ...) as the letter, the math alphabet's holes too (italic h is
    U+210E, its slot U+1D455 empty)."""
    n = ord(c)
    if 0xFB00 <= n <= 0xFB06 or 0x1D400 <= n <= 0x1D7FF:
        try:
            unicodedata.name(c)
            return unicodedata.normalize("NFKC", c)
        except ValueError:
            if n < 0x1D6A4:
                k = (n - 0x1D400) % 52
                return chr((0x41 if k < 26 else 0x61 - 26) + k)
    return c


def glyph_text(name):
    """The text a glyph's name stands for ("f_i": fi, "u1D434": italic A as
    A, "h.sc": h), or None for a name that says nothing ("g12")."""
    out = ""
    for part in name.split("_"):
        u = fitz.mupdf.fz_unicode_from_glyph_name(part)
        if u in (0, 0xFFFD):
            return None
        out += plain(chr(u))
    return out or None


def readable(file, mtime):
    """The document again, to read text from: in its fonts that name their
    glyphs (an encoding's Differences) and also map them to text (ToUnicode),
    the names win. A font subset and re-encoded can keep the map of the codes
    it had (LaTeX's Libertine: "fi" read as "!"). Only read, never saved."""

    def make():
        doc = open_document(file)
        for x in range(1, doc.xref_length()):
            if doc.xref_get_key(x, "Type")[1] != "/Font" or doc.xref_get_key(x, "ToUnicode")[0] != "xref":
                continue
            enc = doc.xref_get_key(x, "Encoding")
            diff = (doc.xref_object(int(enc[1].split()[0])) if enc[0] == "xref" else doc.xref_object(x))
            found = re.search(r"/Differences\s*\[([^\]]*)\]", diff)
            if not found:
                continue
            names, code = {}, 0
            for tok in found.group(1).split():
                if tok.startswith("/"):
                    names[code], code = tok[1:], code + 1
                elif tok.isdigit():
                    code = int(tok)
            texts = {c: glyph_text(n) for c, n in names.items()}
            if not texts or None in texts.values():
                continue
            pairs = ["<%02x> <%s>" % (c, t.encode("utf-16-be").hex()) for c, t in sorted(texts.items()) if c < 256]
            chunks = ["%d beginbfchar\n%s\nendbfchar" % (len(pairs[i:i + 100]), "\n".join(pairs[i:i + 100]))
                      for i in range(0, len(pairs), 100)]
            cmap = ("/CIDInit /ProcSet findresource begin 12 dict begin begincmap\n"
                    "/CMapName /pdfnvim def /CMapType 2 def\n1 begincodespacerange <00> <ff> endcodespacerange\n"
                    + "\n".join(chunks)
                    + "\nendcmap CMapName currentdict /CMap defineresource pop end end\n")
            new = doc.get_new_xref()
            doc.update_object(new, "<<>>")
            doc.update_stream(new, cmap.encode())
            doc.xref_set_key(x, "ToUnicode", "%d 0 R" % new)
        return doc

    if file not in readables or readables[file][0] != mtime:
        readables[file] = (mtime, make())
    return readables[file][1]


def selection(file, mtime, p, sel):
    """The text from sel's a to its b (with "lines", from the start of a's
    line to the end of b's): its text, and a rect per line both as shown and
    on the unrotated page (for a highlight's quads)."""
    t = page_text(file, mtime, p)
    if not t.chars:
        return "", [], []
    i, j = sorted((t.nearest(sel["a"]), t.nearest(sel["b"])))
    if sel.get("lines"):
        i, j = t.lines[t.chars[i][3]][0], t.lines[t.chars[j][3]][1] - 1
    lines = {}
    for shown, raw, _, line in t.chars[i:j + 1]:
        if line in lines:
            lines[line] = (lines[line][0] | shown, lines[line][1] | raw)
        else:
            lines[line] = (shown, raw)
    return joined(t, range(i, j + 1)), [v[0] for v in lines.values()], [v[1] for v in lines.values()]


def joined(t, chosen):
    """The text of t's characters chosen (their indices, in order), a line's
    run of them after another's with a space."""
    parts = {}
    for k in chosen:
        parts.setdefault(t.chars[k][3], []).append(t.chars[k][2])
    text = ""
    for part in ("".join(cs).strip() for cs in parts.values()):
        # a word broken over two lines ("sys-" "tems") whole again
        if text.endswith("-") and text[-2:-1].isalpha() and part[:1].islower():
            text = text[:-1] + part
        else:
            text = (text + " " + part).strip()
    return text


def highlighted(file, mtime, p, a):
    """{"text": what a highlight a covers (the characters whose middle is in
    its quads, on the unrotated page as they are; "" for other comments),
    "order": where a is in the page's reading order (its first character's,
    or the one nearest its top left)}."""
    t = page_text(file, mtime, p)
    v, chosen = a.vertices, []
    if a.type[0] == fitz.PDF_ANNOT_HIGHLIGHT and v and len(v) % 4 == 0:
        quads = [fitz.Quad(v[i:i + 4]).rect for i in range(0, len(v), 4)]
        chosen = [k for k, c in enumerate(t.chars)
                  if any(q.contains(fitz.Point((c[1].x0 + c[1].x1) / 2, (c[1].y0 + c[1].y1) / 2)) for q in quads)]
    corner = (a.rect * p.rotation_matrix).tl
    order = chosen[0] if chosen else t.nearest(dict(x=corner.x, y=corner.y)) if t.chars else 0
    return dict(text=joined(t, chosen), order=order)


def matches(file, mtime, p, search):
    """Where search ({"pattern": text, "ignore": case or not}) matches on p,
    in reading order: each (first, past last) of its characters. The pattern
    is plain text; a space in it matches any run of space or line break."""
    key = (file, mtime, p.number, search["pattern"], bool(search.get("ignore")))

    def make():
        words = search["pattern"].split()
        if not words:
            return []
        t = page_text(file, mtime, p)
        string, owner = t.flat()
        rx = re.compile(r"\s+".join(map(re.escape, words)), re.I if search.get("ignore") else 0)
        out = []
        for m in rx.finditer(string):
            ks = [k for k in owner[m.start():m.end()] if k is not None]
            if ks:
                out.append((ks[0], ks[-1] + 1))
        return out

    return cached(found, key, make)


def kind(c):
    """A character's class, as Vim's words have them: 0 blank, 1 a word's
    letters, 2 punctuation."""
    return 0 if c.isspace() or not c else 1 if c.isalnum() or c == "_" else 2


def move(r):
    """Where the cursor at ("page", "x", "y") goes by "motion" ("count"
    times), as Vim moves it over text: h l j k w b e 0 ^ $ { } gg G, f F t T
    (to "char" on the line; "again" for ; and , past a t's char next to it),
    / ? (to the next or last match of "search", as matches() takes it; "wrap"
    round the document's end; {"page": null, "missing": true} if none), or
    here (the character there). j and k keep to the column "want"; "stay" keeps it
    on its page. Reply: {"page", "x", "y" (the character's middle), "want",
    "x0", "y0", "x1", "y1" (its box)}, all in points; or {"page": null} when
    the document has no text."""
    mtime, doc = document(r["file"])
    stay = r.get("stay")
    text = lambda n: page_text(r["file"], mtime, doc[n])

    def with_text(n, d):
        """The nearest page from n on, in direction d, with text."""
        while 0 <= n < doc.page_count:
            if text(n).chars:
                return n
            if stay:
                return None
            n += d
        return None

    def step(pos, d):
        n, i = pos
        if 0 <= i + d < len(text(n).chars):
            return n, i + d
        if stay:
            return None
        m = with_text(n + d, d)
        return m is not None and (m, 0 if d > 0 else len(text(m).chars) - 1) or None

    def kind_at(pos):
        return kind(text(pos[0]).chars[pos[1]][2])

    def line(pos):
        return pos[0], text(pos[0]).chars[pos[1]][3]

    def word_start(pos):
        prev, p = kind_at(pos), pos
        while q := step(p, 1):
            k = kind_at(q)
            if line(q) != line(p):
                prev = 0
            if k and k != prev:
                return q
            prev, p = k, q
        return p

    def word_edge(pos, d):
        """e (d 1) or b (d -1): the next end, or the last start, of a word."""
        p, last = step(pos, d), pos
        while p:
            k, q = kind_at(p), step(p, d)
            if k and (not q or line(q) != line(p) or kind_at(q) != k):
                return p
            last, p = p, q
        return last

    def in_line(pos, which):
        n, i = pos
        t = text(n)
        a, b = t.lines[t.chars[i][3]]
        if which == "0":
            return n, a
        if which == "$":
            return n, b - 1
        return n, next((k for k in range(a, b) if kind(t.chars[k][2])), a)

    def find(pos, motion, ch):
        """f F t T: the next ch on the line, or the character before it."""
        n, i = pos
        t = text(n)
        a, b = t.lines[t.chars[i][3]]
        d = 1 if motion in ("f", "t") else -1
        till = motion in ("t", "T")
        k = i + d * (2 if till and r.get("again") else 1)
        while a <= k < b:
            if t.chars[k][2] == ch:
                return n, k - d if till else k
            k += d
        return pos

    def to_line(pos, d, want):
        n, i = pos
        t = text(n)
        k = t.chars[i][3] + d
        if not 0 <= k < len(t.lines):
            m = None if stay else with_text(n + d, d)
            if m is None:
                return pos
            n, t = m, text(m)
            k = 0 if d > 0 else len(t.lines) - 1
        a, b = t.lines[k]
        return n, min(range(a, b), key=lambda j: abs((t.chars[j][0].x0 + t.chars[j][0].x1) / 2 - want))

    def block_start(t, k):
        return next(j for j in range(k, -1, -1) if j == 0 or t.blocks[j - 1] != t.blocks[k])

    def paragraph(pos, d):
        """} (d 1) or { (d -1): the next paragraph's start, or this one's
        (the last one's when on it)."""
        n, i = pos
        t = text(n)
        k = t.chars[i][3]
        if d < 0 and t.lines[block_start(t, k)][0] < i:
            return n, t.lines[block_start(t, k)][0]
        if d > 0:
            to = next((j for j in range(k + 1, len(t.lines)) if t.blocks[j] != t.blocks[k]), None)
        else:
            s0 = block_start(t, k)
            to = block_start(t, s0 - 1) if s0 > 0 else None
        if to is not None:
            return n, t.lines[to][0]
        m = None if stay else with_text(n + d, d)
        if m is None:
            return pos
        tm = text(m)
        return m, tm.lines[0 if d > 0 else block_start(tm, len(tm.lines) - 1)][0]

    def search(pos, d):
        """/ (d 1) or ? (d -1): the next match's first character from pos,
        round the end to the other (with "wrap", as 'wrapscan'); None if none."""
        n, i = pos
        for k in range(doc.page_count + 1):
            m = n + d * k
            if not 0 <= m < doc.page_count:
                if not r.get("wrap"):
                    return None
                m %= doc.page_count
            starts = [a for a, _ in matches(r["file"], mtime, doc[m], r["search"])]
            if k == 0:
                starts = [a for a in starts if (a > i if d > 0 else a < i)]
            elif k == doc.page_count:
                starts = [a for a in starts if (a <= i if d > 0 else a >= i)]
            if starts:
                return m, starts[0] if d > 0 else starts[-1]
        return None

    motion, count = r["motion"], int(r.get("count") or 0)
    n = with_text(int(r["page"]), 1)
    if n is None:
        n = with_text(int(r["page"]), -1)
    if n is None:
        return dict(page=None)
    pos = (n, text(n).nearest(r) if n == int(r["page"]) else 0)
    want = r.get("want")
    if motion in ("gg", "G"):
        if count:
            m = with_text(min(count, doc.page_count) - 1, 1)
            pos = (m, 0) if m is not None else pos
        else:
            d = 1 if motion == "gg" else -1
            m = with_text(0 if d > 0 else doc.page_count - 1, d)
            pos = (m, 0 if d > 0 else text(m).lines[-1][0])
    elif motion != "here":
        for _ in range(max(1, count)):
            if motion in ("h", "l"):
                q = step(pos, -1 if motion == "h" else 1)
                pos = q if q and line(q) == line(pos) else pos
            elif motion in ("j", "k"):
                if want is None:
                    rc = text(pos[0]).chars[pos[1]][0]
                    want = (rc.x0 + rc.x1) / 2
                pos = to_line(pos, 1 if motion == "j" else -1, want)
            elif motion == "w":
                pos = word_start(pos)
            elif motion in ("e", "b"):
                pos = word_edge(pos, 1 if motion == "e" else -1)
            elif motion in ("0", "^", "$"):
                pos = in_line(pos, motion)
            elif motion in ("{", "}"):
                pos = paragraph(pos, -1 if motion == "{" else 1)
            elif motion in ("f", "F", "t", "T"):
                q = find(pos, motion, r["char"])
                if q == pos:
                    break
                pos = q
            elif motion in ("/", "?"):
                q = search(pos, 1 if motion == "/" else -1)
                if q is None:
                    return dict(page=None, missing=True)
                pos = q
    rc = text(pos[0]).chars[pos[1]][0]
    if motion not in ("j", "k"):
        want = None
    return dict(page=pos[0], x=(rc.x0 + rc.x1) / 2, y=(rc.y0 + rc.y1) / 2, want=want,
                x0=rc.x0, y0=rc.y0, x1=rc.x1, y1=rc.y1)


HIGHLIGHTS = (fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE, fitz.PDF_ANNOT_STRIKE_OUT, fitz.PDF_ANNOT_SQUIGGLY)


def marks(file, mtime, p, links=None, scale=1):
    """p's comments, top to bottom: each (its xref, its first line's box, its
    colour, the side its text goes on, its text). The sides are links' sides, each
    comment on the one of the page it is on, so its line crosses no more of
    the page than it must, unless that side has no room left beside the page; its text, at most links' "lines" rows tall,
    in a box starting the row above its own or below the one before. Its line runs just under its
    text, not through the words beside it."""
    key = (file, mtime, p.number, json.dumps(links, sort_keys=True), round(scale, 6))
    return cached(laid, key, lambda: lay_out(p, links, scale))


def ordered(p):
    """p's comments in reading order, as (annotation, first rect, colour):
    neighbours of one colour alternate it with a lighter shade, to tell
    them apart."""
    found = []
    for a in p.annots():
        if not is_comment(a):
            continue
        v = a.vertices
        if a.type[0] in HIGHLIGHTS and v and len(v) % 4 == 0:
            first = fitz.Quad(v[:4]).rect * p.rotation_matrix
        else:
            first = a.rect * p.rotation_matrix
        found.append((a, first, a.colors.get("stroke") or (1, 0.85, 0)))
    found.sort(key=lambda f: (f[1].y0, f[1].x0))
    prev, odd, out = None, False, []
    for a, first, color in found:
        odd = not odd if color == prev else False
        prev = color
        out.append((a, first, tuple(c + (1 - c) * 0.35 for c in color) if odd else color))
    return out


def lay_out(p, links, scale):
    found = ordered(p)
    sides = links["sides"] if links else ["right"]
    row, width = (links["row"] / scale, max(1, links["cols"] - 4)) if links else (0, 1)
    most = links.get("lines") if links else None
    below = {side: 0 for side in sides}
    out = []
    for a, first, color in found:
        y = first.y1 + 1
        lines = sum(-(-len(l.strip()) // width) for l in a.info.get("content", "").split("\n") if l.strip())
        lines = min(lines, most) if most else lines
        near = "left" if first.x0 + first.x1 < p.rect.width else "right"
        tall = (max(lines, 1) + 2) * row

        def full(s):
            return max(y - row, below[s]) + tall > p.rect.height

        # the near side, unless the page has no room left there
        side = min(sides, key=lambda s: (full(s), s != near, max(y - row, below[s])))
        below[side] = max(y - row, below[side]) + tall
        out.append((a.xref, first, color, side, a.info.get("content", "")))
    return out


def has_comments(file, mtime, doc):
    return fact(file, mtime, "any", lambda: any(is_comment(a) for p in doc for a in p.annots()))


def sheet(file, mtime, p):
    """p with its comments baked into its content, to show with it."""

    def make():
        one = fitz.open()
        one.insert_pdf(p.parent, from_page=p.number, to_page=p.number)
        page = one[0]
        for a, _, color in ordered(page):
            if a.colors.get("stroke") != list(color) and a.type[0] in HIGHLIGHTS:
                a.set_colors(stroke=color)
                a.update()
        a = None
        del page  # kept past bake, it would draw the annotations again
        one.bake()
        return one, one[0]  # one kept alive with its page

    return cached(sheets, (file, mtime, p.number), make)[1]


def link(pix, scale, row, color, at, edge, y):
    """On pix, a dashed line in color from (at, y) toward the page's edge at
    x edge, ending on the middle of y's row (pix's rows row pixels tall), where
    the comment's line beside the page goes on from: it bends to it just
    inside the edge, in the page's margin, off the text."""
    mid = y // row * row + row // 2
    thick = max(1, round(0.6 * scale))
    on, off = max(2, round(2 * scale)), max(1, round(1.5 * scale))
    bend = edge - round(3 * scale) if edge > at else edge + round(3 * scale)
    dark = tuple(round(c * 191) for c in color)
    if max(y, mid) + thick <= 0 or min(y, mid) >= pix.height:
        return  # not on pix: a strip of rows above or below it

    def fill(x0, y0, x1, y1):
        box = fitz.IRect(min(x0, x1), min(y0, y1), max(x0, x1) + thick, max(y0, y1) + thick) & pix.irect
        paint(pix, box, dark)

    # the dashes, in one go: the strip under them taken, dashed, put back
    lo, hi = min(at, bend), max(at, bend)
    box = fitz.IRect(lo, y, hi, y + thick) & pix.irect
    if not box.is_empty:
        under = fitz.Pixmap(fitz.csRGB, box, False)
        under.copy(pix, box)
        rows, stride, step = bytearray(under.samples), under.stride, 1 if bend > at else -1
        for x in range(at, bend, step * (on + off)):
            a = max(min(x, x + step * (on - 1)), box.x0) - box.x0
            b = min(max(x, x + step * (on - 1)) + thick, box.x1) - box.x0
            for r in range(box.height) if a < b else []:
                rows[r * stride + a * 3:r * stride + b * 3] = bytes(dark) * (b - a)
        dashed = fitz.Pixmap(fitz.csRGB, box.width, box.height, bytes(rows), False)
        dashed.set_origin(box.x0, box.y0)
        pix.copy(dashed, box)
    fill(bend, y, bend, mid)
    fill(bend, mid, edge, mid)


def sizes(file, mtime, doc):
    """Each page's rect, in points."""
    return fact(file, mtime, "sizes", lambda: [q.rect for q in doc])


def fits(p, scale):
    """Whether p is drawn whole at scale, to cut views from."""
    return p.rect.width * p.rect.height * scale * scale <= MAX_PIXELS


def draw_ahead(r, mtime, doc, scale, links, near, seen):
    """Ahead of the view: the pages seen drawn whole (a view only drew its
    part), and their text, for the cursor's first move; then the pages near,
    nearest first, laid out and drawn; one step at a time, each a function
    for the idle loop."""
    del ahead[:]
    for n in seen + near:
        if 0 <= n < doc.page_count and fits(doc[n], scale):
            def step(n=n):
                p = doc[n]
                marks(r["file"], mtime, p, links, scale)
                src = sheet(r["file"], mtime, p) if links else p
                ahead.insert(0, lambda: whole_page(r["file"], mtime, p, bool(links), src, scale))
            ahead.append(step)
        if n in seen:
            ahead.append(lambda n=n: page_text(r["file"], mtime, doc[n]))


def piece(r, mtime, p, scale, links, rect):
    """The part rect (in p's pixels at scale) of p drawn, with its comments'
    links, origin at rect's corner; and p's marks."""
    found = marks(r["file"], mtime, p, links, scale)
    src = sheet(r["file"], mtime, p) if links else p
    # the whole page when drawn already; else only the part, quicker, the
    # whole drawn while idle
    if fits(p, scale) and page_key(r["file"], mtime, p, bool(links), scale) in pages:
        page = whole_page(r["file"], mtime, p, bool(links), src, scale)
        pix = fitz.Pixmap(fitz.csRGB, rect & page.irect, False)
        pix.copy(page, pix.irect)
    else:
        pix = src.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=fitz.Rect(rect) / scale, alpha=False)
    return pix, found


def render(r):
    mtime, doc = document(r["file"])
    p = doc[max(0, min(int(r["page"]), doc.page_count - 1))]
    width, height = int(r["width"]), int(r["height"])
    pw, ph = p.rect.width, p.rect.height
    if "scale" in r:
        scale = float(r["scale"])
        zoom = scale / min(width / pw, height / ph)
    else:
        fit = min(int(r.get("base", width)) / pw, height / ph)
        zoom = max(1, width / pw / fit) if r["zoom"] == "width" else float(r["zoom"])
        scale = fit * zoom
    links = r.get("links")
    m = fitz.Matrix(scale, scale)
    # the pages it may show, stacked gap pixels apart: py and the tops are
    # from the first one's top
    continuous = bool(r.get("continuous"))
    shown = range(doc.page_count) if continuous else [p.number]
    rects = sizes(r["file"], mtime, doc)
    tops, top = {}, 0
    for n in shown:
        tops[n] = top
        top += (rects[n] * m).irect.height + int(r.get("gap", 0))
    pxh = top - int(r.get("gap", 0))
    pxw = max((rects[n] * m).irect.width for n in shown)
    w, h = min(pxw, width), min(pxh, height)
    if "scale" in r:
        px, py = int(r["px"]), int(r["py"])
    else:
        px, py = round(float(r["x"]) * scale), tops[p.number] + round(float(r["y"]) * scale)
    px, py = max(0, min(px, pxw - w)), max(0, min(py, pxh - h))
    strip = r.get("strip")
    if strip:
        # only the rows the selection and the cursor take, and took
        now, row = marked(r, mtime, doc, scale, tops), int(strip["row"])
        band = [m for m in (now, strip.get("keep")) if m]
        r0 = max(0, (min(b[0] for b in band) - py) // row) if band else 0
        r1 = min(h // row, -(-(max(b[1] for b in band) - py) // row)) if band else 0
        if r1 <= r0:
            return dict(marked=now, strip=None)
        return dict(render(dict(r, strip=None, py=py + r0 * row, height=(r1 - r0) * row)), strip=[r0, r1])
    # filled from bytes: set_rect fills pixel by pixel in Python, seconds a view
    bg = r.get("bg", "#000000")
    pix = fitz.Pixmap(fitz.csRGB, w, h, bytes.fromhex(bg[1:]) * (w * h), False)
    reply, pages = {"marked": marked(r, mtime, doc, scale, tops)}, []
    sel = r.get("select")
    for n in shown:
        if tops[n] >= py + h or tops[n] + (rects[n] * m).irect.height <= py:
            continue
        q = doc[n]
        part, found = piece(r, mtime, q, scale, links, fitz.IRect(px, py - tops[n], px + w, py - tops[n] + h))
        look = r.get("look") or {}
        if look.get("search"):
            t = page_text(r["file"], mtime, q)
            boxes = []
            for a, b in matches(r["file"], mtime, q, look["search"]):
                lines = {}
                for k in range(a, b):
                    c = t.chars[k]
                    lines[c[3]] = lines[c[3]] | c[0] if c[3] in lines else c[0]
                boxes += [rc * scale for rc in lines.values()]
            shade(part, boxes, look["search"])
        if sel and sel.get("page", n) == n:
            text, boxes, _ = selection(r["file"], mtime, q, sel)
            shade(part, [rc * scale for rc in boxes], look.get("visual"))
            reply["selected"] = text
        lit = [fitz.Rect(f["x0"], f["y0"], f["x1"], f["y1"]) * scale for f in r.get("flash") or [] if f["page"] == n]
        if lit:
            shade(part, lit, look.get("flash"))
        cur = r.get("cursor")
        if cur and cur.get("page") == n and page_text(r["file"], mtime, q).chars:
            t = page_text(r["file"], mtime, q)
            caret(part, t.chars[t.nearest(cur)][0] * scale, look.get("cursor"))
        part.set_origin(part.x - px, part.y + tops[n] - py)
        pix.copy(part, part.irect)
        for _, first, color, side, _ in found if links else []:
            x0, x1 = (first.x0, 0) if side == "left" else (first.x1, rects[n].width)
            link(pix, scale, links["row"], color, round(x0 * scale) - px, round(x1 * scale) - px,
                 round(tops[n] + (first.y1 + 1) * scale) - py)
        pages.append(dict(page=n, top=tops[n], marks=[
            dict(id=xref, y=first.y1 + 1, side=side, content=content,
                 color="#%02x%02x%02x" % tuple(round(c * 255) for c in color))
            for xref, first, color, side, content in found]))
    save_png(pix, r["out"])
    # next, the pages it goes on to: below first, as reading goes
    seen = [g["page"] for g in pages]
    draw_ahead(r, mtime, doc, scale, links, [seen[-1] + 1, seen[0] - 1, seen[-1] + 2] if continuous else
               [p.number + 1, p.number - 1], seen)
    # the page at the view's top, and where in it
    at = max((n for n in shown if tops[n] <= py), key=lambda n: tops[n])
    reply["tops"] = [tops[n] for n in shown] if continuous and "scale" not in r else None
    top = next((g for g in pages if g["page"] == at), dict(marks=[]))
    return dict(reply, page=at, pages=pages, notes=len(top["marks"]), marks=top["marks"],
                commented=has_comments(r["file"], mtime, doc), count=doc.page_count, iw=pix.width, ih=pix.height,
                x=px / scale, y=(py - tops[at]) / scale, mx=(pxw - w) / scale, my=(pxh - h - tops[at]) / scale,
                vw=w / scale, vh=h / scale, pw=rects[at].width, ph=rects[at].height,
                zoom=zoom, scale=scale, px=px, py=py, pxw=pxw, pxh=pxh)


def save_png(pix, out):
    """pix (RGB) as a PNG at out, compressed less than MuPDF does: a third of
    the time, for a tenth more bytes."""
    stride, data = pix.stride, pix.samples

    def chunk(kind, body):
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    rows = b"".join(b"\0" + data[y * stride:(y + 1) * stride] for y in range(pix.height))
    with open(out, "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", pix.width, pix.height, 8, 2, 0, 0, 0))
                + chunk(b"IDAT", zlib.compress(rows, 1)) + chunk(b"IEND", b""))


def marked(r, mtime, doc, scale, tops):
    """Where r's selection, cursor and flash are: [y0, y1], in pixels from
    the top of the first page in tops (those shown), or None."""
    ys = [(tops[f["page"]] + f["y0"] * scale, tops[f["page"]] + f["y1"] * scale)
          for f in r.get("flash") or [] if f["page"] in tops]
    sel, cur = r.get("select"), r.get("cursor")
    if sel and sel.get("page") in tops:
        q = doc[sel["page"]]
        ys += [(tops[q.number] + b.y0 * scale, tops[q.number] + b.y1 * scale)
               for b in selection(r["file"], mtime, q, sel)[1]]
    if cur and cur.get("page") in tops:
        t = page_text(r["file"], mtime, doc[cur["page"]])
        if t.chars:
            b = t.chars[t.nearest(cur)][0]
            ys.append((tops[cur["page"]] + b.y0 * scale, tops[cur["page"]] + b.y1 * scale))
    return [int(min(y[0] for y in ys)), -int(-max(y[1] for y in ys))] if ys else None


def rgb(color):
    return int(color[1:], 16)


def shade(part, rects, colors):
    """rects of part drawn as Vim draws text in colors' {"fg", "bg"}: its ink
    in fg, its paper bg, what is between between them. Each pixel once, where
    rects overlap (a line's tall letters over the next) too."""
    colors = colors or {"fg": "#ffffff", "bg": "#000000"}
    boxes = [b for b in (rc.irect & part.irect for rc in rects) if not b.is_empty]
    if not boxes:
        return
    whole = fitz.IRect(boxes[0])
    for b in boxes[1:]:
        whole |= b
    tinted = fitz.Pixmap(fitz.csRGB, whole, False)
    tinted.copy(part, whole)
    tinted.tint_with(rgb(colors["fg"]), rgb(colors["bg"]))
    for b in boxes:
        part.copy(tinted, b)


def caret(part, rect, look):
    """The cursor on the character at rect, as Vim's: a block over it in its
    colours, or a bar ("ver") left of it or under it ("hor"), size percent of
    it, in its bg."""
    look = look or {"shape": "block"}
    shape, size = look.get("shape", "block"), int(look.get("size") or 25) / 100
    if shape == "ver":
        rect = fitz.Rect(rect.x0, rect.y0, rect.x0 + max(2, rect.width * size), rect.y1)
    elif shape == "hor":
        rect = fitz.Rect(rect.x0, rect.y1 - max(2, rect.height * size), rect.x1, rect.y1)
    else:
        return shade(part, [rect], look if "fg" in look else None)
    c = rgb(look.get("bg", "#000000"))
    paint(part, rect.irect, (c >> 16, c >> 8 & 255, c & 255))


def paint(pix, box, color):
    """box of pix filled with color (r, g, b): from bytes, as set_rect fills
    pixel by pixel in Python."""
    box = fitz.IRect(box) & pix.irect
    if box.is_empty:
        return
    solid = fitz.Pixmap(fitz.csRGB, box.width, box.height, bytes(color) * (box.width * box.height), False)
    solid.set_origin(box.x0, box.y0)
    pix.copy(solid, box)


def is_comment(a):
    return a.type[0] in (fitz.PDF_ANNOT_TEXT, fitz.PDF_ANNOT_FREE_TEXT) or bool(a.info.get("content"))


def describe(p, a):
    return dict(id=a.xref, page=p.number, type=a.type[1], content=a.info.get("content", ""),
                rect=list(a.rect * p.rotation_matrix))


def comments(r):
    mtime, doc = document(r["file"])
    return dict(comments=[dict(describe(p, a), **highlighted(r["file"], mtime, p, a))
                          for p in doc for a in p.annots() if is_comment(a)])


def covers(p, a, pt):
    """Whether a shows at pt: on a highlight's text, not just its box."""
    v = a.vertices
    if a.type[0] == fitz.PDF_ANNOT_HIGHLIGHT and v and len(v) % 4 == 0:
        return any(pt in fitz.Quad(v[i:i + 4]).rect * p.rotation_matrix for i in range(0, len(v), 4))
    return pt in a.rect * p.rotation_matrix


# A link's target as a URL to open, by the link's kind (fitz.LINK_*): one
# entry each; a path is from the PDF's folder.
def path_url(file, path):
    return "file://" + os.path.join(os.path.dirname(os.path.abspath(file)), path)


targets = {
    fitz.LINK_URI: lambda file, l: l.get("uri"),
    fitz.LINK_LAUNCH: lambda file, l: l.get("file") and path_url(file, l["file"]),
    fitz.LINK_GOTOR: lambda file, l: l.get("file") and path_url(file, l["file"]) + "#page=%d" % (l.get("page", 0) + 1),
}


def link_at(file, p, pt):
    """The URL of the link at pt on page p, as targets gives it; None."""
    for l in p.get_links():
        if l["from"].contains(pt) and l["kind"] in targets:
            return targets[l["kind"]](file, l)


def at(r):
    mtime, doc = document(r["file"])
    p = doc[int(r["page"])]
    pt = fitz.Point(float(r["x"]), float(r["y"]))
    hits = [a for a in p.annots() if is_comment(a) and covers(p, a, pt)]
    t = page_text(r["file"], mtime, p)
    if not hits and t.chars:
        # beside a character, in the gap between lines: on it
        c = t.chars[t.nearest(r)][0]
        if pt.distance_to(c) < (c.y1 - c.y0) / 2:
            mid = fitz.Point((c.x0 + c.x1) / 2, (c.y0 + c.y1) / 2)
            hits = [a for a in p.annots() if is_comment(a) and covers(p, a, mid)]
    return dict(comment=describe(p, hits[-1]) if hits else None, link=link_at(r["file"], p, pt))


def page_words(t):
    """t's words in reading order, each (its letters and digits, casefolded,
    as they compare; its characters, as t has them)."""
    if not hasattr(t, "words"):
        s, owner = t.flat()
        t.words = [(m.group().casefold(), sorted({owner[i] for i in range(*m.span()) if owner[i] is not None}))
                   for m in re.finditer(r"\w+", s)]
    return t.words


def compared(word):
    return "".join(re.findall(r"\w", word)).casefold()


def align(a, b, i):
    """Which of b is a[i]: through the runs of words a and b share (difflib's),
    as far into a gap in b as it is into a's when no run has it. None when
    they share none."""
    runs = [m for m in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks() if m.size]
    if not runs:
        return None
    before = (0, 0)  # the ends of the last run before i: in a, in b
    for m in runs:
        if m.a <= i < m.a + m.size:
            return m.b + i - m.a
        if m.a > i:
            gap_a, gap_b = m.a - before[0], m.b - before[1]
            return min(len(b) - 1, before[1] + (i - before[0]) * gap_b // max(gap_a, 1))
        before = (m.a + m.size, m.b + m.size)
    return min(len(b) - 1, before[1] + i - before[0])


def word_box(r):
    mtime, doc = document(r["file"])
    p = doc[int(r["page"])]
    t = page_text(r["file"], mtime, p)
    # the page's words in SyncTeX's lines, and in those just above and below,
    # where the source's words around may be
    near = []
    for b in r["boxes"]:
        h = b["y1"] - b["y0"]
        near.append(fitz.Rect(b["x0"], b["y0"] - h, b["x1"], b["y1"] + h))
    mine = [w for w in page_words(t)
            if any(q.contains((t.chars[w[1][0]][1].tl + t.chars[w[1][0]][1].br) / 2) for q in near)]
    j = align([compared(w) for w in r["words"]], [w[0] for w in mine], int(r["at"]))
    if j is None:
        return dict(boxes=None)
    lines = {}
    for k in mine[j][1]:
        lines[t.chars[k][3]] = lines.get(t.chars[k][3], fitz.Rect()) | t.chars[k][0]
    return dict(boxes=[dict(page=p.number, x0=b.x0, y0=b.y0, x1=b.x1, y1=b.y1) for b in lines.values()])


CONTEXT = 12  # words each side of the one clicked that word_at lines up


def word_at(r):
    mtime, doc = document(r["file"])
    p = doc[int(r["page"])]
    t = page_text(r["file"], mtime, p)
    words = page_words(t)
    if not words:
        return dict(at=None)
    k = t.nearest(r)
    c = t.chars[k][0]
    if fitz.Point(float(r["x"]), float(r["y"])).distance_to(c) > 2 * (c.y1 - c.y0):
        return dict(at=None)  # nowhere near text: a figure's
    # the word with that character, else (a space) the one nearest it
    j = min(range(len(words)), key=lambda n: 0 if words[n][1][0] <= k <= words[n][1][-1]
            else min(abs(words[n][1][0] - k), abs(words[n][1][-1] - k)))
    lo = max(0, j - CONTEXT)
    return dict(at=align([w[0] for w in words[lo:j + CONTEXT + 1]], [compared(w) for w in r["words"]], j - lo))


def find(doc, xref):
    for p in doc:
        for a in p.annots():
            if a.xref == xref:
                return p, a
    raise KeyError(f"no comment #{xref}")


def change(doc, changes):
    """Make changes; the ids of the comments added."""
    file = doc.name
    added = []
    for c in changes:
        if c["do"] == "add":
            p = doc[int(c["page"])]
            quads = c.get("select") and selection(file, os.stat(file).st_mtime, p, c["select"])[2]
            if quads:
                a = p.add_highlight_annot(quads)
            else:
                # x, y are where it shows; the note's point is on the unrotated page
                # (kept on the page)
                x = max(0, min(float(c["x"]), p.rect.width - 20))
                y = max(0, min(float(c["y"]), p.rect.height - 20))
                at = fitz.Point(x, y) * p.derotation_matrix
                a = p.add_text_annot(at, c["content"], icon="Comment")
                a.set_popup(beside(p, a))
            a.set_info(content=c["content"], title=c.get("author") or getpass.getuser())
            if c.get("color"):
                a.set_colors(stroke=[int(c["color"][i:i + 2], 16) / 255 for i in (1, 3, 5)])
            a.update()
            # its own name: PyMuPDF's start again with each opening
            doc.xref_set_key(a.xref, "NM", fitz.get_pdf_str(c.get("name") or str(uuid.uuid4())))
            added.append(a.xref)
        elif c["do"] == "set":
            _, a = find(doc, int(c["id"]))
            a.set_info(content=c["content"])
            a.update()
            doc.xref_set_key(a.xref, "M", fitz.get_pdf_str(fitz.get_pdf_now()))
        elif c["do"] == "delete":
            p, a = find(doc, int(c["id"]))
            p.delete_annot(a)
    return added


def refs(doc, xref, key):
    """The objects an array key of xref points to."""
    t, v = doc.xref_get_key(xref, key)
    if t == "xref":
        v = doc.xref_object(int(v.split()[0]))
    return [int(x) for x in re.findall(r"(\d+) 0 R", v)] if t in ("array", "xref") else []


def beside(p, a):
    """Where a's popup opens: to its right, on the page."""
    x = max(0, min(a.rect.x1, p.rect.width - 200))
    y = max(0, min(a.rect.y0, p.rect.height - 100))
    return fitz.Rect(x, y, x + 200, y + 100)


def tidy(doc):
    """Make each comment one every reader opens: linked to its page, with a
    popup to read it in, and dates; drop popups whose comment is gone."""
    now = fitz.get_pdf_str(fitz.get_pdf_now())
    for p in doc:
        annots = refs(doc, p.xref, "Annots")
        keep = []
        for x in annots:
            t, parent = doc.xref_get_key(x, "Parent")
            if doc.xref_get_key(x, "Subtype")[1] == "/Popup" and t == "xref":
                parent = int(parent.split()[0])
                if parent not in annots:
                    continue
                if doc.xref_get_key(parent, "Popup")[0] == "null":
                    doc.xref_set_key(parent, "Popup", f"{x} 0 R")
            keep.append(x)
        if keep != annots:
            doc.xref_set_key(p.xref, "Annots", "[" + " ".join(f"{x} 0 R" for x in keep) + "]")
            p = doc.reload_page(p)
        for a in p.annots():
            if not is_comment(a) or a.type[0] == fitz.PDF_ANNOT_FREE_TEXT:
                continue
            if doc.xref_get_key(a.xref, "P")[0] == "null":
                doc.xref_set_key(a.xref, "P", f"{p.xref} 0 R")
            for key in ("CreationDate", "M"):
                if doc.xref_get_key(a.xref, key)[0] == "null":
                    doc.xref_set_key(a.xref, key, now)
            if doc.xref_get_key(a.xref, "Popup")[0] == "null":
                a.set_popup(beside(p, a))
            popup = int(doc.xref_get_key(a.xref, "Popup")[1].split()[0])
            if doc.xref_get_key(popup, "Open")[0] == "null":
                doc.xref_set_key(popup, "Open", "false")


def write(file, data):
    tmp = file + ".pdfnvim-tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, file)


def read(file):
    with open(file, "rb") as f:
        return f.read()


def digest(data):
    return hashlib.sha1(data).digest()


history = {}  # by file: its undo and redo steps, each one apply's, the last last
MAX_UNDO = 200


def remember(file, before, after):
    """The step from bytes before to after, undone and redone as one: most
    often an incremental save, kept as what it appended."""
    if after.startswith(before):
        step = dict(cut=len(before), tail=after[len(before):])
    else:
        step = dict(before=before, after=after)
    step.update(old=digest(before), new=digest(after))
    h = history.setdefault(file, dict(undo=[], redo=[]))
    h["undo"] = h["undo"][-(MAX_UNDO - 1):] + [step]
    h["redo"] = []


def save(file, doc):
    if doc.can_save_incrementally():
        doc.saveIncr()
    else:
        tmp = file + ".pdfnvim-tmp"
        doc.save(tmp, garbage=1, deflate=True)
        os.replace(tmp, file)
    docs.pop(file, None)


def apply(r):
    file = r["file"]
    _, doc = document(file)
    if file in pictures:
        raise ValueError("comments go in PDFs only, not in an image")
    before = read(file)
    try:
        added = change(doc, r["changes"])
        tidy(doc)
    except Exception:
        docs.pop(file, None)  # not half the changes in the next save
        raise
    save(file, doc)
    remember(file, before, read(file))
    keep(file, *document(file))
    return dict(comments(r), added=added)


def undo(r):
    """Undo (or, redo true, redo) the last n applies to the file, whichever
    comments they changed: the file as it was, byte for byte, so as its
    comments' ids. Stops at one changed since by something else."""
    file, back = r["file"], not r.get("redo")
    h = history.get(file, dict(undo=[], redo=[]))
    take, give = (h["undo"], h["redo"]) if back else (h["redo"], h["undo"])
    was = {(c["id"], c["content"], c["page"]) for c in comments(r)["comments"]}
    done, stale = 0, False
    for _ in range(int(r.get("n", 1))):
        if not take:
            break
        step, now = take[-1], read(file)
        if digest(now) != (step["new"] if back else step["old"]):
            history.pop(file, None)  # changed elsewhere: none of it holds now
            stale = True
            break
        if "cut" in step:
            data = now[:step["cut"]] if back else now + step["tail"]
        else:
            data = step["before"] if back else step["after"]
        write(file, data)
        docs.pop(file, None)
        give.append(take.pop())
        done += 1
    if done:
        keep(file, *document(file))
    out = comments(r)
    now = {(c["id"], c["content"], c["page"]) for c in out["comments"]}
    pages = [page for _, _, page in was ^ now]
    return dict(out, done=done, stale=stale, page=min(pages) if pages else None)


def kept_at(file):
    return os.path.join(STORE, os.path.abspath(file).replace(os.sep, "%") + ".json")


def kept(file):
    """file's comments as keep last kept them."""
    try:
        with open(kept_at(file), encoding="utf-8") as f:
            return json.load(f)["comments"]
    except (OSError, ValueError, KeyError):
        return []


def name(p, a):
    """a's own name (NM), else one from where it is and what it says."""
    return a.info.get("id") or f"{p.number}:{a.type[1]}:{a.info.get('content', '')}"


def keep(file, mtime, doc):
    """Write doc's comments to file's own file in STORE, each {"name", "page",
    "type", "content", "author", "color", "rect" (as shown), "text" (a
    highlight's words)}, to put back (put_back) once the PDF is built again."""
    if not STORE:
        return
    old = {k["name"]: k for k in kept(file)}
    now = []
    for p in doc:
        for a in p.annots():
            if not is_comment(a):
                continue
            stroke = a.colors.get("stroke")
            k = dict(name=name(p, a), page=p.number, type=a.type[1], content=a.info.get("content", ""),
                     author=a.info.get("title", ""), color=stroke and "#%02x%02x%02x" % tuple(round(c * 255) for c in stroke),
                     rect=list(a.rect * p.rotation_matrix), text=highlighted(file, mtime, p, a)["text"])
            # a highlight put back as a note, its words not found: looked for again next time
            if not k["text"] and old.get(k["name"], {}).get("text"):
                k["text"] = old[k["name"]]["text"]
            now.append(k)
    if now != list(old.values()):
        os.makedirs(STORE, exist_ok=True)
        write(kept_at(file), json.dumps(dict(file=os.path.abspath(file), comments=now), indent=1).encode())


def squash(text):
    """Letters only, lower case: the same through spacing, line breaks,
    hyphens, ligatures and punctuation, and through numbers that change with
    a build (line numbers in the margin, citations)."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if c.isalpha()).lower()


def anchor(file, mtime, doc, k):
    """Where kept highlight k's words are now: (page, a select as render takes
    it), on the nearest page to where it was that has them, nearest its old
    place there; or None."""
    want = squash(k["text"])
    if not want:
        return None
    was = fitz.Point(k["rect"][:2])
    for n in sorted(range(max(0, k["page"] - DRIFT), min(len(doc), k["page"] + DRIFT + 1)),
                    key=lambda n: abs(n - k["page"])):
        t = page_text(file, mtime, doc[n])
        letters, owner = [], []
        for ch, o in zip(*t.flat()):
            for c in squash(ch):
                letters.append(c), owner.append(o)
        letters = "".join(letters)
        spans, i = [], letters.find(want)
        while i >= 0:
            spans.append((owner[i], owner[i + len(want) - 1]))
            i = letters.find(want, i + 1)
        if spans:
            a, b = min(spans, key=lambda s: t.chars[s[0]][0].tl.distance_to(was))
            mid = [dict(x=(r.x0 + r.x1) / 2, y=(r.y0 + r.y1) / 2) for r in (t.chars[a][0], t.chars[b][0])]
            return n, dict(a=mid[0], b=mid[1])
    return None


def put_back(file, mtime, doc):
    """Add back the comments kept for file (keep) that doc lacks, by authors
    with none in doc (not the build's own, made again): a highlight
    over its words again (anchor), as a note where it was if they are gone,
    and a note where it was. Saves file if any, then keeps its comments."""
    try:
        have = {name(p, a) for p in doc for a in p.annots() if is_comment(a)}
        # who wrote doc's own comments (a build's, as its notes): their kept
        # ones that doc lacks were made again, changed, or taken out, not lost
        authors = {a.info.get("title") for p in doc for a in p.annots() if is_comment(a)} - {"", None}
        adds = []
        for k in kept(file):
            if k["name"] in have or k.get("author") in authors or not len(doc):
                continue
            add = dict(do="add", name=k["name"], content=k["content"], author=k.get("author"), color=k.get("color"))
            found = anchor(file, mtime, doc, k)
            if found:
                add.update(page=found[0], select=found[1], x=0, y=0)
            else:
                add.update(page=min(k["page"], len(doc) - 1), x=k["rect"][0], y=k["rect"][1])
            adds.append(add)
        if adds:
            change(doc, adds)
            tidy(doc)
            save(file, doc)
            mtime = os.stat(file).st_mtime
            docs[file] = (mtime, fitz.open(file))
            checked[file] = mtime
            doc = docs[file][1]
        keep(file, mtime, doc)
    except Exception as e:
        docs[file] = (os.stat(file).st_mtime, fitz.open(file))  # not half of it in the next save
        print(f"comments not put back: {type(e).__name__}: {e}", file=sys.stderr, flush=True)


ops = dict(render=render, comments=comments, at=at, apply=apply, undo=undo, move=move, word_box=word_box,
           word_at=word_at)

def requests():
    """Each request as it comes; once none has for a moment (not to hold up
    the next while scrolling), a step of what is ahead."""
    got = b""
    while True:
        if b"\n" in got:
            line, got = got.split(b"\n", 1)
            yield json.loads(line)
        elif ahead and not select.select([0], [], [], IDLE)[0]:
            try:
                ahead.pop(0)()
            except Exception:
                del ahead[:]
        else:
            more = os.read(0, 1 << 16)
            if not more:
                return
            got += more


for r in requests():
    if r.get("op", "render") != "render":
        del ahead[:]  # an edit: what is ahead may be stale
    try:
        reply = ops[r.get("op", "render")](r)
    except Exception as e:
        reply = dict(error=f"{type(e).__name__}: {e}")
    reply["id"] = r.get("id")
    print(json.dumps(reply), flush=True)
