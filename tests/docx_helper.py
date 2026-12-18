"""Write minimal .docx files for tests."""

import zipfile
from xml.sax.saxutils import escape

NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
CT = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
      '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
      '<Default Extension="xml" ContentType="application/xml"/>'
      '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
      '</Types>')
RELS = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '</Relationships>')


def _runs(chars):
    """chars: list of (character, underlined) -> runs XML."""
    out = []
    i = 0
    while i < len(chars):
        c, ul = chars[i]
        if c == "\t":
            out.append("<w:r><w:tab/></w:r>")
            i += 1
            continue
        j = i
        while j < len(chars) and chars[j][1] == ul and chars[j][0] != "\t":
            j += 1
        text = escape("".join(ch for ch, _ in chars[i:j]))
        rpr = '<w:rPr><w:u w:val="single"/></w:rPr>' if ul else ""
        out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{text}</w:t></w:r>')
        i = j
    return "".join(out)


def make_docx(path, paragraphs, tab_pos=1728, size=18, table_rows=None):
    """paragraphs: list of lines, each a list of (character, underlined)."""
    ppr = f'<w:pPr><w:tabs><w:tab w:val="left" w:pos="{tab_pos}"/></w:tabs></w:pPr>'
    body = []
    for chars in paragraphs:
        body.append(f'<w:p>{ppr}{_runs(chars)}</w:p>')
    if table_rows:
        rows = "".join("<w:tr>" + "".join(f"<w:tc><w:p>{_runs(cell)}</w:p></w:tc>" for cell in row) + "</w:tr>"
                       for row in table_rows)
        body.append(f"<w:tbl>{rows}</w:tbl>")
    doc = f'<?xml version="1.0" encoding="UTF-8"?><w:document {NS}><w:body>{"".join(body)}</w:body></w:document>'
    styles = (f'<?xml version="1.0" encoding="UTF-8"?><w:styles {NS}><w:docDefaults><w:rPrDefault><w:rPr>'
              f'<w:sz w:val="{size}"/></w:rPr></w:rPrDefault></w:docDefaults></w:styles>')
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("[Content_Types].xml", CT)
        z.writestr("_rels/.rels", RELS)
        z.writestr("word/document.xml", doc)
        z.writestr("word/styles.xml", styles)
