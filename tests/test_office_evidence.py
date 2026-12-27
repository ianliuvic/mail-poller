import tempfile
import unittest
import zipfile
from decimal import Decimal, localcontext
from pathlib import Path
from unittest.mock import patch

import office_evidence as oe


def links(*rows):
    return '<Relationships>' + ''.join(
        f'<Relationship Id="r{i}" Type="urn:example/{kind}" Target="{path}"/>'
        for i, (kind, path) in enumerate(rows)) + '</Relationships>'


DOC = 'word/document.xml'
REL = 'word/_rels/document.xml.rels'
BOOK = 'xl/workbook.xml'
SHEET = 'xl/worksheets/z.xml'


def workbook():
    return {
        BOOK: '<workbook xmlns:r="urn:r"><sheets><sheet name="Hidden" state="hidden" r:id="r0"/>'
              '</sheets><definedName name="_xlnm.Print_Area">Hidden!A2</definedName></workbook>',
        'xl/_rels/workbook.xml.rels': links(('worksheet', '/xl/worksheets/z.xml')),
        SHEET: '<worksheet/>',
        'xl/worksheets/_rels/z.xml.rels': links(('comments', '../comments1.xml'),
                                               ('threadedComment', '../threadedComments/threadedComment1.xml')),
        'xl/comments1.xml': '<comments><commentList><comment ref="C3"><text><r><t>one </t></r>'
                            '<r><t>two</t></r></text></comment></commentList></comments>',
        'xl/threadedComments/threadedComment1.xml': '<ThreadedComments><threadedComment ref="B5" id="a">'
            '<text>Hello</text></threadedComment><threadedComment ref="B5" id="b" parentId="a">'
            '<text>Answer</text></threadedComment></ThreadedComments>',
    }


class Office(unittest.TestCase):
    def package(self, parts, suffix='.docx'):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / ('sample' + suffix)
            with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
                for name, text in parts.items():
                    z.writestr(name, text)
            return oe.office_supplement(path)

    def test_sheet_mapping_rich_text_thread_and_formula(self):
        parts = workbook()
        out = self.package(parts, '.xlsx')
        self.assertFalse(out['has_formulas'])
        self.assertEqual(out['issues'], [])
        rows = out['annotations']
        self.assertEqual([r['text'] for r in rows], ['one two', 'Hello', 'Answer'])
        self.assertIn('Hidden!C3', rows[0]['location'])
        self.assertIn('Hidden!B5', rows[2]['location'])
        self.assertIn('parent=a', rows[2]['location'])
        parts[SHEET] = '<worksheet><c><f>WEBSERVICE("https://invalid.example")</f></c></worksheet>'
        out = self.package(parts, '.xlsx')
        self.assertTrue(out['has_formulas'])
        self.assertNotIn('WEBSERVICE', str(out))

    def test_word_anchors_replies_and_revisions(self):
        parts = {DOC: '<document xmlns:w="urn:w"><p/><p><commentRangeStart w:id="7"/>'
                      '<del w:id="1"><delText>21</delText></del><ins w:id="2"><t>23</t></ins>'
                      '</p><p><commentRangeEnd w:id="7"/></p></document>',
                 REL: links(('comments', 'comments.xml'), ('commentsExtended', 'commentsExtended.xml')),
                 'word/comments.xml': '<comments><comment id="7"><p paraId="A"><t>Original</t>'
                    '<del><delText>old</delText></del></p></comment>'
                    '<comment id="8"><p paraId="B"><t>Reply</t></p></comment></comments>',
                 'word/commentsExtended.xml': '<commentsEx><commentEx paraId="B" paraIdParent="A"/></commentsEx>'}
        out = self.package(parts)
        self.assertEqual(out['issues'], [])
        rows = out['annotations']
        self.assertEqual([r['text'] for r in rows], ['21', '23', 'Original', 'old', 'Reply'])
        self.assertIn('p2 to word/document.xml p3', rows[-1]['location'])
        self.assertIn('parent=7', rows[-1]['location'])
        self.assertEqual(len({r['id'] for r in rows}), 5)

    def test_partial_revision_log(self):
        parts = workbook()
        parts['xl/revisions/revisionLog1.xml'] = '<revisions><rcc rId="1"><oc/><nc/></rcc></revisions>'
        out = self.package(parts, '.xlsx')
        self.assertIn('excel_revision_partial', out['issues'])
        self.assertTrue(out['annotations'][-1]['id'].startswith('revision:'))

    def test_invalid_and_legacy(self):
        self.assertEqual(self.package({}, '.xls')['issues'], ['unsupported_format'])
        self.assertEqual(self.package({}, '.doc')['issues'], ['unsupported_format'])
        self.assertIn('invalid_package', self.package({DOC: '<broken>'})['issues'])
        self.assertIn('missing_comment', self.package({DOC: '<document><p><commentReference id="1"/>'
                                                      '</p></document>'})['issues'])
        orphan = {DOC: '<document/>', 'word/comments.xml': '<comments/>'}
        self.assertIn('unmapped_comment_part', self.package(orphan)['issues'])

    def test_paths_and_external_targets(self):
        for key in ('../x', '/x', 'a\\b', 'C:/x', '%2e%2e/x'):
            self.assertIn('unsafe_path', self.package({key: 'x'})['issues'])
        for target in ('../../x', 'file:///x', 'https://invalid.example', '//server/x'):
            parts = {DOC: '<document/>', REL: links(('comments', target))}
            self.assertIn('unsafe_relationship', self.package(parts)['issues'])
        parts = {DOC: '<document/>', REL: '<Relationships><Relationship TargetMode="External" '
                 'Target="https://invalid.example"/></Relationships>', 'word/vbaProject.bin': 'not code'}
        self.assertCountEqual(self.package(parts)['issues'], ['external_ignored', 'macro_ignored'])

    def test_entities_and_limits(self):
        xml = '<!DOCTYPE document [<!ENTITY e SYSTEM "file:///invalid">]><document>&e;</document>'
        for raw in (xml, xml.encode('utf-16')):
            self.assertIn('unsafe_xml', self.package({DOC: raw})['issues'])
        deep = '<document>' + '<p>' * 100 + '</p>' * 100 + '</document>'
        self.assertIn('xml_limit', self.package({DOC: deep})['issues'])
        with patch.object(oe, 'MAX_PART', 128):
            self.assertIn('xml_limit', self.package({DOC: 'A' * 4096})['issues'])
        with patch.object(oe, 'MAX_ENTRIES', 1):
            self.assertIn('zip_limit', self.package(workbook(), '.xlsx')['issues'])
        with patch.object(oe, 'MAX_ITEMS', 1):
            out = self.package(workbook(), '.xlsx')
            self.assertIn('annotation_limit', out['issues'])
            self.assertEqual(len(out['annotations']), 1)


class Numbers(unittest.TestCase):
    row = {'source_id': 'file:1!B3', 'qty': 3, 'unit_price': '0.10', 'amount': Decimal('0.30'), 'sizes': {'S': 1, 'M': '2'}}  # noqa: RUF012

    def test_exact_independent_context(self):
        with localcontext() as ctx:
            ctx.prec = 2
            self.assertEqual(oe.check_numbers([self.row, dict(self.row, unit_price='12.345', amount='37.035')]), [])

    def test_both_discrepancies_no_correction(self):
        row = dict(self.row, qty=4)
        out = oe.check_numbers([self.row, row])
        self.assertEqual({i['code'] for i in out}, {'amount_mismatch', 'quantity_mismatch'})
        self.assertEqual({i['expected'] for i in out}, {'0.40', '3'})
        self.assertTrue(all(i['source_id'] == row['source_id'] and i['row'] == 1 for i in out))
        self.assertEqual(row['qty'], 4)

    def test_bad_numbers_not_coerced(self):
        for value in (True, 0.1, 'NaN', '1e99', Decimal('Infinity'), '1,300', '3 USD', '1.000000001'):
            out = oe.check_numbers([dict(self.row, unit_price=value)])
            self.assertEqual([i['code'] for i in out], ['invalid_number'])
        out = oe.check_numbers([dict(self.row, sizes={'S': '1.5', 'M': -1}, amount=None), {}])
        self.assertTrue({'invalid_quantity', 'missing', 'invalid_source', 'missing_sizes'} <= {i['code'] for i in out})
