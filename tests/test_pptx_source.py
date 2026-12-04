import io
import unittest
import zipfile
from unittest.mock import patch

from backend.story.pptx import extract_pptx_pages, PptxSourceError

P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'


def make_pptx(pages=('第一页', '第二页'), order=None, extra=None):
    order = order or list(range(len(pages)))
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('ppt/presentation.xml', f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst>' + ''.join(f'<p:sldId id="{256+i}" r:id="r{i}"/>' for i in order) + '</p:sldIdLst></p:presentation>')
        z.writestr('ppt/_rels/presentation.xml.rels', f'<Relationships xmlns="{PKG}">' + ''.join(f'<Relationship Id="r{i}" Type="{R}/slide" Target="slides/slide{i+1}.xml"/>' for i in range(len(pages))) + '</Relationships>')
        for i, page in enumerate(pages):
            body = page if page.startswith('<') else f'<p:sp><p:txBody><a:p><a:r><a:t>{page}</a:t></a:r></a:p></p:txBody></p:sp>'
            z.writestr(f'ppt/slides/slide{i+1}.xml', f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree>{body}</p:spTree></p:cSld></p:sld>')
        for name, payload in (extra or {}).items():
            z.writestr(name, payload)
    out.seek(0)
    return out


class PptxSourceTests(unittest.TestCase):
    def test_presentation_relationship_order_not_filename_order(self):
        pages = tuple(f'页{i}' for i in range(12))
        order = [9, 1, 11, 0, 2, 3, 4, 5, 6, 7, 8, 10]
        self.assertEqual(extract_pptx_pages(make_pptx(pages, order)), tuple(pages[i] for i in order))

    def test_chinese_runs_paragraphs_tables_and_groups(self):
        body = '<p:grpSp><p:sp><p:txBody><a:p><a:r><a:t>中文</a:t></a:r><a:r><a:t>合并</a:t></a:r><a:br/><a:r><a:t>换行</a:t></a:r></a:p><a:p><a:r><a:t>第二段</a:t></a:r></a:p></p:txBody></p:sp></p:grpSp><p:graphicFrame><a:graphic><a:graphicData><a:tbl><a:tr><a:tc><a:txBody><a:p><a:r><a:t>单元格甲</a:t></a:r></a:p></a:txBody></a:tc><a:tc><a:txBody><a:p><a:r><a:t>单元格乙</a:t></a:r></a:p></a:txBody></a:tc></a:tr></a:tbl></a:graphicData></a:graphic></p:graphicFrame>'
        self.assertEqual(extract_pptx_pages(make_pptx((body,))), ('中文合并\n换行\n第二段\n单元格甲\n单元格乙',))

    def test_media_is_never_opened(self):
        source = make_pptx(extra={'ppt/media/image1.png': b'x' * 8_000_000})
        original = zipfile.ZipFile.open
        opened = []
        def guarded(archive, name, *args, **kwargs):
            path = name.filename if isinstance(name, zipfile.ZipInfo) else name
            self.assertNotIn('/media/', path)
            opened.append(path)
            return original(archive, name, *args, **kwargs)
        with patch.object(zipfile.ZipFile, 'open', guarded):
            self.assertEqual(len(extract_pptx_pages(source)), 2)
        self.assertEqual(len(opened), 4)

    def test_malformed_limits_and_empty_pages_reject(self):
        for source in [io.BytesIO(b'not a zip'), make_pptx(('',)),
                       make_pptx(extra={'../escape.xml': b'x'})]:
            with self.subTest(), self.assertRaises(PptxSourceError):
                extract_pptx_pages(source)
        with patch('backend.story.pptx.MAX_XML_BYTES', 10), self.assertRaises(PptxSourceError):
            extract_pptx_pages(make_pptx())
        with patch('backend.story.pptx.MAX_FILE_BYTES', 10), self.assertRaises(PptxSourceError):
            extract_pptx_pages(make_pptx())

    def test_deterministic_complete_page_map_and_small_text_snapshot(self):
        from backend.story.pptx import load_pptx_story, presentation_map
        first = load_pptx_story('synthetic.pptx', make_pptx(), max_text_bytes=1024)
        second = load_pptx_story('renamed.pptx', make_pptx(), max_text_bytes=1024)
        self.assertEqual(first.source_sha256, second.source_sha256)
        self.assertEqual(presentation_map(first), presentation_map(second))
        mapping = presentation_map(first)
        self.assertEqual(len(mapping.chapters[0].scenes), 2)
        self.assertEqual(first.original_bytes.decode('utf-8'), first.text)
        self.assertEqual(first.extension, '.txt')
        self.assertEqual(first.presentation_page_ends[-1], len(first.text))
        scenes = mapping.chapters[0].scenes
        self.assertEqual(scenes[0].end_offset, scenes[1].start_offset)
        with self.assertRaises(PptxSourceError):
            load_pptx_story('small.pptx', make_pptx(), max_text_bytes=5)
    def test_relationship_xml_entities_and_page_limits_reject(self):
        from backend.story.pptx import MAX_SLIDES
        def changed_part(name, payload):
            source = make_pptx()
            output = io.BytesIO()
            with zipfile.ZipFile(source) as old, zipfile.ZipFile(output, 'w') as new:
                for entry in old.infolist():
                    new.writestr(entry.filename, payload if entry.filename == name else old.read(entry.filename))
            output.seek(0)
            return output
        bad_rels = f'<Relationships xmlns="{PKG}"><Relationship Id="r0" Type="{R}/slide" Target="https://example.invalid/slide.xml" TargetMode="External"/></Relationships>'
        dtd = f'<!DOCTYPE p:sld [<!ENTITY x "text">]><p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>&x;</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>'
        for source in [changed_part('ppt/_rels/presentation.xml.rels', bad_rels),
                       changed_part('ppt/slides/slide1.xml', dtd),
                       changed_part('ppt/slides/slide1.xml', dtd.encode('utf-16')),
                       changed_part('ppt/slides/slide1.xml', '<broken')]:
            with self.assertRaises(PptxSourceError):
                extract_pptx_pages(source)
        with patch('backend.story.pptx.MAX_SLIDES', 1), self.assertRaises(PptxSourceError):
            extract_pptx_pages(make_pptx())
    def test_package_root_relative_slide_targets_are_supported(self):
        source = make_pptx()
        output = io.BytesIO()
        with zipfile.ZipFile(source) as old, zipfile.ZipFile(output, 'w') as new:
            for entry in old.infolist():
                payload = old.read(entry.filename)
                if entry.filename.endswith('presentation.xml.rels'):
                    payload = payload.replace(b'Target="slides/', b'Target="/ppt/slides/')
                new.writestr(entry.filename, payload)
        output.seek(0)
        self.assertEqual(extract_pptx_pages(output), ('第一页', '第二页'))
    def test_corrupt_deflate_stream_is_a_safe_import_error(self):
        import struct
        source = make_pptx()
        payload = bytearray(source.getvalue())
        with zipfile.ZipFile(source) as archive:
            offset = archive.getinfo('ppt/presentation.xml').header_offset
        name_size, extra_size = struct.unpack_from('<HH', payload, offset + 26)
        payload[offset + 30 + name_size + extra_size] = 7
        with self.assertRaises(PptxSourceError):
            extract_pptx_pages(io.BytesIO(payload))
