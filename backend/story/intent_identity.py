"""Stable identities for persisted intent-only chapter preparation."""

import hashlib
import json
from typing import TYPE_CHECKING

from .models import AnalysisKey, ImportedStory, StoryMap
from .story_map_codec import encode_story_map

if TYPE_CHECKING:
    from .planner import ChapterPlanner

PREPARATION_SCHEMA_VERSION = 1
PLANNING_PROMPT_VERSION = "chapter-intent-v2-combat"
REQUEST_SCHEMA_VERSION = 1
RESPONSE_SCHEMA_VERSION = 2
ROUTING_VERSION = 1
PRECEDING_STATE_VERSION = 1
BATCH_POLICY_VERSION = 1
RESOLVER_VERSION = 2
WAVEFORM_CAPABILITY_VERSION = 1
NORMALIZATION_VERSION = "story-source-v1"


def canonical_sha256(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def intent_fingerprint(story: ImportedStory, story_map: StoryMap,
                       analysis_key: AnalysisKey, planner: "ChapterPlanner", *, legacy_waveforms: bool = False) -> str:
    if (story.source_sha256 != story_map.source_hash
            or story.source_sha256 != analysis_key.source_hash
            or len(story.text) != story_map.text_length):
        raise ValueError("preparation source identity mismatch")
    return canonical_sha256({
        "preparation_schema": PREPARATION_SCHEMA_VERSION,
        "source": {"sha256": story.source_sha256, "length": len(story.text),
                   "normalization": NORMALIZATION_VERSION},
        "story_map_sha256": canonical_sha256(encode_story_map(story_map, schema_version=1)),
        "analysis_key_sha256": analysis_key.digest(),
        "planner": planner.intent_identity_inputs(legacy_waveforms=legacy_waveforms),
    })
