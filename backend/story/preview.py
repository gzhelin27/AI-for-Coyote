"""Local presentation preview cache. Never participates in model or device state."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
import zipfile

from .pptx import MAX_FILE_BYTES, MAX_XML_BYTES, MAX_TOTAL_XML_BYTES
from .offline_analysis import _contains_redirect

VERSION = 1
_HASH = re.compile(r'[0-9a-f]{64}')
_RENDER_LOCK = threading.Lock()

class PreviewError(ValueError):
    def __init__(self, code='preview_failed'):
        self.code = code
        super().__init__(code)


class _RenderPending(PreviewError):
    def __init__(self, process):
        super().__init__('preview_timeout')
        self.process = process


def _finish_pending(process, target):
    # Keep the helper alive so its Office finally block can run. Never terminate
    # an application that may now contain a user-opened presentation.
    try:
        process.communicate()
    finally:
        shutil.rmtree(target, ignore_errors=True)


def _safe(path):
    if _contains_redirect(path):
        raise PreviewError("preview_storage_failed")
    return path


def _atomic_json(path, value):
    _safe(path)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        json.dump(value, file)
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _png(path):
    try:
        with _safe(path).open('rb') as file:
            header = file.read(24)
        if header[:16] != b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR':
            return False
        width, height = struct.unpack('>II', header[16:24])
        return 0 < width <= 8192 and 0 < height <= 8192 and path.stat().st_size > 32
    except (OSError, ValueError, struct.error):
        return False


def _check_office_input(path):
    """Fail closed for external resources/macros rather than changing Office settings."""
    try:
        with zipfile.ZipFile(path) as archive:
            total = 0
            for info in archive.infolist():
                if 'vbaproject' in info.filename.lower() or info.filename.lower().endswith('.bin') and '/activex/' in info.filename.lower():
                    raise PreviewError('preview_unsafe_content')
                if not info.filename.endswith('.rels'):
                    continue
                total += info.file_size
                if info.file_size > MAX_XML_BYTES or total > MAX_TOTAL_XML_BYTES:
                    raise PreviewError('preview_unsafe_content')
                data = archive.read(info)
                upper = data.upper().replace(b'\x00', b'')
                if b'<!DOCTYPE' in upper or b'<!ENTITY' in upper:
                    raise PreviewError('preview_unsafe_content')
                if any(node.get('TargetMode', '').lower() == 'external' for node in ET.fromstring(data)):
                    raise PreviewError('preview_external_resources')
    except PreviewError:
        raise
    except (OSError, ValueError, ET.ParseError, zipfile.BadZipFile):
        raise PreviewError('preview_invalid') from None


def render_powerpoint(source: Path, target: Path, count: int):
    if os.name != 'nt':
        raise PreviewError('preview_powerpoint_unavailable')
    # Serialize all Office use in this interpreter. The helper also takes a named
    # OS mutex and checks process ownership before touching the COM application.
    with _RENDER_LOCK:
        script = Path(__file__).with_name('render_powerpoint.ps1').read_text(encoding='utf-8-sig')
        env = os.environ.copy()
        env.update(COYOTE_PREVIEW_SOURCE=str(source.resolve()), COYOTE_PREVIEW_TARGET=str(target.resolve()), COYOTE_PREVIEW_COUNT=str(count))
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0
        try:
            process = subprocess.Popen(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', script],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, startupinfo=startup,
                creationflags=subprocess.CREATE_NO_WINDOW)
            stdout, _ = process.communicate(timeout=600)
        except subprocess.TimeoutExpired:
            raise _RenderPending(process) from None
        except OSError:
            raise PreviewError('preview_powerpoint_unavailable') from None
        if process.returncode:
            known = ('preview_powerpoint_busy', 'preview_powerpoint_unavailable', 'preview_page_mismatch')
            output = stdout.decode('utf-8', errors='ignore')
            raise PreviewError(next((code for code in known if code in output), 'preview_render_failed'))


class PreviewStore:
    def __init__(self, root: Path):
        self.root = _safe(Path(root))
        self._verified = {}

    def _directory(self, key):
        if not isinstance(key, str) or not _HASH.fullmatch(key):
            raise PreviewError('preview_invalid')
        return _safe(self.root / key)

    def _manifest(self, key):
        try:
            value = json.loads(_safe(self._directory(key) / 'source.json').read_text('utf-8'))
            if (value['version'] != VERSION or value['file_sha256'] != key
                    or not _HASH.fullmatch(value['text_sha256'])
                    or type(value['page_count']) is not int or not 1 <= value['page_count'] <= 2000):
                raise ValueError()
            return value
        except (OSError, ValueError, KeyError, TypeError):
            raise PreviewError('preview_missing') from None

    def ingest(self, source, story):
        _safe(self.root).mkdir(parents=True, exist_ok=True)
        source.seek(0)
        digest = hashlib.sha256()
        with tempfile.TemporaryDirectory(prefix='upload-', dir=self.root) as temporary:
            staged = Path(temporary) / 'original.pptx'
            size = 0
            with staged.open('wb') as target:
                while chunk := source.read(1024 * 1024):
                    size += len(chunk)
                    if size > MAX_FILE_BYTES:
                        raise PreviewError('preview_invalid')
                    digest.update(chunk)
                    target.write(chunk)
            _check_office_input(staged)
            key = digest.hexdigest()
            directory = self._directory(key)
            directory.mkdir(exist_ok=True)
            original = _safe(directory / 'original.pptx')
            if not original.exists():
                os.replace(staged, original)
            manifest = dict(version=VERSION, file_sha256=key, text_sha256=story.source_sha256,
                            page_count=len(story.presentation_page_ends), page_ends=list(story.presentation_page_ends))
            _atomic_json(directory / 'source.json', manifest)
            # Exact text AND page partition association; raw-file key stays separate.
            association = _safe(self.root / 'text')
            association.mkdir(exist_ok=True)
            _atomic_json(association / f'{story.source_sha256}.json', manifest)
        return self.status(key)

    def for_story(self, story):
        try:
            value = json.loads(_safe(self.root / 'text' / f'{story.source_sha256}.json').read_text('utf-8'))
            info = self.status(value['file_sha256'])
            if info['text_sha256'] != story.source_sha256 or info['page_ends'] != list(story.presentation_page_ends):
                raise PreviewError('preview_source_mismatch')
            return info
        except (OSError, ValueError, KeyError, TypeError):
            return {'status': 'missing'}

    def _page_hash(self, path):
        details = _safe(path).stat()
        signature = (details.st_size, details.st_mtime_ns, details.st_ctime_ns)
        cached = self._verified.get(path)
        if cached is not None and cached[0] == signature:
            return cached[1]
        with path.open('rb') as file:
            digest = hashlib.file_digest(file, 'sha256').hexdigest()
        self._verified[path] = (signature, digest)
        return digest

    def status(self, key):
        info = self._manifest(key)
        directory = self._directory(key)
        ready = False
        try:
            rendered = json.loads(_safe(directory / 'ready.json').read_text('utf-8'))
            ready = (isinstance(rendered, dict) and rendered.get('source') == info
                and isinstance(rendered.get('pages'), list) and len(rendered['pages']) == info['page_count']
                and all(_png(directory / 'pages' / f'{i}.png') and self._page_hash(directory / 'pages' / f'{i}.png') == rendered['pages'][i-1]
                        for i in range(1, info['page_count'] + 1)))
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return dict(info, status='ready' if ready else 'stored')

    def prepare(self, key, *, renderer=render_powerpoint):
        info = self.status(key)
        if info['status'] == 'ready':
            return info
        directory = self._directory(key)
        # Cross-process lock. OS releases it on process exit; stale files are harmless.
        with _safe(directory / 'render.lock').open('a+b') as lock:
            try:
                if os.name == 'nt':
                    import msvcrt
                    lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise PreviewError('preview_busy') from None
            info = self.status(key)
            if info['status'] == 'ready': return info
            source = _safe(directory / 'original.pptx')
            with source.open('rb') as file:
                if hashlib.file_digest(file, 'sha256').hexdigest() != key:
                    raise PreviewError('preview_invalid')
            _check_office_input(source)
            target = Path(tempfile.mkdtemp(prefix='render-', dir=directory))
            pending = False
            try:
                renderer(source, target, info['page_count'])
                if not all(_png(target / f'{i}.png') for i in range(1, info['page_count'] + 1)):
                    raise PreviewError('preview_incomplete')
                pages = _safe(directory / 'pages')
                pages.mkdir(exist_ok=True)
                (directory / 'ready.json').unlink(missing_ok=True)
                for i in range(1, info['page_count'] + 1):
                    os.replace(target / f'{i}.png', _safe(pages / f'{i}.png'))
                _atomic_json(directory / 'ready.json', {'source': self._manifest(key),
                    'pages': [self._page_hash(pages / f'{i}.png') for i in range(1, info['page_count'] + 1)]})
            except _RenderPending as error:
                pending = True
                threading.Thread(target=_finish_pending, args=(error.process, target), daemon=True).start()
                raise
            finally:
                if not pending:
                    shutil.rmtree(target, ignore_errors=True)
            return self.status(key)

    def page(self, key, page):
        info = self.status(key)
        if info['status'] != 'ready' or type(page) is not int or not 1 <= page <= info['page_count']:
            raise PreviewError('preview_missing')
        return self._directory(key) / 'pages' / f'{page}.png'
