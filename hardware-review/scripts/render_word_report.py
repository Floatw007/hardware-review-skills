#!/usr/bin/env python3
"""Generate publication-grade hardware review .docx reports using pure OOXML.

Zero external Python dependencies required (optional Pillow for exact PNG aspect ratio).
Supports two typography presets:
  - modern (default): Microsoft YaHei (CJK) + Segoe UI (Latin/digits), 1.42x airy spacing
  - simhei: SimHei (CJK + Latin) for strict SimHei-only deliverables
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

PRESETS = {
    "modern": {
        "latin_font": "Segoe UI",
        "cjk_font": "Microsoft YaHei",
        "body_pt": 10.0,
        "body_line": 340,
        "body_after": 130,
        "body_color": "1F2937",
        "header_fill": "1E3A5F",
        "stripe_fill": "F7F9FC",
        "margin_lr": 1296,
        "margin_tb": 1224,
        "usable_twips": 9648,
    },
    "simhei": {
        "latin_font": "SimHei",
        "cjk_font": "SimHei",
        "body_pt": 10.5,
        "body_line": 300,
        "body_after": 90,
        "body_color": "000000",
        "header_fill": "1F3864",
        "stripe_fill": "F4F7FA",
        "margin_lr": 1224,
        "margin_tb": 1080,
        "usable_twips": 9792,
    },
}

SEVERITY_COLORS = {
    "critical": "B91C1C",
    "error": "C2410C",
    "major": "B45309",
    "minor": "1D4ED8",
    "pass": "15803D",
    "通过": "15803D",
    "阻断失效": "B91C1C",
    "no-go": "B91C1C",
}


def _png_size(path: Path) -> tuple[int, int]:
    """Read PNG width/height without requiring Pillow."""
    with path.open("rb") as fh:
        header = fh.read(24)
    if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n" and header[12:16] == b"IHDR":
        w, h = struct.unpack(">II", header[16:24])
        if w > 0 and h > 0:
            return int(w), int(h)
    try:
        from PIL import Image  # type: ignore

        with Image.open(path) as im:
            return im.size
    except Exception:
        return (1600, 900)


class DocxBuilder:
    def __init__(self, preset_name: str = "modern") -> None:
        if preset_name not in PRESETS:
            raise ValueError(f"Unsupported preset: {preset_name}")
        self.cfg = PRESETS[preset_name]
        self.elems: list[str] = []
        self.images: list[tuple[str, Path]] = []
        self._next_rid = 5
        self._next_docpr = 1

    def rfonts(self) -> str:
        lf = self.cfg["latin_font"]
        cf = self.cfg["cjk_font"]
        return f'<w:rFonts w:ascii="{lf}" w:hAnsi="{lf}" w:eastAsia="{cf}" w:cs="{lf}"/>'

    def run_xml(self, text: str, size_pt: float | None = None, bold: bool = False, color: str | None = None) -> str:
        pt = self.cfg["body_pt"] if size_pt is None else size_pt
        col = self.cfg["body_color"] if color is None else color
        sz = int(round(pt * 2))
        b_tag = "<w:b/><w:bCs/>" if bold else ""
        return (
            f"<w:r><w:rPr>{self.rfonts()}{b_tag}"
            f'<w:color w:val="{col}"/><w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/>'
            f'</w:rPr><w:t xml:space="preserve">{escape(text)}</w:t></w:r>'
        )

    def para_xml(
        self,
        runs: str | list[str],
        *,
        style: str | None = None,
        space_before: int = 0,
        space_after: int | None = None,
        line: int | None = None,
        align: str = "left",
        keep_next: bool = False,
        page_break: bool = False,
        ind: str | None = None,
    ) -> str:
        sa = self.cfg["body_after"] if space_after is None else space_after
        ln = self.cfg["body_line"] if line is None else line
        ppr: list[str] = []
        if style:
            ppr.append(f'<w:pStyle w:val="{style}"/>')
        if keep_next:
            ppr.append("<w:keepNext/>")
        if page_break:
            ppr.append("<w:pageBreakBefore/>")
        if ind:
            ppr.append(ind)
        ppr.append(f'<w:spacing w:before="{space_before}" w:after="{sa}" w:line="{ln}" w:lineRule="auto"/>')
        if align and align != "left":
            ppr.append(f'<w:jc w:val="{align}"/>')
        ppr.append(f"<w:rPr>{self.rfonts()}</w:rPr>")
        body = "".join(runs) if isinstance(runs, list) else runs
        return f'<w:p><w:pPr>{"".join(ppr)}</w:pPr>{body}</w:p>'

    def add_title(self, text: str, subtitle: str | None = None) -> None:
        self.elems.append(
            self.para_xml(
                self.run_xml(text, 18.0, True, "000000"),
                style="Title",
                space_before=0,
                space_after=90,
                line=280,
                keep_next=True,
            )
        )
        if subtitle:
            self.elems.append(
                self.para_xml(
                    self.run_xml(subtitle, 9.5, False, "4B5563"),
                    space_before=0,
                    space_after=170,
                    line=280,
                    keep_next=True,
                )
            )

    def add_heading(self, text: str, level: int = 1, page_break: bool = False) -> None:
        if level == 1:
            self.elems.append(
                self.para_xml(
                    self.run_xml(text, 13.0, True, "000000"),
                    style="Heading1",
                    space_before=280,
                    space_after=120,
                    line=285,
                    keep_next=True,
                    page_break=page_break,
                )
            )
        else:
            self.elems.append(
                self.para_xml(
                    self.run_xml(text, 10.8, True, "000000"),
                    style="Heading2",
                    space_before=200,
                    space_after=80,
                    line=285,
                    keep_next=True,
                )
            )

    def add_paragraph(self, text: str, lead: str | None = None) -> None:
        runs: list[str] = []
        if lead:
            runs.append(self.run_xml(lead, bold=True, color="111827"))
        runs.append(self.run_xml(text))
        self.elems.append(self.para_xml(runs))

    def add_bullet(self, text: str, lead: str | None = None, marker: str = "•  ") -> None:
        runs: list[str] = []
        if marker:
            runs.append(self.run_xml(marker, bold=True, color=self.cfg["header_fill"]))
        if lead:
            runs.append(self.run_xml(lead, bold=True, color="111827"))
        runs.append(self.run_xml(text))
        self.elems.append(
            self.para_xml(
                runs,
                space_after=95,
                line=max(295, self.cfg["body_line"] - 5),
                ind='<w:ind w:left="380" w:hanging="240"/>',
            )
        )

    def add_table(
        self,
        headers: list[str],
        rows: list[list[Any]],
        col_ratios: list[float] | None = None,
        aligns: list[str] | None = None,
        font_pt: float = 8.5,
    ) -> None:
        ncols = len(headers) if headers else (len(rows[0]) if rows else 1)
        total_w = self.cfg["usable_twips"]
        if col_ratios and len(col_ratios) == ncols:
            s = sum(col_ratios)
            widths = [int(round(total_w * (r / s))) for r in col_ratios]
            widths[-1] += total_w - sum(widths)
        else:
            base = total_w // ncols
            widths = [base] * ncols
            widths[-1] += total_w - sum(widths)
        if not aligns or len(aligns) != ncols:
            aligns = ["left"] * ncols

        grid = "".join(f'<w:gridCol w:w="{w}"/>' for w in widths)
        borders = (
            "<w:tblBorders>"
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="D9D9D9"/>'
            "</w:tblBorders>"
        )
        cell_mar = (
            "<w:tblCellMar>"
            '<w:top w:w="80" w:type="dxa"/><w:left w:w="100" w:type="dxa"/>'
            '<w:bottom w:w="80" w:type="dxa"/><w:right w:w="100" w:type="dxa"/>'
            "</w:tblCellMar>"
        )
        tbl_pr = f'<w:tblPr><w:tblW w:w="{total_w}" w:type="dxa"/><w:tblLayout w:type="fixed"/>{borders}{cell_mar}</w:tblPr>'

        def _cell_style(val: Any, is_header: bool) -> tuple[str, bool, str]:
            if is_header:
                return str(val), True, "FFFFFF"
            if isinstance(val, dict):
                return str(val.get("text", "")), bool(val.get("bold", False)), str(val.get("color", self.cfg["body_color"]))
            txt = str(val)
            low = txt.strip().lower()
            for key, col in SEVERITY_COLORS.items():
                if low == key or key in low and len(txt) <= 18:
                    return txt, True, col
            return txt, False, self.cfg["body_color"]

        def _make_row(cells: list[Any], is_header: bool, shade: str) -> str:
            tr_pr = "<w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if is_header else "") + "</w:trPr>"
            tcs: list[str] = []
            for idx, val in enumerate(cells):
                al = "center" if is_header else aligns[idx]
                txt, is_bold, col = _cell_style(val, is_header)
                parts: list[str] = []
                for li, piece in enumerate(txt.split("\n")):
                    if li > 0:
                        parts.append("<w:r><w:br/></w:r>")
                    parts.append(self.run_xml(piece, font_pt, is_bold, col))
                p = self.para_xml(parts, space_before=0, space_after=0, line=280, align=al)
                tc_pr = f'<w:tcPr><w:tcW w:w="{widths[idx]}" w:type="dxa"/><w:shd w:val="clear" w:color="auto" w:fill="{shade}"/><w:vAlign w:val="center"/></w:tcPr>'
                tcs.append(f"<w:tc>{tc_pr}{p}</w:tc>")
            return f'<w:tr>{tr_pr}{"".join(tcs)}</w:tr>'

        row_xmls: list[str] = []
        if headers:
            row_xmls.append(_make_row(headers, True, self.cfg["header_fill"]))
        for idx, row in enumerate(rows):
            row_xmls.append(_make_row(row, False, self.cfg["stripe_fill"] if idx % 2 == 1 else "FFFFFF"))
        self.elems.append(
            f'<w:tbl>{tbl_pr}<w:tblGrid>{grid}</w:tblGrid>{"".join(row_xmls)}</w:tbl>'
            + self.para_xml("", space_before=0, space_after=100, line=120)
        )

    def add_image(self, img_path: Path, caption: str, width_in: float = 6.45) -> None:
        if not img_path.exists():
            raise FileNotFoundError(f"Figure not found: {img_path}")
        rid = f"rId{self._next_rid}"
        self._next_rid += 1
        docpr_id = self._next_docpr
        self._next_docpr += 1
        self.images.append((rid, img_path))

        w_px, h_px = _png_size(img_path)
        cx = int(round(width_in * 914400))
        cy = int(round(cx * (h_px / w_px)))
        drawing = (
            f'<w:r><w:drawing><wp:inline distT="0" distB="0" distL="0" distR="0">'
            f'<wp:extent cx="{cx}" cy="{cy}"/>'
            f'<wp:docPr id="{docpr_id}" name="Figure{docpr_id}"/>'
            f'<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            f'<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture">'
            f'<pic:nvPicPr><pic:cNvPr id="{docpr_id}" name="{escape(img_path.name)}"/><pic:cNvPicPr/></pic:nvPicPr>'
            f'<pic:blipFill><a:blip r:embed="{rid}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
            f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
            f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
            f"</pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r>"
        )
        self.elems.append(self.para_xml(drawing, space_before=100, space_after=50, line=240, align="center", keep_next=True))
        self.elems.append(self.para_xml(self.run_xml(caption, 9.0, False, "4B5563"), space_before=0, space_after=160, line=270, align="center"))

    def _fld_run(self, instr: str) -> str:
        return (
            f'<w:r><w:rPr>{self.rfonts()}<w:color w:val="4B5563"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr><w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r><w:rPr>{self.rfonts()}<w:color w:val="4B5563"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr><w:instrText xml:space="preserve"> {instr} </w:instrText></w:r>'
            f'<w:r><w:rPr>{self.rfonts()}<w:color w:val="4B5563"/><w:sz w:val="17"/><w:szCs w:val="17"/></w:rPr><w:fldChar w:fldCharType="end"/></w:r>'
        )

    def write(self, out_path: Path, header_text: str = "") -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        c = self.cfg
        document_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}" '
            f'xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing" '
            f'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
            f'xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><w:body>'
            f'{"".join(self.elems)}'
            f'<w:sectPr><w:headerReference w:type="default" r:id="rId3"/>'
            f'<w:footerReference w:type="default" r:id="rId4"/>'
            f'<w:pgSz w:w="12240" w:h="15840"/>'
            f'<w:pgMar w:top="{c["margin_tb"]}" w:right="{c["margin_lr"]}" w:bottom="{c["margin_tb"]}" w:left="{c["margin_lr"]}" w:header="640" w:footer="640" w:gutter="0"/>'
            f"</w:sectPr></w:body></w:document>"
        )
        sz_def = int(round(c["body_pt"] * 2))
        styles_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:styles xmlns:w="{W_NS}">'
            f'<w:docDefaults><w:rPrDefault><w:rPr>{self.rfonts()}<w:color w:val="{c["body_color"]}"/><w:sz w:val="{sz_def}"/><w:szCs w:val="{sz_def}"/></w:rPr></w:rPrDefault></w:docDefaults>'
            f'<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/><w:rPr>{self.rfonts()}<w:color w:val="{c["body_color"]}"/><w:sz w:val="{sz_def}"/><w:szCs w:val="{sz_def}"/></w:rPr></w:style>'
            f'<w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:pPr><w:pBdr><w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/></w:pBdr></w:pPr><w:rPr>{self.rfonts()}<w:b/><w:bCs/><w:color w:val="000000"/><w:sz w:val="36"/><w:szCs w:val="36"/></w:rPr></w:style>'
            f'<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/></w:pPr><w:rPr>{self.rfonts()}<w:b/><w:bCs/><w:color w:val="000000"/><w:sz w:val="26"/><w:szCs w:val="26"/></w:rPr></w:style>'
            f'<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/></w:pPr><w:rPr>{self.rfonts()}<w:b/><w:bCs/><w:color w:val="000000"/><w:sz w:val="22"/><w:szCs w:val="22"/></w:rPr></w:style>'
            f"</w:styles>"
        )
        header_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:hdr xmlns:w="{W_NS}">'
            f'{self.para_xml(self.run_xml(header_text, 8.5, False, "000000"), space_before=0, space_after=0, line=240, align="right")}'
            f"</w:hdr>"
        )
        footer_runs = (
            self.run_xml("第 ", 8.5, False, "4B5563")
            + self._fld_run("PAGE")
            + self.run_xml(" 页 / 共 ", 8.5, False, "4B5563")
            + self._fld_run("NUMPAGES")
            + self.run_xml(" 页", 8.5, False, "4B5563")
        )
        footer_xml = (
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            f'<w:ftr xmlns:w="{W_NS}">'
            f'{self.para_xml(footer_runs, space_before=0, space_after=0, line=240, align="center")}'
            f"</w:ftr>"
        )
        img_rels = "".join(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/image_{idx + 1}{p.suffix.lower()}"/>'
            for idx, (rid, p) in enumerate(self.images)
        )
        doc_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/header" Target="header1.xml"/>'
            '<Relationship Id="rId4" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
            f"{img_rels}</Relationships>"
        )
        content_types = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Default Extension="png" ContentType="image/png"/>'
            '<Default Extension="jpg" ContentType="image/jpeg"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
            '<Override PartName="/word/header1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.header+xml"/>'
            '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
            "</Types>"
        )
        root_rels = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        )
        with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types)
            zf.writestr("_rels/.rels", root_rels)
            zf.writestr("word/document.xml", document_xml)
            zf.writestr("word/styles.xml", styles_xml)
            zf.writestr("word/header1.xml", header_xml)
            zf.writestr("word/footer1.xml", footer_xml)
            zf.writestr("word/_rels/document.xml.rels", doc_rels)
            for idx, (_rid, img_path) in enumerate(self.images):
                zf.write(img_path, f"word/media/image_{idx + 1}{img_path.suffix.lower()}")


def build_from_spec(spec: dict[str, Any], out_path: Path, font_preset: str = "modern", base_dir: Path | None = None) -> Path:
    builder = DocxBuilder(preset_name=font_preset)
    builder.add_title(str(spec.get("title", "Hardware Review Report")), spec.get("subtitle"))
    for block in spec.get("blocks", []):
        btype = block.get("type")
        if btype == "heading":
            builder.add_heading(str(block.get("text", "")), int(block.get("level", 1)), bool(block.get("page_break", False)))
        elif btype == "paragraph":
            builder.add_paragraph(str(block.get("text", "")), block.get("lead"))
        elif btype == "bullet":
            builder.add_bullet(str(block.get("text", "")), block.get("lead"), str(block.get("marker", "•  ")))
        elif btype == "table":
            builder.add_table(
                block.get("headers", []),
                block.get("rows", []),
                col_ratios=block.get("col_ratios"),
                aligns=block.get("aligns"),
                font_pt=float(block.get("font_pt", 8.5)),
            )
        elif btype == "image":
            raw_p = Path(str(block["path"]))
            resolved = raw_p if raw_p.is_absolute() or base_dir is None else (base_dir / raw_p)
            builder.add_image(resolved, str(block.get("caption", "")), float(block.get("width_in", 6.45)))
    builder.write(out_path, header_text=str(spec.get("header", "")))
    return out_path


def render_qa_pages(docx_path: Path, qa_dir: Path) -> list[Path]:
    """Export DOCX -> PDF via MS Word COM or LibreOffice, then rasterize pages with pdftoppm."""
    qa_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = qa_dir / f"{docx_path.stem}.pdf"
    exported = False
    if sys.platform == "win32":
        try:
            import win32com.client  # type: ignore

            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            try:
                doc = word.Documents.Open(str(docx_path.resolve()), ReadOnly=True)
                doc.Fields.Update()
                doc.SaveAs2(str(pdf_path.resolve()), FileFormat=17)
                doc.Close(False)
                exported = True
            finally:
                word.Quit()
        except Exception:
            exported = False
    if not exported:
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice:
            raise RuntimeError("Neither MS Word COM nor LibreOffice (soffice) is available for PDF rendering.")
        subprocess.run([soffice, "--headless", "--convert-to", "pdf", "--outdir", str(qa_dir), str(docx_path)], check=True)
    pdftoppm = shutil.which("pdftoppm")
    if not pdftoppm:
        raise RuntimeError("pdftoppm is not available on PATH to rasterize PDF pages.")
    for old in qa_dir.glob("page-*.png"):
        old.unlink()
    subprocess.run([pdftoppm, "-png", "-r", "150", str(pdf_path), str(qa_dir / "page")], check=True)
    return sorted(qa_dir.glob("page-*.png"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a polished hardware review .docx from JSON spec.")
    parser.add_argument("--spec", required=True, help="Path to JSON report specification.")
    parser.add_argument("--out", required=True, help="Output .docx path.")
    parser.add_argument("--font-preset", choices=sorted(PRESETS.keys()), default="modern", help="Typography preset (modern=Microsoft YaHei+Segoe UI, simhei=SimHei).")
    parser.add_argument("--render-qa", default=None, help="Optional directory to export PDF and page-*.png for visual QA.")
    args = parser.parse_args(argv)

    spec_path = Path(args.spec)
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    out_path = Path(args.out)
    build_from_spec(spec, out_path, font_preset=args.font_preset, base_dir=spec_path.parent)
    result: dict[str, Any] = {"docx": str(out_path.resolve()), "font_preset": args.font_preset, "bytes": out_path.stat().st_size}
    if args.render_qa:
        pages = render_qa_pages(out_path, Path(args.render_qa))
        result["qa_pages"] = [str(p) for p in pages]
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
