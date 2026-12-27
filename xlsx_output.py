"""Stream plain-data XLSX files without temporary XML, CSV, or workbook files.

Only the features needed by the acquisition exports are implemented. Inline
strings keep repeated Studio headers and literal text intact. Large exports
roll over to another worksheet, never another output file.
"""

import io
import math
import re
from functools import lru_cache
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import escape
from zipfile import ZIP_DEFLATED, ZipFile

ROW_LIMIT = 1048576
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


@dataclass(frozen=True)
class SharedString:
    """Reference text finalized after the streamed worksheet has been written."""
    index: int


def column_name(index):
    result = ""
    while index:
        index, digit = divmod(index - 1, 26)
        result = chr(65 + digit) + result
    return result


@lru_cache(maxsize=4096, typed=True)
def value_xml(value):
    """Reuse repeated metadata/coordinate cells without caching entire rows."""
    if isinstance(value, bool):
        return ' t="b"', f'<v>{int(value)}</v>'
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            return "", ""
        # Excel numbers retain only 15 significant digits. Preserve clock ns.
        if not isinstance(value, int) or abs(value) < 10 ** 15:
            return "", f'<v>{value}</v>'
    text = str(value)
    if len(text) > 32767:
        raise ValueError("Excel text length limit exceeded; use the recording source")
    if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", text):
        raise ValueError("Invalid XML control character in Excel value")
    return ' t="inlineStr"', f'<is><t xml:space="preserve">{escape(text)}</t></is>'


def cell_xml(reference, value, header=False):
    if isinstance(value, SharedString):
        return f'<c r="{reference}" t="s"><v>{value.index}</v></c>'
    attribute, body = value_xml(value)
    style = ' s="1"' if header else ""
    return f'<c r="{reference}"{attribute}{style}>{body}</c>'


@contextmanager
def workbook_archive(target):
    # A bounded output buffer avoids a small disk write for every compressed
    # row block, while retaining row streaming and no temporary files.
    context = nullcontext(target) if isinstance(target, io.BytesIO) else target.open("wb", buffering=4 * 1024 * 1024)
    with context as stream:
        with ZipFile(stream, "w", compression=ZIP_DEFLATED, compresslevel=1, allowZip64=True) as archive:
            yield archive


def write_xlsx(path, sheets, *, in_memory=False, shared_strings=None,
               on_open=None, on_rows_flushed=None):
    """sheets is an iterable of (name, row iterator), including the header row."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    target = io.BytesIO() if in_memory else destination
    names, counts = [], {}
    with workbook_archive(target) as archive:
        if on_open is not None:
            on_open()
        total_rows = 0
        for name, source in sheets:
            rows = iter(source)
            header = next(rows)
            columns = [column_name(index + 1) for index in range(len(header))]
            part, current = 0, next(rows, None)
            while True:
                part += 1
                sheet_name = name if part == 1 else f"{name[:26]} {part}"
                names.append(sheet_name)
                sheet_index = len(names)
                with archive.open(f"xl/worksheets/sheet{sheet_index}.xml", "w", force_zip64=True) as sheet:
                    sheet.write((f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{NS}">'
                                 '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" state="frozen"/></sheetView></sheetViews>'
                                 '<sheetData>').encode())
                    row_number = 1
                    row_buffer = []

                    def write_row(values, number, is_header=False):
                        if len(values) != len(header):
                            raise ValueError(f"Wrong column count in {sheet_name}, row {number}")
                        body = "".join(cell_xml(f"{col}{number}", value, is_header)
                                       for col, value in zip(columns, values) if value is not None and value != "")
                        # Keep the full positional contract even when the last
                        # Studio columns are unavailable in every sample.
                        if values[-1] is None or values[-1] == "":
                            body += f'<c r="{columns[-1]}{number}"/>'
                        row_buffer.append(f'<row r="{number}">{body}</row>')
                        if len(row_buffer) >= 128:
                            sheet.write("".join(row_buffer).encode("utf-8"))
                            row_buffer.clear()
                            if on_rows_flushed is not None:
                                on_rows_flushed(total_rows + number - 1)

                    write_row(header, 1, True)
                    while current is not None and row_number < ROW_LIMIT:
                        row_number += 1
                        write_row(current, row_number)
                        current = next(rows, None)
                    if row_buffer:
                        sheet.write("".join(row_buffer).encode("utf-8"))
                        if on_rows_flushed is not None:
                            on_rows_flushed(total_rows + row_number - 1)
                    sheet.write(b'</sheetData></worksheet>')
                    counts[sheet_name] = row_number - 1
                    total_rows += row_number - 1
                if current is None:
                    break
        sheet_nodes = "".join(f'<sheet name="{escape(name)}" sheetId="{i}" r:id="rId{i}"/>' for i, name in enumerate(names, 1))
        archive.writestr("xl/workbook.xml", f'<workbook xmlns="{NS}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>{sheet_nodes}</sheets></workbook>')
        rels = "".join(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(names) + 1))
        if shared_strings is not None:
            content = "".join(f'<si><t xml:space="preserve">{escape(str(value))}</t></si>' for value in shared_strings)
            archive.writestr("xl/sharedStrings.xml", f'<sst xmlns="{NS}" uniqueCount="{len(shared_strings)}">{content}</sst>')
            rels += '<Relationship Id="rIdSharedStrings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
        archive.writestr("xl/_rels/workbook.xml.rels", f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{rels}<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>')
        archive.writestr("_rels/.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>')
        archive.writestr("xl/styles.xml", f'<styleSheet xmlns="{NS}"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font></fonts><fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FF243746"/></patternFill></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs><cellXfs count="2"><xf fontId="0" fillId="0" borderId="0"/><xf fontId="1" fillId="2" borderId="0" applyFont="1" applyFill="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>')
        overrides = "".join(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(names) + 1))
        if shared_strings is not None:
            overrides += '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>'
        archive.writestr("[Content_Types].xml", f'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>{overrides}</Types>')
    if in_memory:
        with destination.open("wb") as handle:
            handle.write(target.getbuffer())
    return counts
