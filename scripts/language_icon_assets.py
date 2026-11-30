#  NOCA -- Next Online Contest Administrator
#  Copyright (c) 2026 The NOCA Authors (see AUTHORS)
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.

"""Reproducible extraction of the ouroboros from the official PyPy logo."""

from __future__ import annotations

import hashlib
from pathlib import Path
from xml.etree import ElementTree

PYPY_LOGO_SHA256 = "ecaff1b8da6c3c0f1577d4836aed76295992ad6382613757c854a9cf181df3d8"
SVG_NAMESPACE = "http://www.w3.org/2000/svg"


def prepare_pypy_icon(svg_path: Path, failures: list[str]) -> None:
    """Remove the four letter paths and crop the pinned upstream artwork.

    Args:
        svg_path: Downloaded official PyPy SVG, overwritten with the symbol.
        failures: Download/build failures to extend if the source has changed.
    """
    if not svg_path.is_file():
        return  # The downloader has already reported the missing asset.
    try:
        source = svg_path.read_bytes()
        if hashlib.sha256(source).hexdigest() != PYPY_LOGO_SHA256:
            raise ValueError("upstream logo checksum changed; review the SVG before updating the pin")
        root = ElementTree.fromstring(source)
        removed = 0
        for parent in root.iter():
            for child in list(parent):
                # In the pinned artwork, st7 is used only by the four letters.
                if child.tag == f"{{{SVG_NAMESPACE}}}path" and child.get("class") == "st7":
                    parent.remove(child)
                    removed += 1
        if removed != 4:
            raise ValueError(f"expected four wordmark paths, found {removed}")
        root.set("viewBox", "-1 -1 173 173")
        root.set("width", "173")
        root.set("height", "173")
        root.attrib.pop("style", None)
        ElementTree.register_namespace("", SVG_NAMESPACE)
        svg_path.write_bytes(ElementTree.tostring(root, encoding="utf-8", xml_declaration=True))
    except Exception as exc:
        failures.append(f"{svg_path}: PyPy symbol extraction failed: {exc}")
