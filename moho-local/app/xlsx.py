"""Minimal .xlsx reader (first sheet) using only the standard library.

The teaching files are small and simple; this avoids an openpyxl dependency.
"""
from __future__ import annotations

import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

_M = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _col_index(ref: str) -> int:
    letters = re.match(r"[A-Z]+", ref).group(0)
    n = 0
    for ch in letters:
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def read_rows(path: Path) -> list[list[str]]:
    with zipfile.ZipFile(path) as z:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(_M + "t")) for si in root.findall(_M + "si")]
        sheets = sorted(n for n in z.namelist() if n.startswith("xl/worksheets/sheet"))
        root = ET.fromstring(z.read(sheets[0]))
    rows: list[list[str]] = []
    for r in root.iter(_M + "row"):
        vals: dict[int, str] = {}
        for c in r.findall(_M + "c"):
            t = c.get("t")
            if t == "inlineStr":
                v = "".join(x.text or "" for x in c.iter(_M + "t"))
            elif t == "s":
                v = shared[int(c.find(_M + "v").text)]
            else:
                node = c.find(_M + "v")
                v = node.text if node is not None and node.text is not None else ""
            vals[_col_index(c.get("r"))] = v
        if vals:
            rows.append([vals.get(i, "") for i in range(max(vals) + 1)])
    return rows


def read_table(path: Path, header_marker: str) -> list[dict[str, str]]:
    """Return rows as dicts, using the first row whose first cell equals header_marker as header."""
    rows = read_rows(path)
    for i, row in enumerate(rows):
        if row and row[0].strip() == header_marker:
            header = [h.strip() for h in row]
            out = []
            for r in rows[i + 1:]:
                if not any(x.strip() for x in r):
                    continue
                out.append({header[j]: (r[j].strip() if j < len(r) else "") for j in range(len(header))})
            return out
    raise ValueError(f"header {header_marker!r} not found in {path.name}")
