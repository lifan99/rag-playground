from rag_app.retrieval.index import rebuild
from rag_app.retrieval.search import search as search_index
from io import BytesIO
from pypdf import PdfWriter
from pypdf.generic import DictionaryObject, NameObject, DecodedStreamObject

def pdf_bytes(pages=None, password=None, *, title='Synthetic support fixture'):
    pages = pages if pages is not None else ['Authentication guide. HTTP 401 requires checking the Authorization header. Never share tokens.', 'ZX768 proxy timeout. Check the upstream proxy configuration. After correction retry the request and verify HTTP 200.', '']
    writer = PdfWriter()
    font = DictionaryObject({NameObject('/Type'): NameObject('/Font'), NameObject('/Subtype'): NameObject('/Type1'), NameObject('/BaseFont'): NameObject('/Helvetica')})
    font_ref = writer._add_object(font)
    for text in pages:
        page = writer.add_blank_page(width=612, height=792)
        page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'): DictionaryObject({NameObject('/F1'): font_ref})})
        if text:
            safe = text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
            stream = DecodedStreamObject()
            stream.set_data(('BT /F1 11 Tf 40 740 Td (' + safe + ') Tj ET').encode('ascii'))
            page[NameObject('/Contents')] = writer._add_object(stream)
    writer.add_metadata({'/Title': title})
    if password:
        writer.encrypt(password)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()
