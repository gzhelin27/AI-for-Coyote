"""Serial whole-book preparation; returns a candidate without starting playback."""

from collections.abc import Awaitable, Callable
from dataclasses import replace

from .models import ImportedStory, StoryChapter, StoryMap
from backend.llm import StructuredResponseError
from .planner import ChapterPlanner, ChapterPlanError, ChapterPlanSafetyError
from .preparation_models import (BatchPhase, PreparedBatch, PreparedBook, PreparationBudget,
                                 PreparationError, PreparationProgress)
from .preparation_store import PrefixLookup, PreparationStore, PreparationStorageError


class WholeBookPreparer:
    def __init__(self, *, story: ImportedStory, story_map: StoryMap, fingerprint: str,
                 planner: ChapterPlanner, store: PreparationStore,
                 seed_factory: Callable[[], int], checkpoint: Callable[[], Awaitable[None]],
                 commit: Callable[[StoryChapter, tuple[PreparedBatch, ...]], Awaitable[PrefixLookup]],
                 publish: Callable[[PreparationProgress], Awaitable[None]],
                 read: Callable[[StoryChapter], Awaitable[PrefixLookup]], progress: PreparationProgress):
        self.story = story
        self.story_map = story_map
        self.fingerprint = fingerprint
        self.planner = planner
        self.store = store
        self.seed_factory = seed_factory
        self.checkpoint = checkpoint
        self.commit = commit
        self.read = read
        self._publish_callback = publish
        self.progress = progress

    async def publish(self, progress: PreparationProgress) -> None:
        if (progress.saved_units < self.progress.saved_units
                or progress.completed_chapters < self.progress.completed_chapters):
            raise PreparationError('preparation_cache_changed')
        await self._publish_callback(progress)
        self.progress = progress

    async def report_batch(self, phase: BatchPhase) -> None:
        await self.publish(replace(self.progress, batch_start=phase.start, batch_end=phase.end,
                                   phase=phase.phase, attempt=phase.attempt))

    async def _check(self, budget: PreparationBudget | None = None) -> None:
        if budget is not None and budget.remaining() <= 0:
            raise PreparationError('preparation_budget_exhausted')
        await self.checkpoint()
        if budget is not None and budget.remaining() <= 0:
            raise PreparationError('preparation_budget_exhausted')

    async def _inspect_prefixes(self, budget: PreparationBudget | None) -> tuple[PrefixLookup, ...]:
        lookups = []
        for chapter in self.story_map.chapters:
            await self._check(budget)
            lookup = await self.read(chapter)
            await self._check(budget)
            self._validate_lookup(chapter, lookup)
            lookups.append(lookup)
        return tuple(lookups)

    def _validate_lookup(self, chapter: StoryChapter, lookup: PrefixLookup) -> None:
        # The store has no map argument. Bind every callback result to this map's
        # exact source partition before it contributes progress or a ready plan.
        if (self.story.source_sha256 != self.story_map.source_hash
                or len(self.story.text) != self.story_map.text_length
                or not isinstance(lookup, PrefixLookup)
                or lookup.status not in {'missing', 'invalid', 'partial', 'complete'}
                or not isinstance(lookup.batches, tuple)):
            raise PreparationError('preparation_cache_changed')
        if lookup.status in {'missing', 'invalid'}:
            if lookup.batches:
                raise PreparationError('preparation_cache_changed')
            return
        intents = ()
        try:
            for batch in lookup.batches:
                if (not isinstance(batch, PreparedBatch) or type(batch.start) is not int
                        or type(batch.end) is not int or batch.start != len(intents)
                        or not batch.start < batch.end <= len(chapter.scenes)):
                    raise PreparationError('preparation_cache_changed')
                self.planner._validate_intent_records(batch.intents, chapter.scenes[batch.start:batch.end])
                request = self.planner.build_batch_request(self.story, chapter, batch.start, batch.end, intents)
                if request.request_sha256 != batch.request_sha256:
                    raise PreparationError('preparation_cache_changed')
                intents += batch.intents
        except (ChapterPlanError, StructuredResponseError):
            raise PreparationError('preparation_cache_changed') from None
        if (lookup.status == 'complete' and len(intents) != len(chapter.scenes)) or lookup.file_sha256 is None:
            raise PreparationError('preparation_cache_changed')

    async def inspect_prefixes(self) -> tuple[PrefixLookup, ...]:
        return await self._inspect_prefixes(None)

    def verify_ready_files(self, book: PreparedBook, lookups: tuple[PrefixLookup, ...]) -> None:
        chapter_ids = {chapter.id for chapter in self.story_map.chapters}
        if (book.fingerprint != self.fingerprint or set(book.plans) != chapter_ids
                or set(book.local_identities) != chapter_ids or set(book.file_hashes) != chapter_ids
                or len(lookups) != len(self.story_map.chapters)):
            raise PreparationError('preparation_cache_changed')
        for chapter, lookup in zip(self.story_map.chapters, lookups):
            self._validate_lookup(chapter, lookup)
            plan = book.plans[chapter.id]
            if (lookup.status != 'complete' or lookup.file_sha256 is None
                    or lookup.file_sha256 != book.file_hashes[chapter.id]
                    or plan.chapter_id != chapter.id or plan.source_hash != self.story.source_sha256
                    or tuple(event.scene_id for event in plan.plot_events) != tuple(s.id for s in chapter.scenes)
                    or tuple(intent.scene_id for intent in lookup.intents) != tuple(s.id for s in chapter.scenes)
                    or plan.speed != 'standard'
                    or book.local_identities[chapter.id] != self.planner.local_identity(seed=plan.seed, speed=plan.speed)):
                raise PreparationError('preparation_cache_changed')

    async def prepare(self, budget: PreparationBudget) -> PreparedBook:
        try:
            return await self._prepare(budget)
        except Exception as error:
            # Public progress carries stable codes only, never exception text.
            code = 'preparation_failed'
            if isinstance(error, PreparationError) and error.code in {
                    'preparation_budget_exhausted', 'preparation_retry_later',
                    'preparation_scene_too_large', 'preparation_cache_changed',
                    'preparation_incomplete'}:
                code = error.code
            elif isinstance(error, PreparationStorageError):
                code = 'preparation_storage_failed'
            elif isinstance(error, ChapterPlanSafetyError):
                code = 'preparation_safety_failed'
            elif isinstance(error, StructuredResponseError):
                code = 'preparation_request_failed'
            await self.publish(replace(self.progress, status='failed', error_code=code))
            raise

    async def _prepare(self, budget: PreparationBudget) -> PreparedBook:
        async def check():
            await self._check(budget)

        await check()
        initial = await self._inspect_prefixes(budget)
        confirmed_units = confirmed_chapters = 0
        for lookup in initial:
            confirmed_units += lookup.saved_units
            if lookup.status != 'complete':
                break
            confirmed_chapters += 1
        if (self.progress.saved_units > confirmed_units
                or self.progress.completed_chapters > confirmed_chapters):
            raise PreparationError('preparation_cache_changed')
        initial_saved = self.progress.saved_units
        initial_completed = self.progress.completed_chapters
        await check()
        plans, local_ids, file_hashes = {}, {}, {}
        saved_before = completed = 0
        for chapter in self.story_map.chapters:
            await check()
            lookup = await self.read(chapter)
            await check()
            self._validate_lookup(chapter, lookup)
            await self.publish(replace(self.progress, current_chapter_index=chapter.index,
                status='preparing', phase='idle', attempt=0, batch_start=None, batch_end=None,
                saved_units=max(initial_saved, saved_before + lookup.saved_units),
                completed_chapters=max(initial_completed, completed)))

            async def commit_prefix(batches, chapter=chapter):
                nonlocal lookup
                await check()
                lookup = await self.commit(chapter, batches)
                await check()
                self._validate_lookup(chapter, lookup)
                await self.publish(replace(self.progress, saved_units=max(initial_saved, saved_before + lookup.saved_units),
                    completed_chapters=max(initial_completed, completed), current_chapter_index=chapter.index, status='preparing'))

            intents = await self.planner.prepare_intents(self.story, self.story_map, chapter.id,
                prefix=lookup.batches, budget=budget, checkpoint=check,
                commit=commit_prefix, report=self.report_batch)
            await self.publish(replace(self.progress, status='validating', phase='validating',
                saved_units=max(initial_saved, saved_before + len(intents)),
                completed_chapters=max(initial_completed, completed)))
            await check()
            seed = self.seed_factory()
            plan = self.planner.resolve_intents(self.story, self.story_map, chapter.id, intents,
                                                speed='standard', seed=seed)
            await check()
            plans[chapter.id] = plan
            local_ids[chapter.id] = self.planner.local_identity(seed=seed, speed='standard')
            file_hashes[chapter.id] = lookup.file_sha256
            saved_before += len(intents)
            completed += 1
            await self.publish(replace(self.progress, saved_units=max(initial_saved, saved_before),
                completed_chapters=max(initial_completed, completed)))
        book = PreparedBook(self.fingerprint, plans, local_ids, file_hashes)
        await check()
        lookups = await self._inspect_prefixes(budget)
        self.verify_ready_files(book, lookups)
        for plan in book.plans.values():
            await check()
            self.planner.validate_plan(plan)
        await check()
        return book

    async def load_local(self, existing: PreparedBook | None = None) -> PreparedBook:
        lookups = await self.inspect_prefixes()
        if existing is not None:
            self.verify_ready_files(existing, lookups)
        elif any(lookup.status != 'complete' for lookup in lookups):
            raise PreparationError('preparation_incomplete')
        plans, local_ids, file_hashes = {}, {}, {}
        for chapter, lookup in zip(self.story_map.chapters, lookups):
            await self.checkpoint()
            if existing is not None:
                plan = existing.plans[chapter.id]
            else:
                seed = self.seed_factory()
                plan = self.planner.resolve_intents(self.story, self.story_map, chapter.id, lookup.intents,
                                                    speed='standard', seed=seed)
            self.planner.validate_plan(plan)
            plans[chapter.id] = plan
            local_ids[chapter.id] = self.planner.local_identity(seed=plan.seed, speed='standard')
            file_hashes[chapter.id] = lookup.file_sha256
        book = PreparedBook(self.fingerprint, plans, local_ids, file_hashes,
                            existing.original_plans if existing else None,
                            existing.adjusted_units if existing else 0)
        self.verify_ready_files(book, await self.inspect_prefixes())
        await self.checkpoint()
        for plan in book.plans.values():
            self.planner.validate_plan(plan)
        return book
