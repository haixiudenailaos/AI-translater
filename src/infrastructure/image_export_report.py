"""Record the actual image references of the most recent successful EPUB export."""

from __future__ import annotations

import hashlib
import json
import posixpath
from pathlib import Path
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile

from ..utils.file_handler import write_json_atomic
from .mapping_repository import resolve_mapping_file


def source_version(directory: Path) -> str:
    return hashlib.sha256(resolve_mapping_file(directory, "images.json").read_bytes()).hexdigest()


def write_report(
    directory: Path,
    archive: Path,
    version: str,
    requested: dict[str, str],
    added: dict[str, str],
    reasons: dict[str, str],
) -> None:
    references: set[str] = set()
    with ZipFile(archive) as book:
        files = set(book.namelist())
        container = ElementTree.fromstring(book.read("META-INF/container.xml"))
        opf = next(
            item.attrib["full-path"] for item in container.iter() if "full-path" in item.attrib
        )
        root = posixpath.dirname(opf)
        for name in files:
            if not name.lower().endswith((".xhtml", ".html", ".svg", ".htm")):
                continue
            try:
                doc = ElementTree.fromstring(book.read(name))
            except ElementTree.ParseError:
                continue
            for node in doc.iter():
                if node.tag.split("}")[-1] not in ("img", "image"):
                    continue
                for attr, value in node.attrib.items():
                    if attr.split("}")[-1] in ("src", "href"):
                        references.add(
                            posixpath.normpath(
                                posixpath.join(
                                    posixpath.dirname(name), unquote(urlsplit(value).path)
                                )
                            )
                        )
    items = {}
    for key, product in requested.items():
        path = posixpath.normpath(posixpath.join(root, added.get(key, "")))
        status = reasons.get(key, "未找到有效引用，保留原图")
        if key in added and path in files and path in references:
            status = "已替换"
        items[key] = {"product": product, "status": status}
    write_json_atomic(
        directory / "image_export_report.json", dict(source_version=version, items=items)
    )


def read_report(directory: Path, items) -> dict[str, str]:
    try:
        data = json.loads((directory / "image_export_report.json").read_text(encoding="utf8"))
        if not items or data.get("source_version") != items[0].source_version:
            return {}
        return {
            i.image_path: "上次导出：" + data["items"][i.image_path]["status"]
            for i in items
            if i.relative_path
            and data["items"].get(i.image_path, {}).get("product") == i.relative_path
        }
    except (KeyError, OSError, TypeError, ValueError, AttributeError):
        return {}
