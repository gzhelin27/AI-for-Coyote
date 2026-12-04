"""Bounded, text-only PPTX reader. Never opens media or extracts ZIP files."""
from __future__ import annotations

import posixpath
import struct
from typing import BinaryIO
import xml.etree.ElementTree as ET
import zipfile
import zlib

from .source import StorySourceError, _normalize_text, _unsafe_docx_member_name

MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_XML_BYTES = 2 * 1024 * 1024
MAX_TOTAL_XML_BYTES = 32 * 1024 * 1024
MAX_TEXT_CHARS = 2 * 1024 * 1024
MAX_SLIDES = 2000
MAX_ENTRIES = 20000
P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
PKG = 'http://schemas.openxmlformats.org/package/2006/relationships'


class PptxSourceError(StorySourceError):
    pass


def _check_directory(source: BinaryIO) -> None:
    source.seek(0, 2)
    size = source.tell()
    if not 22 <= size <= MAX_FILE_BYTES:
        raise PptxSourceError('presentation size limit')
    source.seek(max(0, size - 65557))
    tail = source.read(65557)
    at = tail.rfind(b'PK\x05\x06')
    if at < 0 or len(tail) < at + 22:
        raise PptxSourceError('invalid presentation archive')
    _, disk, central_disk, disk_count, count, central_size, central_at, comment = struct.unpack('<4s4H2LH', tail[at:at+22])
    if (disk or central_disk or disk_count != count or not 0 < count <= MAX_ENTRIES
            or central_size > 16 * 1024 * 1024 or central_at + central_size > size - 22
            or at + 22 + comment != len(tail)):
        raise PptxSourceError('presentation directory limit')
    source.seek(0)


def extract_pptx_pages(source: BinaryIO) -> tuple[str, ...]:
    """Read a seekable upload/file without loading its media into memory."""
    try:
        _check_directory(source)
        with zipfile.ZipFile(source) as archive:
            members = archive.infolist()
            if len(members) > MAX_ENTRIES or len({m.filename for m in members}) != len(members):
                raise PptxSourceError('invalid presentation entries')
            if any(_unsafe_docx_member_name(m.filename) or m.flag_bits & 1 for m in members):
                raise PptxSourceError('unsafe presentation entries')
            total = 0
            def xml(name):
                nonlocal total
                info = archive.getinfo(name)
                if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise PptxSourceError("unsupported presentation XML compression")
                if info.file_size > MAX_XML_BYTES or total + info.file_size > MAX_TOTAL_XML_BYTES:
                    raise PptxSourceError('presentation XML size limit')
                with archive.open(info) as handle:
                    payload = handle.read(MAX_XML_BYTES + 1)
                total += len(payload)
                declarations = payload.upper().replace(b'\x00', b'')  # UTF-16/32 declarations too.
                if len(payload) > MAX_XML_BYTES or b'<!DOCTYPE' in declarations or b'<!ENTITY' in declarations:
                    raise PptxSourceError('invalid presentation XML')
                return ET.fromstring(payload)
            presentation = xml('ppt/presentation.xml')
            relationships = xml('ppt/_rels/presentation.xml.rels')
            links = {}
            for rel in relationships.findall(f'{{{PKG}}}Relationship'):
                rid = rel.get('Id')
                if not rid or rid in links:
                    raise PptxSourceError('invalid presentation relationships')
                links[rid] = rel
            ids = presentation.findall(f'{{{P}}}sldIdLst/{{{P}}}sldId')
            if not 0 < len(ids) <= MAX_SLIDES:
                raise PptxSourceError('presentation page limit')
            pages, used, text_size = [], set(), 0
            for slide in ids:
                rel = links[slide.attrib[f'{{{R}}}id']]
                target = rel.attrib['Target']
                if (rel.get('TargetMode', 'Internal') != 'Internal' or rel.get('Type') != R + '/slide'
                        or target.startswith('//') or _unsafe_docx_member_name(target.removeprefix('/')) or ':' in target):
                    raise PptxSourceError('invalid presentation slide relationship')
                name = posixpath.normpath(target[1:] if target.startswith('/') else posixpath.join('ppt', target))
                if not name.startswith('ppt/slides/') or not name.endswith('.xml') or name in used:
                    raise PptxSourceError('invalid presentation slide target')
                used.add(name)
                root = xml(name)
                if root.tag != f'{{{P}}}sld':
                    raise PptxSourceError('invalid presentation slide')
                paragraphs = []
                # Drawing tree order preserves shape/group order; table rows/cells
                # and text runs retain their source order. No notes/layout/media reads.
                for paragraph in root.findall(f'{{{P}}}cSld/{{{P}}}spTree//{{{A}}}p'):
                    chunks = []
                    for node in paragraph.iter():
                        if node.tag == f'{{{A}}}t':
                            chunks.append(node.text or '')
                        elif node.tag == f'{{{A}}}br':
                            chunks.append('\n')
                    text = _normalize_text(''.join(chunks)).strip()
                    if text:
                        paragraphs.append(text)
                page = '\n'.join(paragraphs)
                if not page:
                    raise PptxSourceError('presentation page has no text')
                text_size += len(page)
                if text_size > MAX_TEXT_CHARS:
                    raise PptxSourceError('presentation text size limit')
                pages.append(page)
            return tuple(pages)
    except PptxSourceError:
        raise
    except (OSError, ValueError, KeyError, ET.ParseError, zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, NotImplementedError):
        raise PptxSourceError('presentation could not be read') from None


def presentation_story(filename: str, pages: tuple[str, ...], *, max_text_bytes: int):
    """Build a small UTF-8 reading snapshot; the original PPTX stays untouched."""
    import hashlib
    from pathlib import Path
    from .models import ImportedStory
    if not isinstance(filename, str) or "\x00" in filename or Path(filename).suffix.lower() != '.pptx':
        raise PptxSourceError('only PPTX is supported')
    if not pages or any(not isinstance(page, str) or not page.strip() or '\f' in page for page in pages):
        raise PptxSourceError('invalid presentation pages')
    text = '\n\f\n'.join(pages)
    payload = text.encode('utf-8')
    if len(payload) > max_text_bytes:
        raise PptxSourceError('presentation text size limit')
    ends, position = [], 0
    for index, page in enumerate(pages):
        position += len(page) + (3 if index < len(pages) - 1 else 0)
        ends.append(position)
    return ImportedStory(Path(filename).name, '.txt', payload, text,
        hashlib.sha256(payload).hexdigest(), tuple(ends), '.pptx')


def presentation_map(story):
    """One chapter, one exact scene per slide, with stable text/page identities."""
    from .models import StoryChapter, StoryMap, StoryScene
    ends = story.presentation_page_ends
    if not ends or ends[-1] != len(story.text):
        raise PptxSourceError('invalid presentation page partition')
    scenes, start = [], 0
    for index, end in enumerate(ends):
        if type(end) is not int or end <= start:
            raise PptxSourceError('invalid presentation page partition')
        scenes.append(StoryScene(StoryScene.stable_id(story.source_sha256, 0, index),
            index, start, end, f'第 {index + 1} 页', 1.0))
        start = end
    chapter = StoryChapter(StoryChapter.stable_id(story.source_sha256, 0), 0,
        0, len(story.text), '演示文稿', '按幻灯片页序阅读', tuple(scenes))
    return StoryMap(story.source_sha256, len(story.text), (chapter,))


def load_pptx_story(filename: str, source: BinaryIO, *, max_text_bytes: int):
    return presentation_story(filename, extract_pptx_pages(source), max_text_bytes=max_text_bytes)
