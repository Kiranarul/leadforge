"""Print the text layer of the PDF on stdin as UTF-8 (argument: how many pages to read).

documents.pdf_text runs this file as its own process. PDFium, the PDF engine of Chrome, is fast
but it is native code that must not be used from several threads, and a broken file can crash or
hang it. In a separate process that costs one PDF, not the whole batch of companies.
"""

import re
import sys


def clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub("[\x02\ufffe]", "-", text)           # PDFium's mark for a hyphen at a line end
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", text)


def main() -> None:
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(sys.stdin.buffer.read())
    parts = []
    for i in range(min(len(pdf), int(sys.argv[1]))):
        try:
            parts.append(clean(pdf[i].get_textpage().get_text_bounded()))
        except pdfium.PdfiumError:                     # one unreadable page
            continue
    sys.stdout.buffer.write("\n".join(parts).encode("utf-8", "replace"))


if __name__ == "__main__":
    main()
