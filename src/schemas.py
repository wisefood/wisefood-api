"""
Pydantic schemas for API request/response validation (no forward refs)
- No `from __future__ import annotations`
- Define classes in dependency order (profile -> member -> household)
- No `.model_rebuild()` calls needed
"""

import json as _json
import os
import re
from datetime import date as DateType, datetime
from enum import Enum
from typing import Any, ClassVar, Dict, List, Literal, Optional

from pydantic import EmailStr, BaseModel, Field, ConfigDict, field_validator, model_validator

from allergens import ALLERGEN_FIELD_DESCRIPTION, normalize_allergen_names


# ------- Input bounds (GW-11) -------
#
# Bodies that end up in a model prompt or in a database row are bounded here,
# well above anything the UI sends: an unbounded string or list in such a body
# was a way to send megabytes to a paid model within a guest's daily budget, or
# to grow Postgres without limit.

#: Stored free-form JSON (profile preferences, household metadata).
JSON_SMALL_BYTES = 64 * 1024
#: A saved adapted recipe: the card, its lines and the simulated nutrition.
JSON_ADAPTED_RECIPE_BYTES = 512 * 1024
#: The /recipes/profile response sent back for /recipes/adapt.
JSON_ANALYSIS_BYTES = 1024 * 1024


def _json_size(value: Any) -> int:
    return len(_json.dumps(value, default=str, separators=(",", ":")))


def _cap_json(value: Any, limit: int, what: str) -> Any:
    if value is not None and _json_size(value) > limit:
        raise ValueError(f"{what} is too large (at most {limit // 1024} KB)")
    return value


class _BoundedLists(BaseModel):
    """Every list field: at most MAX_LIST_ITEMS entries, and every string in
    it at most MAX_ITEM_CHARS characters."""

    MAX_LIST_ITEMS: ClassVar[int] = 50
    MAX_ITEM_CHARS: ClassVar[int] = 200

    @field_validator("*", mode="after")
    @classmethod
    def _bounded_lists(cls, value):
        if isinstance(value, list):
            if len(value) > cls.MAX_LIST_ITEMS:
                raise ValueError(f"at most {cls.MAX_LIST_ITEMS} entries")
            for item in value:
                if isinstance(item, str) and len(item) > cls.MAX_ITEM_CHARS:
                    raise ValueError(f"entries are at most {cls.MAX_ITEM_CHARS} characters")
        return value


# ------- System Schemas -------
class SearchSchema(BaseModel):
    q: Optional[str] = Field(default=None, description="Search query string")
    limit: int = Field(default=10, ge=1, le=100, description="Maximum number of results to return")
    offset: int = Field(default=0, ge=0, description="Number of results to skip for pagination")
    fl: Optional[List[str]] = Field(default=None, description="List of fields to include in the response")
    fq: Optional[List[str]] = Field(default=None, description="List of filter queries (e.g., 'status:active')")
    sort: Optional[str] = Field(default=None, description="Sort order (e.g., 'created_at desc')")
    fields: Optional[List[str]] = Field(default=None, description="List of fields to aggregate for faceting")

class LoginSchema(BaseModel):
    username: str = Field(..., max_length=256, description="Username or email")
    password: str = Field(..., max_length=1024, description="Password")

class MTMSchema(BaseModel):
    client_id: str = Field(..., max_length=128, description="Client ID")
    client_secret: str = Field(..., max_length=1024, description="Client Secret")

# ---------- Enums ----------
class AgeGroupEnum(str, Enum):
    """Age groups for household members"""
    child = "child"
    teen = "teen"
    adult = "adult"
    senior = "senior"
    young_adult = "young_adult"
    middle_aged = "middle_aged"
    baby = "baby"


class DietaryGroupEnum(str, Enum):
    """Dietary preferences and restrictions"""
    OMNIVORE = "omnivore"
    VEGETARIAN = "vegetarian"
    LACTO_VEGETARIAN = "lacto_vegetarian"
    OVO_VEGETARIAN = "ovo_vegetarian"
    LACTO_OVO_VEGETARIAN = "lacto_ovo_vegetarian"
    PESCATARIAN = "pescatarian"
    VEGAN = "vegan"
    RAW_VEGAN = "raw_vegan"
    PLANT_BASED = "plant_based"
    FLEXITARIAN = "flexitarian"
    HALAL = "halal"
    KOSHER = "kosher"
    JAIN = "jain"
    BUDDHIST_VEGETARIAN = "buddhist_vegetarian"
    GLUTEN_FREE = "gluten_free"
    NUT_FREE = "nut_free"
    PEANUT_FREE = "peanut_free"
    DAIRY_FREE = "dairy_free"
    EGG_FREE = "egg_free"
    SOY_FREE = "soy_free"
    SHELLFISH_FREE = "shellfish_free"
    FISH_FREE = "fish_free"
    SESAME_FREE = "sesame_free"
    LOW_CARB = "low_carb"
    LOW_FAT = "low_fat"
    LOW_SODIUM = "low_sodium"
    SUGAR_FREE = "sugar_free"
    NO_ADDED_SUGAR = "no_added_sugar"
    HIGH_PROTEIN = "high_protein"
    HIGH_FIBER = "high_fiber"
    LOW_CHOLESTEROL = "low_cholesterol"
    LOW_CALORIE = "low_calorie"
    KETO = "keto"
    PALEO = "paleo"
    WHOLE30 = "whole30"
    MEDITERRANEAN = "mediterranean"
    DIABETIC_FRIENDLY = "diabetic_friendly"


class RecipeRegionEnum(str, Enum):
    """Supported nutrition regions for recipe lookups.

    Mirrors the recipe backend's regional nutrition sources: three regional
    composition tables plus EU as the global one. US is absent because the v4
    regional API dropped USDA as a nutrition source -- it survives there only
    for portion weights, which callers never select.
    """
    IE = "IE"
    HU = "HU"
    EU = "EU"
    SI = "SI"


# ---------- Household Member Profile Schemas ----------
class HouseholdMemberProfileBase(_BoundedLists):
    nutritional_preferences: Optional[Dict[str, Any]] = Field(default_factory=dict)
    dietary_groups: Optional[List[DietaryGroupEnum]] = Field(default_factory=list)
    allergies: Optional[List[str]] = Field(
        default_factory=list, description=ALLERGEN_FIELD_DESCRIPTION
    )
    properties: Optional[Dict[str, Any]] = Field(default_factory=dict)

    # The profile is a safety input: RecipeWrangler compares these strings
    # exactly against its graph, so they are folded to the shared vocabulary
    # here, where every writer (the UI, FoodChat's memory flow, the client
    # library) passes through, instead of in each of them.
    @field_validator("allergies", mode="after")
    @classmethod
    def _canonical_allergies(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)

    @field_validator("nutritional_preferences", "properties", mode="after")
    @classmethod
    def _small_json(cls, value):
        return _cap_json(value, JSON_SMALL_BYTES, "this field")


class HouseholdMemberProfileCreate(HouseholdMemberProfileBase):
    pass


class HouseholdMemberProfileUpdate(_BoundedLists):
    nutritional_preferences: Optional[Dict[str, Any]] = None
    dietary_groups: Optional[List[DietaryGroupEnum]] = None
    allergies: Optional[List[str]] = Field(default=None, description=ALLERGEN_FIELD_DESCRIPTION)
    properties: Optional[Dict[str, Any]] = None

    @field_validator("allergies", mode="after")
    @classmethod
    def _canonical_allergies(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)

    @field_validator("nutritional_preferences", "properties", mode="after")
    @classmethod
    def _small_json(cls, value):
        return _cap_json(value, JSON_SMALL_BYTES, "this field")


class HouseholdMemberProfileResponse(HouseholdMemberProfileBase):
    id: str
    household_member_id: str
    created_at: datetime
    updated_at: datetime

    # Pydantic v2 style (equivalent to v1's Config.from_attributes = True)
    model_config = ConfigDict(from_attributes=True)


# ---------- Household Member Schemas ----------
class HouseholdMemberBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    age_group: AgeGroupEnum
    image_url: Optional[str] = None

    @field_validator("age_group", mode="before")
    @classmethod
    def _norm_age_group(cls, v):
        return v.strip().lower()

class HouseholdMemberCreate(HouseholdMemberBase):
    profile: Optional[HouseholdMemberProfileCreate] = None


class HouseholdMemberCreateWithHousehold(HouseholdMemberBase):
    """Schema for creating a member with explicit household_id"""
    household_id: str = Field(..., description="The household this member belongs to")
    profile: Optional[HouseholdMemberProfileCreate] = None


class HouseholdMemberUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    age_group: Optional[AgeGroupEnum] = None
    image_url: Optional[str] = None
    # Allow partial update of the nested profile if your PATCH endpoint accepts it
    profile: Optional[HouseholdMemberProfileUpdate] = None


class HouseholdMemberResponse(HouseholdMemberBase):
    id: str
    household_id: str
    joined_at: datetime
    profile: Optional[HouseholdMemberProfileResponse] = None

    model_config = ConfigDict(from_attributes=True)


# ---------- Member Favorite Schemas ----------
class MemberFavoriteResponse(BaseModel):
    recipe_id: str = Field(..., min_length=1, max_length=128, description="Opaque RecipeWrangler recipe id")
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MemberFavoriteDeleteResponse(BaseModel):
    deleted: bool = Field(..., description="Whether a favorite was removed")


# ---------- Member Saved Item (Library) Schemas ----------
SavedItemType = Literal["recipe", "article", "guide", "textbook"]


class MemberSavedItemResponse(BaseModel):
    item_type: SavedItemType
    item_ref: str = Field(
        ...,
        min_length=1,
        max_length=512,
        description="Opaque recipe id (recipe) or urn:<type>:<slug> (literature).",
    )
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MemberSavedItemListResponse(BaseModel):
    member_id: str
    count: int
    saved_items: List[MemberSavedItemResponse] = Field(default_factory=list)


class MemberSavedItemDeleteResponse(BaseModel):
    deleted: bool = Field(..., description="Whether a saved item was removed")


# ---------- Member Adapted Recipe Schemas ----------
class MemberAdaptedRecipeStoreRequest(BaseModel):
    """Body for saving a member's adapted version of a recipe (upsert)."""
    title: Optional[str] = Field(
        default=None, max_length=512,
        description="Display title of the adapted recipe",
    )
    payload: Dict[str, Any] = Field(
        ...,
        description="Adapted recipe content: ingredients with the swap/reduce "
                    "applied, applied-suggestion metadata, simulated nutrition",
    )

    @field_validator("payload", mode="after")
    @classmethod
    def _bounded_payload(cls, value):
        return _cap_json(value, JSON_ADAPTED_RECIPE_BYTES, "payload")


class MemberAdaptedRecipeResponse(BaseModel):
    recipe_id: str = Field(..., min_length=1, max_length=128, description="Original opaque RecipeWrangler recipe id")
    title: Optional[str] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MemberAdaptedRecipeDeleteResponse(BaseModel):
    deleted: bool = Field(..., description="Whether an adapted recipe was removed")


# ---------- User Consent Schemas ----------
class UserConsentCreate(BaseModel):
    """
    Body for recording a consent acceptance for the current Keycloak user.

    The user_id is never taken from the body — it always comes from the
    authenticated token's `sub` claim. The recorded consent covers cookies
    and the processing of personal information solely for the provision of
    the service (purpose limitation).
    """

    consent_type: str = Field(
        "service_data_processing",
        min_length=1,
        max_length=64,
        description="Kind of consent being granted",
    )
    version: str = Field(
        ...,
        min_length=1,
        max_length=16,
        description="Version of the consent text the user accepted (e.g. '1.0')",
    )


class UserConsentStatus(BaseModel):
    """
    Latest consent state for a user and consent type.

    granted=False (with null version/granted_at) means the user has never
    accepted this consent type. Consent covers processing solely for the
    provision of the service.
    """

    granted: bool = Field(..., description="Whether the user has recorded this consent")
    consent_type: str = Field(..., description="Kind of consent")
    version: Optional[str] = Field(None, description="Accepted consent text version, if any")
    granted_at: Optional[datetime] = Field(None, description="When consent was last granted, if ever")


class UserConsentRecord(BaseModel):
    """
    A stored consent acceptance (one append-only ledger row). Consent covers
    processing solely for the provision of the service.
    """

    consent_type: str = Field(..., description="Kind of consent")
    version: str = Field(..., description="Accepted consent text version")
    granted_at: datetime = Field(..., description="When the acceptance was recorded")
    ip_address: Optional[str] = Field(None, description="Client IP at acceptance time")

    model_config = ConfigDict(from_attributes=True)


# ---------- Household Schemas ----------
class HouseholdBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255, description="Household name")


class HouseholdCreate(HouseholdBase):
    region: Optional[str] = Field(None, max_length=100)
    metadata: Optional[Dict[str, Any]] = Field(
        default_factory=dict,
        description="Household metadata (preferences, settings, etc.)",
    )
    members: Optional[List[HouseholdMemberCreate]] = Field(
        default_factory=list,
        max_length=50,
        description="Initial household members to create",
    )

    @field_validator("metadata", mode="after")
    @classmethod
    def _small_metadata(cls, value):
        return _cap_json(value, JSON_SMALL_BYTES, "metadata")


class HouseholdUpdate(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    region: Optional[str] = Field(None, max_length=100)
    metadata: Optional[Dict[str, Any]] = None

    @field_validator("metadata", mode="after")
    @classmethod
    def _small_metadata(cls, value):
        return _cap_json(value, JSON_SMALL_BYTES, "metadata")


class HouseholdResponse(HouseholdBase):
    id: str
    owner_id: str
    region: Optional[str] = None
    member_count: int
    created_at: datetime
    updated_at: datetime
    metadata: Dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(from_attributes=True)


class HouseholdDetailResponse(HouseholdResponse):
    members: List[HouseholdMemberResponse] = Field(default_factory=list)


# ---------- FoodScholar Schemas ----------

class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000, description="User message to send to Food Scholar")


class SummarizeRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=1000, description="Search query string")
    results: List[Dict[str, Any]] = Field(
        ..., max_length=25, description="List of search result items (the UI sends one page, 6)"
    )
    user_id: Optional[str] = Field(None, max_length=128, description="User ID for context")
    language: Optional[str] = Field("en", max_length=16, description="Language code for the summary")
    expertise_level: Optional[str] = Field("general", max_length=32, description="Expertise level of the user")

    @field_validator("results", mode="after")
    @classmethod
    def _bounded_results(cls, value):
        # Every item is summarised by a model: 25 abstracts, not 25 books.
        for item in value:
            _cap_json(item, 32 * 1024, "a result item")
        return _cap_json(value, 256 * 1024, "results")

class ArticleInput(BaseModel):
    """Input model for article enrichment."""

    urn: str = Field(max_length=512, description="Article URN (unique identifier)")
    title: str = Field(max_length=2000, description="Article title")
    abstract: str = Field(max_length=20000, description="Article abstract text")
    authors: Optional[str] = Field(
        default=None, max_length=5000, description="Comma-separated list of authors"
    )


class GuidelineExtractionRequest(BaseModel):
    """
    Options for a guideline extraction run.

    ``guide_id`` is what lets an extracted rule carry its population: FoodScholar
    injects the parent guide's title, region, audience and year into every page
    prompt, so a sentence like "Provide portions of red meat twice a week" is
    still attributable once it leaves the page it came from. Without it the run
    falls back to reading the PDF's own opening pages, and without that too the
    rules are context-free.
    """

    guide_id: Optional[str] = Field(
        default=None,
        description=(
            "Guide identifier or URN whose metadata is injected into the "
            "extraction prompts. Strongly recommended."
        ),
    )
    model: Optional[str] = Field(
        default=None, description="Override the extraction model"
    )
    dpi: Optional[int] = Field(
        default=None, ge=72, le=300, description="Page render DPI"
    )
    profile_document: bool = Field(
        default=True,
        description=(
            "Read the guide's opening pages to establish what the document is "
            "when the catalog record does not say."
        ),
    )
    profile_page_count: Optional[int] = Field(
        default=None,
        ge=1,
        le=20,
        description="How many leading pages the document profile pass reads",
    )
    force: bool = Field(
        default=False,
        description=(
            "Re-queue even when a job is already registered for this artifact, "
            "to recover one whose worker died."
        ),
    )


class GuidelineImportRequest(BaseModel):
    guide_id: str = Field(..., min_length=1, description="WiseFood guide identifier")
    dry_run: bool = Field(
        default=True,
        description="Preview the guideline import without creating guide entries",
    )
    dedupe_against_guide: bool = Field(
        default=True,
        description="Skip extracted guidelines that already exist in the guide",
    )
    action_type: str = Field(
        default="encourage",
        min_length=1,
        description=(
            "Fallback action type for rules whose extraction produced no "
            "per-rule hint. Legacy 'encourage' normalizes to 'choose'."
        ),
    )
    existing_scan_limit: Optional[int] = Field(
        default=None,
        ge=1,
        description=(
            "Maximum number of existing guide guidelines to scan for dedupe and "
            "sequence numbering. Omit to scan all of them, which is what "
            "correctness requires — a bounded scan silently misses duplicates."
        ),
    )
    import_facets: bool = Field(
        default=True,
        description=(
            "Carry per-rule facet hints and source references from a v2 "
            "extraction result onto the created guidelines."
        ),
    )


class GuidelineEnrichmentEnqueueRequest(BaseModel):
    """Options for queueing post-extraction facet enrichment."""

    guide_urns: Optional[List[str]] = Field(
        default=None,
        description="Guides to enrich. Omit to enrich every guide with guidelines.",
    )
    force: bool = Field(
        default=False,
        description="Re-enrich guidelines already at the current enrichment version",
    )
    allow_pdf_profile: bool = Field(
        default=True,
        description=(
            "Read a guide's PDF when its catalog metadata does not establish "
            "who its rules are for."
        ),
    )


class GuidelineEnrichmentPreviewRequest(BaseModel):
    """Sample a guide's rules and return proposed facets without writing."""

    guide_urn: str = Field(..., min_length=1, description="Guide to sample")
    limit: int = Field(default=10, ge=1, le=50, description="How many rules to sample")
    allow_pdf_profile: bool = Field(default=True)


class ArticleEnrichmentRequest(BaseModel):
    """Options for queuing selective enrichment of a catalog article."""

    force: bool = Field(
        default=False,
        description="Re-enrich even if the article was already processed",
    )


class ArticleEnrichmentBatchRequest(ArticleEnrichmentRequest):
    """Options for queuing selective enrichment of several catalog articles."""

    urns: List[str] = Field(
        ...,
        min_length=1,
        max_length=200,
        description="Article URNs to enrich",
    )


class ArticleEnrichmentCriteriaBatchRequest(ArticleEnrichmentRequest):
    """Queue article enrichment by selection criteria instead of URNs."""

    venue: Optional[str] = Field(
        default=None,
        description="Restrict the batch to one journal (exact venue value)",
    )
    only_missing: bool = Field(
        default=True,
        description="Select only articles without enrichment",
    )
    limit: int = Field(
        default=200, ge=1, le=2000, description="Maximum articles to queue"
    )


class EnrichmentSweeperPauseRequest(BaseModel):
    """Pause or resume the FoodScholar catalog enrichment sweeper."""

    paused: bool = Field(
        ..., description="True to pause the sweeper, False to resume it"
    )


class EnrichmentWorkerRestartRequest(BaseModel):
    """Force the FoodScholar enrichment workers back into a running state."""

    sweeper: bool = Field(default=True, description="Restart the catalog sweeper")
    jobs: bool = Field(default=True, description="Restart the on-demand job worker")
    resume: bool = Field(
        default=True,
        description=(
            "Also clear the sweeper pause switch, which has no expiry and "
            "otherwise survives restarts"
        ),
    )


class QAModeEnum(str, Enum):
    simple = "simple"
    advanced = "advanced"


class QARetrieverEnum(str, Enum):
    rag = "rag"
    no_rag = "no_rag"
    linearrag = "linearrag"


class QAExpertiseLevelEnum(str, Enum):
    beginner = "beginner"
    intermediate = "intermediate"
    expert = "expert"


class QAPreferredAnswerEnum(str, Enum):
    a = "a"
    b = "b"
    neither = "neither"
    both = "both"


class QAHelpfulnessEnum(str, Enum):
    helpful = "helpful"
    not_helpful = "not_helpful"


class QATargetAnswerEnum(str, Enum):
    primary = "primary"
    secondary = "secondary"
    overall = "overall"


class Reference(BaseModel):
    source_type: str = Field(..., description="Type of source")
    description: str = Field(..., description="Brief source description")


class RetrievedArticle(BaseModel):
    urn: str = Field(..., description="Article URN")
    title: str = Field(..., description="Article title")
    authors: Optional[List[str]] = Field(default=None, description="Article authors")
    venue: Optional[str] = Field(default=None, description="Publication venue")
    publication_year: Optional[str] = Field(default=None, description="Publication year")
    category: Optional[str] = Field(default=None, description="Article category")
    tags: Optional[List[str]] = Field(default=None, description="Article tags")
    similarity_score: float = Field(..., description="Cosine similarity score (0-1)")


class QAAnswer(BaseModel):
    """
    Flexible answer schema. Upstream may include additional fields depending on mode.
    """

    model_config = ConfigDict(extra="allow")

    answer: Optional[str] = Field(default=None, description="Generated answer text")
    references: Optional[List[Reference]] = Field(
        default=None, description="References used in the answer"
    )


class DualAnswerFeedback(BaseModel):
    request_id: str = Field(..., description="Unique request identifier for tracking")
    answer_a_label: str = Field(..., description="Label describing approach A")
    answer_b_label: str = Field(..., description="Label describing approach B")


class QAClarificationResponse(BaseModel):
    question_id: str = Field(..., description="Clarification question identifier")
    selected_values: List[str] = Field(
        default_factory=list,
        description="Selected clarification option values",
    )
    free_text: Optional[str] = Field(
        default=None,
        description="Free-text clarification response",
    )


class QARequest(BaseModel):
    question: str = Field(
        ..., min_length=3, max_length=1000, description="Food science question"
    )
    mode: QAModeEnum = Field(
        default=QAModeEnum.simple,
        description="simple = default pipeline, advanced = custom model/RAG settings",
    )
    model: Optional[str] = Field(default=None, description="Model (advanced mode only)")
    rag_enabled: bool = Field(
        default=True, description="Enable retrieval in advanced mode"
    )
    top_k: int = Field(default=5, ge=1, le=20, description="Retrieved article count")
    retriever: QARetrieverEnum = Field(
        default=QARetrieverEnum.rag,
        description="Retriever backend to use: rag, no_rag, or linearrag",
    )
    expertise_level: QAExpertiseLevelEnum = Field(
        default=QAExpertiseLevelEnum.intermediate,
        description="Answer complexity level",
    )
    language: str = Field(default="en", description="ISO 639-1 language code")
    user_id: Optional[str] = Field(
        default=None, description="Set by API for tracking"
    )
    member_id: Optional[str] = Field(
        default=None, description="Optional member identifier for tracking"
    )
    experience_group: Optional[str] = Field(
        default=None, description="Optional user experience group for tracking"
    )
    qa_thread_id: Optional[str] = Field(
        default=None, description="Optional QA thread identifier for follow-up questions"
    )
    clarification_response: Optional[QAClarificationResponse] = Field(
        default=None, description="Optional answer to a requested clarification"
    )
    # FoodScholar Learn: "claim_check" asks FoodScholar to judge a claim the
    # reader heard and return a structured verdict with the answer. Left out
    # (None) it is not forwarded, and FoodScholar answers as it always has.
    intent: Optional[Literal["answer", "claim_check"]] = Field(
        default=None,
        description="answer (default) or claim_check: judge the question as a claim and return claim_verdict",
    )


class QAFeedbackRequest(BaseModel):
    request_id: str = Field(..., description="QA request identifier")
    preferred_answer: Optional[QAPreferredAnswerEnum] = Field(
        default=None,
        description=(
            "Dual-answer preference (A/B feedback only). Use when both primary "
            "and secondary answers are shown."
        ),
    )
    helpfulness: Optional[QAHelpfulnessEnum] = Field(
        default=None,
        description=(
            "General helpfulness feedback. Use for single-answer or overall "
            "quality feedback."
        ),
    )
    target_answer: QATargetAnswerEnum = Field(
        default=QATargetAnswerEnum.overall,
        description="Which answer the feedback targets.",
    )
    reason: Optional[str] = Field(
        default=None, max_length=500, description="Optional reason for feedback"
    )

    @model_validator(mode="after")
    def _validate_feedback_shape(self):
        if self.preferred_answer is None and self.helpfulness is None:
            raise ValueError(
                "At least one of 'preferred_answer' or 'helpfulness' must be provided."
            )
        return self


class QAFeedbackResponse(BaseModel):
    request_id: str = Field(..., description="Request identifier")
    status: str = Field(..., description="Feedback status")
    message: str = Field(..., description="Confirmation message")


class QAResponse(BaseModel):
    question: str = Field(..., description="Original question")
    mode: QAModeEnum = Field(..., description="Mode used")
    primary_answer: QAAnswer = Field(..., description="Primary answer")
    secondary_answer: Optional[QAAnswer] = Field(
        default=None, description="Secondary answer for A/B comparison"
    )
    dual_answer_feedback: Optional[DualAnswerFeedback] = Field(
        default=None, description="Feedback metadata for dual-answer mode"
    )
    retrieved_articles: List[RetrievedArticle] = Field(
        default_factory=list, description="Articles retrieved by semantic search"
    )
    follow_up_suggestions: Optional[List[str]] = Field(
        default=None, description="Suggested follow-up questions"
    )
    generated_at: str = Field(..., description="ISO response generation timestamp")
    cache_hit: bool = Field(default=False, description="Whether result came from cache")
    request_id: str = Field(..., description="Unique request identifier")


# ---------- RecipeWrangler Schemas ----------

class IngredientProfile(BaseModel):
    """Ingredient nutritional and sustainability profile"""
    name: Optional[str] = None
    measurement: Optional[str] = None
    weight_g: float = 0
    source: Optional[str] = None
    matched_nutritional_ingredient: Optional[str] = None
    protein_per_100g: Optional[float] = None
    carbs_per_100g: Optional[float] = None
    fat_per_100g: Optional[float] = None
    protein_g: Optional[float] = None
    carbs_g: Optional[float] = None
    fat_g: Optional[float] = None
    distance: Optional[float] = None
    sustainability_ingredient: Optional[str] = None
    matched_sustainability_ingredient: Optional[str] = None
    sustainability_weight_g: Optional[float] = None
    cf_val: Optional[float] = Field(None, description="Carbon footprint value")
    sustainability_distance: Optional[float] = None
    contribution: Optional[float] = None


class RecipeScaleRequest(BaseModel):
    """Request payload for rewriting measurements to a different serving count.

    Proxied straight through; no LLM and no catalog read upstream, which is
    why this carries no guest budget.
    """
    measurements: List[str] = Field(
        ...,
        max_length=200,
        description="Measurement strings in recipe order, e.g. ['2 cups', '1 tbsp']",
    )
    from_serves: float = Field(
        ..., gt=0, le=1000, description="Serving count the measurements are written for"
    )
    to_serves: float = Field(
        ..., gt=0, le=1000, description="Serving count to rewrite them for"
    )


class RecipeProfileRequest(BaseModel):
    """Request payload for recipe profiling endpoint"""
    raw_recipe: str = Field(..., min_length=1, max_length=20000, description="Unstructured recipe text to analyze")
    region: Optional[str] = Field(
        default=None,
        min_length=2,
        max_length=2,
        description="Optional ISO-3166-1 alpha-2 region code used during profiling",
    )
    persist_trace: bool = Field(
        default=False,
        description=(
            "Admin/expert only, with recipe_id: save the result over that "
            "catalogue recipe's stored profile. Ignored for anyone else."
        ),
    )
    recipe_id: Optional[str] = Field(
        default=None,
        min_length=1,
        max_length=128,
        description=(
            "Admin/expert only: the catalogue recipe persist_trace saves over. "
            "RecipeWrangler saves nothing without it. Ignored for anyone else."
        ),
    )
    parse_only: bool = Field(
        default=False,
        description=(
            "When true, return a create-compatible parsed payload with "
            "pre-populated ingredients, instructions, duration, serves, allergens, and tags"
        ),
    )
    annotate: bool = Field(
        default=True,
        description=(
            "Also return the model-suggested course_types, cuisines, "
            "flavor_profiles and moods (plus annotation_confidence), under the "
            "same names the catalog index uses. False skips that model call; "
            "a failed call sets annotations_warning instead of the facets."
        ),
    )


class RecipeProfileResponse(BaseModel):
    """Response payload from recipe profiling endpoint"""
    raw_recipe: Optional[str] = None
    title: Optional[str] = None
    ingredient_names: List[str] = Field(default_factory=list)
    measurements: List[str] = Field(default_factory=list)
    weights: Optional[Any] = None
    ingredients: List[IngredientProfile] = Field(default_factory=list)
    debug: bool = False
    directions: List[str] = Field(default_factory=list)
    total_time: Optional[float] = None
    tags: List[str] = Field(default_factory=list)
    allergens: List[str] = Field(default_factory=list)
    sustainability_per_kg: Optional[float] = None
    total_protein_g: Optional[float] = None
    total_fat_g: Optional[float] = None
    total_carbohydrate_g: Optional[float] = None
    total_energy_kcal: Optional[float] = None
    profiling_totals: Dict[str, float] = Field(default_factory=dict)
    full_profile: Dict[str, Any] = Field(default_factory=dict)
    serves: Optional[float] = None
    serving_size_g: Optional[float] = None
    min_similarity: Optional[float] = None
    similar_recipes: List[Dict[str, Any]] = Field(default_factory=list)
    agent_decision: Optional[str] = None
    query: Optional[str] = None
    cypher: Optional[str] = None
    tag_list: List[str] = Field(default_factory=list)
    message: str = "Success"

    model_config = ConfigDict(extra='allow')


class RecipeSearchRequest(_BoundedLists):
    """Request payload for recipe search endpoint"""
    question: str = Field(default="", max_length=2000, description="Natural language recipe question")
    exclude_allergens: List[str] = Field(
        default_factory=list,
        description="Allergens to exclude. " + ALLERGEN_FIELD_DESCRIPTION,
    )
    diet_tags: List[str] = Field(
        default_factory=list,
        description="Member dietary groups (e.g. ['vegan', 'gluten_free']) applied as soft ranking boosts"
    )
    preferred_ingredients: List[str] = Field(
        default_factory=list,
        description="Soft preference boosts from the member profile — reorder results, never filter"
    )
    exclude_ingredients: List[str] = Field(
        default_factory=list,
        description="Ingredient names that must not appear, e.g. the member's disliked foods; a hard filter",
    )
    region: Optional[str] = Field(
        default=None,
        description="Region whose nutri-score the result cards carry: US, IE, HU, or EU"
    )
    dish_types: List[str] = Field(
        default_factory=list,
        description="Course/dish-type filter selected by the caller (e.g. ['main-dish'])",
    )
    sources: List[str] = Field(
        default_factory=list,
        description="Restrict to these recipe collections (e.g. ['myplate'])",
    )
    # Annotation facets. Closed vocabularies owned by RecipeWrangler
    # (`catalog.vocabularies`); this layer forwards them without opinion, so a
    # vocabulary added downstream needs no change here.
    cuisines: List[str] = Field(
        default_factory=list,
        description="Cuisine filter (e.g. ['italian', 'thai'])",
    )
    moods: List[str] = Field(
        default_factory=list,
        description="Eating-occasion filter (e.g. ['comfort', 'quick'])",
    )
    flavor_profiles: List[str] = Field(
        default_factory=list,
        description="Dominant-taste filter (e.g. ['spicy', 'umami'])",
    )
    food_groups: List[str] = Field(
        default_factory=list,
        description="Coarse ingredient-category filter (e.g. ['fish', 'legumes'])",
    )
    require_diet_tags: List[str] = Field(
        default_factory=list,
        description="Diet groups the recipe must carry — a hard filter, unlike "
                    "`diet_tags`, which only boost ranking",
    )
    include_disabled: bool = Field(
        default=False,
        description="When true, disabled (soft-deleted) recipes appear in results — "
                    "console/admin only; requires an admin or expert role",
    )
    # Paging. RecipeWrangler's /recipes/search has always honoured these, but
    # this model never declared them, so every question search silently
    # collapsed to the downstream default of 10 and page 2 re-served page 1.
    limit: Optional[int] = Field(
        default=None, ge=1, le=100,
        description="Page size. Omitted means the downstream default (10).",
    )
    offset: Optional[int] = Field(
        default=None, ge=0,
        description="Result offset, for paging a question search.",
    )

    @field_validator("exclude_allergens", mode="after")
    @classmethod
    def _canonical_exclude_allergens(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)


class RecipeDetailsBatchRequest(BaseModel):
    """Batch recipe-details lookup — resolves ids to slim cards with macros.

    Mirrors RecipeWrangler's own limit of 1-30 ids per call; the UI chunks
    larger sets client-side. This is what makes favourites resolve live rather
    than from a stored snapshot.
    """
    recipe_ids: List[str] = Field(..., min_length=1, max_length=30)
    region: Optional[str] = Field(
        default=None,
        description="Optional nutrition region selector (IE, HU, EU, SI).",
    )


class RecipeParamSearchSortEnum(str, Enum):
    random = "random"
    title_asc = "title_asc"
    title_desc = "title_desc"
    time_asc = "time_asc"
    time_desc = "time_desc"


class RecipeParamSearchRequest(_BoundedLists):
    """Request payload for deterministic parameter-based recipe search endpoint"""
    include_ingredients: List[str] = Field(
        default_factory=list,
        description="Ingredient names that should be present in the recipe",
    )
    exclude_ingredients: List[str] = Field(
        default_factory=list,
        description="Ingredient names that should not be present in the recipe",
    )
    exclude_allergens: List[str] = Field(
        default_factory=list,
        description="Allergens to exclude. " + ALLERGEN_FIELD_DESCRIPTION,
    )
    diet_tags: List[str] = Field(
        default_factory=list,
        description="Diet tags to enforce (e.g., vegan, gluten_free)",
    )
    preferred_ingredients: List[str] = Field(
        default_factory=list,
        description=(
            "Soft preference boosts, e.g. the member's liked foods: recipes naming one "
            "rank higher, none are filtered out; an explicit sort_by wins"
        ),
    )
    sources: List[str] = Field(
        default_factory=list,
        description="Recipe sources to filter by",
    )
    dish_types: List[str] = Field(
        default_factory=list,
        description="Dish types to filter by (e.g., breakfast, dessert)",
    )
    # Annotation facets. Closed vocabularies owned by RecipeWrangler
    # (`catalog.vocabularies`); this layer forwards them without opinion, so a
    # vocabulary added downstream needs no change here.
    cuisines: List[str] = Field(
        default_factory=list,
        description="Cuisine filter (e.g. ['italian', 'thai'])",
    )
    moods: List[str] = Field(
        default_factory=list,
        description="Eating-occasion filter (e.g. ['comfort', 'quick'])",
    )
    flavor_profiles: List[str] = Field(
        default_factory=list,
        description="Dominant-taste filter (e.g. ['spicy', 'umami'])",
    )
    food_groups: List[str] = Field(
        default_factory=list,
        description="Coarse ingredient-category filter (e.g. ['fish', 'legumes'])",
    )
    max_duration_minutes: Optional[int] = Field(
        default=None,
        ge=0,
        description="Maximum recipe duration in minutes",
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=100,
        description="Maximum number of results to return",
    )
    offset: int = Field(
        default=0,
        ge=0,
        description="Number of results to skip for pagination",
    )
    sort_by: RecipeParamSearchSortEnum = Field(
        default=RecipeParamSearchSortEnum.title_asc,
        description="Sort order for results",
    )
    include_facets: bool = Field(
        default=False,
        description="Whether to include facet counts in the response",
    )
    include_disabled: bool = Field(
        default=False,
        description=(
            "Console/admin only: include disabled (soft-deleted) recipes in "
            "results. Requires the admin or expert role."
        ),
    )

    @field_validator("exclude_allergens", mode="after")
    @classmethod
    def _canonical_exclude_allergens(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)


class CatalogSearchRequest(_BoundedLists):
    """Request payload for the catalog search contract.

    Field-for-field identical to RecipeWrangler's `/api/v2/recipes/search`,
    which is itself identical to wisefood-data-api's SearchSchema. Kept in
    lockstep deliberately: the point of the contract is that one UI search
    component works against the catalog and the recipe corpus alike, and a
    field renamed or constrained here would break that quietly.

    Unlike `/recipes/search` there is no LLM in the request path — `q` ranks,
    `fq` filters, and a bare noun cannot come back matching the whole corpus.
    """
    # Filter queries are Lucene expressions and may OR many values together.
    MAX_ITEM_CHARS: ClassVar[int] = 2000

    q: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Free-text query. Ranks results; never filters them.",
    )
    fq: List[str] = Field(
        default_factory=list,
        description=(
            "Filter queries in Lucene syntax, ANDed together, e.g. "
            '["cuisines:italian", "food_groups:fruit", "duration:[* TO 30]"]'
        ),
    )
    fl: List[str] = Field(
        default_factory=list,
        description="Fields to return. Empty returns the whole document.",
    )
    sort: List[str] = Field(
        default_factory=list,
        description='Sort clauses, e.g. ["default_nutri_rank:asc", "title.kw:asc"]',
    )
    facets: List[str] = Field(
        default_factory=list,
        description="Keyword fields to facet on. Any mapped keyword field works.",
    )
    facet_limit: int = Field(default=30, ge=1, le=200)
    limit: int = Field(default=20, ge=0, le=200)
    offset: int = Field(default=0, ge=0)
    include_inactive: bool = Field(
        default=False,
        description=(
            "Console/admin only: include withdrawn recipes. Requires the "
            "admin or expert role."
        ),
    )
    highlight: List[str] = Field(
        default_factory=list,
        description="Fields to return highlighted snippets for.",
    )


class RecipeDisableRequest(BaseModel):
    """Payload for disabling (soft-deleting) a single recipe"""
    reason: Optional[str] = Field(default=None, max_length=500)


class RecipeBulkStatusRequest(BaseModel):
    """Payload for bulk disable/enable by explicit recipe IDs"""
    recipe_ids: List[str] = Field(..., min_length=1, max_length=100000)
    reason: Optional[str] = Field(default=None, max_length=500)


class RecipeDisableByQueryRequest(RecipeParamSearchRequest):
    """Bulk disable every recipe matching the given search filters"""
    reason: Optional[str] = Field(default=None, max_length=500)
    allow_unfiltered: bool = Field(
        default=False,
        description="Explicit opt-in for an unconstrained (whole-corpus) disable",
    )
    confirm: Optional[str] = Field(
        default=None,
        max_length=64,
        description=(
            "Admins only, with allow_unfiltered: must be 'disable-every-recipe' "
            "for RecipeWrangler to withdraw the whole corpus. Dropped for anyone else."
        ),
    )


class RecipeStatusResponse(BaseModel):
    """Result of a recipe disable/enable operation"""
    status: str
    requested: int
    updated: int
    recipe_ids: List[str] = Field(default_factory=list)
    es_sync: Dict[str, Dict[str, int]] = Field(default_factory=dict)
    message: str = "Recipe status updated"


class RecipeDetailResponse(BaseModel):
    """Detailed recipe representation fetched from Neo4j"""
    recipe_id: str
    title: str
    image_url: Optional[str] = None
    ingredients: List[Dict[str, Any]]
    instructions: List[str]
    duration: Optional[float] = None
    serves: Optional[float] = None
    total_kcal_per_serving: Optional[float] = None
    total_protein_g_per_serving: Optional[float] = None
    total_carbs_g_per_serving: Optional[float] = None
    total_fat_g_per_serving: Optional[float] = None
    total_fiber_g_per_serving: Optional[float] = None
    total_sugar_g_per_serving: Optional[float] = None
    total_sodium_mg_per_serving: Optional[float] = None
    total_cholesterol_mg_per_serving: Optional[float] = None
    nutri_score: Optional[float] = None


class RecipeCreateRequest(BaseModel):
    """Request payload for creating a structured recipe."""
    title: str = Field(..., min_length=1, description="Recipe title")
    ingredients: List[str] = Field(
        ...,
        min_length=1,
        description="Raw ingredient strings used to build the recipe",
    )
    instructions: List[str] = Field(
        ...,
        min_length=1,
        description="Ordered preparation instructions",
    )
    duration: int = Field(..., ge=1, description="Recipe duration in minutes")
    serves: int = Field(..., ge=1, description="Number of servings")
    region: str = Field(
        ...,
        min_length=2,
        max_length=2,
        description="ISO-3166-1 alpha-2 region code",
    )
    image_url: Optional[str] = Field(default=None, description="Recipe image URL")
    source_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Optional upstream source identifier",
    )
    expert_recipe: bool = Field(
        default=False,
        description="Whether the recipe is marked as expert-curated",
    )
    tags: List[str] = Field(default_factory=list, description="Diet or recipe tags")
    allergens: List[str] = Field(
        default_factory=list,
        description="User-supplied allergens to merge into the recipe graph. " + ALLERGEN_FIELD_DESCRIPTION,
    )
    protein_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total protein in grams",
    )
    carbohydrate_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total carbohydrate in grams",
    )
    fat_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total fat in grams",
    )
    energy_kcal: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total energy in kcal",
    )
    sugar_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total sugar in grams",
    )
    saturated_fat_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total saturated fat in grams",
    )
    sodium_mg: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total sodium in milligrams",
    )
    fibre_g: Optional[float] = Field(
        default=None,
        ge=0,
        description="Optional total fibre in grams",
    )

    @field_validator("region", mode="before")
    @classmethod
    def _normalize_region(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("allergens", mode="after")
    @classmethod
    def _canonical_allergens(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)


class RecipeCreateResponse(BaseModel):
    """Response payload for a created recipe."""
    recipe_id: str
    message: str = "Recipe created successfully"


class RecipeUpdateRequest(BaseModel):
    """Request payload for patching mutable recipe fields."""
    instructions: Optional[List[str]] = Field(
        default=None,
        description="Updated ordered preparation instructions",
    )
    image_url: Optional[str] = Field(default=None, description="Updated recipe image URL")
    source_id: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Updated upstream source identifier",
    )
    expert_recipe: Optional[bool] = Field(
        default=None,
        description="Whether the recipe is marked as expert-curated",
    )
    title: Optional[str] = Field(
        default=None,
        min_length=1,
        description="Updated recipe title",
    )
    allergens: Optional[List[str]] = Field(
        default=None,
        description="Updated allergen list. " + ALLERGEN_FIELD_DESCRIPTION,
    )
    tags: Optional[List[str]] = Field(
        default=None,
        description="Updated diet or recipe tags",
    )
    duration: Optional[int] = Field(
        default=None,
        ge=1,
        description="Updated recipe duration in minutes",
    )

    @model_validator(mode="after")
    def _ensure_mutable_field_present(self):
        mutable_fields = (
            self.instructions,
            self.image_url,
            self.source_id,
            self.expert_recipe,
            self.title,
            self.allergens,
            self.tags,
            self.duration,
        )
        if all(value is None for value in mutable_fields):
            raise ValueError("At least one mutable recipe field must be provided")
        return self

    @field_validator("allergens", mode="after")
    @classmethod
    def _canonical_allergens(cls, value: Optional[List[str]]) -> Optional[List[str]]:
        return normalize_allergen_names(value)


class RecipeUpdateResponse(BaseModel):
    """Response payload for a patched recipe."""
    recipe_id: str
    updated_fields: List[str] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    allergens: List[str] = Field(default_factory=list)
    message: str = "Recipe updated successfully"


class RecipeSubstituteRequest(BaseModel):
    """Request payload for substituting one ingredient in a recipe."""
    ingredient: str = Field(..., min_length=1, max_length=200, description="Ingredient to substitute")
    region: RecipeRegionEnum = Field(
        default=RecipeRegionEnum.IE,
        description="Nutrition region used to re-profile the modified recipe",
    )


class RecipeSubstituteResponse(BaseModel):
    """Response payload for an ingredient substitution and modified nutrition profile."""
    original_ingredient: str
    substitute: Optional[str] = None
    substitution_source: Optional[str] = None
    candidates: List[str] = Field(default_factory=list)
    modified_recipe_profile: Dict[str, Any] = Field(default_factory=dict)

    model_config = ConfigDict(extra="allow")


class RecipeAdaptModeEnum(str, Enum):
    """Optimisation targets for recipe adaptation suggestions."""
    nutrition = "nutrition"
    sustainability = "sustainability"
    reduce_quantity = "reduce_quantity"


class RecipeAdaptSuggestionsRequest(BaseModel):
    """Request payload for ranked recipe-adaptation suggestions."""
    region: RecipeRegionEnum = Field(
        default=RecipeRegionEnum.IE,
        description="Nutrition region used to evaluate the recipe",
    )
    mode: RecipeAdaptModeEnum = Field(
        default=RecipeAdaptModeEnum.nutrition,
        description="Optimisation target: improve Nutri-Score, cut CO2e, or reduce quantity",
    )
    max_swaps: int = Field(
        default=1, ge=1, le=3,
        description="Number of top-ranked suggestions to return",
    )
    use_llm: bool = Field(
        default=False,
        description="Run the LLM judge over the deterministic candidate set "
                    "(falls back to the deterministic ranking on any failure)",
    )
    goal_nutrients: List[str] = Field(
        default_factory=list,
        description="Member dietary-goal slugs (e.g. reduce_fat) biasing which "
                    "nutrient the nutrition-mode adaptation targets",
    )


class RecipeAdaptSuggestionsResponse(BaseModel):
    """Ranked adaptation suggestions; recipe-backend payload passes through."""
    recipe_id: str
    region: str
    mode: str
    offending_ingredient: Optional[str] = None
    suggestions: List[Dict[str, Any]] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


class RecipeAdaptSwapInput(BaseModel):
    """One specific ingredient swap to simulate."""
    original_ingredient: str = Field(..., min_length=1, max_length=200)
    substitute_ingredient: str = Field(..., min_length=1, max_length=200)
    weight_g: Optional[float] = Field(
        default=None, gt=0,
        description="Override for the substitute weight; defaults to the original's weight",
    )


class RecipeAdaptSimulateRequest(BaseModel):
    """Request payload for simulating a specific ingredient swap."""
    region: RecipeRegionEnum = Field(default=RecipeRegionEnum.IE)
    swap: RecipeAdaptSwapInput


AdaptationGoal = Literal["nutrition", "sustainability", "cost"]
AdaptationMode = Literal["nutrition", "sustainability", "combined", "cost", "nutrition_cost", "sustainability_cost"]
MemberDiet = Literal["vegan", "vegetarian", "pescatarian"]


class RecipeAdaptAnalysedRequest(_BoundedLists):
    """Adapt a recipe the catalogue does not hold (a member's own), from the
    unchanged response of POST /recipes/profile for the same region.

    Passed through to the recipe backend, which checks the analysis against
    its food data: 409 `profile_outdated` when that changed since, 422
    `analysis_incomplete` or `analysed_for_another_region`. Send `goals` or
    `mode`, not both.
    """
    model_config = ConfigDict(extra="forbid")
    goals: Optional[List[AdaptationGoal]] = Field(default=None, min_length=1, description="What to improve: nutrition, sustainability and/or cost (cheaper).")
    mode: Optional[AdaptationMode] = None
    region: RecipeRegionEnum
    allergens: List[str] = Field(default_factory=list, description="Member allergens; no swap may contain them.")
    diet: Optional[MemberDiet] = None
    cost: Literal["any", "same", "cheaper"] = "any"
    time: Literal["any", "same", "faster"] = "any"
    analysis: Dict[str, Any] = Field(..., description="The unchanged POST /recipes/profile response.")

    @model_validator(mode="after")
    def _goals_or_mode(self):
        if self.goals is not None and self.mode is not None:
            raise ValueError("send goals or mode, not both")
        return self

    @field_validator("analysis", mode="after")
    @classmethod
    def _bounded_analysis(cls, value):
        return _cap_json(value, JSON_ANALYSIS_BYTES, "analysis")


class RecipeSimulationEdit(BaseModel):
    """One edit a member makes to a recipe line in /simulate."""
    model_config = ConfigDict(extra="forbid")
    position: int
    op: Literal["swap", "grams", "remove"]
    candidate_id: Optional[str] = Field(default=None, max_length=200, description="For 'swap': a food from GET /simulate/foods.")
    weight_g: Optional[float] = Field(default=None, ge=0, description="New grams; a swap keeps the old weight when omitted.")


class RecipeSimulationRequest(_BoundedLists):
    """A member's own edits to a recipe, for /simulate and /simulate/recipe. Nothing is saved."""
    model_config = ConfigDict(extra="forbid")
    region: RecipeRegionEnum
    edits: List[RecipeSimulationEdit] = Field(default_factory=list)
    allergens: List[str] = Field(default_factory=list, description="Member allergens; a swap that adds one is reported, not blocked.")
    diet: Optional[MemberDiet] = None


class RecipeAdaptSimulateResponse(BaseModel):
    """Simulated swap outcome; recipe-backend payload passes through."""
    recipe_id: str
    region: str
    original_nutri_score: Optional[str] = None
    simulated_nutri_score: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class ImageUploadResponse(BaseModel):
    """Response payload for a stored image."""
    id: str
    image_id: str
    bucket: str
    content_type: str
    original_size_bytes: int = Field(..., ge=1)
    stored_size_bytes: int = Field(..., ge=1)
    compressed: bool = False
    image_url: Optional[str] = None


# ---------- FoodChat Schemas ----------

class FoodChatCreateSessionRequest(BaseModel):
    """Request payload for creating a FoodChat session."""
    member_id: str = Field(..., description="Household member ID to create session for")
    cooking_for: Optional[List[str]] = Field(
        default=None,
        max_length=50,
        description="Optional list of household member IDs the session is cooking for",
    )


class FoodChatChatRequest(BaseModel):
    """Request payload for the unified FoodChat conversation endpoint."""
    content: str = Field(..., min_length=1, max_length=4000, description="Message content to send")
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )


class FoodChatMemorySuggestion(BaseModel):
    """A memory suggestion surfaced by FoodChat during a chat turn."""
    id: str
    kind: str
    value: str
    statement: str

    model_config = ConfigDict(extra="allow")


class FoodChatMemoryDecisionRequest(BaseModel):
    """Request payload for accepting or declining a memory suggestion."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    decision: Literal["accept", "decline"] = Field(
        ...,
        description="Whether the member accepts or declines the memory suggestion",
    )
    suggestion: FoodChatMemorySuggestion = Field(
        ...,
        description="The memory suggestion being decided on",
    )


class FoodChatComposePick(BaseModel):
    """One hand-picked recipe on the FoodChat manual-mode canvas."""
    meal_type: Literal["breakfast", "lunch", "dinner"]
    recipe_id: str = Field(..., min_length=1, max_length=128)
    title: Optional[str] = Field(default=None, max_length=512)
    day: Optional[int] = Field(default=None, ge=1, le=7, description="Weekly plans only")


class FoodChatComposeRequest(BaseModel):
    """Request payload for completing a hand-started plan (daily or weekly)."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    picks: List[FoodChatComposePick] = Field(
        ...,
        max_length=50,
        description="Hand-picked recipes to pin before FoodChat fills the rest",
    )
    plan_type: Literal["daily", "weekly"] = Field(
        default="daily",
        description="Which plan type to compose",
    )
    message: Optional[str] = Field(
        default=None,
        max_length=4000,
        description="Optional chat text sent alongside the picks",
    )


class FoodChatPlanParametersRequest(BaseModel):
    """Request payload for applying interactive plan-parameter card values."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    values: Dict[str, Any] = Field(
        ...,
        description="Chosen values keyed by parameter (cooking_time, difficulty, goal)",
    )

    @field_validator("values", mode="after")
    @classmethod
    def _small_values(cls, value):
        return _cap_json(value, 16 * 1024, "values")
    plan_type: Optional[Literal["daily", "weekly"]] = Field(
        default=None,
        description=(
            "The card's own address, echoed back from the card payload, so the "
            "values refine the plan the card was rendered with. Omitted → active canvas."
        ),
    )


class FoodChatUpdateDinersRequest(BaseModel):
    """Request payload for updating the diners of a FoodChat session."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    cooking_for: List[str] = Field(
        ...,
        max_length=50,
        description="Household member IDs the session is cooking for",
    )


class FoodChatRenameSessionRequest(BaseModel):
    """Request payload for giving a FoodChat session a member-facing name."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    title: str = Field(
        ...,
        min_length=1,
        max_length=120,
        description="The new session name, as the member typed it",
    )


class FoodChatSavePlanRequest(BaseModel):
    """Request payload for saving (or unsaving) a meal plan to the library."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    saved: bool = Field(
        default=True,
        description="True to save the plan, false to remove it from the library",
    )
    title: Optional[str] = Field(
        default=None,
        max_length=120,
        description=(
            "Optional member-given name for the saved plan; FoodChat falls "
            "back to the session title or the plan type when omitted"
        ),
    )


class FoodChatPantryRequest(BaseModel):
    """Pantry items, as the member typed them. FoodChat normalizes them."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    items: List[str] = Field(
        default_factory=list,
        max_length=50,
        description=(
            "On-hand ingredients to plan around. On PUT this is the WHOLE "
            "list — an empty list clears the pantry; on POST it is added to "
            "whatever is already there"
        ),
    )


class FoodChatFacetRequest(BaseModel):
    """Taste preferences to add, from the live recipe vocabulary."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    values: List[str] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Cuisines, moods, flavours or food groups. Matched against the "
            "live vocabulary; anything the recipe collection is not tagged "
            "with is rejected rather than silently emptying the next search"
        ),
    )


class FoodChatReplanRequest(BaseModel):
    """Re-plan from the standing state, with no new message to classify."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    plan_type: Optional[Literal["daily", "weekly"]] = Field(
        default=None,
        description=(
            "Which canvas to re-plan. Omitted means the active one — pass it "
            "explicitly when the click came from a plan that may not be newest"
        ),
    )


class FoodChatToolInvokeRequest(BaseModel):
    """Invoke one FoodChat tool by name."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    arguments: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Arguments for the tool, matching the schema in GET /tools. "
            "Tools that name a session are checked against member_id"
        ),
    )

    @field_validator("arguments", mode="after")
    @classmethod
    def _small_arguments(cls, value):
        return _cap_json(value, JSON_SMALL_BYTES, "arguments")


class FoodChatFeedbackRequest(BaseModel):
    """Request payload for assistant message feedback."""
    member_id: str = Field(
        ...,
        description="Household member ID that owns the FoodChat session",
    )
    rating: str = Field(..., min_length=1, description="Feedback rating")
    comment: Optional[str] = Field(default=None, description="Optional feedback comment")


class FoodChatSessionResponse(BaseModel):
    session_id: str
    member_id: str
    state: str
    message_count: int
    created_at: datetime

    model_config = ConfigDict(extra="allow")


class FoodChatMatchReason(BaseModel):
    """Why a recipe was matched to the household (e.g. preference/constraint hit)."""

    kind: str
    label: str

    model_config = ConfigDict(extra="allow")


class FoodChatMealCourseResponse(BaseModel):
    recipe_id: str
    title: str
    ingredients: str
    directions: str
    nutrition: Optional[Dict[str, Any]] = None
    image_url: Optional[str] = None
    match_reasons: List[FoodChatMatchReason] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


class FoodChatMealPlanResponse(BaseModel):
    id: str
    created_at: datetime
    version: int
    parent_id: Optional[str] = None
    breakfast: FoodChatMealCourseResponse
    lunch: FoodChatMealCourseResponse
    dinner: FoodChatMealCourseResponse
    reasoning: str
    llm_score: Optional[int] = None
    llm_reasoning: Optional[str] = None
    fvs_count: Optional[int] = None
    fvs_reasoning: Optional[str] = None
    diversity_llm_score: Optional[int] = None
    diversity_llm_reasoning: Optional[str] = None
    guideline_adherence_score: Optional[int] = None
    guideline_adherence_reasoning: Optional[str] = None
    constraints_applied: List[Dict[str, Any]] = Field(default_factory=list)
    personalization_summary: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(extra="allow")


class FoodChatWeeklyMealPlanEntryResponse(BaseModel):
    day: int
    meal_idx: int
    meal_type: str
    recipe: Dict[str, Any]
    reward: float

    model_config = ConfigDict(extra="allow")


class FoodChatWeeklyMealPlanResponse(BaseModel):
    id: str
    created_at: datetime
    version: int
    parent_id: Optional[str] = None
    entries: List[FoodChatWeeklyMealPlanEntryResponse] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


class FoodChatCitation(BaseModel):
    title: str
    source_type: str            # "article" | "guideline"
    url: Optional[str] = None
    label: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class FoodChatAttribution(BaseModel):
    """Provenance of a chat answer delegated to another WiseFood app
    (currently FoodScholar). ``learn_more_url`` is a UI-relative path."""

    source: str                 # "foodscholar"
    confidence: Optional[str] = None
    citations: List[FoodChatCitation] = Field(default_factory=list)
    learn_more_url: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class FoodChatChatTurnResponse(BaseModel):
    role: str
    content: str
    intent: str
    needs_clarification: bool = False
    meal_plan: Optional[FoodChatMealPlanResponse] = None
    weekly_meal_plan: Optional[FoodChatWeeklyMealPlanResponse] = None
    at_message_limit: bool = False
    plan_version: Optional[int] = None
    plan_parent_id: Optional[str] = None
    # Set on nutrition_question turns answered via FoodScholar
    attribution: Optional[FoodChatAttribution] = None
    memory_suggestions: Optional[List[FoodChatMemorySuggestion]] = None
    # Slot-edit proof — {meal_type, day, old{title,kcal}, new{...}, directive, verified}
    changed_slots: Optional[List[Dict[str, Any]]] = None

    model_config = ConfigDict(extra="allow")


class FoodChatConversationPage(BaseModel):
    messages: List[Dict[str, Any]] = Field(default_factory=list)
    has_more: bool
    next_before_id: Optional[int] = None

    model_config = ConfigDict(extra="allow")


class FoodChatFeedbackResponse(BaseModel):
    message_id: int
    rating: str
    comment: Optional[str] = None

    model_config = ConfigDict(extra="allow")


# ---------- Meal Plan Storage Schemas ----------

class MealPlanMeal(BaseModel):
    recipe_id: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    ingredients: str = Field(..., min_length=1)
    directions: str = Field(..., min_length=1)

    model_config = ConfigDict(extra="allow")


class MealPlanItem(BaseModel):
    """
    Meal plan object as returned by FoodChat result entries.
    """

    id: Optional[str] = Field(default=None, description="Source meal plan id from upstream app")
    created_at: Optional[datetime] = Field(default=None, description="Source creation time from upstream app")
    breakfast: MealPlanMeal
    lunch: MealPlanMeal
    dinner: MealPlanMeal
    reasoning: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class FoodChatMealPlanEnvelope(BaseModel):
    help: Optional[str] = None
    success: bool = True
    result: List[MealPlanItem] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


class MealPlanStoreRequest(BaseModel):
    date: Optional[DateType] = Field(
        default=None,
        description="Date the meal plan applies to. Defaults to current date if omitted.",
    )
    applies_to_member_ids: List[str] = Field(
        default_factory=list,
        description="Additional member ids in the same household that share this plan.",
    )
    meal_plan: Optional[MealPlanItem] = Field(
        default=None,
        description="Direct meal plan item payload.",
    )
    foodchat_response: Optional[FoodChatMealPlanEnvelope] = Field(
        default=None,
        description="Optional raw FoodChat response envelope (help/success/result).",
    )

    @model_validator(mode="after")
    def _ensure_meal_plan_source(self):
        if self.meal_plan is not None:
            return self
        if self.foodchat_response is None:
            raise ValueError("Either meal_plan or foodchat_response must be provided")
        if not self.foodchat_response.result:
            raise ValueError("foodchat_response.result must contain at least one meal plan")
        self.meal_plan = self.foodchat_response.result[0]
        return self


class MealPlanResponse(BaseModel):
    id: str
    household_id: str
    date: DateType
    source_meal_plan_id: Optional[str] = None
    source_created_at: Optional[datetime] = None
    breakfast: Dict[str, Any]
    lunch: Dict[str, Any]
    dinner: Dict[str, Any]
    reasoning: Optional[str] = None
    applies_to_member_ids: List[str] = Field(default_factory=list)
    other_member_ids: List[str] = Field(default_factory=list)
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class MealPlanRevokeResponse(BaseModel):
    meal_plan_id: str
    revoked_for_member_id: str
    revoked_for_all_members: bool
    meal_plan_deleted: bool


class SavedMealPlanCreateRequest(BaseModel):
    """Save a plan to the member's library, either by id or by value."""

    name: str = Field(
        min_length=1,
        max_length=255,
        description="Name the member files this plan under.",
    )
    meal_plan_id: Optional[str] = Field(
        default=None,
        description=(
            "Id of an existing stored meal plan to snapshot. "
            "Omit to save the meals supplied in meal_plan instead."
        ),
    )
    meal_plan: Optional[MealPlanItem] = Field(
        default=None,
        description="Meals to save directly, when there is no stored plan to reference.",
    )

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @model_validator(mode="after")
    def _ensure_source(self):
        if self.meal_plan_id is None and self.meal_plan is None:
            raise ValueError("Either meal_plan_id or meal_plan must be provided")
        return self


class SavedMealPlanUpdateRequest(BaseModel):
    """Rename a saved plan. Only the name is mutable; the meals are a snapshot."""

    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned


class SavedMealPlanResponse(BaseModel):
    id: str
    member_id: str
    name: str
    source_meal_plan_id: Optional[str] = None
    source_applied_on: Optional[DateType] = None
    breakfast: Dict[str, Any]
    lunch: Dict[str, Any]
    dinner: Dict[str, Any]
    reasoning: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class SavedMealPlanListResponse(BaseModel):
    member_id: str
    count: int
    saved_meal_plans: List[SavedMealPlanResponse] = Field(default_factory=list)


class SavedMealPlanDeleteResponse(BaseModel):
    saved_meal_plan_id: str
    member_id: str
    deleted: bool


# ------- Analytics Schemas -------
#
# Client-submitted telemetry. Two rules shape these models:
#
# 1. Identity is never accepted from the body. The caller's token is the only
#    source of who they are; a field named `user_id` here would be a way to
#    file activity under someone else's name.
# 2. Event types come from an allowlist. `event_type` is an indexed column, so
#    an unbounded set of client-invented values is both a cardinality problem
#    and a way to make the console's own filters useless.

#: Event types the browser and the SDK may submit. Server-side emissions are
#: not restricted to this list — the gateway is trusted about its own routes.
CLIENT_EVENT_TYPES = frozenset(
    {
        "session.start",
        "page.view",
        "feature.used",
        "recipe.search",
        "recipe.autocomplete",
        "recipe.result_click",
        "recipe.view",
        "recipe.compare",
        "qa.ask",
        "qa.stream_abandoned",
        "qa.citation_opened",
        "chat.message",
        "chat.tool_invoked",
        "library.save",
        "library.remove",
        "favorite.add",
        "favorite.remove",
        "catalog.view",
        "console.view",
        # Knowledge graph browsing. Five, and no more: what someone opened,
        # what they expanded, what they narrowed to, what they searched for,
        # and the moment the graph handed a question to Question Answering —
        # which is the one that says whether the two tabs are one product or
        # two things on the same page. Node ids are recorded, labels are not:
        # an id is a graph coordinate, a label is closer to what the person was
        # reading.
        "graph.select",
        "graph.expand",
        "graph.scope",
        "graph.search",
        "graph.ask_bridge",
        # The two wizards. Onboarding is the household setup — run once for a
        # new account and once more, in "claim" mode, for a guest who kept
        # theirs (`props.mode` says which). Preferences is the food
        # likes/dislikes wizard a guest is nudged into after their first
        # page; `dismissed` is the nudge being waved away, which is the
        # number that says whether the nudge is worth showing at all.
        "onboarding.completed",
        "onboarding.skipped",
        "preferences.completed",
        "preferences.dismissed",
    }
)

#: Facts only a platform service can know, and only its signed channel may
#: report. FoodChat posts "a plan was generated / saved" from its own side; a
#: browser saying so was believed, so anyone holding a guest token could invent
#: conversations, plans and saves that fed the conversations list, its exports
#: and the evaluation figures. Still *accepted* in a browser batch — the
#: deployed UI declared these types, and a batch is validated as a whole, so
#: refusing one would lose the page views queued beside it — but the ingest
#: endpoint drops them unrecorded.
SERVER_OWNED_EVENT_TYPES = frozenset({"chat.plan_generated", "chat.plan_saved", "chat.turn"})

#: Product surfaces an event may be attributed to.
ANALYTICS_APPS = frozenset(
    {"foodchat", "foodscholar", "recipewrangler", "catalog", "console", "platform"}
)

#: Serialised size cap for one event's `props`, in characters. Generous for a
#: handful of ids and counts, small enough that a batch cannot be used to push
#: arbitrary payloads into the database.
MAX_EVENT_PROPS_CHARS = 4000


class ActivityEventIn(BaseModel):
    """One client-reported event."""

    type: str = Field(description="Event type, from the client allowlist")
    app: str = Field(default="platform", description="Product surface")
    occurred_at: Optional[datetime] = Field(
        default=None,
        description=(
            "When it happened on the client. Batches are buffered, so this can "
            "predate arrival; omitted means 'now'."
        ),
    )
    props: Dict[str, Any] = Field(
        default_factory=dict, description="Event-specific fields"
    )

    @field_validator("type")
    @classmethod
    def _known_type(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if cleaned not in CLIENT_EVENT_TYPES and cleaned not in SERVER_OWNED_EVENT_TYPES:
            raise ValueError(f"Unknown event type '{cleaned}'")
        return cleaned

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned

    @field_validator("props")
    @classmethod
    def _bounded_props(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        import json

        try:
            size = len(json.dumps(value, default=str))
        except Exception as exc:
            raise ValueError("props must be JSON-serialisable") from exc
        if size > MAX_EVENT_PROPS_CHARS:
            raise ValueError(
                f"props too large ({size} chars, max {MAX_EVENT_PROPS_CHARS})"
            )
        return value


class ActivityEventBatch(BaseModel):
    """A batch of client events. Batched because a page view per request would
    triple the request count the gateway serves."""

    events: List[ActivityEventIn] = Field(min_length=1, max_length=50)


# --- Real user monitoring ---------------------------------------------------
#
# Everything a browser may report about itself. The rule throughout is that a
# client says what happened *to it* and never who it is: identity comes from
# the token, the device from the request's own headers.


class ClientSessionIn(BaseModel):
    """What one browser session is running on.

    Sent once per session and again when something material changes, e.g. the
    window is resized across a breakpoint. Notably absent: the user agent and
    the address. Both are read from the request itself, because a client that
    could state them could also misstate them, and every report groups by the
    parsed result.
    """

    session_id: str = Field(max_length=64)
    app: str = Field(default="platform")
    release: Optional[str] = Field(default=None, max_length=64)
    screen_w: Optional[int] = Field(default=None, ge=0, le=32767)
    screen_h: Optional[int] = Field(default=None, ge=0, le=32767)
    viewport_w: Optional[int] = Field(default=None, ge=0, le=32767)
    viewport_h: Optional[int] = Field(default=None, ge=0, le=32767)
    device_pixel_ratio: Optional[float] = Field(default=None, ge=0, le=16)
    color_scheme: Optional[Literal["light", "dark"]] = None
    reduced_motion: Optional[bool] = None
    timezone: Optional[str] = Field(default=None, max_length=64)
    connection: Optional[str] = Field(default=None, max_length=16)

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned

    @field_validator("session_id")
    @classmethod
    def _session_shape(cls, value: str) -> str:
        cleaned = (value or "").strip()
        if not valid_client_session_id(cleaned):
            raise ValueError("session_id is not a session reference this platform issues")
        return cleaned


#: Ten-or-so characters a browser or the SDK minted. The UI's footer reference
#: (`k3f9-2xa7-lm4q`, an alphabet without 0/1/i/l/o) and the SDK's twelve hex
#: characters. Anything else is not a session this platform's clients start,
#: and a free-form value is what let one caller aim writes at another's record.
_CLIENT_SESSION_ID = re.compile(
    r"^(?:[2-9a-hjkmnp-z]{4}(?:-[2-9a-hjkmnp-z]{4}){2}|[0-9a-f]{12})$"
)


def valid_client_session_id(value: Optional[str]) -> bool:
    """Whether `value` has the shape of a session reference a client mints."""
    return bool(value) and bool(_CLIENT_SESSION_ID.match(value))


#: Characters a URL path may carry, minus quotes, angle brackets and the
#: backslash. A pathname from `window.location` is already percent-encoded.
_PAGE_PATH_CHARS = re.compile(r"^/[A-Za-z0-9\-._~%!$&()*+,;=:@/\[\]]*$")
#: Dot segments, which would let a "same-origin path" climb out of the app.
_DOT_SEGMENT = re.compile(r"(?:^|/)\.{1,2}(?:/|$)")
#: Addresses that are themselves a credential. A share link's token is the only
#: thing protecting it, and `page_path` is shown to every reviewer and loaded
#: in the click map's backdrop, so the token is replaced by its pattern.
_CAPABILITY_PATHS = (re.compile(r"^(?P<keep>.*?/shared/)[^/]+"),)


def page_base_path() -> str:
    """The path the UI is served under, e.g. `/app`.

    Read on every call so a deployment (or a test) can change it without an
    import-order dance. `/` means the UI owns the whole origin.
    """
    raw = (os.getenv("ANALYTICS_UI_BASE_PATH", "/app") or "/app").strip()
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw.rstrip("/") or "/"


def safe_page_path(value: Optional[str]) -> Optional[str]:
    """A concrete page address that is safe to store and to load in a frame.

    Only a same-origin path under the UI's base path: no scheme, no host, no
    `//` (which a browser reads as another host), no dot segments, no control
    characters, nothing outside a URL path's own alphabet. Capability segments
    are replaced by their pattern. Returns None for anything else.

    The console loads one of these as the page behind a click map. A
    `javascript:` value there ran in an administrator's session.
    """
    if not value or not isinstance(value, str):
        return None
    candidate = value.strip()
    if not candidate or len(candidate) > 255:
        return None
    if "//" in candidate or "\\" in candidate:
        return None
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        return None
    if not _PAGE_PATH_CHARS.match(candidate) or _DOT_SEGMENT.search(candidate):
        return None
    base = page_base_path()
    if base != "/" and not (candidate == base or candidate.startswith(base + "/")):
        return None
    for pattern in _CAPABILITY_PATHS:
        candidate = pattern.sub(lambda m: m.group("keep") + "[token]", candidate, count=1)
    return candidate


#: One breadcrumb, serialised. The browser sends `{t, type, data}` with short
#: values; this leaves room for that many times over.
MAX_BREADCRUMB_CHARS = 2048
#: A whole trail. Twenty crumbs of a few hundred characters is the real shape.
MAX_BREADCRUMBS_TOTAL_CHARS = 16_384


class ClientErrorIn(BaseModel):
    """One thing that broke in a browser."""

    kind: Literal["error", "unhandledrejection", "vue", "http", "resource", "csp"]
    app: str = Field(default="platform")
    occurred_at: Optional[datetime] = None
    name: Optional[str] = Field(default=None, max_length=128)
    message: Optional[str] = Field(default=None, max_length=2000)
    # Long, because a truncated stack often loses the only frame that matters.
    # The recorder redacts and re-truncates it before it is stored.
    stack: Optional[str] = Field(default=None, max_length=16000)
    url_path: Optional[str] = Field(default=None, max_length=255)
    line_no: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    col_no: Optional[int] = Field(default=None, ge=0, le=10_000_000)
    handled: bool = False
    release: Optional[str] = Field(default=None, max_length=64)
    breadcrumbs: List[Dict[str, Any]] = Field(default_factory=list, max_length=40)
    context: Dict[str, Any] = Field(default_factory=dict)

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned

    @field_validator("context")
    @classmethod
    def _bounded_context(cls, value: Dict[str, Any]) -> Dict[str, Any]:
        import json

        try:
            size = len(json.dumps(value, default=str))
        except Exception as exc:
            raise ValueError("context must be JSON-serialisable") from exc
        if size > MAX_EVENT_PROPS_CHARS:
            raise ValueError(f"context too large ({size} chars)")
        return value

    @field_validator("breadcrumbs")
    @classmethod
    def _bounded_breadcrumbs(cls, value: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Each crumb and the trail as a whole, by serialised size.

        The count was capped and the contents were not: a crumb's non-string
        values were stored as sent, so one error batch could carry hundreds of
        megabytes of nested lists into JSONB on the volume every service
        shares. A real trail is twenty short `{t, type, data}` objects.
        """
        total = 0
        for crumb in value:
            try:
                size = len(_json.dumps(crumb, default=str))
            except Exception as exc:
                raise ValueError("breadcrumbs must be JSON-serialisable") from exc
            if size > MAX_BREADCRUMB_CHARS:
                raise ValueError(
                    f"a breadcrumb is too large ({size} chars, max {MAX_BREADCRUMB_CHARS})"
                )
            total += size
        if total > MAX_BREADCRUMBS_TOTAL_CHARS:
            raise ValueError(
                f"breadcrumbs too large ({total} chars, max {MAX_BREADCRUMBS_TOTAL_CHARS})"
            )
        return value


class FeedbackCountsRequest(BaseModel):
    """Which things a curation list wants complaint badges for."""

    target_type: Literal["recipe", "article", "guide", "textbook", "qa_answer"] = "recipe"
    #: One page's worth. Capped so a caller cannot ask about the whole
    #: catalogue in one statement.
    target_ids: List[str] = Field(min_length=1, max_length=200)


class ErrorStatusUpdate(BaseModel):
    """Where an error group sits in triage."""

    status: Literal["new", "acknowledged", "resolved", "ignored"]


class ClientErrorBatch(BaseModel):
    events: List[ClientErrorIn] = Field(min_length=1, max_length=25)


class GuestClaim(BaseModel):
    """What a guest supplies to keep the account they have been using."""

    email: EmailStr
    #: Long rather than complex. Length is what resists guessing; character
    #: classes mostly move the difficulty from the attacker to the person
    #: typing it, and the realm enforces its own policy over the top of this.
    password: str = Field(min_length=10, max_length=256)
    first_name: str = Field(default="", max_length=100)
    last_name: str = Field(default="", max_length=100)


class InactivityReminderConfigUpdate(BaseModel):
    """The whole reminder configuration; `notifications.config` validates it."""

    config: Dict[str, Any]


class InactivityReminderTestSend(BaseModel):
    """Where to send a sample reminder, and in which language."""

    #: Defaults to the caller's own address.
    to: Optional[EmailStr] = None
    locale: Optional[Literal["en", "hu", "sl", "el"]] = None


class NotificationPreferences(BaseModel):
    """What one person has said about reminder emails."""

    inactivity_reminders: bool = True
    updated_at: Optional[datetime] = None
    #: profile | email_link | list_header | admin
    updated_via: Optional[str] = None
    #: False for a guest, who has no real address to be reminded at, and when
    #: the deployment has not applied the notifications schema yet.
    applies: bool = True


class NotificationPreferencesUpdate(BaseModel):
    inactivity_reminders: bool


class InteractionIn(BaseModel):
    """One click, rage click, dead click, or scroll depth."""

    app: str = Field(default="platform")
    #: The route pattern, not the URL. A heatmap of `/recipes/[id]` is a
    #: picture of the recipe page; a heatmap of `/recipes/1842` is one visit.
    path: str = Field(max_length=255)
    kind: Literal["click", "rage", "dead", "scroll"] = "click"
    occurred_at: Optional[datetime] = None
    element_key: Optional[str] = Field(default=None, max_length=160)
    #: What the control calls itself. The key groups clicks; this is the half
    #: a person can read and go and find on the page.
    element_label: Optional[str] = Field(default=None, max_length=80)
    element_role: Optional[str] = Field(default=None, max_length=32)
    #: One concrete address for the pattern above, so the console has a real
    #: page to render behind the map. `/recipes/[id]` cannot be navigated to.
    #: A same-origin path under the UI's base path, or the batch is refused:
    #: see `safe_page_path`.
    page_path: Optional[str] = Field(default=None, max_length=255)
    #: Ten-thousandths of the page box, so a phone and a desktop can be drawn
    #: on the same picture.
    x_pct: Optional[int] = Field(default=None, ge=0, le=10_000)
    y_pct: Optional[int] = Field(default=None, ge=0, le=10_000)
    viewport_w: Optional[int] = Field(default=None, ge=0, le=32767)
    viewport_h: Optional[int] = Field(default=None, ge=0, le=32767)
    depth_pct: Optional[int] = Field(default=None, ge=0, le=10_000)
    repeats: int = Field(default=1, ge=1, le=1000)

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned


    @field_validator("page_path")
    @classmethod
    def _same_origin_page(cls, value: Optional[str]) -> Optional[str]:
        if value is None or not value.strip():
            return None
        cleaned = safe_page_path(value)
        if cleaned is None:
            raise ValueError(
                "page_path must be a same-origin path under the application, "
                "with no scheme, host or dot segments"
            )
        return cleaned


class InteractionBatch(BaseModel):
    #: Larger than the event batch: clicks arrive in bursts and the whole point
    #: of buffering them is to make one request out of many.
    events: List[InteractionIn] = Field(min_length=1, max_length=200)


class WebVitalIn(BaseModel):
    """One page-speed measurement, as the browser made it."""

    app: str = Field(default="platform")
    path: str = Field(max_length=255)
    metric: Literal["LCP", "CLS", "INP", "TTFB", "FCP"]
    #: Milliseconds, except CLS which is unitless. Capped at ten minutes: a
    #: larger figure is a suspended tab, not a page load.
    value: float = Field(ge=0, le=600_000)
    rating: Optional[Literal["good", "needs-improvement", "poor"]] = None
    navigation_type: Optional[str] = Field(default=None, max_length=16)
    occurred_at: Optional[datetime] = None

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned


class WebVitalBatch(BaseModel):
    events: List[WebVitalIn] = Field(min_length=1, max_length=50)


class ActivityIngestResponse(BaseModel):
    accepted: int = Field(description="Events queued for recording")
    #: True when the platform is not collecting. The batch was still accepted —
    #: a client must never have to care whether analytics is on.
    discarded: bool = False


class PlatformFeedbackRequest(BaseModel):
    """Feedback on anything, from anywhere: the satisfaction widget, a recipe,
    an article, an answer."""

    target_type: Literal[
        "qa_answer",
        "chat_message",
        "recipe",
        "guide",
        "article",
        "textbook",
        "platform",
    ] = "platform"
    target_id: Optional[str] = Field(default=None, max_length=512)
    rating_kind: Literal["thumbs", "likert5", "ab", "helpful"] = "likert5"
    rating_value: Optional[str] = Field(default=None, max_length=32)
    rating_value_num: Optional[float] = Field(default=None, ge=0, le=10)
    reason: Optional[str] = Field(default=None, max_length=128)
    comment: Optional[str] = Field(default=None, max_length=4000)
    app: str = Field(default="platform")

    @field_validator("app")
    @classmethod
    def _known_app(cls, value: str) -> str:
        cleaned = (value or "").strip().lower()
        if cleaned not in ANALYTICS_APPS:
            raise ValueError(f"Unknown app '{cleaned}'")
        return cleaned

    @model_validator(mode="after")
    def _has_a_signal(self):
        if self.rating_value is None and self.rating_value_num is None:
            raise ValueError(
                "Provide at least one of 'rating_value' or 'rating_value_num'."
            )
        return self


class AnalyticsConsentUpdate(BaseModel):
    """The user's answer to "may we record what you do here?"."""

    enabled: bool = Field(description="True to allow, False to withdraw")
    version: str = Field(
        default="1.0", min_length=1, max_length=16,
        description="Version of the privacy text they were shown",
    )


class AnalyticsConsentStatus(BaseModel):
    """Whether this user's activity may be recorded under their name.

    `decided` distinguishes "said no" from "never asked", which is the whole
    difference between the opt-in and opt-out readings.
    """

    enabled: bool
    decided: bool
    decided_at: Optional[datetime] = None
    mode: str = Field(description="'opt_in' or 'opt_out' — how silence is read")


class ConsentAcceptance(BaseModel):
    """Accepting the terms, and separately whichever optional purposes the
    person ticked.

    Analytics and research are not conditions of the service, so accepting the
    terms no longer records them. `purposes` names the ones the person chose;
    absent or empty records the terms alone — which is also what an older
    client that sends only `version` now gets.
    """

    version: str = Field(
        min_length=1, max_length=16,
        description="Version of the terms text the user was shown",
    )
    purposes: List[Literal["analytics", "research"]] = Field(
        default_factory=list,
        max_length=2,
        description="Optional purposes the person chose, each its own tick box",
    )


class ConsentPurposeUpdate(BaseModel):
    """Withdrawing, or giving again, one purpose on its own."""

    enabled: bool = Field(description="True to allow, False to withdraw")
    version: str = Field(
        min_length=1, max_length=16,
        description="Version of the terms text the user was shown",
    )


class FeedbackStatusUpdate(BaseModel):
    """Where a piece of feedback sits in the triage workflow."""

    status: Literal["new", "triaged", "resolved"]


class ExpertReviewCreate(BaseModel):
    """An expert's verdict on something a user asked or complained about.

    No reviewer field: the token says who is reviewing. A body that could name
    the reviewer would let one expert sign a verdict with another's name, which
    is worse than having no record at all.
    """

    target_type: Literal[
        "qa_answer", "chat_message", "feedback", "guideline", "recipe", "article"
    ]
    target_id: str = Field(min_length=1, max_length=512)
    verdict: Literal[
        "correct", "partially_correct", "incorrect", "unsafe", "off_topic", "unclear"
    ]
    notes: Optional[str] = Field(default=None, max_length=4000)
    tags: Optional[List[str]] = Field(default=None, max_length=20)
    #: The gateway correlation id of the answer being judged, so the verdict
    #: can be joined back to the request that produced it.
    request_id: Optional[str] = Field(default=None, max_length=64)


class AnalyticsSettingUpdate(BaseModel):
    """A single runtime setting. The key must already be known — see
    `analytics.settings.DEFAULTS`."""

    value: Any = Field(description="New value, of the same shape as the default")
