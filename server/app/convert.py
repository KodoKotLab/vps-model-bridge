"""Document decoder. Run in a short-lived interpreter, without gateway credentials."""
import base64
import io
import itertools
import json
import math
import posixpath
import re
import sys
import zipfile

from defusedxml import ElementTree

MAX_TEXT = 120_000
MAX_PAGES = 10
MAX_PICTURES = 12
MAX_MEDIA = 6_000_000
MAX_XML = 4_000_000
MAX_EXPANDED = 24_000_000
MAIN = {
    "docx": ("word/document.xml", "wordprocessingml.document"),
    "xlsx": ("xl/workbook.xml", "spreadsheetml.sheet"),
    "pptx": ("ppt/presentation.xml", "presentationml.presentation"),
}
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
MC_SUPPORTED = {
    "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingGroup",
    "http://schemas.microsoft.com/office/word/2010/wordprocessingCanvas",
    "http://schemas.openxmlformats.org/drawingml/2006/main",
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://schemas.openxmlformats.org/presentationml/2006/main",
    "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
}
TYPES = {
    ".png": "image/png", ".webp": "image/webp",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".jpe": "image/jpeg", ".jfif": "image/jpeg",
}


class Limit(Exception):
    pass


def require(condition):
    if not condition:
        raise ValueError


def bound(condition):
    if not condition:
        raise Limit


def text_file(raw):
    bound(len(raw) <= 4 * MAX_TEXT + 4)
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = raw.decode("utf-16")
    elif raw.startswith(b"\xef\xbb\xbf"):
        text = raw.decode("utf-8-sig")
    else:
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp1251")
    require(text.strip() and not re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]", text))
    return text


class Output:
    def __init__(self):
        self.chars = self.pages = self.pictures = self.media = 0

    def start(self):
        self.lines = []
        self.images = []

    def add(self, text, *, position=None):
        self.chars += len(text) + bool(self.lines)
        bound(self.chars <= MAX_TEXT)
        if position is None:
            self.lines.append(text)
        else:
            self.lines.insert(position, text)

    def image(self, label, mime, raw):
        self.pictures += 1
        self.media += len(raw)
        bound(self.pictures <= MAX_PICTURES and self.media <= MAX_MEDIA and len(raw) <= 5_000_000)
        self.add(f"[Image {len(self.images) + 1} in this file: {label}]")
        self.images.append({"type": "image", "source": {
            "type": "base64", "media_type": mime, "data": base64.b64encode(raw).decode("ascii")}})

    def finish(self):
        text = "\n".join(self.lines)
        require(text.strip())
        return [text, self.images]


def pdf(raw, out):
    import pypdfium2 as pdfium

    require(raw.startswith(b"%PDF-") and raw.rstrip().endswith(b"%%EOF"))
    with pdfium.PdfDocument(raw) as document:
        require(pdfium.raw.FPDF_GetSecurityHandlerRevision(document) == -1)
        if document.get_formtype() == pdfium.raw.FORMTYPE_ACRO_FORM:
            # Initialize before opening pages so PDFium draws stored widget appearances.
            document.init_forms()
        require(len(document))
        out.pages += len(document)
        bound(out.pages <= MAX_PAGES)
        for i in range(len(document)):
            page = document[i]
            try:
                w, h = page.get_size()
                require(all(math.isfinite(x) and x > 0 for x in (w, h)))
                bound(max(w, h) <= 100_000)
                # PDFium rounds dimensions up. Round the ratio down so a
                # floating-point product just over 1440 cannot add a pixel.
                scale = min(3, math.nextafter(1440 / max(w, h), 0.0))
                out.add(f"Page {i + 1}")
                layer = page.get_textpage()
                try:
                    bound(layer.count_chars() <= MAX_TEXT)
                    text = layer.get_text_bounded()
                    if text.strip():
                        out.add(text)
                finally:
                    layer.close()
                bitmap = page.render(scale=scale, draw_annots=True)
                try:
                    buf = io.BytesIO()
                    with bitmap.to_pil() as image:
                        image.convert("RGB").save(buf, "JPEG", quality=88)
                    out.image(f"Page {i + 1}", "image/jpeg", buf.getvalue())
                finally:
                    bitmap.close()
            finally:
                page.close()


def local(name):
    return name.rsplit("}", 1)[-1]


def elements(node, tag):
    return (el for el in node.iter() if local(el.tag) == tag)


def attribute(node, key):
    return next((v for k, v in node.attrib.items() if local(k) == key), None)


def xstring(value):
    """SpreadsheetML encodes special UTF-16 units, including literal underscores."""
    text = value
    if "_x" in value:
        # A single pass is important: _x005F_x1234_ represents the literal _x1234_.
        text = re.sub(r"_x([0-9A-Fa-f]{4})_", lambda m: chr(int(m[1], 16)), value)
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return text


def excel_field(value):
    """Keep sheet names and cell values on one line, including embedded TSV."""
    # Also quote a leading double quote to distinguish a literal JSON string
    # from our own encoding of a multiline value.
    if value.startswith('"') or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", value):
        quoted = json.dumps(value, ensure_ascii=False)
        return re.sub(r"[\x7f-\x9f\u2028\u2029]", lambda m: f"\\u{ord(m[0]):04x}", quoted)
    return value


def column_name(number):
    letters = ""
    while number:
        number, index = divmod(number - 1, 26)
        letters = chr(65 + index) + letters
    return letters


def worksheet_rows(data):
    # Both row/@r and c/@r are optional. A gap after a written coordinate
    # resumes at its successor, not at the ordinal of the next XML element.
    row_index = 0
    for row in elements(data, "row"):
        row_index = int(row.get("r", row_index + 1))
        require(1 <= row_index <= 1_048_576)
        column = 0
        cells = []
        for cell in row:
            if local(cell.tag) != "c":
                continue
            ref = cell.get("r")
            if ref is None:
                column += 1
            else:
                matched = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", ref.upper())
                require(matched is not None)
                if not cells and row.get("r") is None:
                    row_index = int(matched[2])
                require(int(matched[2]) == row_index <= 1_048_576)
                column = 0
                for letter in matched[1]:
                    column = 26 * column + ord(letter) - 64
            require(1 <= column <= 16_384)
            cells.append((cell, f"{column_name(column)}{row_index}"))
        yield cells


def rich(node):
    # Phonetic annotations (rPh) are not part of the value displayed in a cell.
    return "".join(xstring(el.text or "") for run in node if local(run.tag) in ("r", "t")
                   for el in elements(run, "t"))


class Office:
    def __init__(self, archive, out):
        self.archive = archive
        self.out = out
        self.seen = set()
        self.expanded = self.nodes = 0
        self.relations = {}
        entries = archive.infolist()
        bound(len(entries) <= 1500 and sum(f.file_size for f in entries) <= MAX_EXPANDED)
        self.names = {f.filename for f in entries}
        require(len(self.names) == len(entries))
        for f in entries:
            require(f.filename == f.orig_filename and not f.flag_bits & 1
                    and f.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    and not f.filename.startswith("/") and "\\" not in f.filename
                    and ".." not in f.filename.split("/") and not f.filename.lower().endswith("vbaproject.bin"))

    def read(self, name, maximum):
        size = self.archive.getinfo(name).file_size
        self.expanded += size
        bound(size <= maximum and self.expanded <= MAX_EXPANDED)
        with self.archive.open(name) as part:
            raw = part.read(maximum + 1)
        require(len(raw) == size)
        return raw

    def xml(self, name):
        # Equivalent drawings in mc:Choice and mc:Fallback may contain the same
        # text and pictures. Resolve prefixes in scope at each Choice, then
        # unwrap a single branch before any text, cell or image traversal.
        stream = io.BytesIO(self.read(name, MAX_XML))
        events = ("start-ns", "end-ns", "start", "end")
        tree = ElementTree.iterparse(stream, events=events, forbid_dtd=True)
        scopes, prefixes, supported, replacements = [], {}, set(), {}
        for event, node in tree:
            if event == "start-ns":
                prefix, uri = node
                scopes.append(prefix)
                prefixes.setdefault(prefix, []).append(uri)
            elif event == "end-ns":
                prefixes[scopes.pop()].pop()
            elif event == "start":
                self.nodes += 1
                bound(self.nodes <= 160_000)
                if node.tag == MC + "Choice":
                    required = node.get("Requires", "").split()
                    if required and all(prefixes.get(p) and prefixes[p][-1] in MC_SUPPORTED for p in required):
                        supported.add(node)
            else:
                if replacements and any(child in replacements for child in node):
                    node[:] = [item for child in node for item in replacements.pop(child, (child,))]
                if node.tag == MC + "AlternateContent":
                    branch = next((child for child in node if child in supported), node.find(MC + "Fallback"))
                    replacements[node] = branch if branch is not None else ()
        return tree.root

    def links(self, name):
        if name in self.relations:
            return self.relations[name]
        folder, file = posixpath.split(name)
        path = posixpath.join(folder, "_rels", file + ".rels")
        links = {}
        if path in self.names:
            for r in elements(self.xml(path), "Relationship"):
                key = r.attrib["Id"]
                require(key not in links)
                kind = r.attrib["Type"].rsplit("/", 1)[-1]
                if r.get("TargetMode") == "External":
                    # Preserve the ID, never the URL. A linked picture can be
                    # omitted without treating a missing relationship as valid.
                    links[key] = (None, "image" if kind == "image" else "external")
                    continue
                require(r.get("TargetMode", "Internal") == "Internal")
                target = r.attrib["Target"]
                require(not target.startswith("//") and ":" not in target and "\\" not in target)
                absolute = posixpath.normpath(posixpath.join(folder, target))
                require(absolute != ".." and not absolute.startswith("../"))
                links[key] = (absolute.lstrip("/"), kind)
        self.relations[name] = links
        return links

    def target(self, name, element, kind):
        target, actual = self.links(name)[attribute(element, "id")]
        require(kind == actual)
        return target

    def media(self, name, root):
        for node in root.iter():
            if local(node.tag) not in ("blip", "imagedata"):
                continue
            key = attribute(node, "embed") or attribute(node, "id") or attribute(node, "link")
            if key is None:
                continue
            path, kind = self.links(name)[key]
            require(kind == "image")
            if path is None:
                self.out.add("[External picture omitted]")
                continue
            if path in self.seen:
                continue
            self.seen.add(path)
            ext = posixpath.splitext(path)[1].lower()
            # OOXML may use a part-specific MIME override or a default per
            # extension. All selected payloads must still pass image decoding.
            mime = self.overrides.get("/" + path, self.defaults.get(ext))
            if mime not in TYPES.values():
                mime = TYPES.get(ext)
            if mime:
                self.out.image("Embedded picture", mime, self.read(path, 5_000_000))
            else:
                self.out.add("[Unsupported embedded picture omitted]")

    def paragraphs(self, name, node):
        # Runs, paragraphs and cells in XML order, including nested tables.
        def visit(el, depth, cells=None, boxes=None):
            bound(depth < 96)
            tag = local(el.tag)
            # Word and PowerPoint also use tab elements in paragraph properties.
            # Formatting properties contain no displayed paragraph text.
            if tag in ("pPr", "rPr", "tabs", "tabLst"):
                return
            if tag == "t":
                yield el.text or ""
            elif tag in ("tab", "ptab", "br", "cr"):
                yield "\t" if tag in ("tab", "ptab") else "\n"
            elif tag == "noBreakHyphen":
                yield "\u2011"
            elif tag == "softHyphen":
                yield "\u00ad"
            # Controls such as w:sdt can wrap individual cells. Share the
            # counter through wrappers, but not across rows or nested tables.
            if tag == "tr" or cells is None:
                cells = itertools.count()
            # A floating text box is anchored between runs, not part of
            # their text. Finish the host paragraph before reading its boxes.
            if tag == "p":
                boxes = []
            for child in el:
                child_tag = local(child.tag)
                if child_tag in ("txbxContent", "txBody") and boxes is not None:
                    boxes.append((child, depth + 1))
                elif child_tag == "tc":
                    if next(cells):
                        yield "\t"
                    cell = "".join(visit(child, depth + 1))
                    yield cell.removesuffix("\n")
                else:
                    yield from visit(child, depth + 1, cells, boxes)
            if tag in ("p", "tr"):
                yield "\n"
            if tag == "p":
                for box, level in boxes:
                    yield from visit(box, level)
        text = "".join(visit(node, 0)).strip("\n")
        if text.strip():
            self.out.add(text)
        self.media(name, node)

    def docx(self, name, root):
        require(local(root.tag) == "document")
        self.paragraphs(name, root)
        for kind in ("header", "footer"):
            for ref in elements(root, kind + "Reference"):
                path = self.target(name, ref, kind)
                if path not in self.seen:
                    self.seen.add(path)
                    self.out.add(kind.title())
                    self.paragraphs(path, self.xml(path))

    def pptx(self, name, root):
        require(local(root.tag) == "presentation")
        # Section and custom-show extensions can repeat slide IDs without
        # relationships. Only the main list defines the order in the file.
        slide_list, = [e for e in root if local(e.tag) == "sldIdLst"]
        slides = (e for e in slide_list if local(e.tag) == "sldId")
        for i, slide in enumerate(slides, 1):
            # p:sldId carries both numeric id and namespaced r:id.
            key, = [v for k, v in slide.attrib.items() if k.endswith("}id")]
            path, kind = self.links(name)[key]
            require(kind == "slide")
            data = self.xml(path)
            require(local(data.tag) == "sld")
            hidden = data.get("show", "1").strip().lower() in ("0", "false", "off")
            self.out.add(f"Slide {i}" + (" (hidden)" if hidden else ""))
            self.paragraphs(path, data)
            for notes, kind in self.links(path).values():
                if kind == "notesSlide":
                    root_notes = self.xml(notes)
                    # Printed notes pages include boilerplate outside the speaker's notes.
                    for shape in elements(root_notes, "sp"):
                        if any(ph.get("type") in ("sldNum", "dt", "ftr", "hdr", "sldImg")
                               for ph in elements(shape, "ph")):
                            shape.clear()
                    start = len(self.out.lines)
                    self.paragraphs(notes, root_notes)
                    if len(self.out.lines) > start:
                        self.out.add("Notes", position=start)

    def xlsx(self, name, root):
        require(local(root.tag) == "workbook")
        strings = []
        for path, kind in self.links(name).values():
            if kind == "sharedStrings":
                strings = [rich(item) for item in elements(self.xml(path), "si")]
        sheets, = [e for e in root if local(e.tag) == "sheets"]
        for sheet in sheets:
            if local(sheet.tag) != "sheet":
                continue
            path, kind = self.links(name)[attribute(sheet, "id")]
            label = excel_field(xstring(sheet.attrib["name"]))
            self.out.add("Sheet " + label + " (" + sheet.get("state", "visible") + ")")
            if kind == "chartsheet":
                self.out.add("[Chart sheet omitted]")
                continue
            require(kind == "worksheet")
            data = self.xml(path)
            require(local(data.tag) == "worksheet")
            for row in worksheet_rows(data):
                for cell, address in row:
                    fields = {local(el.tag): el for el in cell}
                    value = fields["v"].text or "" if "v" in fields else ""
                    kind = cell.get("t")
                    if kind == "s" and value:
                        require(value.isdecimal())
                        value = strings[int(value)]
                    elif kind == "inlineStr":
                        # Writers can omit the entire is element for a blank cell.
                        value = rich(fields["is"]) if "is" in fields else ""
                    elif kind == "str":
                        value = xstring(value)
                    elif kind == "b" and value in ("0", "1"):
                        value = "TRUE" if value == "1" else "FALSE"
                    if "f" in fields:
                        formula = fields["f"]
                        expr = formula.text or f"[{formula.get('t', 'formula')} {formula.get('si', '')}]"
                        value = "=" + expr + (" [cached " + value + "]" if value else "")
                    if value:
                        self.out.add(address + "\t" + excel_field(value))
            for drawing in elements(data, "drawing"):
                part = self.target(path, drawing, "drawing")
                self.media(part, self.xml(part))

    def convert(self, ext):
        main, kind = MAIN[ext]
        types = self.xml("[Content_Types].xml")
        self.overrides, self.defaults = {}, {}
        for item in types:
            if local(item.tag) == "Override":
                key, table = item.attrib["PartName"], self.overrides
            elif local(item.tag) == "Default":
                key, table = "." + item.attrib["Extension"].lower(), self.defaults
            else:
                continue
            require(key not in table)
            table[key] = item.attrib["ContentType"].strip().lower()
        require(self.overrides["/" + main] == "application/vnd.openxmlformats-officedocument." + kind + ".main+xml")
        getattr(self, ext)(main, self.xml(main))


def convert(items):
    result = []
    out = Output()
    for ext, raw in items:
        out.start()
        if ext == "pdf":
            pdf(raw, out)
        elif ext in MAIN:
            bound(raw.count(b"PK\x01\x02") <= 1500)
            require(raw.startswith(b"PK\x03\x04"))
            with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                Office(archive, out).convert(ext)
        else:
            out.add(text_file(raw))
        result.append(out.finish())
    return result


if __name__ == "__main__":
    try:
        if sys.platform == "linux":
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
            resource.setrlimit(resource.RLIMIT_AS, (192 << 20, 192 << 20))
        parts = json.load(sys.stdin.buffer)
        converted = convert((ext, base64.b64decode(value, validate=True)) for ext, value in parts)
        sys.stdout.buffer.write(json.dumps(converted, ensure_ascii=False).encode("utf-8"))
    except (Limit, MemoryError):
        sys.exit(3)
    except Exception:
        sys.exit(2)
