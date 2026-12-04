import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from fastapi import FastAPI
from tests.test_pptx_source import make_pptx
from tests.test_pptx_preview import render
from backend.story.pptx import load_pptx_story
from backend.story.preview import PreviewStore
from backend.story.preview_api import install_preview_routes

class PreviewEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = PreviewStore(Path(self.temp.name))
        self.story = load_pptx_story('a.pptx', make_pptx(), max_text_bytes=1024)
        self.record = SimpleNamespace(story=self.story)
        app = FastAPI()
        install_preview_routes(app, self.store, lambda key: self.record if key == 'current' else None, 1024)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test')
        self.addAsyncCleanup(self.client.aclose)

    async def test_attach_render_read_without_device_or_model_and_existing_story_unchanged(self):
        before = self.record.story
        result = await self.client.post('/api/presentation/preview', files={'file': ('a.pptx', make_pptx().getvalue())}, data={'source_id':'current'})
        self.assertEqual(result.status_code, 200, result.text)
        key = result.json()['file_sha256']
        with patch('backend.story.preview_api.render_powerpoint', render):
            result = await self.client.post(f'/api/presentation/preview/{key}/render')
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['status'], 'ready')
        page = await self.client.get(f'/api/presentation/preview/{key}/pages/2.png')
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers['content-type'], 'image/png')
        self.assertIs(self.record.story, before)
        self.assertEqual((await self.client.get('/api/story/current/preview')).json()['status'], 'ready')

    async def test_mismatch_and_invalid_source_do_not_attach(self):
        for source, pages, status in [('current', ('different',), 409), ('missing', ('a',), 404)]:
            result = await self.client.post('/api/presentation/preview', files={'file':('a.pptx', make_pptx(pages).getvalue())}, data={'source_id':source})
            self.assertEqual(result.status_code, status, result.text)
        self.assertEqual(self.store.for_story(self.story)['status'], 'missing')

    async def test_pure_preview_accepts_file_without_selected_story(self):
        result = await self.client.post('/api/presentation/preview', files={'file':('a.pptx',make_pptx().getvalue())})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['page_count'],2)
    async def test_record_keeps_original_visual_identity_when_same_text_is_uploaded_elsewhere(self):
        result = await self.client.post('/api/presentation/preview', files={'file': ('a.pptx', make_pptx().getvalue())}, data={'source_id':'current'})
        first = result.json()['file_sha256']
        variant = make_pptx(extra={'ppt/media/image.png':b'new visual'})
        result = await self.client.post('/api/presentation/preview', files={'file': ('b.pptx', variant.getvalue())})
        self.assertNotEqual(result.json()['file_sha256'], first)
        result = await self.client.get('/api/story/current/preview')
        self.assertEqual(result.json()['file_sha256'], first)
