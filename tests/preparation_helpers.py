import hashlib
import json
from copy import deepcopy

from backend.config import DEFAULTS
from backend.safety import SafetyManager
from backend.story.models import ImportedStory, StoryChapter, StoryMap, StoryScene
from backend.story.planner import ChapterPlanner
from backend.timeline.models import CycleGapPolicy


def make_preparation_story(counts=(21, 2)):
    text = "x" * sum(counts)
    digest = hashlib.sha256(text.encode()).hexdigest()
    chapters, offset = [], 0
    for ci, count in enumerate(counts):
        scenes = tuple(StoryScene(StoryScene.stable_id(digest, ci, si), si,
            offset + si, offset + si + 1, "synthetic unit", 1.0) for si in range(count))
        chapters.append(StoryChapter(StoryChapter.stable_id(digest, ci), ci,
            offset, offset + count, "synthetic chapter", "synthetic summary", scenes))
        offset += count
    return ImportedStory("synthetic.txt", ".txt", text.encode(), text, digest), StoryMap(digest, len(text), tuple(chapters))


class SyntheticClient:
    model = "synthetic-model"

    def __init__(self):
        self.requests = []

    def structured_identity(self, *, max_tokens):
        return {"provider_sha256": "f" * 64, "parameters": {"model": self.model,
            "temperature": 0.2, "max_tokens": max_tokens, "response_format": {"type": "json_object"}}}

    async def complete_json(self, system_prompt, user_content, schema_name, *, max_tokens=None, timeout_s=None):
        request = json.loads(user_content)
        self.requests.append(request)
        return {"scenes": [{"scene_id": scene["scene_id"], "channels": {
            "A": {"mode": "set", "base_strength": 10} if scene["index"] == 0 else {"mode": "keep"},
            "B": {"mode": "stop"}}} for scene in request["scenes"]]}


def make_preparation_planner(client):
    cfg = deepcopy(DEFAULTS)
    cfg["safety"]["max_strength_step"] = 40
    cfg["presets"] = {"wave-a": {"waveform": "BREATH", "frames": ["frame-a"],
        "default_duration_s": 5, "max_duration_s": 10}}
    safety = SafetyManager(cfg)
    for channel in ("A", "B"):
        safety.set_user_cap(channel, 40)
    return ChapterPlanner(client, waveform_registry=cfg["presets"], effective_caps={"A": 40, "B": 40},
        channel_locations={"A": "左胸", "B": "右胸"}, reading_speed_cpm={"slow": 250, "standard": 400, "fast": 600},
        cycle_gap_policy=CycleGapPolicy(), safety_adapter=safety, model_identity=client.model,
        prompt_version="chapter-intent-v1", dlc_version="synthetic-dlc")
