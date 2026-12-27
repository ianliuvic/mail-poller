"""Bounded OOXML evidence inventory and exact checks of extracted line items."""

import io
import posixpath
import re
import struct
import zipfile
import zlib
from decimal import Context, Decimal, localcontext
from pathlib import Path
from xml.etree import ElementTree as ET

MiB = 1 << 20
MAX_INPUT = 16 * MiB
MAX_PART = 8 * MiB
MAX_XML = 24 * MiB
MAX_ENTRIES = 2048
MAX_NODES = 300000
MAX_DEPTH = 96
MAX_ITEMS = 1000


class _Stop(Exception):
    pass


def _check(condition, issue='invalid_structure'):
    if not condition:
        raise _Stop(issue)


def _name(tag):
    return tag.rsplit('}', 1)[-1]


def _attr(node, key):
    return next((v for k, v in node.items() if _name(k) == key), '')


def _entries(raw):
    # Bound central-directory allocation *before* ZipFile constructs ZipInfo objects.
    end = raw.rfind(b'PK\x05\x06', max(0, len(raw) - 65557))
    _check(end >= 0 and end + 22 <= len(raw), 'invalid_zip')
    disk, start, n, total, size, offset, comment = struct.unpack_from('<4H2IH', raw, end + 4)
    _check(not disk and not start and n == total and offset + size == end
           and end + 22 + comment == len(raw), 'unsupported_zip')
    _check(raw[end-20:end-16] != b'PK\x06\x07', 'unsupported_zip64')
    _check(total <= MAX_ENTRIES and size <= MiB, 'zip_limit')
    for _ in range(total):
        _check(offset + 46 <= end and raw[offset:offset+4] == b'PK\x01\x02', 'invalid_zip')
        offset += 46 + sum(struct.unpack_from('<3H', raw, offset + 28))
    _check(offset == end, 'invalid_zip')


class _Tree(ET.TreeBuilder):
    def __init__(self, package):
        super().__init__()
        self.package = package
        self.depth = 0

    def doctype(self, *args):
        raise _Stop('unsafe_xml')

    def start_ns(self, prefix, uri):
        _check(len(uri) <= 512, 'xml_limit')

    def start(self, tag, attrs):
        self.depth += 1
        self.package.nodes += 1
        self.package.expanded += len(tag) + sum(map(len, attrs))
        _check(self.depth <= MAX_DEPTH and self.package.nodes <= MAX_NODES
               and self.package.expanded <= 32 * MiB
               and len(attrs) <= 128 and len(tag) <= 512
               and all(len(k) <= 512 for k in attrs), 'xml_limit')
        return super().start(tag, attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag)


class _Package:
    def __init__(self, archive, result):
        self.archive = archive
        self.result = result
        self.nodes = self.used = self.output = self.expanded = 0
        self.read = set()
        self.rel_count = 0
        self.names = set()
        folded = set()
        total = 0
        for info in archive.infolist():
            path = info.filename
            _check(path == info.orig_filename and len(path) <= 512 and not re.search(r'[\\:%]', path)
                   and all(p not in ('', '.', '..') for p in path.rstrip('/').split('/')), 'unsafe_path')
            _check(path.casefold() not in folded, 'duplicate_part')
            folded.add(path.casefold())
            _check(not info.flag_bits & 1, 'encrypted')
            _check(info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED), 'compression')
            total += info.file_size
            _check(total <= 96 * MiB, 'zip_limit')
            self.names.add(path)
            if 'vbaproject' in path.lower():
                self.issue('macro_ignored')

    def issue(self, code):
        if code not in self.result['issues']:
            self.result['issues'].append(code)

    def xml(self, path):
        _check(path in self.names, 'missing_part')
        _check(path not in self.read, 'repeated_part')
        self.read.add(path)
        size = self.archive.getinfo(path).file_size
        self.used += size
        _check(size <= MAX_PART and self.used <= MAX_XML, 'xml_limit')
        raw = self.archive.read(path)
        _check(len(raw) == size and b'\x00' not in raw and b'<!DOCTYPE' not in raw
               and b'<!ENTITY' not in raw, 'unsafe_xml')
        parser = ET.XMLParser(target=_Tree(self), encoding='utf-8')
        root = ET.fromstring(raw, parser=parser)
        for node in root.iter():
            if (_name(node.tag) in ('f', 'oMath', 'formula', 'formula1', 'formula2', 'calculatedColumnFormula',
                                    'totalsRowFormula', 'instrText', 'fldSimple') or
                    (_name(node.tag) == 'definedName' and node.get('name') not in
                     ('_xlnm.Print_Area', '_xlnm.Print_Titles', '_xlnm._FilterDatabase'))):
                self.result['has_formulas'] = True
        return root

    def links(self, part):
        folder, base = posixpath.split(part)
        rels = posixpath.join(folder, '_rels', base + '.rels')
        result = {}
        if rels in self.names:
            for rel in self.xml(rels):
                self.rel_count += 1
                _check(self.rel_count <= 10000, 'relationship_limit')
                key, target = rel.get('Id'), rel.get('Target', '')
                kind = rel.get('Type', '').split('/')[-1].lower()
                if rel.get('TargetMode', 'Internal') != 'Internal':
                    self.issue('external_ignored')
                    continue
                _check(key and len(key) <= 512 and key not in result and target and len(target) <= 512
                       and not re.search(r'[\\:%?#]', target) and not target.startswith('//'), 'unsafe_relationship')
                path = posixpath.normpath(posixpath.join(folder, target) if not target.startswith('/') else target[1:])
                _check(path != '..' and not path.startswith('../'), 'unsafe_relationship')
                result[key] = (kind, path)
        return result

    def add(self, kind, location, text):
        items = self.result['annotations']
        self.output += len(text) + len(location)
        _check(len(items) < MAX_ITEMS and self.output <= 256000 and len(text) <= 32000
               and len(location) <= 2048, 'annotation_limit')
        if not text.strip():
            self.issue('nontext_annotation')
        items.append({'id': f'{kind}:{len(items)+1}', 'location': location, 'text': text})


def _excel(pkg):
    book = 'xl/workbook.xml'
    links = pkg.links(book)
    root = pkg.xml(book)
    _check(_name(root.tag) == 'workbook')
    sheets = [s for s in root.iter() if _name(s.tag) == 'sheet']
    _check(sheets, 'missing_sheet')
    for sheet in sheets:
        name = sheet.get('name', '')
        _check(len(name) <= 256, 'invalid_sheet_name')
        kind, part = links.get(_attr(sheet, 'id'), ('', ''))
        if kind != 'worksheet' or part not in pkg.names or not name:
            pkg.issue('unmapped_sheet')
            continue
        _check(_name(pkg.xml(part).tag) == 'worksheet')
        for typ, target in pkg.links(part).values():
            if typ not in ('comments', 'threadedcomment', 'threadedcomments'):
                continue
            comments = pkg.xml(target)
            _check(_name(comments.tag).lower() in ('comments', 'threadedcomments'), 'unknown_comments')
            for node in comments.iter():
                tag = _name(node.tag)
                if tag not in ('comment', 'threadedComment'):
                    continue
                cell = node.get('ref', '')
                ref = re.fullmatch('([A-Z]{1,3})([1-9][0-9]{0,6})', cell)
                if (not ref or int(ref[2]) > 1048576 or
                        (len(ref[1]) == 3 and ref[1] > 'XFD')):
                    pkg.issue('invalid_cell')
                location = f'{name}!{cell} ({part})'
                if tag == 'threadedComment':
                    location += ' id=' + node.get('id', '') + ' parent=' + node.get('parentId', '')
                text = ''.join(t.text or '' for t in node.iter() if _name(t.tag) == 't'
                               or (_name(t.tag) == 'text' and not len(t)))
                pkg.add(tag, location, text)
    for part in sorted(pkg.names - pkg.read):
        if part.startswith('xl/tables/') and part.endswith('.xml'):
            pkg.xml(part)
        elif part.startswith('xl/revisions/') and part.endswith('.xml'):
            pkg.issue('excel_revision_partial')
            root = pkg.xml(part)
            if _name(root.tag) == 'revisions':
                for rev in root:
                    # Preserve the original change structure (old/new cells etc.) as inert text.
                    pkg.add('revision', f'{part} {_name(rev.tag)} rId={rev.get("rId", "")}',
                            ET.tostring(rev, encoding='unicode'))
        elif part.startswith('xl/threadedComments/'):
            pkg.issue('unmapped_comment_part')


_CHANGES = {'ins', 'del', 'moveFrom', 'moveTo', 'cellIns', 'cellDel', 'cellMerge',
            'conflictIns', 'conflictDel', 'numberingChange'}


def _change(tag):
    return tag in _CHANGES or tag.endswith('PrChange') or tag == 'tblGridChange'


def _word_text(node):
    # Never fold a nested insertion/deletion into the surrounding comment.
    for child in node:
        tag = _name(child.tag)
        if _change(tag):
            continue
        if tag in ('t', 'delText', 'instrText', 'delInstrText'):
            yield child.text or ''
        elif tag in ('br', 'cr'):
            yield '\n'
        elif tag == 'tab':
            yield '\t'
        else:
            yield from _word_text(child)
            if tag == 'p':
                yield '\n'


def _word(pkg):
    main = 'word/document.xml'
    links = pkg.links(main)
    anchors, parents, comments, para_ids = {}, {}, {}, {}
    stories = [main] + [p for k, p in links.values() if k in ('header', 'footer', 'footnotes', 'endnotes')]
    for part in dict.fromkeys(stories):
        root = pkg.xml(part)
        if part == main:
            _check(_name(root.tag) == 'document')
        paragraph = 0
        for node in root.iter():
            tag = _name(node.tag)
            if tag == 'p':
                paragraph += 1
            elif tag in ('commentRangeStart', 'commentRangeEnd', 'commentReference'):
                cid = _attr(node, 'id')
                _check(len(anchors) <= MAX_ITEMS, 'annotation_limit')
                loc = f'{part} p{paragraph}'
                span = anchors.setdefault(cid, [loc, loc])
                if tag == 'commentRangeEnd':
                    span[1] = loc
                if not paragraph:
                    pkg.issue('unknown_anchor')
            elif _change(tag):
                pkg.add('revision', f'{part} p{paragraph} {tag} id={_attr(node, "id")}',
                        ''.join(_word_text(node)).rstrip('\n'))
            elif tag.startswith(('customXmlIns', 'customXmlDel', 'customXmlMove', 'moveFromRange', 'moveToRange')):
                pkg.issue('revision_ranges_partial')
    for kind, part in links.values():
        if kind == 'commentsextended':
            for ex in pkg.xml(part):
                if _attr(ex, 'paraIdParent'):
                    parents[_attr(ex, 'paraId')] = _attr(ex, 'paraIdParent')
        elif kind == 'comments':
            root = pkg.xml(part)
            _check(_name(root.tag) == 'comments', 'unknown_comments')
            for node in root:
                cid = _attr(node, 'id')
                _check(cid and cid not in comments and _name(node.tag) == 'comment', 'invalid_comment')
                comments[cid] = node
                _check(len(comments) <= MAX_ITEMS, 'annotation_limit')
                for p in node.iter():
                    if _name(p.tag) == 'p' and _attr(p, 'paraId'):
                        para_ids[_attr(p, 'paraId')] = cid
    if anchors.keys() - comments.keys():
        pkg.issue('missing_comment')
    replies = {para_ids[k]: para_ids.get(v) for k, v in parents.items() if k in para_ids}
    if len(replies) != len(parents) or None in replies.values():
        pkg.issue('unknown_parent')
    for cid, node in comments.items():
        anchor = cid
        for _ in range(MAX_DEPTH):
            if anchor in anchors or anchor not in replies:
                break
            anchor = replies[anchor]
        span = anchors.get(anchor)
        if not span:
            pkg.issue('unknown_anchor')
        location = (' to '.join(dict.fromkeys(span)) if span else 'unanchored') + f' comment={cid}'
        if cid in replies:
            location += f' parent={replies[cid]}'
        pkg.add('comment', location, ''.join(_word_text(node)).rstrip('\n'))
        for rev in node.iter():
            if _change(_name(rev.tag)):
                pkg.add('revision', location + ' ' + _name(rev.tag), ''.join(_word_text(rev)).rstrip('\n'))


def office_supplement(path):
    """Read one local, staged .xlsx/.docx. Any issue requires coverage review."""
    out = {'annotations': [], 'has_formulas': False, 'issues': []}
    path = Path(path)
    try:
        ext = path.suffix.lower()
        _check(ext in ('.xlsx', '.docx'), 'unsupported_format')
        _check(path.is_file() and not path.is_symlink(), 'invalid_file')
        with path.open('rb') as stream:
            raw = stream.read(MAX_INPUT + 1)
        _check(len(raw) <= MAX_INPUT, 'input_limit')
        _entries(raw)
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            pkg = _Package(archive, out)
            (_excel if ext == '.xlsx' else _word)(pkg)
            for part in pkg.names - pkg.read:
                if 'comment' in part.lower() and part.lower().endswith('.xml'):
                    pkg.issue('unmapped_comment_part')
                if part.startswith('xl/worksheets/') and part.endswith('.xml'):
                    pkg.issue('unmapped_sheet')
                if part.startswith(('word/header', 'word/footer', 'word/footnotes', 'word/endnotes')) and part.endswith('.xml'):
                    pkg.issue('unmapped_story')
    except _Stop as exc:
        out['issues'].append(str(exc))
    except (OSError, ValueError, RuntimeError, LookupError, ET.ParseError, zipfile.BadZipFile,
            zlib.error, struct.error, OverflowError):
        out['issues'].append('invalid_package')
    return out


def check_numbers(rows):
    """Check extracted rows independently, retaining original source and row index."""
    issues = []
    if not isinstance(rows, list) or len(rows) > 10000:
        raise ValueError('expected <=10000 rows')
    with localcontext(Context(prec=64)):
        for index, row in enumerate(rows):
            source = row.get('source_id') if isinstance(row, dict) else None

            def report(code, field, index=index, source=source, **details):
                issues.append(dict(row=index, source_id=source, code=code, field=field, **details))

            def number(value, field, count=False):
                if type(value) is int and value.bit_length() <= 80:
                    value = str(value)
                elif (isinstance(value, Decimal) and value.is_finite()
                      and len(value.as_tuple().digits) <= 28 and abs(value.as_tuple().exponent) <= 8):
                    value = format(value, 'f')
                if not isinstance(value, str) or not re.fullmatch(r'-?[0-9]{1,20}(?:\.[0-9]{1,8})?', value):
                    report('missing' if value is None else 'invalid_number', field)
                    return None
                result = Decimal(value)
                if result < 0 or (count and result != result.to_integral_value()):
                    report('invalid_quantity' if count else 'negative', field)
                return result

            if not isinstance(source, str) or not source.strip():
                report('invalid_source', 'source_id')
            if not isinstance(row, dict):
                report('invalid_row', 'row')
                continue
            qty = number(row.get('qty'), 'qty', True)
            price = number(row.get('unit_price'), 'unit_price')
            amount = number(row.get('amount'), 'amount')
            if None not in (qty, price, amount) and qty * price != amount:
                report('amount_mismatch', 'amount', actual=str(amount), expected=str(qty * price))
            sizes = row.get('sizes')
            if not isinstance(sizes, dict) or not sizes or len(sizes) > 256:
                report('missing_sizes' if sizes is None or sizes == {} else 'invalid_sizes', 'sizes')
                continue
            counts = []
            for key, value in sizes.items():
                if not isinstance(key, str) or not key.strip():
                    report('invalid_size_label', 'sizes')
                counts.append(number(value, f'sizes.{key}', True))
            if qty is not None and None not in counts and sum(counts) != qty:
                report('quantity_mismatch', 'qty', actual=str(qty), expected=str(sum(counts)))
    return issues
