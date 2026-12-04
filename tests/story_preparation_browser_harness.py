"""Isolated synthetic browser acceptance. Run: python -m tests.story_preparation_browser_harness."""
import ast
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch


def import_main_without_default_app():
    # Execute the actual module, omitting only its eager module-level app factory.
    # This prevents importing test fixtures from loading the user's configuration.
    name = "backend.main"
    spec = importlib.util.find_spec(name)
    module = importlib.util.module_from_spec(spec)
    tree = ast.parse(Path(spec.origin).read_text(encoding="utf-8"), filename=spec.origin)
    tree.body = [node for node in tree.body if not (
        isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == "app" for target in node.targets)
        and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == "make_app")]
    sys.modules[name] = module
    exec(compile(tree, spec.origin, "exec"), module.__dict__)
    return module


async def serve():
    import uvicorn
    main = import_main_without_default_app()
    from tests.test_story_endpoints import StoryEndpointTests, RaisingStructuredClient
    from backend.story import StoryChapter, StoryScene, StoryMap, offline_analysis_key
    fixture = StoryEndpointTests()
    with tempfile.TemporaryDirectory(prefix="coyote-browser-") as isolated:
        with patch.object(main, "PROJECT_ROOT", Path(isolated)):
            await fixture.asyncSetUp()
            state = fixture.state
            from fastapi.responses import JSONResponse
            @fixture.app.middleware("http")
            async def only_story_mutations(request, call_next):
                if request.method not in {"GET", "HEAD", "OPTIONS"} and not request.url.path.startswith("/api/story/"):
                    return JSONResponse({"code": "synthetic_route_blocked"}, status_code=403)
                return await call_next(request)
            class SyntheticClient(RaisingStructuredClient):
                forbidden = False
                forbidden_calls = 0
                async def complete_json(self, system_prompt, user_content, schema_name, **kwargs):
                    if self.forbidden:
                        self.forbidden_calls += 1
                        raise AssertionError("model forbidden after ready")
                    self.call_count += 1
                    await asyncio.sleep(8)
                    request = json.loads(user_content)
                    return {"scenes": [{"scene_id": scene["scene_id"], "channels": {
                        "A": {"mode": "set", "base_strength": 20} if index == 0 else {"mode": "keep"},
                        "B": {"mode": "stop"}}} for index, scene in enumerate(request["scenes"])]}
            model = SyntheticClient()
            state.llm = model
            async def broadcast():
                if state.story_preparation_progress.status == "ready":
                    model.forbidden = True
                await main.AppState.broadcast(state)
            state.broadcast = broadcast
            source = Path(isolated) / "synthetic-two-chapters.txt"
            source.write_text("合成阅读单元一。\n合成阅读单元二。\n合成阅读单元三。\n合成阅读单元四。\n", encoding="utf-8")
            story = fixture._load_story(source.name, source.read_bytes(), "utf-8")
            bounds = [0, len(story.text)//4, len(story.text)//2, len(story.text)*3//4, len(story.text)]
            chapters = tuple(StoryChapter(id=StoryChapter.stable_id(story.source_sha256, c), index=c,
                start_offset=bounds[c*2], end_offset=bounds[c*2+2], title=f"合成第{c+1}章", summary="合成摘要",
                scenes=tuple(StoryScene(id=StoryScene.stable_id(story.source_sha256,c,s),index=s,
                    start_offset=bounds[c*2+s],end_offset=bounds[c*2+s+1],summary="合成单元",pace=1.0) for s in range(2))) for c in range(2))
            state.story_analysis_store.save(offline_analysis_key(story,state.story_dlc_version), StoryMap(source_hash=story.source_sha256,text_length=len(story.text),chapters=chapters))
            @fixture.app.get("/__synthetic__/counts")
            async def counts():
                return {"calls": model.call_count, "forbidden_calls": model.forbidden_calls,
                    "network_forbidden": model.forbidden, "status": state.story_preparation_progress.status,
                    "saved_units": state.story_preparation_progress.saved_units,
                    "completed_chapters": state.story_preparation_progress.completed_chapters,
                    "A": state.safety.current["A"], "B": state.safety.current["B"]}
            print(json.dumps({"port":18080,"synthetic_txt":str(source),"chapters":2,"units":4}),flush=True)
            try:
                await uvicorn.Server(uvicorn.Config(fixture.app,host="127.0.0.1",port=18080,log_level="warning",access_log=False)).serve()
            finally:
                await fixture.asyncTearDown()
                while fixture._cleanups:
                    cleanup, args, kwargs = fixture._cleanups.pop()
                    cleanup(*args, **kwargs)


if __name__ == "__main__":
    asyncio.run(serve())
