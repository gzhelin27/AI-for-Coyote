"""Preview-only endpoints deliberately have no model, playback, or device dependency."""
import asyncio
from fastapi import File, Form, UploadFile
from fastapi.responses import JSONResponse, FileResponse
from .pptx import load_pptx_story
from .source import StorySourceError
from .preview import PreviewError, render_powerpoint


def install_preview_routes(app, store, resolve_source, max_text_bytes):
    def failure(error, status=400):
        return JSONResponse({'code': error.code}, status_code=status)

    async def io(function, *args, **kwargs):
        # Shield and settle uploads before FastAPI closes their spooled files.
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.cancelled():
                    raise
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError() from None
                raise
        if cancelled:
            raise asyncio.CancelledError()
        return result

    @app.get('/api/story/{source_id}/preview')
    async def story_preview(source_id: str):
        record = resolve_source(source_id)
        if record is None: return failure(PreviewError('preview_source_missing'), 404)
        key = getattr(record, 'preview_file_sha256', None)
        if key:
            try: return await io(store.status, key)
            except PreviewError as error: return failure(error, 404)
        return await io(store.for_story, record.story)

    @app.post('/api/presentation/preview')
    async def attach(file: UploadFile = File(...), source_id: str = Form('')):
        record = resolve_source(source_id) if source_id else None
        if source_id and record is None: return failure(PreviewError('preview_source_missing'), 404)
        try:
            story = await io(load_pptx_story, file.filename or '', file.file, max_text_bytes=max_text_bytes)
            if record is not None and (story.source_sha256 != record.story.source_sha256
                    or story.presentation_page_ends != record.story.presentation_page_ends):
                return failure(PreviewError('preview_source_mismatch'), 409)
            info = await io(store.ingest, file.file, story)
            if record is not None:
                if resolve_source(source_id) is not record:
                    return failure(PreviewError('preview_source_missing'), 409)
                record.preview_file_sha256 = info['file_sha256']
            return info
        except PreviewError as error:
            return failure(error)
        except (StorySourceError, OSError, ValueError):
            return failure(PreviewError('preview_invalid'))

    @app.get('/api/presentation/preview/{key}')
    async def status(key: str):
        try: return await io(store.status, key)
        except PreviewError as error: return failure(error, 404)

    @app.post('/api/presentation/preview/{key}/render')
    async def prepare(key: str):
        try: return await io(store.prepare, key, renderer=render_powerpoint)
        except PreviewError as error: return failure(error, 409)
        except OSError: return failure(PreviewError('preview_storage_failed'), 500)

    @app.get('/api/presentation/preview/{key}/pages/{page}.png')
    async def page(key: str, page: int):
        try:
            path = await io(store.page, key, page)
            return FileResponse(path, media_type='image/png', headers={'Cache-Control': 'private, max-age=86400', 'X-Content-Type-Options': 'nosniff'})
        except PreviewError as error: return failure(error, 404)
