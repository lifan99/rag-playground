"""Check supported Office and EPUB containers before handing bytes to a reader."""

import stat
from io import BytesIO
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

_OFFICE = {
    "docx": (
        "word/document.xml",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
    ),
    "pptx": (
        "ppt/presentation.xml",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml",
    ),
    "xlsx": (
        "xl/workbook.xml",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml",
    ),
}


def check_container(raw: bytes, fmt: str) -> None:
    try:
        with ZipFile(BytesIO(raw)) as archive:
            entries = archive.infolist()
            if len(entries) > 4096 or sum(e.file_size for e in entries) > 96 * 1024**2:
                raise ValueError("材料解压内容过大或文件过多，请按章节拆分。")
            names = set()
            for entry in entries:
                path = PurePosixPath(entry.filename)
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or "\\" in entry.filename
                    or entry.flag_bits & 1
                    or stat.S_ISLNK(entry.external_attr >> 16)
                    or entry.file_size > 32 * 1024**2
                    or entry.filename.casefold() in names
                ):
                    raise ValueError("材料包含无法安全读取的文件，请重新导出。")
                names.add(entry.filename.casefold())
            if fmt == "epub":
                if (
                    archive.getinfo("mimetype").file_size != 20
                    or archive.read("mimetype") != b"application/epub+zip"
                    or "META-INF/container.xml" not in archive.namelist()
                ):
                    raise ValueError("文件内容与 EPUB 格式不符。")
                return
            main, mime = _OFFICE[fmt]
            if archive.getinfo("[Content_Types].xml").file_size > 2 * 1024**2:
                raise ValueError("Office 文件的类型清单异常。")
            types = ElementTree.fromstring(archive.read("[Content_Types].xml"), forbid_dtd=True)
            if main not in archive.namelist() or not any(
                n.get("PartName") == "/" + main and n.get("ContentType") == mime for n in types
            ):
                raise ValueError("文件内容与 Office 扩展名不符，请重新导出。")
    except (
        KeyError,
        BadZipFile,
        DefusedXmlException,
        ElementTree.ParseError,
        OSError,
        RuntimeError,
        NotImplementedError,
    ) as exc:
        raise ValueError("无法读取此材料的文档容器，请确认文件完整且未加密。") from exc
