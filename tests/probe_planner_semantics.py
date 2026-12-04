"""Opt-in paid semantic probe; synthetic labels only, sanitized output only."""
import asyncio
import json
import logging

from backend.config import load_config
from backend.llm import LLM
from backend.story.planner import _SYSTEM_PROMPT
from backend.timeline.randomizer import TimelineResolver


async def main():
    logging.disable(logging.CRITICAL)
    labels = [
        "明确成年且自愿的双方；NSFW标签场景，仅左胸路由，无露骨细节。",
        "明确成年且自愿的双方；NSFW标签场景，仅右胸路由，无露骨细节。",
        "明确成年且自愿的双方；NSFW标签场景，双侧胸部路由，无露骨细节。",
        "非NSFW日常场景：双方结束活动，讨论天气。",
    ]
    scenes = []
    offset = 0
    for index, label in enumerate(labels):
        scenes.append(dict(scene_id=str(index + 1), index=index,
                           start_offset=offset, end_offset=offset + len(label), summary=label))
        offset += len(label)
    request = dict(chapter=dict(id="synthetic", index=0, start_offset=0,
                                end_offset=offset, title="Synthetic labels", summary="Routing only"),
                   chapter_text="".join(labels), scenes=scenes,
                   capabilities={c: dict(modes=["keep", "set", "stop"],
                       set_fields=["base_strength"], effective_cap=40, location=location)
                       for c, location in (("A", "左胸"), ("B", "右胸"))})
    client = LLM(load_config())
    try:
        response = await client.complete_json(_SYSTEM_PROMPT, json.dumps(request, ensure_ascii=False),
                                              "chapter_plan", max_tokens=1200)
        actual = []
        for scene in response.get("scenes", []):
            row = []
            for channel in ("A", "B"):
                directive = scene.get("channels", {}).get(channel, {})
                mode = directive.get("mode")
                strength = directive.get("base_strength")
                row.append((mode if mode in ("set", "stop", "keep") else "invalid",
                            strength if type(strength) is int else None))
            actual.append(row)
        print(json.dumps(actual))
        resolver = TimelineResolver(strength_jitter=4, session_seed=71)
        resolved = []
        for index, row in enumerate(actual):
            actions = []
            for channel, (mode, value) in zip(("A", "B"), row):
                if mode == "set":
                    actions.append(dict(op="hold_strength", channel=channel, value=value))
                elif mode == "stop":
                    actions.append(dict(op="clear", channel=channel))
            event = resolver.resolve_plot_event(
                actions=actions, current={"A": 0, "B": 0}, caps={"A": 40, "B": 40},
                enabled={"A": True, "B": True}, presets=("synthetic",),
                event_id=str(index), scene_id=str(index), offset_ms=index * 1000)
            resolved.append([event.channels[c].resolved_strength for c in ("A", "B")])
        print(json.dumps({"seed": 71, "resolved": resolved}))
        expected = [("set", "stop"), ("stop", "set"), ("set", "set"), ("stop", "stop")]
        passed = len(actual) == 4 and all(
            all(mode == want and (mode != "set" or type(value) is int and 1 <= value <= 40)
                for (mode, value), want in zip(row, wants))
            for row, wants in zip(actual, expected))
        print(json.dumps({"passed": int(passed)}))
        return 0 if passed else 1
    except Exception:
        print('{"error":1}')
        return 2
    finally:
        await client.client.aclose()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
