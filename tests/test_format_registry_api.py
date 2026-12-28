"""Exercise new formats through upload, original retrieval, indexing and citations."""
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
from unittest.mock import Mock
from uuid import uuid4

from fastapi.testclient import TestClient
from openpyxl import Workbook
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

from rag_app.api import create_app
from rag_app.config import ChunkingSpec
from rag_app.documents.records import Store
from rag_app.jobs import JobQueue
from rag_app.upload_intents import UploadIntents


def saved(obj, method='save', **kwargs):
    output = BytesIO()
    getattr(obj, method)(output, **kwargs)
    return output.getvalue()


def sample_epub():
    output = BytesIO()
    with ZipFile(output, "w") as book:
        book.writestr("mimetype", "application/epub+zip")
        book.writestr("META-INF/container.xml",
                      '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                      '<rootfiles><rootfile full-path="Book/main.opf"/></rootfiles></container>')
        book.writestr("Book/main.opf", '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                      '<manifest><item id="z" href="chapter.xhtml" media-type="application/xhtml+xml"/>'
                      '</manifest><spine><itemref idref="z"/></spine></package>')
        book.writestr("Book/chapter.xhtml", '<html xmlns="http://www.w3.org/1999/xhtml">'
                      '<head><style>.omitted { display: none }</style></head>'
                      '<body><p>thermofable policy</p><p class="omitted">epubsecret</p></body></html>')
    return output.getvalue()


class FormatRegistryApiTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.client = self.enterContext(TestClient(create_app(Path(root), generation_enabled=False)))

    def upload(self, name, raw):
        response = self.client.post('/documents', files={'file': (name, raw, 'application/octet-stream')})
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    def source(self, ident, n):
        response = self.client.get(f'/documents/{ident}/pages/{n}')
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_long_lines_keep_source_coordinates_across_reader_and_index_boundaries(self):
        for ext in ('txt', 'md'):
            header = '首行\n\n' + ('```log\n' if ext == 'md' else '')
            footer = '\n```' if ext == 'md' else ''
            line = '读' * 637 + 'PF-921' + '行' * 254 + 'CK703' + '文' * 700
            raw = (header + line + footer).encode()
            ident = self.upload('log.' + ext, raw)['document_id']
            self.client.post(f'/documents/{ident}/index', json={}).raise_for_status()
            for term in ('PF-921', 'CK703'):
                with self.subTest(ext=ext, term=term):
                    matches = self.client.get(f'/library/{ident}/find', params={'q': term}).json()['items']
                    self.assertEqual(len(matches), 1)
                    hit = matches[0]
                    self.assertEqual(hit['start_offset'], line.index(term))
                    source = self.source(ident, hit['page_number'])
                    self.assertEqual(source['text'], line)
                    locator = source['source_unit']['locator']
                    self.assertEqual(locator['start_line'], 1 + header.count('\n'))
                    self.assertEqual(locator['start_column'], 1)
                    answer = self.client.post('/search', json={'question': term, 'document_ids': [ident]}).json()
                    self.assertIn(term, answer['citations'][0]['quote'])
                    self.assertEqual(answer['citations'][0]['page_number'], hit['page_number'])
            self.assertEqual(self.client.get(f'/documents/{ident}/file').content, raw)

    def test_new_document_formats_are_searchable_with_source_native_locations(self):
        presentation = Presentation()
        presentation.slides.add_slide(presentation.slide_layouts[6])
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        box = slide.shapes.add_textbox(0, 0, Inches(4), Inches(1))
        box.text = 'slidefable policy'
        book = Workbook()
        sheet = book.active
        sheet.title = '2025 readings'
        sheet.append(['Station', '2024 Temperature (C)', '2025 Temperature (C)'])
        sheet.append(['sheetfable', 19, 23])
        sheet.append(['formulahidden', '=50+1', '=10+1'])
        data = [
            ('memo.TXT', b'Introduction\n\nplainfable policy\n', 'plainfable', 'start_line', 3),
            ('notes.md', b'# Safety\n\nmarkdownfable policy\n', 'markdownfable', 'start_line', 3),
            ('notes.markdown', b'longaliasfable policy', 'longaliasfable', 'start_line', 1),
            ('temp.csv', b'Station,Temperature C\n"csvfable\nnorth",24\n', 'csvfable', 'range', 'B2'),
            ('temp.tsv', b'Station\tTemperature C\ntsvfable\t28\n', 'tsvfable', 'range', 'B2'),
            ('deck.pptx', saved(presentation), 'slidefable', 'unit', 2),
            ('reading.xlsx', saved(book), 'sheetfable', 'sheet', '2025 readings'),
            ('book.epub', sample_epub(), 'thermofable', 'resource', 'Book/chapter.xhtml'),
        ]
        for name, raw, token, locator_key, expected in data:
            with self.subTest(name=name):
                doc = self.upload(name, raw)
                ident = doc['document_id']
                self.assertEqual(doc['status'], 'parsed', doc)
                built = self.client.post(f'/documents/{ident}/index', json={})
                self.assertEqual(built.status_code, 200, built.text)
                found = self.client.post('/search', json={'question': token + (' 2025' if name.endswith('.xlsx') else ''), 'document_ids': [ident]})
                self.assertEqual(found.status_code, 200, found.text)
                cite = found.json()['citations'][0]
                p = self.source(ident, cite['page_number'])
                self.assertEqual(cite['section'], p['source_unit']['label'])
                self.assertEqual(p['source_unit']['locator'][locator_key], expected)
                self.assertIn(token, cite['quote'].lower())
                self.assertIn(cite['quote'], p['text'])
                self.assertNotIn('epubsecret', doc.get('text') or '')
                original = self.client.get(f'/documents/{ident}/file')
                self.assertEqual((original.status_code, original.content), (200, raw))
                self.assertTrue(original.headers['Content-Disposition'].startswith('attachment'))
                if name.endswith('.csv'):
                    self.assertEqual((p['source_unit']['locator']['line_start'],
                                      p['source_unit']['locator']['line_end']), (2, 3))
                if name.endswith('.xlsx'):
                    self.assertEqual(p['source_unit']['locator']['range'], 'C2')
                    self.assertIn('2025 Temperature (C)', p['text'])
                    self.assertIn('23', p['text'])
                    self.assertNotIn('=50+1', p['text'])
                    self.assertNotIn('formulahidden', p['text'])

    def test_separated_tables_use_their_own_headers_units_and_original_coordinates(self):
        rows = [('Station', 'Pressure', 'Unit'), ('ridge', '37', 'kPa'), (),
                ('Station', 'Temperature', 'Unit'), ('ridge', '37', 'Celsius')]
        book = Workbook()
        sheet = book.active
        sheet.title = 'Readings'
        for row in rows:
            sheet.append(row)
        for ext, raw in [('xlsx', saved(book))] + [
            (ext, '\n'.join(delimiter.join(row) for row in rows).encode())
            for ext, delimiter in [('csv', ','), ('tsv', '\t')]
        ]:
            with self.subTest(ext=ext):
                ident = self.upload('measure.' + ext, raw)['document_id']
                index = self.client.post(f'/documents/{ident}/index', json={})
                self.assertEqual(index.status_code, 200, index.text)
                for question, cell, heading, unit, other in [
                    ('ridge pressure', 'B2', 'Pressure', 'kPa', 'Celsius'),
                    ('ridge temperature', 'B5', 'Temperature', 'Celsius', 'kPa'),
                ]:
                    reply = self.client.post('/search', json={'question': question, 'document_ids': [ident]})
                    self.assertEqual(reply.status_code, 200, reply.text)
                    hits = reply.json()['citations']
                    matches = []
                    for hit in hits:
                        source = self.source(ident, hit['page_number'])
                        loc = source['source_unit']['locator']
                        if loc['range'] == cell:
                            self.assertIn(hit['quote'], source['text'])
                            self.assertIn(heading, hit['quote'])
                            self.assertIn(unit, hit['quote'])
                            self.assertIn('37', hit['quote'])
                            self.assertNotIn(other, hit['quote'])
                            if ext == 'xlsx':
                                self.assertEqual(loc['sheet'], 'Readings')
                            else:
                                self.assertEqual((loc['header_line'], loc['line_end']),
                                                 (1, 2) if cell == 'B2' else (4, 5))
                            matches.append(hit)
                    self.assertTrue(matches, (cell, hits))
                self.assertEqual(self.client.get(f'/documents/{ident}/file').content, raw)

    def test_unlabelled_rows_after_a_separator_do_not_inherit_a_header(self):
        raw = b'Station,Pressure\nridge,37\n\norphanmarker,99\n'
        doc = self.upload('orphan.csv', raw)
        self.assertEqual(doc['status'], 'parsed')
        ident = doc['document_id']
        sources = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
        self.assertTrue(any('ridge' in s['text'] for s in sources))
        self.assertFalse(any('orphanmarker' in s['text'] for s in sources))
        self.assertTrue(any(s['source_unit']['quality'] == 'review'
                            and s['source_unit']['locator']['range'] == 'A4:B4' for s in sources))

    def test_delimited_regions_keep_physical_lines_and_local_widths(self):
        raw = (b'Station,Speed\nalpha,42\n\n,,\n'
               b'Station,Mass,Unit\n"ridge\nnorth",37,kg\n')
        doc = self.upload('local-widths.csv', raw)
        ident = doc['document_id']
        sources = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
        target = next(s for s in sources if s['source_unit']['locator']['range'] == 'B6')
        loc = target['source_unit']['locator']
        self.assertEqual((loc['header_line'], loc['line_start'], loc['line_end']), (5, 6, 7))
        self.assertIn('Mass\tUnit', target['text'])
        self.assertIn('37\tkg', target['text'])
        self.assertNotIn('Speed', target['text'])

    def test_first_region_keeps_verified_measure_beside_unlabelled_column(self):
        rows = [('Sample', 'Amount', ''), ('Alpha', '37', '99')]
        book = Workbook()
        for row in rows:
            book.active.append(row)
        inputs = [('xlsx', saved(book))]
        for ext, delimiter in [('csv', ','), ('tsv', '\t')]:
            inputs.append((ext, ('\n'.join(delimiter.join(r) for r in rows) + '\n').encode()))
        for ext, raw in inputs:
            with self.subTest(ext=ext):
                doc = self.upload('one.' + ext, raw)
                self.assertEqual(doc['status'], 'parsed')
                ident = doc['document_id']
                pages = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
                self.assertEqual({p['source_unit']['locator']['range'] for p in pages if p['text']}, {'B2'})
                self.assertTrue(any(p['source_unit']['quality'] == 'review'
                                    and p['source_unit']['locator']['range'] == 'C2' for p in pages))
                self.assertEqual(self.client.post(f'/documents/{ident}/index', json={}).status_code, 200)
                hit = self.client.post('/search', json={'question': 'Alpha', 'document_ids': [ident]}).json()['citations'][0]
                self.assertEqual(pages[hit['page_number'] - 1]['source_unit']['locator']['range'], 'B2')
                self.assertEqual(hit['quote'], 'Sample\tAmount\nAlpha\t37')
                hidden = self.client.post('/search', json={'question': '99', 'document_ids': [ident]})
                self.assertEqual(hidden.json()['citations'], [])

    def test_row_keys_and_units_cannot_supply_an_independent_measure(self):
        for raw in [b'Unit,Amount\nkg,37', b'Sample,Amount\nN/A,37',
                    b'Sample,Amount,Unit\nAlpha,37,N/A']:
            with self.subTest(raw=raw):
                self.assertEqual(self.upload('missing.csv', raw)['status'], 'needs_review')
        doc = self.upload('unit.csv', b'Sample,Amount,Unit\nAlpha,37,kg')
        pages = [self.source(doc['document_id'], n) for n in range(1, doc['summary']['page_count'] + 1)]
        self.assertEqual([p['source_unit']['locator']['range'] for p in pages if p['text']], ['B2'])
        self.assertTrue(any('Alpha\t37\tkg' in p['text'] for p in pages))

    def test_later_regions_require_confirmed_row_heading_and_visible_measure_headers(self):
        rows = [
            ('Sample', 'Amount'), ('Alpha', '37'), (),
            ('Beta', 'N/A'), ('spuriousone', '42'), (),
            ('Beta', 'Free form note'), ('spurioustwo', '43'), (),
            ('Sample', 'missing'), ('spuriousthree', '44'), (),
            ('Sample', 'N/A'), ('spuriousfour', '45'), (),
            ('Sample', ''), ('spuriousfive', '46'), (),
            ('Sample', '\u200b'), ('spurioussix', '47'), (),
            ('Sample', 'Mass'), ('retained', '48'),
        ]
        book = Workbook()
        for row in rows:
            book.active.append(row)
        inputs = [('xlsx', saved(book))]
        for ext, delimiter in [('csv', ','), ('tsv', '\t')]:
            inputs.append((ext, '\n'.join(delimiter.join(r) for r in rows).encode()))
        for ext, raw in inputs:
            with self.subTest(ext=ext):
                doc = self.upload('regions.' + ext, raw)
                ident = doc['document_id']
                pages = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
                self.assertEqual({p['source_unit']['locator']['range'] for p in pages if p['text']},
                                 {'B2', 'B23'})
                for first in (4, 7, 10, 13, 16, 19):
                    extent = f'A{first}:B{first + 1}'
                    preview = next(p for p in pages if p['source_unit']['locator']['range'] == extent
                                   and p['source_unit'].get('preview_text'))
                    self.assertEqual((preview['text'], preview['source_unit']['quality']), ('', 'review'))
                    self.assertIn('spurious', preview['source_unit']['preview_text'])
                self.assertEqual(self.client.post(f'/documents/{ident}/index', json={}).status_code, 200)
                bad = self.client.post('/search', json={'question': 'spurioustwo', 'document_ids': [ident]})
                self.assertEqual(bad.json()['citations'], [])

    def test_leading_blank_lines_and_single_row_caption_cannot_supply_a_table_anchor(self):
        raw = (b'\nTitle,Annual\n\nStation,Pressure\nalpha,37\n\n'
               b'Title,Note\nspurious,42\n\nStation,Mass\nridge,12\n\n')
        doc = self.upload('caption.csv', raw)
        pages = [self.source(doc['document_id'], n) for n in range(1, doc['summary']['page_count'] + 1)]
        self.assertEqual({p['source_unit']['locator']['range'] for p in pages if p['text']}, {'B5', 'B11'})
        self.assertTrue(any(p['source_unit'].get('preview_text') == 'Title\tAnnual' for p in pages))

    def test_first_multirow_region_without_cell_evidence_cannot_authorize_a_later_region(self):
        raw = b'Sample,Amount\nalpha,missing\n\nSample,Price\nspurious,42'
        doc = self.upload('unconfirmed.csv', raw)
        self.assertEqual(doc['status'], 'needs_review')
        ident = doc['document_id']
        self.assertEqual(self.client.post(f'/documents/{ident}/index', json={}).status_code, 409)
        pages = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
        self.assertTrue(any('spurious' in p['source_unit'].get('preview_text', '') for p in pages))

    def test_formula_only_row_cannot_start_a_new_table(self):
        book = Workbook()
        for row in [('Site', 'Pressure'), ('ridge', 37), ('=1', '=2'),
                    ('Site', 'Mass'), ('orphanmarker', 99)]:
            book.active.append(row)
        doc = self.upload('uncertain.xlsx', saved(book))
        ident = doc['document_id']
        sources = [self.source(ident, n) for n in range(1, doc['summary']['page_count'] + 1)]
        self.assertTrue(any('Pressure' in s['text'] and '37' in s['text'] for s in sources))
        self.assertFalse(any('orphanmarker' in s['text'] for s in sources))
        formula_cells = {s['source_unit']['locator']['range'] for s in sources
                         if s['source_unit'].get('reason') == 'formula'}
        self.assertEqual(formula_cells, {'A3', 'B3'})

    def test_review_only_unlabelled_spreadsheet_keeps_preview_and_never_indexes(self):
        doc = self.upload('ambiguous.csv', b'north,123\nsouth,456\n')
        ident = doc['document_id']
        self.assertEqual(doc['status'], 'needs_review')
        page = self.source(ident, 1)
        self.assertEqual(page['text'], '')
        self.assertIn('123', page['source_unit']['preview_text'])
        self.assertFalse(doc['queryable'])
        self.assertEqual(self.client.post(f'/documents/{ident}/index', json={}).status_code, 409)

    def test_images_are_reviewable_originals_not_fake_text(self):
        for suffix, kind in [('png', 'PNG'), ('jpg', 'JPEG'), ('jpeg', 'JPEG')]:
            with self.subTest(suffix=suffix), Image.new('RGB', (20, 15)) as photo:
                raw = saved(photo, format=kind)
                doc = self.upload('board.' + suffix, raw)
                ident = doc['document_id']
                p = self.source(ident, 1)
                self.assertEqual((doc['status'], p['text'], p['source_unit']['quality']),
                                 ('needs_review', '', 'needs_ocr'))
                self.assertEqual(p['source_unit']['locator']['width'], 20)
                self.assertEqual(self.client.get(f'/documents/{ident}/file').content, raw)

    def test_accepted_suffixes_and_rejected_content_use_same_contract(self):
        upload = self.client.get('/health').json()['formats']
        self.assertEqual(set(upload), {'.pdf', '.docx', '.txt', '.md', '.markdown', '.pptx',
                                      '.xlsx', '.csv', '.tsv', '.epub', '.png', '.jpg', '.jpeg'})
        for name, raw in [('wrong.xlsx', b'not a workbook'), ('wrong.png', b'not an image'),
                          ('wrong.txt', b'\x00a')]:
            with self.subTest(name=name):
                bad = self.client.post('/documents', files={'file': (name, raw)})
                self.assertEqual(bad.status_code, 422, bad.text)
        disallowed = self.client.post('/documents', files={'file': ('no.exe', b'hi')})
        self.assertEqual(disallowed.status_code, 415, disallowed.text)

    def test_small_chunks_do_not_publish_a_table_without_its_header(self):
        self.client.app.state.store.chunking = ChunkingSpec(size=12, overlap=0)
        doc = self.upload('readings.csv', b'Station,2025 Temperature (C)\nstationlong,24\n')
        ident = doc['document_id']
        result = self.client.post(f'/documents/{ident}/index', json={})
        self.assertEqual(result.status_code, 422, result.text)
        self.assertEqual(result.json()['error']['code'], 'TABLE_CHUNK_TOO_SMALL')
        self.assertFalse(self.client.get(f'/documents/{ident}').json()['queryable'])

    def test_durable_image_upload_stays_review_only_and_deletion_removes_alias_original(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(root))
        store.initialize()
        queue = JobQueue(Path(root))
        queue.initialize()
        notify = Mock()
        intents = UploadIntents(store, enabled=True, queue=queue, notify=notify)
        intents.initialize()
        with Image.new('RGB', (20, 15)) as photo:
            raw = saved(photo, format='JPEG')
        receipt = intents.ingest(raw, 'scan.jpeg', None, 'v1', uuid4().hex)
        self.assertEqual((receipt['state'], receipt['job']), ('needs_review', None))
        notify.assert_not_called()
        ident = receipt['document_id']
        original = store.originals / (ident + '.jpeg')
        self.assertEqual(original.read_bytes(), raw)
        store.delete(ident, lambda *_: None)
        self.assertFalse(original.exists())
