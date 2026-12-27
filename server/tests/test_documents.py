"""Synthetic files only. Exercise the same worker as the local preparer."""
import base64
import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from PIL import Image
import pytest

from app import documents
from app.convert import MAIN
from test_images import gateway, CHAT, RESPONSES, picture, parts


def package(ext, main, extra=None, mime=None, content_types=""):
    path, kind = MAIN[ext]
    mime = mime or documents.OFFICE + kind + ".main+xml"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", f'<Types>{content_types}<Override PartName="/{path}" ContentType="{mime}"/></Types>')
        z.writestr(path, main)
        for name, value in (extra or {}).items():
            z.writestr(name, value)
    return buf.getvalue()


def scan(pages=1):
    out = io.BytesIO()
    with Image.new("RGB", (25, 16), "red") as im:
        im.save(out, "PDF", save_all=True, append_images=[im] * (pages - 1))
    return out.getvalue()


def office():
    doc = package("docx", '<document><p><t>Hello</t><t>!</t></p><tbl><tc><p><t>Кот</t></p></tc></tbl>'
                  '<blip embed="pic"/><blip link="remote"/></document>', {
                      "word/_rels/document.xml.rels": '<Relationships>'
                      '<Relationship Id="pic" Target="media/a.png" Type="image"/>'
                      '<Relationship Id="remote" TargetMode="External" Target="file:///absent" Type="image"/>'
                      '</Relationships>',
                      "word/media/a.png": base64.b64decode(picture().split(",")[1])})
    sheet = package("xlsx", '<workbook><sheets><sheet name="Money" id="1"/>'
        '<sheet name="Chart" id="3"/></sheets></workbook>', {
        "xl/_rels/workbook.xml.rels": '<Relationships>'
        '<Relationship Id="1" Target="/xl/worksheets/a.xml" Type="worksheet"/>'
        '<Relationship Id="2" Target="sharedStrings.xml" Type="sharedStrings"/>'
        '<Relationship Id="3" Target="chartsheets/one.xml" Type="chartsheet"/></Relationships>',
        "xl/chartsheets/one.xml": "<chartsheet/>",
        "xl/sharedStrings.xml": "<sst><si><t>T</t><r><t>otal</t></r></si></sst>",
        "xl/worksheets/a.xml": '<worksheet><row><c r="A1" t="inlineStr"/><c r="D1" t="s"><v>0</v></c>'
        '<c r="B1"><f>SUM(B2:B3)</f><v>42</v></c><c r="C1" t="inlineStr"><is><t>USD</t></is></c>'
        '</row></worksheet>'})
    slides = package("pptx", '<presentation xmlns:r="links"><sldIdLst><sldId id="3" r:id="b"/>'
                     '<sldId id="2" r:id="a"/></sldIdLst>'
                     '<extLst><section><sldIdLst><sldId id="3"/></sldIdLst></section></extLst></presentation>', {
                         "ppt/_rels/presentation.xml.rels": '<Relationships>'
                         '<Relationship Id="a" Type="slide" Target="slides/1.xml"/>'
                         '<Relationship Id="b" Type="slide" Target="slides/2.xml"/></Relationships>',
                         "ppt/slides/1.xml": "<sld><p><t>Last</t></p></sld>",
                         "ppt/slides/2.xml": "<sld><p><t>First</t></p></sld>",
                         "ppt/slides/_rels/2.xml.rels": '<Relationships><Relationship Id="c" Type="notesSlide"'
                         ' Target="../notes/1.xml"/></Relationships>',
                         "ppt/notes/1.xml": "<notes><p><t>Remember</t></p></notes>"})
    return {"pdf": scan(), "docx": doc, "xlsx": sheet, "pptx": slides, "txt": "Пример".encode("cp1251")}


def file(path, ext, raw, uri=True):
    data = base64.b64encode(raw).decode()
    if uri:
        data = "data:" + documents.MIME[ext] + ";base64," + data
    value = {"filename": "report." + ext, "file_data": data}
    if path == RESPONSES:
        return {"type": "input_file", **value}
    return {"type": "file", "file": value}


def request(path, content, role="user", stream=False):
    key = "input" if path == RESPONSES else "messages"
    return {"model": "sonnet", "stream": stream, key: [{"role": role, "content": content}]}


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_mixed_files(gateway, path, stream):
    client, sent = gateway
    content = [file(path, ext, raw) for ext, raw in office().items()]
    content.insert(2, parts(path, picture("WEBP")))
    content.append({"type": "input_text" if path == RESPONSES else "text", "text": "End"})
    reply = client.post(path, json=request(path, content, stream=stream))
    assert reply.status_code == 200 and "ok" in reply.text
    blocks, = sent
    assert [b["source"]["media_type"] for b in blocks[1:]] == ["image/jpeg", "image/png", "image/webp"]
    prompt = blocks[0]["text"]
    assert "sha256" not in prompt and "file_data" not in prompt and "base64" not in prompt
    p, a, d, b, c, x, s, t, end = json.loads(prompt)["content"]
    assert "Page 1" in p["text"] and "Hello!\nКот" in d["text"]
    assert [r["index"] for r in (a, b, c)] == [1, 2, 3]
    assert all(v in x["text"] for v in ("Money", "D1\tTotal", "B1\t=SUM(B2:B3) [cached 42]", "C1\tUSD"))
    assert "Chart sheet omitted" in x["text"]
    assert s["text"] == "Slide 1\nFirst\nNotes\nRemember\nSlide 2\nLast"
    assert t["text"] == "Пример" and end["text"] == "End"


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
def test_file_tool_round_trip(gateway, path):
    api, sent = gateway
    content = [file(path, "txt", b"alpha", False)]
    data = request(path, content)
    tool = {"name": "see"}
    data["tools"] = [{"type": "function", **(tool if path == RESPONSES else {"function": tool})}]
    reply = api.post(path, json=data).json()
    output = [file(path, "txt", b"bravo")]
    if path == RESPONSES:
        call, = reply["output"]
        data["input"] += [call, {"type": "function_call_output", "call_id": call["call_id"], "output": output}]
    else:
        msg = reply["choices"][0]["message"]
        data["messages"] += [msg, {"role": "tool", "tool_call_id": msg["tool_calls"][0]["id"], "content": output}]
    answer = api.post(path, json=data | {"stream": True})
    assert answer.status_code == 200 and "ok" in answer.text
    assert "bravo" in sent[-1] and "alpha" in sent[-1]
    if path == RESPONSES:
        data["input"] += [{"role": "assistant", "content": "ok"}, {"role": "user", "content": "next"}]
        assert api.post(path, json=data).status_code == 200
        # The text is identical after decoding, but file bytes have changed.
        output[0] = file(path, "txt", b"\xef\xbb\xbfbravo")
        assert api.post(path, json=data).status_code == 400
        output[0] = file(path, "txt", b"bravo")
        content[0] = file(path, "txt", b"\xef\xbb\xbfalpha")
        assert api.post(path, json=data).status_code == 400
        assert len(sent) == 3


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
def test_invalid(gateway, path):
    api, sent = gateway
    for extra in ({"file_url": "file:///private"}, {"file_id": "private"}, {"filename": "../private.txt"},
                  {"filename": "private.doc"}, {"filename": "private.pdf"}, {"file_data": "AA==="},
                  {"file_data": "https://example.invalid/private"}, {"file_data": "AB=="}):
        part = file(path, "txt", b"private")
        part.get("file", part).update(extra)
        reply = api.post(path, json=request(path, [part]))
        assert reply.status_code == 400 and "private" not in reply.text
    for role in ("system", "assistant", "developer"):
        assert api.post(path, json=request(path, [file(path, "txt", b"abc")], role)).status_code == 400
    assert not sent


def test_reject_before_cli(gateway):
    api, sent = gateway
    for ext, raw in [
        ("pdf", b"private"), ("txt", b"private\x00"), ("docx", b"PK\x03\x04private"),
        ("docx", package("docx", "<!DOCTYPE a><document><t>private</t></document>")),
        ("docx", package("docx", "<document><t>private</t></document>", {"../private": "x"})),
        ("docx", package("docx", "<document><t>private</t></document>", mime="macroEnabled")),
        ("docx", package("docx", "<document/>", {"word/vbaProject.bin": "private"})),
        ("pptx", office()["xlsx"]),
    ]:
        reply = api.post(CHAT, json=request(CHAT, [file(CHAT, ext, raw)], stream=True))
        assert reply.status_code == 400 and "private" not in reply.text, ext
    assert not sent


def test_limits(gateway, monkeypatch):
    api, sent = gateway
    for ext, raw, count in (("txt", b"a", 9), ("txt", b"x" * 60_001, 2), ("pdf", scan(6), 2),
                            ("docx", package("docx", "x" * 4_000_001), 1)):
        reply = api.post(CHAT, json=request(CHAT, [file(CHAT, ext, raw)] * count))
        assert reply.status_code == 413 and "file_too_large" in reply.text
    monkeypatch.setattr(documents, "MAX_SIZE", 4)
    for count in (1, 2):
        data = request(CHAT, [file(CHAT, "txt", b"12345" if count == 1 else b"123")] * count)
        assert api.post(CHAT, json=data).status_code == 413
    assert not sent


def test_encoding_and_worker(gateway, monkeypatch):
    client, sent = gateway
    original = subprocess.run

    def checked(*args, **kwargs):
        assert "CCI_API_KEY" not in kwargs["env"] and kwargs["timeout"] <= 12
        return original(*args, **kwargs)

    monkeypatch.setenv("CCI_API_KEY", "private")
    monkeypatch.setattr(subprocess, "run", checked)
    values = ["Привет", "日本語", "hello"]
    content = [file(CHAT, "txt", v.encode(c)) for v, c in zip(values, ("utf-16", "utf-8-sig", "utf-8"))]
    assert client.post(CHAT, json=request(CHAT, content)).status_code == 200
    assert all(v in sent[-1] for v in values)


def test_local(tmp_path):
    files = []
    for ext, raw in office().items():
        path = tmp_path / ("Отчёт." + ext)
        path.write_bytes(raw)
        files.append(path)
    script = Path(__file__).resolve().parents[1] / "prepare_documents.py"
    args = [sys.executable, "-I", "-B", "-X", "utf8", script, "--output", tmp_path, *files]
    for _ in range(2):
        done = subprocess.run(args, capture_output=True, check=True, timeout=30)
        dest = Path(done.stdout.decode().strip())
        assert dest.parent == tmp_path
        assert sorted(f.name for f in dest.iterdir()) == ["documents.txt", "image-01.jpg", "image-02.png"]
        assert "Пример" in (dest / "documents.txt").read_text(encoding="utf-8")
    assert len(list(tmp_path.glob("documents-*"))) == 2


def pdf_bytes(objects):
    buf = io.BytesIO()
    buf.write(b"%PDF-1.4\n")
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(buf.tell())
        buf.write(b"%d 0 obj\n%s\nendobj\n" % (index, obj))
    xref = buf.tell()
    count = len(objects) + 1
    buf.write(b"xref\n0 %d\n0000000000 65535 f \n" % count)
    for offset in offsets:
        buf.write(b"%010d 00000 n \n" % offset)
    buf.write(b"trailer << /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (count, xref))
    return buf.getvalue()


def text_pdf(size=b"220 70"):
    content = b"BT /F1 14 Tf 10 30 Td (Document number 123) Tj ET"
    return pdf_bytes([
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 " + size + b"] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ])


def test_pdf_filled_form():
    # The only ink on this page is the saved appearance of the text field.
    appearance = b"BT /F1 16 Tf 4 8 Td (Total 104.23) Tj ET"
    raw = pdf_bytes([
        b"<< /Type /Catalog /Pages 2 0 R /AcroForm << /Fields [5 0 R] >> >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 220 70] /Annots [5 0 R] /Resources << >> >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Type /Annot /Subtype /Widget /F 4 /FT /Tx /Rect [10 10 210 40] /T (Total) "
        b"/V (Total 104.23) /P 3 0 R /AP << /N 6 0 R >> >>",
        b"<< /Type /XObject /Subtype /Form /BBox [0 0 200 30] /Resources << /Font << /F1 4 0 R >> >> "
        b"/Length %d >>\nstream\n%s\nendstream" % (len(appearance), appearance),
    ])
    part = documents.file_part({"filename": "form.pdf", "file_data": base64.b64encode(raw).decode()})
    (_, image), = documents.expand([part])
    with Image.open(io.BytesIO(base64.b64decode(image["source"]["data"]))) as page:
        assert page.convert("L").getextrema()[0] < 64


def test_office_alternative_content():
    doc = package("docx", '''
        <document xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"
                  xmlns:shape="http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
                  xmlns:other="urn:unsupported">
          <mc:AlternateContent>
            <mc:Choice Requires="shape other"><p><t>Wrong</t></p></mc:Choice>
            <mc:Choice Requires="shape">
              <p><t>Позиция 1 — 1200 руб.</t></p><blip embed="photo"/>
              <mc:AlternateContent>
                <mc:Choice xmlns:shape="urn:unsupported" Requires="shape"><t>Wrong</t></mc:Choice>
                <mc:Fallback><p><t>Резерв</t></p></mc:Fallback>
              </mc:AlternateContent>
            </mc:Choice>
            <mc:Choice Requires="shape"><t>Wrong</t></mc:Choice>
            <mc:Fallback><p><t>Позиция 1 — 1200 руб.</t></p><imagedata id="unused"/></mc:Fallback>
          </mc:AlternateContent>
          <mc:AlternateContent>
            <mc:Choice Requires="shape"><p><t>Конец</t></p></mc:Choice>
            <mc:Fallback><p><t>Wrong</t></p></mc:Fallback>
          </mc:AlternateContent>
        </document>''', {
        "word/_rels/document.xml.rels": '<Relationships>'
        '<Relationship Id="photo" Target="media/a.png" Type="image"/></Relationships>',
        "word/media/a.png": base64.b64decode(picture().split(",")[1])})
    part = documents.file_part({"filename": "shape.docx", "file_data": base64.b64encode(doc).decode()})
    (text, image), = documents.expand([part])
    assert text["text"].startswith("Позиция 1 — 1200 руб.\nРезерв\nКонец")
    assert text["text"].count("1200") == 1 and "Wrong" not in text["text"]
    assert image["source"]["media_type"] == "image/png"


@pytest.mark.parametrize("body,expected", [
    ('<sp><ph type="body"/><p/></sp>', "Slide 1\nТовар"),
    ('<sp><ph type="body"/><p><t>Согласовать 1200</t></p></sp><sp><p><t>Заказ 1</t></p></sp>',
     "Slide 1\nТовар\nNotes\nСогласовать 1200\nЗаказ 1"),
])
def test_notes_ignore_placeholders(body, expected):
    placeholders = "".join(
        f'<sp><nvSpPr><nvPr><ph type="{kind}"/></nvPr></nvSpPr><p><fld><t>1</t></fld></p></sp>'
        for kind in ("sldNum", "dt", "ftr", "hdr", "sldImg"))
    slides = package("pptx", '<presentation xmlns:r="links"><sldIdLst><sldId id="3" r:id="main"/>'
                     '</sldIdLst></presentation>', {
        "ppt/_rels/presentation.xml.rels": '<Relationships>'
        '<Relationship Id="main" Target="slides/1.xml" Type="slide"/></Relationships>',
        "ppt/slides/1.xml": "<sld><p><t>Товар</t></p></sld>",
        "ppt/slides/_rels/1.xml.rels": '<Relationships><Relationship Id="notes" Type="notesSlide"'
        ' Target="../notes/1.xml"/></Relationships>',
        "ppt/notes/1.xml": f'<notes>{body}{placeholders}</notes>'})
    part = documents.file_part({"filename": "slides.pptx", "file_data": base64.b64encode(slides).decode()})
    (text,), = documents.expand([part])
    assert text["text"] == expected


def test_word_text_boxes_stay_separate():
    doc = package("docx", '''
        <document><p><r><t>Сумма 12</t></r>
          <r><drawing><anchor><txbx><txbxContent>
            <p><r><t>34</t></r></p>
          </txbxContent></txbx></anchor></drawing></r>
          <r><t> руб.</t></r>
          <r><pict><textbox><txbxContent>
            <p><r><t>Заказ</t></r></p><p><r><t>56</t></r></p>
          </txbxContent></textbox></pict></r>
        </p><p><r><t>Конец</t></r></p></document>''')
    part = documents.file_part({"filename": "box.docx", "file_data": base64.b64encode(doc).decode()})
    (text,), = documents.expand([part])
    assert text["text"] == "Сумма 12 руб.\n34\nЗаказ\n56\nКонец"


def test_word_wrapped_table_cells():
    def cell(text):
        return f"<tc><p><t>{text}</t></p></tc>"

    def wrap(value):
        return "<sdt><sdtContent>" + value + "</sdtContent></sdt>"

    nested = "<tc><tbl><tr>" + wrap(cell("X")) + cell("Y") + "</tr></tbl></tc>"
    table = ("<document><tbl><tr>" + cell("Количество") + wrap(cell("Цена")) + "</tr><tr>"
             + wrap(cell("2")) + wrap(cell("500")) + "</tr><tr>"
             + wrap(nested) + cell("Z") + "</tr></tbl></document>")
    doc = package("docx", table)
    part = documents.file_part({"filename": "table.docx", "file_data": base64.b64encode(doc).decode()})
    (text,), = documents.expand([part])
    assert text["text"] == "Количество\tЦена\n2\t500\nX\tY\tZ"


def test_pdf_layer(gateway):
    api, sent = gateway
    part = file(RESPONSES, "pdf", text_pdf())
    del part["filename"]
    reply = api.post(RESPONSES, json=request(RESPONSES, [part]))
    assert reply.status_code == 200
    text, image = sent[0]
    assert "Document number 123" in text["text"] and "document.pdf" in text["text"]
    assert image["source"]["media_type"] == "image/jpeg"


def test_implicit_excel_addresses():
    sheet = package("xlsx", '<workbook><sheets><sheet name="Test" id="1"/></sheets></workbook>', {
        "xl/_rels/workbook.xml.rels": '<Relationships>'
        '<Relationship Id="1" Target="sheet.xml" Type="worksheet"/></Relationships>',
        "xl/sheet.xml": '<worksheet><sheetData>'
        '<row r="2"><c r="B2"><v>11</v></c><c><v>22</v></c></row>'
        '<row><c><v>33</v></c></row>'
        '<row r="6"><c r="Z6"/><c><v>44</v></c><c/><c><v>55</v></c></row>'
        '<row><c r="C9"><v>66</v></c><c><v>77</v></c></row>'
        '<row/><row><c><v>88</v></c></row></sheetData></worksheet>'})
    part = documents.file_part({"filename": "test.xlsx", "file_data": base64.b64encode(sheet).decode()})
    (text,), = documents.expand([part])
    assert text["text"].splitlines()[1:] == [
        "B2\t11", "C2\t22", "A3\t33", "AA6\t44", "AC6\t55", "C9\t66", "D9\t77", "A11\t88"]


@pytest.mark.parametrize("drawing", ['<imagedata id="linked"/>', '<blip link="linked"/>'])
def test_external_picture_omitted(gateway, drawing):
    client, sent = gateway
    content = f"<document><p><t>Итого 25</t></p>{drawing}</document>"
    linked = package("docx", content, {
        "word/_rels/document.xml.rels": '<Relationships><Relationship Id="linked" Type="image" '
        'TargetMode="External" Target="https://example.invalid/linked.png"/></Relationships>'})
    body = request(CHAT, [file(CHAT, "docx", linked), file(CHAT, "txt", b"second")])
    assert client.post(CHAT, json=body).status_code == 200
    word, note = json.loads(sent[0])["content"]
    assert word["text"] == "Итого 25\n[External picture omitted]"
    assert note["text"] == "second"
    missing = package("docx", content)
    assert client.post(CHAT, json=request(CHAT, [file(CHAT, "docx", missing)])).status_code == 400


def test_spreadsheet_strings(gateway):
    api, sent = gateway
    book = package("xlsx", '<workbook><sheets><sheet name="Values" id="1"/></sheets></workbook>', {
        "xl/_rels/workbook.xml.rels": '<Relationships>'
        '<Relationship Id="1" Target="sheet.xml" Type="worksheet"/>'
        '<Relationship Id="2" Target="strings.xml" Type="sharedStrings"/></Relationships>',
        "xl/strings.xml": '<sst><si><t>Имя_x000D_\nФамилия</t></si>'
        '<si><r><t>ABC</t></r><r><t>_x005F_x1234_</t></r><rPh><t>reading</t></rPh></si></sst>',
        "xl/sheet.xml": '<worksheet><row><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c>'
        '<c r="C1" t="inlineStr"><is><t>_x005F_x000A_</t></is></c>'
        '<c r="D1" t="str"><v>_xD83D__xDC31_</v></c>'
        '<c r="E1" t="inlineStr"><is><t>_x0000_</t></is></c>'
        '<c r="F1" t="inlineStr"><is><t>A&#127;B&#133;C&#159;D</t></is></c></row></worksheet>'})
    assert api.post(CHAT, json=request(CHAT, [file(CHAT, "xlsx", book)])).status_code == 200
    assert json.loads(sent[0])["content"][0]["text"].split("\n", 1)[1] == (
        'A1\t"Имя\\r\\nФамилия"\nB1\tABC_x1234_\nC1\t_x000A_\nD1\t🐱\nE1\t"\\u0000"'
        '\nF1\t"A\\u007fB\\u0085C\\u009fD"')

def test_excel_literal_rows_are_not_coordinates():
    def extract(rows):
        raw = package("xlsx", '<workbook><sheets><sheet name="Test" id="1"/></sheets></workbook>', {
            "xl/_rels/workbook.xml.rels": '<Relationships>'
            '<Relationship Id="1" Target="sheet.xml" Type="worksheet"/></Relationships>',
            "xl/sheet.xml": f"<worksheet><sheetData>{rows}</sheetData></worksheet>"})
        part = documents.file_part({"filename": "test.xlsx", "file_data": base64.b64encode(raw).decode()})
        (text,), = documents.expand([part])
        return text["text"].splitlines()[1:]

    first = '<row><c r="A1" t="inlineStr"><is><t>{}</t></is></c></row>'
    value = "Архив\nB2\t4000"
    embedded = extract(first.format(value))
    real = extract(first.format("Архив") + '<row><c r="B2"><v>4000</v></c></row>')
    assert real == ["A1\tАрхив", "B2\t4000"]
    assert embedded == ["A1\t" + json.dumps(value, ensure_ascii=False)]
    assert embedded != extract(first.format(json.dumps(value, ensure_ascii=False)))
    assert embedded != extract(first.format(r"Архив\nB2\t4000"))


def test_pdf_rounding(gateway):
    api, sent = gateway
    raw = text_pdf(b"400 591")
    assert api.post(CHAT, json=request(CHAT, [file(CHAT, "pdf", raw)])).status_code == 200
    with Image.open(io.BytesIO(base64.b64decode(sent[0][1]["source"]["data"]))) as image:
        assert image.size == (975, 1440)


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_sql_data_url(gateway, path, stream):
    api, sent = gateway
    part = file(path, "sql", b"SELECT 1")
    assert part.get("file", part)["file_data"] == "data:application/sql;base64,U0VMRUNUIDE="
    reply = api.post(path, json=request(path, [part], stream=stream))
    assert reply.status_code == 200 and "SELECT 1" in sent[0]


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
@pytest.mark.parametrize("stream", [False, True])
def test_pdf_page_limit(gateway, path, stream):
    api, sent = gateway
    ok = file(path, "pdf", text_pdf(b"100000 12000"))
    assert api.post(path, json=request(path, [ok], stream=stream)).status_code == 200
    for size in (b"100001 12000", b"12000 100001"):
        large = file(path, "pdf", text_pdf(size))
        reply = api.post(path, json=request(path, [large], stream=stream))
        assert reply.status_code == 413 and reply.json()["error"]["code"] == "file_too_large"
    assert len(sent) == 1


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
def test_document_name_length(gateway, path):
    api, sent = gateway
    part = file(path, "txt", b"sample")
    value = part.get("file", part)
    value["filename"] = "а" * 196 + ".txt"
    assert api.post(path, json=request(path, [part])).status_code == 200
    value["filename"] = "а" + value["filename"]
    reply = api.post(path, json=request(path, [part]))
    assert reply.status_code == 400 and reply.json()["error"]["code"] == "invalid_file"
    assert len(sent) == 1


@pytest.mark.parametrize("show", ["0", "false"])
def test_hyphens_rows_and_hidden_slides(gateway, show):
    api, sent = gateway
    doc = package("docx", "<document><p><t>КТ</t><noBreakHyphen/><t>2026</t></p>"
                  "<p><t>по</t><softHyphen/><t>ле</t></p><tbl>"
                  "<tr><tc><p><t>ID</t></p></tc><tc><p><t>Count</t></p></tc></tr>"
                  "<tr><tc><p><t>A</t></p></tc><tc><p><t>12</t></p></tc></tr></tbl></document>")
    slides = package("pptx", '<presentation xmlns:r="links"><sldIdLst><sldId id="1" r:id="a"/>'
                     '<sldId id="2" r:id="b"/><sldId id="3" r:id="c"/></sldIdLst></presentation>', {
                         "ppt/_rels/presentation.xml.rels": '<Relationships>'
                         '<Relationship Id="a" Type="slide" Target="a.xml"/>'
                         '<Relationship Id="b" Type="slide" Target="b.xml"/>'
                         '<Relationship Id="c" Type="slide" Target="c.xml"/></Relationships>',
                         "ppt/a.xml": "<sld><p><t>First</t></p></sld>",
                         "ppt/b.xml": f'<sld show="{show}"><p><t>Second</t></p></sld>',
                         "ppt/c.xml": '<sld show="true"><p><t>Last</t></p></sld>'})
    content = [file(CHAT, "docx", doc), file(CHAT, "pptx", slides)]
    assert api.post(CHAT, json=request(CHAT, content)).status_code == 200
    word, presentation = json.loads(sent[0])["content"]
    assert word["text"] == "КТ\u20112026\nпо\u00adле\nID\tCount\nA\t12"
    assert presentation["text"] == "Slide 1\nFirst\nSlide 2 (hidden)\nSecond\nSlide 3\nLast"


@pytest.mark.parametrize("path", [CHAT, RESPONSES])
def test_office_tab_stops_do_not_insert_text(gateway, path):
    api, sent = gateway
    doc = package("docx", '<w:document xmlns:w="urn:word"><w:body>'
                  '<w:p><w:pPr><w:tabs><w:tab w:val="right" w:pos="2880"/>'
                  '<w:tab w:val="left" w:pos="5760"/></w:tabs></w:pPr>'
                  '<w:r><w:t>Цена</w:t><w:tab/><w:t>100</w:t></w:r></w:p>'
                  '<w:p><w:r><w:tab/><w:t>Итого</w:t><w:ptab/><w:t>100</w:t></w:r></w:p>'
                  '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>АБ-8</w:t></w:r></w:p></w:tc>'
                  '<w:tc><w:p><w:pPr><w:tabs><w:tab w:val="right" w:pos="1440"/></w:tabs></w:pPr>'
                  '<w:r><w:t>250</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
    slides = package("pptx", '<presentation xmlns:r="links"><sldIdLst><sldId id="1" r:id="a"/>'
                     '</sldIdLst></presentation>', {
                         "ppt/_rels/presentation.xml.rels": '<Relationships>'
                         '<Relationship Id="a" Type="slide" Target="a.xml"/></Relationships>',
                         "ppt/a.xml": '<sld xmlns:a="urn:drawing"><a:tbl><a:tr>'
                         '<a:tc><a:p><a:r><a:t>АБ-8</a:t></a:r></a:p></a:tc>'
                         '<a:tc><a:p><a:pPr><a:tabLst><a:tab pos="457200" algn="r"/></a:tabLst>'
                         '</a:pPr><a:r><a:t>250</a:t></a:r></a:p></a:tc></a:tr></a:tbl></sld>'})
    content = [file(path, "docx", doc), file(path, "pptx", slides)]
    assert api.post(path, json=request(path, content)).status_code == 200
    word, presentation = json.loads(sent[0])["content"]
    assert word["text"] == "Цена\t100\n\tИтого\t100\nАБ-8\t250"
    assert presentation["text"] == "Slide 1\nАБ-8\t250"


@pytest.mark.parametrize("ext,override", [("jfif", True), ("jpe", False), ("bin", True), ("jpegdata", False)])
def test_office_embedded_mime(gateway, ext, override):
    api, sent = gateway
    name = "word/media/picture." + ext
    declaration = (f'<Override PartName="/{name}" ContentType="image/jpeg"/>' if override else
                   f'<Default Extension="{ext}" ContentType="image/jpeg"/>')
    source = picture("JPEG").split(",")[1]

    def doc(image):
        return package("docx", '<document><blip embed="pic"/></document>', {
            "word/_rels/document.xml.rels": '<Relationships><Relationship Id="pic" '
            f'Target="media/picture.{ext}" Type="image"/></Relationships>', name: image,
        }, content_types=declaration)

    for path in (CHAT, RESPONSES):
        original = file(path, "docx", doc(base64.b64decode(source)))
        assert api.post(path, json=request(path, [original])).status_code == 200
        assert sent[-1][1]["source"] == {"type": "base64", "media_type": "image/jpeg", "data": source}
        wrong = file(path, "docx", doc(base64.b64decode(picture().split(",")[1])))
        assert api.post(path, json=request(path, [wrong])).status_code == 400
    assert len(sent) == 2
