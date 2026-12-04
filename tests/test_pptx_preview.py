import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from tests.test_pptx_source import make_pptx
from backend.story.preview import PreviewStore, PreviewError
from backend.story.pptx import load_pptx_story

# Valid one-pixel PNG for renderer boundary tests.
import base64
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=')

def render(source, target, count):
    for i in range(1, count + 1):
        (target / f'{i}.png').write_bytes(PNG)

class PreviewTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = PreviewStore(self.root)
        self.file = make_pptx()
        self.story = load_pptx_story('a.pptx', self.file, max_text_bytes=1024)

    def test_original_hash_and_restart_reuse_without_rendering(self):
        original = self.file.getvalue()
        info = self.store.ingest(self.file, self.story)
        self.assertEqual(info['file_sha256'], hashlib.sha256(original).hexdigest())
        ready = self.store.prepare(info['file_sha256'], renderer=render)
        self.assertEqual(ready['status'], 'ready')
        again = PreviewStore(self.root)
        fail = Mock(side_effect=AssertionError('must reuse'))
        self.assertEqual(again.prepare(info['file_sha256'], renderer=fail), ready)
        self.assertEqual(again.for_story(self.story)['file_sha256'], info['file_sha256'])
        self.assertEqual(again.page(info['file_sha256'], 2).read_bytes(), PNG)
        fail.assert_not_called()

    def test_visual_change_has_new_hash_but_same_text_identity(self):
        first = self.store.ingest(self.file, self.story)
        other = make_pptx(extra={'ppt/media/picture.png': b'different bytes'})
        second = self.store.ingest(other, self.story)
        self.assertNotEqual(first['file_sha256'], second['file_sha256'])
        self.assertEqual(second['text_sha256'], first['text_sha256'])

    def test_partial_render_never_ready_and_retry_works(self):
        info = self.store.ingest(self.file, self.story)
        def partial(src, target, count):
            (target / '1.png').write_bytes(PNG)
        with self.assertRaises(PreviewError):
            self.store.prepare(info['file_sha256'], renderer=partial)
        self.assertNotEqual(self.store.status(info['file_sha256'])['status'], 'ready')
        self.assertEqual(self.store.prepare(info['file_sha256'], renderer=render)['status'], 'ready')

    def test_bad_page_and_hash_rejected(self):
        for key in ['../secret', 'g'*64, 'a'*63]:
            with self.assertRaises(PreviewError): self.store.status(key)
        info = self.store.ingest(self.file, self.story)
        self.store.prepare(info['file_sha256'], renderer=render)
        for page in [0, 3, -1]:
            with self.assertRaises(PreviewError): self.store.page(info['file_sha256'], page)

    def test_external_relationships_refused_before_office(self):
        external = make_pptx(extra={'ppt/slides/_rels/slide1.xml.rels': b'<Relationships><Relationship TargetMode="External" Target="https://example.com/x"/></Relationships>'})
        with self.assertRaises(PreviewError): self.store.ingest(external, self.story)

    def test_corrupt_page_invalidates_cache(self):
        info = self.store.ingest(self.file, self.story)
        self.store.prepare(info['file_sha256'], renderer=render)
        self.store.page(info['file_sha256'], 1).write_bytes(b'broken')
        self.assertNotEqual(self.store.status(info['file_sha256'])['status'], 'ready')
    def test_png_payload_corruption_with_valid_header_invalidates_cache(self):
        info = self.store.ingest(self.file, self.story)
        self.store.prepare(info['file_sha256'], renderer=render)
        page = self.store.page(info['file_sha256'], 1)
        data = bytearray(page.read_bytes()); data[40] ^= 1; page.write_bytes(data)
        self.assertNotEqual(self.store.status(info['file_sha256'])['status'], 'ready')
    def test_concurrent_render_is_rejected_without_partial_publication(self):
        import threading
        info = self.store.ingest(self.file, self.story)
        entered, release = threading.Event(), threading.Event()
        errors = []
        def slow(src, target, count):
            entered.set(); release.wait(3); render(src, target, count)
        def first():
            try: self.store.prepare(info['file_sha256'], renderer=slow)
            except Exception as error: errors.append(error)
        thread = threading.Thread(target=first); thread.start()
        try:
            self.assertTrue(entered.wait(2))
            with self.assertRaises(PreviewError): self.store.prepare(info['file_sha256'], renderer=render)
            self.assertEqual(self.store.status(info['file_sha256'])['status'], 'stored')
        finally:
            release.set(); thread.join(3)
        self.assertEqual(errors, [])
        self.assertEqual(self.store.status(info['file_sha256'])['status'], 'ready')

    def test_timeout_keeps_helper_alive_until_its_cleanup_can_finish(self):
        import threading
        from backend.story.preview import _RenderPending
        info = self.store.ingest(self.file, self.story)
        ended = threading.Event()
        process = Mock()
        process.communicate.side_effect = lambda: ended.wait(3)
        targets = []
        def timeout(src, target, count):
            targets.append(target)
            (target / '1.png').write_bytes(PNG)
            raise _RenderPending(process)
        try:
            with self.assertRaises(PreviewError): self.store.prepare(info['file_sha256'], renderer=timeout)
            self.assertTrue(targets[0].exists())
            self.assertEqual(self.store.status(info['file_sha256'])['status'], 'stored')
            process.kill.assert_not_called()
            process.terminate.assert_not_called()
        finally:
            ended.set()
        # Await the cleanup thread without busy-waiting.
        import time
        for _ in range(50):
            if not targets[0].exists(): break
            time.sleep(.01)
        self.assertFalse(targets[0].exists())
    def test_non_object_ready_manifest_is_rebuildable(self):
        info = self.store.ingest(self.file, self.story)
        self.store.prepare(info['file_sha256'], renderer=render)
        for payload in ['[]', 'null', '"invalid"', '{"source":{}}']:
            (self.root / info['file_sha256'] / 'ready.json').write_text(payload)
            self.assertEqual(self.store.status(info['file_sha256'])['status'], 'stored')
            self.assertEqual(self.store.prepare(info['file_sha256'], renderer=render)['status'], 'ready')
