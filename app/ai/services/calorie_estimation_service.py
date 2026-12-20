import logging
import time
from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.errors import AIProviderError
from app.ai.prompts.image_estimation import IMAGE_MEAL_ESTIMATION_PROMPT_VERSION
from app.ai.prompts.meal_completion import MEAL_COMPLETION_PROMPT_VERSION
from app.ai.prompts.meal_estimation import TEXT_MEAL_ESTIMATION_PROMPT_VERSION
from app.ai.prompts.meal_refinement import MEAL_REFINEMENT_PROMPT_VERSION
from app.ai.prompts.meal_review import DAY_REVIEW_PROMPT_VERSION, MEAL_OCCASION_REVIEW_PROMPT_VERSION
from app.ai.prompts.menu_scan import MENU_CATEGORIES_PROMPT_VERSION, MENU_SCAN_PROMPT_VERSION
from app.ai.providers.base import BaseAIProvider
from app.ai.providers.openrouter import OpenRouterProvider
from app.ai.schemas.meal_completion import MealCompletionRequest, MealCompletionResult
from app.ai.schemas.meal_estimate import MealEstimateItem, MealEstimateResult, UserContext
from app.ai.schemas.meal_review import (
    DayReviewRequest,
    DayReviewResult,
    MealOccasionReviewRequest,
    MealOccasionReviewResult,
)
from app.ai.schemas.menu_scan import (
    MenuCategoriesAIRequest,
    MenuCategoriesAIResult,
    MenuScanAIRequest,
    MenuScanAIResult,
)
from app.ai.services.confidence_service import AIConfidenceService, bucket_confidence
from app.ai.services.inference_logger import AIInferenceLogger
from app.ai.services.speech_service import AISpeechService
from app.ai.services.stated_quantities import apply_stated_quantities
from app.ai.services.validation_service import AIValidationService
from app.ai.streaming import protocol
from app.ai.streaming.partial_parser import StreamingMealParser
from app.core.config import settings
from app.models.food_memory import UserFoodMemory
from app.repositories.food_memory import FoodMemoryRepository

logger = logging.getLogger("app.ai.calorie_estimation_service")


def _stated_text(*parts: str | None) -> str | None:
    """The person's own words for an estimate: description or photo hint,
    plus any clarification they added."""
    text = "\n".join(p.strip() for p in parts if p and p.strip())
    return text or None


class AICalorieEstimationService:
    """Orchestrator for meal calorie estimations across text, vision, and voice inputs using OpenRouter."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.inference_logger = AIInferenceLogger(db)
        self.speech_service = AISpeechService(db)
        self.food_memory = FoodMemoryRepository(db)

        # Register OpenRouter as the sole provider
        self.providers: dict[str, BaseAIProvider] = {
            "openrouter": OpenRouterProvider(),
        }

    def _get_provider(self, provider_override: str | None = None) -> BaseAIProvider:
        return self.providers["openrouter"]

    # ---- deterministic post-processing (C11 bias + C12 confidence) ----------

    @staticmethod
    def _apply_bias(result: MealEstimateResult, user_context: UserContext | None, channel: str) -> None:
        """C11: shift a fresh estimate by the user's systematic per-source bias.
        Never applied to clarifications or empty estimates."""
        if result.needs_clarification or result.estimated_calories <= 0:
            return
        if not user_context or not user_context.correction_bias_by_source:
            return
        frac = user_context.correction_bias_by_source.get(channel)
        if not frac:
            return

        mult = 1 + frac
        result.estimated_calories = max(0, round(result.estimated_calories * mult))
        for it in result.items:
            if it.calories_per_100g is not None:
                it.calories_per_100g = round(it.calories_per_100g * mult, 1)
            it.estimated_calories = max(0, round(it.estimated_calories * mult))
            for attr in ("protein_g", "carbs_g", "fat_g"):
                val = getattr(it, attr)
                if val is not None:
                    setattr(it, attr, round(val * mult, 1))
        for attr in (
            "total_protein_g",
            "total_carbs_g",
            "total_fat_g",
            "estimated_min_calories",
            "estimated_max_calories",
        ):
            val = getattr(result, attr)
            if val is not None:
                setattr(result, attr, round(val * mult, 1) if "_g" in attr else round(val * mult))
        result.assumptions.append("Adjusted for your recent correction trend.")
        result.bias_applied = True

    def _finalize(
        self,
        result: MealEstimateResult,
        user_context: UserContext | None,
        channel: str,
        transcription_confidence: str | None = None,
        stated_text: str | None = None,
    ) -> MealEstimateResult:
        # The channel is the source of truth for both bias and confidence base.
        result.source_type = channel  # type: ignore[assignment]
        # Amounts the person wrote are facts: put them back before any
        # statistical adjustment (see app.ai.services.stated_quantities).
        # In shadow mode the check runs on a copy: the estimate is unchanged
        # and only the report (what would have changed) is logged.
        mode = settings.STATED_QUANTITY_LOCK
        if mode != "off" and stated_text:
            target = result if mode == "enforce" else result.model_copy(deep=True)
            report = apply_stated_quantities(stated_text, target)
            if report.stated:
                result.stated_quantity_report = {"mode": mode, **report.as_json()}
                if report.enforced or report.unresolved:
                    logger.info(
                        "event=stated_quantity_check mode=%s enforced=%s unresolved=%s",
                        mode,
                        report.enforced,
                        report.unresolved,
                    )
        self._apply_bias(result, user_context, channel)
        score = AIConfidenceService.compute(result, transcription_confidence=transcription_confidence)
        result.confidence_score = score
        result.confidence = bucket_confidence(score)  # type: ignore[assignment]
        return result

    # ---- pre-inference cache (C3) -------------------------------------------

    @staticmethod
    def _synthesize_from_memory(memory: UserFoodMemory, channel: str) -> MealEstimateResult:
        """Build a result from a user-confirmed food memory — no LLM, no jitter."""
        cal = memory.learned_calories
        items: list[MealEstimateItem] = []
        for snap in memory.items_snapshot or []:
            items.append(
                MealEstimateItem(
                    name=snap.get("name", memory.display_name),
                    quantity_estimate=snap.get("quantity_estimate"),
                    weight_grams=snap.get("weight_grams"),
                    calories_per_100g=snap.get("calories_per_100g"),
                    protein_g=snap.get("protein_g"),
                    carbs_g=snap.get("carbs_g"),
                    fat_g=snap.get("fat_g"),
                    estimated_calories=snap.get("estimated_calories", 0) or 0,
                )
            )
        return MealEstimateResult(
            meal_name=memory.display_name,
            estimated_calories=cal,
            estimated_min_calories=round(cal * 0.95),
            estimated_max_calories=round(cal * 1.05),
            confidence="high",
            confidence_score=0.9,
            source_type=channel,  # type: ignore[arg-type]
            items=items,
            assumptions=["Served from your confirmed history."],
            needs_clarification=False,
            total_protein_g=memory.protein_g,
            total_carbs_g=memory.carbs_g,
            total_fat_g=memory.fat_g,
            model_name="cache",
            prompt_version="food_memory_cache_v1",
            raw_output=None,
            latency_ms=0,
        )

    async def _try_cache(self, user_id: int, text: str, channel: str) -> MealEstimateResult | None:
        if not settings.FOOD_MEMORY_CACHE_ENABLED:
            return None
        try:
            memory = await self.food_memory.get_cached_match(user_id, text)
        except Exception as e:
            logger.warning(f"Food-memory cache lookup failed: {e}")
            return None
        if memory is None:
            return None

        result = self._synthesize_from_memory(memory, channel)
        # Log a cache-served row so analytics don't show a phantom drop in calls (C3 verdict).
        await self.inference_logger.log_call(
            user_id=user_id,
            provider="cache",
            model_name="food_memory_cache",
            prompt_version="food_memory_cache_v1",
            input_type=f"{channel}_cache",
            raw_input=text,
            raw_output=f"memory_id={memory.id}",
            latency_ms=0,
            success=True,
            result=result,
        )
        logger.info(f"Food-memory cache hit for user {user_id} (memory_id={memory.id}); skipped LLM.")
        return result

    # ---- public API ---------------------------------------------------------

    async def estimate_from_text(
        self,
        text: str,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
        *,
        is_voice: bool = False,
        channel: str = "text",
        transcription_confidence: str | None = None,
        additional_context: str | None = None,
    ) -> MealEstimateResult:
        # 1. Pre-inference cache: serve confirmed repeat foods without an LLM call.
        if user_id is not None and not (additional_context and additional_context.strip()):
            cached = await self._try_cache(user_id, text, channel)
            if cached is not None:
                return cached

        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.estimate_meal_from_text(
                text,
                user_context,
                is_voice=is_voice,
                additional_context=additional_context,
            )
            raw_output = raw_result.raw_output

            validated_result = AIValidationService.validate_and_normalize_estimate(raw_result)
            self._finalize(
                validated_result,
                user_context,
                channel,
                transcription_confidence,
                stated_text=_stated_text(text, additional_context),
            )
            success = True
            return validated_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in estimate_from_text: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = (
                raw_result.prompt_version if raw_result is not None else TEXT_MEAL_ESTIMATION_PROMPT_VERSION
            )
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=settings.OPENROUTER_TEXT_MODEL,
                prompt_version=prompt_version,
                input_type="voice" if is_voice else "text",
                raw_input=(
                    f"{text}\n\nAdditional context: {additional_context.strip()}"
                    if additional_context and additional_context.strip()
                    else text
                ),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
                finish_reason=raw_result.finish_reason if raw_result is not None else None,
                result=validated_result if success else None,
            )

    async def estimate_from_image(
        self,
        image_url: str,
        user_context: UserContext | None = None,
        optional_hint: str | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
        additional_context: str | None = None,
    ) -> MealEstimateResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.estimate_meal_from_image(
                image_url,
                user_context,
                optional_hint,
                additional_context=additional_context,
            )
            raw_output = raw_result.raw_output

            validated_result = AIValidationService.validate_and_normalize_estimate(raw_result)
            self._finalize(
                validated_result,
                user_context,
                "photo",
                stated_text=_stated_text(optional_hint, additional_context),
            )
            success = True
            return validated_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in estimate_from_image: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = (
                raw_result.prompt_version if raw_result is not None else IMAGE_MEAL_ESTIMATION_PROMPT_VERSION
            )
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=settings.OPENROUTER_IMAGE_MODEL,
                prompt_version=prompt_version,
                input_type="photo",
                raw_input=(
                    f"Image URL: {image_url} | Hint: {optional_hint or 'None'} | "
                    f"Additional context: {additional_context or 'None'}"
                ),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
                finish_reason=raw_result.finish_reason if raw_result is not None else None,
                result=validated_result if success else None,
            )

    async def estimate_from_voice(
        self,
        audio_url: str,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
        additional_context: str | None = None,
    ) -> tuple[str, MealEstimateResult]:
        """Transcribes the voice input first, then runs the text calorie estimation pipeline."""
        # 1. Transcribe voice audio
        transcription_result = await self.speech_service.transcribe_audio(
            audio_url=audio_url,
            user_id=user_id,
            provider_override=provider_override,
        )
        transcript = transcription_result.transcript

        # 2. Estimate from the transcript. Cache may serve it without the second
        #    LLM call; the ASR flag stops the model dead-ending on disfluencies;
        #    the transcription confidence caps the final estimate confidence.
        estimation_result = await self.estimate_from_text(
            text=transcript,
            user_context=user_context,
            user_id=user_id,
            provider_override=provider_override,
            is_voice=True,
            channel="voice",
            transcription_confidence=transcription_result.confidence,
            additional_context=additional_context,
        )
        if transcription_result.inference_log_id is not None:
            estimation_result.linked_inference_log_ids.append(transcription_result.inference_log_id)

        return transcript, estimation_result

    # ---- streaming API -------------------------------------------------------
    #
    # These mirror the blocking estimators but yield NDJSON *preview* protocol
    # events (status/meal_name/item) as the model streams, then a single
    # internal ``{"type": "__complete__", "result": MealEstimateResult}`` once
    # the full response is parsed, validated, and finalized. The caller (route
    # or photo worker) owns persistence and turns __complete__ into a `done`.
    #
    # Contract: previews are best-effort. The authoritative result is ALWAYS
    # built from a full parse of the accumulated text (provider._parse_and_build
    # _meal, which includes deterministic recovery + paid repair), regardless of
    # whether the incremental parser latched off mid-stream.

    @staticmethod
    def _item_preview(it: MealEstimateItem) -> dict:
        return {
            "name": it.name,
            "quantity_estimate": it.quantity_estimate,
            "weight_grams": it.weight_grams,
            "calories_per_100g": it.calories_per_100g,
            "protein_g": it.protein_g,
            "carbs_g": it.carbs_g,
            "fat_g": it.fat_g,
            "estimated_calories": it.estimated_calories,
        }

    def _replay_result_as_previews(self, result: MealEstimateResult) -> list[dict]:
        events: list[dict] = []
        if result.meal_name and result.meal_name.strip():
            events.append(protocol.meal_name(result.meal_name))
        for idx, it in enumerate(result.items):
            events.append(protocol.item(idx, self._item_preview(it)))
        return events

    async def stream_estimate_from_text(
        self,
        text: str,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        *,
        is_voice: bool = False,
        channel: str = "text",
        transcription_confidence: str | None = None,
        additional_context: str | None = None,
    ) -> AsyncIterator[dict]:
        # 1. Pre-inference cache: serve confirmed repeat foods with no LLM call,
        #    replaying its items as previews so the UI still animates.
        if user_id is not None and not (additional_context and additional_context.strip()):
            cached = await self._try_cache(user_id, text, channel)
            if cached is not None:
                for ev in self._replay_result_as_previews(cached):
                    yield ev
                yield {"type": "__complete__", "result": cached}
                return

        provider: OpenRouterProvider = self.providers["openrouter"]  # type: ignore[assignment]
        parser = StreamingMealParser()
        raw_text = ""
        usage: dict | None = None
        latency_ms: int = 0
        finish_reason: str | None = None
        item_index = 0
        start_time = time.perf_counter()
        success = False
        error_msg = None
        raw_output = None
        timing: dict | None = None
        provider_started_ms = 0

        try:
            try:
                provider_started_ms = int((time.perf_counter() - start_time) * 1000)
                async for ev in provider.stream_meal_from_text(
                    text, user_context, is_voice=is_voice, additional_context=additional_context
                ):
                    if "delta" in ev:
                        raw_text += ev["delta"]
                        for kind, val in parser.feed(ev["delta"]):
                            if kind == "meal_name":
                                yield protocol.meal_name(val)  # type: ignore[arg-type]
                            elif kind == "item":
                                yield protocol.item(item_index, val)  # type: ignore[arg-type]
                                item_index += 1
                    elif "meta" in ev:
                        meta = ev["meta"]
                        usage = meta.get("usage")
                        latency_ms = meta.get("latency_ms") or 0
                        raw_text = meta.get("raw_text") or raw_text
                        finish_reason = meta.get("finish_reason")
                        timing = dict(meta.get("timing") or {})
                        timing["before_provider_ms"] = provider_started_ms
            except AIProviderError as exc:
                if exc.details.get("retryable") is not True:
                    raise
                logger.warning("Text stream interrupted; falling back to a non-streaming estimate.")
                fallback = await provider.estimate_meal_from_text(
                    text,
                    user_context,
                    is_voice=is_voice,
                    additional_context=additional_context,
                )
                raw_output = fallback.raw_output
                usage = fallback.token_usage
                validated = AIValidationService.validate_and_normalize_estimate(fallback)
                self._finalize(
                    validated,
                    user_context,
                    channel,
                    transcription_confidence,
                    stated_text=_stated_text(text, additional_context),
                )
                success = True
                yield {"type": "__complete__", "result": validated}
                return

            raw_output = raw_text
            raw_result = await provider._parse_and_build_meal(
                raw_text,
                latency_ms,
                usage,
                source_type="text",
                model=settings.OPENROUTER_TEXT_MODEL,
                prompt_version=TEXT_MEAL_ESTIMATION_PROMPT_VERSION,
                finish_reason=finish_reason,
            )
            validated = AIValidationService.validate_and_normalize_estimate(raw_result)
            validated.provider_timing = timing
            self._finalize(
                validated,
                user_context,
                channel,
                transcription_confidence,
                stated_text=_stated_text(text, additional_context),
            )
            success = True
            yield {"type": "__complete__", "result": validated}
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in stream_estimate_from_text: {e}")
            raise
        finally:
            total_latency = int((time.perf_counter() - start_time) * 1000)
            try:
                await self.inference_logger.log_call(
                    user_id=user_id,
                    provider="openrouter",
                    model_name=settings.OPENROUTER_TEXT_MODEL,
                    prompt_version=TEXT_MEAL_ESTIMATION_PROMPT_VERSION,
                    input_type="voice_stream" if is_voice else "text_stream",
                    raw_input=(
                        f"{text}\n\nAdditional context: {additional_context.strip()}"
                        if additional_context and additional_context.strip()
                        else text
                    ),
                    raw_output=str(raw_output) if raw_output else None,
                    latency_ms=total_latency,
                    success=success,
                    error_message=error_msg,
                    token_usage=usage,
                    finish_reason=finish_reason or (validated.finish_reason if success else None),
                    result=validated if success else None,
                )
            except Exception as log_err:  # logging must never break the stream
                logger.warning(f"Stream inference log failed: {log_err}")

    async def stream_estimate_from_image(
        self,
        image_url: str,
        user_context: UserContext | None = None,
        optional_hint: str | None = None,
        user_id: int | None = None,
        additional_context: str | None = None,
    ) -> AsyncIterator[dict]:
        provider: OpenRouterProvider = self.providers["openrouter"]  # type: ignore[assignment]
        parser = StreamingMealParser()
        raw_text = ""
        usage: dict | None = None
        latency_ms: int = 0
        finish_reason: str | None = None
        item_index = 0
        start_time = time.perf_counter()
        success = False
        error_msg = None
        raw_output = None
        timing: dict | None = None
        provider_started_ms = 0

        try:
            try:
                provider_started_ms = int((time.perf_counter() - start_time) * 1000)
                async for ev in provider.stream_meal_from_image(
                    image_url, user_context, optional_hint, additional_context=additional_context
                ):
                    if "delta" in ev:
                        raw_text += ev["delta"]
                        for kind, val in parser.feed(ev["delta"]):
                            if kind == "meal_name":
                                yield protocol.meal_name(val)  # type: ignore[arg-type]
                            elif kind == "item":
                                yield protocol.item(item_index, val)  # type: ignore[arg-type]
                                item_index += 1
                    elif "meta" in ev:
                        meta = ev["meta"]
                        usage = meta.get("usage")
                        latency_ms = meta.get("latency_ms") or 0
                        raw_text = meta.get("raw_text") or raw_text
                        finish_reason = meta.get("finish_reason")
                        timing = dict(meta.get("timing") or {})
                        timing["before_provider_ms"] = provider_started_ms
            except AIProviderError as exc:
                if exc.details.get("retryable") is not True:
                    raise
                logger.warning("Image stream interrupted; falling back to a non-streaming estimate.")
                fallback = await provider.estimate_meal_from_image(
                    image_url,
                    user_context,
                    optional_hint,
                    additional_context=additional_context,
                )
                raw_output = fallback.raw_output
                usage = fallback.token_usage
                validated = AIValidationService.validate_and_normalize_estimate(fallback)
                self._finalize(
                    validated,
                    user_context,
                    "photo",
                    stated_text=_stated_text(optional_hint, additional_context),
                )
                success = True
                yield {"type": "__complete__", "result": validated}
                return

            raw_output = raw_text
            raw_result = await provider._parse_and_build_meal(
                raw_text,
                latency_ms,
                usage,
                source_type="photo",
                model=settings.OPENROUTER_IMAGE_MODEL,
                prompt_version=IMAGE_MEAL_ESTIMATION_PROMPT_VERSION,
                finish_reason=finish_reason,
            )
            validated = AIValidationService.validate_and_normalize_estimate(raw_result)
            validated.provider_timing = timing
            self._finalize(
                validated,
                user_context,
                "photo",
                stated_text=_stated_text(optional_hint, additional_context),
            )
            success = True
            yield {"type": "__complete__", "result": validated}
        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in stream_estimate_from_image: {e}")
            raise
        finally:
            total_latency = int((time.perf_counter() - start_time) * 1000)
            try:
                await self.inference_logger.log_call(
                    user_id=user_id,
                    provider="openrouter",
                    model_name=settings.OPENROUTER_IMAGE_MODEL,
                    prompt_version=IMAGE_MEAL_ESTIMATION_PROMPT_VERSION,
                    input_type="photo_stream",
                    raw_input=f"Image URL: {image_url} | Hint: {optional_hint or 'None'}",
                    raw_output=str(raw_output) if raw_output else None,
                    latency_ms=total_latency,
                    success=success,
                    error_message=error_msg,
                    token_usage=usage,
                    finish_reason=finish_reason or (validated.finish_reason if success else None),
                    result=validated if success else None,
                )
            except Exception as log_err:
                logger.warning(f"Stream inference log failed: {log_err}")

    async def refine_estimate(
        self,
        meal_snapshot: dict,
        user_refinement: str,
        source_type: str,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
        model: str | None = None,
        input_type: str = "meal_refinement",
    ) -> MealEstimateResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.refine_meal_estimate(
                meal_snapshot,
                user_refinement,
                source_type,
                user_context,
                model=model,
            )
            raw_output = raw_result.raw_output
            validated_result = AIValidationService.validate_and_normalize_estimate(raw_result)
            validated_result.source_type = source_type  # type: ignore[assignment]
            score = AIConfidenceService.compute(validated_result)
            validated_result.confidence_score = score
            validated_result.confidence = bucket_confidence(score)  # type: ignore[assignment]
            validated_result.ai_summary = raw_result.ai_summary
            validated_result.changes_made = raw_result.changes_made
            success = True
            return validated_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in refine_estimate: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = raw_result.prompt_version if raw_result is not None else MEAL_REFINEMENT_PROMPT_VERSION
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=model or settings.OPENROUTER_TEXT_MODEL,
                prompt_version=prompt_version,
                input_type=input_type,
                raw_input=f"Snapshot: {meal_snapshot}\n\nUser refinement: {user_refinement}",
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
                finish_reason=raw_result.finish_reason if raw_result is not None else None,
                result=validated_result if success else None,
            )

    async def suggest_meal_completion(
        self,
        completion_req: MealCompletionRequest,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
    ) -> MealCompletionResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.suggest_meal_completion(completion_req, user_context)
            raw_output = raw_result.raw_output
            success = True
            return raw_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in suggest_meal_completion: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = raw_result.prompt_version if raw_result is not None else MEAL_COMPLETION_PROMPT_VERSION
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=settings.OPENROUTER_TEXT_MODEL,
                prompt_version=prompt_version,
                input_type="meal_completion",
                raw_input=completion_req.model_dump_json(),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
            )

    async def extract_menu_categories(
        self,
        menu_req: MenuCategoriesAIRequest,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
    ) -> MenuCategoriesAIResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.extract_menu_categories(menu_req, user_context)
            raw_output = raw_result.raw_output
            success = True
            return raw_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in extract_menu_categories: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = raw_result.prompt_version if raw_result is not None else MENU_CATEGORIES_PROMPT_VERSION
            has_media = bool(menu_req.image_urls or menu_req.menu_data_uris)
            model_name = (
                raw_result.model_name
                if raw_result is not None
                else (settings.OPENROUTER_IMAGE_MODEL if has_media else settings.OPENROUTER_TEXT_MODEL)
            )
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=model_name,
                prompt_version=prompt_version,
                input_type="menu_categories",
                raw_input=menu_req.model_dump_json(exclude={"menu_data_uris"}),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
            )

    async def scan_menu(
        self,
        menu_req: MenuScanAIRequest,
        user_context: UserContext | None = None,
        user_id: int | None = None,
        provider_override: str | None = None,
    ) -> MenuScanAIResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.scan_menu(menu_req, user_context)
            raw_output = raw_result.raw_output
            success = True
            return raw_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in scan_menu: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = raw_result.prompt_version if raw_result is not None else MENU_SCAN_PROMPT_VERSION
            has_media = bool(menu_req.image_urls or menu_req.menu_data_uris)
            model_name = (
                raw_result.model_name
                if raw_result is not None
                else (settings.OPENROUTER_IMAGE_MODEL if has_media else settings.OPENROUTER_TEXT_MODEL)
            )
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=model_name,
                prompt_version=prompt_version,
                input_type="menu_scan",
                raw_input=menu_req.model_dump_json(exclude={"menu_data_uris"}),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
            )

    async def review_meal_occasion(
        self,
        review_req: MealOccasionReviewRequest,
        user_context: UserContext | None = None,
        locale: str = "en",
        user_id: int | None = None,
        provider_override: str | None = None,
    ) -> MealOccasionReviewResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.review_meal_occasion(review_req, user_context, locale)
            raw_output = raw_result.raw_output
            success = True
            return raw_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in review_meal_occasion: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = (
                raw_result.prompt_version if raw_result is not None else MEAL_OCCASION_REVIEW_PROMPT_VERSION
            )
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=settings.OPENROUTER_TEXT_MODEL,
                prompt_version=prompt_version,
                input_type="meal_occasion_review",
                raw_input=review_req.model_dump_json(),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
            )

    async def review_day(
        self,
        review_req: DayReviewRequest,
        user_context: UserContext | None = None,
        locale: str = "en",
        user_id: int | None = None,
        provider_override: str | None = None,
    ) -> DayReviewResult:
        provider = self._get_provider(provider_override)
        start_time = time.perf_counter()
        success = False
        raw_result = None
        raw_output = None
        error_msg = None

        try:
            raw_result = await provider.review_day(review_req, user_context, locale)
            raw_output = raw_result.raw_output
            success = True
            return raw_result

        except Exception as e:
            error_msg = str(e)
            logger.error(f"Error in review_day: {e}")
            raise e
        finally:
            latency_ms = int((time.perf_counter() - start_time) * 1000)
            prompt_version = raw_result.prompt_version if raw_result is not None else DAY_REVIEW_PROMPT_VERSION
            await self.inference_logger.log_call(
                user_id=user_id,
                provider=provider.provider_name,
                model_name=settings.OPENROUTER_TEXT_MODEL,
                prompt_version=prompt_version,
                input_type="day_review",
                raw_input=review_req.model_dump_json(),
                raw_output=str(raw_output) if raw_output else None,
                latency_ms=latency_ms,
                success=success,
                error_message=error_msg,
                token_usage=raw_result.token_usage if raw_result is not None else None,
            )
