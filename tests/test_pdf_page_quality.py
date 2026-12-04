"""Page quality uses invoked graphics while keeping the text evidence unchanged."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from pypdf import PdfReader, PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

from rag_app.documents.processing import parse_pdf
from tests.fixtures import pdf_bytes


def drawing(stream_data, **attributes):
    stream = DecodedStreamObject()
    stream.set_data(stream_data)
    for name, value in attributes.items():
        stream[NameObject('/' + name)] = value
    return stream


class PdfQualityTests(unittest.TestCase):
    def test_page_quality_tracks_drawn_images_and_keeps_original_text(self):
        writer = PdfWriter()
        writer.append(PdfReader(BytesIO(pdf_bytes(['Original text', '', '', 'Caption', '', '']))))
        raster = writer._add_object(drawing(
            b'\x10', Type=NameObject('/XObject'), Subtype=NameObject('/Image'),
            Width=NumberObject(1), Height=NumberObject(1),
            ColorSpace=NameObject('/DeviceGray'), BitsPerComponent=NumberObject(8),
        ))
        form = writer._add_object(drawing(
            b'q 20 0 0 20 0 0 cm /Fi Do Q', Type=NameObject('/XObject'), Subtype=NameObject('/Form'),
            BBox=ArrayObject([NumberObject(n) for n in (0, 0, 20, 20)]),
            Resources=DictionaryObject({NameObject('/XObject'): DictionaryObject({NameObject('/Fi'): raster})}),
        ))
        # Every page lists the same images; only its actual operations differ.
        extra_operations = [b'', b'', b'/Im Do', b'/Im Do', b'/Panel Do',
                            b'BI /W 1 /H 1 /BPC 8 /CS /G ID \x10 EI']
        for page, operations in zip(writer.pages, extra_operations):
            page['/Resources'][NameObject('/XObject')] = DictionaryObject({
                NameObject('/Im'): raster, NameObject('/Panel'): form,
            })
            if operations:
                original = page.get_contents()
                data = original.get_data() if original is not None else b''
                page[NameObject('/Contents')] = writer._add_object(drawing(data + b'\n' + operations))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'graphics.pdf'
            writer.write(path)
            parsed = parse_pdf(path)

        expected = ['ready', 'no_text', 'needs_ocr', 'review', 'needs_ocr', 'needs_ocr']
        self.assertEqual(parsed.units, [
            {'kind': 'page', 'label': f'第 {n} 页', 'locator': {'page': n}, 'quality': quality}
            for n, quality in enumerate(expected, 1)
        ])
        self.assertEqual(parsed.pages, list(enumerate(['Original text', '', '', 'Caption', '', ''], 1)))

    def test_replacement_character_is_flagged_and_original_text_is_preserved(self):
        writer = PdfWriter()
        writer.append(PdfReader(BytesIO(pdf_bytes(['A19']))))
        # A valid ToUnicode map can explicitly map a glyph to the replacement character.
        cmap = b"""begincmap
1 begincodespacerange
<00> <FF>
endcodespacerange
1 beginbfchar
<41> <FFFD>
endbfchar
endcmap"""
        font = writer.pages[0]['/Resources']['/Font']['/F1']
        font[NameObject('/ToUnicode')] = writer._add_object(drawing(cmap))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'replacement.pdf'
            writer.write(path)
            parsed = parse_pdf(path)
        self.assertEqual(parsed.pages, [(1, '')])
        self.assertEqual(parsed.units[0]['preview_text'], '\ufffd19')
        self.assertEqual(parsed.units[0]['quality'], 'review')
        self.assertEqual(parsed.units[0]['reason'], 'replacement_character')

    def test_vector_drawing_is_reviewed_without_treating_an_unused_path_as_content(self):
        writer = PdfWriter()
        writer.append(PdfReader(BytesIO(pdf_bytes(['', '', '', 'Chart caption']))))
        chart = b'10 10 m 20 30 l 30 15 l S'
        operations = [chart, b'10 10 20 20 re f', b'10 10 20 20 re W n', chart]
        for page, commands in zip(writer.pages, operations):
            original = page.get_contents()
            data = original.get_data() if original is not None else b''
            page[NameObject('/Contents')] = writer._add_object(drawing(data + b'\n' + commands))
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'vector_chart.pdf'
            writer.write(path)
            parsed = parse_pdf(path)
        self.assertEqual([unit['quality'] for unit in parsed.units], ['review', 'review', 'no_text', 'ready'])
        self.assertEqual(parsed.units[0]['reason'], 'vector_only')
        self.assertEqual(parsed.pages, [(1, ''), (2, ''), (3, ''), (4, 'Chart caption')])
