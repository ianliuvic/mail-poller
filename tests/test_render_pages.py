"""Synthetic fixtures only. RENDER_OFFICE_TEST=1 runs the Linux container smoke test."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import render_pages as r


def make_pdf(path, w=300, h=200, count=1):
    # Real vector fixture with a red background, including across tile boundaries.
    refs = ' '.join(f'{3+i} 0 R' for i in range(count))
    objects = ['<< /Type /Catalog /Pages 2 0 R >>',
               f'<< /Type /Pages /Count {count} /Kids [{refs}] >>']
    objects += [(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w} {h}] '
                f'/Contents {count+3} 0 R /Resources << >> >>')] * count
    content = f'1 0 0 rg 0 0 {w} {h} re f\n'
    objects.append(f'<< /Length {len(content)} >>\nstream\n{content}endstream')
    data = '%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += f'{i} 0 obj\n{obj}\nendobj\n'
    start = len(data)
    data += f'xref\n0 {len(objects)+1}\n0000000000 65535 f \n'
    data += ''.join(f'{offset:010d} 00000 n \n' for offset in offsets)
    data += f'trailer\n<< /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'
    path.write_bytes(data.encode())


class Render(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.path = self.root / 'source $(echo x).pdf'
        self.out = self.root / 'out'

    def render(self, *args, code=0):
        p = subprocess.run([sys.executable, str(Path(r.__file__)), self.path, self.out, *args],
                           timeout=95, capture_output=True,check=False)
        self.assertEqual(p.returncode, code, p.stderr[-300:])
        return json.loads((self.out / 'manifest.json').read_text())

    def test_pages_and_wide_tiles(self):
        make_pdf(self.path, w=1400, count=2)
        result = self.render()
        self.assertTrue(result['complete'], result)
        pages = result['pages']
        self.assertEqual([p['page'] for p in pages], [1, 1, 2, 2])
        self.assertEqual(pages[0]['region'][2] - pages[1]['region'][0], r.OVERLAP)
        self.assertEqual(pages[1]['region'][2], 2800)
        for p in pages:
            self.assertEqual(p['path'], p['id'] + '.png')
            with Image.open(self.out / p['path']) as img:
                self.assertEqual(img.getpixel((5, 5))[:3], (255, 0, 0))
                self.assertEqual(img.width, p['region'][2] - p['region'][0])

    def test_zoom(self):
        make_pdf(self.path, count=2)
        result = self.render('--page', '2', '--zoom', '2')
        self.assertFalse(result['complete'])
        self.assertEqual(result['issues'], ['selected_page_only'])
        self.assertEqual(result['pages'][0]['canvas'], [1200, 800])
        self.assertEqual(result['pages'][0]['page'], 2)

    def test_dimension_limit(self):
        make_pdf(self.path, w=40000)
        self.assertIn('dimension_limit', self.render(code=2)['issues'])

    def test_refuse_symlink_and_dirty_output(self):
        self.path.symlink_to(self.root / 'missing')
        result = self.render(code=2)
        self.assertFalse(result['complete'])
        self.assertEqual(result['pages'], [])
        with self.assertRaises(ValueError):
            r.run(self.path, self.out)

    def test_limits_preserve_partial(self):
        make_pdf(self.path, count=2)
        self.out.mkdir()
        pages = []
        with patch.object(r, 'MAX_IMAGES', 1), self.assertRaisesRegex(r.Stop, 'raster_limit'):
            r._raster(self.path, self.out, pages, set(), ['One', 'Two'], 1, None)
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0]['sheet'], 'One')
        self.assertEqual(pages[0]['header_id'], pages[0]['id'])

    def test_invalid_input(self):
        self.path.write_bytes(b'%PDF-invalid')
        self.assertEqual(self.render(code=2)['pages'], [])

    def test_timeout_publishes_no_stale_tiles(self):
        make_pdf(self.path)
        with patch.object(r, 'TIMEOUT', 0):
            self.assertEqual(r.run(self.path, self.out), 2)
        manifest = self.out / 'manifest.json'
        self.assertEqual(list(self.out.iterdir()), [manifest])
        self.assertEqual(json.loads(manifest.read_text()),
                         {'pages': [], 'issues': ['timeout'], 'complete': False})

    @unittest.skipUnless(sys.platform == 'linux', 'Linux seccomp only')
    def test_worker_cannot_open_network_socket(self):
        cmd = ('import render_pages as r, socket; r._limit_resources(); '
               'socket.socket(socket.AF_UNIX).close(); socket.socket(socket.AF_INET)')
        proc = subprocess.run([sys.executable, '-c', cmd], capture_output=True, timeout=10,check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn(b'PermissionError', proc.stderr)

    def test_package_checks(self):
        for name, data, error in [
            ('../bad', b'', 'unsafe_package'), ('word/vbaProject.bin', b'', 'active_content'),
            ('word/embeddings/file', b'', 'active_content'), ('word/media/large', b'0' * 100000, 'unpack_limit'),
            ('_rels/a.rels', b'<Relationship TargetMode="External" Target="file:///fake"/>', 'external_link')]:
            with zipfile.ZipFile(self.path, 'w', zipfile.ZIP_DEFLATED) as obj:
                obj.writestr(name, data)
            with self.assertRaisesRegex(r.Stop, error):
                r._check_zip(self.path, 'docx', set())
        with zipfile.ZipFile(self.path, 'w') as obj:
            obj.writestr('[Content_Types].xml', '<Types/>')
            obj.writestr('word/document.xml', '<doc><ins/><row hidden="1"/></doc>')
        issues = set()
        r._check_zip(self.path, 'docx', issues)
        self.assertEqual(issues, {'revisions_present', 'hidden_content'})

    @unittest.skipUnless(os.environ.get('RENDER_OFFICE_TEST') == '1', 'Linux build only')
    def test_office(self):
        # Build real legacy and OOXML files using the image's own UNO installation.
        with r.office(self.root) as desktop:
            for kind, filters in [('swriter', [('docx', 'MS Word 2007 XML'), ('doc', 'MS Word 97')]),
                                  ('simpress', [('pptx', 'Impress MS PowerPoint 2007 XML'),
                                                ('ppt', 'MS PowerPoint 97')]),
                                  ('scalc', [('xlsx', 'Calc MS Excel 2007 XML'), ('xls', 'MS Excel 97')])]:
                doc = desktop.loadComponentFromURL('private:factory/' + kind, '_blank', 0, r.props(Hidden=True))
                if kind == 'swriter':
                    doc.Text.String = 'A sample'
                elif kind == 'simpress':
                    shape = doc.createInstance('com.sun.star.drawing.TextShape')
                    doc.DrawPages.getByIndex(0).add(shape)
                    shape.String = 'Slide'
                else:
                    sheet = doc.Sheets.getByIndex(0)
                    sheet.getCellRangeByName('A1').String = 'Header'
                    sheet.getCellRangeByName('Z3').String = 'Beyond print area'
                    sheet.setPrintAreas((sheet.getCellRangeByName('A1:B3').RangeAddress,))
                    doc.Sheets.insertNewByName('Second', 1)
                    doc.Sheets.getByIndex(1).getCellRangeByName('A1').String = 'Two'
                for ext, filt in filters:
                    doc.storeToURL((self.root / ('sample.' + ext)).as_uri(), r.props(FilterName=filt))
                doc.dispose()
        for ext in (*r.OFFICE, *r.OOXML):
            with self.subTest(ext=ext):
                self.path = self.root / ('sample.' + ext)
                self.out = self.root / ext
                result = self.render()
                self.assertTrue(result['pages'])
                if ext.startswith('xls'):
                    self.assertIn('Second', [p.get('sheet') for p in result['pages']])
                    self.assertGreater(result['pages'][0]['canvas'][0], r.EDGE)
