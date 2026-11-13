from pathlib import Path

from pypdf import PdfReader


class NoTextError(ValueError):
    """PDF 解析完成，但没有可提取的正文。"""


def parse_pdf(file_path: Path) -> dict:
    p = Path(file_path)
    if not isinstance(file_path,Path):
        raise TypeError
    if not file_path.exists():
        raise FileNotFoundError

    reader = PdfReader(p)
    docs= reader.page
    text = docs[0].page_content.strip()
    if len(text) == 0:
        raise ValueError
    res = {"text":text,"page_count":docs[0].metadata["total_pages"],"metadata":dict(docs[0].metadata)}
    return res

    


    


def main() -> None:
    sample_path = Path(__file__).resolve().parent / "data" / "dummy.pdf"
    # 待实现：调用 parse_pdf，展示正文、页数和 metadata 以便核对。
    parse_pdf(sample_path)

if __name__ == "__main__":
    main()