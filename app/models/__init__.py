from app.models.admin import AdminAuditLog, UserDeletionJob
from app.models.ai_usage import UserAiUsage
from app.models.app_feedback import AppFeedback
from app.models.app_setting import AppSetting
from app.models.barcode_product import BarcodeProduct
from app.models.base import Base
from app.models.burned_calories import BurnedCalories
from app.models.daily_summary import DailySummary
from app.models.food_memory import UserFoodMemory
from app.models.inference import AIInferenceLog
from app.models.ingredient_image import IngredientImage
from app.models.ingredient_translation import IngredientTranslation
from app.models.insight import (
    DetectedPattern,
    InsightAnalyticsEvent,
    InsightNotificationDelivery,
    InsightNotificationPreference,
    InsightSnapshot,
    ProactiveInsight,
    ProactiveInsightEvent,
    UserInsightVersion,
)
from app.models.meal import Meal, MealItem, MealRevision
from app.models.meal_analysis import MealAnalysisJob
from app.models.meal_micronutrients import MealMicronutrients
from app.models.meal_share import MealShare
from app.models.memory import (
    MemoryBelief,
    MemoryBeliefRevision,
    MemoryEvidence,
    MemoryMoment,
    MemoryNarrative,
    MemorySuppression,
)
from app.models.onboarding_event import OnboardingEvent
from app.models.promo_code import PromoCode, PromoCodeAttempt, PromoCodeRedemption
from app.models.push_device import PushDevice
from app.models.revenuecat_event import RevenueCatEvent, RevenueCatSubscriberSnapshot
from app.models.scan_review import ScanReview
from app.models.user import User
from app.models.user_consent import UserConsent
from app.models.weight_entry import WeightEntry

__all__ = [
    "Base",
    "OnboardingEvent",
    "AppSetting",
    "AppFeedback",
    "AdminAuditLog",
    "UserDeletionJob",
    "User",
    "UserConsent",
    "Meal",
    "MealItem",
    "MealMicronutrients",
    "MealShare",
    "MealRevision",
    "MealAnalysisJob",
    "BarcodeProduct",
    "UserAiUsage",
    "PromoCode",
    "PushDevice",
    "PromoCodeRedemption",
    "PromoCodeAttempt",
    "BurnedCalories",
    "DailySummary",
    "WeightEntry",
    "AIInferenceLog",
    "IngredientImage",
    "IngredientTranslation",
    "ScanReview",
    "UserInsightVersion",
    "DetectedPattern",
    "InsightSnapshot",
    "ProactiveInsightEvent",
    "ProactiveInsight",
    "InsightNotificationPreference",
    "InsightNotificationDelivery",
    "InsightAnalyticsEvent",
    "UserFoodMemory",
    "MemoryBelief",
    "MemoryBeliefRevision",
    "MemoryMoment",
    "MemoryEvidence",
    "MemoryNarrative",
    "MemorySuppression",
    "RevenueCatEvent",
    "RevenueCatSubscriberSnapshot",
]
