from __future__ import annotations

import os
import json
import base64
import binascii
from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Annotated, Optional, Protocol, Sequence, Union
from uuid import UUID, uuid4
import secrets
import hashlib
import hmac
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import sqlite3
import math
import calendar
import threading
import logging
from cryptography.fernet import Fernet
from fastapi import BackgroundTasks, FastAPI, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .environmental_listening import (
    ACOUSTIC_SIGNAL_LABELS,
    EnvironmentalListeningEngine,
    ListeningConfig,
    interpret_check_in_answer,
    is_lost_request,
    normalize_text,
)
from .acoustic_audio import (
    MAX_AUDIO_BYTES,
    AudioFormatError,
    analyze_wav,
    feed_engine,
)

CONFIDENCE_MINIMUM = 95.0
CONFIDENCE_MEAN_MINIMUM = 95.0
FACE_DETECTION_MINIMUM = 90.0
CONSENSUS_MINIMUM = 2
SAME_PERSON_COOLDOWN = timedelta(seconds=int(os.getenv("AURA_SAME_PERSON_COOLDOWN_SECONDS", "900")))
REVIEW_COOLDOWN = timedelta(minutes=2)
EXERCISE_ABANDON_WINDOW = timedelta(minutes=10)
# KAN-241: los ejercicios atrasados no se acumulan ni se preguntan en cadena.
EXERCISE_LATE_GRACE = timedelta(hours=2)
EXERCISE_MIN_SPACING = timedelta(minutes=20)
EXERCISE_RESCHEDULE_STEP = timedelta(minutes=30)
# KAN-241: un aviso sin hablar caduca; no se reproduce al reconectar.
VOICE_REMINDER_MAX_AGE = timedelta(hours=2)
EXERCISE_DELIVERY_MAX_AGE = timedelta(hours=24)
STATS_INSIGHT_TTL = timedelta(minutes=10)
EMERGENCY_ALERT_COOLDOWN = timedelta(seconds=int(os.getenv("AURA_EMERGENCY_ALERT_COOLDOWN_SECONDS", "120")))
REVIEW_IMAGE_TTL = timedelta(hours=24)
REVIEW_IMAGE_SUFFIX = ".bin"

LEGACY_DEVELOPMENT_TOKEN_HASHES = frozenset({
    "ed20191044553dac8f9c45e62062dd18e7dc1f898a897240b4179fb84fea3db4",
    "e2186dbdb1bb4193608605e84f33208765b5693b55edd4f730a719a100eeea6f",
    "057ba03d6c44104863dc7361fe4578965d1887360f90a0895882e58a6248fc86",
    "10851c1922ff849d81d7fd31dab44cfdef27eb9ba4bbef6fc60a3f4d3245d3c4",
    "c91cbbedf8c712e8e2b7517ddeca8fe4fde839ebd8339e0b2001363002b37712",
    "138d55e9c73aa830bff6f7280e9ff202c139a8318fbf9cec8f40d602f06affab",
    "c8d60a476c2ff5dbf006d072b1b22aa24d857be42079ff241ed0e0859b845f97",
    "2bb80d537b1da3e38bd30361aa855686bde0eacd7162fef6a25fe97bf527a25b",
    "4c5dc9b7708905f77f5e5d16316b5dfb425e68cb326dcd55a860e90a7707031e",
    "3c469e9d6c5875d37a43f353d4f88e61fcf812c66eee3457465a40b0da4153e0",
})
BOOTSTRAP_TOKEN_MIN_LENGTH = 24
SESSION_TOKEN_PREFIX = "faro1"
SESSION_SECRET_MIN_LENGTH = 32
SESSION_DEFAULT_TTL_SECONDS = 3600


def review_cipher() -> Fernet:
    """Cifra en reposo la evidencia visual de las revisiones (Fernet = AES + HMAC)."""
    secret = os.getenv("AURA_REVIEW_SECRET") or os.getenv("AURA_CREDENTIAL_PEPPER")
    if not secret:
        raise HTTPException(status_code=503, detail="Review encryption is not configured")
    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode("utf-8")).digest())
    return Fernet(key)
PATIENT_FACE_ID = UUID("00000000-0000-4000-8000-000000000001")
MEMORY_STOP_WORDS = {
    "que", "como", "cuando", "donde", "quien", "para", "por", "con", "del", "las", "los",
    "una", "uno", "unos", "unas", "esto", "esta", "ese", "esa", "sobre", "hablamos", "dije",
    "dijo", "recuerdas", "recordas", "lembras", "ayer", "hoy", "antes", "despues", "faro",
}


def normalize_memory_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFD", value.casefold())
    return "".join(character for character in decomposed if unicodedata.category(character) != "Mn")


def memory_terms(value: str) -> set[str]:
    return {
        term for term in re.findall(r"[a-z0-9]+", value)
        if len(term) >= 3 and term not in MEMORY_STOP_WORDS
    }


def is_transcription_artifact(value: str) -> bool:
    tokens = re.findall(r"[a-z0-9]+", normalize_memory_text(value))
    return tokens[:8] == ["faro", "da", "memoria", "nombres", "familiares", "ayuda", "perdido", "familia"]


def now() -> datetime:
    return datetime.now(timezone.utc)


class PersonCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    relationship: str = Field(min_length=1, max_length=80)
    consent_granted: bool


class PersonUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    relationship: Optional[str] = Field(default=None, min_length=1, max_length=80)
    consent_granted: Optional[bool] = None


class Person(PersonCreate):
    id: UUID
    created_at: datetime
    enrollment_samples: int = 0
    enrollment_complete: bool = False
    profile_photo_available: bool = False


class MemoryCreate(BaseModel):
    person_id: Optional[UUID] = None
    kind: str = Field(pattern="^(observation|reminder|care_note)$")
    summary: str = Field(min_length=1, max_length=500)


class Memory(MemoryCreate):
    id: UUID
    created_at: datetime


class ObjectMemoryCreate(BaseModel):
    object_name: str = Field(min_length=1, max_length=80)
    place: Optional[str] = Field(default=None, max_length=200)
    description: Optional[str] = Field(default=None, max_length=500)
    confidence: Optional[float] = Field(default=None, ge=0, le=1)
    source: Optional[str] = Field(default=None, max_length=40)
    seen_at: Optional[datetime] = None


class ObjectMemory(ObjectMemoryCreate):
    id: UUID
    seen_at: datetime
    created_at: datetime


class PlaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_meters: float = Field(default=80, ge=10, le=1000)


class Place(PlaceCreate):
    id: UUID
    created_at: datetime


def object_memory_matches(memory: ObjectMemory, query: str) -> bool:
    """Coincidencia por nombre de objeto, sin acentos ni mayusculas."""
    query_normalized = normalize_memory_text(query).strip()
    name_normalized = normalize_memory_text(memory.object_name).strip()
    if not query_normalized or not name_normalized:
        return False
    if name_normalized in query_normalized:
        return True
    return bool(memory_terms(name_normalized) & memory_terms(query_normalized))


class MedicationPlanCreate(BaseModel):
    medication: str = Field(min_length=1, max_length=120)
    dose: Optional[str] = Field(default=None, max_length=120)
    times: list[str] = Field(min_length=1, max_length=6)
    notes: Optional[str] = Field(default=None, max_length=300)
    enabled: bool = True


class MedicationPlan(MedicationPlanCreate):
    id: UUID
    created_at: datetime


class MedicationPlanUpdate(BaseModel):
    medication: Optional[str] = Field(default=None, min_length=1, max_length=120)
    dose: Optional[str] = Field(default=None, max_length=120)
    times: Optional[list[str]] = Field(default=None, min_length=1, max_length=6)
    notes: Optional[str] = Field(default=None, max_length=300)
    enabled: Optional[bool] = None


class MedicationDose(BaseModel):
    id: UUID
    plan_id: UUID
    medication: str
    dose: Optional[str] = None
    scheduled_at: datetime
    status: str = Field(pattern="^(pending|taken|missed|escalated)$")
    confirmed_at: Optional[datetime] = None
    escalated_at: Optional[datetime] = None
    created_at: datetime


class MedicationReminder(BaseModel):
    dose_id: UUID
    medication: str
    dose: Optional[str] = None
    scheduled_at: datetime
    message: str


class MedicationEscalation(BaseModel):
    dose_id: UUID
    medication: str
    scheduled_at: datetime
    message: str
    family_alert_status: str


class MedicationTickResult(BaseModel):
    at: datetime
    reminders: list[MedicationReminder]
    escalations: list[MedicationEscalation]


class SafeZoneCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    radius_meters: float = Field(gt=0, le=100000)
    enabled: bool = True


class SafeZone(SafeZoneCreate):
    id: UUID
    created_at: datetime


class SafeZoneUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    radius_meters: Optional[float] = Field(default=None, gt=0, le=100000)
    enabled: Optional[bool] = None


class SafeZoneCheck(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_meters: Optional[float] = Field(default=None, ge=0, le=10000)


class SafeZoneStatus(BaseModel):
    status: str = Field(pattern="^(inside|outside|no_zones)$")
    zone: Optional[SafeZone] = None
    distance_meters: Optional[float] = None
    message: str
    family_alert_status: Optional[str] = None


class CognitiveExerciseCreate(BaseModel):
    memory_id: UUID
    category: str = Field(default="recall", pattern="^(recall|orientation|naming|movement)$")


class ScheduledExerciseCreate(BaseModel):
    question: str = Field(min_length=3, max_length=300)
    expected_answer: str = Field(min_length=1, max_length=300)
    scheduled_at: datetime
    category: str = Field(default="recall", pattern="^(recall|orientation|naming|movement)$")
    notes: Optional[str] = Field(default=None, max_length=500)


class CognitiveExercise(BaseModel):
    id: UUID
    memory_id: Optional[UUID] = None
    category: str
    question: str
    expected_answer: str
    created_at: datetime
    status: str = Field(pattern="^(pending|completed)$")
    correct: Optional[bool] = None
    answered_at: Optional[datetime] = None
    notes: Optional[str] = None
    scheduled_at: Optional[datetime] = None
    asked_at: Optional[datetime] = None
    patient_answer: Optional[str] = None
    response_seconds: Optional[int] = None
    abandoned: bool = False


class CognitiveExerciseAnswer(BaseModel):
    correct: bool
    notes: Optional[str] = Field(default=None, max_length=500)


class CognitiveExerciseResponse(BaseModel):
    answer: str = Field(min_length=1, max_length=1000)


class CognitiveExerciseSummary(BaseModel):
    total: int
    pending: int
    completed: int
    correct: int
    accuracy: float


class CognitiveExerciseReport(BaseModel):
    period: str
    since: datetime
    completed: int
    correct: int
    accuracy: float
    summary: str


class StatsDay(BaseModel):
    date: str
    exercises: int
    exercises_correct: int
    accuracy: float
    alerts: int
    urgent: int
    abandoned: int = 0
    movement: int = 0
    avg_response_seconds: Optional[float] = None


class StatsSummary(BaseModel):
    exercises_completed: int
    accuracy: float
    alerts: int
    trend: str
    abandoned: int = 0
    movement: int = 0
    avg_response_seconds: Optional[float] = None


class StatsCategory(BaseModel):
    category: str
    exercises: int
    correct: int
    accuracy: float


class StatsEvolution(BaseModel):
    generated_at: datetime
    days: list[StatsDay]
    summary: StatsSummary
    categories: list[StatsCategory] = Field(default_factory=list)


class StatsInsight(BaseModel):
    insight: str
    generated_at: datetime
    generated_by: str
    cached: bool = False


class CalendarEventCreate(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    category: str = Field(default="other", pattern="^(medication|routine|appointment|other)$")
    start_at: datetime
    duration_minutes: int = Field(default=30, ge=0, le=1440)
    reminder_minutes_before: int = Field(default=15, ge=0, le=1440)
    notes: Optional[str] = Field(default=None, max_length=500)
    for_patient: bool = True
    enabled: bool = True
    recurrence: str = Field(default="none", pattern="^(none|daily|weekly|monthly)$")
    recurrence_interval: int = Field(default=1, ge=1, le=366)
    recurrence_until: Optional[date] = None
    recurrence_weekdays: Optional[list[int]] = None


class CalendarEvent(CalendarEventCreate):
    id: UUID
    created_at: datetime
    reminded_at: Optional[datetime] = None


class CalendarEventUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    category: Optional[str] = Field(default=None, pattern="^(medication|routine|appointment|other)$")
    start_at: Optional[datetime] = None
    duration_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    reminder_minutes_before: Optional[int] = Field(default=None, ge=0, le=1440)
    notes: Optional[str] = Field(default=None, max_length=500)
    for_patient: Optional[bool] = None
    enabled: Optional[bool] = None
    recurrence: Optional[str] = Field(default=None, pattern="^(none|daily|weekly|monthly)$")
    recurrence_interval: Optional[int] = Field(default=None, ge=1, le=366)
    recurrence_until: Optional[date] = None
    recurrence_weekdays: Optional[list[int]] = None


class CalendarReminder(BaseModel):
    event_id: UUID
    title: str
    category: str
    start_at: datetime
    message: str
    for_patient: bool = True


class VoiceReminder(BaseModel):
    event_id: UUID
    message: str
    created_at: datetime
    kind: str = "reminder"
    id: Optional[UUID] = None


class VoiceReminderAck(BaseModel):
    ids: list[UUID] = Field(default_factory=list)


class VoiceReminderRelease(BaseModel):
    ids: list[UUID] = Field(default_factory=list)


class VoiceReminderClaim(BaseModel):
    reminders: list[VoiceReminder] = Field(default_factory=list)
    lease_seconds: int = 90


VOICE_REMINDER_LEASE_SECONDS = 90


class CalendarTickResult(BaseModel):
    at: datetime
    reminders: list[CalendarReminder]


class FaceCandidate(BaseModel):
    person_id: UUID
    confidence: float = Field(ge=0, le=100)


class RecognitionResult(BaseModel):
    status: str = Field(pattern="^(confirmed|known|unknown|review_required|rate_limited)$")
    person: Optional[Person] = None
    confidence: Optional[float] = None
    review_id: Optional[UUID] = None
    reason: Optional[str] = None
    is_patient: bool = False


class ReviewSuggestion(BaseModel):
    relationship: str = Field(min_length=1, max_length=40)
    display_name: Optional[str] = Field(default=None, max_length=80)
    person_id: Optional[UUID] = None
    confidence: str = Field(pattern="^(high|medium)$")
    context: str = Field(default="", max_length=200)
    created_at: datetime
    dismissed: bool = False


class ReviewItem(BaseModel):
    id: UUID
    created_at: datetime
    status: str
    candidate_person_ids: list[UUID]
    confidences: list[float]
    resolved_person_id: Optional[UUID] = None
    suggestion: Optional[ReviewSuggestion] = None


class ReviewResolution(BaseModel):
    person_id: Optional[UUID] = None


KINSHIP_TERMS: dict[str, tuple[str, ...]] = {
    "hija": ("hija", "filla"),
    "hijo": ("hijo", "fillo"),
    "nieta": ("nieta",),
    "nieto": ("nieto",),
    "esposa": ("esposa", "mujer", "muller"),
    "marido": ("marido",),
    "hermana": ("hermana", "irmá", "irma"),
    "hermano": ("hermano", "irmán", "irman"),
    "madre": ("madre", "nai"),
    "padre": ("padre", "pai"),
    "cuidadora": ("cuidadora",),
    "cuidador": ("cuidador",),
    "sobrina": ("sobrina",),
    "sobrino": ("sobrino",),
    "prima": ("prima",),
    "primo": ("primo",),
    "vecina": ("vecina",),
    "vecino": ("vecino",),
}

REVIEW_SUGGESTION_STOP_NAMES = {
    "es", "é", "esta", "está", "mi", "miña", "a", "de", "y", "que", "no", "le",
    "se", "tiene", "quere", "vai", "ven", "viene", "estaba", "co", "con",
}


def suggest_identity_from_transcripts(transcripts: Sequence[str]) -> Optional[dict]:
    """Hipotesis de parentesco a partir de transcripciones recientes.

    Reglas conservadoras: solo sugiere con UNA persona nombrada (confianza alta) o UNA
    relacion sin nombre (confianza media). Con varias personas distintas o sin contexto, None.
    """
    surfaces = {surface: canonical for canonical, forms in KINSHIP_TERMS.items() for surface in forms}
    relation_alternation = "|".join(sorted((re.escape(surface) for surface in surfaces), key=len, reverse=True))
    name_pattern = r"([A-ZÁÉÍÓÚÑ][a-záéíóúñü]{1,20})"
    hypotheses: dict[tuple[str, Optional[str]], dict] = {}

    def add(relationship: Optional[str], name: Optional[str], text: str) -> None:
        if relationship is None:
            return
        if name is not None and name in REVIEW_SUGGESTION_STOP_NAMES:
            name = None
        key = (relationship, name)
        if key not in hypotheses:
            hypotheses[key] = {
                "relationship": relationship,
                "name": name,
                "context": " ".join((text or "").split())[:200],
            }

    for text in transcripts:
        original = text or ""
        if not original.strip():
            continue
        for match in re.finditer(
            rf"(?:mi|a miña|miña)\s+({relation_alternation})\s+{name_pattern}",
            original,
            flags=re.IGNORECASE,
        ):
            add(surfaces.get(match.group(1).lower()), match.group(2), original)
        for match in re.finditer(
            rf"{name_pattern}\s+(?:es|é)\s+(?:mi|a miña)\s+({relation_alternation})",
            original,
            flags=re.IGNORECASE,
        ):
            add(surfaces.get(match.group(2).lower()), match.group(1), original)
        for match in re.finditer(
            rf"(?:mi|a miña|miña)\s+({relation_alternation})\b",
            original,
            flags=re.IGNORECASE,
        ):
            add(surfaces.get(match.group(1).lower()), None, original)

    named = {key: value for key, value in hypotheses.items() if value["name"]}
    named_values = {value["name"].casefold() for value in named.values()}
    if len(named_values) > 1:
        return None
    if len(named_values) == 1:
        value = next(iter(named.values()))
        return {
            "relationship": value["relationship"],
            "display_name": value["name"],
            "confidence": "high",
            "context": value["context"],
        }
    relationships = {value["relationship"] for value in hypotheses.values()}
    if len(relationships) == 1 and hypotheses:
        value = next(iter(hypotheses.values()))
        return {
            "relationship": value["relationship"],
            "display_name": None,
            "confidence": "medium",
            "context": value["context"],
        }
    return None


def _load_review_suggestion(raw: Optional[str]) -> Optional[ReviewSuggestion]:
    if not raw:
        return None
    try:
        return ReviewSuggestion.model_validate(json.loads(raw))
    except Exception:
        return None


def recent_conversation_transcripts(limit: int = 60, window_minutes: int = 15) -> list[str]:
    """Transcripciones de conversacion recientes (mas antigua primero) para la hipotesis."""
    since = now() - timedelta(minutes=window_minutes)
    try:
        events = repository.list_events(limit, "conversation")
    except Exception:
        return []
    transcripts = []
    for event in events:
        if event.created_at < since:
            continue
        metadata = event.metadata or {}
        if metadata.get("transcript"):
            transcripts.append(event.summary)
    transcripts.reverse()
    return transcripts


def build_review_suggestion() -> Optional[ReviewSuggestion]:
    """Sugerencia para una revision nueva; nunca confirma identidades por si sola."""
    hypothesis = suggest_identity_from_transcripts(recent_conversation_transcripts())
    if hypothesis is None:
        return None
    person_id = None
    display_name = hypothesis.get("display_name")
    if display_name:
        wanted = display_name.casefold()
        for person in repository.people.values():
            if person.display_name.casefold() == wanted:
                person_id = person.id
                break
    return ReviewSuggestion(
        relationship=hypothesis["relationship"],
        display_name=display_name,
        person_id=person_id,
        confidence=hypothesis["confidence"],
        context=hypothesis.get("context", "")[:200],
        created_at=now(),
    )


class PostalAddress(BaseModel):
    street_address: str = Field(default="", max_length=200)
    postal_code: str = Field(default="", max_length=20)
    locality: str = Field(default="", max_length=100)
    province: str = Field(default="", max_length=100)
    country: str = Field(default="España", max_length=100)
    access_notes: str = Field(default="", max_length=500)
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)

    def label(self) -> str:
        return ", ".join(part for part in (
            self.street_address, self.postal_code, self.locality, self.province, self.country
        ) if part)


class CareContactCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    phone_e164: str = Field(pattern=r"^\+[1-9]\d{7,14}$")
    role: str = Field(default="family", pattern="^(family|caregiver)$")
    whatsapp_consent: bool
    priority: int = Field(default=1, ge=1, le=5)
    alerts_enabled: bool = True
    known_person_id: Optional[UUID] = None
    alternate_phone_e164: Optional[str] = Field(default=None, pattern=r"^\+[1-9]\d{7,14}$")
    address: PostalAddress = Field(default_factory=PostalAddress)
    availability_notes: str = Field(default="", max_length=500)
    preferred_channel: str = Field(default="whatsapp", pattern="^(whatsapp|sms|call)$")
    emergency_share_scope: str = Field(default="full", pattern="^(full|location|basic)$")
    emergency_notes: str = Field(default="", max_length=500)


class CareContactUpdate(BaseModel):
    display_name: Optional[str] = Field(default=None, min_length=1, max_length=80)
    phone_e164: Optional[str] = Field(default=None, pattern=r"^\+[1-9]\d{7,14}$")
    role: Optional[str] = Field(default=None, pattern="^(family|caregiver)$")
    whatsapp_consent: Optional[bool] = None
    priority: Optional[int] = Field(default=None, ge=1, le=5)
    alerts_enabled: Optional[bool] = None
    known_person_id: Optional[UUID] = None
    alternate_phone_e164: Optional[str] = Field(default=None, pattern=r"^\+[1-9]\d{7,14}$")
    address: Optional[PostalAddress] = None
    availability_notes: Optional[str] = Field(default=None, max_length=500)
    preferred_channel: Optional[str] = Field(default=None, pattern="^(whatsapp|sms|call)$")
    emergency_share_scope: Optional[str] = Field(default=None, pattern="^(full|location|basic)$")
    emergency_notes: Optional[str] = Field(default=None, max_length=500)


class CareContact(CareContactCreate):
    id: UUID
    created_at: datetime


class CaredPersonProfile(BaseModel):
    preferred_name: str = Field(min_length=1, max_length=80)
    full_name: str = Field(default="", max_length=120)
    birth_year: Optional[int] = Field(default=None, ge=1900, le=2100)
    conditions: list[str] = Field(default_factory=list, max_length=20)
    communication_preferences: str = Field(default="", max_length=1000)
    emergency_notes: str = Field(default="", max_length=1000)
    care_notes: str = Field(default="", max_length=2000)
    face_enrollment_samples: int = Field(default=0, ge=0, le=5)
    face_enrollment_complete: bool = False
    profile_photo_available: bool = False
    phone_e164: Optional[str] = Field(default=None, pattern=r"^\+[1-9]\d{7,14}$")
    home_address: PostalAddress = Field(default_factory=PostalAddress)
    address_verified_at: Optional[datetime] = None
    safe_points: list[PostalAddress] = Field(default_factory=list, max_length=10)


class LocationQuestion(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_meters: float = Field(default=100, ge=0, le=10000)
    recorded_at: Optional[datetime] = None


class LocationAnswer(BaseModel):
    status: str
    message: str
    place_label: Optional[str] = None
    distance_meters: Optional[float] = None
    accuracy_meters: float
    age_seconds: Optional[float] = None
    location_source: Optional[str] = None


class LastKnownLocation(BaseModel):
    available: bool
    status: str
    message: str
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    accuracy_meters: Optional[float] = None
    recorded_at: Optional[datetime] = None
    age_seconds: Optional[float] = None
    location_source: Optional[str] = None


class OnboardingCreate(BaseModel):
    cared_person: CaredPersonProfile
    family_contacts: list[CareContactCreate] = Field(min_length=1, max_length=5)
    data_processing_consent: bool


class OnboardingConfiguration(BaseModel):
    cared_person: CaredPersonProfile
    family_contacts: list[CareContact]
    data_processing_consent: bool
    configured_at: datetime


class EmergencyAlertCreate(BaseModel):
    kind: str = Field(pattern="^(episode|lost|hazard|medication|reminder)$")
    alert_type: Optional[str] = Field(default=None, max_length=60)
    spoken_message: str = Field(min_length=1, max_length=500)
    # KAN-221: explicacion legible de lo que ha pasado segun la IA (camara/voz/acustica).
    context: Optional[str] = Field(default=None, max_length=800)
    explicit_help_request: bool
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    location_accuracy_meters: Optional[float] = Field(default=None, ge=0, le=10000)
    location_source: Optional[str] = Field(default=None, pattern="^(gps|network|last_known)$")
    location_recorded_at: Optional[datetime] = None
    tracking_url: Optional[str] = Field(default=None, max_length=500)
    # KAN-257: que dispositivo detecto el peligro (gafas, movil, Tapo, reloj...).
    detected_by: Optional[str] = Field(default=None, max_length=80)


class EmergencyAlertSubmission(EmergencyAlertCreate):
    evidence_image_base64: Optional[str] = Field(default=None, max_length=20_000_000)
    evidence_mime_type: Optional[str] = Field(default=None, pattern="^image/jpeg$")
    evidence_captured_at: Optional[datetime] = None


class EmergencyAlert(EmergencyAlertCreate):
    id: UUID
    created_at: datetime
    delivery_status: str
    provider_message_id: Optional[str] = None


# KAN-221: etiquetas legibles por tipo de alerta (antes llegaba el codigo "hazard").
ALERT_KIND_LABELS = {
    "episode": "episodio",
    "lost": "persona perdida",
    "hazard": "peligro en casa",
    "medication": "medicacion",
    "reminder": "recordatorio",
}

LOCATION_APPROXIMATE_METERS = 50.0
LOCATION_REFRESH_AFTER = timedelta(seconds=90)
LOCATION_STALE_AFTER = timedelta(minutes=10)
LOCATION_MAX_AGE = timedelta(minutes=30)
# KAN-205: la app solo puede entregar un fix fresco (GPS/red) o, si no lo consigue, su ultima
# posicion conocida (hasta 15 min). Pasado ese margen no se puede afirmar donde esta la persona.
LOCATION_ANSWER_FRESH_AGE = timedelta(minutes=5)
LOCATION_ANSWER_LAST_KNOWN_AGE = timedelta(minutes=15)


def location_age_minutes(recorded_at: Optional[datetime], reference: Optional[datetime] = None) -> int:
    reference = reference or now()
    if recorded_at is None:
        return 0
    return max(0, int((reference - recorded_at).total_seconds() // 60))


def minutes_label(minutes: int) -> str:
    return "1 minuto" if minutes == 1 else f"{minutes} minutos"


FAMILY_FALL_LABELS = ("caída", "caida", "golpe", "fall", "impacto")
CONFIRMATION_FOOTER = (
    "Me quedo esperando tu confirmación. Si no respondes, en unos minutos avisaré al 112."
)


def _family_patient_name() -> str:
    profile = repository.get_patient_profile()
    if profile is not None and getattr(profile, "preferred_name", None):
        return profile.preferred_name
    return "la persona a la que cuida Faro"


def _looks_patient_directed(text: str) -> bool:
    lowered = (text or "").casefold()
    markers = ("¿te ", "te he visto", "te he oído", "no te ", "quédate", "quedate",
               "estoy contigo", "no intentes", "respira despacio")
    return any(marker in lowered for marker in markers)


def _family_location_line(
    alert: EmergencyAlertCreate, reference: datetime, home_label: Optional[str],
) -> str:
    if alert.latitude is not None and alert.longitude is not None:
        line = f"Ubicación: https://maps.google.com/?q={alert.latitude},{alert.longitude}"
        age_minutes = location_age_minutes(alert.location_recorded_at, reference)
        stale_minutes = int(LOCATION_STALE_AFTER.total_seconds() // 60)
        if age_minutes >= stale_minutes:
            line += f" (última posición conocida, hace {minutes_label(age_minutes)})"
        elif alert.location_accuracy_meters is not None:
            line += f" (precisión ±{round(alert.location_accuracy_meters)} m)"
        if alert.tracking_url:
            line += f"\nSeguimiento en directo: {alert.tracking_url}"
        return line
    if alert.tracking_url:
        return f"Seguimiento en directo: {alert.tracking_url}"
    if home_label:
        return f"Domicilio: {home_label}"
    return ""


def build_family_alert_message(
    alert: EmergencyAlertCreate,
    reference: Optional[datetime] = None,
    home_label: Optional[str] = None,
    has_photo: bool = False,
) -> str:
    """KAN-253: mensaje para la FAMILIA (WhatsApp), nunca dirigido al paciente."""
    reference = reference or now()
    name = _family_patient_name()
    label = (alert.alert_type or ALERT_KIND_LABELS.get(alert.kind, alert.kind)).strip()
    detail = (alert.context or "").strip()
    if not detail and alert.spoken_message and not _looks_patient_directed(alert.spoken_message):
        detail = alert.spoken_message.strip()
    if detail and detail[-1] not in ".:!?":
        detail += "."
    location_line = _family_location_line(alert, reference, home_label)
    steps_default = (
        "Cómo actuar:\n"
        f"1. Comprueba cómo está {name}.\n"
        "2. Llama al 112 si no responde, tiene dolor intenso, sangrado o mareos.\n"
        "3. Si está bien, dale apoyo con calma y valora si necesita atención médica."
    )
    steps_fall = (
        "Cómo actuar:\n"
        "1. Comprueba si está bien: llámale o acércate y confirma que responde, "
        "está consciente y no tiene heridas graves.\n"
        "2. Llama al 112 si no responde, está desorientado/a, tiene dolor intenso, "
        "sangrado, mareos o no puede levantarse.\n"
        "3. Si está bien, dale apoyo con calma, revisa si tiene golpes y valora si "
        "necesita atención médica."
    )
    is_vitals = "constantes" in label.casefold()
    device_line = f"Detectado por: {alert.detected_by.strip()}." if (alert.detected_by or "").strip() else ""
    is_escalation = label.casefold().startswith("sin confirmación") or label.casefold().startswith("sin confirmacion")
    footer = "" if is_escalation else CONFIRMATION_FOOTER
    if is_vitals:
        header = [f"Aviso de Faro da Memoria para la familia de {name}."]
        if device_line:
            header.append(device_line)
        header.append(f"Constantes del reloj: {detail}" if detail else "Constantes del reloj.")
        if location_line:
            header.append(location_line)
        if has_photo:
            header.append("Se adjunta la última foto de la cámara.")
        header.append(steps_default)
        if footer:
            header.append(footer)
        return "\n".join(line for line in header if line).strip()
    header = [f"Aviso de Faro da Memoria para la familia de {name}."]
    if device_line:
        header.append(device_line)
    if detail:
        header.append(f"Qué ha pasado: {detail}")
    else:
        header.append(f"Qué ha pasado: posible {label.lower()}.")
    if location_line:
        header.append(location_line)
    if has_photo:
        header.append("Se adjunta la foto que ha tomado la cámara.")
    vitals = health_vitals_note().strip()
    if vitals and not is_vitals:
        header.append(vitals)
    if any(token in label.casefold() or token in detail.casefold() for token in FAMILY_FALL_LABELS) or is_escalation:
        header.append(steps_fall if not is_escalation else steps_default)
    else:
        header.append(steps_default)
    if footer:
        header.append(footer)
    return "\n".join(line for line in header if line).strip()


def build_alert_message(
    alert: EmergencyAlertCreate, reference: Optional[datetime] = None,
    home_label: Optional[str] = None,
) -> str:
    """Compatibilidad KAN-41/KAN-147: alias del mensaje para la familia (KAN-253)."""
    return build_family_alert_message(alert, reference=reference, home_label=home_label)


def prefer_location(new: LocationPoint, current: Optional[LocationPoint]) -> bool:
    """True si la lectura nueva mejora o refresca la posición ya guardada."""
    if current is None:
        return True
    new_at = new.recorded_at or now()
    current_at = current.recorded_at or now()
    if new_at < current_at - LOCATION_REFRESH_AFTER:
        return False
    if (new.accuracy_meters is not None and current.accuracy_meters is not None
            and new.accuracy_meters > current.accuracy_meters
            and new_at - current_at < LOCATION_REFRESH_AFTER):
        return False
    return True


class EventCreate(BaseModel):
    kind: str = Field(pattern="^(conversation|episode|help_request|location|recognition|caregiver_action|hazard|object_location|routine|system)$")
    summary: str = Field(min_length=1, max_length=1000)
    source: str = Field(pattern="^(glasses|phone|portal|backend)$")
    severity: str = Field(default="info", pattern="^(info|attention|urgent)$")
    occurred_at: Optional[datetime] = None
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    metadata: dict[str, Union[str, int, float, bool, None]] = Field(default_factory=dict)


class Event(EventCreate):
    id: UUID
    created_at: datetime


class ConversationMemoryMatch(BaseModel):
    event_id: UUID
    summary: str
    speaker: str
    occurred_at: datetime
    relevance: float = Field(ge=0)


class FamilyQuestion(BaseModel):
    question: str = Field(min_length=2, max_length=500)
    language: Optional[str] = Field(default=None, pattern="^(es|gl|en)$")
    conversation_id: Optional[str] = Field(default=None, min_length=6, max_length=64)


class FamilyAnswerSource(BaseModel):
    event_id: UUID
    kind: str
    summary: str
    occurred_at: datetime
    speaker: Optional[str] = None


class FamilyAnswer(BaseModel):
    answer: str
    language: str
    generated_by: str = Field(pattern="^(openai|summary)$")
    window_start: datetime
    window_end: datetime
    conversation_id: str
    end_conversation: bool = False
    sources: list[FamilyAnswerSource] = Field(default_factory=list)


class LocationPoint(BaseModel):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy_meters: Optional[float] = Field(default=None, ge=0, le=10000)
    source: Optional[str] = Field(default=None, pattern="^(gps|network|last_known)$")
    battery_percent: Optional[int] = Field(default=None, ge=0, le=100)
    recorded_at: Optional[datetime] = None


class LocationSessionCreate(BaseModel):
    explicit_help_request: bool = False
    automatic_hazard: bool = False
    duration_minutes: int = Field(default=60, ge=5, le=240)


class LocationSession(BaseModel):
    id: UUID
    share_token: str
    created_at: datetime
    expires_at: datetime
    status: str = Field(pattern="^(active|stopped|expired)$")
    last_location: Optional[LocationPoint] = None


class ProtectiveObservationCreate(BaseModel):
    kind: str = Field(pattern="^(cookware_heating|fridge_open|keys_location|door_open|water_running|smoke_or_fire|broken_glass|dangerous_impact)$")
    observed: bool
    confidence: float = Field(ge=0, le=1)
    description: str = Field(min_length=1, max_length=500)
    location_label: Optional[str] = Field(default=None, max_length=200)
    observed_at: Optional[datetime] = None
    evidence_image_base64: Optional[str] = Field(default=None, max_length=20_000_000)
    evidence_mime_type: Optional[str] = Field(default=None, pattern="^image/jpeg$")
    evidence_captured_at: Optional[datetime] = None


class ProtectiveObservationDecision(BaseModel):
    action: str = Field(pattern="^(none|warn|remind|remember)$")
    message: Optional[str] = None
    consecutive_observations: int
    family_alert_status: Optional[str] = None
    photo_delivery_status: Optional[str] = None
    location_included: bool = False


class AccountSummary(BaseModel):
    account_id: str
    product_name: str = "Faro de la Memoria"
    plan: str
    status: str
    billing_model: str = "flat_rate"
    interactions: str = "unlimited"
    provider_accounts_required: bool = False


class PairingInviteCreate(BaseModel):
    role: str = Field(pattern="^(family|caregiver|clinician)$")


class PairingInvite(BaseModel):
    code: str
    role: str
    expires_at: datetime


class PairingClaim(BaseModel):
    code: str = Field(min_length=8, max_length=8)


class PairingResult(BaseModel):
    care_circle_id: str
    role: str
    linked: bool
    device_credential: str


class DeviceCredentialStatus(BaseModel):
    active: bool
    care_circle_id: str
    role: str


class SessionTokenRequest(BaseModel):
    role: str = Field(default="family", pattern="^(family|caregiver|clinician|patient)$")
    subject: str = Field(default="family-user", min_length=1, max_length=120)
    ttl_seconds: int = Field(default=SESSION_DEFAULT_TTL_SECONDS, ge=60, le=86400)
    care_circle_id: Optional[str] = None


class SessionTokenResponse(BaseModel):
    token: str
    token_type: str = "Bearer"
    expires_in: int
    care_circle_id: str


class CameraInventoryItem(BaseModel):
    id: str
    name: str
    kind: str = "camera"
    location: str = "Casa"
    online: bool = False
    last_frame_at: Optional[datetime] = None


class DeviceInventoryItem(BaseModel):
    id: str
    role: str
    created_at: datetime
    revoked: bool


class SourceActivity(BaseModel):
    source: str
    last_event_at: Optional[datetime] = None
    events_24h: int = 0
    battery_percent: Optional[int] = None


class DeviceSettings(BaseModel):
    source: str
    microphone: bool = False
    camera: bool = False
    location: bool = False
    tracking: bool = False
    updated_at: Optional[datetime] = None


class DeviceSettingsUpdate(BaseModel):
    microphone: bool
    camera: bool
    location: bool
    tracking: bool


class DeviceConnectionTestRequest(BaseModel):
    device: str = Field(pattern="^(glasses|phone|portal|backend|camera)$")


class DeviceConnectionTest(BaseModel):
    device: str
    label: str
    online: bool
    checked_at: datetime
    detail: str
    latency_ms: int
    last_activity_at: Optional[datetime] = None


class DeviceInventory(BaseModel):
    devices: list[DeviceInventoryItem]
    sources: list[SourceActivity]
    video_consent: bool = False
    updated_at: datetime
    cameras: list[CameraInventoryItem] = Field(default_factory=list)
    settings: list[DeviceSettings] = Field(default_factory=list)


class VideoConsentUpdate(BaseModel):
    granted: bool
    notes: str = Field(default="", max_length=300)


class AppErrorReport(BaseModel):
    """KAN-191: error enviado por una aplicacion (gafas, movil o portal)."""

    app: str = Field(min_length=1, max_length=120)
    version: str = Field(default="desconocida", max_length=120)
    message: str = Field(min_length=1, max_length=2000)
    context: str = Field(default="", max_length=4000)
    traceback_text: str = Field(default="", max_length=20000)


class AppErrorRecord(BaseModel):
    id: str
    app: str
    version: str
    message: str
    context: str
    traceback: str
    created_at: datetime
    fingerprint: str
    ticket_key: Optional[str] = None


def normalize_app_error_text(value: str) -> str:
    """Normaliza ids, direcciones y numeros para que el mismo fallo comparta fingerprint."""
    text = (value or "").strip().lower()
    text = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<uuid>", text)
    text = re.sub(r"\b0x[0-9a-f]+\b", "<hex>", text)
    text = re.sub(r"\b\d+\b", "<n>", text)
    return re.sub(r"\s+", " ", text)[:600]


def app_error_fingerprint(app: str, message: str, traceback_text: str) -> str:
    """Huella estable del error: mismo fallo -> mismo fingerprint -> un solo ticket."""
    payload = "|".join((
        normalize_app_error_text(app),
        normalize_app_error_text(message),
        normalize_app_error_text(traceback_text),
    ))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class TrackerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    kind: str = Field(default="keys", pattern="^(keys|wallet|bag|other)$")


class TrackerUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=60)
    kind: Optional[str] = Field(default=None, pattern="^(keys|wallet|bag|other)$")


class TrackerStatusUpdate(BaseModel):
    status: str = Field(pattern="^(near|far|lost|unknown|home)$")
    place: str = Field(default="", max_length=120)
    source: str = Field(default="manual", pattern="^(manual|phone|portal|ai|tracker|ble)$")
    # KAN-185: coordenadas del movil cuando detecta el llavero.
    latitude: Optional[float] = Field(default=None, ge=-90, le=90)
    longitude: Optional[float] = Field(default=None, ge=-180, le=180)
    location_accuracy_meters: Optional[float] = Field(default=None, ge=0, le=10000)


class Tracker(BaseModel):
    id: UUID
    name: str
    kind: str = "keys"
    status: str = "unknown"
    place: str = ""
    source: str = "manual"
    last_seen_at: Optional[datetime] = None
    updated_at: datetime
    # KAN-185: ultima posicion conocida (coordenadas del movil al detectar el llavero).
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    location_accuracy_meters: Optional[float] = None
    located_at: Optional[datetime] = None



class LiveViewRequestCreate(BaseModel):
    source: str = Field(pattern="^(glasses|phone)$")
    reason: str = Field(default="", max_length=300)


class LiveViewStatusUpdate(BaseModel):
    status: str = Field(pattern="^(active|completed|cancelled|denied)$")


class LiveViewRequest(BaseModel):
    id: UUID
    source: str
    requester: str
    reason: str = ""
    status: str = Field(pattern="^(pending|active|completed|cancelled|denied)$")
    created_at: datetime
    updated_at: datetime
    frame_count: int = 0
    last_frame_at: Optional[datetime] = None


class LiveViewFrameAck(BaseModel):
    id: UUID
    status: str
    frame_count: int
    received_bytes: int
    last_frame_at: datetime


class HelpProtocolContact(BaseModel):
    display_name: str
    role: str
    phone_e164: str
    alternate_phone_e164: Optional[str] = None
    spelled_name: str = ""


class HelpProtocol(BaseModel):
    patient_name: str = ""
    location_label: str = ""
    phrase_gl: str = ""
    phrase_es: str = ""
    contact: Optional[HelpProtocolContact] = None
    alternate: Optional[HelpProtocolContact] = None
    guidance: str = ""
    updated_at: datetime


class LongitudinalSeriesPoint(BaseModel):
    date: date
    help_requests: int = 0
    hazards: int = 0
    disorientation: int = 0
    location_incidents: int = 0
    escalations: int = 0
    impacts: int = 0
    urgent: int = 0


class LongitudinalPanel(BaseModel):
    period_days: int
    since: datetime
    until: datetime
    totals: dict[str, int]
    previous_totals: dict[str, int]
    delta_percent: dict[str, float]
    by_day: list[LongitudinalSeriesPoint]
    by_hour: list[int]
    severity: dict[str, int]
    notes: str


class FaceProvider(Protocol):
    def enroll(self, person_id: UUID, images: list[bytes]) -> int: ...
    def search(self, image: bytes) -> list[FaceCandidate]: ...
    def delete(self, person_id: UUID) -> None: ...


@dataclass(frozen=True)
class AlertDelivery:
    message_id: Optional[str]
    photo_message_id: Optional[str] = None
    photo_status: str = "not_requested"
    channel: str = "text"
    template_error: Optional[str] = None


class AlertProvider(Protocol):
    def send(self, contact: CareContact, alert: EmergencyAlertCreate, image: Optional[bytes] = None) -> AlertDelivery: ...


def _alert_label(alert: EmergencyAlertCreate) -> str:
    """KAN-221: las alertas de peligro se anuncian como "Posible <tipo>"."""
    label = (alert.alert_type or ALERT_KIND_LABELS.get(alert.kind, alert.kind)).strip()
    if alert.kind in {"hazard", "episode", "lost"} and label and not label.lower().startswith("posible"):
        label = f"Posible {label}"
    return label


class NoopAlertProvider:
    def send(self, contact: CareContact, alert: EmergencyAlertCreate, image: Optional[bytes] = None) -> AlertDelivery:
        return AlertDelivery(message_id=None, photo_status="test_mode" if image else "not_requested")


class MetaWhatsAppProvider:
    def __init__(
        self, phone_number_id: str, token: str, template_name: str,
        template_language: str = "es", prefer_template: bool = True,
    ) -> None:
        self.url = f"https://graph.facebook.com/v23.0/{phone_number_id}/messages"
        self.media_url = f"https://graph.facebook.com/v23.0/{phone_number_id}/media"
        self.token = token
        self.template_name = template_name
        self.template_language = template_language
        self.prefer_template = prefer_template

    def _post_json(self, payload: bytes) -> dict:
        request = urllib.request.Request(self.url, data=payload, method="POST", headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
        })
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.loads(response.read())

    def _upload_jpeg(self, image: bytes) -> str:
        boundary = f"faro-{secrets.token_hex(16)}"
        parts = [
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"messaging_product\"\r\n\r\nwhatsapp\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"type\"\r\n\r\nimage/jpeg\r\n".encode(),
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"faro-alert.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n".encode(),
            image,
            f"\r\n--{boundary}--\r\n".encode(),
        ]
        request = urllib.request.Request(self.media_url, data=b"".join(parts), method="POST", headers={
            "Authorization": f"Bearer {self.token}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        })
        with urllib.request.urlopen(request, timeout=15) as response:
            media_id = json.loads(response.read()).get("id")
        if not media_id:
            raise RuntimeError("WhatsApp did not return a media identifier")
        return media_id

    def send(self, contact: CareContact, alert: EmergencyAlertCreate, image: Optional[bytes] = None) -> AlertDelivery:
        # KAN-60: cada contacto recibe solo los datos que tiene autorizados.
        scope = getattr(contact, "emergency_share_scope", "full")
        profile = repository.get_patient_profile()
        home = profile.home_address if profile is not None else None
        home_label = (home.label() if home else None) or None
        share_location = scope in ("full", "location")
        share_home = scope == "full"
        # KAN-253: el mensaje se escribe siempre para la familia, nunca para el paciente.
        allowed_home = home_label if share_home else None
        if not share_location:
            alert = alert.model_copy(update={
                "latitude": None, "longitude": None,
                "location_accuracy_meters": None, "location_source": None,
                "location_recorded_at": None, "tracking_url": None,
            })
        message = build_family_alert_message(alert, home_label=allowed_home, has_photo=bool(image))
        # WhatsApp rechaza saltos de linea en los parametros de plantilla (#132018):
        # la plantilla va en una sola linea; el texto y el pie de foto conservan el formato.
        template_body = " ".join(
            build_family_alert_message(alert, home_label=allowed_home, has_photo=bool(image)).split()
        )[:1000]
        text_payload = json.dumps({
            "messaging_product": "whatsapp",
            "to": contact.phone_e164.removeprefix("+"),
            "type": "text",
            "text": {"body": message},
        }).encode("utf-8")
        template_payload = json.dumps({
            "messaging_product": "whatsapp",
            "to": contact.phone_e164.removeprefix("+"),
            "type": "template",
            "template": {
                "name": self.template_name,
                "language": {"code": self.template_language},
                "components": [{"type": "body", "parameters": [
                    {"type": "text", "text": alert.alert_type or ALERT_KIND_LABELS.get(alert.kind, alert.kind)},
                    {"type": "text", "text": template_body},
                ]}],
            },
        }).encode("utf-8")
        attempts = (
            (("template", template_payload), ("text", text_payload)) if self.prefer_template
            else (("text", text_payload), ("template", template_payload))
        )
        result, last_error, channel, template_error = None, None, "text", None
        for name, payload in attempts:
            try:
                result = self._post_json(payload)
                channel = name
                break
            except urllib.error.HTTPError as error:
                last_error = error.read().decode("utf-8", errors="replace")[:500]
                if name == "template":
                    template_error = last_error
        if result is None:
            raise RuntimeError(f"WhatsApp provider rejected text and template delivery: {last_error}")
        message_id = result.get("messages", [{}])[0].get("id")
        if not image:
            return AlertDelivery(message_id=message_id, channel=channel, template_error=template_error)
        try:
            media_id = self._upload_jpeg(image)
            # KAN-253: el pie de la foto tambien habla a la familia.
            caption = build_family_alert_message(
                alert, home_label=allowed_home, has_photo=False,
            ).strip()[:1024]
            photo_result = self._post_json(json.dumps({
                "messaging_product": "whatsapp",
                "to": contact.phone_e164.removeprefix("+"),
                "type": "image",
                "image": {"id": media_id, "caption": caption},
            }).encode("utf-8"))
            photo_message_id = photo_result.get("messages", [{}])[0].get("id")
            return AlertDelivery(message_id=message_id, photo_message_id=photo_message_id, photo_status="sent", channel=channel, template_error=template_error)
        except (RuntimeError, urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
            return AlertDelivery(message_id=message_id, photo_status="failed", channel=channel, template_error=template_error)

    def send_text(self, phone_e164: str, body: str) -> str:
        """Respuesta libre a un familiar que acaba de escribir (ventana de 24 h de WhatsApp)."""
        payload = json.dumps({
            "messaging_product": "whatsapp",
            "to": phone_e164.removeprefix("+"),
            "type": "text",
            "text": {"body": body[:4000], "preview_url": False},
        }).encode("utf-8")
        result = self._post_json(payload)
        message_id = result.get("messages", [{}])[0].get("id")
        if not message_id:
            raise RuntimeError("WhatsApp did not return a message identifier")
        return message_id

    def download_media(self, media_id: str) -> tuple[bytes, str]:
        """Descarga una nota de voz o imagen recibida por WhatsApp."""
        info_request = urllib.request.Request(
            f"https://graph.facebook.com/v23.0/{media_id}",
            headers={"Authorization": f"Bearer {self.token}"},
        )
        with urllib.request.urlopen(info_request, timeout=15) as response:
            info = json.loads(response.read())
        url = info.get("url")
        if not url:
            raise RuntimeError("WhatsApp did not return a media download url")
        media_request = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(media_request, timeout=30) as response:
            return response.read(), str(info.get("mime_type") or "audio/ogg")


class NoopFaceProvider:
    """Safe local fallback: it never guesses a person's identity."""

    def enroll(self, person_id: UUID, images: list[bytes]) -> int:
        return len(images)

    def search(self, image: bytes) -> list[FaceCandidate]:
        return []

    def delete(self, person_id: UUID) -> None:
        return None


class NoFaceDetectedError(Exception):
    """The image was valid, but the detector could not find a face."""


class RekognitionFaceProvider:
    """Sends bytes directly to Rekognition; no face image is written to disk or S3."""

    def __init__(self, collection_id: str, region: str) -> None:
        import boto3
        self.collection_id = collection_id
        self.client = boto3.client("rekognition", region_name=region)
        try:
            self.client.create_collection(CollectionId=collection_id)
        except self.client.exceptions.ResourceAlreadyExistsException:
            pass

    def enroll(self, person_id: UUID, images: list[bytes]) -> int:
        indexed = 0
        for image in images:
            response = self.client.index_faces(
                CollectionId=self.collection_id, Image={"Bytes": image},
                ExternalImageId=str(person_id), MaxFaces=1, QualityFilter="LOW",
                DetectionAttributes=[],
            )
            indexed += len(response.get("FaceRecords", []))
        return indexed

    def search(self, image: bytes) -> list[FaceCandidate]:
        try:
            response = self.client.search_faces_by_image(
                CollectionId=self.collection_id, Image={"Bytes": image},
                FaceMatchThreshold=CONFIDENCE_MINIMUM, MaxFaces=3,
            )
        except Exception as exc:  # noqa: BLE001 - nunca tumbar la peticion por un frame corrupto
            name = type(exc).__name__
            if name in {"InvalidParameterException", "InvalidImageFormatException"}:
                logging.getLogger("aura.recognition").warning("Frame descartado (%s)", name)
            else:
                logging.getLogger("aura.recognition").warning("Rekognition no disponible: %s", exc)
            raise NoFaceDetectedError from exc
        if response.get("SearchedFaceConfidence", 0.0) < FACE_DETECTION_MINIMUM:
            raise NoFaceDetectedError
        results = []
        for match in response.get("FaceMatches", []):
            external_id = match.get("Face", {}).get("ExternalImageId")
            if external_id:
                results.append(FaceCandidate(person_id=UUID(external_id), confidence=match["Similarity"]))
        return results

    def delete(self, person_id: UUID) -> None:
        paginator = self.client.get_paginator("list_faces")
        face_ids = []
        for page in paginator.paginate(CollectionId=self.collection_id):
            face_ids.extend(face["FaceId"] for face in page.get("Faces", []) if face.get("ExternalImageId") == str(person_id))
        if face_ids:
            self.client.delete_faces(CollectionId=self.collection_id, FaceIds=face_ids)


DEVICE_SOURCE_DEFAULTS: dict[str, tuple[bool, bool, bool, bool]] = {
    "glasses": (True, True, True, True),
    "phone": (True, True, True, True),
    "portal": (True, False, False, False),
    "backend": (False, False, False, False),
}
DEVICE_LABELS = {
    "glasses": "Gafas", "phone": "Móvil", "portal": "Portal",
    "backend": "Servicio", "camera": "Ojo de Faro",
}


class InMemoryRepository:
    """Development repository. DynamoDB replaces it in AWS."""

    def __init__(self) -> None:
        self.data_file = Path(os.environ["AURA_DATA_FILE"]) if os.getenv("AURA_DATA_FILE") else None
        self.people_photo_dir = (
            Path(os.environ["AURA_MEDIA_DIR"]) if os.getenv("AURA_MEDIA_DIR")
            else self.data_file.parent / "person-photos" if self.data_file else None
        )
        if self.people_photo_dir:
            self.people_photo_dir.mkdir(parents=True, exist_ok=True)
        self.review_images_dir = (
            Path(os.environ["AURA_REVIEW_MEDIA_DIR"]) if os.getenv("AURA_REVIEW_MEDIA_DIR")
            else self.data_file.parent / "review-images" if self.data_file else Path("review-images")
        )
        self.review_images_dir.mkdir(parents=True, exist_ok=True)
        self.alert_images_dir = (
            Path(os.environ["AURA_ALERT_MEDIA_DIR"]) if os.getenv("AURA_ALERT_MEDIA_DIR")
            else (self.data_file.parent / "alert-images") if self.data_file else Path("alert-images")
        )
        self.alert_images_dir.mkdir(parents=True, exist_ok=True)
        self.live_view_frames_dir = (
            Path(os.environ["AURA_LIVE_VIEW_DIR"]) if os.getenv("AURA_LIVE_VIEW_DIR")
            else (self.data_file.parent / "live-view-frames") if self.data_file else Path("live-view-frames")
        )
        self.live_view_frames_dir.mkdir(parents=True, exist_ok=True)
        self.people: dict[UUID, Person] = {}
        if self.data_file and self.data_file.exists():
            for raw in json.loads(self.data_file.read_text(encoding="utf-8")):
                person = Person.model_validate(raw)
                self.people[person.id] = person
        self.memories: dict[UUID, Memory] = {}
        self.object_memories: dict[UUID, ObjectMemory] = {}
        self.places: dict[UUID, Place] = {}
        self.medication_plans: dict[UUID, MedicationPlan] = {}
        self.medication_doses: dict[UUID, MedicationDose] = {}
        self.safe_zones: dict[UUID, SafeZone] = {}
        self.cognitive_exercises: dict[UUID, CognitiveExercise] = {}
        self.calendar_events: dict[UUID, CalendarEvent] = {}
        self.reviews: dict[UUID, ReviewItem] = {}
        self.live_views: dict[UUID, LiveViewRequest] = {}
        self.trackers: dict[UUID, Tracker] = {}
        self.recognition_times: dict[str, deque[datetime]] = defaultdict(deque)
        self.last_outcome: dict[str, datetime] = {}
        self.last_review_created: dict[str, datetime] = {}
        self.stats_insights: dict[str, tuple[datetime, str]] = {}
        self.last_glasses_not_worn: dict[str, datetime] = {}
        self.care_contacts: dict[UUID, CareContact] = {}
        self.emergency_alerts: dict[UUID, EmergencyAlert] = {}
        self.last_emergency_at: dict[str, datetime] = {}
        self.location_sessions: dict[UUID, LocationSession] = {}
        self.protective_observations: dict[str, deque[ProtectiveObservationCreate]] = defaultdict(deque)
        self.last_protective_action: dict[str, datetime] = {}
        self.last_auto_alert: dict[str, datetime] = {}
        event_db_path = os.getenv("AURA_EVENT_DB")
        self.event_db = sqlite3.connect(event_db_path or ":memory:", check_same_thread=False)
        self.event_db.row_factory = sqlite3.Row
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS events (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, occurred_at TEXT NOT NULL,
            kind TEXT NOT NULL, summary TEXT NOT NULL, source TEXT NOT NULL, severity TEXT NOT NULL,
            latitude REAL, longitude REAL, metadata_json TEXT NOT NULL
        )""")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_events_occurred_at ON events(occurred_at DESC)")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_events_kind ON events(kind, occurred_at DESC)")
        self.event_db.execute("CREATE TABLE IF NOT EXISTS configuration (key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS emergency_alerts (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, payload_json TEXT NOT NULL
        )""")
        self._load_emergency_alerts()
        self._load_trackers()
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS pairing_invites (
            code_hash TEXT PRIMARY KEY, role TEXT NOT NULL, care_circle_id TEXT NOT NULL,
            expires_at TEXT NOT NULL, consumed_at TEXT
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS device_credentials (
            id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, care_circle_id TEXT NOT NULL,
            role TEXT NOT NULL, created_at TEXT NOT NULL, revoked_at TEXT
        )""")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_device_credentials_token ON device_credentials(token_hash)")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS device_settings (
            source TEXT PRIMARY KEY, microphone INTEGER NOT NULL, camera INTEGER NOT NULL,
            location INTEGER NOT NULL, tracking INTEGER NOT NULL, updated_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS memories (
            id TEXT PRIMARY KEY, person_id TEXT, kind TEXT NOT NULL,
            summary TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS object_memories (
            id TEXT PRIMARY KEY, object_name TEXT NOT NULL, place TEXT,
            description TEXT, confidence REAL, source TEXT,
            seen_at TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS places (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, latitude REAL NOT NULL,
            longitude REAL NOT NULL, radius_meters REAL NOT NULL, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS medication_plans (
            id TEXT PRIMARY KEY, medication TEXT NOT NULL, dose TEXT, times_json TEXT NOT NULL,
            notes TEXT, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS medication_doses (
            id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, medication TEXT NOT NULL, dose TEXT,
            scheduled_at TEXT NOT NULL, status TEXT NOT NULL, confirmed_at TEXT,
            escalated_at TEXT, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_medication_doses ON medication_doses(plan_id, scheduled_at)")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS safe_zones (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, latitude REAL NOT NULL, longitude REAL NOT NULL,
            radius_meters REAL NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS cognitive_exercises (
            id TEXT PRIMARY KEY, memory_id TEXT, category TEXT NOT NULL, question TEXT NOT NULL,
            expected_answer TEXT NOT NULL, created_at TEXT NOT NULL, status TEXT NOT NULL,
            correct INTEGER, answered_at TEXT, notes TEXT,
            scheduled_at TEXT, asked_at TEXT, patient_answer TEXT,
            response_seconds INTEGER, abandoned INTEGER NOT NULL DEFAULT 0
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS calendar_events (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, category TEXT NOT NULL, start_at TEXT NOT NULL,
            duration_minutes INTEGER NOT NULL, reminder_minutes_before INTEGER NOT NULL,
            notes TEXT, for_patient INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL, reminded_at TEXT,
            recurrence TEXT NOT NULL DEFAULT 'none', recurrence_interval INTEGER NOT NULL DEFAULT 1,
            recurrence_until TEXT, recurrence_weekdays TEXT
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS reviews (
            id TEXT PRIMARY KEY, created_at TEXT NOT NULL, status TEXT NOT NULL,
            candidate_person_ids TEXT NOT NULL, confidences TEXT NOT NULL, resolved_person_id TEXT
        )""")
        review_columns = {row["name"] for row in self.event_db.execute("PRAGMA table_info(reviews)").fetchall()}
        if "suggestion_json" not in review_columns:
            self.event_db.execute("ALTER TABLE reviews ADD COLUMN suggestion_json TEXT")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS family_messages (
            id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, role TEXT NOT NULL,
            content TEXT NOT NULL, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_family_messages ON family_messages(conversation_id, created_at)")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS whatsapp_status (
            wamid TEXT PRIMARY KEY, status TEXT NOT NULL, recipient TEXT,
            errors TEXT, updated_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS whatsapp_inbound (
            wamid TEXT PRIMARY KEY, phone TEXT NOT NULL, body TEXT,
            received_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS family_alert_rules (
            id TEXT PRIMARY KEY, keywords TEXT NOT NULL, description TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS voice_reminders (
            id TEXT PRIMARY KEY, event_id TEXT NOT NULL, message TEXT NOT NULL,
            created_at TEXT NOT NULL, spoken_at TEXT, kind TEXT NOT NULL DEFAULT 'reminder'
        )""")
        self.event_db.execute("""CREATE TABLE IF NOT EXISTS app_errors (
            id TEXT PRIMARY KEY, app TEXT NOT NULL, version TEXT NOT NULL,
            message TEXT NOT NULL, context TEXT NOT NULL, traceback TEXT NOT NULL,
            created_at TEXT NOT NULL, fingerprint TEXT NOT NULL, ticket_key TEXT
        )""")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_app_errors_created_at ON app_errors(created_at DESC)")
        self.event_db.execute("CREATE INDEX IF NOT EXISTS idx_app_errors_fingerprint ON app_errors(fingerprint, created_at DESC)")
        voice_columns = {row[1] for row in self.event_db.execute("PRAGMA table_info(voice_reminders)").fetchall()}
        if "kind" not in voice_columns:
            self.event_db.execute("ALTER TABLE voice_reminders ADD COLUMN kind TEXT NOT NULL DEFAULT 'reminder'")
        if "claimed_until" not in voice_columns:
            # KAN-195: reserva temporal (peek+lease) para no consumir lo que no se llega a decir.
            self.event_db.execute("ALTER TABLE voice_reminders ADD COLUMN claimed_until TEXT")
        calendar_columns = {row[1] for row in self.event_db.execute("PRAGMA table_info(calendar_events)").fetchall()}
        for column, statement in (
            ("recurrence", "ALTER TABLE calendar_events ADD COLUMN recurrence TEXT NOT NULL DEFAULT 'none'"),
            ("recurrence_interval", "ALTER TABLE calendar_events ADD COLUMN recurrence_interval INTEGER NOT NULL DEFAULT 1"),
            ("recurrence_until", "ALTER TABLE calendar_events ADD COLUMN recurrence_until TEXT"),
            ("recurrence_weekdays", "ALTER TABLE calendar_events ADD COLUMN recurrence_weekdays TEXT"),
        ):
            if column not in calendar_columns:
                self.event_db.execute(statement)
        exercise_columns = {row[1] for row in self.event_db.execute("PRAGMA table_info(cognitive_exercises)").fetchall()}
        for column, statement in (
            ("scheduled_at", "ALTER TABLE cognitive_exercises ADD COLUMN scheduled_at TEXT"),
            ("asked_at", "ALTER TABLE cognitive_exercises ADD COLUMN asked_at TEXT"),
            ("patient_answer", "ALTER TABLE cognitive_exercises ADD COLUMN patient_answer TEXT"),
            ("response_seconds", "ALTER TABLE cognitive_exercises ADD COLUMN response_seconds INTEGER"),
            ("abandoned", "ALTER TABLE cognitive_exercises ADD COLUMN abandoned INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in exercise_columns:
                self.event_db.execute(statement)
        self.event_db.commit()
        for row in self.event_db.execute("SELECT * FROM memories ORDER BY created_at ASC").fetchall():
            memory = Memory(
                id=row["id"], person_id=row["person_id"], kind=row["kind"],
                summary=row["summary"], created_at=row["created_at"],
            )
            self.memories[memory.id] = memory
        for row in self.event_db.execute("SELECT * FROM object_memories ORDER BY seen_at ASC").fetchall():
            object_memory = ObjectMemory(
                id=row["id"], object_name=row["object_name"], place=row["place"],
                description=row["description"], confidence=row["confidence"], source=row["source"],
                seen_at=row["seen_at"], created_at=row["created_at"],
            )
            self.object_memories[object_memory.id] = object_memory
        for row in self.event_db.execute("SELECT * FROM places ORDER BY created_at ASC").fetchall():
            place = Place(
                id=row["id"], name=row["name"], latitude=row["latitude"],
                longitude=row["longitude"], radius_meters=row["radius_meters"],
                created_at=row["created_at"],
            )
            self.places[place.id] = place
        for row in self.event_db.execute("SELECT * FROM medication_plans ORDER BY created_at ASC").fetchall():
            plan = MedicationPlan(
                id=row["id"], medication=row["medication"], dose=row["dose"],
                times=json.loads(row["times_json"]), notes=row["notes"],
                enabled=bool(row["enabled"]), created_at=row["created_at"],
            )
            self.medication_plans[plan.id] = plan
        for row in self.event_db.execute("SELECT * FROM medication_doses ORDER BY scheduled_at ASC").fetchall():
            dose = MedicationDose(
                id=row["id"], plan_id=row["plan_id"], medication=row["medication"], dose=row["dose"],
                scheduled_at=row["scheduled_at"], status=row["status"], confirmed_at=row["confirmed_at"],
                escalated_at=row["escalated_at"], created_at=row["created_at"],
            )
            self.medication_doses[dose.id] = dose
        for row in self.event_db.execute("SELECT * FROM safe_zones ORDER BY created_at ASC").fetchall():
            zone = SafeZone(
                id=row["id"], name=row["name"], latitude=row["latitude"], longitude=row["longitude"],
                radius_meters=row["radius_meters"], enabled=bool(row["enabled"]), created_at=row["created_at"],
            )
            self.safe_zones[zone.id] = zone
        for row in self.event_db.execute("SELECT * FROM cognitive_exercises ORDER BY created_at ASC").fetchall():
            keys = row.keys()
            raw_memory = row["memory_id"]
            exercise = CognitiveExercise(
                id=row["id"],
                memory_id=None if raw_memory in (None, "", "None") else UUID(raw_memory),
                category=row["category"],
                question=row["question"], expected_answer=row["expected_answer"],
                created_at=row["created_at"], status=row["status"],
                correct=(None if row["correct"] is None else bool(row["correct"])),
                answered_at=row["answered_at"], notes=row["notes"],
                scheduled_at=row["scheduled_at"] if "scheduled_at" in keys else None,
                asked_at=row["asked_at"] if "asked_at" in keys else None,
                patient_answer=row["patient_answer"] if "patient_answer" in keys else None,
                response_seconds=row["response_seconds"] if "response_seconds" in keys else None,
                abandoned=bool(row["abandoned"]) if "abandoned" in keys else False,
            )
            self.cognitive_exercises[exercise.id] = exercise
        for row in self.event_db.execute("SELECT * FROM calendar_events ORDER BY start_at ASC").fetchall():
            calendar_event = CalendarEvent(
                id=row["id"], title=row["title"], category=row["category"], start_at=row["start_at"],
                duration_minutes=row["duration_minutes"],
                reminder_minutes_before=row["reminder_minutes_before"], notes=row["notes"],
                for_patient=bool(row["for_patient"]), enabled=bool(row["enabled"]),
                created_at=row["created_at"], reminded_at=row["reminded_at"],
                recurrence=row["recurrence"] or "none",
                recurrence_interval=row["recurrence_interval"] or 1,
                recurrence_until=row["recurrence_until"],
                recurrence_weekdays=(
                    json.loads(row["recurrence_weekdays"]) if row["recurrence_weekdays"] else None
                ),
            )
            self.calendar_events[calendar_event.id] = calendar_event
        for row in self.event_db.execute("SELECT * FROM reviews ORDER BY created_at ASC").fetchall():
            review = ReviewItem(
                id=UUID(row["id"]), created_at=datetime.fromisoformat(row["created_at"]),
                status=row["status"],
                candidate_person_ids=[UUID(value) for value in json.loads(row["candidate_person_ids"])],
                confidences=list(json.loads(row["confidences"])),
                resolved_person_id=(UUID(row["resolved_person_id"]) if row["resolved_person_id"] else None),
                suggestion=_load_review_suggestion(row["suggestion_json"] if "suggestion_json" in row.keys() else None),
            )
            self.reviews[review.id] = review
        contacts_row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='care_contacts'").fetchone()
        if contacts_row:
            for raw in json.loads(contacts_row[0]):
                contact = CareContact.model_validate(raw)
                self.care_contacts[contact.id] = contact
        locations_row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='location_sessions'").fetchone()
        if locations_row:
            for raw in json.loads(locations_row[0]):
                session = LocationSession.model_validate(raw)
                self.location_sessions[session.id] = session
        views_row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='live_views'").fetchone()
        if views_row:
            for raw in json.loads(views_row[0]):
                view = LiveViewRequest.model_validate(raw)
                self.live_views[view.id] = view
        self.lock = Lock()
        self.purge_expired_reviews()

    def _review_evidence_path(self, review_id: UUID) -> Path:
        return self.review_images_dir / f"{review_id}{REVIEW_IMAGE_SUFFIX}"

    def save_review(self, review: ReviewItem) -> None:
        self.reviews[review.id] = review
        with self.lock:
            self.event_db.execute(
                "INSERT INTO reviews(id, created_at, status, candidate_person_ids, confidences, resolved_person_id, suggestion_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, "
                "candidate_person_ids=excluded.candidate_person_ids, confidences=excluded.confidences, "
                "resolved_person_id=excluded.resolved_person_id, suggestion_json=excluded.suggestion_json",
                (
                    str(review.id), review.created_at.isoformat(), review.status,
                    json.dumps([str(person_id) for person_id in review.candidate_person_ids]),
                    json.dumps(review.confidences),
                    (str(review.resolved_person_id) if review.resolved_person_id else None),
                    (review.suggestion.model_dump_json() if review.suggestion else None),
                ),
            )
            self.event_db.commit()

    def save_review_image(self, review_id: UUID, image: bytes) -> None:
        path = self._review_evidence_path(review_id)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(review_cipher().encrypt(image))
        os.replace(temporary, path)

    def load_review_image(self, review_id: UUID) -> Optional[bytes]:
        path = self._review_evidence_path(review_id)
        if not path.exists():
            return None
        try:
            return review_cipher().decrypt(path.read_bytes())
        except Exception:  # noqa: BLE001 - una evidencia ilegible se trata como ausente
            return None

    def save_emergency_alert(self, alert: "EmergencyAlert") -> None:
        """KAN-226: guarda la alerta en SQLite para que sobreviva a los reinicios."""
        self.emergency_alerts[alert.id] = alert
        self.event_db.execute(
            "INSERT OR REPLACE INTO emergency_alerts(id, created_at, payload_json) VALUES(?,?,?)",
            (str(alert.id), alert.created_at.isoformat(), alert.model_dump_json()),
        )
        self.event_db.commit()

    def _load_emergency_alerts(self) -> None:
        try:
            rows = self.event_db.execute("SELECT payload_json FROM emergency_alerts").fetchall()
        except sqlite3.Error:
            return
        for row in rows:
            try:
                alert = EmergencyAlert.model_validate_json(row[0])
            except Exception:
                continue
            self.emergency_alerts[alert.id] = alert

    def save_alert_image(self, alert_id: UUID, image: bytes) -> None:
        path = self.alert_images_dir / f"{alert_id}.jpg"
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(image)
        os.replace(temporary, path)

    def load_alert_image(self, alert_id: UUID) -> Optional[bytes]:
        path = self.alert_images_dir / f"{alert_id}.jpg"
        return path.read_bytes() if path.exists() else None

    def save_live_view_frame(self, view_id: UUID, image: bytes, extension: str) -> None:
        """KAN-209: guarda el ultimo fotograma de la transmision (se sobrescribe en cada uno)."""
        for other in (".jpg", ".png"):
            if other != extension:
                stale = self.live_view_frames_dir / f"{view_id}{other}"
                if stale.exists():
                    stale.unlink(missing_ok=True)
        path = self.live_view_frames_dir / f"{view_id}{extension}"
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_bytes(image)
        os.replace(temporary, path)

    def load_live_view_frame(self, view_id: UUID) -> Optional[tuple[bytes, str]]:
        for extension, mime_type in ((".jpg", "image/jpeg"), (".png", "image/png")):
            path = self.live_view_frames_dir / f"{view_id}{extension}"
            if path.exists():
                return path.read_bytes(), mime_type
        return None

    def clear_live_view_frame(self, view_id: UUID) -> None:
        for extension in (".jpg", ".png"):
            (self.live_view_frames_dir / f"{view_id}{extension}").unlink(missing_ok=True)

    def delete_review_evidence(self, review_id: UUID) -> None:
        path = self._review_evidence_path(review_id)
        if not path.exists():
            return
        try:
            size = path.stat().st_size
            with path.open("r+b") as handle:
                handle.write(b"\x00" * size)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            pass
        path.unlink(missing_ok=True)

    def purge_expired_reviews(self) -> None:
        expired = [
            review for review in self.reviews.values()
            if review.status == "pending" and review.created_at < now() - REVIEW_IMAGE_TTL
        ]
        for review in expired:
            self.delete_review_evidence(review.id)
            self.save_review(review.model_copy(update={"status": "expired"}))

    def save_people(self) -> None:
        if self.data_file is None:
            return
        self.data_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.data_file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps([person.model_dump(mode="json") for person in self.people.values()], ensure_ascii=False),
            encoding="utf-8",
        )
        temporary.replace(self.data_file)

    def add_event(self, request: EventCreate) -> Event:
        event = Event(
            id=uuid4(), created_at=now(),
            occurred_at=request.occurred_at or now(),
            **request.model_dump(exclude={"occurred_at"}),
        )
        with self.lock:
            self.event_db.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(event.id), event.created_at.isoformat(), event.occurred_at.isoformat(), event.kind,
                 event.summary, event.source, event.severity, event.latitude, event.longitude,
                 json.dumps(event.metadata, ensure_ascii=False)),
            )
            self.event_db.commit()
        return event

    def list_events(self, limit: int, kind: Optional[str], since: Optional[datetime] = None,
                    until: Optional[datetime] = None, search: Optional[str] = None) -> list[Event]:
        query = "SELECT * FROM events"
        clauses: list[str] = []
        params: list[object] = []
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(since.isoformat())
        if until is not None:
            clauses.append("occurred_at <= ?")
            params.append(until.isoformat())
        if search:
            clauses.append("(summary LIKE ? OR metadata_json LIKE ?)")
            pattern = f"%{search}%"
            params.extend([pattern, pattern])
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY occurred_at DESC LIMIT ?"
        params.append(limit)
        return [Event(
            id=row["id"], created_at=row["created_at"], occurred_at=row["occurred_at"],
            kind=row["kind"], summary=row["summary"], source=row["source"], severity=row["severity"],
            latitude=row["latitude"], longitude=row["longitude"], metadata=json.loads(row["metadata_json"]),
        ) for row in self.event_db.execute(query, params).fetchall()]

    def clear_events(self) -> int:
        with self.lock:
            cursor = self.event_db.execute("DELETE FROM events")
            self.event_db.commit()
            return cursor.rowcount

    def search_conversations(self, query: str, limit: int) -> list[ConversationMemoryMatch]:
        query_normalized = normalize_memory_text(query)
        query_terms = memory_terms(query_normalized)
        candidates = self.list_events(500, "conversation")
        ranked: list[tuple[float, Event]] = []
        seen: set[tuple[str, str]] = set()
        for event in candidates:
            summary_normalized = normalize_memory_text(event.summary)
            if is_transcription_artifact(event.summary):
                continue
            speaker = str(event.metadata.get("speaker", "unknown"))
            dedup_key = (speaker, summary_normalized)
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            summary_terms = memory_terms(summary_normalized)
            shared = query_terms & summary_terms
            if not shared:
                continue
            exact_bonus = 2.0 if query_normalized in summary_normalized else 0.0
            coverage = len(shared) / max(len(query_terms), 1)
            frequency = sum(summary_normalized.count(term) for term in shared)
            age_days = max((now() - event.occurred_at).total_seconds(), 0) / 86400
            recency_bonus = 0.25 / (1 + age_days)
            ranked.append((round(coverage * 4 + frequency + exact_bonus + recency_bonus, 4), event))
        ranked.sort(key=lambda item: (item[0], item[1].occurred_at), reverse=True)
        return [ConversationMemoryMatch(
            event_id=event.id,
            summary=event.summary,
            speaker=str(event.metadata.get("speaker", "unknown")),
            occurred_at=event.occurred_at,
            relevance=score,
        ) for score, event in ranked[:limit]]

    def add_family_message(self, conversation_id: str, role: str, content: str) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT INTO family_messages VALUES (?, ?, ?, ?, ?)",
                (str(uuid4()), conversation_id, role, content[:2000], now().isoformat()),
            )
            self.event_db.commit()

    def family_messages(self, conversation_id: str, limit: int = 12) -> list[dict[str, str]]:
        rows = self.event_db.execute(
            "SELECT role, content FROM family_messages WHERE conversation_id=? ORDER BY created_at DESC LIMIT ?",
            (conversation_id, limit),
        ).fetchall()
        return [{"role": row["role"], "content": row["content"]} for row in reversed(rows)]

    def save_live_views(self) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('live_views', ?)",
                (json.dumps([view.model_dump(mode="json") for view in self.live_views.values()], ensure_ascii=False),),
            )
            self.event_db.commit()

    def video_consent(self) -> bool:
        with self.lock:
            row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='video_consent'").fetchone()
        if not row:
            return False
        try:
            return bool(json.loads(row[0]))
        except (TypeError, ValueError):
            return False

    def set_video_consent(self, granted: bool) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('video_consent', ?)",
                (json.dumps(granted),),
            )
            self.event_db.commit()

    def device_settings(self) -> list[DeviceSettings]:
        """KAN-180: permisos configurables por dispositivo (microfono, camara, ubicacion, seguimiento)."""
        with self.lock:
            rows = self.event_db.execute(
                "SELECT source, microphone, camera, location, tracking, updated_at FROM device_settings"
            ).fetchall()
        stored = {row["source"]: row for row in rows}
        settings: list[DeviceSettings] = []
        for source, (microphone, camera, location, tracking) in DEVICE_SOURCE_DEFAULTS.items():
            row = stored.get(source)
            settings.append(DeviceSettings(
                source=source,
                microphone=bool(row["microphone"]) if row else microphone,
                camera=bool(row["camera"]) if row else camera,
                location=bool(row["location"]) if row else location,
                tracking=bool(row["tracking"]) if row else tracking,
                updated_at=(datetime.fromisoformat(row["updated_at"]) if row else None),
            ))
        return settings

    def set_device_settings(self, source: str, update: DeviceSettingsUpdate) -> DeviceSettings:
        if source not in DEVICE_SOURCE_DEFAULTS:
            raise ValueError(f"Unknown device source: {source}")
        moment = now()
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO device_settings(source, microphone, camera, location, tracking, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (source, int(update.microphone), int(update.camera), int(update.location), int(update.tracking), moment.isoformat()),
            )
            self.event_db.commit()
        return DeviceSettings(source=source, updated_at=moment, **update.model_dump())

    def revoke_device_credential(self, device_id: str) -> bool:
        """KAN-180: revoca un acceso autorizado (emparejamiento) de forma auditada."""
        with self.lock:
            cursor = self.event_db.execute(
                "UPDATE device_credentials SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (now().isoformat(), device_id),
            )
            self.event_db.commit()
            return cursor.rowcount == 1

    def device_connection_test(self, device: str) -> DeviceConnectionTest:
        """KAN-180: prueba real de conexion usando la ultima actividad registrada."""
        _load_source_heartbeats()
        started = now()
        last_activity: Optional[datetime] = None
        label = DEVICE_LABELS.get(device, device)
        if device == "camera":
            last_activity = _LAST_CAMERA_FRAME.get("at")
            online = bool(last_activity and (now() - last_activity) < timedelta(minutes=5))
            if last_activity:
                minutes = max(0, int((now() - last_activity).total_seconds() // 60))
                detail = f"Última imagen hace {minutes} min" if online else f"Sin imagen reciente ({minutes} min)"
            else:
                detail = "Sin imágenes registradas todavía"
        else:
            if device not in DEVICE_SOURCE_DEFAULTS:
                raise ValueError(f"Unknown device: {device}")
            with self.lock:
                row = self.event_db.execute(
                    "SELECT MAX(created_at) AS last_at, COUNT(*) AS total FROM events WHERE source=?",
                    (device,),
                ).fetchone()
            last_activity = datetime.fromisoformat(row["last_at"]) if row and row["last_at"] else None
            total = int(row["total"]) if row else 0
            heartbeat = _SOURCE_HEARTBEATS.get(device)
            if heartbeat is not None and (last_activity is None or heartbeat > last_activity):
                last_activity = heartbeat
            if device == "backend":
                # El servicio acaba de responder a esta prueba: esta vivo aunque no haya eventos.
                online = True
                last_activity = now()
                detail = f"Servicio activo · {total} evento(s) registrados"
            else:
                online = bool(last_activity and (now() - last_activity) < timedelta(minutes=15))
                if last_activity:
                    minutes = max(0, int((now() - last_activity).total_seconds() // 60))
                    detail = f"{total} evento(s); última actividad hace {minutes} min"
                else:
                    detail = "Sin actividad registrada todavía"
        elapsed_ms = max(1, int((now() - started).total_seconds() * 1000))
        return DeviceConnectionTest(
            device=device, label=label, online=online, checked_at=now(),
            detail=detail, latency_ms=elapsed_ms, last_activity_at=last_activity,
        )

    def device_inventory(self) -> DeviceInventory:
        """KAN-75 Fase 1: inventario de dispositivos autorizados + actividad por canal."""
        _load_source_heartbeats()
        with self.lock:
            rows = self.event_db.execute(
                "SELECT id, role, created_at, revoked_at FROM device_credentials ORDER BY created_at DESC"
            ).fetchall()
        devices = [
            DeviceInventoryItem(
                id=row["id"], role=row["role"],
                created_at=datetime.fromisoformat(row["created_at"]),
                revoked=row["revoked_at"] is not None,
            )
            for row in rows
        ]
        since = (now() - timedelta(hours=24)).isoformat()
        with self.lock:
            activity = self.event_db.execute(
                "SELECT source, MAX(created_at) AS last_at, COUNT(*) AS total FROM events "
                "WHERE created_at >= ? GROUP BY source",
                (since,),
            ).fetchall()
            consent_row = self.event_db.execute(
                "SELECT value_json FROM configuration WHERE key='video_consent'"
            ).fetchone()
        by_source = {row["source"]: row for row in activity}
        sources = []
        for source in ("glasses", "phone", "portal", "backend"):
            row = by_source.get(source)
            last_at = datetime.fromisoformat(row["last_at"]) if row and row["last_at"] else None
            total = int(row["total"]) if row else 0
            heartbeat = _SOURCE_HEARTBEATS.get(source)
            if heartbeat is not None and (last_at is None or heartbeat > last_at):
                last_at = heartbeat
            if source == "backend":
                # El propio backend responde a esta peticion: el servicio esta vivo ahora
                # aunque no haya eventos recientes con origen "backend" (evita "Sin actividad").
                last_at = now()
                total = max(total, 1)
            sources.append(
                SourceActivity(
                    source=source,
                    last_event_at=last_at,
                    events_24h=total,
                    battery_percent=_SOURCE_BATTERY.get(source),
                )
            )
        consent = False
        if consent_row:
            try:
                consent = bool(json.loads(consent_row[0]))
            except (TypeError, ValueError):
                consent = False
        camera_name = (os.getenv("AURA_CAMERA_NAME") or "Ojo (camara Tapo)").strip() or "Ojo (camara Tapo)"
        camera_location = (os.getenv("AURA_CAMERA_LOCATION") or "Casa").strip() or "Casa"
        last_frame = _LAST_CAMERA_FRAME.get("at")
        cameras = [
            CameraInventoryItem(
                id="tapo-camera-1",
                name=camera_name,
                location=camera_location,
                online=last_frame is not None and (now() - last_frame) < timedelta(minutes=5),
                last_frame_at=last_frame,
            )
        ]
        return DeviceInventory(
            devices=devices, sources=sources, video_consent=consent, updated_at=now(),
            cameras=cameras, settings=self.device_settings(),
        )

    def update_event_metadata(self, event_id: UUID, extra: dict) -> None:
        with self.lock:
            row = self.event_db.execute(
                "SELECT metadata_json FROM events WHERE id=?", (str(event_id),)
            ).fetchone()
            if row is None:
                return
            metadata = json.loads(row["metadata_json"])
            metadata.update(extra)
            self.event_db.execute(
                "UPDATE events SET metadata_json=? WHERE id=?",
                (json.dumps(metadata, ensure_ascii=False), str(event_id)),
            )
            self.event_db.commit()

    def record_whatsapp_inbound(self, wamid: str, phone: str, body: str) -> bool:
        """Guarda un mensaje entrante. Devuelve False si ya estaba (reintento de Meta)."""
        with self.lock:
            existing = self.event_db.execute(
                "SELECT 1 FROM whatsapp_inbound WHERE wamid=?", (wamid,)
            ).fetchone()
            if existing:
                return False
            self.event_db.execute(
                "INSERT INTO whatsapp_inbound VALUES (?, ?, ?, ?)",
                (wamid, phone, body[:2000], now().isoformat()),
            )
            self.event_db.commit()
            return True

    def record_whatsapp_status(self, wamid: str, status: str, recipient: str, errors: str) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO whatsapp_status VALUES (?, ?, ?, ?, ?)",
                (wamid, status, recipient, errors, now().isoformat()),
            )
            self.event_db.commit()

    def add_family_alert_rule(self, keywords: list[str], description: str) -> dict:
        rule = {
            "id": str(uuid4()),
            "keywords": ",".join(keyword.strip() for keyword in keywords if keyword.strip())[:500],
            "description": description.strip()[:300],
            "created_at": now().isoformat(),
        }
        with self.lock:
            self.event_db.execute(
                "INSERT INTO family_alert_rules VALUES (?, ?, ?, 1, ?)",
                (rule["id"], rule["keywords"], rule["description"], rule["created_at"]),
            )
            self.event_db.commit()
        return rule

    def enqueue_voice_reminder(self, event_id: UUID, message: str, kind: str = "reminder") -> None:
        with self.lock:
            # KAN-241: no se acumulan duplicados sin hablar del mismo aviso.
            existing = self.event_db.execute(
                "SELECT id FROM voice_reminders WHERE spoken_at IS NULL AND kind = ? AND message = ?",
                (kind, message),
            ).fetchone()
            if existing:
                self.event_db.execute(
                    "UPDATE voice_reminders SET created_at = ? WHERE id = ?",
                    (now().isoformat(), existing[0]),
                )
            else:
                self.event_db.execute(
                    "INSERT INTO voice_reminders(id, event_id, message, created_at, spoken_at, kind) "
                    "VALUES (?, ?, ?, ?, NULL, ?)",
                    (str(uuid4()), str(event_id), message, now().isoformat(), kind),
                )
            self.event_db.commit()

    def _pending_voice_reminder_rows(self, limit: int) -> list:
        reference = now().isoformat()
        # KAN-241: un aviso viejo ya no tiene sentido (p. ej. medicacion de ayer).
        cutoff = (now() - VOICE_REMINDER_MAX_AGE).isoformat()
        return self.event_db.execute(
            "SELECT id, event_id, message, created_at, kind FROM voice_reminders "
            "WHERE spoken_at IS NULL AND (claimed_until IS NULL OR claimed_until <= ?) "
            "AND created_at >= ? "
            "ORDER BY created_at ASC LIMIT ?",
            (reference, cutoff, limit),
        ).fetchall()

    def _mark_voice_reminders_delivered(self, ids: list[str]) -> int:
        """KAN-195: solo aqui se marca hablado (tras confirmar la reproduccion)."""
        if not ids:
            return 0
        stamp = now()
        placeholders = ",".join("?" for _ in ids)
        with self.lock:
            rows = self.event_db.execute(
                f"SELECT id, event_id FROM voice_reminders WHERE id IN ({placeholders})",
                ids,
            ).fetchall()
            cursor = self.event_db.execute(
                f"UPDATE voice_reminders SET spoken_at=?, claimed_until=NULL "
                f"WHERE id IN ({placeholders}) AND spoken_at IS NULL",
                (stamp.isoformat(), *ids),
            )
            self.event_db.commit()
            changed = cursor.rowcount or 0
        delivered = 0
        for row in rows:
            try:
                exercise_id = UUID(str(row["event_id"]))
            except (ValueError, TypeError):
                continue
            exercise = self.cognitive_exercises.get(exercise_id)
            if exercise is not None and exercise.asked_at is None:
                self.cognitive_exercises[exercise.id] = exercise.model_copy(
                    update={"asked_at": stamp}
                )
                delivered += 1
        if delivered:
            self.save_cognitive_exercises()
        return changed

    def peek_voice_reminders(self, limit: int = 20) -> list[dict]:
        """KAN-195: devuelve los pendientes sin consumirlos (respeta reservas vivas)."""
        with self.lock:
            rows = self._pending_voice_reminder_rows(limit)
        return [dict(row) for row in rows]

    def claim_voice_reminders(self, limit: int = 20) -> list[dict]:
        """KAN-195: peek+lease atomico. Reserva sin marcar hablado; si no hay ack, vuelve a la cola."""
        reference = now()
        claimed_until = (reference + timedelta(seconds=VOICE_REMINDER_LEASE_SECONDS)).isoformat()
        with self.lock:
            rows = self._pending_voice_reminder_rows(limit)
            if rows:
                self.event_db.executemany(
                    "UPDATE voice_reminders SET claimed_until=? WHERE id=?",
                    [(claimed_until, row["id"]) for row in rows],
                )
                self.event_db.commit()
        return [dict(row) for row in rows]

    def ack_voice_reminders(self, ids: list[str]) -> int:
        """KAN-195: confirma la entrega real de los recordatorios indicados."""
        return self._mark_voice_reminders_delivered(ids)

    def release_voice_reminders(self, ids: list[str]) -> int:
        """KAN-196: suelta una reserva que no se llego a reproducir para reintentarla ya.

        No toca `spoken_at` ni `asked_at`: el recordatorio (y el ejercicio) siguen pendientes.
        """
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        with self.lock:
            cursor = self.event_db.execute(
                f"UPDATE voice_reminders SET claimed_until=NULL "
                f"WHERE id IN ({placeholders}) AND spoken_at IS NULL",
                tuple(ids),
            )
            self.event_db.commit()
            return cursor.rowcount or 0

    def take_voice_reminders(self) -> list[dict]:
        """Compatibilidad KAN-158: entrega y marca en el mismo paso (clientes antiguos)."""
        rows = self.claim_voice_reminders()
        if rows:
            self.ack_voice_reminders([str(row["id"]) for row in rows])
        return rows

    def pending_voice_reminder_event_ids(self) -> set[str]:
        with self.lock:
            rows = self.event_db.execute(
                "SELECT DISTINCT event_id FROM voice_reminders WHERE spoken_at IS NULL"
            ).fetchall()
        return {str(row[0]) for row in rows}

    def last_voice_reminder_at(self, kind: str) -> Optional[datetime]:
        """KAN-241: ultimo aviso encolado de un tipo, para espaciar ejercicios."""
        with self.lock:
            row = self.event_db.execute(
                "SELECT MAX(created_at) FROM voice_reminders WHERE kind = ?", (kind,)
            ).fetchone()
        value = row[0] if row else None
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    def purge_stale_exercise_reminders(self, cutoff: datetime) -> int:
        """KAN-241: descarta ejercicios en cola demasiado antiguos (no se acumulan al despertar)."""
        with self.lock:
            cursor = self.event_db.execute(
                "DELETE FROM voice_reminders WHERE kind = 'exercise' AND spoken_at IS NULL "
                "AND created_at < ?",
                (cutoff.isoformat(),),
            )
            self.event_db.commit()
            return cursor.rowcount

    def retry_voice_reminder(self, event_id: UUID) -> bool:
        """KAN-169: si la entrega fallo (WS caido), devolver el recordatorio a la cola."""
        with self.lock:
            rows = self.event_db.execute(
                "SELECT id FROM voice_reminders WHERE event_id=? AND spoken_at IS NOT NULL",
                (str(event_id),),
            ).fetchall()
            if not rows:
                return False
            self.event_db.execute(
                "UPDATE voice_reminders SET spoken_at=NULL, claimed_until=NULL "
                "WHERE event_id=? AND spoken_at IS NOT NULL",
                (str(event_id),),
            )
            self.event_db.commit()
        exercise = self.cognitive_exercises.get(event_id)
        if exercise is not None:
            self.cognitive_exercises[event_id] = exercise.model_copy(
                update={"asked_at": None, "abandoned": False}
            )
            self.save_cognitive_exercises()
        return True

    def list_family_alert_rules(self) -> list[dict]:
        rows = self.event_db.execute(
            "SELECT id, keywords, description, enabled, created_at FROM family_alert_rules "
            "WHERE enabled=1 ORDER BY created_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    def save_onboarding(self, configuration: OnboardingConfiguration) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('onboarding', ?)",
                (configuration.model_dump_json(),),
            )
            self.event_db.commit()

    def save_patient_profile(self, profile: CaredPersonProfile) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('patient_profile', ?)",
                (profile.model_dump_json(),),
            )
            self.event_db.commit()

    def save_care_contacts(self) -> None:
        with self.lock:
            payload = json.dumps(
                [contact.model_dump(mode="json") for contact in self.care_contacts.values()],
                ensure_ascii=False,
            )
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('care_contacts', ?)",
                (payload,),
            )
            self.event_db.commit()

    def save_location_sessions(self) -> None:
        with self.lock:
            payload = json.dumps(
                [session.model_dump(mode="json") for session in self.location_sessions.values()],
                ensure_ascii=False,
            )
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('location_sessions', ?)",
                (payload,),
            )
            self.event_db.commit()

    def save_last_device_location(self, payload: dict) -> None:
        """KAN-205: la ultima posicion del movil sobrevive a reinicios y despliegues."""
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('last_device_location', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self.event_db.commit()

    def get_last_device_location(self) -> Optional[dict]:
        row = self.event_db.execute(
            "SELECT value_json FROM configuration WHERE key='last_device_location'"
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def clear_last_device_location(self) -> None:
        with self.lock:
            self.event_db.execute(
                "DELETE FROM configuration WHERE key='last_device_location'"
            )
            self.event_db.commit()

    def save_health_vitals(self, payload: dict) -> None:
        """KAN-247: ultimas constantes del reloj para incluirlas en los avisos de WhatsApp."""
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('last_health_vitals', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self.event_db.commit()

    def save_source_heartbeats(self, payload: dict) -> None:
        """KAN-247: latidos por dispositivo; sobreviven a reinicios del backend."""
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('source_heartbeats', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self.event_db.commit()

    def get_source_heartbeats(self) -> Optional[dict]:
        row = self.event_db.execute(
            "SELECT value_json FROM configuration WHERE key='source_heartbeats'"
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save_source_batteries(self, payload: dict) -> None:
        with self.lock:
            self.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('source_batteries', ?)",
                (json.dumps(payload, ensure_ascii=False),),
            )
            self.event_db.commit()

    def get_source_batteries(self) -> Optional[dict]:
        row = self.event_db.execute(
            "SELECT value_json FROM configuration WHERE key='source_batteries'"
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def get_health_vitals(self) -> Optional[dict]:
        row = self.event_db.execute(
            "SELECT value_json FROM configuration WHERE key='last_health_vitals'"
        ).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def save_memories(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM memories")
            self.event_db.executemany(
                "INSERT INTO memories(id, person_id, kind, summary, created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    (str(memory.id), str(memory.person_id) if memory.person_id else None,
                     memory.kind, memory.summary, memory.created_at.isoformat())
                    for memory in self.memories.values()
                ],
            )
            self.event_db.commit()

    def save_object_memories(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM object_memories")
            self.event_db.executemany(
                "INSERT INTO object_memories(id, object_name, place, description, confidence, source, seen_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(memory.id), memory.object_name, memory.place, memory.description,
                     memory.confidence, memory.source, memory.seen_at.isoformat(),
                     memory.created_at.isoformat())
                    for memory in self.object_memories.values()
                ],
            )
            self.event_db.commit()

    def save_places(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM places")
            self.event_db.executemany(
                "INSERT INTO places(id, name, latitude, longitude, radius_meters, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [
                    (str(place.id), place.name, place.latitude, place.longitude,
                     place.radius_meters, place.created_at.isoformat())
                    for place in self.places.values()
                ],
            )
            self.event_db.commit()

    def save_medication_plans(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM medication_plans")
            self.event_db.executemany(
                "INSERT INTO medication_plans(id, medication, dose, times_json, notes, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(plan.id), plan.medication, plan.dose, json.dumps(plan.times),
                     plan.notes, 1 if plan.enabled else 0, plan.created_at.isoformat())
                    for plan in self.medication_plans.values()
                ],
            )
            self.event_db.commit()

    def save_medication_doses(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM medication_doses")
            self.event_db.executemany(
                "INSERT INTO medication_doses(id, plan_id, medication, dose, scheduled_at, status, confirmed_at, escalated_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(dose.id), str(dose.plan_id), dose.medication, dose.dose,
                     dose.scheduled_at.isoformat(), dose.status,
                     dose.confirmed_at.isoformat() if dose.confirmed_at else None,
                     dose.escalated_at.isoformat() if dose.escalated_at else None,
                     dose.created_at.isoformat())
                    for dose in self.medication_doses.values()
                ],
            )
            self.event_db.commit()

    def save_safe_zones(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM safe_zones")
            self.event_db.executemany(
                "INSERT INTO safe_zones(id, name, latitude, longitude, radius_meters, enabled, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(zone.id), zone.name, zone.latitude, zone.longitude, zone.radius_meters,
                     1 if zone.enabled else 0, zone.created_at.isoformat())
                     for zone in self.safe_zones.values()
                ],
            )
            self.event_db.commit()

    def save_cognitive_exercises(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM cognitive_exercises")
            self.event_db.executemany(
                "INSERT INTO cognitive_exercises(id, memory_id, category, question, expected_answer, "
                "created_at, status, correct, answered_at, notes, scheduled_at, asked_at, patient_answer, "
                "response_seconds, abandoned) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(exercise.id), "" if exercise.memory_id is None else str(exercise.memory_id),
                     exercise.category, exercise.question,
                     exercise.expected_answer, exercise.created_at.isoformat(), exercise.status,
                     None if exercise.correct is None else (1 if exercise.correct else 0),
                     exercise.answered_at.isoformat() if exercise.answered_at else None,
                     exercise.notes,
                     exercise.scheduled_at.isoformat() if exercise.scheduled_at else None,
                     exercise.asked_at.isoformat() if exercise.asked_at else None,
                     exercise.patient_answer,
                     exercise.response_seconds,
                     1 if exercise.abandoned else 0)
                    for exercise in self.cognitive_exercises.values()
                ],
            )
            self.event_db.commit()

    def save_calendar_events(self) -> None:
        with self.lock:
            self.event_db.execute("DELETE FROM calendar_events")
            self.event_db.executemany(
                "INSERT INTO calendar_events(id, title, category, start_at, duration_minutes, "
                "reminder_minutes_before, notes, for_patient, enabled, created_at, reminded_at, "
                "recurrence, recurrence_interval, recurrence_until, recurrence_weekdays) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (str(event.id), event.title, event.category, event.start_at.isoformat(),
                     event.duration_minutes, event.reminder_minutes_before, event.notes,
                     1 if event.for_patient else 0, 1 if event.enabled else 0,
                     event.created_at.isoformat(),
                     event.reminded_at.isoformat() if event.reminded_at else None,
                     event.recurrence, event.recurrence_interval,
                     event.recurrence_until.isoformat() if event.recurrence_until else None,
                     json.dumps(event.recurrence_weekdays) if event.recurrence_weekdays is not None else None)
                    for event in self.calendar_events.values()
                ],
            )
            self.event_db.commit()

    def save_person_photo(self, person_id: UUID, image: bytes) -> bool:
        return self.save_person_photos(person_id, [image]) == 1

    def save_person_photos(self, person_id: UUID, images: list[bytes]) -> int:
        if self.people_photo_dir is None:
            return 0
        self.delete_person_photo(person_id)
        for index, image in enumerate(images[:5], start=1):
            extension = ".png" if image.startswith(b"\x89PNG\r\n\x1a\n") else ".jpg"
            (self.people_photo_dir / f"{person_id}-{index}{extension}").write_bytes(image)
        return min(len(images), 5)

    def person_photo(self, person_id: UUID) -> Optional[tuple[bytes, str]]:
        photo = self.person_photo_sample(person_id, 1)
        if photo is not None:
            return photo
        if self.people_photo_dir is None:
            return None
        for extension, media_type in ((".jpg", "image/jpeg"), (".png", "image/png")):
            path = self.people_photo_dir / f"{person_id}{extension}"
            if path.is_file():
                return path.read_bytes(), media_type
        return None

    def person_photo_sample(self, person_id: UUID, sample_index: int) -> Optional[tuple[bytes, str]]:
        if self.people_photo_dir is None or sample_index not in range(1, 6):
            return None
        for extension, media_type in ((".jpg", "image/jpeg"), (".png", "image/png")):
            path = self.people_photo_dir / f"{person_id}-{sample_index}{extension}"
            if path.is_file():
                return path.read_bytes(), media_type
        return None

    def delete_person_photo(self, person_id: UUID) -> None:
        if self.people_photo_dir is None:
            return
        for extension in (".jpg", ".png"):
            for stem in (str(person_id), *(f"{person_id}-{index}" for index in range(1, 6))):
                path = self.people_photo_dir / f"{stem}{extension}"
                if path.is_file():
                    path.unlink()

    def get_onboarding(self) -> Optional[OnboardingConfiguration]:
        row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='onboarding'").fetchone()
        return OnboardingConfiguration.model_validate_json(row[0]) if row else None

    def _load_trackers(self) -> None:
        row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='trackers'").fetchone()
        if not row:
            return
        try:
            raw = json.loads(row[0])
        except (TypeError, ValueError):
            return
        for item in raw if isinstance(raw, list) else []:
            try:
                tracker = Tracker.model_validate(item)
            except Exception:
                continue
            self.trackers[tracker.id] = tracker

    def _save_trackers(self) -> None:
        self.event_db.execute(
            "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('trackers', ?)",
            (json.dumps([tracker.model_dump(mode="json") for tracker in self.trackers.values()], ensure_ascii=False),),
        )
        self.event_db.commit()

    def list_trackers(self) -> list[Tracker]:
        with self.lock:
            return sorted(self.trackers.values(), key=lambda tracker: tracker.name.lower())

    def create_tracker(self, name: str, kind: str) -> Tracker:
        with self.lock:
            tracker = Tracker(id=uuid4(), name=name.strip(), kind=kind, updated_at=now())
            self.trackers[tracker.id] = tracker
            self._save_trackers()
            return tracker

    def update_tracker(self, tracker_id: UUID, name: Optional[str], kind: Optional[str]) -> Optional[Tracker]:
        with self.lock:
            tracker = self.trackers.get(tracker_id)
            if tracker is None:
                return None
            if name is not None:
                tracker.name = name.strip()
            if kind is not None:
                tracker.kind = kind
            tracker.updated_at = now()
            self._save_trackers()
            return tracker

    def set_tracker_status(
        self, tracker_id: UUID, status: str, place: str, source: str,
        latitude: Optional[float] = None, longitude: Optional[float] = None,
        location_accuracy_meters: Optional[float] = None,
    ) -> Optional[Tracker]:
        with self.lock:
            tracker = self.trackers.get(tracker_id)
            if tracker is None:
                return None
            tracker.status = status
            tracker.place = place.strip()
            tracker.source = source
            tracker.last_seen_at = now()
            tracker.updated_at = now()
            # KAN-185: si llega una posicion, se guarda como ultima conocida.
            if latitude is not None and longitude is not None:
                tracker.latitude = latitude
                tracker.longitude = longitude
                tracker.location_accuracy_meters = location_accuracy_meters
                tracker.located_at = now()
            self._save_trackers()
            return tracker

    def find_tracker_by_name(self, name: str) -> Optional[Tracker]:
        wanted = name.strip().lower()
        if not wanted:
            return None
        with self.lock:
            trackers = list(self.trackers.values())
        for tracker in trackers:
            if tracker.name.strip().lower() == wanted:
                return tracker
        for tracker in trackers:
            current = tracker.name.strip().lower()
            if wanted in current or current in wanted:
                return tracker
        return None

    def get_patient_profile(self) -> Optional[CaredPersonProfile]:
        row = self.event_db.execute("SELECT value_json FROM configuration WHERE key='patient_profile'").fetchone()
        if row:
            return CaredPersonProfile.model_validate_json(row[0])
        onboarding = self.get_onboarding()
        return onboarding.cared_person if onboarding else None


def build_face_provider() -> FaceProvider:
    if os.getenv("AURA_FACE_PROVIDER", "noop").lower() != "rekognition":
        return NoopFaceProvider()
    return RekognitionFaceProvider(
        os.environ["AURA_REKOGNITION_COLLECTION"], os.getenv("AWS_REGION", "eu-west-1")
    )


def build_alert_provider() -> AlertProvider:
    phone_number_id = os.getenv("AURA_WHATSAPP_PHONE_NUMBER_ID")
    token = os.getenv("AURA_WHATSAPP_TOKEN")
    if not phone_number_id or not token:
        return NoopAlertProvider()
    prefer_template = os.getenv("AURA_WHATSAPP_PREFER_TEMPLATE", "1").lower() not in {"0", "false", "no"}
    return MetaWhatsAppProvider(
        phone_number_id, token,
        os.getenv("AURA_WHATSAPP_TEMPLATE", "faro_emergency_alert"),
        os.getenv("AURA_WHATSAPP_TEMPLATE_LANG", "es"),
        prefer_template,
    )


repository = InMemoryRepository()
face_provider: FaceProvider = build_face_provider()
alert_provider: AlertProvider = build_alert_provider()
app = FastAPI(title="AURA Care", version="0.2.0")
web_dir = Path(__file__).resolve().parent.parent / "web"
app.mount("/assets", StaticFiles(directory=web_dir / "assets"), name="assets")

PORTAL_LOGIN_HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Faro Familia</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;font-family:Inter,system-ui,Segoe UI,sans-serif;
background:radial-gradient(circle at 85% 8%,#12405f 0,transparent 42%),radial-gradient(circle at 8% 110%,#0f2f47 0,transparent 38%),#080d11;color:#e8f1f6;padding:24px}
.card{width:min(94%,420px);background:#101820;border:1px solid #1c2a35;border-radius:26px;padding:38px 32px;box-shadow:0 30px 80px #000a0d}
.brand{display:flex;align-items:center;gap:12px;margin-bottom:26px}
.mark{width:44px;height:44px;border-radius:14px;background:linear-gradient(145deg,#2b7cb3,#1d5f8f);display:grid;place-items:center;color:#fff;font:800 22px Georgia;box-shadow:0 8px 20px #1d5f8f55}
.brand b{font:600 20px Georgia;color:#eaf3f8}
.brand small{display:block;color:#8fa6b3;font-size:12px;font-weight:500}
h1{font:500 30px/1.15 Georgia;margin:0 0 6px;color:#eaf3f8}
p.sub{margin:0 0 26px;color:#8fa6b3;font-size:14px}
label{display:block;font-size:12px;font-weight:700;color:#a9bcc7;margin:0 0 16px}
input{display:block;width:100%;margin-top:7px;padding:13px 14px;border:1px solid #2a3a46;border-radius:12px;font:inherit;color:#eaf3f8;background:#0b1218;outline:0}
input:focus{border-color:#2b7cb3;box-shadow:0 0 0 4px #2b7cb322}
button.primary{width:100%;border:0;border-radius:12px;padding:14px;font:800 15px inherit;color:#fff;cursor:pointer;
background:linear-gradient(135deg,#2b7cb3,#1d5f8f);box-shadow:0 10px 22px #0a2d4499}
button.primary:hover{filter:brightness(1.08)}
.links{margin-top:18px;font-size:13px}
.links span{color:#6f8794;font-weight:600}
.divider{display:flex;align-items:center;gap:12px;color:#6f8794;font-size:12px;margin:22px 0 16px}
.divider:before,.divider:after{content:"";flex:1;height:1px;background:#1e2a33}
button.ghost{width:100%;border:1px solid #24323d;border-radius:12px;padding:12px;font-weight:700;background:#0b1218;color:#6f8794;cursor:not-allowed}
.err{background:#3a1c20;color:#f0a8a2;border-radius:10px;padding:10px 12px;font-size:13px;margin-bottom:18px}
.foot{margin-top:24px;text-align:center;color:#5f7480;font-size:11px}
</style></head><body>
<main class="card">
  <div class="brand"><span class="mark">F</span><span><b>Faro Familia</b><small>Siempre cerca, aunque no estén.</small></span></div>
  <h1>Acceso privado</h1>
  <p class="sub">Introduce tus credenciales del equipo para ver el panel.</p>
  {%error%}
  <form method="post" action="/login">
    <label>Usuario<input name="user" autocomplete="username" required autofocus></label>
    <label>Contraseña<input name="password" type="password" autocomplete="current-password" required></label>
    <button class="primary" type="submit">Entrar</button>
  </form>
  <div class="links"><span>¿Has olvidado tu contraseña? (próximamente)</span></div>
  <div class="divider">o</div>
  <button class="ghost" type="button" disabled>Continuar con Google (próximamente)</button>
  <p class="foot">Faro da Memoria · acceso restringido</p>
</main></body></html>"""


@app.get("/login", response_class=HTMLResponse, include_in_schema=False)
def portal_login_page(error: Optional[str] = None) -> HTMLResponse:
    message = '<div class="err">Usuario o contraseña incorrectos.</div>' if error else ""
    return HTMLResponse(PORTAL_LOGIN_HTML.replace("{%error%}", message), headers={"Cache-Control": "no-store"})


@app.post("/login", include_in_schema=False)
async def portal_login(request: Request) -> Response:
    form = await request.form()
    user = str(form.get("user") or "").strip()
    password = str(form.get("password") or "")
    expected_user = os.getenv("FARO_PORTAL_USER", "faro").strip()
    expected_pass = os.getenv("FARO_PORTAL_PASS", "").strip()
    if expected_pass and secrets.compare_digest(user, expected_user) and secrets.compare_digest(password, expected_pass):
        token, _ = issue_session_token(configured_care_circle_id(), role="family", subject="portal-login")
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(
            "faro_portal_session", token, max_age=7 * 86400,
            httponly=True, samesite="lax", path="/",
        )
        return response
    return RedirectResponse(url="/login?error=1", status_code=303)


@app.get("/logout", include_in_schema=False)
def portal_logout() -> Response:
    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie("faro_portal_session", path="/")
    return response

# KAN-203: rutas que deben seguir siendo publicas aunque el portal tenga contrasena maestra.
# - /health: monitorizacion sin datos personales.
# - assetlinks/manifest: verificacion de la TWA; Android no envia credenciales.
# - /download/: distribucion de APKs ya publicas (sin datos del paciente).
# - whatsapp/webhook: Meta no puede enviar HTTP Basic; valida su propio token.
# - /assets/: cascaron estatico del portal (CSS/JS/iconos), sin datos del paciente; la TWA y
#   el service worker los piden sin credenciales.
# - /v1/pairing/claim: la app aun no tiene credencial; el secreto es el codigo de un solo uso
#   (10 min). KAN-205: sin esto un movil nuevo no puede emparejarse ni enviar ubicacion.
# El documento "/" y todas las rutas de datos (/v1/*, imagenes de camara) SI exigen credenciales:
# con la contrasena maestra (HTTP Basic) o con el Bearer de las apps.
PUBLIC_PORTAL_PATHS = (
    "/.well-known/", "/download/", "/v1/whatsapp/webhook", "/assets/",
    # KAN-41: el enlace de seguimiento que recibe la familia lleva un token secreto y debe
    # abrirse sin la contrasena del portal.
    "/v1/location-share/", "/track/",
)
PUBLIC_PORTAL_EXACT_PATHS = ("/health", "/v1/pairing/claim", "/login", "/logout", "/privacidad")
DEFAULT_PORTAL_HOSTS = "farofamilia.loginea.com"


def is_public_portal_path(path: str) -> bool:
    return path in PUBLIC_PORTAL_EXACT_PATHS or any(
        path == prefix or path.startswith(prefix) for prefix in PUBLIC_PORTAL_PATHS
    )


def portal_hosts() -> tuple[str, ...]:
    raw = os.getenv("FARO_PORTAL_HOSTS", DEFAULT_PORTAL_HOSTS)
    return tuple(host.strip().casefold() for host in raw.split(",") if host.strip())


def is_portal_host(host: str) -> bool:
    value = (host or "").strip().split(":")[0].casefold()
    return bool(value) and value in portal_hosts()


def build_portal_password_app(application: FastAPI) -> FastAPI:
    """KAN-203: la contrasena maestra abre el portal Y sus llamadas a la API.

    Sin credenciales -> 401 (el navegador pide usuario/contrasena en el portal). Con la
    contrasena maestra -> se inyecta un Bearer de sesion firmado para esa peticion, de modo
    que el portal queda operativo sin exponer ningun token en el cliente. Las apps siguen
    entrando con su Bearer de siempre.
    """

    @application.middleware("http")
    async def portal_master_password(request: Request, call_next):
        expected = os.getenv("FARO_PORTAL_PASS", "").strip()
        if not expected or is_public_portal_path(request.url.path):
            return await call_next(request)
        provided = request.headers.get("authorization", "")
        if provided.casefold().startswith("bearer "):
            return await call_next(request)
        portal_cookie = request.cookies.get("faro_portal_session", "")
        if portal_cookie:
            request.scope["headers"] = [
                (name, value) for name, value in request.scope.get("headers", [])
                if name.lower() != b"authorization"
            ] + [(b"authorization", f"Bearer {portal_cookie}".encode())]
            return await call_next(request)
        portal_host = is_portal_host(request.headers.get("host", ""))
        expected_user = os.getenv("FARO_PORTAL_USER", "faro").strip()
        expected_b64 = base64.b64encode(f"{expected_user}:{expected}".encode()).decode()
        if provided.startswith("Basic ") and secrets.compare_digest(provided[6:], expected_b64):
            try:
                session_token, _ = issue_session_token(
                    configured_care_circle_id(), role="family", subject="portal-master-password",
                )
            except HTTPException:
                return Response(status_code=503, headers={"Cache-Control": "no-store"})
            request.scope["headers"] = [
                (name, value)
                for name, value in request.scope.get("headers", [])
                if name.lower() != b"authorization"
            ] + [(b"authorization", f"Bearer {session_token}".encode())]
            response = await call_next(request)
            response.headers["Cache-Control"] = "private, no-store"
            response.headers["Vary"] = "Authorization"
            return response
        if request.url.path.startswith("/v1/"):
            return Response(status_code=401, headers={"Cache-Control": "no-store"})
        return RedirectResponse(
            url="/login", status_code=303, headers={"Cache-Control": "no-store"}
        )

    return application

API_VERSION = "2026-08-26-patient-self-recognition-v1"


def configured_care_circle_id() -> str:
    """Identidad de circulo familiar activa en esta instancia (aislamiento entre familias)."""
    value = (os.getenv("AURA_CARE_CIRCLE_ID") or "").strip()
    return value or "local-care-circle"


def is_development_token(value: str) -> bool:
    normalized = (value or "").strip().casefold()
    if not normalized:
        return False
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest() in LEGACY_DEVELOPMENT_TOKEN_HASHES


def configured_local_token() -> str:
    """Token de arranque del portal. Sin valor por defecto y sin tokens de desarrollo conocidos."""
    token = (os.getenv("AURA_LOCAL_TOKEN") or "").strip()
    if not token or is_development_token(token) or len(token) < BOOTSTRAP_TOKEN_MIN_LENGTH:
        raise HTTPException(status_code=503, detail="Authentication is not securely configured")
    return token


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=401, detail="Invalid session token")


def session_signing_secret() -> bytes:
    secret = (os.getenv("AURA_SESSION_SECRET") or os.getenv("AURA_CREDENTIAL_PEPPER") or "").strip()
    if len(secret) < SESSION_SECRET_MIN_LENGTH:
        raise HTTPException(status_code=503, detail="Session signing is not configured")
    return secret.encode("utf-8")


def issue_session_token(
    care_circle_id: str,
    role: str = "family",
    subject: str = "family-user",
    ttl_seconds: int = SESSION_DEFAULT_TTL_SECONDS,
) -> tuple[str, int]:
    """Emite un token firmado (HMAC-SHA256) por usuario y circulo familiar, con caducidad."""
    issued_at = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "cid": care_circle_id,
        "role": role,
        "sub": subject,
        "iat": issued_at,
        "exp": issued_at + ttl_seconds,
        "ver": 1,
    }
    body = _b64url_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
    signing_input = f"{SESSION_TOKEN_PREFIX}.{body}"
    signature = hmac.new(session_signing_secret(), signing_input.encode("utf-8"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(signature)}", ttl_seconds


def verify_session_token(credential: str) -> dict:
    parts = credential.split(".")
    if len(parts) != 3 or parts[0] != SESSION_TOKEN_PREFIX:
        raise HTTPException(status_code=401, detail="Invalid session token")
    signing_input = f"{parts[0]}.{parts[1]}"
    expected = hmac.new(session_signing_secret(), signing_input.encode("utf-8"), hashlib.sha256).digest()
    if not hmac.compare_digest(expected, _b64url_decode(parts[2])):
        raise HTTPException(status_code=401, detail="Invalid session token")
    try:
        claims = json.loads(_b64url_decode(parts[1]))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(status_code=401, detail="Invalid session token")
    if not isinstance(claims, dict):
        raise HTTPException(status_code=401, detail="Invalid session token")
    expires_at = claims.get("exp")
    if not isinstance(expires_at, int) or expires_at < int(datetime.now(timezone.utc).timestamp()):
        raise HTTPException(status_code=401, detail="Session token expired")
    care_circle_id = claims.get("cid")
    if not isinstance(care_circle_id, str) or not care_circle_id.strip():
        raise HTTPException(status_code=401, detail="Invalid session token")
    if care_circle_id != configured_care_circle_id():
        raise HTTPException(status_code=403, detail="Session belongs to another care circle")
    return claims


def require_auth(authorization: Optional[str]) -> str:
    """Identidad valida: token de arranque rotado o sesion firmada por circulo familiar."""
    configured_token = configured_local_token()
    scheme, separator, credential = (authorization or "").partition(" ")
    if separator != " " or scheme.casefold() != "bearer" or not credential:
        raise HTTPException(status_code=401, detail="Authentication required")
    if is_development_token(credential):
        raise HTTPException(status_code=401, detail="Authentication required")
    if hmac.compare_digest(credential, configured_token):
        return configured_care_circle_id()
    if credential.startswith(SESSION_TOKEN_PREFIX + "."):
        return verify_session_token(credential)["cid"]
    raise HTTPException(status_code=401, detail="Authentication required")


def require_bootstrap_auth(authorization: Optional[str]) -> str:
    """Solo el token de arranque rotado puede emitir sesiones por usuario."""
    configured_token = configured_local_token()
    scheme, separator, credential = (authorization or "").partition(" ")
    if (
        separator != " "
        or scheme.casefold() != "bearer"
        or not credential
        or is_development_token(credential)
        or not hmac.compare_digest(credential, configured_token)
    ):
        raise HTTPException(status_code=401, detail="Bootstrap authentication required")
    return configured_care_circle_id()


def credential_hash(secret: str) -> str:
    """Hash bearer material with a server-side pepper; plaintext is never persisted."""
    pepper = os.getenv("AURA_CREDENTIAL_PEPPER")
    if not pepper:
        raise HTTPException(status_code=503, detail="Credential hashing is not configured")
    return hmac.new(pepper.encode("utf-8"), secret.encode("utf-8"), hashlib.sha256).hexdigest()


def extract_bearer(authorization: Optional[str]) -> str:
    scheme, separator, credential = (authorization or "").partition(" ")
    if separator != " " or scheme.casefold() != "bearer" or not credential:
        raise HTTPException(status_code=401, detail="Device authentication required")
    return credential


build_portal_password_app(app)


def enabled_alert_contacts() -> list[CareContact]:
    return [
        contact for contact in sorted(repository.care_contacts.values(), key=lambda value: value.priority)
        if contact.whatsapp_consent and contact.alerts_enabled
    ]


CONFIRMATION_TIMEOUT = timedelta(minutes=int(os.getenv("AURA_CONFIRMATION_TIMEOUT_MINUTES", "10")))
_PENDING_CONFIRMATIONS: dict[str, dict] = {}
_PENDING_CONFIRMATIONS_LOCK = Lock()


def _is_test_or_followup_alert(alert: EmergencyAlertCreate) -> bool:
    text = alert.spoken_message.strip().casefold()
    label = (alert.alert_type or "").casefold()
    return (
        text.startswith("prueba de aviso")
        or text.startswith("aviso de prueba")
        or label == "aviso de prueba"
        or label.startswith("sin confirmación")
        or label.startswith("sin confirmacion")
        or label.startswith("constantes")
    )


def register_pending_confirmation(
    alert: EmergencyAlertCreate, deliveries: list[tuple[CareContact, AlertDelivery]],
) -> None:
    """KAN-258: guarda el aviso hasta que un familiar confirme por WhatsApp."""
    if not deliveries or _is_test_or_followup_alert(alert):
        return
    contacts = [contact for contact, delivery in deliveries if delivery.message_id]
    if not contacts:
        return
    entry = {
        "created_at": now(),
        "contacts": contacts,
        "alert_type": alert.alert_type or ALERT_KIND_LABELS.get(alert.kind, alert.kind),
        "latitude": alert.latitude,
        "longitude": alert.longitude,
        "location_accuracy_meters": alert.location_accuracy_meters,
        "location_source": alert.location_source,
        "location_recorded_at": alert.location_recorded_at,
        "escalated": False,
    }
    with _PENDING_CONFIRMATIONS_LOCK:
        _PENDING_CONFIRMATIONS[uuid4().hex] = entry


def confirm_pending_alerts(contact: CareContact) -> bool:
    """Un mensaje del familiar cuenta como confirmación: se cancela el escalado."""
    confirmed = False
    with _PENDING_CONFIRMATIONS_LOCK:
        for key in list(_PENDING_CONFIRMATIONS):
            entry = _PENDING_CONFIRMATIONS[key]
            if any(item.id == contact.id for item in entry["contacts"]):
                del _PENDING_CONFIRMATIONS[key]
                confirmed = True
    if confirmed:
        print(f"Family confirmation received from {contact.display_name}", flush=True)
    return confirmed


def check_pending_confirmations() -> None:
    """KAN-258: si nadie confirma en el plazo, se escala el aviso al 112."""
    moment = now()
    expired: list[dict] = []
    with _PENDING_CONFIRMATIONS_LOCK:
        for entry in _PENDING_CONFIRMATIONS.values():
            if entry.get("escalated"):
                continue
            if moment - entry["created_at"] >= CONFIRMATION_TIMEOUT:
                entry["escalated"] = True
                expired.append(entry)
    for entry in expired:
        minutes = max(1, int((moment - entry["created_at"]).total_seconds() // 60))
        contacts = entry["contacts"]
        alert = EmergencyAlertCreate(
            kind="hazard",
            alert_type="Sin confirmación: aviso al 112",
            spoken_message="No he recibido confirmación. Llamad al 112 ahora.",
            context=(
                f"No he recibido confirmación del aviso de {entry['alert_type']} "
                f"enviado hace {minutes_label(minutes)}."
            ),
            explicit_help_request=True,
            detected_by="Faro",
            latitude=entry["latitude"], longitude=entry["longitude"],
            location_accuracy_meters=entry["location_accuracy_meters"],
            location_source=entry["location_source"],
            location_recorded_at=entry["location_recorded_at"],
        )
        send_alert_to_contacts(contacts, alert, track_confirmation=False)
        try:
            repository.add_event(EventCreate(
                kind="hazard", summary=f"Escalado a 112: sin confirmación del aviso de {entry['alert_type']}",
                source="backend", severity="urgent",
                metadata={"escalation": True, "alert_type": entry["alert_type"]},
            ))
        except Exception as error:  # noqa: BLE001
            print(f"Escalation event failed: {error}", flush=True)
        print(f"Escalated to 112 message sent ({entry['alert_type']}, {minutes} min)", flush=True)
        with _PENDING_CONFIRMATIONS_LOCK:
            for key, value in list(_PENDING_CONFIRMATIONS.items()):
                if value is entry:
                    del _PENDING_CONFIRMATIONS[key]


def send_alert_to_contacts(
    contacts: list[CareContact], alert: EmergencyAlertCreate, image: Optional[bytes] = None,
    track_confirmation: bool = True,
) -> tuple[list[tuple[CareContact, AlertDelivery]], list[str]]:
    deliveries: list[tuple[CareContact, AlertDelivery]] = []
    failures: list[str] = []
    for contact in contacts:
        try:
            deliveries.append((contact, alert_provider.send(contact, alert, image=image)))
        except RuntimeError as error:
            failures.append(f"{contact.display_name}:{error}")
        except Exception as error:  # noqa: BLE001 - un fallo de un contacto no debe tumbar el tick
            failures.append(f"{contact.display_name}:{type(error).__name__}:{error}")
    if track_confirmation:
        register_pending_confirmation(alert, deliveries)
    if deliveries and not alert.spoken_message.strip().lower().startswith("prueba de aviso"):
        try:
            _schedule_vitals_followup(deliveries, image)
        except Exception as error:  # noqa: BLE001
            print(f"Vitals followup scheduling failed: {error}", flush=True)
    return deliveries, failures


def current_alert_location_fields() -> dict:
    """Ubicacion mas reciente para adjuntar a cualquier aviso (activa, movil o domicilio)."""
    latitude = longitude = accuracy = None
    source = recorded_at = tracking_url = None
    try:
        location, tracking_url = active_alert_location()
    except Exception:  # noqa: BLE001
        location = None
    if location is not None:
        latitude, longitude = location.latitude, location.longitude
        accuracy, source, recorded_at = (
            location.accuracy_meters, location.source, location.recorded_at,
        )
    else:
        recent = recent_device_location()
        if recent is not None:
            latitude, longitude = recent["latitude"], recent["longitude"]
            recorded_at = recent["recorded_at"]
            accuracy = recent["accuracy_meters"]
            source = ("gps" if recorded_at is not None
                      and now() - recorded_at <= LOCATION_ANSWER_FRESH_AGE else "last_known")
        else:
            profile = repository.get_patient_profile()
            home = profile.home_address if profile else None
            if home is not None and home.latitude is not None and home.longitude is not None:
                latitude, longitude = home.latitude, home.longitude
                source, recorded_at = "last_known", now()
    return {
        "latitude": latitude, "longitude": longitude,
        "location_accuracy_meters": accuracy, "location_source": source,
        "location_recorded_at": recorded_at, "tracking_url": tracking_url,
    }


def latest_camera_frame(max_age: timedelta = timedelta(minutes=10)) -> Optional[bytes]:
    """Ultima foto guardada del ojo (Tapo), si es reciente."""
    with _camera_eye_lock:
        image = _camera_eye.get("image")
        captured = _camera_eye.get("captured_at")
    if isinstance(image, bytes) and image and captured is not None and now() - captured <= max_age:
        return image
    return None


def _send_vitals_followup(
    contacts: list[CareContact], note: str, fallback_image: Optional[bytes] = None,
) -> None:
    """KAN-256: segundo WhatsApp con las constantes, la foto mas reciente y la ubicacion actual."""
    body = note.strip()
    if body.lower().startswith("constantes del reloj:"):
        body = body.split(":", 1)[1].strip()
    alert = EmergencyAlertCreate(
        kind="hazard",
        alert_type="Constantes del reloj",
        spoken_message=body,
        explicit_help_request=False,
        detected_by="Reloj (pulso y oxígeno)",
        **current_alert_location_fields(),
    )
    frame = latest_camera_frame() or fallback_image
    for contact in contacts:
        try:
            delivery = alert_provider.send(contact, alert, image=frame)
            print(
                f"Vitals followup sent to {contact.display_name} "
                f"(canal={delivery.channel}, foto={delivery.photo_status}, id={delivery.message_id})",
                flush=True,
            )
        except Exception as error:  # noqa: BLE001 - un fallo no debe tumbar el aviso principal
            print(f"Vitals followup failed for {contact.display_name}: {error}", flush=True)


def _schedule_vitals_followup(
    deliveries: list[tuple[CareContact, AlertDelivery]], image: Optional[bytes] = None,
) -> None:
    """KAN-247/KAN-255/KAN-256: mensaje de constantes con foto y ubicacion.

    El aviso principal ya lleva la ultima medicion; cuando el reloj mide de verdad se
    envia un mensaje nuevo con las constantes frescas, la foto mas reciente (o la del
    aviso si no hay otra) y la ubicacion actualizada.
    """
    contacts = [contact for contact, delivery in deliveries if delivery.message_id]
    if not contacts:
        return
    data = stored_health_vitals()
    measured = data.get("measured_at") if data else None
    fresh = measured is not None and (now() - measured) <= timedelta(minutes=15)
    # El aviso principal ya lleva las constantes con su antiguedad (KAN-255).
    # Solo se deja pendiente una actualizacion si el dato no era reciente.
    if fresh:
        _PENDING_VITALS_FOLLOWUP.clear()
        return
    _PENDING_VITALS_FOLLOWUP.clear()
    _PENDING_VITALS_FOLLOWUP.update({
        "contacts": contacts, "created_at": now(), "sent_measured_at": measured,
        "image": image,
    })
    try:
        create_measure_request("alert-followup")
    except Exception as error:  # noqa: BLE001
        print(f"Vitals followup measure request failed: {error}", flush=True)


FAMILY_ALERT_PATTERNS: dict[str, str] = {
    "pain": r"\b(dolor\w*|duele\w*|doler\w*|molest\w*|malestar\w*|dor|doe|doen|doer\w*)\b",
    "fall": r"\b(caid\w*|caer\w*|caeu|caiu|cain|cai|golpe\w*|mareo\w*|mare\w*|desma\w*|tropiez\w*|trope\w*|tropez\w*|atragant\w*)\b",
    "breathing": r"\b(respir\w*|asfix\w*|ahog\w*|ahogo|fatiga\w*)\b",
}
FAMILY_ALERT_LABELS: dict[str, str] = {
    "pain": "posible dolor",
    "fall": "posible caída o golpe",
    "breathing": "dificultad para respirar",
}
FAMILY_ALERT_KIND: dict[str, str] = {"pain": "episode", "fall": "hazard", "breathing": "hazard"}
FAMILY_ALERT_DEDUP = timedelta(minutes=15)


def detect_family_alert_category(text: str) -> Optional[str]:
    """Classify a patient utterance against the family alert criteria."""
    normalized = normalize_memory_text(text)
    for category, pattern in FAMILY_ALERT_PATTERNS.items():
        if re.search(pattern, normalized):
            return category
    return None


def detect_custom_alert_rule(text: str) -> Optional[dict]:
    """Match a patient utterance against the family-configured alert rules."""
    normalized = normalize_memory_text(text)
    for rule in repository.list_family_alert_rules():
        for keyword in rule["keywords"].split(","):
            keyword = normalize_memory_text(keyword.strip())
            if keyword and re.search(rf"\b{re.escape(keyword)}\w*", normalized):
                return rule
    return None


def maybe_send_family_alert(event: Event) -> Optional[dict]:
    """Send a WhatsApp alert to the care network when a patient utterance matches the criteria."""
    if event.kind != "conversation" or str(event.metadata.get("speaker", "")) == "faro":
        return None
    category = detect_family_alert_category(event.summary)
    rule = None if category else detect_custom_alert_rule(event.summary)
    if category is None and rule is None:
        return None
    trigger_key = category or f"rule:{rule['id']}"
    if category:
        alert_message = f"Faro detectou {FAMILY_ALERT_LABELS[category]}: «{event.summary}»"
        alert_kind = FAMILY_ALERT_KIND.get(category, "hazard")
    else:
        alert_message = f"Faro: {rule['description']}. Conversación: «{event.summary}»"
        alert_kind = "hazard"
    previous = repository.last_auto_alert.get(trigger_key)
    if previous and previous > now() - FAMILY_ALERT_DEDUP:
        return {"alert_category": category or rule["id"], "family_alert_status": "suppressed_recent"}
    contacts = enabled_alert_contacts()
    if not contacts:
        return {"alert_category": category or rule["id"], "family_alert_status": "no_contact"}
    repository.last_auto_alert[trigger_key] = now()
    alert_request = resolve_alert_location(EmergencyAlertCreate(
        kind=alert_kind, spoken_message=alert_message, explicit_help_request=False,
        detected_by=("Gafas" if event.source == "glasses" else "Móvil" if event.source == "phone" else "Faro"),
    ))
    deliveries, failures = send_alert_to_contacts(contacts, alert_request)
    status = "sent" if any(delivery.message_id for _, delivery in deliveries) else (
        "test_mode" if deliveries else "failed"
    )
    return {
        "alert_category": category or rule["id"],
        "alert_rule_description": rule["description"] if rule else None,
        "family_alert_status": status,
        "recipients_attempted": len(contacts),
        "recipients_delivered": len(deliveries),
        "recipient_failures": " | ".join(failures[:3]),
    }


def person_or_404(person_id: UUID) -> Person:
    person = repository.people.get(person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="Person not found")
    return person


def read_images(files: list[UploadFile], required: int) -> list[bytes]:
    if len(files) != required:
        raise HTTPException(status_code=422, detail=f"Exactly {required} face images are required")
    images = []
    for file in files:
        if file.content_type not in {"image/jpeg", "image/png"}:
            raise HTTPException(status_code=415, detail="Only JPEG or PNG images are accepted")
        data = file.file.read()
        if not data or len(data) > 15_000_000:
            raise HTTPException(status_code=422, detail="Each image must be between 1 byte and 15 MB")
        images.append(data)
    return images


def read_face_images(files: list[UploadFile], minimum: int = 1, maximum: int = 5) -> list[bytes]:
    if not minimum <= len(files) <= maximum:
        raise HTTPException(
            status_code=422, detail=f"Between {minimum} and {maximum} face images are required"
        )
    images = []
    for file in files:
        if file.content_type not in {"image/jpeg", "image/png"}:
            raise HTTPException(status_code=415, detail="Only JPEG or PNG images are accepted")
        data = file.file.read()
        if not data or len(data) > 15_000_000:
            raise HTTPException(status_code=422, detail="Each image must be between 1 byte and 15 MB")
        images.append(data)
    return images


def record_usage(actor: str) -> None:
    """Meter provider cost for product economics; it never limits normal customer use."""
    repository.recognition_times[actor].append(now())


def decide(candidates: list[FaceCandidate]) -> tuple[Optional[UUID], Optional[float], str]:
    eligible = [candidate for candidate in candidates if candidate.confidence >= CONFIDENCE_MINIMUM]
    if not eligible:
        return None, None, "No candidate met the confidence threshold"
    person_id, count = Counter(candidate.person_id for candidate in eligible).most_common(1)[0]
    scores = [candidate.confidence for candidate in eligible if candidate.person_id == person_id]
    mean = sum(scores) / len(scores)
    if count < CONSENSUS_MINIMUM or mean < CONFIDENCE_MEAN_MINIMUM:
        return None, mean, "At least two agreeing frames at 95% confidence are required"
    return person_id, mean, "Confirmed by conservative multi-frame consensus"


@app.get("/", include_in_schema=False)
def caregiver_portal() -> FileResponse:
    # KAN-247: el documento del portal no se cachea; asi las secciones nuevas llegan al instante.
    return FileResponse(
        web_dir / "index.html",
        headers={"Cache-Control": "no-store, max-age=0"},
    )


downloads_dir = web_dir.parent / "downloads"


@app.get("/download/faro.apk", include_in_schema=False)
def download_faro_app() -> FileResponse:
    apk = downloads_dir / "faro.apk"
    if not apk.is_file():
        raise HTTPException(status_code=404, detail="La aplicación todavía no está disponible para descarga")
    return FileResponse(
        apk, media_type="application/vnd.android.package-archive", filename="Faro.apk"
    )


WEB_DOWNLOADS_DIR = web_dir / "downloads"


def _download_apk(filename: str, download_name: str) -> FileResponse:
    apk = WEB_DOWNLOADS_DIR / filename
    if not apk.is_file():
        raise HTTPException(status_code=404, detail="La aplicación todavía no está disponible para descarga")
    return FileResponse(
        apk, media_type="application/vnd.android.package-archive", filename=download_name
    )


@app.get("/download/camera-access.apk", include_in_schema=False)
def download_camera_access_app() -> FileResponse:
    return _download_apk("camera-access.apk", "Faro-Camara.apk")


@app.get("/download/faro-movil.apk", include_in_schema=False)
def download_faro_movil_app() -> FileResponse:
    return _download_apk("faro-movil.apk", "Faro-Movil.apk")


@app.get("/download/faro-puente.apk", include_in_schema=False)
def download_faro_puente_app() -> FileResponse:
    return _download_apk("faro-puente.apk", "Faro-Puente.apk")


PRIVACY_HTML = """<!doctype html>
<html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Política de privacidad · Faro da Memoria</title>
<style>body{font-family:system-ui,sans-serif;max-width:760px;margin:40px auto;padding:0 20px;line-height:1.55;color:#0B2E59}h1,h2{color:#0064E0}</style>
</head><body>
<h1>Política de privacidad · Faro da Memoria</h1>
<p>Última actualización: 1 de diciembre de 2026.</p>
<h2>Responsable</h2>
<p>Faro da Memoria. Contacto: <a href="mailto:farodamemoria@gmail.com">farodamemoria@gmail.com</a>.</p>
<h2>Datos que trata Faro</h2>
<ul>
<li>Nombre y teléfono de la persona cuidada y de su red familiar o de cuidadores.</li>
<li>Ubicación del móvil (GPS y última posición conocida).</li>
<li>Imágenes de las cámaras: gafas, móvil y cámara Ojo Tapo.</li>
<li>Constantes del reloj inteligente: pulso y oxigenación.</li>
<li>Conversaciones con Faro y avisos enviados a la familia.</li>
</ul>
<h2>Para qué se usan</h2>
<p>Prestar el servicio de acompañamiento, responder a la familia y enviar avisos de seguridad (caídas, fuego, salidas de casa, constantes fuera de rango). No se usan para publicidad ni se ceden a terceros ajenos al servicio.</p>
<h2>Proveedores necesarios</h2>
<p>Para funcionar, Faro se apoya en Meta WhatsApp (envío y recepción de mensajes), Amazon Web Services (almacenamiento y reconocimiento de imágenes), Google Gemini y DeepSeek (texto y voz). Cada proveedor recibe solo los datos necesarios para su función.</p>
<h2>Conservación y derechos</h2>
<p>Los datos se conservan mientras el servicio esté activo. Puede solicitar acceso, rectificación o supresión escribiendo a <a href="mailto:farodamemoria@gmail.com">farodamemoria@gmail.com</a>.</p>
<h2>Consentimiento</h2>
<p>El servicio se activa con el consentimiento de la persona cuidada y de su familia, y puede retirarse en cualquier momento.</p>
</body></html>"""


@app.get("/privacidad", include_in_schema=False)
def privacy_policy() -> HTMLResponse:
    """KAN-89: politica de privacidad publica (requisito de Meta para publicar la app)."""
    return HTMLResponse(PRIVACY_HTML)


@app.get("/download/faro-familia.apk", include_in_schema=False)
def download_faro_familia_app() -> FileResponse:
    return _download_apk("faro-familia.apk", "Faro-Familia.apk")


TWA_ASSET_LINKS = [{
    "relation": ["delegate_permission/common.handle_all_urls"],
    "target": {
        "namespace": "android_app",
        "package_name": os.getenv("AURA_TWA_PACKAGE", "com.farodamemoria.familia"),
        "sha256_cert_fingerprints": [
            item.strip()
            for item in os.getenv(
                "AURA_TWA_SHA256",
                "82:F0:DB:14:BC:D0:14:22:7F:CE:49:4B:8E:A9:00:E6:03:C6:84:6B:E9:D4:0E:70:9E:A8:4F:63:D2:16:03:98",
            ).split(",")
            if item.strip()
        ],
    },
}]


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
def asset_links() -> Response:
    return Response(content=json.dumps(TWA_ASSET_LINKS), media_type="application/json")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "aura-backend", "face_provider": type(face_provider).__name__, "alert_provider": type(alert_provider).__name__, "api_version": API_VERSION}


@app.get("/v1/version")
def version() -> dict[str, object]:
    return {
        "api_version": API_VERSION,
        "features": {
            "onboarding": True,
            "events": True,
            "location_tracking": True,
            "protective_observations": True,
            "family_alerts": True,
            "separate_patient_profile": True,
            "care_network_management": True,
            "family_conversation": True,
            "family_ai": bool(
        os.getenv("DEEPSEEK_API_KEY") or os.getenv("GEMINI_API_KEY")
        or os.getenv("AURA_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    ),
        },
    }


@app.post("/v1/app-errors", response_model=AppErrorRecord, status_code=201)
def create_app_error(
    report: AppErrorReport,
    authorization: Optional[str] = Header(default=None),
) -> AppErrorRecord:
    """KAN-191: registra el error de una aplicacion para diagnosticar el fallo exacto."""
    require_auth_or_device(authorization)
    created_at = now()
    fingerprint = app_error_fingerprint(report.app, report.message, report.traceback_text)
    error_id = str(uuid4())
    repository.event_db.execute(
        """INSERT INTO app_errors
           (id, app, version, message, context, traceback, created_at, fingerprint, ticket_key)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL)""",
        (
            error_id,
            report.app,
            report.version,
            report.message,
            report.context,
            report.traceback_text,
            created_at.isoformat(),
            fingerprint,
        ),
    )
    repository.event_db.commit()
    return AppErrorRecord(
        id=error_id,
        app=report.app,
        version=report.version,
        message=report.message,
        context=report.context,
        traceback=report.traceback_text,
        created_at=created_at,
        fingerprint=fingerprint,
        ticket_key=None,
    )


@app.get("/v1/app-errors", response_model=list[AppErrorRecord])
def list_app_errors(
    limit: int = 50,
    app: Optional[str] = None,
    authorization: Optional[str] = Header(default=None),
) -> list[AppErrorRecord]:
    """KAN-191: errores recientes para localizar el fallo sin adivinar."""
    require_auth(authorization)
    if limit < 1 or limit > 200:
        raise HTTPException(status_code=422, detail="Limit must be between 1 and 200")
    query = "SELECT * FROM app_errors"
    params: list[object] = []
    if app:
        query += " WHERE app = ?"
        params.append(app)
    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = repository.event_db.execute(query, params).fetchall()
    return [
        AppErrorRecord(
            id=row["id"],
            app=row["app"],
            version=row["version"],
            message=row["message"],
            context=row["context"],
            traceback=row["traceback"],
            created_at=datetime.fromisoformat(row["created_at"]),
            fingerprint=row["fingerprint"],
            ticket_key=row["ticket_key"],
        )
        for row in rows
    ]


@app.get("/v1/account", response_model=AccountSummary)
def account_summary(authorization: Optional[str] = Header(default=None)) -> AccountSummary:
    actor = require_auth(authorization)
    return AccountSummary(account_id=actor, plan=os.getenv("AURA_PLAN", "faro"), status="active")


@app.put("/v1/care-contact", response_model=CareContact)
def configure_care_contact(request: CareContactCreate, authorization: Optional[str] = Header(default=None)) -> CareContact:
    require_auth(authorization)
    if not request.whatsapp_consent:
        raise HTTPException(status_code=422, detail="WhatsApp consent is required")
    if request.known_person_id is not None:
        person_or_404(request.known_person_id)
    existing = next((item for item in repository.care_contacts.values() if item.phone_e164 == request.phone_e164), None)
    contact = (
        CareContact.model_validate({**existing.model_dump(), **request.model_dump()}) if existing
        else CareContact(id=uuid4(), created_at=now(), **request.model_dump())
    )
    repository.care_contacts[contact.id] = contact
    repository.save_care_contacts()
    return contact


@app.get("/v1/care-contact", response_model=Optional[CareContact])
def get_care_contact(authorization: Optional[str] = Header(default=None)) -> Optional[CareContact]:
    require_auth(authorization)
    return next(iter(repository.care_contacts.values()), None)


@app.get("/v1/care-contacts", response_model=list[CareContact])
def list_care_contacts(authorization: Optional[str] = Header(default=None)) -> list[CareContact]:
    require_auth(authorization)
    return sorted(repository.care_contacts.values(), key=lambda contact: (contact.priority, contact.display_name.lower()))


@app.post("/v1/care-contacts", response_model=CareContact, status_code=201)
def create_care_contact(request: CareContactCreate, authorization: Optional[str] = Header(default=None)) -> CareContact:
    actor = require_auth(authorization)
    if not request.whatsapp_consent:
        raise HTTPException(status_code=422, detail="WhatsApp consent is required")
    if request.known_person_id is not None:
        person_or_404(request.known_person_id)
    normalized_phone = request.phone_e164
    if any(contact.phone_e164 == normalized_phone for contact in repository.care_contacts.values()):
        raise HTTPException(status_code=409, detail="This phone is already in the care network")
    contact = CareContact(id=uuid4(), created_at=now(), **request.model_dump())
    repository.care_contacts[contact.id] = contact
    repository.save_care_contacts()
    repository.add_event(EventCreate(
        kind="caregiver_action", summary=f"{contact.display_name} añadido a la red de cuidados",
        source="portal", metadata={
            "contact_id": str(contact.id), "role": contact.role, "actor": actor,
            "preferred_channel": contact.preferred_channel,
            "emergency_share_scope": contact.emergency_share_scope,
        },
    ))
    return contact


@app.patch("/v1/care-contacts/{contact_id}", response_model=CareContact)
def update_care_contact(
    contact_id: UUID, request: CareContactUpdate,
    authorization: Optional[str] = Header(default=None),
) -> CareContact:
    actor = require_auth(authorization)
    contact = repository.care_contacts.get(contact_id)
    if contact is None:
        raise HTTPException(status_code=404, detail="Care contact not found")
    changes = request.model_dump(exclude_unset=True)
    if request.known_person_id is not None:
        person_or_404(request.known_person_id)
    phone = changes.get("phone_e164")
    if phone and any(existing.id != contact_id and existing.phone_e164 == phone for existing in repository.care_contacts.values()):
        raise HTTPException(status_code=409, detail="This phone is already in the care network")
    updated = CareContact.model_validate({**contact.model_dump(), **changes})
    changed = [field for field, value in updated.model_dump().items() if contact.model_dump().get(field) != value]
    repository.care_contacts[contact_id] = updated
    repository.save_care_contacts()
    if changed:
        repository.add_event(EventCreate(
            kind="caregiver_action", summary=f"Ficha de {updated.display_name} actualizada",
            source="portal", metadata={
                "contact_id": str(updated.id), "role": updated.role, "actor": actor,
                "changed_fields": ",".join(sorted(changed)),
            },
        ))
    return updated


@app.delete("/v1/care-contacts/{contact_id}", status_code=204)
def delete_care_contact(contact_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    if contact_id not in repository.care_contacts:
        raise HTTPException(status_code=404, detail="Care contact not found")
    del repository.care_contacts[contact_id]
    repository.save_care_contacts()
    return Response(status_code=204)


def reconcile_patient_media(profile: CaredPersonProfile) -> CaredPersonProfile:
    """KAN-139: si se perdieron los ficheros, ajusta los contadores para no servir 404s."""
    available = sum(
        1 for index in range(1, 6)
        if repository.person_photo_sample(PATIENT_FACE_ID, index) is not None
    )
    photo_available = repository.person_photo(PATIENT_FACE_ID) is not None
    if available == profile.face_enrollment_samples and photo_available == profile.profile_photo_available:
        return profile
    updated = profile.model_copy(update={
        "face_enrollment_samples": available,
        "face_enrollment_complete": available >= 5,
        "profile_photo_available": photo_available,
    })
    repository.save_patient_profile(updated)
    return updated


@app.get("/v1/patient-profile", response_model=Optional[CaredPersonProfile])
def get_patient_profile(authorization: Optional[str] = Header(default=None)) -> Optional[CaredPersonProfile]:
    require_auth(authorization)
    profile = repository.get_patient_profile()
    if profile is None:
        return None
    return reconcile_patient_media(profile)


def profile_changed_fields(previous: Optional[CaredPersonProfile], current: CaredPersonProfile) -> list[str]:
    """KAN-60: campos de la ficha que han cambiado, para la auditoria."""
    if previous is None:
        return ["*"]
    tracked = (
        "preferred_name", "full_name", "birth_year", "phone_e164", "home_address", "safe_points",
        "conditions", "communication_preferences", "emergency_notes", "care_notes",
    )
    before, after = previous.model_dump(), current.model_dump()
    return [field for field in tracked if before.get(field) != after.get(field)]


def verified_address_timestamp(
    previous: Optional[CaredPersonProfile], current: CaredPersonProfile,
) -> Optional[datetime]:
    """KAN-60: fecha de verificacion del domicilio; se limpia si faltan coordenadas."""
    address = current.home_address
    if address.latitude is None or address.longitude is None:
        return None
    address_changed = previous is None or previous.home_address != address
    if address_changed or current.address_verified_at is None:
        return now()
    return current.address_verified_at


@app.put("/v1/patient-profile", response_model=CaredPersonProfile)
def update_patient_profile(
    request: CaredPersonProfile, authorization: Optional[str] = Header(default=None),
) -> CaredPersonProfile:
    actor = require_auth(authorization)
    current = repository.get_patient_profile()
    if current is not None:
        request = request.model_copy(update={
            "face_enrollment_samples": current.face_enrollment_samples,
            "face_enrollment_complete": current.face_enrollment_complete,
            "profile_photo_available": current.profile_photo_available,
        })
    request = request.model_copy(update={
        "address_verified_at": verified_address_timestamp(current, request),
    })
    changed = profile_changed_fields(current, request)
    repository.save_patient_profile(request)
    repository.add_event(EventCreate(
        kind="caregiver_action", summary="Ficha del paciente actualizada", source="portal",
        metadata={
            "patient_profile": True,
            "actor": actor,
            "changed_fields": ",".join(changed),
            "address_changed": "home_address" in changed,
            "address_verified_at": (request.address_verified_at.isoformat()
                                    if request.address_verified_at else None),
        },
    ))
    return request


def bearing_degrees(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    """KAN-36: rumbo (0-360) desde el punto A hacia el B."""
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    delta_lambda = math.radians(longitude_b - longitude_a)
    x = math.sin(delta_lambda) * math.cos(phi_b)
    y = math.cos(phi_a) * math.sin(phi_b) - math.sin(phi_a) * math.cos(phi_b) * math.cos(delta_lambda)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


_CARDINALS = ("norte", "noreste", "este", "sureste", "sur", "suroeste", "oeste", "noroeste")


def cardinal_direction(degrees: float) -> str:
    return _CARDINALS[int((degrees + 22.5) // 45) % 8]


def distance_meters(latitude_a: float, longitude_a: float, latitude_b: float, longitude_b: float) -> float:
    radius = 6_371_000.0
    phi_a, phi_b = math.radians(latitude_a), math.radians(latitude_b)
    delta_phi = math.radians(latitude_b - latitude_a)
    delta_lambda = math.radians(longitude_b - longitude_a)
    haversine = math.sin(delta_phi / 2) ** 2 + math.cos(phi_a) * math.cos(phi_b) * math.sin(delta_lambda / 2) ** 2
    return radius * 2 * math.atan2(math.sqrt(haversine), math.sqrt(1 - haversine))


def nearest_known_place(latitude: float, longitude: float) -> Optional[tuple[Place, float]]:
    """KAN-183: sitio conocido mas cercano dentro de su radio."""
    best: Optional[tuple[Place, float]] = None
    for place in repository.places.values():
        distance = distance_meters(latitude, longitude, place.latitude, place.longitude)
        if distance <= place.radius_meters and (best is None or distance < best[1]):
            best = (place, distance)
    return best


_GEOCODE_CACHE: dict[tuple[int, int], tuple[datetime, str]] = {}


def reverse_geocode(latitude: float, longitude: float) -> Optional[str]:
    """KAN-149: direccion/entorno aproximado (tipo Maps) via Nominatim/OpenStreetMap, con cache."""
    cache_key = (round(latitude, 3), round(longitude, 3))
    cached = _GEOCODE_CACHE.get(cache_key)
    if cached and now() - cached[0] < timedelta(minutes=15):
        return cached[1]
    params = urllib.parse.urlencode({
        "format": "jsonv2", "lat": f"{latitude:.5f}", "lon": f"{longitude:.5f}",
        "zoom": 16, "addressdetails": 1, "accept-language": "es",
    })
    request = urllib.request.Request(
        f"https://nominatim.openstreetmap.org/reverse?{params}",
        headers={"User-Agent": "FaroDaMemoria/1.0 (contacto farodamemoria@gmail.com)"},
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            data = json.loads(response.read())
    except Exception:
        return None
    display = str(data.get("display_name") or "").strip()
    if not display:
        return None
    _GEOCODE_CACHE[cache_key] = (now(), display)
    return display


def require_auth_or_device(authorization: Optional[str]) -> str:
    """Acepta el token local (bridge/portal) o una credencial de dispositivo valida (apps)."""
    logging.getLogger("aura.auth").warning(
        "auth attempt: len=%d prefix=%r",
        len(authorization or ""),
        (authorization or "")[:16],
    )
    try:
        return require_auth(authorization)
    except HTTPException as error:
        if error.status_code not in (401, 503):
            raise
    status = validate_device_credential(authorization)
    if status.care_circle_id != configured_care_circle_id():
        raise HTTPException(status_code=403, detail="Device belongs to another care circle")
    return status.care_circle_id


def location_answer_for_point(
    latitude: float, longitude: float, accuracy_meters: float,
    recorded_at: Optional[datetime], source: str = "gps",
) -> LocationAnswer:
    """KAN-205: responde con el fix disponible en vez de cortar con `refresh_required`.

    `source` es `gps` para el fix que acaba de mandar el movil y `last_known` cuando la posicion
    viene de la ultima ubicacion guardada. La antiguedad se refleja siempre en el mensaje para no
    afirmar como actual algo que no lo es.
    """
    reference = now()
    recorded_at = _parse_location_datetime(recorded_at) or reference
    age = max(reference - recorded_at, timedelta(0))
    age_seconds = round(age.total_seconds(), 1)
    stale = age > LOCATION_ANSWER_FRESH_AGE
    age_minutes = max(1, int(round(age.total_seconds() / 60))) if age.total_seconds() >= 30 else 0
    prefix = ""
    if source == "last_known":
        prefix = (f"Según tu última ubicación, hace {minutes_label(age_minutes)}, "
                  if age_minutes else "Según tu última ubicación, ")
    elif stale:
        prefix = f"Tu última ubicación es de hace {minutes_label(age_minutes)}: "

    profile = repository.get_patient_profile()
    home = profile.home_address if profile else None
    home_label = (home.label() if home and home.label() else "Casa")
    at_home = False
    distance: Optional[float] = None
    if home and home.latitude is not None and home.longitude is not None:
        distance = distance_meters(latitude, longitude, home.latitude, home.longitude)
        home_margin = max(35.0, min(accuracy_meters, 150.0))
        at_home = distance <= home_margin
    approximate = accuracy_meters > LOCATION_APPROXIMATE_METERS
    approximate_note = (
        f" La señal es aproximada (±{int(round(accuracy_meters))} m)." if approximate else ""
    )
    status = "last_known" if (stale or source == "last_known") else "coordinates_available"
    if at_home:
        message = (prefix + f"estabas en casa, en {home_label}." if prefix
                   else f"Estás en casa, en {home_label}.")
        return LocationAnswer(
            status="last_known" if (stale or source == "last_known") else "at_home",
            message=message + approximate_note,
            place_label=home_label, distance_meters=round(distance, 1) if distance is not None else None,
            accuracy_meters=accuracy_meters, age_seconds=age_seconds,
            location_source=source,
        )
    known = nearest_known_place(latitude, longitude)
    if known is not None:
        known_place, known_distance = known
        message = (prefix + f"estabas en {known_place.name}." if prefix
                   else f"Estás en {known_place.name}.")
        return LocationAnswer(
            status="last_known" if (stale or source == "last_known") else "coordinates_available",
            message=message + approximate_note,
            place_label=known_place.name, distance_meters=round(known_distance, 1),
            accuracy_meters=accuracy_meters, age_seconds=age_seconds, location_source=source,
        )
    place = reverse_geocode(latitude, longitude)
    if place:
        message = prefix + f"estabas cerca de {place}." if prefix else f"Estás cerca de {place}."
    else:
        message = prefix + "no parecía que estuvieras en casa." if prefix else "No parece que estés en casa."
    message += approximate_note
    if home and home.latitude is not None and home.longitude is not None:
        direction = cardinal_direction(
            bearing_degrees(latitude, longitude, home.latitude, home.longitude)
        )
        message += (
            f" Para volver a casa, camina unos {int(round(distance or 0))} metros hacia el {direction}; "
            "dime cuando avances y te voy guiando."
        )
    return LocationAnswer(
        status=status, message=message, place_label=place,
        distance_meters=round(distance, 1) if distance is not None else None,
        accuracy_meters=accuracy_meters, age_seconds=age_seconds, location_source=source,
    )


@app.post("/v1/location/answer", response_model=LocationAnswer)
def answer_location_question(
    request: LocationQuestion,
    authorization: Optional[str] = Header(default=None),
) -> LocationAnswer:
    require_auth_or_device(authorization)
    reference = now()
    recorded_at = _parse_location_datetime(request.recorded_at) or reference
    if recorded_at > reference + LOCATION_ANSWER_FRESH_AGE:
        recorded_at = reference
    age = max(reference - recorded_at, timedelta(0))
    # Si ya hay una posicion guardada mas reciente, se usa esa: un fix antiguo del movil no debe
    # hacer retroceder la ultima ubicacion conocida (KAN-205).
    stored = stored_device_location()
    stored_recorded = stored.get("recorded_at") if stored else None
    if (stored is not None and stored_recorded is not None and stored_recorded > recorded_at
            and reference - stored_recorded <= LOCATION_ANSWER_LAST_KNOWN_AGE):
        return location_answer_for_point(
            float(stored["latitude"]), float(stored["longitude"]),
            float(stored.get("accuracy_meters") or request.accuracy_meters),
            stored_recorded, source="last_known",
        )
    if age <= LOCATION_ANSWER_LAST_KNOWN_AGE:
        remember_device_location(request.latitude, request.longitude, request.accuracy_meters, recorded_at)
        return location_answer_for_point(
            request.latitude, request.longitude, request.accuracy_meters, recorded_at, source="gps",
        )
    # El fix del movil ya no es utilizable y no hay otra posicion mas reciente guardada.
    age_minutes = max(1, int(round(age.total_seconds() / 60)))
    profile = repository.get_patient_profile()
    home = profile.home_address if profile else None
    home_label = (home.label() if home and home.label() else "Casa")
    message = (
        f"No consigo una ubicación reciente del móvil: la última es de hace {minutes_label(age_minutes)}. "
        "No puedo confirmar dónde estás ahora."
    )
    if home and home.latitude is not None and home.longitude is not None:
        message += f" Tu domicilio guardado es {home_label}."
    return LocationAnswer(
        status="last_known_stale", message=message, place_label=home_label if home else None,
        accuracy_meters=request.accuracy_meters,
        age_seconds=round(age.total_seconds(), 1), location_source="gps",
    )


@app.get("/v1/location/last", response_model=LastKnownLocation)
def get_last_known_location(authorization: Optional[str] = Header(default=None)) -> LastKnownLocation:
    """KAN-205: ultima posicion conocida (persistida) para el pipeline y el portal."""
    require_auth_or_device(authorization)
    stored = stored_device_location()
    if stored is None:
        return LastKnownLocation(
            available=False, status="none",
            message="No tengo ninguna ubicación reciente del móvil.",
        )
    recorded_at = stored.get("recorded_at")
    age = max(now() - recorded_at, timedelta(0)) if recorded_at else None
    age_seconds = round(age.total_seconds(), 1) if age is not None else None
    age_minutes = max(1, int(round(age.total_seconds() / 60))) if age is not None else 0
    fresh = age is not None and age <= LOCATION_ANSWER_LAST_KNOWN_AGE
    if fresh:
        message = (
            f"Tu última ubicación conocida es de hace {minutes_label(age_minutes)}."
            if age_minutes else "Tengo una ubicación reciente del móvil."
        )
    else:
        message = (
            f"La última ubicación del móvil es de hace {minutes_label(age_minutes)}; no es reciente."
            if age_minutes else "La ubicación guardada no es reciente."
        )
    return LastKnownLocation(
        available=fresh, status="last_known" if fresh else "stale", message=message,
        latitude=float(stored["latitude"]), longitude=float(stored["longitude"]),
        accuracy_meters=float(stored.get("accuracy_meters") or 0),
        recorded_at=recorded_at, age_seconds=age_seconds,
        location_source="last_known",
    )


@app.get("/v1/patient-profile/photo", response_class=Response)
def get_patient_profile_photo(authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    profile = repository.get_patient_profile()
    photo = repository.person_photo(PATIENT_FACE_ID)
    if profile is None or not profile.profile_photo_available or photo is None:
        raise HTTPException(status_code=404, detail="Patient profile photo is unavailable")
    image, media_type = photo
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "no-store, private"})


@app.get("/v1/patient-profile/face-samples/{sample_index}", response_class=Response)
def get_patient_face_sample(sample_index: int, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    if sample_index < 1 or sample_index > 5:
        raise HTTPException(status_code=404, detail="Patient face sample is unavailable")
    photo = repository.person_photo_sample(PATIENT_FACE_ID, sample_index)
    if photo is None:
        raise HTTPException(status_code=404, detail="Patient face sample is unavailable")
    image, media_type = photo
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "no-store, private"})


@app.post("/v1/patient-profile/face-samples", response_model=CaredPersonProfile)
def enroll_patient_face_samples(
    files: Annotated[list[UploadFile], File()],
    authorization: Optional[str] = Header(default=None),
) -> CaredPersonProfile:
    require_auth(authorization)
    profile = repository.get_patient_profile()
    if profile is None:
        raise HTTPException(status_code=409, detail="Save the patient profile before adding photos")
    images = read_images(files, required=5)
    face_provider.delete(PATIENT_FACE_ID)
    indexed = face_provider.enroll(PATIENT_FACE_ID, images)
    if indexed != 5:
        face_provider.delete(PATIENT_FACE_ID)
        raise HTTPException(
            status_code=422,
            detail="No se reconoce bien tu cara en todas las fotos. Usa imágenes de frente, con buena luz y sin que la cara quede cortada.",
        )
    photos_saved = repository.save_person_photos(PATIENT_FACE_ID, images)
    updated = profile.model_copy(update={
        "face_enrollment_samples": indexed,
        "face_enrollment_complete": True,
        "profile_photo_available": photos_saved == 5,
    })
    repository.save_patient_profile(updated)
    return updated


@app.put("/v1/onboarding", response_model=OnboardingConfiguration)
def configure_onboarding(request: OnboardingCreate, authorization: Optional[str] = Header(default=None)) -> OnboardingConfiguration:
    require_auth(authorization)
    if not request.data_processing_consent:
        raise HTTPException(status_code=422, detail="Data processing consent is required")
    if not any(contact.whatsapp_consent and contact.alerts_enabled for contact in request.family_contacts):
        raise HTTPException(status_code=422, detail="At least one authorized family alert contact is required")
    contacts = [CareContact(id=uuid4(), created_at=now(), **item.model_dump()) for item in request.family_contacts]
    configuration = OnboardingConfiguration(
        cared_person=request.cared_person, family_contacts=contacts,
        data_processing_consent=True, configured_at=now(),
    )
    repository.care_contacts = {contact.id: contact for contact in contacts}
    repository.save_care_contacts()
    repository.save_onboarding(configuration)
    repository.save_patient_profile(request.cared_person)
    repository.add_event(EventCreate(
        kind="caregiver_action", summary="Configuración inicial completada",
        source="portal", metadata={"family_contacts": len(contacts)},
    ))
    return configuration


@app.get("/v1/onboarding", response_model=Optional[OnboardingConfiguration])
def get_onboarding(authorization: Optional[str] = Header(default=None)) -> Optional[OnboardingConfiguration]:
    require_auth(authorization)
    return repository.get_onboarding()


_LAST_DEVICE_LOCATION: dict = {}


def _parse_location_datetime(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def stored_device_location() -> Optional[dict]:
    """Ultima ubicacion del movil: cache en memoria y, si no hay, la persistida (KAN-205)."""
    if not _LAST_DEVICE_LOCATION:
        persisted = repository.get_last_device_location()
        if persisted:
            _LAST_DEVICE_LOCATION.update(persisted)
    if not _LAST_DEVICE_LOCATION:
        return None
    data = dict(_LAST_DEVICE_LOCATION)
    data["recorded_at"] = _parse_location_datetime(data.get("recorded_at"))
    data["stored_at"] = _parse_location_datetime(data.get("stored_at"))
    return data


def remember_device_location(latitude: float, longitude: float, accuracy_meters: float,
                             recorded_at: Optional[datetime] = None) -> None:
    """KAN-147/KAN-205: guarda la ultima ubicacion valida y la persiste para avisos y consultas."""
    stored_at = now()
    recorded_at = _parse_location_datetime(recorded_at) or stored_at
    if recorded_at > stored_at + LOCATION_ANSWER_FRESH_AGE:
        recorded_at = stored_at
    previous = stored_device_location()
    previous_recorded = previous.get("recorded_at") if previous else None
    if previous_recorded is not None and previous_recorded > recorded_at:
        return
    payload = {
        "latitude": float(latitude), "longitude": float(longitude),
        "accuracy_meters": float(accuracy_meters),
        "recorded_at": recorded_at, "stored_at": stored_at,
    }
    _LAST_DEVICE_LOCATION.update(payload)
    try:
        repository.save_last_device_location({
            "latitude": payload["latitude"], "longitude": payload["longitude"],
            "accuracy_meters": payload["accuracy_meters"],
            "recorded_at": recorded_at.isoformat(), "stored_at": stored_at.isoformat(),
        })
    except Exception as error:  # la persistencia es best-effort; la cache sigue funcionando
        print(f"Last device location not persisted: {error}", flush=True)


def recent_device_location(max_age: timedelta = timedelta(minutes=10)) -> Optional[dict]:
    location = stored_device_location()
    if location is None:
        return None
    stored = location.get("stored_at")
    if stored is None or now() - stored > max_age:
        return None
    return location


class HealthVitalsSubmission(BaseModel):
    """KAN-247: constantes que la app Faro envia desde Health Connect (reloj DM56)."""
    heart_rate_bpm: Optional[int] = Field(default=None, ge=20, le=250)
    oxygen_percent: Optional[float] = Field(default=None, ge=50, le=100)
    steps_today: Optional[int] = Field(default=None, ge=0, le=200000)
    distance_meters_today: Optional[float] = Field(default=None, ge=0, le=100000)
    calories_today: Optional[float] = Field(default=None, ge=0, le=50000)
    sleep_minutes_last_night: Optional[int] = Field(default=None, ge=0, le=1440)
    measured_at: Optional[datetime] = None
    source: str = Field(default="watch", max_length=40)


_LAST_HEALTH_VITALS: dict = {}
_SOURCE_HEARTBEATS: dict[str, datetime] = {}
_SOURCE_BATTERY: dict[str, int] = {}


def _load_source_heartbeats() -> None:
    """Recupera los latidos y baterias persistidos tras un reinicio del backend."""
    if _SOURCE_HEARTBEATS:
        return
    persisted = repository.get_source_heartbeats() or {}
    for source, value in persisted.items():
        parsed = _parse_location_datetime(value)
        if parsed is not None:
            _SOURCE_HEARTBEATS[source] = parsed
    for source, value in (repository.get_source_batteries() or {}).items():
        try:
            _SOURCE_BATTERY[str(source)] = max(0, min(100, int(value)))
        except (TypeError, ValueError):
            continue


def remember_source_heartbeat(
    source: str, moment: Optional[datetime] = None, battery: Optional[int] = None
) -> None:
    moment = moment or now()
    _SOURCE_HEARTBEATS[source] = moment
    try:
        repository.save_source_heartbeats(
            {key: value.isoformat() for key, value in _SOURCE_HEARTBEATS.items()}
        )
        if battery is not None:
            _SOURCE_BATTERY[source] = max(0, min(100, int(battery)))
            repository.save_source_batteries(dict(_SOURCE_BATTERY))
    except Exception as error:
        print(f"Source heartbeats not persisted: {error}", flush=True)


def stored_health_vitals() -> Optional[dict]:
    if not _LAST_HEALTH_VITALS:
        persisted = repository.get_health_vitals()
        if persisted:
            _LAST_HEALTH_VITALS.update(persisted)
    if not _LAST_HEALTH_VITALS:
        return None
    data = dict(_LAST_HEALTH_VITALS)
    data["measured_at"] = _parse_location_datetime(data.get("measured_at"))
    data["stored_at"] = _parse_location_datetime(data.get("stored_at"))
    return data


def remember_health_vitals(submission: HealthVitalsSubmission) -> dict:
    stored_at = now()
    measured_at = _parse_location_datetime(submission.measured_at) or stored_at
    if measured_at > stored_at + timedelta(minutes=5):
        measured_at = stored_at
    payload = {
        "heart_rate_bpm": submission.heart_rate_bpm,
        "oxygen_percent": submission.oxygen_percent,
        "steps_today": submission.steps_today,
        "distance_meters_today": submission.distance_meters_today,
        "calories_today": submission.calories_today,
        "sleep_minutes_last_night": submission.sleep_minutes_last_night,
        "source": submission.source,
    }
    persisted = {
        **payload,
        "measured_at": measured_at.isoformat(),
        "stored_at": stored_at.isoformat(),
    }
    _LAST_HEALTH_VITALS.clear()
    _LAST_HEALTH_VITALS.update({
        **payload, "measured_at": measured_at, "stored_at": stored_at,
    })
    # KAN-247: cada envio de constantes confirma que el movil sigue conectado.
    remember_source_heartbeat("phone", stored_at)
    try:
        repository.save_health_vitals(persisted)
    except Exception as error:
        print(f"Health vitals not persisted: {error}", flush=True)
    _check_vitals_alert(persisted)
    _maybe_send_pending_vitals_followup(persisted)
    return {"success": True, **persisted}


_LAST_VITALS_ALERT: dict[str, datetime] = {}
VITALS_ALERT_COOLDOWN = timedelta(minutes=30)
HEART_RATE_LOW = 45
HEART_RATE_HIGH = 120
OXYGEN_LOW = 90.0


def _check_vitals_alert(persisted: dict) -> None:
    """KAN-249: avisa a la familia si el pulso o el oxigeno se salen de rango."""
    measured = _parse_location_datetime(persisted.get("measured_at"))
    if measured is None or now() - measured > timedelta(minutes=15):
        return
    alerts: list[tuple[str, str]] = []
    heart = persisted.get("heart_rate_bpm")
    if heart is not None:
        value = int(heart)
        if value < HEART_RATE_LOW or value > HEART_RATE_HIGH:
            alerts.append(("heart_rate", f"pulso {value} lpm"))
    oxygen = persisted.get("oxygen_percent")
    if oxygen is not None:
        value = float(oxygen)
        if value < OXYGEN_LOW:
            alerts.append(("oxygen", f"oxígeno {value:.0f} %"))
    if not alerts:
        return
    contacts = enabled_alert_contacts()
    if not contacts:
        return
    age = int(max(0.0, (now() - measured).total_seconds() // 60))
    for key, text in alerts:
        previous = _LAST_VITALS_ALERT.get(key)
        if previous and now() - previous < VITALS_ALERT_COOLDOWN:
            continue
        _LAST_VITALS_ALERT[key] = now()
        message = f"Constantes del reloj fuera de rango: {text} (hace {age} min). Revisa a la persona."
        alert = EmergencyAlertCreate(
            kind="hazard",
            alert_type="Constantes fuera de rango",
            spoken_message=message,
            explicit_help_request=False,
            detected_by="Reloj (pulso y oxígeno)",
        )
        for contact in contacts:
            try:
                alert_provider.send(contact, alert)
            except Exception as error:  # noqa: BLE001 - un contacto no debe tumbar el aviso
                print(f"Vitals alert failed for {contact.display_name}: {error}", flush=True)
        try:
            repository.add_event(EventCreate(
                kind="hazard",
                summary=message,
                source="phone",
                severity="urgent",
                metadata={"vitals_alert": key, "heart_rate_bpm": persisted.get("heart_rate_bpm"),
                          "oxygen_percent": persisted.get("oxygen_percent")},
            ))
        except Exception as error:  # noqa: BLE001
            print(f"Vitals alert event failed: {error}", flush=True)
        print(f"Vitals alert sent: {text}", flush=True)


def _maybe_send_pending_vitals_followup(persisted: dict) -> None:
    """KAN-251/KAN-255: envia una actualizacion cuando el reloj mide de verdad."""
    pending = _PENDING_VITALS_FOLLOWUP
    if not pending:
        return
    created = _parse_location_datetime(pending.get("created_at"))
    measured = _parse_location_datetime(persisted.get("measured_at"))
    if created is None or measured is None:
        return
    if now() - created > timedelta(minutes=30):
        pending.clear()
        return
    if now() - measured > timedelta(minutes=15):
        return
    if measured < created - timedelta(minutes=2):
        return
    sent_measured = _parse_location_datetime(pending.get("sent_measured_at"))
    if sent_measured is not None and measured <= sent_measured + timedelta(minutes=5):
        return
    contacts = pending.get("contacts") or []
    fallback_image = pending.get("image")
    note = health_vitals_note()
    pending.clear()
    if contacts and note:
        _send_vitals_followup(contacts, note, fallback_image)
        print("Vitals update sent (nueva medicion del reloj, foto y ubicacion)", flush=True)


def health_vitals_note() -> str:
    """Frase lista para anadir a los avisos: pulso y oxigenacion con su antiguedad."""
    data = stored_health_vitals()
    if not data:
        return ""
    measured = data.get("measured_at") or data.get("stored_at")
    if measured is None:
        return ""
    age_minutes = int(max(0.0, (now() - measured).total_seconds() // 60))
    parts: list[str] = []
    if data.get("heart_rate_bpm") is not None:
        parts.append(f"pulso {int(data['heart_rate_bpm'])} lpm")
    if data.get("oxygen_percent") is not None:
        oxygen = data["oxygen_percent"]
        parts.append(f"oxígeno {oxygen:.1f}".rstrip("0").rstrip(".") + " %")
    if not parts:
        return ""
    if age_minutes <= 0:
        age_text = "medidas ahora mismo"
    elif age_minutes == 1:
        age_text = "medidas hace 1 min"
    else:
        age_text = f"medidas hace {age_minutes} min"
    return f" Constantes del reloj: {', '.join(parts)} ({age_text})."


@app.post("/v1/health/vitals")
def update_health_vitals(
    request: HealthVitalsSubmission,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    require_auth(authorization)
    saved = remember_health_vitals(request)
    return {**saved, "age_minutes": 0, "note": health_vitals_note().strip()}


@app.get("/v1/health/vitals")
def get_health_vitals(authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    data = stored_health_vitals()
    if not data:
        return {"available": False, "note": ""}
    measured = data.get("measured_at") or data.get("stored_at")
    age_minutes = int(max(0.0, (now() - measured).total_seconds() // 60)) if measured else None
    return {
        "available": True,
        "heart_rate_bpm": data.get("heart_rate_bpm"),
        "oxygen_percent": data.get("oxygen_percent"),
        "steps_today": data.get("steps_today"),
        "distance_meters_today": data.get("distance_meters_today"),
        "calories_today": data.get("calories_today"),
        "sleep_minutes_last_night": data.get("sleep_minutes_last_night"),
        "source": data.get("source"),
        "measured_at": measured.isoformat() if measured else None,
        "age_minutes": age_minutes,
        "note": health_vitals_note().strip(),
    }


_MEASURE_REQUESTS: dict[str, dict] = {}
_PENDING_VITALS_FOLLOWUP: dict = {}


def create_measure_request(source: str = "portal") -> dict:
    """Crea una peticion de medicion que ejecutara el agente local por USB."""
    request_id = uuid4().hex
    _MEASURE_REQUESTS[request_id] = {
        "id": request_id,
        "status": "pending",
        "source": source,
        "created_at": now().isoformat(),
        "finished_at": None,
    }
    cutoff = now() - timedelta(hours=1)
    for key, item in list(_MEASURE_REQUESTS.items()):
        created = _parse_location_datetime(item.get("created_at"))
        if created is not None and created < cutoff:
            _MEASURE_REQUESTS.pop(key, None)
    return _MEASURE_REQUESTS[request_id]


class MeasureRequest(BaseModel):
    """Peticion de medicion al reloj (la ejecuta el agente local por USB)."""
    source: str = Field(default="portal", max_length=40)


@app.post("/v1/health/measure")
def request_health_measure(
    request: MeasureRequest = MeasureRequest(),
    authorization: Optional[str] = Header(default=None),
) -> dict:
    require_auth(authorization)
    request_id = uuid4().hex
    _MEASURE_REQUESTS[request_id] = {
        "id": request_id,
        "status": "pending",
        "source": request.source,
        "created_at": now().isoformat(),
        "finished_at": None,
    }
    # Limpia peticiones antiguas para que no crezca sin control.
    cutoff = now() - timedelta(hours=1)
    for key, item in list(_MEASURE_REQUESTS.items()):
        created = _parse_location_datetime(item.get("created_at"))
        if created is not None and created < cutoff:
            _MEASURE_REQUESTS.pop(key, None)
    return _MEASURE_REQUESTS[request_id]


@app.get("/v1/health/measure/pending")
def pending_health_measure(authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    for item in sorted(_MEASURE_REQUESTS.values(), key=lambda entry: entry["created_at"]):
        if item.get("status") == "pending":
            return item
    return {"id": None, "status": "idle"}


@app.get("/v1/health/measure/{request_id}")
def health_measure_status(
    request_id: str, authorization: Optional[str] = Header(default=None)
) -> dict:
    require_auth(authorization)
    item = _MEASURE_REQUESTS.get(request_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Medición no encontrada")
    return item


@app.post("/v1/health/measure/{request_id}/done")
def finish_health_measure(
    request_id: str,
    success: bool = True,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    require_auth(authorization)
    item = _MEASURE_REQUESTS.get(request_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Medición no encontrada")
    item["status"] = "done" if success else "failed"
    item["finished_at"] = now().isoformat()
    return item


def resolve_alert_location(alert: EmergencyAlertCreate) -> EmergencyAlertCreate:
    """KAN-207: todo aviso sale con ubicacion (GPS reciente, ultima conocida o domicilio)."""
    if alert.latitude is not None and alert.longitude is not None:
        return alert
    recent = recent_device_location()
    if recent is not None:
        recent_recorded = recent.get("recorded_at")
        recent_is_fresh = (
            recent_recorded is not None
            and now() - recent_recorded <= LOCATION_ANSWER_FRESH_AGE
        )
        return alert.model_copy(update={
            "latitude": recent["latitude"], "longitude": recent["longitude"],
            "location_accuracy_meters": recent["accuracy_meters"],
            "location_source": "gps" if recent_is_fresh else "last_known",
            "location_recorded_at": recent_recorded,
        })
    # KAN-204: si el movil no ha mandado GPS, el aviso no puede salir sin ubicacion.
    # Se usa el domicilio del paciente como ultima posicion conocida.
    profile = repository.get_patient_profile()
    home = profile.home_address if profile is not None else None
    if home is not None and home.latitude is not None and home.longitude is not None:
        return alert.model_copy(update={
            "latitude": home.latitude, "longitude": home.longitude,
            "location_accuracy_meters": None,
            "location_source": "last_known", "location_recorded_at": now(),
        })
    return alert


@app.post("/v1/emergency-alerts", response_model=EmergencyAlert, status_code=201)
def create_emergency_alert(request: EmergencyAlertSubmission, authorization: Optional[str] = Header(default=None)) -> EmergencyAlert:
    actor = require_auth(authorization)
    if not request.explicit_help_request:
        raise HTTPException(status_code=422, detail="An explicit help request is required")
    contacts = enabled_alert_contacts()
    if not contacts:
        raise HTTPException(status_code=409, detail="No family WhatsApp contact is configured")
    deduplication_key = f"{actor}:{request.kind}"
    previous = repository.last_emergency_at.get(deduplication_key)
    if previous and previous > now() - EMERGENCY_ALERT_COOLDOWN:
        raise HTTPException(status_code=409, detail="A similar alert was already created recently")
    repository.last_emergency_at[deduplication_key] = now()
    alert_request = EmergencyAlertCreate.model_validate(request.model_dump(exclude={
        "evidence_image_base64", "evidence_mime_type", "evidence_captured_at",
    }))
    alert_request = resolve_alert_location(alert_request)
    image, photo_status = decode_recent_evidence_fields(
        request.evidence_image_base64, request.evidence_mime_type, request.evidence_captured_at,
    )
    draft = EmergencyAlert(id=uuid4(), created_at=now(), delivery_status="pending", **alert_request.model_dump())
    deliveries, failures = send_alert_to_contacts(contacts, alert_request, image=image)
    if not deliveries:
        delivery_status, message_id = "failed", None
        draft = draft.model_copy(update={"delivery_status": delivery_status})
        repository.save_emergency_alert(draft)
        raise HTTPException(status_code=502, detail="The family alert could not be delivered")
    message_id = next((delivery.message_id for _, delivery in deliveries if delivery.message_id), None)
    delivery_status = "sent" if message_id else "test_mode"
    if image is not None:
        statuses = [delivery.photo_status for _, delivery in deliveries]
        photo_status = "sent" if "sent" in statuses else statuses[0]
    alert = draft.model_copy(update={"delivery_status": delivery_status, "provider_message_id": message_id})
    repository.save_emergency_alert(alert)
    if image is not None:
        repository.save_alert_image(alert.id, image)
    repository.add_event(EventCreate(
        kind="help_request" if request.kind == "episode" else "location",
        summary=request.spoken_message, source="glasses", severity="urgent",
        latitude=alert_request.latitude, longitude=alert_request.longitude,
        metadata={"alert_id": str(alert.id), "delivery_status": delivery_status,
                  "photo_delivery_status": photo_status,
                  "has_photo": image is not None,
                  "location_included": alert_request.latitude is not None and alert_request.longitude is not None,
                  "location_approximate": alert_request.latitude is not None and (
                      alert_request.location_accuracy_meters is None
                      or alert_request.location_accuracy_meters > LOCATION_APPROXIMATE_METERS),
                  "location_accuracy_meters": alert_request.location_accuracy_meters,
                  "location_source": alert_request.location_source,
                  "location_recorded_at": (alert_request.location_recorded_at.isoformat()
                                           if alert_request.location_recorded_at else None),
                  "recipients_attempted": len(contacts), "recipients_delivered": len(deliveries),
                  "recipient_roles": ",".join(contact.role for contact, _ in deliveries),
                  "recipient_channels": ",".join(sorted({contact.preferred_channel for contact, _ in deliveries})),
                  "recipient_share_scopes": ",".join(sorted({contact.emergency_share_scope for contact, _ in deliveries})),
                  "patient_home_address": ((repository.get_patient_profile().home_address.label()
                                            if repository.get_patient_profile() else "")),
                  "recipient_failures": len(failures)},
    ))
    return alert


@app.get("/v1/emergency-alerts/{alert_id}/image", response_class=Response)
def get_emergency_alert_image(alert_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    """KAN-151: imagen capturada en el aviso, para verla en la seccion Memoria."""
    require_auth(authorization)
    if repository.emergency_alerts.get(alert_id) is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    image = repository.load_alert_image(alert_id)
    if image is None:
        raise HTTPException(status_code=404, detail="This alert has no image")
    return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "no-store, private"})


class VoiceIntentResult(BaseModel):
    matched: bool
    transcript: str
    alert_status: Optional[str] = None
    acoustic: Optional[dict] = None


def gemini_transcribe_audio(data: bytes, mime_type: str) -> Optional[str]:
    """KAN-251: transcripcion de notas de voz con Gemini (el servidor no tiene clave de OpenAI)."""
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    model = os.getenv("AURA_TRANSCRIBE_GEMINI_MODEL", "gemini-flash-lite-latest")
    payload = json.dumps({
        "contents": [{"role": "user", "parts": [
            {"text": (
                "Transcribe literalmente este audio en español o gallego. "
                "Devuelve solo el texto dicho, sin comentarios ni etiquetas."
            )},
            {"inline_data": {"mime_type": mime_type, "data": base64.b64encode(data).decode("ascii")}},
        ]}],
        "generationConfig": {"maxOutputTokens": 300, "temperature": 0.0},
    }).encode("utf-8")
    request = urllib.request.Request(
        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}",
        data=payload, method="POST", headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=45) as response:
        result = json.loads(response.read())
    parts = ((result.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
    text = "".join(str(part.get("text", "")) for part in parts).strip()
    return text or None


def transcribe_audio(data: bytes, filename: str = "command.wav") -> Optional[str]:
    """Transcribe un audio corto: primero Gemini y, si hay clave, OpenAI Whisper."""
    audio_type = "audio/ogg" if filename.lower().endswith((".ogg", ".opus")) else "audio/wav"
    try:
        gemini_text = gemini_transcribe_audio(data, audio_type)
    except Exception as error:  # noqa: BLE001 - sin cuota o sin red se cae a OpenAI
        logging.getLogger("aura.audio").warning("Gemini transcribe fallo: %s", error)
        gemini_text = None
    if gemini_text:
        return gemini_text
    api_key = os.getenv("AURA_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return None
    boundary = "----faro" + uuid4().hex
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        )

    add_field("model", os.getenv("AURA_TRANSCRIBE_MODEL", "whisper-1"))
    add_field("language", os.getenv("AURA_TRANSCRIBE_LANGUAGE", "es"))
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {audio_type}\r\n\r\n".encode()
    )
    parts.append(data)
    parts.append(b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    request = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=b"".join(parts),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8")).get("text")


@app.post("/v1/voice/intent", response_model=VoiceIntentResult)
async def voice_intent(
    audio: Annotated[UploadFile, File()],
    peak: Annotated[float, Form()] = 0.0,
    loud_ms: Annotated[float, Form()] = 0.0,
    authorization: Optional[str] = Header(default=None),
) -> VoiceIntentResult:
    """Recibe audio de las gafas, lo transcribe y avisa si el paciente se ha perdido."""
    require_auth(authorization)
    data = await audio.read()
    if not data or len(data) > 6_000_000:
        raise HTTPException(status_code=422, detail="Invalid audio clip")
    try:
        transcript = transcribe_audio(data, audio.filename or "command.wav")
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError, OSError):
        transcript = None
    if not transcript:
        return VoiceIntentResult(matched=False, transcript="")
    check_in_answer = interpret_check_in_answer(transcript)
    active_episode = acoustic_listening.active_episode
    if (
        check_in_answer is not None
        and active_episode is not None
        and active_episode.status == "awaiting_response"
    ):
        at = now()
        outcome = acoustic_listening.respond(transcript, at)
        applied = _apply_acoustic_outcome(outcome, at, active_episode.signal)
        return VoiceIntentResult(
            matched=check_in_answer == "help",
            transcript=transcript,
            alert_status=(applied.get("alert") or {}).get("status"),
            acoustic=applied,
        )
    awaiting = None
    for exercise in repository.cognitive_exercises.values():
        if (
            exercise.status == "pending" and exercise.asked_at is not None
            and exercise.patient_answer is None and exercise.asked_at > now() - timedelta(minutes=5)
        ) and (awaiting is None or exercise.asked_at > awaiting.asked_at):
            awaiting = exercise
    if awaiting is not None:
        elapsed = int((now() - awaiting.asked_at).total_seconds()) if awaiting.asked_at else None
        repository.cognitive_exercises[awaiting.id] = awaiting.model_copy(
            update={"patient_answer": transcript, "response_seconds": elapsed}
        )
        repository.save_cognitive_exercises()
        return VoiceIntentResult(matched=False, transcript=transcript)
    matched = is_lost_request(transcript)
    normalized = normalize_text(transcript)
    is_cough = bool(re.search(r"\b(cof+|cough\w*|tos|tose|toseu|tosido|tosida)\b", normalized))
    if not matched and not is_cough and not (peak >= 4000 and loud_ms <= 350):
        return VoiceIntentResult(matched=False, transcript=transcript)
    if matched:
        kind = "lost"
        message = "Faro: o paciente di estar perdido ou desorientado."
        summary = f"Petición de ayuda por voz: {transcript}"
    elif is_cough:
        kind = "episode"
        message = "Faro: detectáronse episodios de tos."
        summary = "Se detectaron episodios de tos"
    else:
        kind = "hazard"
        message = "Faro: posible caída o golpe fuerte detectado."
        summary = "Posible caída o golpe fuerte detectado"
    alert_status = None
    contacts = enabled_alert_contacts()
    if contacts:
        alert = EmergencyAlertCreate(
        kind=kind, spoken_message=message, explicit_help_request=True,
        detected_by="Gafas",
    )
        deliveries, _ = send_alert_to_contacts(contacts, alert)
        alert_status = "sent" if any(delivery.message_id for _, delivery in deliveries) else "test_mode"
    else:
        alert_status = "no_contact"
    repository.add_event(EventCreate(
        kind="help_request" if matched else "hazard",
        summary=summary,
        source="glasses", severity="urgent",
        metadata={"transcript": transcript, "delivery_status": alert_status},
    ))
    return VoiceIntentResult(matched=True, transcript=transcript, alert_status=alert_status)


@app.get("/v1/emergency-alerts", response_model=list[EmergencyAlert])
def list_emergency_alerts(authorization: Optional[str] = Header(default=None)) -> list[EmergencyAlert]:
    require_auth(authorization)
    return sorted(repository.emergency_alerts.values(), key=lambda item: item.created_at, reverse=True)


@app.post("/v1/admin/reset-cooldowns")
def reset_cooldowns(authorization: Optional[str] = Header(default=None)) -> dict:
    """Limpia los anti-repetición en memoria (reconocimiento, revisiones y avisos).

    Pensado para demos/pruebas: permite volver a anunciar a la misma persona sin esperar.
    """
    require_auth(authorization)
    cleared = len(repository.last_outcome)
    repository.last_outcome.clear()
    repository.last_review_created.clear()
    repository.last_emergency_at.clear()
    with _camera_hazard_lock:
        cleared_hazards = len(_camera_hazard_last)
        _camera_hazard_last.clear()
        _CAMERA_HAZARD_HISTORY.clear()
    _CAMERA_LAST_SIGNATURE.update({"signature": None, "at": None})
    return {"status": "ok", "cleared": cleared, "camera_hazards": cleared_hazards}


DEMO_QUESTIONS = (
    ("¿Cómo se llama tu perro?", "Toby"),
    ("¿En qué año naciste?", "1945"),
    ("¿Cómo se llaman tus padres?", "Manuel y Carmen"),
    ("¿Cuántos hijos tienes?", "Tres"),
    ("¿Dónde vivías de joven?", "En Ourense"),
    ("¿Cómo se llama tu hija mayor?", "Ana"),
)

DAILY_GENERIC_QUESTIONS = (
    ("orientation", "¿Qué día de la semana es hoy?"),
    ("orientation", "¿En qué estación del año estamos?"),
    ("recall", "Nombra tres cosas que hayas comido esta semana."),
    ("recall", "¿Qué has hecho esta mañana?"),
    ("naming", "Nombra tres animales que te gusten."),
    ("naming", "Nombra tres colores que veas a tu alrededor."),
    ("movement", "Mueve los brazos despacio durante diez segundos."),
    ("movement", "Da cinco pasos por la habitación con cuidado."),
)
DAILY_GENERIC_COUNT = 3


def _generate_generic_exercises_ai(day: date, count: int) -> list[tuple[str, str, str]]:
    """KAN-131: la IA crea ejercicios genericos del dia; si falla, se usa la rotacion fija."""
    api_key = os.getenv("AURA_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not api_key:
        return []
    try:
        payload = json.dumps({
            "model": os.getenv("AURA_OPENAI_MODEL", "gpt-4.1-mini"),
            "instructions": (
                "Eres Faro, asistente de acompanamiento de personas con problemas de memoria. Crea ejercicios "
                "cognitivos GENERICOS (no personalizados). Devuelve SOLO un JSON array de objetos "
                "{category, question, expected_answer}, sin ningun texto extra. category debe ser una de: "
                "recall, orientation, naming, movement. question breve, en espanol de Espana, para preguntar en "
                "voz alta. expected_answer: respuesta esperada corta."
            ),
            "input": f"Crea exactamente {count} ejercicios variados del dia. Fecha: {day.isoformat()}.",
        }).encode("utf-8")
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses", data=payload, method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.loads(response.read().decode("utf-8"))
        text = _openai_response_text(data) or ""
        start, end = text.find("["), text.rfind("]")
        if start < 0 or end < 0:
            return []
        items = json.loads(text[start:end + 1])
        result: list[tuple[str, str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            category = str(item.get("category") or "").strip()
            question = str(item.get("question") or "").strip()
            answer = str(item.get("expected_answer") or "").strip()
            if category in {"recall", "orientation", "naming", "movement"} and question:
                result.append((category, question, answer))
        return result[:count]
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError, OSError, ValueError):
        return []


def ensure_daily_generic_exercises(reference: Optional[datetime] = None) -> int:
    """KAN-131: crea una sola vez por dia ejercicios genericos proactivos (rotacion por dia)."""
    moment = reference or now()
    zone = family_zone()
    local_moment = moment.astimezone(zone)
    day = local_moment.date()
    already = any(
        exercise.notes == "auto-daily" and exercise.scheduled_at is not None
        and exercise.scheduled_at.astimezone(zone).date() == day
        for exercise in repository.cognitive_exercises.values()
    )
    if already:
        return 0
    created = 0
    ai_items = _generate_generic_exercises_ai(day, DAILY_GENERIC_COUNT)
    for offset in range(DAILY_GENERIC_COUNT):
        if offset < len(ai_items):
            category, question, expected_answer = ai_items[offset]
        else:
            category, question = DAILY_GENERIC_QUESTIONS[(day.toordinal() + offset) % len(DAILY_GENERIC_QUESTIONS)]
            expected_answer = ""
        scheduled = local_moment.replace(hour=10 + offset, minute=30, second=0, microsecond=0)
        exercise = CognitiveExercise(
            id=uuid4(), memory_id=None, category=category, question=question,
            expected_answer=expected_answer, created_at=moment, status="pending", notes="auto-daily",
            scheduled_at=scheduled,
        )
        repository.cognitive_exercises[exercise.id] = exercise
        created += 1
    repository.save_cognitive_exercises()
    return created


@app.post("/v1/admin/seed-demo-history")
def seed_demo_history(days: int = 45, authorization: Optional[str] = Header(default=None)) -> dict:
    """Genera historial de demo (ejercicios cognitivos y avisos) para poblar las estadísticas."""
    require_auth(authorization)
    if days < 7 or days > 120:
        days = 45
    # Limpia datos de demo anteriores para que sea re-ejecutable sin duplicar.
    for demo_id in [item.id for item in repository.cognitive_exercises.values() if item.notes == "demo"]:
        repository.cognitive_exercises.pop(demo_id, None)
    with repository.lock:
        repository.event_db.execute("DELETE FROM events WHERE summary = ?", ("Aviso de ejemplo (historial de demo)",))
        repository.event_db.execute("DELETE FROM events WHERE summary = ?", ("Posible pérdida de memoria (demo)",))
        repository.event_db.commit()
    reference = now()
    exercises_created = 0
    alerts_created = 0
    for offset in range(days, -1, -1):
        day = reference - timedelta(days=offset)
        progress = 1.0 - (offset / max(days, 1))  # 0 = mas antiguo, 1 = hoy
        accuracy = 0.88 - 0.50 * progress  # deterioro: 88% al principio -> 38% ahora
        categories = ("recall", "orientation", "naming", "movement", "movement")
        daily_count = 3 if offset % 2 == 0 else 2
        for index in range(daily_count):
            question, answer = DEMO_QUESTIONS[(offset * 3 + index) % len(DEMO_QUESTIONS)]
            category = categories[(offset + index) % len(categories)]
            seed_value = (offset * 37 + index * 53) % 100
            correct = seed_value < int(accuracy * 100)
            moment = day.replace(hour=10 + index, minute=15, second=0, microsecond=0)
            exercise_id = uuid4()
            repository.cognitive_exercises[exercise_id] = CognitiveExercise(
                id=exercise_id, memory_id=None, category=category, question=question,
                expected_answer=answer, created_at=moment, status="completed", correct=correct,
                answered_at=moment, scheduled_at=moment, asked_at=moment, notes="demo",
                patient_answer=answer if correct else (
                    "No me acuerdo ahora mismo" if progress > 0.55 else "Creo que no me acuerdo"
                ),
                response_seconds=int(5 + 22 * progress + (seed_value % 4)),
            )
            exercises_created += 1
        abandoned_every = 2 if progress > 0.5 else 4
        if offset % abandoned_every == 0:
            abandoned_at = day.replace(hour=18, minute=0, second=0, microsecond=0)
            abandoned_id = uuid4()
            repository.cognitive_exercises[abandoned_id] = CognitiveExercise(
                id=abandoned_id, memory_id=None, category="recall",
                question="¿Qué desayunaste hoy?", expected_answer="(libre)",
                created_at=abandoned_at, status="pending", notes="demo",
                scheduled_at=abandoned_at, asked_at=abandoned_at, abandoned=True,
            )
            exercises_created += 1
        if offset == 0 or (progress > 0.6 and offset % 2 == 0):
            repository.add_event(EventCreate(
                kind="episode", summary="Posible pérdida de memoria (demo)", source="glasses",
                severity="attention", occurred_at=day.replace(hour=19, minute=30),
            ))
            alerts_created += 1
        if offset % 12 == 0:
            repository.add_event(EventCreate(
                kind="hazard", summary="Aviso de ejemplo (historial de demo)", source="glasses",
                severity="attention", occurred_at=day,
            ))
            alerts_created += 1
    repository.save_cognitive_exercises()
    return {"status": "ok", "exercises": exercises_created, "alerts": alerts_created, "days": days}


@app.post("/v1/admin/purge-pending-exercises")
def purge_pending_exercises(
    past_only: bool = True, authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-130: borra ejercicios pendientes no ejecutados (por defecto solo los ya vencidos)."""
    require_auth(authorization)
    reference = now()
    removed_ids: list[str] = []
    for exercise_id, exercise in list(repository.cognitive_exercises.items()):
        if exercise.status != "pending":
            continue
        if past_only and exercise.scheduled_at is not None and exercise.scheduled_at > reference:
            continue
        repository.cognitive_exercises.pop(exercise_id, None)
        removed_ids.append(str(exercise_id))
    if removed_ids:
        repository.save_cognitive_exercises()
        with repository.lock:
            placeholders = ",".join("?" for _ in removed_ids)
            repository.event_db.execute(
                f"DELETE FROM voice_reminders WHERE event_id IN ({placeholders})", removed_ids,
            )
            repository.event_db.commit()
    return {"removed": len(removed_ids), "remaining": len(repository.cognitive_exercises)}


@app.post("/v1/alerts/test")
def test_family_alert(
    followup: bool = False, authorization: Optional[str] = Header(default=None)
) -> dict:
    """Send a test WhatsApp alert to the care network and report the provider result."""
    require_auth(authorization)
    contacts = enabled_alert_contacts()
    if not contacts:
        raise HTTPException(status_code=409, detail="No hay contactos de cuidado con WhatsApp activado")
    message = (
        "Aviso de prueba de Faro da Memoria."
        if followup
        else "Prueba de aviso de Faro da Memoria."
    )
    deliveries, failures = send_alert_to_contacts(contacts, EmergencyAlertCreate(
        kind="hazard", alert_type="Aviso de prueba", spoken_message=message,
        explicit_help_request=False, detected_by="Prueba",
    ))
    return {
        "provider": type(alert_provider).__name__,
        "contacts": len(contacts),
        "delivered": [
            {"name": contact.display_name, "message_id": delivery.message_id,
             "channel": delivery.channel, "template_error": delivery.template_error}
            for contact, delivery in deliveries
        ],
        "failures": failures,
    }


@app.post("/v1/alerts/vitals-followup/test")
def test_vitals_followup(authorization: Optional[str] = Header(default=None)) -> dict:
    """KAN-256: prueba en proceso el mensaje de constantes con foto y ubicacion."""
    require_auth(authorization)
    contacts = enabled_alert_contacts()
    if not contacts:
        raise HTTPException(status_code=409, detail="No hay contactos de cuidado con WhatsApp activado")
    note = health_vitals_note()
    if not note.strip():
        raise HTTPException(status_code=409, detail="No hay constantes del reloj disponibles")
    frame = latest_camera_frame()
    _send_vitals_followup(contacts, note, frame)
    return {
        "provider": type(alert_provider).__name__,
        "contacts": len(contacts),
        "photo_sent": bool(frame),
        "note": note.strip(),
        "detected_by": "Reloj (pulso y oxígeno)",
    }


WHATSAPP_VERIFY_TOKEN = os.getenv("AURA_WHATSAPP_VERIFY_TOKEN", "faro-whatsapp-verify")


WHATSAPP_REPLY_FALLBACK = (
    "Soy Faro, el asistente de la persona que cuidáis. Ahora mismo no puedo consultar el "
    "historial completo; el aviso ya os ha llegado. Podéis preguntarme otra vez en unos minutos."
)
WHATSAPP_NON_TEXT_REPLY = (
    "Soy Faro. De momento solo puedo leer mensajes escritos: contadme con texto qué queréis "
    "saber y os responderé con lo que ha pasado hoy."
)
WHATSAPP_VOICE_FAILED_REPLY = (
    "Soy Faro. He recibido tu nota de voz pero no he podido escucharla bien. "
    "¿Me lo escribes en un mensaje de texto, por favor?"
)


def care_contact_by_phone(phone_digits: str) -> Optional[CareContact]:
    target = phone_digits if phone_digits.startswith("+") else f"+{phone_digits}"
    for contact in repository.care_contacts.values():
        if contact.phone_e164 == target or contact.alternate_phone_e164 == target:
            return contact
    return None


def answer_whatsapp_message(phone_digits: str, text: str) -> None:
    """KAN-251: responde por WhatsApp a las preguntas del familiar que acaba de escribir."""
    contact = care_contact_by_phone(phone_digits)
    if contact is None:
        print(f"WhatsApp inbound ignored from unknown number {phone_digits}", flush=True)
        return
    confirmed = confirm_pending_alerts(contact)
    conversation_id = f"whatsapp:{contact.phone_e164}"
    reply = ""
    try:
        reply = family_answer(text, conversation_id, "es").answer.strip()
    except Exception as error:  # noqa: BLE001 - nunca dejar al familiar sin contestacion
        print(f"WhatsApp family answer failed for {contact.display_name}: {error}", flush=True)
    if not reply:
        reply = WHATSAPP_REPLY_FALLBACK
    if confirmed:
        # KAN-258: contestar al aviso cuenta como confirmacion; se cancela el escalado al 112.
        reply = f"Gracias por confirmar que lo habéis visto. {reply}".strip()
    if not isinstance(alert_provider, MetaWhatsAppProvider):
        print("WhatsApp reply skipped: provider cannot send free text", flush=True)
        return
    try:
        message_id = alert_provider.send_text(contact.phone_e164, reply)
        print(f"WhatsApp reply sent to {contact.display_name}: {message_id}", flush=True)
    except Exception as error:  # noqa: BLE001 - un fallo de envio no debe tumbar el webhook
        print(f"WhatsApp reply failed for {contact.display_name}: {error}", flush=True)


def answer_whatsapp_voice(phone_digits: str, media_id: str, mime_type: str) -> None:
    """KAN-251: transcribe la nota de voz del familiar y la responde como si fuera texto."""
    contact = care_contact_by_phone(phone_digits)
    if contact is None:
        return
    if not isinstance(alert_provider, MetaWhatsAppProvider):
        print("WhatsApp voice skipped: provider cannot download media", flush=True)
        return
    audio = b""
    try:
        audio, mime_type = alert_provider.download_media(media_id)
    except Exception as error:  # noqa: BLE001
        print(f"WhatsApp voice download failed for {contact.display_name}: {error}", flush=True)
    text = ""
    if audio:
        extension = ".ogg" if ("ogg" in mime_type or "opus" in mime_type) else ".wav"
        try:
            text = (transcribe_audio(audio, f"familiar{extension}") or "").strip()
        except Exception as error:  # noqa: BLE001
            print(f"WhatsApp voice transcription failed for {contact.display_name}: {error}", flush=True)
    if not text:
        try:
            alert_provider.send_text(contact.phone_e164, WHATSAPP_VOICE_FAILED_REPLY)
        except Exception as error:  # noqa: BLE001
            print(f"WhatsApp voice fallback failed for {contact.display_name}: {error}", flush=True)
        return
    print(f"WhatsApp voice from {contact.display_name}: {text[:160]}", flush=True)
    answer_whatsapp_message(phone_digits, text)


def answer_whatsapp_non_text(phone_digits: str) -> None:
    contact = care_contact_by_phone(phone_digits)
    if contact is None or not isinstance(alert_provider, MetaWhatsAppProvider):
        return
    try:
        alert_provider.send_text(contact.phone_e164, WHATSAPP_NON_TEXT_REPLY)
        print(f"WhatsApp guidance sent to {contact.display_name}", flush=True)
    except Exception as error:  # noqa: BLE001
        print(f"WhatsApp guidance failed for {contact.display_name}: {error}", flush=True)


@app.get("/v1/whatsapp/webhook", include_in_schema=False)
def whatsapp_webhook_verify(request: Request) -> Response:
    params = request.query_params
    if params.get("hub.mode") == "subscribe" and params.get("hub.verify_token") == WHATSAPP_VERIFY_TOKEN:
        return Response(content=params.get("hub.challenge", ""), media_type="text/plain")
    raise HTTPException(status_code=403, detail="Invalid verify token")


@app.post("/v1/whatsapp/webhook", include_in_schema=False)
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks) -> dict:
    raw = await request.body()
    secret = os.getenv("AURA_WHATSAPP_APP_SECRET", "").strip()
    if secret:
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        received = request.headers.get("x-hub-signature-256", "")
        if not hmac.compare_digest(expected, received):
            raise HTTPException(status_code=403, detail="Invalid webhook signature")
    try:
        payload = json.loads(raw)
    except Exception:
        return {"status": "ignored"}
    for entry in payload.get("entry", []) or []:
        for change in entry.get("changes", []) or []:
            value = change.get("value", {}) or {}
            for status_item in value.get("statuses", []) or []:
                repository.record_whatsapp_status(
                    wamid=str(status_item.get("id", "")),
                    status=str(status_item.get("status", "")),
                    recipient=str(status_item.get("recipient_id", "")),
                    errors=json.dumps(status_item.get("errors", []), ensure_ascii=False),
                )
            for message in value.get("messages", []) or []:
                wamid = str(message.get("id", ""))
                sender = str(message.get("from", ""))
                kind = str(message.get("type", ""))
                if not wamid or not sender:
                    continue
                body = ""
                if kind == "text":
                    body = str((message.get("text") or {}).get("body", ""))
                elif kind == "button":
                    body = str((message.get("button") or {}).get("text", ""))
                elif kind == "interactive":
                    interactive = message.get("interactive") or {}
                    body = str(
                        (interactive.get("button_reply") or {}).get("title")
                        or (interactive.get("list_reply") or {}).get("title")
                        or ""
                    )
                elif kind in ("audio", "voice"):
                    voice = message.get(kind) or {}
                    media_id = str(voice.get("id", ""))
                    if not repository.record_whatsapp_inbound(wamid, sender, "[nota de voz]"):
                        continue
                    if media_id:
                        background_tasks.add_task(
                            answer_whatsapp_voice, sender, media_id,
                            str(voice.get("mime_type") or "audio/ogg"),
                        )
                    else:
                        background_tasks.add_task(answer_whatsapp_non_text, sender)
                    continue
                if not repository.record_whatsapp_inbound(wamid, sender, body):
                    continue
                if body.strip():
                    background_tasks.add_task(answer_whatsapp_message, sender, body)
                else:
                    background_tasks.add_task(answer_whatsapp_non_text, sender)
    return {"status": "ok"}


@app.get("/v1/whatsapp/statuses")
def list_whatsapp_statuses(limit: int = 50, authorization: Optional[str] = Header(default=None)) -> list[dict]:
    require_auth(authorization)
    bounded = min(max(limit, 1), 200)
    rows = repository.event_db.execute(
        "SELECT wamid, status, recipient, errors, updated_at FROM whatsapp_status ORDER BY updated_at DESC LIMIT ?",
        (bounded,),
    ).fetchall()
    return [dict(row) for row in rows]


def refresh_location_session(session: LocationSession) -> LocationSession:
    if session.status == "active" and session.expires_at <= now():
        session = session.model_copy(update={"status": "expired"})
        repository.location_sessions[session.id] = session
        repository.save_location_sessions()
    return session


@app.post("/v1/location-sessions", response_model=LocationSession, status_code=201)
def create_location_session(
    request: LocationSessionCreate,
    authorization: Optional[str] = Header(default=None),
) -> LocationSession:
    require_auth(authorization)
    if not request.explicit_help_request and not request.automatic_hazard:
        raise HTTPException(status_code=422, detail="An explicit help request or confirmed automatic hazard is required")
    for existing in repository.location_sessions.values():
        current = refresh_location_session(existing)
        if current.status == "active":
            return current
    session = LocationSession(
        id=uuid4(), share_token=secrets.token_urlsafe(24), created_at=now(),
        expires_at=now() + timedelta(minutes=request.duration_minutes), status="active",
    )
    repository.location_sessions[session.id] = session
    repository.save_location_sessions()
    repository.add_event(EventCreate(
        kind="location",
        summary=("Seguimiento de ubicación iniciado por una investigación de seguridad"
                 if request.automatic_hazard else "Seguimiento de ubicación iniciado a petición de la persona"),
        source="phone", severity="urgent", metadata={"session_id": str(session.id)},
    ))
    return session


@app.put("/v1/location-sessions/{session_id}/location", response_model=LocationSession)
def update_location_session(
    session_id: UUID,
    point: LocationPoint,
    authorization: Optional[str] = Header(default=None),
) -> LocationSession:
    require_auth(authorization)
    session = repository.location_sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Location session not found")
    session = refresh_location_session(session)
    if session.status != "active":
        raise HTTPException(status_code=409, detail="Location session is no longer active")
    normalized = point.model_copy(update={"recorded_at": point.recorded_at or now()})
    if not prefer_location(normalized, session.last_location):
        return session
    session = session.model_copy(update={"last_location": normalized})
    repository.location_sessions[session.id] = session
    repository.save_location_sessions()
    handle_safe_zone_alert(normalized.latitude, normalized.longitude, normalized.accuracy_meters, source="phone")
    return session


@app.get("/v1/location-sessions/active", response_model=Optional[LocationSession])
def get_active_location_session(authorization: Optional[str] = Header(default=None)) -> Optional[LocationSession]:
    require_auth(authorization)
    active = [refresh_location_session(item) for item in repository.location_sessions.values()]
    return next((item for item in active if item.status == "active"), None)


@app.post("/v1/location-sessions/{session_id}/stop", response_model=LocationSession)
def stop_location_session(
    session_id: UUID,
    authorization: Optional[str] = Header(default=None),
) -> LocationSession:
    require_auth(authorization)
    session = repository.location_sessions.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="Location session not found")
    session = session.model_copy(update={"status": "stopped"})
    repository.location_sessions[session.id] = session
    repository.save_location_sessions()
    return session


SAFE_ZONE_ALERT_DEDUP = timedelta(minutes=15)
SAFE_ZONE_ACCURACY_MARGIN = 50.0


def patient_name_label() -> str:
    profile = repository.get_patient_profile()
    if profile and profile.preferred_name:
        return profile.preferred_name
    return "La persona cuidada"


def safe_zone_evaluation(
    latitude: float, longitude: float, accuracy_meters: Optional[float],
) -> Optional[tuple[str, Optional[SafeZone], float]]:
    zones = [zone for zone in repository.safe_zones.values() if zone.enabled]
    if not zones:
        return None
    margin = max(0.0, min(accuracy_meters or 0.0, SAFE_ZONE_ACCURACY_MARGIN))
    nearest_zone: Optional[SafeZone] = None
    nearest_distance = 0.0
    for zone in zones:
        distance = distance_meters(latitude, longitude, zone.latitude, zone.longitude)
        if distance <= zone.radius_meters + margin:
            return "inside", zone, round(distance, 1)
        if nearest_zone is None or distance < nearest_distance:
            nearest_zone, nearest_distance = zone, distance
    return "outside", nearest_zone, round(nearest_distance, 1)


def handle_safe_zone_alert(
    latitude: float, longitude: float, accuracy_meters: Optional[float], source: str = "phone",
) -> tuple[str, Optional[str]]:
    """Evalua las zonas seguras y, si esta fuera, avisa una vez a la red de cuidados."""
    evaluation = safe_zone_evaluation(latitude, longitude, accuracy_meters)
    if evaluation is None:
        return "no_zones", None
    status, zone, distance = evaluation
    if status == "inside":
        repository.last_auto_alert.pop("safe_zone", None)
        return "inside", None
    previous = repository.last_auto_alert.get("safe_zone")
    if previous and previous > now() - SAFE_ZONE_ALERT_DEDUP:
        return "outside", None
    repository.last_auto_alert["safe_zone"] = now()
    where = f" a {distance:.0f} m de {zone.name}" if zone else ""
    message = (
        f"Faro: {patient_name_label()} puede estar desorientado; "
        f"esta fuera de las zonas seguras{where}."
    )
    contacts = enabled_alert_contacts()
    if contacts:
        deliveries, _ = send_alert_to_contacts(contacts, EmergencyAlertCreate(
            kind="lost", spoken_message=message, explicit_help_request=False,
            detected_by="Móvil",
            latitude=latitude, longitude=longitude,
        ))
        family_alert_status = (
            "sent" if any(delivery.message_id for _, delivery in deliveries)
            else "test_mode" if deliveries else "failed"
        )
    else:
        family_alert_status = "no_contact"
    repository.add_event(EventCreate(
        kind="location", source=source, severity="attention", summary=message,
        latitude=latitude, longitude=longitude,
        metadata={"hazard": "safe_zone", "zone_id": str(zone.id) if zone else "",
                  "distance_meters": distance, "family_alert_status": family_alert_status},
    ))
    return "outside", family_alert_status


@app.post("/v1/safe-zones", response_model=SafeZone, status_code=201)
def create_safe_zone(request: SafeZoneCreate, authorization: Optional[str] = Header(default=None)) -> SafeZone:
    require_auth(authorization)
    zone = SafeZone(id=uuid4(), created_at=now(), **request.model_dump())
    repository.safe_zones[zone.id] = zone
    repository.save_safe_zones()
    return zone


@app.get("/v1/safe-zones", response_model=list[SafeZone])
def list_safe_zones(authorization: Optional[str] = Header(default=None)) -> list[SafeZone]:
    require_auth(authorization)
    return sorted(repository.safe_zones.values(), key=lambda zone: zone.created_at)


@app.patch("/v1/safe-zones/{zone_id}", response_model=SafeZone)
def update_safe_zone(
    zone_id: UUID, request: SafeZoneUpdate, authorization: Optional[str] = Header(default=None),
) -> SafeZone:
    require_auth(authorization)
    zone = repository.safe_zones.get(zone_id)
    if zone is None:
        raise HTTPException(status_code=404, detail="Safe zone not found")
    updated = zone.model_copy(update=request.model_dump(exclude_unset=True))
    repository.safe_zones[zone_id] = updated
    repository.save_safe_zones()
    return updated


@app.delete("/v1/safe-zones/{zone_id}", status_code=204, response_class=Response)
def delete_safe_zone(zone_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    repository.safe_zones.pop(zone_id, None)
    repository.save_safe_zones()
    return Response(status_code=204)


@app.post("/v1/safe-zones/check", response_model=SafeZoneStatus)
def check_safe_zone(request: SafeZoneCheck, authorization: Optional[str] = Header(default=None)) -> SafeZoneStatus:
    require_auth(authorization)
    evaluation = safe_zone_evaluation(request.latitude, request.longitude, request.accuracy_meters)
    if evaluation is None:
        return SafeZoneStatus(status="no_zones", message="Todavia no hay zonas seguras configuradas.")
    status, zone, distance = evaluation
    if status == "inside":
        repository.last_auto_alert.pop("safe_zone", None)
        name = zone.name if zone else "la zona segura"
        return SafeZoneStatus(
            status="inside", zone=zone, distance_meters=distance,
            message=f"Dentro de {name}. Todo en orden.",
        )
    _, family_alert_status = handle_safe_zone_alert(
        request.latitude, request.longitude, request.accuracy_meters, source="phone",
    )
    where = f" (a {distance:.0f} m de {zone.name})" if zone else ""
    return SafeZoneStatus(
        status="outside", zone=zone, distance_meters=distance,
        message=f"Fuera de las zonas seguras{where}. Se avisa a la familia.",
        family_alert_status=family_alert_status,
    )


@app.get("/v1/location-share/{share_token}", response_model=LocationSession)
def shared_location(share_token: str) -> LocationSession:
    session = next((item for item in repository.location_sessions.values() if secrets.compare_digest(item.share_token, share_token)), None)
    if session is None:
        raise HTTPException(status_code=404, detail="Location link is invalid")
    session = refresh_location_session(session)
    if session.status == "expired":
        raise HTTPException(status_code=410, detail="Location link has expired")
    return session


def active_alert_location() -> tuple[Optional[LocationPoint], Optional[str]]:
    candidates = [refresh_location_session(item) for item in repository.location_sessions.values()]
    active = sorted((item for item in candidates if item.status == "active" and item.last_location),
                    key=lambda item: item.last_location.recorded_at or item.created_at, reverse=True)
    if not active:
        return None, None
    session = active[0]
    point = session.last_location
    recorded_at = point.recorded_at or session.created_at
    if recorded_at < now() - LOCATION_MAX_AGE:
        return None, None
    public_base = os.getenv("AURA_PUBLIC_BASE_URL", "https://d2n7ih9kfxbzvd.cloudfront.net").rstrip("/")
    return point, f"{public_base}/track/{session.share_token}"


def decode_recent_evidence_fields(encoded: Optional[str], mime_type: Optional[str],
                                  captured_at: Optional[datetime]) -> tuple[Optional[bytes], str]:
    if not encoded:
        return None, "missing"
    if mime_type != "image/jpeg" or captured_at is None:
        return None, "invalid"
    age = now() - captured_at
    if age < timedelta(seconds=-5) or age > timedelta(seconds=20):
        return None, "expired"
    try:
        image = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        return None, "invalid"
    if not image or len(image) > 5_000_000 or not image.startswith(b"\xff\xd8"):
        return None, "invalid"
    return image, "ready"


def decode_recent_evidence(request: ProtectiveObservationCreate) -> tuple[Optional[bytes], str]:
    return decode_recent_evidence_fields(
        request.evidence_image_base64, request.evidence_mime_type, request.evidence_captured_at,
    )


@app.post("/v1/protective-observations", response_model=ProtectiveObservationDecision)
def record_protective_observation(
    request: ProtectiveObservationCreate,
    authorization: Optional[str] = Header(default=None),
) -> ProtectiveObservationDecision:
    require_auth(authorization)
    observed_at = request.observed_at or now()
    sample = request.model_copy(update={
        "observed_at": observed_at,
        "evidence_image_base64": None,
        "evidence_mime_type": None,
        "evidence_captured_at": None,
    })
    window = repository.protective_observations[request.kind]
    window.append(sample)
    while window and (observed_at - (window[0].observed_at or observed_at)) > timedelta(seconds=45):
        window.popleft()
    reliable = [item for item in window if item.observed and item.confidence >= 0.85]
    if not request.observed:
        window.clear()
        return ProtectiveObservationDecision(action="none", consecutive_observations=0)
    if request.kind == "keys_location" and request.confidence >= 0.9 and request.location_label:
        object_memory = ObjectMemory(
            id=uuid4(), object_name="llaves", place=request.location_label,
            description=request.description, confidence=request.confidence, source="glasses",
            seen_at=observed_at, created_at=now(),
        )
        repository.object_memories[object_memory.id] = object_memory
        repository.save_object_memories()
        repository.add_event(EventCreate(
            kind="object_location", summary=f"Las llaves se vieron en {request.location_label}",
            source="glasses", metadata={"object": "keys", "location": request.location_label,
                                        "confidence": request.confidence},
        ))
        return ProtectiveObservationDecision(
            action="remember", message=f"Recordé que las llaves están en {request.location_label}",
            consecutive_observations=1,
        )
    required = 3 if request.kind in {"cookware_heating", "water_running", "smoke_or_fire", "broken_glass", "dangerous_impact"} else 4
    if len(reliable) < required:
        return ProtectiveObservationDecision(action="none", consecutive_observations=len(reliable))
    previous = repository.last_protective_action.get(request.kind)
    if previous and previous > observed_at - timedelta(minutes=5):
        return ProtectiveObservationDecision(action="none", consecutive_observations=len(reliable))
    repository.last_protective_action[request.kind] = observed_at
    if request.kind == "fridge_open":
        action, message, severity = "remind", "A neveira parece levar un anaco aberta. Queres pechala?", "attention"
    elif request.kind == "door_open":
        action, message, severity = "remind", "La puerta parece quedar abierta. ¿Quieres comprobarla?", "attention"
    elif request.kind == "water_running":
        action, message, severity = "warn", "Parece que el agua sigue corriendo. Vamos a cerrarla con calma.", "urgent"
    elif request.kind == "smoke_or_fire":
        action, message, severity = "warn", "Veo señales de fuego o humo. Vamos a alejarnos con calma y pedir ayuda.", "urgent"
    elif request.kind == "broken_glass":
        action, message, severity = "warn", "Parece que hay cristales rotos. No te acerques; vamos a pedir ayuda.", "urgent"
    elif request.kind == "dangerous_impact":
        action, message, severity = "warn", "Parece que ha ocurrido un golpe fuerte. Quédate en un lugar seguro mientras pedimos ayuda.", "urgent"
    else:
        action, message, severity = "warn", "Parece que algo se ha quedado calentando al fuego. Vamos a apagarlo con calma.", "urgent"
    family_alert_status = None
    photo_delivery_status = None
    location_included = False
    notified_contact = None
    location = None
    tracking_url = None
    if severity == "urgent":
        contacts = enabled_alert_contacts()
        if not contacts:
            family_alert_status = "no_contact"
        else:
            evidence, photo_delivery_status = decode_recent_evidence(request)
            location, tracking_url = active_alert_location()
            location_included = location is not None
            deliveries, _ = send_alert_to_contacts(contacts, EmergencyAlertCreate(
                kind="hazard", spoken_message=request.description, explicit_help_request=False,
                detected_by="Ojo Tapo (micrófono)",
                latitude=location.latitude if location else None,
                longitude=location.longitude if location else None,
                location_accuracy_meters=location.accuracy_meters if location else None,
                location_source=location.source if location else None,
                location_recorded_at=location.recorded_at if location else None,
                tracking_url=tracking_url,
            ), image=evidence)
            notified_contact = ",".join(str(contact.id) for contact, _ in deliveries) or None
            family_alert_status = (
                "sent" if any(delivery.message_id for _, delivery in deliveries)
                else "test_mode" if deliveries else "failed"
            )
            if evidence is not None and deliveries:
                statuses = [delivery.photo_status for _, delivery in deliveries]
                photo_delivery_status = "sent" if "sent" in statuses else statuses[0]
    repository.add_event(EventCreate(
        kind="hazard", summary=request.description, source="glasses", severity=severity,
        latitude=location.latitude if location else None,
        longitude=location.longitude if location else None,
        metadata={"hazard": request.kind, "confidence": request.confidence,
                  "observations": len(reliable), "family_alert_status": family_alert_status,
                  "notified_contact_id": notified_contact, "photo_delivery_status": photo_delivery_status,
                  "location_included": location_included,
                  "location_accuracy_meters": location.accuracy_meters if location else None,
                  "location_source": location.source if location else None,
                  "location_approximate": location is not None and (
                      location.accuracy_meters is None
                      or location.accuracy_meters > LOCATION_APPROXIMATE_METERS)},
    ))
    return ProtectiveObservationDecision(
        action=action, message=message, consecutive_observations=len(reliable),
        family_alert_status=family_alert_status, photo_delivery_status=photo_delivery_status,
        location_included=location_included,
    )


CAMERA_HAZARD_PROMPT = (
    "Analiza la foto SOLO para detectar peligros claros: humo, fuego, cristales rotos, puerta de la casa abierta, "
    "agua corriendo, una persona caída en el suelo o un golpe fuerte. Responde empezando "
    "EXACTAMENTE por 'PELIGRO:' (y el tipo) si lo ves claro, o por 'OK:' si no ves ningún "
    "peligro o la imagen no se distingue bien. Sé muy conservador: si la imagen muestra sobre todo techo, pared, "
    "el encuadre está torcido, es de noche o no se ve completa la escena, responde OK (no concluyente). "
    "Para decir que una puerta está abierta debe verse la puerta entera y el hueco de salida con claridad; "
    "un marco o una esquina no cuentan."
)
CAMERA_HAZARD_COOLDOWN = timedelta(minutes=15)
CAMERA_HAZARD_MAX_PER_HOUR = 3
CAMERA_STATIC_WINDOW = timedelta(minutes=3)
CAMERA_STATIC_THRESHOLD = 5.0
_CAMERA_HAZARD_HISTORY: list[datetime] = []
_CAMERA_LAST_SIGNATURE: dict = {"signature": None, "at": None}


def camera_frame_signature(image: bytes) -> Optional[bytes]:
    """Huella minima de la escena (32x32 en gris) para no reanalizar lo mismo (KAN-186)."""
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(image)) as picture:
            return picture.convert("L").resize((32, 32)).tobytes()
    except Exception:  # noqa: BLE001 - sin Pillow o imagen rara: se analiza normalmente
        return None


def camera_signature_difference(first: bytes, second: bytes) -> float:
    if len(first) != len(second) or not first:
        return 255.0
    return sum(abs(a - b) for a, b in zip(first, second)) / len(first)
CAMERA_HAZARD_SPEECH = {
    "dangerous_impact": (
        "¿Te encuentras bien? Te he visto en el suelo. No te levantes deprisa; "
        "estoy contigo y aviso a la familia para que te ayuden."
    ),
    "smoke_or_fire": (
        "Veo humo o fuego cerca. Aléjate con calma y espera ayuda; "
        "estoy avisando a la familia ahora mismo."
    ),
    "broken_glass": (
        "Veo cristales rotos. No te acerques y no camines descalzo; "
        "aviso a la familia para que lo recojan."
    ),
    "door_open": (
        "He visto la puerta de casa abierta. Si vas a salir, avisa antes y llévate las gafas; "
        "aviso a la familia por si te has marchado."
    ),
    "water_running": (
        "Veo agua corriendo. No pasa nada, no te preocupes; "
        "aviso a la familia para que lo revise."
    ),
}
CAMERA_HAZARD_TYPOLOGY = {
    "dangerous_impact": "caída o golpe",
    "smoke_or_fire": "fuego o humo",
    "broken_glass": "rotura de cristales",
    "door_open": "puerta de casa abierta",
    "water_running": "fuga de agua",
}
CAMERA_SCENE_PROMPT = (
    "Eres el ojo de Faro, la cámara que cuida de una persona mayor en su casa. Describe en UNA "
    "frase corta (máximo 200 caracteres) lo que se ve: cuántas personas hay y qué hacen, "
    "mascotas, muebles u objetos relevantes. Si ves un peligro claro (humo, fuego, cristales "
    "rotos, agua corriendo, una persona caída en el suelo o la puerta de casa abierta) empieza "
    "EXACTAMENTE por 'PELIGRO: <tipo>.' y después la descripción. Si no hay peligro empieza por "
    "'OK:'. No inventes nada que no se vea; si la imagen es confusa responde 'OK: no se distingue bien'."
)
CAMERA_CAPTURE_TTL = timedelta(seconds=120)
_LAST_CAMERA_FRAME: dict[str, Optional[datetime]] = {"at": None}
_camera_hazard_lock = Lock()
_camera_hazard_last: dict[str, datetime] = {}
_camera_eye_lock = Lock()
_camera_eye: dict[str, object] = {
    "image": None, "mime_type": "image/jpeg", "captured_at": None,
    "description": None, "hazard": False, "kind": None, "evidence_key": None,
    "request_id": None,
}
_camera_capture: dict[str, object] = {
    "request_id": None, "requested_at": None, "fulfilled_at": None,
}
_camera_watch_lock = Lock()
_camera_watch: dict[str, object] = {
    "last_request_at": None, "last_request_id": None,
    "last_check_at": None, "last_check_result": None, "last_hazard_at": None,
}


class CameraHazardCheck(BaseModel):
    image_base64: str
    mime_type: str = "image/jpeg"


class CameraFrameUpload(BaseModel):
    image_base64: str
    mime_type: str = "image/jpeg"
    request_id: Optional[str] = Field(default=None, max_length=64)
    reason: str = Field(default="demand", pattern="^(demand|watch)$")
    changed: Optional[bool] = None
    # KAN-228: permite evaluar la deteccion de intrusos sin enviar avisos (pruebas).
    dry_run: bool = False


class CameraCaptureRequest(BaseModel):
    note: str = Field(default="", max_length=120)


def _rekognition_describe(image_b64: str) -> Optional[str]:
    """KAN-247: respaldo de vision con AWS Rekognition cuando Gemini no tiene cuota."""
    try:
        import base64
        import boto3

        client = boto3.client("rekognition", region_name=os.getenv("AWS_REGION", "eu-west-1"))
        response = client.detect_labels(
            Image={"Bytes": base64.b64decode(image_b64)},
            MaxLabels=15,
            MinConfidence=60,
        )
        labels = response.get("Labels") or []
        if not labels:
            return None
        # KAN-247: caida por geometria: una persona tumbada ocupa una caja horizontal.
        person_boxes = []
        for label in labels:
            if str(label.get("Name") or "") != "Person":
                continue
            for instance in label.get("Instances") or []:
                box = instance.get("BoundingBox") or {}
                width = float(box.get("Width") or 0)
                height = float(box.get("Height") or 0)
                top = float(box.get("Top") or 0)
                if width > 0 and height > 0:
                    person_boxes.append((width, height, top))
        if person_boxes:
            width, height, top = max(person_boxes, key=lambda item: item[0] * item[1])
            ratio = width / max(height, 0.001)
            if ratio >= 1.25 or (top >= 0.45 and ratio >= 1.0):
                tags = "Etiquetas de la imagen (AWS Rekognition): " + ", ".join(
                    f"{label.get('Name')} ({float(label.get('Confidence') or 0):.0f}%)"
                    for label in labels[:12]
                )
                return "PELIGRO: posible caída o persona tumbada en el suelo. " + tags
        names = [str(label.get("Name") or "") for label in labels[:12]]
        parts = [
            f"{label.get('Name')} ({float(label.get('Confidence') or 0):.0f}%)"
            for label in labels[:12]
        ]
        tags = "Etiquetas de la imagen (AWS Rekognition): " + ", ".join(parts)
        upper = " ".join(names).upper()
        if any(word in upper for word in ("FIRE", "SMOKE", "FLAME", "BONFIRE", "BBQ", "GRILL", "BARBECUE", "CAMPFIRE")):
            return "PELIGRO: posible fuego o humo. " + tags
        if any(word in upper for word in ("BROKEN GLASS", "SHATTER", "GLASS")):
            return "PELIGRO: posibles cristales rotos. " + tags
        if any(word in upper for word in ("WATER", "SINK", "FAUCET", "TAP", "PUDDLE")):
            return "PELIGRO: posible agua corriendo. " + tags
        if "DOOR" in upper and "OPEN" in upper:
            return "PELIGRO: posible puerta abierta. " + tags
        return "SEGURO: " + tags
    except Exception as error:  # noqa: BLE001 - el respaldo no debe tumbar la camara
        print(f"Rekognition labels failed: {error}", flush=True)
        return None


def describe_camera_image(image_b64: str, mime_type: str, prompt: str) -> str:
    key = os.getenv("GEMINI_API_KEY", "").strip()
    if not key:
        raise RuntimeError("GEMINI_API_KEY is missing")
    primary = os.getenv("AURA_VISION_MODEL", "gemini-3.1-flash-lite")
    models = [primary] + [
        item.strip()
        for item in os.getenv("AURA_VISION_FALLBACKS", "gemini-3-flash-preview").split(",")
        if item.strip() and item.strip() != primary
    ]
    payload = json.dumps({
        "contents": [{"parts": [
            {"text": prompt},
            {"inline_data": {"mime_type": mime_type, "data": image_b64}},
        ]}],
    }).encode("utf-8")
    last_error: Optional[Exception] = None
    for model in models:
        url = (
            "https://generativelanguage.googleapis.com/v1beta/models/"
            f"{model}:generateContent?key={urllib.parse.quote(key)}"
        )
        request = urllib.request.Request(
            url, data=payload, method="POST", headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.load(response)
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as error:
            last_error = error
            continue
        candidates = data.get("candidates") or []
        content = candidates[0].get("content") if candidates else None
        parts = (content or {}).get("parts") or []
        text = "".join(str(part.get("text", "")) for part in parts).strip()
        if text:
            return text
    fallback = _rekognition_describe(image_b64)
    if fallback:
        return fallback
    raise RuntimeError(f"Camera vision failed: {last_error}")


def describe_camera_hazard(image_b64: str, mime_type: str) -> str:
    return describe_camera_image(image_b64, mime_type, CAMERA_HAZARD_PROMPT)


def describe_camera_scene(image_b64: str, mime_type: str) -> str:
    return describe_camera_image(image_b64, mime_type, CAMERA_SCENE_PROMPT)


def camera_scene_description(verdict: str) -> str:
    """Quita el prefijo OK:/PELIGRO: para mostrar solo la descripción al familiar."""
    text = verdict.strip()
    for prefix in ("PELIGRO:", "OK:"):
        if text.upper().startswith(prefix):
            return text[len(prefix):].lstrip(" .:-")
    return text[:400]


def camera_eye_snapshot() -> dict:
    with _camera_eye_lock:
        return dict(_camera_eye)


def camera_eye_store(
    image: bytes, mime_type: str, description: Optional[str], hazard: bool,
    kind: Optional[str], evidence_key: Optional[str], request_id: Optional[str],
) -> None:
    with _camera_eye_lock:
        _camera_eye.update({
            "image": image, "mime_type": mime_type, "captured_at": now(),
            "description": description, "hazard": hazard, "kind": kind,
            "evidence_key": evidence_key, "request_id": request_id,
        })
        if request_id and _camera_capture.get("request_id") == request_id:
            _camera_capture["fulfilled_at"] = now()


def camera_capture_pending() -> Optional[dict]:
    with _camera_eye_lock:
        request_id = _camera_capture.get("request_id")
        requested_at = _camera_capture.get("requested_at")
        if not request_id or _camera_capture.get("fulfilled_at") is not None:
            return None
        if not isinstance(requested_at, datetime) or now() - requested_at > CAMERA_CAPTURE_TTL:
            _camera_capture.update({"request_id": None, "requested_at": None})
            return None
        return {
            "request_id": request_id,
            "requested_at": requested_at,
            "age_seconds": int((now() - requested_at).total_seconds()),
        }


def _iso(value: object) -> Optional[str]:
    return value.isoformat() if isinstance(value, datetime) else None


def camera_watch_snapshot(patrol: Optional[CameraPatrolConfig] = None) -> dict:
    """KAN-208: estado de la vigilancia periodica del ojo (caidas y peligros)."""
    patrol = patrol or load_camera_patrol()
    interval = max(30, patrol.interval_seconds)
    with _camera_watch_lock:
        state = dict(_camera_watch)
    last_request = state.get("last_request_at")
    next_check = (
        last_request + timedelta(seconds=interval)
        if isinstance(last_request, datetime) else None
    )
    return {
        "enabled": patrol.enabled,
        "interval_seconds": interval,
        "last_check_at": _iso(state.get("last_check_at")),
        "next_check_at": _iso(next_check),
        "last_result": state.get("last_check_result"),
        "last_hazard_at": _iso(state.get("last_hazard_at")),
    }


def camera_watch_request(patrol: CameraPatrolConfig) -> Optional[dict]:
    """KAN-208: pide una foto de vigilancia si toca y la vigilancia esta activa.

    La cadencia es la de la patrulla (KAN-186) y el presupuesto no bloquea la
    vigilancia: una caida no puede perderse por quedarse sin creditos. El puente
    solo sube el fotograma al backend cuando la escena cambia, asi que una casa
    quieta no gasta IA.
    """
    if not patrol.enabled:
        return None
    interval = max(30, patrol.interval_seconds)
    current = now()
    with _camera_watch_lock:
        previous = _camera_watch.get("last_request_at")
        if isinstance(previous, datetime) and current - previous < timedelta(seconds=interval):
            return None
        request_id = f"watch-{uuid4().hex}"
        _camera_watch["last_request_at"] = current
        _camera_watch["last_request_id"] = request_id
    return {
        "request_id": request_id,
        "requested_at": current.isoformat(),
        "age_seconds": 0,
        "reason": "watch",
        "note": "vigilancia",
    }


def camera_watch_record(result: dict) -> None:
    """KAN-208: guarda el resultado de la ultima pasada de vigilancia."""
    with _camera_watch_lock:
        _camera_watch["last_check_at"] = now()
        _camera_watch["last_check_result"] = result
        if result.get("hazard"):
            _camera_watch["last_hazard_at"] = now()


def camera_hazard_kind(verdict: str) -> str:
    upper = verdict.upper()
    # KAN-240: la caida manda (KAN-208) pero solo con palabras de caida reales: "suelo" a secas
    # (p. ej. "cristales por el suelo") ya no se confunde con una persona caida.
    if any(word in upper for word in ("CAID", "CAÍD", "GOLPE", "TUMBAD", "DESMAY")):
        return "dangerous_impact"
    if "CRISTAL" in upper or "VIDRIO" in upper:
        return "broken_glass"
    if "FUEGO" in upper or "HUMO" in upper or "INCENDIO" in upper:
        return "smoke_or_fire"
    if "PUERTA" in upper and ("ABIERT" in upper or "ENTREABIERT" in upper):
        return "door_open"
    if "AGUA" in upper and ("CORRIENDO" in upper or "FUGA" in upper or "CHARCO" in upper):
        return "water_running"
    return "dangerous_impact"


def store_camera_evidence(image: bytes, tag: str) -> Optional[str]:
    """KAN-178: guarda la foto del ojo Tapo en S3 (misma nube que el resto de Faro)."""
    bucket = os.getenv("AURA_EVIDENCE_BUCKET", "").strip()
    if not bucket:
        return None
    try:
        import boto3

        client = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-2"))
        moment = datetime.now(timezone.utc)
        key = f"camera/{moment:%Y-%m-%d}/{moment:%H%M%S}-{tag}-{uuid4().hex[:8]}.jpg"
        client.put_object(Bucket=bucket, Key=key, Body=image, ContentType="image/jpeg")
        return key
    except Exception as error:  # noqa: BLE001
        logging.warning("Camera evidence upload failed: %s", error)
        return None


class CameraPatrolConfig(BaseModel):
    enabled: bool = False
    sweep_degrees: int = Field(default=180, ge=30, le=360)
    step_degrees: int = Field(default=30, ge=10, le=90)
    interval_seconds: int = Field(default=300, ge=30, le=3600)
    daily_budget: int = Field(default=500, ge=50, le=5000)
    tilt: float = Field(default=-0.4, ge=-1.0, le=1.0)
    zone: str = Field(default="", max_length=120)
    vertical: bool = False
    vertical_degrees: int = Field(default=60, ge=10, le=120)
    vertical_step_degrees: int = Field(default=30, ge=10, le=90)
    # KAN-186: pausa del analisis cuando no hay nadie en casa o por horario.
    away: bool = False
    quiet_enabled: bool = False
    quiet_start: str = Field(default="23:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_end: str = Field(default="07:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    # KAN-187: sensibilidad acustica que dispara una foto del ojo.
    sensitivity: str = Field(default="medium", pattern="^(low|medium|high)$")


def camera_analysis_paused(patrol: CameraPatrolConfig) -> Optional[str]:
    """KAN-186: motivo por el que no se gasta IA ahora mismo (None si se puede analizar)."""
    if patrol.away:
        return "away"
    if patrol.quiet_enabled:
        try:
            start_hour, start_minute = (int(part) for part in patrol.quiet_start.split(":"))
            end_hour, end_minute = (int(part) for part in patrol.quiet_end.split(":"))
        except (AttributeError, ValueError):
            return None
        current = now().astimezone(family_zone())
        minutes_now = current.hour * 60 + current.minute
        start = start_hour * 60 + start_minute
        end = end_hour * 60 + end_minute
        inside = (start <= minutes_now or minutes_now < end) if start > end else (start <= minutes_now < end)
        if inside:
            return "quiet_hours"
    return None


def load_camera_patrol() -> CameraPatrolConfig:
    row = repository.event_db.execute(
        "SELECT value_json FROM configuration WHERE key='camera_patrol'"
    ).fetchone()
    if not row:
        return CameraPatrolConfig()
    try:
        return CameraPatrolConfig.model_validate(json.loads(row[0]))
    except (TypeError, ValueError):
        return CameraPatrolConfig()


def load_camera_usage() -> tuple[str, int]:
    today = datetime.now(timezone.utc).date().isoformat()
    row = repository.event_db.execute(
        "SELECT value_json FROM configuration WHERE key='camera_usage'"
    ).fetchone()
    if not row:
        return today, 0
    try:
        data = json.loads(row[0])
    except (TypeError, ValueError):
        return today, 0
    if data.get("day") != today:
        return today, 0
    return today, int(data.get("count", 0))


def bump_camera_usage(budget: int) -> tuple[int, bool]:
    today, count = load_camera_usage()
    allowed = count < budget
    if allowed:
        count += 1
        with repository.lock:
            repository.event_db.execute(
                "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('camera_usage', ?)",
                (json.dumps({"day": today, "count": count}),),
            )
            repository.event_db.commit()
    return count, allowed


@app.get("/v1/camera/patrol", response_model=CameraPatrolConfig)
def get_camera_patrol(authorization: Optional[str] = Header(default=None)) -> CameraPatrolConfig:
    require_auth(authorization)
    return load_camera_patrol()


@app.put("/v1/camera/patrol", response_model=CameraPatrolConfig)
def set_camera_patrol(
    request: CameraPatrolConfig, authorization: Optional[str] = Header(default=None),
) -> CameraPatrolConfig:
    require_auth(authorization)
    with repository.lock:
        repository.event_db.execute(
            "INSERT OR REPLACE INTO configuration(key, value_json) VALUES('camera_patrol', ?)",
            (json.dumps(request.model_dump()),),
        )
        repository.event_db.commit()
    return request


@app.get("/v1/camera/usage")
def get_camera_usage(authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    config = load_camera_patrol()
    day, used = load_camera_usage()
    return {
        "day": day, "used": used, "budget": config.daily_budget,
        "remaining": max(0, config.daily_budget - used),
    }


@app.post("/v1/camera-hazard")
def check_camera_hazard(
    request: CameraHazardCheck,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-178: imagen del ojo (cámara Tapo) -> aviso urgente a la familia si hay peligro."""
    require_auth(authorization)
    try:
        image = base64.b64decode(request.image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="Invalid image payload")
    if not image or len(image) > 8 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="Image size out of range")
    mime_type = request.mime_type if request.mime_type.startswith("image/") else "image/jpeg"
    _LAST_CAMERA_FRAME["at"] = now()
    patrol = load_camera_patrol()
    pause_reason = camera_analysis_paused(patrol)
    if pause_reason:
        return {
            "hazard": False,
            "verdict": "Análisis en pausa (nadie en casa o fuera de horario)",
            "family_alert_status": None,
            "evidence_key": None,
            "skipped": pause_reason,
        }
    # KAN-186/KAN-252: si la escena no ha cambiado, no se gasta IA ni se repiten avisos.
    signature = camera_frame_signature(image)
    if signature is not None:
        previous_signature = _CAMERA_LAST_SIGNATURE.get("signature")
        previous_at = _CAMERA_LAST_SIGNATURE.get("at")
        if (
            isinstance(previous_signature, bytes) and previous_at is not None
            and now() - previous_at < CAMERA_STATIC_WINDOW
            and camera_signature_difference(previous_signature, signature) < CAMERA_STATIC_THRESHOLD
        ):
            return {
                "hazard": False,
                "verdict": "Sin cambios en la escena: no se reanaliza",
                "family_alert_status": None,
                "evidence_key": None,
                "skipped": "static",
            }
        _CAMERA_LAST_SIGNATURE.update({"signature": signature, "at": now()})
    _, within_budget = bump_camera_usage(patrol.daily_budget)
    if not within_budget:
        return {
            "hazard": False,
            "verdict": "Análisis pausado: presupuesto diario de IA agotado",
            "family_alert_status": None,
            "evidence_key": None,
            "skipped": "budget",
        }
    verdict = describe_camera_hazard(request.image_base64, mime_type)
    if not verdict.strip().upper().startswith("PELIGRO"):
        evidence_key = store_camera_evidence(image, "ok")
        camera_eye_store(
            image, mime_type, camera_scene_description(verdict), False, None, evidence_key, None,
        )
        return {
            "hazard": False, "verdict": verdict[:400], "family_alert_status": None,
            "evidence_key": evidence_key,
        }
    result = process_camera_hazard(image, verdict)
    camera_eye_store(
        image, mime_type, camera_scene_description(verdict), True,
        result.get("kind"), result.get("evidence_key"), None,
    )
    return result


INTRUDER_WINDOW = timedelta(minutes=10)
INTRUDER_MIN_FRAMES = 3
INTRUDER_COOLDOWN = timedelta(minutes=30)
_intruder_lock = Lock()
_intruder_seen: dict[str, list[datetime]] = {}
_intruder_last_alert: dict[str, datetime] = {}


def evaluate_camera_intruder(
    image: bytes, description: Optional[str], dry_run: bool = False,
) -> dict:
    """KAN-228: avisa si la camara ve de forma repetida a alguien que no esta entre las personas conocidas."""
    # KAN-241: un retrato/cuadro/poster no es un intruso (falso positivo detectado en pruebas).
    lowered = (description or "").lower()
    if any(
        word in lowered
        for word in ("retrato", "enmarcad", "marco", "cuadro", "pintura", "póster", "poster", "estatua", "maniquí", "maniqui")
    ):
        return {"status": "not_live", "alert": False}
    try:
        candidates = face_provider.search(image)
    except NoFaceDetectedError:
        return {"status": "no_face", "alert": False}
    except Exception as error:  # noqa: BLE001
        logging.getLogger("aura.intruder").warning("reconocimiento para intrusos fallido: %s", error)
        return {"status": "error", "alert": False}
    actor = configured_care_circle_id()
    known = next(
        (
            candidate
            for candidate in candidates
            if candidate.confidence >= CONFIDENCE_MINIMUM
            and (candidate.person_id == PATIENT_FACE_ID or candidate.person_id in repository.people)
        ),
        None,
    )
    if known is not None:
        with _intruder_lock:
            _intruder_seen.pop(actor, None)
        person = repository.people.get(known.person_id)
        name = person.display_name if person is not None else "la persona cuidada"
        return {"status": "known", "person": name, "confidence": known.confidence, "alert": False}
    checked = now()
    with _intruder_lock:
        frames = [moment for moment in _intruder_seen.get(actor, []) if checked - moment <= INTRUDER_WINDOW]
        frames.append(checked)
        _intruder_seen[actor] = frames
        previous = _intruder_last_alert.get(actor)
        ready = len(frames) >= INTRUDER_MIN_FRAMES and (
            previous is None or checked - previous > INTRUDER_COOLDOWN
        )
        if ready:
            _intruder_last_alert[actor] = checked
            _intruder_seen[actor] = []
    if not ready:
        return {"status": "unknown", "frames": len(frames), "alert": False}
    if dry_run:
        return {"status": "intruder", "frames": len(frames), "alert": False, "dry_run": True}
    context = (
        "Posible intruso. La cámara ha visto a una persona que no está entre las personas conocidas."
    )
    if description:
        context += f" {description}"
    alert_request = resolve_alert_location(
        EmergencyAlertCreate(
            kind="hazard",
            alert_type="posible intruso",
            spoken_message=(
                "He visto a una persona que no conozco en casa. Aviso a la familia por seguridad."
            ),
            context=context,
            explicit_help_request=False,
            detected_by="Ojo Tapo (cámara)",
        )
    )
    contacts = enabled_alert_contacts()
    status = "no_contact"
    if contacts:
        deliveries, _failures = send_alert_to_contacts(contacts, alert_request, image=image)
        if any(delivery.message_id for _, delivery in deliveries):
            status = "sent"
        elif deliveries:
            status = "test_mode"
        else:
            status = "failed"
    event = repository.add_event(
        EventCreate(
            kind="hazard",
            summary="Posible intruso: persona no reconocida por la cámara",
            source="backend",
            severity="urgent",
            latitude=alert_request.latitude,
            longitude=alert_request.longitude,
            metadata={
                "intruder": True,
                "faces": len(candidates),
                "family_alert_status": status,
            },
        )
    )
    logging.getLogger("aura.intruder").warning(
        "Posible intruso detectado (frames=%s, caras=%s, aviso=%s)", len(frames), len(candidates), status
    )
    return {
        "status": "intruder",
        "frames": len(frames),
        "alert": status == "sent",
        "alert_status": status,
        "event_id": str(event.id),
    }


def process_camera_hazard(image: bytes, verdict: str) -> dict:
    """KAN-178: ante un veredicto PELIGRO ya calculado, avisa a la familia y deja rastro."""
    kind = camera_hazard_kind(verdict)
    evidence_key = store_camera_evidence(image, kind)
    checked_at = now()
    with _camera_hazard_lock:
        previous = _camera_hazard_last.get(kind)
        if previous and checked_at - previous < CAMERA_HAZARD_COOLDOWN:
            return {
                "hazard": True, "kind": kind, "verdict": verdict[:400],
                "family_alert_status": "dedup", "evidence_key": evidence_key,
                "spoken": CAMERA_HAZARD_SPEECH.get(kind, CAMERA_HAZARD_SPEECH["dangerous_impact"]),
            }
        recent_alerts = [
            moment for moment in _CAMERA_HAZARD_HISTORY
            if checked_at - moment < timedelta(hours=1)
        ]
        _CAMERA_HAZARD_HISTORY[:] = recent_alerts
        if len(recent_alerts) >= CAMERA_HAZARD_MAX_PER_HOUR:
            return {
                "hazard": True, "kind": kind, "verdict": verdict[:400],
                "family_alert_status": "rate_limited", "evidence_key": evidence_key,
                "spoken": CAMERA_HAZARD_SPEECH.get(kind, CAMERA_HAZARD_SPEECH["dangerous_impact"]),
            }
        recent_alerts.append(checked_at)
        _camera_hazard_last[kind] = checked_at
    typology = CAMERA_HAZARD_TYPOLOGY.get(kind, "peligro")
    detalle = verdict.strip()
    if detalle.upper().startswith("PELIGRO"):
        detalle = detalle.split(":", 1)[-1].strip() if ":" in detalle else detalle
    # KAN-221: la familia debe saber QUE se ha interpretado y con "posible" delante.
    detection_text = f"La cámara ha visto: {detalle[:200]}"
    interpretation = f"Posible {typology}. {detection_text}"
    message = interpretation
    alert_type = typology
    spoken_text = CAMERA_HAZARD_SPEECH.get(kind, CAMERA_HAZARD_SPEECH["dangerous_impact"])
    contacts = enabled_alert_contacts()
    family_alert_status = "no_contact"
    photo_delivery_status = None
    location = None
    latitude = longitude = accuracy = None
    source = recorded_at = None
    tracking_url = None
    if contacts:
        location, tracking_url = active_alert_location()
        latitude = longitude = accuracy = None
        source = recorded_at = None
        if location is not None:
            latitude, longitude = location.latitude, location.longitude
            accuracy, source, recorded_at = (
                location.accuracy_meters, location.source, location.recorded_at,
            )
        else:
            recent = recent_device_location()
            if recent is not None:
                latitude, longitude = recent["latitude"], recent["longitude"]
                recorded_at = recent["recorded_at"]
                accuracy = recent["accuracy_meters"]
                source = ("gps" if recorded_at is not None
                          and now() - recorded_at <= LOCATION_ANSWER_FRESH_AGE else "last_known")
            else:
                profile = repository.get_patient_profile()
                home = profile.home_address if profile else None
                if home is not None and home.latitude is not None and home.longitude is not None:
                    latitude, longitude = home.latitude, home.longitude
                    source, recorded_at = "last_known", now()
        deliveries, _ = send_alert_to_contacts(
            contacts,
            EmergencyAlertCreate(
                kind="hazard",
                alert_type=alert_type,
                spoken_message=spoken_text,
                context=message,
                explicit_help_request=False,
                detected_by="Ojo Tapo (cámara)",
                latitude=latitude,
                longitude=longitude,
                location_accuracy_meters=accuracy,
                location_source=source,
                location_recorded_at=recorded_at,
                tracking_url=tracking_url,
            ),
            image=image,
        )
        family_alert_status = (
            "sent" if any(delivery.message_id for _, delivery in deliveries)
            else "test_mode" if deliveries else "failed"
        )
        if deliveries:
            statuses = [delivery.photo_status for _, delivery in deliveries]
            photo_delivery_status = "sent" if "sent" in statuses else statuses[0]
    hazard_event = repository.add_event(EventCreate(
        kind="hazard", summary=message, source="backend", severity="urgent",
        latitude=latitude, longitude=longitude,
        metadata={
            "hazard": kind, "camera": "tapo",
            "family_alert_status": family_alert_status,
            "photo_delivery_status": photo_delivery_status,
            "evidence_key": evidence_key,
            "location_included": latitude is not None and longitude is not None,
            "location_source": source,
        },
    ))
    repository.enqueue_voice_reminder(hazard_event.id, spoken_text, kind="hazard")
    if family_alert_status not in ("sent", "test_mode"):
        # KAN-208: si el aviso no salio, la siguiente pasada de vigilancia reintenta.
        with _camera_hazard_lock:
            if _camera_hazard_last.get(kind) == checked_at:
                _camera_hazard_last.pop(kind, None)
    return {
        "hazard": True, "kind": kind, "verdict": verdict[:400],
        "family_alert_status": family_alert_status,
        "photo_delivery_status": photo_delivery_status,
        "spoken": spoken_text,
        "evidence_key": evidence_key,
    }


def camera_eye_name() -> str:
    return (os.getenv("AURA_CAMERA_NAME") or "Ojo (cámara Tapo)").strip() or "Ojo (cámara Tapo)"


@app.post("/v1/camera/frame")
def upload_camera_frame(
    request: CameraFrameUpload,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-178: el puente local sube un fotograma BAJO DEMANDA del ojo y se reconoce aquí."""
    require_auth(authorization)
    try:
        image = base64.b64decode(request.image_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(status_code=422, detail="Invalid image payload")
    if not image or len(image) > 8 * 1024 * 1024:
        raise HTTPException(status_code=422, detail="Image size out of range")
    mime_type = request.mime_type if request.mime_type.startswith("image/") else "image/jpeg"
    is_watch = request.reason == "watch" or str(request.request_id or "").startswith("watch-")
    _LAST_CAMERA_FRAME["at"] = now()
    patrol = load_camera_patrol()
    pause_reason = camera_analysis_paused(patrol)
    capture_requested = bool(request.request_id) and request.request_id == _camera_capture.get("request_id")
    if pause_reason and not capture_requested:
        # KAN-186: nadie en casa o fuera de horario -> solo preview, sin gastar IA.
        evidence_key = store_camera_evidence(image, "preview")
        camera_eye_store(image, mime_type, None, False, None, evidence_key, request.request_id)
        return {
            "ok": True, "captured_at": now().isoformat(), "description": None,
            "hazard": False, "skipped": pause_reason, "evidence_key": evidence_key,
            "reason": "watch" if is_watch else "demand",
        }
    if request.changed is False:
        # KAN-208: escena identica -> se refresca el preview pero no se gasta IA.
        camera_eye_store(image, mime_type, None, False, None, None, request.request_id)
        result = {
            "ok": True, "captured_at": now().isoformat(), "description": None,
            "hazard": False, "skipped": "no_change",
            "reason": "watch" if is_watch else "demand",
        }
        if is_watch:
            camera_watch_record(result)
        return result
    _, within_budget = bump_camera_usage(patrol.daily_budget)
    if not within_budget and not is_watch:
        evidence_key = store_camera_evidence(image, "preview")
        camera_eye_store(
            image, mime_type, None, False, None, evidence_key, request.request_id,
        )
        return {
            "ok": True, "captured_at": now().isoformat(), "description": None,
            "hazard": False, "skipped": "budget", "evidence_key": evidence_key,
            "reason": "demand",
        }
    verdict = describe_camera_scene(request.image_base64, mime_type)
    hazard = verdict.strip().upper().startswith("PELIGRO")
    kind = camera_hazard_kind(verdict) if hazard else None
    result: dict = {}
    evidence_key = None
    if hazard:
        result = process_camera_hazard(image, verdict)
        evidence_key = result.get("evidence_key")
    else:
        evidence_key = store_camera_evidence(image, "preview")
    description = camera_scene_description(verdict)
    camera_eye_store(
        image, mime_type, description, hazard, kind, evidence_key, request.request_id,
    )
    intruder: dict = {"status": "skipped"}
    if not hazard:
        intruder = evaluate_camera_intruder(image, description, request.dry_run)
    payload = {
        "ok": True,
        "captured_at": now().isoformat(),
        "description": description,
        "verdict": verdict[:400],
        "hazard": hazard,
        "kind": kind,
        "evidence_key": evidence_key,
        "family_alert_status": result.get("family_alert_status"),
        "spoken": result.get("spoken"),
        "intruder": intruder,
        "reason": "watch" if is_watch else "demand",
    }
    if is_watch:
        camera_watch_record(payload)
    return payload


@app.get("/v1/camera/status")
def get_camera_eye_status(
    response: Response, authorization: Optional[str] = Header(default=None),
) -> dict:
    require_auth(authorization)
    response.headers["Cache-Control"] = "no-store"
    eye = camera_eye_snapshot()
    last_frame = _LAST_CAMERA_FRAME.get("at")
    patrol = load_camera_patrol()
    day, used = load_camera_usage()
    pending = camera_capture_pending()
    captured_at = eye.get("captured_at")
    return {
        "name": camera_eye_name(),
        "online": last_frame is not None and (now() - last_frame) < timedelta(minutes=5),
        "last_frame_at": captured_at.isoformat() if isinstance(captured_at, datetime) else None,
        "description": eye.get("description"),
        "hazard": bool(eye.get("hazard")),
        "kind": eye.get("kind"),
        "evidence_key": eye.get("evidence_key"),
        "has_preview": eye.get("image") is not None,
        "pending_capture": pending,
        "patrol_enabled": patrol.enabled,
        "watch": camera_watch_snapshot(patrol),
        "budget": {
            "day": day, "used": used, "budget": patrol.daily_budget,
            "remaining": max(0, patrol.daily_budget - used),
        },
    }


@app.get("/v1/camera/preview")
def get_camera_eye_preview(authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    eye = camera_eye_snapshot()
    image = eye.get("image")
    if not image:
        raise HTTPException(status_code=404, detail="Todavía no hay ninguna imagen del ojo")
    mime_type = str(eye.get("mime_type") or "image/jpeg")
    return Response(content=image, media_type=mime_type, headers={"Cache-Control": "no-store"})


@app.post("/v1/camera/capture", status_code=202)
def request_camera_capture(
    request: CameraCaptureRequest,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-178: pide UNA captura del ojo; el puente local la hará y la subirá."""
    require_auth(authorization)
    request_id = uuid4().hex
    with _camera_eye_lock:
        _camera_capture.update({
            "request_id": request_id, "requested_at": now(), "fulfilled_at": None,
        })
    return {
        "request_id": request_id,
        "requested_at": now().isoformat(),
        "status": "pending",
        "note": request.note,
    }


@app.get("/v1/camera/capture")
def take_camera_capture_request(
    authorization: Optional[str] = Header(default=None),
) -> Response:
    """KAN-178/KAN-208: el puente local pregunta si hay una captura pedida o de vigilancia (204 si no)."""
    require_auth(authorization)
    pending = camera_capture_pending()
    if pending is not None:
        return JSONResponse({
            "request_id": pending["request_id"],
            "requested_at": pending["requested_at"].isoformat(),
            "age_seconds": pending["age_seconds"],
            "reason": "demand",
        }, headers={"Cache-Control": "no-store"})
    watch = camera_watch_request(load_camera_patrol())
    if watch is not None:
        return JSONResponse(watch, headers={"Cache-Control": "no-store"})
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/track/{share_token}", response_class=HTMLResponse, include_in_schema=False)
def location_tracking_page(share_token: str) -> HTMLResponse:
    if not share_token or len(share_token) > 100 or not all(char.isalnum() or char in "-_" for char in share_token):
        raise HTTPException(status_code=404, detail="Location link is invalid")
    return HTMLResponse(f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="theme-color" content="#17483a">
<title>Ubicación · Faro Familia</title><style>
body{{margin:0;background:#f5f7f2;color:#19332b;font:16px system-ui;display:grid;min-height:100vh;place-items:center}}
main{{width:min(92%,520px);background:white;border-radius:24px;padding:28px;box-shadow:0 18px 60px #19332b1f}}
h1{{font:500 34px Georgia;margin:5px 0}}.mark{{color:#2d7258;font-weight:700}}#map{{display:block;text-align:center;background:#2d7258;color:white;padding:15px;border-radius:12px;text-decoration:none;margin:22px 0}}
.meta{{color:#64736d}}.dot{{display:inline-block;width:9px;height:9px;border-radius:50%;background:#4fc27b;margin-right:7px}}
</style></head><body><main><span class="mark">Faro Familia</span><h1>Ubicación compartida</h1>
<p><span class="dot"></span><span id="state">Buscando la ubicación más reciente…</span></p><a id="map" hidden>Abrir en Google Maps</a><p id="details" class="meta"></p><p class="meta">Este enlace temporal se actualiza automáticamente y deja de funcionar al finalizar el seguimiento.</p></main>
<script>const token={json.dumps(share_token)},APPROX={int(LOCATION_APPROXIMATE_METERS)};async function update(){{try{{const r=await fetch('/v1/location-share/'+token);if(!r.ok)throw new Error(r.status===410?'El seguimiento ha finalizado':'Ubicación no disponible');const s=await r.json(),p=s.last_location;if(!p){{state.textContent='Esperando la primera ubicación…';return}}state.textContent=s.status==='active'?'Seguimiento activo':'Seguimiento detenido';map.href=`https://maps.google.com/?q=${{p.latitude}},${{p.longitude}}`;map.hidden=false;const mins=p.recorded_at?Math.max(0,Math.round((Date.now()-new Date(p.recorded_at).getTime())/60000)):0;details.textContent=[mins>=10?'Última posición conocida hace '+mins+' min':'',p.accuracy_meters==null?'':'precisión '+(p.accuracy_meters>APPROX?'aproximada':'precisa')+': ±'+Math.round(p.accuracy_meters)+' m'+(p.source?' ('+p.source+')':''),p.battery_percent==null?'':'batería: '+p.battery_percent+'%'].filter(Boolean).join(' · ')}}catch(e){{state.textContent=e.message;map.hidden=true}}}}update();setInterval(update,10000)</script></body></html>""")


@app.post("/v1/events", response_model=Event, status_code=201)
def create_event(request: EventCreate, authorization: Optional[str] = Header(default=None)) -> Event:
    require_auth(authorization)
    event = repository.add_event(request)
    alert_metadata = maybe_send_family_alert(event)
    if alert_metadata:
        repository.update_event_metadata(event.id, alert_metadata)
        event = event.model_copy(update={"metadata": {**event.metadata, **alert_metadata}})
    return event


@app.delete("/v1/events")
def clear_events(authorization: Optional[str] = Header(default=None)) -> dict:
    """Vacía el historial de la pestaña Memoria."""
    require_auth(authorization)
    return {"deleted": repository.clear_events()}


@app.get("/v1/events", response_model=list[Event])
def list_events(
    limit: int = 100,
    kind: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    search: Optional[str] = None,
    authorization: Optional[str] = Header(default=None),
) -> list[Event]:
    require_auth(authorization)
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=422, detail="Limit must be between 1 and 500")
    allowed = {"conversation", "episode", "help_request", "location", "recognition", "caregiver_action", "hazard", "object_location", "routine", "system"}
    if kind is not None and kind not in allowed:
        raise HTTPException(status_code=422, detail="Unknown event kind")
    if search is not None and len(search) > 120:
        raise HTTPException(status_code=422, detail="Search too long")
    return repository.list_events(limit, kind, since, until, search)


@app.get("/v1/conversation-memory/search", response_model=list[ConversationMemoryMatch])
def search_conversation_memory(
    query: str,
    limit: int = 8,
    authorization: Optional[str] = Header(default=None),
) -> list[ConversationMemoryMatch]:
    require_auth(authorization)
    if len(query.strip()) < 2 or len(query) > 500:
        raise HTTPException(status_code=422, detail="Query must contain between 2 and 500 characters")
    if limit < 1 or limit > 20:
        raise HTTPException(status_code=422, detail="Limit must be between 1 and 20")
    return repository.search_conversations(query, limit)


FAMILY_LANGUAGE_FALLBACK = "es"
FAMILY_DAY_LABELS: dict[str, dict] = {
    "es": {
        "empty": "Hoy todavía no hay actividad registrada para el paciente.",
        "header": "Hoy se han registrado {total} acontecimientos.",
        "kinds": {
            "conversation": ("{count} conversación con Faro", "{count} conversaciones con Faro"),
            "recognition": ("{count} reconocimiento de personas", "{count} reconocimientos de personas"),
            "help_request": ("{count} petición de ayuda", "{count} peticiones de ayuda"),
            "hazard": ("{count} aviso preventivo", "{count} avisos preventivos"),
            "episode": ("{count} posible pérdida de memoria", "{count} posibles pérdidas de memoria"),
            "location": ("{count} actualización de ubicación", "{count} actualizaciones de ubicación"),
            "object_location": ("{count} objeto recordado", "{count} objetos recordados"),
            "caregiver_action": ("{count} acción de la familia", "{count} acciones de la familia"),
            "routine": ("{count} rutina", "{count} rutinas"),
            "system": ("{count} aviso del sistema", "{count} avisos del sistema"),
        },
        "recognized": "Se reconoció a {names}.",
        "urgent": "Hay {count} aviso(s) importante(s) que conviene revisar.",
        "closing": "Sin más incidencias destacables.",
        "join": ", ",
        "and": " y ",
    },
    "gl": {
        "empty": "Hoy todavía no hay actividad registrada para el paciente.",
        "header": "Hoy se han registrado {total} acontecimientos.",
        "kinds": {
            "conversation": ("{count} conversación con Faro", "{count} conversaciones con Faro"),
            "recognition": ("{count} reconocimiento de personas", "{count} reconocimientos de personas"),
            "help_request": ("{count} petición de ayuda", "{count} peticiones de ayuda"),
            "hazard": ("{count} aviso preventivo", "{count} avisos preventivos"),
            "episode": ("{count} posible pérdida de memoria", "{count} posibles pérdidas de memoria"),
            "location": ("{count} actualización de ubicación", "{count} actualizaciones de ubicación"),
            "object_location": ("{count} objeto recordado", "{count} objetos recordados"),
            "caregiver_action": ("{count} acción de la familia", "{count} acciones de la familia"),
            "routine": ("{count} rutina", "{count} rutinas"),
            "system": ("{count} aviso del sistema", "{count} avisos del sistema"),
        },
        "recognized": "Se reconoció a {names}.",
        "urgent": "Hay {count} aviso(s) importante(s) que conviene revisar.",
        "closing": "Sin más incidencias destacables.",
        "join": ", ",
        "and": " y ",
    },
    "en": {
        "empty": "There is no activity registered for the patient today yet.",
        "header": "{total} events were registered today.",
        "kinds": {
            "conversation": ("{count} conversation with Faro", "{count} conversations with Faro"),
            "recognition": ("{count} person recognised", "{count} people recognised"),
            "help_request": ("{count} help request", "{count} help requests"),
            "hazard": ("{count} preventive warning", "{count} preventive warnings"),
            "episode": ("{count} possible memory lapse", "{count} possible memory lapses"),
            "location": ("{count} location update", "{count} location updates"),
            "object_location": ("{count} remembered object", "{count} remembered objects"),
            "caregiver_action": ("{count} family action", "{count} family actions"),
            "routine": ("{count} routine", "{count} routines"),
            "system": ("{count} system notice", "{count} system notices"),
        },
        "recognized": "Recognised {names}.",
        "urgent": "There are {count} important notice(s) worth reviewing.",
        "closing": "No other notable incidents.",
        "join": ", ",
        "and": " and ",
    },
}
FAMILY_LANGUAGE_NAMES = {"es": "español", "gl": "gallego", "en": "inglés"}
FAMILY_INTENTS: dict[str, set[str]] = {
    "warnings": {"hazard", "help_request", "episode"},
    "recognitions": {"recognition"},
    "conversations": {"conversation"},
    "location": {"location"},
    "objects": {"object_location"},
    "help": {"help_request"},
    "memory": {"episode"},
}
FAMILY_INTENT_KEYWORDS: dict[str, set[str]] = {
    "warnings": {"aviso", "alerta", "alert", "peligro", "perigo", "riesgo", "urxen", "urgen", "inciden", "warning", "danger"},
    "recognitions": {"reconoc", "recoñec", "quien", "quién", "quen", "vio", "viu", "visita", "persona", "people", "recognis", "recogniz"},
    "conversations": {"convers", "conversa", "habl", "fala", "dijo", "dixo", "conto", "contó", "chat", "talk"},
    "location": {"ubicaci", "localiz", "donde", "dónde", "onde", "location", "gps"},
    "objects": {"objeto", "obxecto", "llave", "chave", "gafas", "perdido", "perdeu", "encontr", "object", "keys"},
    "help": {"ayuda", "axuda", "socorro", "help", "auxilio"},
    "memory": {"memoria", "olvid", "esque", "episodio", "desorient", "memory"},
}
FAMILY_FOCUSED_LABELS: dict[str, dict] = {
    "es": {
        "warnings": ("Hoy hay {count} aviso de seguridad:", "Hoy hay {count} avisos de seguridad:"),
        "recognitions": ("Hoy se reconoció a {count} persona:", "Hoy se reconocieron {count} personas:"),
        "conversations": ("Hoy hay {count} conversación:", "Hoy hay {count} conversaciones:"),
        "location": ("Hoy hay {count} actualización de ubicación:", "Hoy hay {count} actualizaciones de ubicación:"),
        "objects": ("Hoy hay {count} objeto recordado:", "Hoy hay {count} objetos recordados:"),
        "help": ("Hoy hay {count} petición de ayuda:", "Hoy hay {count} peticiones de ayuda:"),
        "memory": ("Hoy hay {count} posible pérdida de memoria:", "Hoy hay {count} posibles pérdidas de memoria:"),
        "none": {
            "warnings": "Hoy no se ha registrado ningún aviso de seguridad.",
            "recognitions": "Hoy no se ha reconocido a nadie.",
            "conversations": "Hoy no hay conversaciones registradas.",
            "location": "Hoy no hay actualizaciones de ubicación.",
            "objects": "Hoy no se ha recordado ningún objeto.",
            "help": "Hoy no ha habido peticiones de ayuda.",
            "memory": "Hoy no se ha registrado ninguna pérdida de memoria.",
        },
        "line": "{time} — {summary}",
    },
    "gl": {
        "warnings": ("Hoy hay {count} aviso de seguridad:", "Hoy hay {count} avisos de seguridad:"),
        "recognitions": ("Hoy se reconoció a {count} persona:", "Hoy se reconocieron {count} personas:"),
        "conversations": ("Hoy hay {count} conversación:", "Hoy hay {count} conversaciones:"),
        "location": ("Hoy hay {count} actualización de ubicación:", "Hoy hay {count} actualizaciones de ubicación:"),
        "objects": ("Hoy hay {count} objeto recordado:", "Hoy hay {count} objetos recordados:"),
        "help": ("Hoy hay {count} petición de ayuda:", "Hoy hay {count} peticiones de ayuda:"),
        "memory": ("Hoy hay {count} posible pérdida de memoria:", "Hoy hay {count} posibles pérdidas de memoria:"),
        "none": {
            "warnings": "Hoy no se ha registrado ningún aviso de seguridad.",
            "recognitions": "Hoy no se ha reconocido a nadie.",
            "conversations": "Hoy no hay conversaciones registradas.",
            "location": "Hoy no hay actualizaciones de ubicación.",
            "objects": "Hoy no se ha recordado ningún objeto.",
            "help": "Hoy no ha habido peticiones de ayuda.",
            "memory": "Hoy no se ha registrado ninguna pérdida de memoria.",
        },
        "line": "{time} — {summary}",
    },
    "en": {
        "warnings": ("There is {count} safety warning today:", "There are {count} safety warnings today:"),
        "recognitions": ("{count} person was recognised today:", "{count} people were recognised today:"),
        "conversations": ("There is {count} conversation today:", "There are {count} conversations today:"),
        "location": ("There is {count} location update today:", "There are {count} location updates today:"),
        "objects": ("There is {count} remembered object today:", "There are {count} remembered objects today:"),
        "help": ("There is {count} help request today:", "There are {count} help requests today:"),
        "memory": ("There is {count} possible memory lapse today:", "There are {count} possible memory lapses today:"),
        "none": {
            "warnings": "No safety warnings have been registered today.",
            "recognitions": "No one has been recognised today.",
            "conversations": "There are no conversations registered today.",
            "location": "There are no location updates today.",
            "objects": "No objects have been remembered today.",
            "help": "There have been no help requests today.",
            "memory": "No memory lapses have been registered today.",
        },
        "line": "{time} — {summary}",
    },
}


def family_zone():
    zone_name = os.getenv("AURA_FAMILY_TIMEZONE", "Europe/Madrid")
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(zone_name)
    except Exception:
        return timezone.utc


def family_language(requested: Optional[str]) -> str:
    if requested in FAMILY_LANGUAGE_NAMES:
        return requested
    default = (os.getenv("AURA_FAMILY_LANGUAGE", FAMILY_LANGUAGE_FALLBACK) or "").lower()
    return default if default in FAMILY_LANGUAGE_NAMES else FAMILY_LANGUAGE_FALLBACK


SPANISH_MONTHS = {
    "enero": 1, "febrero": 2, "marzo": 3, "abril": 4, "mayo": 5, "junio": 6,
    "julio": 7, "agosto": 8, "septiembre": 9, "setembro": 9, "octubre": 10,
    "noviembre": 11, "novembro": 11, "diciembre": 12, "decembro": 12,
}
MONTH_NAMES = {
    "es": ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"],
    "gl": ["xaneiro", "febreiro", "marzo", "abril", "maio", "xuño", "xullo", "agosto", "setembro", "outubro", "novembro", "decembro"],
    "en": ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"],
}


def family_target_date(question: str) -> date:
    """Resolve which local calendar day the question refers to (defaults to today)."""
    today = now().astimezone(family_zone()).date()
    normalized = normalize_memory_text(question)
    if any(word in normalized for word in ("anteayer", "antonte", "antes de onte")):
        return today - timedelta(days=2)
    if any(word in normalized for word in ("ayer", "onte", "yesterday")):
        return today - timedelta(days=1)
    match = re.search(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2,4})", normalized)
    if match:
        day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            pass
    match = re.search(r"(\d{1,2})\s+de\s+([a-z]+)(?:\s+de\s+(\d{4}))?", normalized)
    if match:
        month = SPANISH_MONTHS.get(match.group(2))
        year = int(match.group(3)) if match.group(3) else today.year
        if month:
            try:
                return date(year, month, int(match.group(1)))
            except ValueError:
                pass
    return today


def family_day_label(target: date, language: str) -> str:
    today = now().astimezone(family_zone()).date()
    current, previous = {"es": ("hoy", "ayer"), "gl": ("hoy", "ayer"), "en": ("today", "yesterday")}.get(
        language, ("hoy", "ayer")
    )
    if target == today:
        return current
    if target == today - timedelta(days=1):
        return previous
    months = MONTH_NAMES.get(language, MONTH_NAMES["es"])
    if language == "en":
        return f"on {months[target.month - 1]} {target.day}, {target.year}"
    prefix = "el"
    return f"{prefix} {target.day} de {months[target.month - 1]} de {target.year}"


def localize_day(text: str, day_label: str, language: str) -> str:
    capitalized = day_label[:1].upper() + day_label[1:]
    if language == "en":
        return text.replace("today", day_label)
    return text.replace("Hoy ", capitalized + " ").replace("Hoy", capitalized)


def family_day_window(target: date) -> tuple[datetime, datetime]:
    """UTC window for the requested local calendar day (up to now when it is today)."""
    zone = family_zone()
    start_local = datetime(target.year, target.month, target.day, tzinfo=zone)
    end_local = start_local + timedelta(days=1)
    current = now().astimezone(zone)
    end = min(end_local, current) if target == current.date() else end_local
    return start_local.astimezone(timezone.utc), end.astimezone(timezone.utc)


FAMILY_PERIOD_WORDS: dict[str, tuple[tuple[str, int], ...]] = {
    "es": (("semana", 7), ("mes", 30), ("ultimos dias", 7), ("ultimamente", 7)),
    "gl": (("semana", 7), ("mes", 30), ("ultimos dias", 7), ("ultimamente", 7)),
    "en": (("week", 7), ("month", 30), ("last days", 7), ("lately", 7)),
}
FAMILY_PERIOD_LABELS: dict[str, dict[int, str]] = {
    "es": {7: "esta semana", 30: "este mes"},
    "gl": {7: "esta semana", 30: "este mes"},
    "en": {7: "this week", 30: "this month"},
}
FAMILY_PERIOD_PREVIOUS: dict[str, dict[int, str]] = {
    "es": {7: "la semana pasada", 30: "el mes pasado"},
    "gl": {7: "la semana pasada", 30: "el mes pasado"},
    "en": {7: "last week", 30: "last month"},
}


def family_period(question: str, language: str, target: date) -> Optional[tuple[datetime, datetime, str]]:
    """Ventana para 'esta semana' (lunes–domingo) o 'este mes' (por defecto, un solo día)."""
    normalized = normalize_memory_text(question)
    days = next(
        (value for word, value in FAMILY_PERIOD_WORDS.get(language, FAMILY_PERIOD_WORDS["es"]) if word in normalized),
        None,
    )
    if days is None:
        return None
    previous = any(word in normalized for word in ("pasada", "pasado", "anterior", "last"))
    labels = (FAMILY_PERIOD_PREVIOUS if previous else FAMILY_PERIOD_LABELS).get(language, FAMILY_PERIOD_LABELS["es"])
    if days == 7:
        anchor = target - timedelta(days=7) if previous else target
        monday = anchor - timedelta(days=anchor.weekday())
        start, _ = family_day_window(monday)
        _, end = family_day_window(monday + timedelta(days=6)) if previous else family_day_window(anchor)
        return start, end, labels[7]
    anchor = target - timedelta(days=days) if previous else target
    start, _ = family_day_window(anchor - timedelta(days=days - 1))
    _, end = family_day_window(anchor)
    return start, end, labels[30]


def family_time_label(moment: datetime) -> str:
    return moment.astimezone(family_zone()).strftime("%H:%M")


def family_intent(question: str) -> Optional[str]:
    normalized = normalize_memory_text(question)
    for intent, keywords in FAMILY_INTENT_KEYWORDS.items():
        if any(keyword in normalized for keyword in keywords):
            return intent
    return None


FAMILY_CLOSERS = {
    "no gracias", "nada mas", "muchas gracias", "gracias", "eso es todo", "hasta luego",
    "adios", "adios gracias", "ok gracias", "vale gracias", "perfecto gracias", "ninguna mas",
    "no nada mas", "nada mas gracias", "si gracias",
}
FAMILY_CLOSERS_REPLY = {
    "es": "De nada. Aquí estoy cuando me necesites.",
    "gl": "De nada. Aquí estou cando me necesites.",
    "en": "You're welcome. I'm here whenever you need me.",
}


def family_is_closing(text: str) -> bool:
    normalized = re.sub(r"[^\w\s]", " ", normalize_memory_text(text))
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return normalized in FAMILY_CLOSERS


def family_day_events(start: datetime, end: datetime) -> list[Event]:
    events = repository.list_events(500, None, start, end)
    relevant = [
        event for event in events
        if start <= event.occurred_at <= end
        and not (event.kind == "conversation" and is_transcription_artifact(event.summary))
    ]
    relevant.sort(key=lambda event: event.occurred_at)
    return relevant


def build_family_summary(events: list[Event], language: str, question: str = "", day_label: str = "hoy") -> str:
    labels = FAMILY_DAY_LABELS.get(language, FAMILY_DAY_LABELS[FAMILY_LANGUAGE_FALLBACK])
    focused_labels = FAMILY_FOCUSED_LABELS.get(language, FAMILY_FOCUSED_LABELS[FAMILY_LANGUAGE_FALLBACK])
    intent = family_intent(question)
    if intent:
        kinds = FAMILY_INTENTS[intent]
        focused = [event for event in events if event.kind in kinds]
        if not focused:
            return localize_day(focused_labels["none"][intent], day_label, language)
        header = localize_day(
            focused_labels[intent][0] if len(focused) == 1 else focused_labels[intent][1], day_label, language
        )
        lines = [
            focused_labels["line"].format(time=family_time_label(event.occurred_at), summary=event.summary)
            for event in focused[:12]
        ]
        return header.format(count=len(focused)) + " " + "; ".join(lines)
    if not events:
        return localize_day(labels["empty"], day_label, language)
    counts = Counter(event.kind for event in events)
    parts = [localize_day(labels["header"], day_label, language).format(total=len(events))]
    details = []
    for kind, count in counts.items():
        forms = labels["kinds"].get(kind)
        if not forms:
            continue
        template = forms[0] if count == 1 else forms[1]
        details.append(template.format(count=count))
    if details:
        parts.append(labels["join"].join(details) + ".")
    names: list[str] = []
    for event in events:
        if event.kind != "recognition":
            continue
        name = event.metadata.get("person_name") or event.metadata.get("display_name")
        if isinstance(name, str) and name.strip() and name not in names:
            names.append(name)
    if names:
        joined = labels["and"].join(names) if len(names) > 1 else names[0]
        parts.append(labels["recognized"].format(names=joined))
    urgent = sum(1 for event in events if event.severity in {"attention", "urgent"})
    if urgent:
        parts.append(labels["urgent"].format(count=urgent))
    parts.append(labels["closing"])
    return " ".join(parts)


OBJECT_LOOKUP_LABELS = {
    "es": {
        "found": "Se vio {object} por última vez en {place} ({moment}).",
        "found_no_place": "Se vio {object} por última vez {moment}.",
    },
    "gl": {
        "found": "Se vio {object} por última vez en {place} ({moment}).",
        "found_no_place": "Se vio {object} por última vez {moment}.",
    },
    "en": {
        "found": "{object} was last seen in {place} ({moment}).",
        "found_no_place": "{object} was last seen {moment}.",
    },
}


def object_lookup_answer(question: str, language: str) -> Optional[str]:
    """Respuesta determinista para «¿dónde está X?» cuando la IA no esta disponible."""
    matches = find_object_memories(question, limit=1)
    if not matches:
        return None
    memory = matches[0]
    labels = OBJECT_LOOKUP_LABELS.get(language, OBJECT_LOOKUP_LABELS["es"])
    moment = memory.seen_at.astimezone(family_zone()).strftime("%d/%m/%Y %H:%M")
    object_label = memory.object_name.strip().lower()
    if memory.place:
        return labels["found"].format(object=object_label, place=memory.place, moment=moment)
    return labels["found_no_place"].format(object=object_label, moment=moment)


PEOPLE_LOOKUP_LABELS = {
    "es": {"related": "{name} es tu {relationship}.", "plain": "Es {name}."},
    "gl": {"related": "{name} é a túa {relationship}.", "plain": "É {name}."},
    "en": {"related": "{name} is your {relationship}.", "plain": "It is {name}."},
}
PEOPLE_LOOKUP_STOPWORDS = {
    "como", "como", "cual", "quien", "quién", "donde", "dónde", "llama", "nombre",
    "del", "de", "la", "el", "los", "las", "mi", "mis", "tu", "tus", "su", "sus",
    "que", "qué", "es", "son", "esta", "está", "esta", "conocida", "conocido",
    "persona", "familiar", "sabe", "sabes", "dime", "puedes", "decir", "para",
    "the", "who", "what", "is", "are", "my", "your", "name", "called", "does",
    "quen", "cal", "chamase", "nome", "da", "do", "dos", "das", "meu", "miña",
}


def _normalize_words(text: str) -> list[str]:
    import unicodedata

    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in decomposed if not unicodedata.combining(char))
    return [word for word in plain.replace("?", " ").replace("¿", " ").split() if word]


def people_lookup_answer(question: str, language: str) -> Optional[str]:
    """KAN-206: responde parentescos («¿como se llama mi mujer?») sin depender de la IA."""
    labels = PEOPLE_LOOKUP_LABELS.get(language, PEOPLE_LOOKUP_LABELS["es"])
    question_words = set(_normalize_words(question))
    if not question_words:
        return None
    people = list(repository.people.values())
    by_name = [
        person for person in people
        if _normalize_words(person.display_name) and all(
            word in question_words for word in _normalize_words(person.display_name)
        )
    ]
    if by_name:
        person = sorted(by_name, key=lambda item: len(_normalize_words(item.display_name)))[-1]
        relationship = (person.relationship or "").strip()
        return labels["related"].format(name=person.display_name, relationship=relationship) \
            if relationship else labels["plain"].format(name=person.display_name)
    best: Optional[tuple[int, "Person"]] = None
    for person in people:
        relationship_words = [
            word for word in _normalize_words(person.relationship or "")
            if len(word) > 3 and word not in PEOPLE_LOOKUP_STOPWORDS
        ]
        if not relationship_words or not any(word in question_words for word in relationship_words):
            continue
        score = 3 if set(relationship_words) & question_words and len(relationship_words) == 1 else 2
        if best is None or score > best[0]:
            best = (score, person)
    if best is None:
        return None
    person = best[1]
    relationship = (person.relationship or "").strip()
    return labels["related"].format(name=person.display_name, relationship=relationship) \
        if relationship else labels["plain"].format(name=person.display_name)


FAMILY_ALERT_TOOL = {
    "type": "function",
    "name": "registrar_aviso",
    "description": (
        "Registra un aviso automático por WhatsApp a la red de cuidados cuando el paciente "
        "manifieste algo concreto (por ejemplo dolor, empeoramiento, caída). Úsala SOLO cuando "
        "el familiar pida explícitamente que se le avise ante algo, o confirme con un 'sí' una "
        "propuesta tuya de avisar. Solo define palabras clave que disparan un aviso cuando el "
        "paciente las dice; NO sirve para programar informes, horarios ni tareas recurrentes."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "descripcion": {"type": "string", "description": "Qué se debe avisar, en una frase breve."},
            "palabras_clave": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Palabras que, si aparecen en una frase del paciente, disparan el aviso (p. ej. 'empeora', 'dolor').",
            },
        },
        "required": ["descripcion", "palabras_clave"],
    },
}


FAMILY_CALENDAR_TOOL = {
    "type": "function",
    "name": "crear_recordatorio",
    "description": (
        "Crea un recordatorio en la agenda de Faro, para el paciente o para la familia. Úsala "
        "cuando el familiar pida programar o recordar algo (una pastilla, una cita, una rutina). "
        "Indica el título y la fecha y hora de inicio en ISO 8601; si el familiar no da la hora, "
        "pídesela antes de crear el recordatorio."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "titulo": {"type": "string", "description": "Qué hay que recordar, en una frase breve."},
            "fecha_hora": {"type": "string", "description": "Inicio en ISO 8601, p. ej. 2026-09-20T18:30:00+02:00."},
            "categoria": {
                "type": "string",
                "enum": ["medication", "routine", "appointment", "other"],
                "description": "Tipo de recordatorio.",
            },
            "avisar_minutos_antes": {"type": "integer", "description": "Minutos de antelación del aviso (0-1440)."},
            "para_paciente": {"type": "boolean", "description": "true si es para el paciente; false si es para la familia."},
            "recurrencia": {
                "type": "string",
                "enum": ["ninguna", "diaria", "semanal", "mensual"],
                "description": "Si se repite: una vez (ninguna), diaria, semanal o mensual.",
            },
            "repetir_cada": {"type": "integer", "description": "Cada cuántos días/semanas/meses se repite (por defecto 1)."},
            "repetir_hasta": {"type": "string", "description": "Fecha final de la repetición en formato ISO (YYYY-MM-DD); opcional."},
            "dias_semana": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "Solo si la repetición es semanal: días 0=lunes, 1=martes, …, 6=domingo.",
            },
            "notas": {"type": "string", "description": "Detalle opcional."},
        },
        "required": ["titulo", "fecha_hora"],
    },
}

CALENDAR_CATEGORIES = {"medication", "routine", "appointment", "other"}


def execute_family_tool(name: str, arguments: str) -> dict:
    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"status": "error", "detail": "invalid arguments"}
    if name == "registrar_aviso":
        keywords = args.get("palabras_clave") or []
        description = args.get("descripcion") or ""
        if not isinstance(keywords, list) or not description:
            return {"status": "error", "detail": "missing description or keywords"}
        rule = repository.add_family_alert_rule([str(keyword) for keyword in keywords], str(description))
        return {"status": "ok", "rule_id": rule["id"], "description": rule["description"], "keywords": rule["keywords"]}
    if name == "crear_recordatorio":
        title = str(args.get("titulo") or "").strip()
        raw_start = args.get("fecha_hora")
        if not title or not raw_start:
            return {"status": "error", "detail": "missing title or start date"}
        try:
            start_at = datetime.fromisoformat(str(raw_start))
        except ValueError:
            return {"status": "error", "detail": "invalid start date"}
        if start_at.tzinfo is None:
            start_at = start_at.replace(tzinfo=family_zone())
        category = str(args.get("categoria") or "other")
        if category not in CALENDAR_CATEGORIES:
            category = "other"
        try:
            reminder = int(args.get("avisar_minutos_antes", 15))
        except (TypeError, ValueError):
            reminder = 15
        notes = args.get("notas")
        recurrence_map = {"ninguna": "none", "diaria": "daily", "semanal": "weekly", "mensual": "monthly"}
        recurrence = recurrence_map.get(str(args.get("recurrencia") or "ninguna"), "none")
        try:
            interval = int(args.get("repetir_cada", 1))
        except (TypeError, ValueError):
            interval = 1
        recurrence_until = None
        if args.get("repetir_hasta"):
            try:
                recurrence_until = date.fromisoformat(str(args["repetir_hasta"])[:10])
            except ValueError:
                recurrence_until = None
        weekdays = args.get("dias_semana")
        recurrence_weekdays = None
        if recurrence == "weekly" and isinstance(weekdays, list):
            recurrence_weekdays = sorted({
                int(day) for day in weekdays
                if isinstance(day, (int, float)) and 0 <= int(day) <= 6
            })
        event = CalendarEvent(
            id=uuid4(), created_at=now(), title=title, category=category, start_at=start_at,
            duration_minutes=30, reminder_minutes_before=max(0, min(1440, reminder)),
            notes=(str(notes).strip() or None) if notes else None,
            for_patient=bool(args.get("para_paciente", True)), enabled=True,
            recurrence=recurrence, recurrence_interval=max(1, min(366, interval)),
            recurrence_until=recurrence_until, recurrence_weekdays=recurrence_weekdays,
        )
        repository.calendar_events[event.id] = event
        repository.save_calendar_events()
        return {
            "status": "ok", "event_id": str(event.id), "title": event.title,
            "start_at": event.start_at.isoformat(), "category": event.category,
            "for_patient": event.for_patient,
        }
    return {"status": "error", "detail": "unknown tool"}


def _family_chat_fallback(system: str, user_text: str, language: str) -> Optional[str]:
    """KAN-243: el chat familiar sigue funcionando sin OpenAI (DeepSeek y luego Gemini)."""
    deepseek = os.getenv("DEEPSEEK_API_KEY")
    if deepseek:
        try:
            payload = json.dumps({
                "model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user_text},
                ],
                "max_tokens": 400,
                "temperature": 0.3,
            }).encode("utf-8")
            request = urllib.request.Request(
                os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com").rstrip("/") + "/chat/completions",
                data=payload, method="POST",
                headers={"Authorization": f"Bearer {deepseek}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=40) as response:
                data = json.loads(response.read())
            content = (data["choices"][0]["message"].get("content") or "").strip()
            if content:
                return content
        except Exception as error:  # noqa: BLE001
            logging.getLogger("aura.family").warning("DeepSeek chat fallo: %s", error)
    gemini = os.getenv("GEMINI_API_KEY")
    if gemini:
        try:
            model = os.getenv("AURA_LLM_FALLBACK_MODEL", "gemini-flash-lite-latest")
            payload = json.dumps({
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user_text}]}],
                "generationConfig": {"maxOutputTokens": 400, "temperature": 0.3},
            }).encode("utf-8")
            request = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini}",
                data=payload, method="POST", headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=40) as response:
                data = json.loads(response.read())
            parts = data["candidates"][0]["content"].get("parts") or []
            content = "".join(str(part.get("text") or "") for part in parts).strip()
            if content:
                return content
        except Exception as error:  # noqa: BLE001
            logging.getLogger("aura.family").warning("Gemini chat fallo: %s", error)
    return None


def openai_family_answer(
    question: str, events: list[Event], language: str, day_label: str = "hoy",
    history: Optional[list[dict[str, str]]] = None,
) -> Optional[str]:
    api_key = os.getenv("AURA_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    profile = repository.get_patient_profile()
    patient_name = profile.preferred_name if profile and profile.preferred_name else "el paciente"
    lines: list[str] = []
    for event in events:
        speaker = event.metadata.get("speaker")
        speaker_label = f" [{speaker}]" if speaker else ""
        moment = event.occurred_at.astimezone(family_zone()).strftime("%H:%M")
        lines.append(f"- {moment} · {event.kind}{speaker_label}: {event.summary}")
    context = "\n".join(lines) if lines else "(sin eventos registrados en ese día)"
    object_lines: list[str] = []
    for memory in sorted(repository.object_memories.values(), key=lambda item: item.seen_at, reverse=True)[:8]:
        moment = memory.seen_at.astimezone(family_zone()).strftime("%d/%m %H:%M")
        where = f" en {memory.place}" if memory.place else ""
        object_lines.append(f"- {memory.object_name}{where} ({moment})")
    if object_lines:
        context += "\n\nObjetos recordados recientemente:\n" + "\n".join(object_lines)
    agenda_items: list[str] = []
    reference = now()
    for calendar_event in sorted(repository.calendar_events.values(), key=lambda item: item.start_at):
        if not calendar_event.enabled or calendar_event.start_at < reference - timedelta(days=1):
            continue
        momento = calendar_event.start_at.astimezone(family_zone()).strftime("%d/%m %H:%M")
        destino = "paciente" if calendar_event.for_patient else "familia"
        agenda_items.append(f"- {momento} · {calendar_event.title} ({calendar_event.category}, {destino})")
    if agenda_items:
        context += "\n\nAgenda próxima:\n" + "\n".join(agenda_items[:15])
    people_lines = [
        f"- {person.display_name} ({person.relationship})"
        for person in sorted(repository.people.values(), key=lambda item: item.display_name.lower())
    ]
    if people_lines:
        context += "\n\nPersonas conocidas (que Faro reconoce):\n" + "\n".join(people_lines)
    memory_lines = [
        f"- {memory.summary}"
        for memory in sorted(
            repository.memories.values(), key=lambda item: item.created_at, reverse=True
        )[:25]
    ]
    if memory_lines:
        context += "\n\nDatos y recuerdos que ha contado la persona:\n" + "\n".join(memory_lines)
    care_lines = [
        f"- {contact.display_name} ({'familiar' if contact.role == 'family' else 'cuidador'})"
        for contact in sorted(repository.care_contacts.values(), key=lambda item: item.priority)
    ]
    if care_lines:
        context += "\n\nRed de cuidados (familiares y cuidadores):\n" + "\n".join(care_lines)
    profile_lines: list[str] = []
    if profile is not None:
        try:
            home = profile.home_address
            if home is not None:
                profile_lines.append(f"- Domicilio habitual: {home.label()}")
        except Exception:  # noqa: BLE001
            pass
    try:
        location, _tracking = active_alert_location()
    except Exception:  # noqa: BLE001
        location = None
    if location is not None:
        profile_lines.append(
            f"- Última ubicación conocida: {location.latitude:.5f}, {location.longitude:.5f}"
        )
    else:
        # KAN-205: aunque no haya un aviso activo, Faro conoce la ultima posicion del movil.
        stored_location = stored_device_location()
        if stored_location is not None:
            moment = stored_location.get("recorded_at")
            age_note = ""
            if moment is not None:
                minutes = max(1, int((now() - moment).total_seconds() // 60))
                age_note = f" (hace {minutes_label(minutes)})"
            profile_lines.append(
                f"- Última ubicación del móvil: {float(stored_location['latitude']):.5f}, "
                f"{float(stored_location['longitude']):.5f}{age_note}"
            )
    if profile_lines:
        context += "\n\nDatos del paciente:\n" + "\n".join(profile_lines)
    transcript = "\n".join(
        f"{'Familiar' if turn.get('role') == 'user' else 'Faro'}: {turn.get('content', '')}"
        for turn in (history or [])
    )
    today = now().astimezone(family_zone()).strftime("%d/%m/%Y")
    contacts = [contact.display_name for contact in enabled_alert_contacts()]
    contacts_label = ", ".join(contacts) if contacts else "sin contactos configurados todavía"
    instructions = (
        f"Eres Faro, el asistente conversacional de Faro da Memoria para familiares y cuidadores "
        f"de {patient_name}. Hoy es {today}. Responde SIEMPRE en "
        f"{FAMILY_LANGUAGE_NAMES.get(language, 'español')}, con tono cercano, claro y breve "
        "(máximo 5 frases).\n\n"
        "Tu ámbito es EXCLUSIVAMENTE el cuidado de "
        f"{patient_name} a través de Faro: su día, sus eventos, los avisos y la red de cuidados. "
        "Puedes ser cercano y natural, pero NO debes realizar tareas ajenas a ese ámbito (chistes, "
        "conocimiento general, redacciones, traducciones, cálculos, etc.); si te lo piden, declina "
        "con amabilidad y ofrece ayuda sobre el paciente.\n\n"
        "Tus capacidades reales son:\n"
        "1) Consultar y explicar el registro de eventos del paciente (abajo tienes los eventos "
        f"del día consultado: {day_label}).\n"
        f"2) Registrar avisos automáticos por WhatsApp a la red de cuidados ({contacts_label}) "
        "ante palabras clave concretas, usando la herramienta registrar_aviso.\n"
        "3) Programar recordatorios en la agenda de Faro (del paciente o de la familia) con la "
        "herramienta crear_recordatorio, usando la fecha y hora que indique el familiar.\n"
        "4) Informar de las personas conocidas del paciente y de la red de cuidados (familiares y "
        "cuidadores) con sus nombres, usando «Personas conocidas» y «Red de cuidados».\n\n"
        "Reglas que debes cumplir siempre:\n"
        "- Quien te escribe es SIEMPRE un familiar o cuidador, nunca el paciente. Si dice «dónde "
        "estoy» o «qué me pasa», entiende que pregunta por el paciente y responde en tercera "
        "persona («Leonardo está…»), sin dirigirte a él como si estuvieras hablando con él.\n"
        "- No repitas el resumen del día salvo que te pregunten por el día o por los eventos. Si "
        "el mensaje es un saludo, una despedida, un agradecimiento o charla, responde con "
        "naturalidad y brevedad SIN enumerar eventos ni repetir resúmenes anteriores.\n"
        "- Si el familiar se despide, agradece o da por terminada la conversación, responde "
        "brevemente y añade la etiqueta [FIN] al final (y solo en ese caso).\n"
        "- No inventes funciones: NO existen informes periódicos o diarios, resúmenes programados "
        "ni envíos a demanda. Si te lo piden, dilo con naturalidad y ofrece solo lo que sí puedes "
        "hacer.\n"
        "- Para crear un recordatorio necesitas TODOS estos campos: título, fecha y hora, categoría "
        "(medicación/rutina/cita/otra), con cuántos minutos de antelación avisar, si es para el "
        "paciente o para la familia y si se repite (una vez, diaria, semanal —indicando los días— o "
        "mensual, «cada N» y hasta qué fecha). Si falta alguno, pregúntalo (de uno en uno, sin "
        "interrogar); si no te dan la antelación, propón 15 minutos y confírmalo. Cuando tengas "
        "todo, llama a crear_recordatorio y resume los datos para confirmar.\n"
        "- Si preguntan por la agenda o los próximos recordatorios, responde con «Agenda próxima»; "
        "si no aparece nada, dilo con claridad.\n"
        "- No inventes datos del paciente: usa solo los eventos y datos proporcionados; si algo no "
        "aparece, dilo con claridad.\n"
        "- Si preguntan por un objeto (llaves, mando, gafas...), usa «Objetos recordados "
        "recientemente» y responde con el lugar y el momento en que se vio por última vez; si no "
        "aparece, dilo con claridad.\n"
        "- Si preguntan por los nombres de las personas conocidas, familiares o cuidadores, "
        "respóndelos usando «Personas conocidas» y «Red de cuidados»; no digas que no lo sabes si "
        "aparecen ahí.\n"
        "- Si preguntan quién eres, preséntate como Faro, el asistente de Faro da Memoria.\n"
        "- Si preguntan dónde está el paciente o dónde están, responde con el domicilio o la "
        "última ubicación de «Datos del paciente».\n"
        "- No des consejos médicos ni alarmes sin motivo.\n"
        "- Sé coherente con los mensajes anteriores de esta conversación y no te repitas.\n"
        "- Si el familiar pide que se le avise ante algo concreto (o confirma con un 'sí' una "
        "propuesta tuya de avisar), llama a la herramienta registrar_aviso con una descripción "
        "breve y las palabras clave, y confírmale que el aviso queda activo por WhatsApp.\n\n"
        "Registro de eventos del paciente:\n"
        f"{context}"
    )
    user_text = f"Mensaje del familiar: {question}"
    if transcript:
        user_text = f"Conversación previa:\n{transcript}\n\n{user_text}"
    if not api_key:
        # KAN-243: sin OpenAI se responde con DeepSeek/Gemini usando el mismo contexto.
        return _family_chat_fallback(instructions, user_text, language)
    input_items: list[dict] = [{"role": "user", "content": [{"type": "input_text", "text": user_text}]}]
    text_answer: Optional[str] = None
    for _ in range(3):
        payload = json.dumps({
            "model": os.getenv("AURA_OPENAI_MODEL", "gpt-4.1-mini"),
            "instructions": instructions,
            "input": input_items,
            "tools": [FAMILY_ALERT_TOOL, FAMILY_CALENDAR_TOOL],
            "temperature": 0.2,
            "max_output_tokens": 500,
        }).encode("utf-8")
        request = urllib.request.Request(
            "https://api.openai.com/v1/responses",
            data=payload,
            method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            body = json.loads(response.read())
        function_calls = []
        for item in body.get("output", []):
            if not isinstance(item, dict):
                continue
            if item.get("type") == "function_call":
                function_calls.append(item)
            for content in item.get("content", []) or []:
                if isinstance(content, dict) and content.get("type") == "output_text":
                    text = content.get("text")
                    if isinstance(text, str) and text.strip():
                        text_answer = text.strip()
        if not function_calls:
            return text_answer
        for call in function_calls:
            result = execute_family_tool(str(call.get("name", "")), str(call.get("arguments", "{}")))
            input_items.append({
                "type": "function_call", "name": call.get("name"),
                "arguments": call.get("arguments"), "call_id": call.get("call_id"),
            })
            input_items.append({
                "type": "function_call_output", "call_id": call.get("call_id"),
                "output": json.dumps(result, ensure_ascii=False),
            })
    return text_answer


def family_answer(question: str, conversation_id: str, language_hint: Optional[str] = None) -> FamilyAnswer:
    """Motor unico de respuestas a la familia (portal y WhatsApp)."""
    question = question.strip()
    if len(question) < 2:
        raise HTTPException(status_code=422, detail="Question is too short")
    history = repository.family_messages(conversation_id, limit=10)
    repository.add_family_message(conversation_id, "user", question)
    language = family_language(language_hint)
    target = family_target_date(question)
    period = family_period(question, language, target)
    if period is not None:
        start, end, day_label = period
    else:
        day_label = family_day_label(target, language)
        start, end = family_day_window(target)
    if family_is_closing(question):
        answer = FAMILY_CLOSERS_REPLY.get(language, FAMILY_CLOSERS_REPLY["es"])
        repository.add_family_message(conversation_id, "assistant", answer)
        return FamilyAnswer(
            answer=answer, language=language, generated_by="summary",
            window_start=start, window_end=end, conversation_id=conversation_id,
            end_conversation=True, sources=[],
        )
    events = family_day_events(start, end)
    generated_by = "summary"
    answer: Optional[str] = None
    try:
        answer = openai_family_answer(question, events, language, day_label, history)
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError, OSError):
        answer = None
    end_conversation = False
    if answer:
        if "[FIN]" in answer:
            answer = answer.replace("[FIN]", "").strip()
            end_conversation = True
        if not answer:
            answer = FAMILY_CLOSERS_REPLY.get(language, FAMILY_CLOSERS_REPLY["es"])
        generated_by = "openai"
    else:
        answer = (
            object_lookup_answer(question, language)
            or people_lookup_answer(question, language)
            or build_family_summary(events, language, question, day_label)
        )
    repository.add_family_message(conversation_id, "assistant", answer)
    sources = [
        FamilyAnswerSource(
            event_id=event.id,
            kind=event.kind,
            summary=event.summary,
            occurred_at=event.occurred_at,
            speaker=(str(event.metadata["speaker"]) if event.metadata.get("speaker") else None),
        )
        for event in events[-10:]
    ]
    return FamilyAnswer(
        answer=answer, language=language, generated_by=generated_by,
        window_start=start, window_end=end, conversation_id=conversation_id,
        end_conversation=end_conversation, sources=sources,
    )


@app.post("/v1/family/ask", response_model=FamilyAnswer)
def ask_family_question(
    request: FamilyQuestion, authorization: Optional[str] = Header(default=None),
) -> FamilyAnswer:
    require_auth(authorization)
    return family_answer(request.question, request.conversation_id or uuid4().hex, request.language)


class FamilySpeechRequest(BaseModel):
    text: str = Field(min_length=1, max_length=600)
    language: Optional[str] = None


_family_speech_cache: dict[str, bytes] = {}


def elevenlabs_speech(text: str) -> Optional[bytes]:
    """Voz de Faro via ElevenLabs (Flash v2.5). None si no hay clave configurada."""
    key = os.getenv("ELEVENLABS_API_KEY", "").strip()
    if not key:
        return None
    voice = os.getenv("ELEVENLABS_VOICE_ID", "QtPMrakdgePQIUwOX7Ut").strip()
    model = os.getenv("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5").strip()
    payload = json.dumps({"text": text, "model_id": model}, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_22050_32",
        data=payload,
        method="POST",
        headers={"xi-api-key": key, "Content-Type": "application/json", "Accept": "audio/mpeg"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.read()


@app.post("/v1/family/speech")
def family_speech(
    request: FamilySpeechRequest, authorization: Optional[str] = Header(default=None),
) -> Response:
    """Lee en voz alta (voz de Faro) una respuesta del chat familiar."""
    require_auth(authorization)
    text = request.text.strip()
    if not text:
        raise HTTPException(status_code=422, detail="Text is empty")
    cached = _family_speech_cache.get(text)
    if cached is None:
        try:
            cached = elevenlabs_speech(text)
        except Exception as error:  # red, cuota… el cliente cae a su voz local
            logging.warning("ElevenLabs family speech failed: %s", error)
            cached = None
        if cached is None:
            raise HTTPException(status_code=502, detail="Speech synthesis unavailable")
        if len(_family_speech_cache) > 64:
            _family_speech_cache.clear()
        _family_speech_cache[text] = cached
    return Response(content=cached, media_type="audio/mpeg")


@app.post("/v1/auth/session", response_model=SessionTokenResponse, status_code=201)
def create_session_token(
    request: SessionTokenRequest, authorization: Optional[str] = Header(default=None),
) -> SessionTokenResponse:
    """Emite una sesion firmada por usuario y circulo familiar (sustituye al token de desarrollo)."""
    care_circle_id = require_bootstrap_auth(authorization)
    if request.care_circle_id and request.care_circle_id != care_circle_id:
        raise HTTPException(status_code=403, detail="Care circle mismatch")
    token, expires_in = issue_session_token(
        care_circle_id, request.role, request.subject.strip(), request.ttl_seconds,
    )
    return SessionTokenResponse(
        token=token, expires_in=expires_in, care_circle_id=care_circle_id,
    )


@app.post("/v1/pairing-invites", response_model=PairingInvite, status_code=201)
def create_pairing_invite(request: PairingInviteCreate, authorization: Optional[str] = Header(default=None)) -> PairingInvite:
    actor = require_auth(authorization)
    code = secrets.token_hex(4).upper()
    invite = PairingInvite(code=code, role=request.role, expires_at=now() + timedelta(minutes=10))
    with repository.lock:
        repository.event_db.execute(
            "INSERT INTO pairing_invites(code_hash, role, care_circle_id, expires_at) VALUES (?, ?, ?, ?)",
            (credential_hash(code), invite.role, actor, invite.expires_at.isoformat()),
        )
        repository.event_db.commit()
    return invite


@app.post("/v1/pairing/claim", response_model=PairingResult)
def claim_pairing(request: PairingClaim) -> PairingResult:
    code_hash = credential_hash(request.code.upper())
    claimed_at = now()
    with repository.lock:
        invite = repository.event_db.execute(
            "SELECT role, care_circle_id, expires_at FROM pairing_invites "
            "WHERE code_hash=? AND consumed_at IS NULL", (code_hash,),
        ).fetchone()
        if invite is None or datetime.fromisoformat(invite["expires_at"]) < claimed_at:
            raise HTTPException(status_code=404, detail="Pairing code is invalid or expired")
        consumed = repository.event_db.execute(
            "UPDATE pairing_invites SET consumed_at=? WHERE code_hash=? AND consumed_at IS NULL",
            (claimed_at.isoformat(), code_hash),
        )
        if consumed.rowcount != 1:
            repository.event_db.rollback()
            raise HTTPException(status_code=404, detail="Pairing code is invalid or expired")
        device_credential = secrets.token_urlsafe(32)
        repository.event_db.execute(
            "INSERT INTO device_credentials(id, token_hash, care_circle_id, role, created_at) VALUES (?, ?, ?, ?, ?)",
            (str(uuid4()), credential_hash(device_credential), invite["care_circle_id"], invite["role"], claimed_at.isoformat()),
        )
        repository.event_db.commit()
    return PairingResult(
        care_circle_id=invite["care_circle_id"], role=invite["role"], linked=True,
        device_credential=device_credential,
    )


@app.put("/v1/devices/video-consent", response_model=DeviceInventory)
def update_video_consent(request: VideoConsentUpdate, authorization: Optional[str] = Header(default=None)) -> DeviceInventory:
    """KAN-75 Fase 2: consentimiento configurable para video en directo (con auditoria)."""
    require_auth(authorization)
    repository.set_video_consent(request.granted)
    repository.add_event(EventCreate(
        kind="caregiver_action",
        summary=("Consentimiento de video en directo " + ("activado" if request.granted else "retirado")
                 + (f": {request.notes}" if request.notes else "")),
        source="portal",
        severity="info",
        metadata={"action": "video_consent", "granted": request.granted},
    ))
    return repository.device_inventory()


LIVE_VIEW_FRAME_MAX_BYTES = 4 * 1024 * 1024


def _live_view_or_404(view_id: UUID) -> LiveViewRequest:
    view = repository.live_views.get(view_id)
    if view is None:
        raise HTTPException(status_code=404, detail="Live view request not found")
    return view


def _live_view_image_extension(content_type: str, data: bytes) -> str:
    """KAN-209: solo imagenes reales; el fotograma se sirve con su MIME correcto."""
    declared = (content_type or "").split(";")[0].strip().lower()
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    raise HTTPException(status_code=415, detail="Frame must be a JPEG or PNG image")


def _check_live_view_device_source(view_source: str, device_source: Optional[str]) -> None:
    if not device_source:
        return
    if device_source not in ("glasses", "phone") or device_source != view_source:
        raise HTTPException(status_code=403, detail="Device source does not match the request")


@app.get("/v1/live-views", response_model=list[LiveViewRequest])
def list_live_views(
    source: Optional[str] = None,
    status: Optional[str] = None,
    authorization: Optional[str] = Header(default=None),
    x_faro_device_source: Optional[str] = Header(default=None, alias="X-Faro-Device-Source"),
) -> list[LiveViewRequest]:
    """KAN-209: el portal ve todas; las apps filtran por su fuente y estado para atenderlas."""
    require_auth_or_device(authorization)
    if x_faro_device_source and source and x_faro_device_source != source:
        raise HTTPException(status_code=403, detail="Device source does not match the filter")
    if source is not None and source not in ("glasses", "phone"):
        raise HTTPException(status_code=422, detail="source must be glasses or phone")
    if status is not None and status not in ("pending", "active", "completed", "cancelled", "denied"):
        raise HTTPException(status_code=422, detail="invalid status")
    views = [
        view for view in repository.live_views.values()
        if (source is None or view.source == source) and (status is None or view.status == status)
    ]
    return sorted(views, key=lambda item: item.created_at, reverse=True)


@app.get("/v1/live-views/{view_id}", response_model=LiveViewRequest)
def get_live_view(view_id: UUID, authorization: Optional[str] = Header(default=None)) -> LiveViewRequest:
    require_auth_or_device(authorization)
    return _live_view_or_404(view_id)


@app.post("/v1/live-views", response_model=LiveViewRequest, status_code=201)
def create_live_view(request: LiveViewRequestCreate, authorization: Optional[str] = Header(default=None)) -> LiveViewRequest:
    """KAN-75 Fase 2: solicitud de transmision en directo; requiere consentimiento activo."""
    require_auth(authorization)
    if not repository.video_consent():
        raise HTTPException(status_code=409, detail="Video consent is not granted")
    moment = now()
    view = LiveViewRequest(
        id=uuid4(), source=request.source, requester="portal", reason=request.reason,
        status="pending", created_at=moment, updated_at=moment,
    )
    repository.live_views[view.id] = view
    repository.save_live_views()
    repository.add_event(EventCreate(
        kind="caregiver_action",
        summary=f"Solicitud de transmision en directo ({request.source})",
        source="portal",
        severity="info",
        metadata={"action": "live_view_request", "source": request.source, "status": "pending"},
    ))
    return view


@app.post("/v1/live-views/{view_id}/frame", response_model=LiveViewFrameAck, status_code=202)
async def upload_live_view_frame(
    view_id: UUID,
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_faro_device_source: Optional[str] = Header(default=None, alias="X-Faro-Device-Source"),
) -> LiveViewFrameAck:
    """KAN-209: la app envia el ultimo fotograma; el portal lo consulta en GET /frame."""
    require_auth_or_device(authorization)
    view = _live_view_or_404(view_id)
    _check_live_view_device_source(view.source, x_faro_device_source)
    if view.status in ("completed", "cancelled", "denied"):
        raise HTTPException(status_code=409, detail="Live view request is closed")
    data = await request.body()
    if not data:
        raise HTTPException(status_code=422, detail="Frame is empty")
    if len(data) > LIVE_VIEW_FRAME_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Frame is too large")
    extension = _live_view_image_extension(request.headers.get("content-type", ""), data)
    moment = now()
    repository.save_live_view_frame(view.id, data, extension)
    became_active = view.status == "pending"
    updated = view.model_copy(update={
        "status": "active" if became_active else view.status,
        "frame_count": view.frame_count + 1,
        "last_frame_at": moment,
        "updated_at": moment,
    })
    repository.live_views[view.id] = updated
    repository.save_live_views()
    if became_active:
        repository.add_event(EventCreate(
            kind="caregiver_action",
            summary=f"Transmision en directo ({view.source}): active",
            source=view.source,
            severity="info",
            metadata={
                "action": "live_view_status", "source": view.source, "status": "active",
                "trigger": "first_frame",
            },
        ))
    return LiveViewFrameAck(
        id=updated.id, status=updated.status, frame_count=updated.frame_count,
        received_bytes=len(data), last_frame_at=moment,
    )


@app.get("/v1/live-views/{view_id}/frame")
def get_live_view_frame(view_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    """KAN-209: ultimo fotograma para el visor del portal (nunca se cachea)."""
    require_auth(authorization)
    _live_view_or_404(view_id)
    frame = repository.load_live_view_frame(view_id)
    if frame is None:
        raise HTTPException(status_code=404, detail="No frame received yet")
    data, mime_type = frame
    return Response(content=data, media_type=mime_type, headers={"Cache-Control": "no-store, private"})


@app.post("/v1/live-views/{view_id}/status", response_model=LiveViewRequest)
def update_live_view_status(
    view_id: UUID, request: LiveViewStatusUpdate,
    authorization: Optional[str] = Header(default=None),
    x_faro_device_source: Optional[str] = Header(default=None, alias="X-Faro-Device-Source"),
) -> LiveViewRequest:
    """KAN-75 Fase 2: transiciones auditadas de la solicitud (activa/terminada/cancelada/denegada)."""
    require_auth_or_device(authorization)
    view = _live_view_or_404(view_id)
    _check_live_view_device_source(view.source, x_faro_device_source)
    updated = view.model_copy(update={"status": request.status, "updated_at": now()})
    repository.live_views[view.id] = updated
    repository.save_live_views()
    if request.status in ("completed", "cancelled", "denied"):
        repository.clear_live_view_frame(view.id)
    repository.add_event(EventCreate(
        kind="caregiver_action",
        summary=f"Transmision en directo ({view.source}): {request.status}",
        source="portal",
        severity="info",
        metadata={"action": "live_view_status", "source": view.source, "status": request.status},
    ))
    return updated


def _help_protocol_contact(contact: CareContact) -> HelpProtocolContact:
    return HelpProtocolContact(
        display_name=contact.display_name,
        role=contact.role,
        phone_e164=contact.phone_e164,
        alternate_phone_e164=contact.alternate_phone_e164,
        spelled_name=", ".join(list(contact.display_name.upper())),
    )


@app.get("/v1/help-protocol", response_model=HelpProtocol)
def help_protocol(authorization: Optional[str] = Header(default=None)) -> HelpProtocol:
    """KAN-73: datos minimos y frases para que el paciente pida ayuda a un tercero."""
    require_auth(authorization)
    profile = repository.get_patient_profile()
    patient_name = profile.preferred_name if profile else ""
    location_label = profile.home_address.label() if profile else ""
    contacts = [contact for contact in repository.care_contacts.values() if contact.alerts_enabled]
    contacts.sort(key=lambda item: item.priority)
    primary = contacts[0] if contacts else None
    alternate = contacts[1] if len(contacts) > 1 else None
    if primary is None:
        return HelpProtocol(
            patient_name=patient_name,
            location_label=location_label,
            guidance="Todavía no hay un familiar o cuidador de referencia en la red de cuidados.",
            updated_at=now(),
        )
    where_gl = location_label or "la dirección de mi ficha"
    where_es = location_label or "la dirección de mi ficha"
    return HelpProtocol(
        patient_name=patient_name,
        location_label=location_label,
        phrase_gl=(
            f"Hola, tengo problemas de memoria y necesito ayuda. ¿Puedes llamar a "
            f"{primary.display_name} ({primary.role}) ao {primary.phone_e164}? Estou en {where_gl}."
        ),
        phrase_es=(
            f"Hola, tengo problemas de memoria y necesito ayuda. ¿Puedes llamar a "
            f"{primary.display_name} ({primary.role}) al {primary.phone_e164}? Estoy en {where_es}."
        ),
        contact=_help_protocol_contact(primary),
        alternate=(_help_protocol_contact(alternate) if alternate else None),
        guidance=(
            "Repite la frase con calma. Si no entienden el nombre, deletréalo letra a letra "
            "usando 'nombre deletreado'."
        ),
        updated_at=now(),
    )


@app.get("/v1/devices", response_model=DeviceInventory)
def list_devices(authorization: Optional[str] = Header(default=None)) -> DeviceInventory:
    """KAN-75 Fase 1: inventario de dispositivos autorizados y actividad reciente por canal."""
    require_auth(authorization)
    return repository.device_inventory()


class SourceHeartbeat(BaseModel):
    source: str = Field(pattern="^(glasses|phone|portal|backend)$")
    battery_percent: Optional[int] = Field(default=None, ge=0, le=100)


@app.post("/v1/devices/heartbeat")
def device_heartbeat(
    request: SourceHeartbeat, authorization: Optional[str] = Header(default=None)
) -> dict:
    """KAN-247: latido ligero (y bateria) para el estado del portal y de Faro Movil."""
    require_auth_or_device(authorization)
    remember_source_heartbeat(request.source, battery=request.battery_percent)
    return {
        "success": True,
        "source": request.source,
        "battery_percent": request.battery_percent,
        "at": now().isoformat(),
    }


@app.get("/v1/devices/summary")
def devices_summary(authorization: Optional[str] = Header(default=None)) -> dict:
    """KAN-247: resumen de dispositivos para Faro Movil (credencial de dispositivo valida)."""
    require_auth_or_device(authorization)
    inventory = repository.device_inventory()
    vitals = stored_health_vitals()
    camera = inventory.cameras[0] if inventory.cameras else None
    measured = vitals.get("measured_at") if vitals else None
    age = int(max(0.0, (now() - measured).total_seconds() // 60)) if measured else None
    # KAN-185: ultima posicion del movil (las gafas van con el paciente).
    stored = stored_device_location()
    last_location = None
    if stored is not None:
        recorded = stored.get("recorded_at")
        last_location = {
            "latitude": stored.get("latitude"),
            "longitude": stored.get("longitude"),
            "accuracy_meters": stored.get("accuracy_meters"),
            "recorded_at": recorded.isoformat() if recorded is not None else None,
            "age_minutes": (
                int(max(0.0, (now() - recorded).total_seconds() // 60))
                if recorded is not None else None
            ),
        }
    return {
        "sources": [source.model_dump(mode="json") for source in inventory.sources],
        "camera": camera.model_dump(mode="json") if camera else None,
        "last_location": last_location,
        "watch": {
            "available": bool(vitals),
            "heart_rate_bpm": (vitals or {}).get("heart_rate_bpm"),
            "oxygen_percent": (vitals or {}).get("oxygen_percent"),
            "age_minutes": age,
        },
        "trackers": [tracker.model_dump(mode="json") for tracker in repository.list_trackers()],
    }


@app.put("/v1/devices/sources/{source}/settings", response_model=DeviceInventory)
def update_device_source_settings(
    source: str, request: DeviceSettingsUpdate, authorization: Optional[str] = Header(default=None),
) -> DeviceInventory:
    """KAN-180: permisos por dispositivo (microfono, camara, ubicacion y seguimiento)."""
    require_auth(authorization)
    if source not in DEVICE_SOURCE_DEFAULTS:
        raise HTTPException(status_code=422, detail="Unknown device source")
    repository.set_device_settings(source, request)
    repository.add_event(EventCreate(
        kind="caregiver_action",
        summary=f"Permisos de {DEVICE_LABELS.get(source, source)} actualizados",
        source="portal",
        severity="info",
        metadata={"action": "device_settings", "device": source, **request.model_dump()},
    ))
    return repository.device_inventory()


@app.post("/v1/devices/{device_id}/revoke", response_model=DeviceInventory)
def revoke_device_credential(
    device_id: str, authorization: Optional[str] = Header(default=None),
) -> DeviceInventory:
    """KAN-180: revoca un acceso autorizado del circulo de cuidado."""
    require_auth(authorization)
    if not repository.revoke_device_credential(device_id):
        raise HTTPException(status_code=404, detail="Device credential not found or already revoked")
    repository.add_event(EventCreate(
        kind="caregiver_action", summary="Acceso de dispositivo revocado",
        source="portal", severity="info",
        metadata={"action": "revoke_device", "device_id": device_id},
    ))
    return repository.device_inventory()


@app.post("/v1/devices/connection-test", response_model=DeviceConnectionTest)
def test_device_connection(
    request: DeviceConnectionTestRequest, authorization: Optional[str] = Header(default=None),
) -> DeviceConnectionTest:
    """KAN-180: prueba de conexion con evidencia real (ultima actividad o ultima imagen)."""
    require_auth(authorization)
    try:
        return repository.device_connection_test(request.device)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@app.get("/v1/trackers", response_model=list[Tracker])
def list_trackers(authorization: Optional[str] = Header(default=None)) -> list[Tracker]:
    """KAN-165: rastreadores vinculados (llaves, cartera...) y su ultimo estado conocido."""
    require_auth_or_device(authorization)
    return repository.list_trackers()


class TrackerScanResult(BaseModel):
    found: bool
    rssi: Optional[int] = None
    device_name: Optional[str] = Field(default=None, max_length=60)


class TrackerScan(BaseModel):
    id: str
    tracker_id: UUID
    tracker_name: str
    status: str = "pending"
    requested_at: datetime
    answered_at: Optional[datetime] = None
    rssi: Optional[int] = None
    requested_by: str = "portal"


# KAN-259: peticiones de escaneo bajo demanda del llavero. Son efimeras (90 s), por eso
# viven en memoria y no en la base de datos.
_tracker_scans: dict[str, TrackerScan] = {}
_tracker_scans_lock = Lock()
TRACKER_SCAN_TTL_SECONDS = 90


def _prune_tracker_scans() -> None:
    now = datetime.now(timezone.utc)
    with _tracker_scans_lock:
        expired = [
            scan_id
            for scan_id, scan in _tracker_scans.items()
            if (now - scan.requested_at).total_seconds() > TRACKER_SCAN_TTL_SECONDS
        ]
        for scan_id in expired:
            scan = _tracker_scans.pop(scan_id, None)
            if scan is not None and scan.status == "pending":
                scan.status = "expired"


@app.post("/v1/trackers/{tracker_id}/scan", response_model=TrackerScan, status_code=202)
def start_tracker_scan(
    tracker_id: UUID, authorization: Optional[str] = Header(default=None),
) -> TrackerScan:
    """El portal pide una comprobacion AHORA del llavero (escaneo BLE bajo demanda)."""
    require_auth(authorization)
    _prune_tracker_scans()
    tracker = next((t for t in repository.list_trackers() if t.id == tracker_id), None)
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    scan = TrackerScan(
        id=uuid4().hex,
        tracker_id=tracker.id,
        tracker_name=tracker.name,
        status="pending",
        requested_at=datetime.now(timezone.utc),
    )
    with _tracker_scans_lock:
        _tracker_scans[scan.id] = scan
    return scan


@app.get("/v1/trackers/scans/pending", response_model=list[TrackerScan])
def pending_tracker_scans(authorization: Optional[str] = Header(default=None)) -> list[TrackerScan]:
    """El movil pregunta si hay alguna comprobacion de llavero pendiente."""
    require_auth_or_device(authorization)
    _prune_tracker_scans()
    with _tracker_scans_lock:
        return [scan for scan in _tracker_scans.values() if scan.status == "pending"]


@app.get("/v1/trackers/scans/{scan_id}", response_model=TrackerScan)
def get_tracker_scan(scan_id: str, authorization: Optional[str] = Header(default=None)) -> TrackerScan:
    """El portal consulta el resultado de la comprobacion."""
    require_auth(authorization)
    _prune_tracker_scans()
    with _tracker_scans_lock:
        scan = _tracker_scans.get(scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="Scan not found")
    return scan


@app.post("/v1/trackers/scans/{scan_id}/result", response_model=TrackerScan)
def finish_tracker_scan(
    scan_id: str,
    request: TrackerScanResult,
    authorization: Optional[str] = Header(default=None),
) -> TrackerScan:
    """El movil publica el resultado del escaneo BLE."""
    require_auth_or_device(authorization)
    _prune_tracker_scans()
    with _tracker_scans_lock:
        scan = _tracker_scans.get(scan_id)
        if scan is None:
            raise HTTPException(status_code=404, detail="Scan not found")
        scan.status = "found" if request.found else "not_found"
        scan.rssi = request.rssi
        scan.answered_at = datetime.now(timezone.utc)
    if request.found:
        repository.set_tracker_status(scan.tracker_id, "near", "", "ble")
    return scan


# KAN-185: peticion de hacer sonar el llavero (igual que el escaneo, efimera).
class TrackerRingResult(BaseModel):
    played: bool
    detail: Optional[str] = Field(default=None, max_length=200)


class TrackerRing(BaseModel):
    id: str
    tracker_id: UUID
    tracker_name: str
    status: str = "pending"
    requested_at: datetime
    answered_at: Optional[datetime] = None
    detail: Optional[str] = None
    requested_by: str = "portal"


_tracker_rings: dict[str, TrackerRing] = {}
_tracker_rings_lock = Lock()
# KAN-266: el P27 solo anuncia a ratos; la peticion de sonido espera hasta 15 min a que aparezca.
TRACKER_RING_TTL_SECONDS = 900
TRACKER_RING_RETENTION_SECONDS = 3600


def _prune_tracker_rings() -> None:
    current = now()
    with _tracker_rings_lock:
        for ring_id, ring in list(_tracker_rings.items()):
            age = (current - ring.requested_at).total_seconds()
            if ring.status == "pending" and age > TRACKER_RING_TTL_SECONDS:
                # Se marca como vencida pero se conserva para que el portal pueda consultarla.
                ring.status = "expired"
            if age > TRACKER_RING_RETENTION_SECONDS:
                _tracker_rings.pop(ring_id, None)


@app.post("/v1/trackers/{tracker_id}/ring", response_model=TrackerRing, status_code=202)
def start_tracker_ring(
    tracker_id: UUID, authorization: Optional[str] = Header(default=None),
) -> TrackerRing:
    """El portal (o la voz) pide hacer sonar el llavero ahora."""
    require_auth(authorization)
    _prune_tracker_rings()
    tracker = next((t for t in repository.list_trackers() if t.id == tracker_id), None)
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    ring = TrackerRing(
        id=uuid4().hex,
        tracker_id=tracker.id,
        tracker_name=tracker.name,
        status="pending",
        requested_at=datetime.now(timezone.utc),
    )
    with _tracker_rings_lock:
        _tracker_rings[ring.id] = ring
    return ring


@app.get("/v1/trackers/rings/pending", response_model=list[TrackerRing])
def pending_tracker_rings(authorization: Optional[str] = Header(default=None)) -> list[TrackerRing]:
    """El movil pregunta si hay que hacer sonar el llavero."""
    require_auth_or_device(authorization)
    _prune_tracker_rings()
    with _tracker_rings_lock:
        return [ring for ring in _tracker_rings.values() if ring.status == "pending"]


@app.get("/v1/trackers/rings/{ring_id}", response_model=TrackerRing)
def get_tracker_ring(ring_id: str, authorization: Optional[str] = Header(default=None)) -> TrackerRing:
    """El portal consulta si el llavero ha sonado."""
    require_auth(authorization)
    _prune_tracker_rings()
    with _tracker_rings_lock:
        ring = _tracker_rings.get(ring_id)
    if ring is None:
        raise HTTPException(status_code=404, detail="Ring not found")
    return ring


@app.post("/v1/trackers/rings/{ring_id}/result", response_model=TrackerRing)
def finish_tracker_ring(
    ring_id: str,
    request: TrackerRingResult,
    authorization: Optional[str] = Header(default=None),
) -> TrackerRing:
    """El movil confirma si ha podido hacer sonar el llavero."""
    require_auth_or_device(authorization)
    _prune_tracker_rings()
    with _tracker_rings_lock:
        ring = _tracker_rings.get(ring_id)
        if ring is None:
            raise HTTPException(status_code=404, detail="Ring not found")
        ring.status = "played" if request.played else "unsupported"
        ring.detail = (request.detail or "").strip() or None
        ring.answered_at = datetime.now(timezone.utc)
    return ring


@app.get("/v1/trackers/status", response_model=Tracker)
def tracker_status_by_name(name: str, authorization: Optional[str] = Header(default=None)) -> Tracker:
    """Busqueda por nombre para que la IA responda '¿donde estan las llaves?'."""
    require_auth(authorization)
    tracker = repository.find_tracker_by_name(name)
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    return tracker


@app.post("/v1/trackers", response_model=Tracker, status_code=201)
def create_tracker(request: TrackerCreate, authorization: Optional[str] = Header(default=None)) -> Tracker:
    require_auth(authorization)
    if repository.find_tracker_by_name(request.name) is not None:
        raise HTTPException(status_code=409, detail="Tracker already exists")
    return repository.create_tracker(request.name, request.kind)


@app.patch("/v1/trackers/{tracker_id}", response_model=Tracker)
def update_tracker(
    tracker_id: UUID, request: TrackerUpdate, authorization: Optional[str] = Header(default=None),
) -> Tracker:
    require_auth(authorization)
    tracker = repository.update_tracker(tracker_id, request.name, request.kind)
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    return tracker


_MOJIBAKE_PATTERN = r"[\u00c3\u00c2]|\u00e2\u20ac"


def repair_mojibake(value: str) -> str:
    """KAN-229: repara texto doblemente codificado (UTF-8 leido como Latin-1).

    Los moviles con la app antigua mandan "sin señal" mal codificado; se reconstruye aqui
    para que el portal nunca muestre caracteres raros.
    """
    if not value or not re.search(_MOJIBAKE_PATTERN, value):
        return value
    try:
        fixed = value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value
    return value if re.search(_MOJIBAKE_PATTERN, fixed) else fixed


@app.post("/v1/trackers/{tracker_id}/status", response_model=Tracker)
def update_tracker_status(
    tracker_id: UUID, request: TrackerStatusUpdate, authorization: Optional[str] = Header(default=None),
) -> Tracker:
    """Actualiza el estado del rastreador (cerca/lejos/perdido) y el sitio donde se vio."""
    require_auth_or_device(authorization)
    tracker = repository.set_tracker_status(
        tracker_id, request.status, repair_mojibake(request.place), request.source,
        latitude=request.latitude, longitude=request.longitude,
        location_accuracy_meters=request.location_accuracy_meters,
    )
    if tracker is None:
        raise HTTPException(status_code=404, detail="Tracker not found")
    return tracker


@app.post("/v1/device-credentials/validate", response_model=DeviceCredentialStatus)
def validate_device_credential(authorization: Optional[str] = Header(default=None)) -> DeviceCredentialStatus:
    token_hash = credential_hash(extract_bearer(authorization))
    credential = repository.event_db.execute(
        "SELECT care_circle_id, role FROM device_credentials WHERE token_hash=? AND revoked_at IS NULL",
        (token_hash,),
    ).fetchone()
    if credential is None:
        raise HTTPException(status_code=401, detail="Invalid device credential")
    if credential["care_circle_id"] != configured_care_circle_id():
        raise HTTPException(status_code=403, detail="Device belongs to another care circle")
    return DeviceCredentialStatus(
        active=True, care_circle_id=credential["care_circle_id"], role=credential["role"],
    )


@app.post("/v1/people", response_model=Person, status_code=201)
def create_person(request: PersonCreate, authorization: Optional[str] = Header(default=None)) -> Person:
    require_auth(authorization)
    if not request.consent_granted:
        raise HTTPException(status_code=422, detail="Explicit consent is required before enrollment")
    person = Person(id=uuid4(), created_at=now(), **request.model_dump())
    with repository.lock:
        repository.people[person.id] = person
        repository.save_people()
    return person


@app.get("/v1/people", response_model=list[Person])
def list_people(authorization: Optional[str] = Header(default=None)) -> list[Person]:
    require_auth(authorization)
    return sorted(repository.people.values(), key=lambda item: item.display_name.lower())


@app.get("/v1/people/{person_id}", response_model=Person)
def get_person(person_id: UUID, authorization: Optional[str] = Header(default=None)) -> Person:
    require_auth(authorization)
    return person_or_404(person_id)


@app.patch("/v1/people/{person_id}", response_model=Person)
def update_person(
    person_id: UUID,
    request: PersonUpdate,
    authorization: Optional[str] = Header(default=None),
) -> Person:
    require_auth(authorization)
    person = person_or_404(person_id)
    changes = request.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="At least one field must be updated")
    updated = person.model_copy(update=changes)
    with repository.lock:
        repository.people[person_id] = updated
        repository.save_people()
    return updated


@app.get("/v1/people/{person_id}/profile-photo", response_class=Response)
def get_person_profile_photo(
    person_id: UUID,
    authorization: Optional[str] = Header(default=None),
) -> Response:
    require_auth(authorization)
    person_or_404(person_id)
    photo = repository.person_photo(person_id)
    if photo is None:
        raise HTTPException(status_code=404, detail="Profile photo is unavailable")
    image, media_type = photo
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "no-store, private"})


@app.get("/v1/people/{person_id}/face-samples/{sample_index}", response_class=Response)
def get_person_face_sample(
    person_id: UUID,
    sample_index: int,
    authorization: Optional[str] = Header(default=None),
) -> Response:
    require_auth(authorization)
    person_or_404(person_id)
    photo = repository.person_photo_sample(person_id, sample_index)
    if photo is None:
        raise HTTPException(status_code=404, detail="Face sample is unavailable")
    image, media_type = photo
    return Response(content=image, media_type=media_type, headers={"Cache-Control": "no-store, private"})


@app.post("/v1/people/{person_id}/face-samples", response_model=Person)
def enroll_face_samples(person_id: UUID, files: Annotated[list[UploadFile], File()], authorization: Optional[str] = Header(default=None)) -> Person:
    require_auth(authorization)
    person = person_or_404(person_id)
    images = read_face_images(files)
    photos_saved = repository.save_person_photos(person_id, images)
    if photos_saved < 1:
        raise HTTPException(status_code=500, detail="The photos could not be saved")
    indexed = 0
    try:
        face_provider.delete(person_id)
        indexed = face_provider.enroll(person_id, images)
        if indexed < 1:
            face_provider.delete(person_id)
            logging.getLogger("aura.people").warning(
                "enrolamiento facial sin cara usable para %s; fotos guardadas", person_id
            )
    except Exception as error:
        indexed = 0
        try:
            face_provider.delete(person_id)
        except Exception:
            pass
        logging.getLogger("aura.people").warning(
            "enrolamiento facial fallido para %s; fotos guardadas: %s", person_id, error
        )
    updated = person.model_copy(update={
        "enrollment_samples": indexed,
        "enrollment_complete": indexed >= 1,
        "profile_photo_available": photos_saved > 0,
    })
    repository.people[person_id] = updated
    repository.save_people()
    return updated


@app.delete("/v1/people/{person_id}", status_code=204, response_class=Response)
def delete_person(person_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    person_or_404(person_id)
    face_provider.delete(person_id)
    repository.delete_person_photo(person_id)
    with repository.lock:
        repository.people.pop(person_id, None)
        repository.memories = {key: value for key, value in repository.memories.items() if value.person_id != person_id}
        repository.save_people()
    linked_contacts = [contact for contact in repository.care_contacts.values() if contact.known_person_id == person_id]
    for contact in linked_contacts:
        repository.care_contacts[contact.id] = contact.model_copy(update={"known_person_id": None})
    if linked_contacts:
        repository.save_care_contacts()
    return Response(status_code=204)


@app.post("/v1/recognitions", response_model=RecognitionResult)
def recognize(request: Request, files: Annotated[list[UploadFile], File()], authorization: Optional[str] = Header(default=None)) -> RecognitionResult:
    actor = require_auth_or_device(authorization)
    record_usage(actor)
    images = read_images(files, required=3)
    candidates: list[FaceCandidate] = []
    frames_with_faces = 0
    for image in images:
        try:
            candidates.extend(face_provider.search(image))
            frames_with_faces += 1
        except NoFaceDetectedError:
            continue
    if frames_with_faces < CONSENSUS_MINIMUM:
        logging.getLogger("aura.recognition").warning(
            "Sin consenso: frames_con_cara=%s/%s", frames_with_faces, CONSENSUS_MINIMUM
        )
        return RecognitionResult(status="unknown", reason="No clear face detected across enough frames")
    person_id, confidence, reason = decide(candidates)
    logging.getLogger("aura.recognition").warning(
        "Decision: person=%s conf=%s reason=%s frames=%s candidates=%s",
        person_id, confidence, reason, frames_with_faces, len(candidates),
    )
    if person_id == PATIENT_FACE_ID:
        profile = repository.get_patient_profile()
        if profile is not None and profile.face_enrollment_complete:
            patient = Person(
                id=PATIENT_FACE_ID, display_name=profile.preferred_name, relationship="eres tú",
                consent_granted=True, created_at=now(), enrollment_samples=profile.face_enrollment_samples,
                enrollment_complete=True, profile_photo_available=profile.profile_photo_available,
            )
            return RecognitionResult(status="confirmed", person=patient, confidence=confidence, reason=reason, is_patient=True)
    if person_id is not None and person_id in repository.people:
        key = f"{actor}:person:{person_id}"
        if repository.last_outcome.get(key, datetime.min.replace(tzinfo=timezone.utc)) > now() - SAME_PERSON_COOLDOWN:
            return RecognitionResult(
                status="known", person=repository.people[person_id], confidence=confidence,
                reason="Repeated announcement suppressed",
            )
        repository.last_outcome[key] = now()
        return RecognitionResult(status="confirmed", person=repository.people[person_id], confidence=confidence, reason=reason)
    patient_frames = sum(1 for candidate in candidates if candidate.person_id == PATIENT_FACE_ID and candidate.confidence >= CONFIDENCE_MINIMUM)
    if patient_frames >= CONSENSUS_MINIMUM:
        return RecognitionResult(status="unknown", confidence=confidence, reason="Possible patient self-image; review suppressed")
    known_frames = [candidate for candidate in candidates if candidate.person_id in repository.people]
    if known_frames:
        return RecognitionResult(status="unknown", confidence=confidence, reason="Likely known person below consensus; review suppressed")
    review_key = f"{actor}:review"
    if repository.last_review_created.get(review_key, datetime.min.replace(tzinfo=timezone.utc)) > now() - REVIEW_COOLDOWN:
        return RecognitionResult(status="unknown", confidence=confidence, reason="Recent pending review; duplicate suppressed")
    repository.last_review_created[review_key] = now()
    review = ReviewItem(
        id=uuid4(), created_at=now(), status="pending", candidate_person_ids=[],
        confidences=[candidate.confidence for candidate in candidates],
        suggestion=build_review_suggestion(),
    )
    repository.save_review(review)
    repository.save_review_image(review.id, images[0])
    return RecognitionResult(status="review_required", review_id=review.id, reason=reason)


@app.get("/v1/reviews", response_model=list[ReviewItem])
def list_reviews(authorization: Optional[str] = Header(default=None)) -> list[ReviewItem]:
    require_auth(authorization)
    repository.purge_expired_reviews()
    return sorted(repository.reviews.values(), key=lambda item: item.created_at, reverse=True)


@app.get("/v1/reviews/{review_id}/image", response_class=Response)
def review_image(review_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    review = repository.reviews.get(review_id)
    if review is None or review.status != "pending" or review.created_at < now() - REVIEW_IMAGE_TTL:
        repository.delete_review_evidence(review_id)
        raise HTTPException(status_code=404, detail="Review image is unavailable or expired")
    image = repository.load_review_image(review_id)
    if image is None:
        raise HTTPException(status_code=404, detail="Review image is unavailable or expired")
    return Response(content=image, media_type="image/jpeg", headers={"Cache-Control": "no-store, private"})


@app.post("/v1/reviews/{review_id}/resolve", response_model=ReviewItem)
def resolve_review(review_id: UUID, resolution: ReviewResolution, authorization: Optional[str] = Header(default=None)) -> ReviewItem:
    require_auth(authorization)
    review = repository.reviews.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="Review not found")
    if resolution.person_id is not None:
        person = person_or_404(resolution.person_id)
        evidence = repository.load_review_image(review_id)
        if evidence and person.consent_granted:
            try:
                face_provider.enroll(resolution.person_id, [evidence])
            except Exception:
                pass
    updated = review.model_copy(update={"status": "resolved", "resolved_person_id": resolution.person_id})
    repository.save_review(updated)
    repository.delete_review_evidence(review_id)
    return updated


class ReviewPersonCreate(BaseModel):
    display_name: str = Field(min_length=1, max_length=80)
    relationship: str = Field(min_length=1, max_length=80)
    consent_granted: bool


@app.post("/v1/reviews/{review_id}/create-person", response_model=Person, status_code=201)
def create_person_from_review(
    review_id: UUID, request: ReviewPersonCreate,
    authorization: Optional[str] = Header(default=None),
) -> Person:
    """KAN-154: alta de persona conocida directamente desde 'Por aclarar' (nombre + relacion).

    Exige consentimiento explicito (consent_granted=true) antes de crear o enrolar. Si el proveedor
    facial falla, la persona se crea sin enrolamiento (no se marca enrollment_complete) y la evidencia
    de la revision se conserva para no perder la foto de la persona.
    """
    require_auth(authorization)
    if not request.consent_granted:
        raise HTTPException(status_code=422, detail="Explicit consent is required before enrollment")
    review = repository.reviews.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="Review not found")
    person = Person(
        id=uuid4(), created_at=now(), display_name=request.display_name.strip(),
        relationship=request.relationship.strip(), consent_granted=True,
    )
    evidence = repository.load_review_image(review_id)
    enrolled = False
    if evidence:
        indexed = 0
        try:
            indexed = face_provider.enroll(person.id, [evidence])
        except Exception:
            indexed = 0
        if indexed >= 1:
            photos_saved = repository.save_person_photos(person.id, [evidence])
            person = person.model_copy(update={
                "enrollment_samples": indexed,
                "enrollment_complete": True,
                "profile_photo_available": photos_saved > 0,
            })
            enrolled = True
    with repository.lock:
        repository.people[person.id] = person
        repository.save_people()
    updated = review.model_copy(update={"status": "resolved", "resolved_person_id": person.id})
    repository.save_review(updated)
    if enrolled:
        repository.delete_review_evidence(review_id)
    return person


@app.post("/v1/reviews/{review_id}/suggestion/dismiss", response_model=ReviewItem)
def dismiss_review_suggestion(review_id: UUID, authorization: Optional[str] = Header(default=None)) -> ReviewItem:
    """Descarta la hipotesis sugerida sin tocar la revision (KAN-67); nunca confirma identidad."""
    require_auth(authorization)
    review = repository.reviews.get(review_id)
    if review is None:
        raise HTTPException(status_code=404, detail="Review not found")
    if review.suggestion is None:
        return review
    updated = review.model_copy(
        update={"suggestion": review.suggestion.model_copy(update={"dismissed": True})}
    )
    repository.save_review(updated)
    return updated


def find_object_memories(name: str, limit: int = 10) -> list[ObjectMemory]:
    """Objetos vistos cuyo nombre coincide con la consulta, del mas reciente al mas antiguo."""
    matches = [
        memory for memory in repository.object_memories.values()
        if object_memory_matches(memory, name)
    ]
    matches.sort(key=lambda memory: (memory.seen_at, memory.created_at), reverse=True)
    return matches[: max(1, limit)]


OBJECT_EVENT_SOURCES = {"glasses": "glasses", "phone": "phone", "portal": "portal", "backend": "backend"}


def record_object_event(memory: ObjectMemory) -> None:
    """Deja el avistamiento en la linea de tiempo del portal."""
    where = f" en {memory.place}" if memory.place else ""
    source = OBJECT_EVENT_SOURCES.get((memory.source or "glasses").strip().lower(), "glasses")
    repository.add_event(EventCreate(
        kind="object_location",
        summary=f"Se vio {memory.object_name}{where}",
        source=source,
        metadata={"object": memory.object_name, "location": memory.place or "", "confidence": memory.confidence or 0.0},
    ))


@app.post("/v1/object-memories", response_model=ObjectMemory, status_code=201)
def create_object_memory(
    request: ObjectMemoryCreate, authorization: Optional[str] = Header(default=None),
) -> ObjectMemory:
    require_auth(authorization)
    created_at = now()
    memory = ObjectMemory(
        id=uuid4(), object_name=request.object_name, place=request.place,
        description=request.description, confidence=request.confidence, source=request.source,
        seen_at=request.seen_at or created_at, created_at=created_at,
    )
    repository.object_memories[memory.id] = memory
    repository.save_object_memories()
    record_object_event(memory)
    return memory


@app.get("/v1/object-memories", response_model=list[ObjectMemory])
def list_object_memories(
    name: Optional[str] = None, limit: int = 20, authorization: Optional[str] = Header(default=None),
) -> list[ObjectMemory]:
    require_auth(authorization)
    if name:
        return find_object_memories(name, limit=min(limit, 50))
    memories = sorted(
        repository.object_memories.values(),
        key=lambda memory: (memory.seen_at, memory.created_at), reverse=True,
    )
    return memories[: min(limit, 50)]


@app.get("/v1/object-memories/last", response_model=Optional[ObjectMemory])
def last_object_memory(name: str, authorization: Optional[str] = Header(default=None)) -> Optional[ObjectMemory]:
    require_auth(authorization)
    matches = find_object_memories(name, limit=1)
    return matches[0] if matches else None


@app.post("/v1/places", response_model=Place, status_code=201)
def create_place(request: PlaceCreate, authorization: Optional[str] = Header(default=None)) -> Place:
    """KAN-183: sitios conocidos para que Faro diga donde esta el paciente."""
    require_auth(authorization)
    place = Place(id=uuid4(), created_at=now(), **request.model_dump())
    repository.places[place.id] = place
    repository.save_places()
    repository.add_event(EventCreate(
        kind="caregiver_action", summary=f"Sitio conocido guardado: {place.name}",
        source="portal", metadata={"place_id": str(place.id)},
    ))
    return place


@app.get("/v1/places", response_model=list[Place])
def list_places(authorization: Optional[str] = Header(default=None)) -> list[Place]:
    require_auth(authorization)
    return sorted(repository.places.values(), key=lambda item: item.name.lower())


@app.delete("/v1/places/{place_id}", status_code=204)
def delete_place(place_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    if place_id not in repository.places:
        raise HTTPException(status_code=404, detail="Place not found")
    del repository.places[place_id]
    repository.save_places()
    return Response(status_code=204)


MEDICATION_TIME_PATTERN = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MEDICATION_GRACE = timedelta(minutes=20)


def parse_medication_time(value: str) -> tuple[int, int]:
    text = value.strip()
    if not MEDICATION_TIME_PATTERN.match(text):
        raise HTTPException(status_code=422, detail=f"Horario inválido: {value!r} (usa HH:MM)")
    hour, minute = text.split(":")
    return int(hour), int(minute)


def medication_schedule(plan: MedicationPlan, day: date) -> list[datetime]:
    return [
        datetime.combine(day, time(hour, minute), tzinfo=family_zone())
        for hour, minute in (parse_medication_time(item) for item in plan.times)
    ]


def medication_reference(moment: Optional[datetime]) -> datetime:
    if moment is None:
        return now()
    if moment.tzinfo is None:
        return moment.replace(tzinfo=family_zone())
    return moment


def medication_reminder_message(plan: MedicationPlan) -> str:
    dose = f" ({plan.dose})" if plan.dose else ""
    return f"É a hora da túa medicación: {plan.medication}{dose}."


def run_medication_tick(moment: Optional[datetime] = None) -> MedicationTickResult:
    reference = medication_reference(moment)
    day = reference.astimezone(family_zone()).date()
    zone = family_zone()
    reminders: list[MedicationReminder] = []
    escalations: list[MedicationEscalation] = []
    for plan in repository.medication_plans.values():
        if not plan.enabled:
            continue
        for scheduled_at in medication_schedule(plan, day):
            existing = next(
                (
                    dose for dose in repository.medication_doses.values()
                    if dose.plan_id == plan.id and dose.scheduled_at == scheduled_at
                ),
                None,
            )
            if existing is not None or scheduled_at > reference:
                continue
            dose = MedicationDose(
                id=uuid4(), plan_id=plan.id, medication=plan.medication, dose=plan.dose,
                scheduled_at=scheduled_at, status="pending", created_at=now(),
            )
            repository.medication_doses[dose.id] = dose
            reminders.append(MedicationReminder(
                dose_id=dose.id, medication=plan.medication, dose=plan.dose,
                scheduled_at=scheduled_at, message=medication_reminder_message(plan),
            ))
            repository.add_event(EventCreate(
                kind="routine", source="backend", severity="info",
                summary=(
                    f"Recordatorio de medicación: {plan.medication} a las "
                    f"{scheduled_at.astimezone(zone).strftime('%H:%M')}"
                ),
                metadata={"dose_id": str(dose.id), "plan_id": str(plan.id), "status": "pending"},
            ))
    for dose in list(repository.medication_doses.values()):
        if dose.status != "pending" or reference - dose.scheduled_at < MEDICATION_GRACE:
            continue
        message = (
            "No se ha confirmado la medicación de las "
            f"{dose.scheduled_at.astimezone(zone).strftime('%H:%M')} ({dose.medication})."
        )
        contacts = enabled_alert_contacts()
        if contacts:
            deliveries, _ = send_alert_to_contacts(contacts, EmergencyAlertCreate(
                kind="medication", spoken_message=message, explicit_help_request=False,
                detected_by="Faro",
            ))
            family_alert_status = (
                "sent" if any(delivery.message_id for _, delivery in deliveries)
                else "test_mode" if deliveries else "failed"
            )
        else:
            family_alert_status = "no_contact"
        repository.medication_doses[dose.id] = dose.model_copy(
            update={"status": "escalated", "escalated_at": reference}
        )
        escalations.append(MedicationEscalation(
            dose_id=dose.id, medication=dose.medication, scheduled_at=dose.scheduled_at,
            message=message, family_alert_status=family_alert_status,
        ))
        repository.add_event(EventCreate(
            kind="hazard", source="backend", severity="attention", summary=message,
            metadata={"dose_id": str(dose.id), "hazard": "medication",
                      "family_alert_status": family_alert_status},
        ))
    repository.save_medication_doses()
    return MedicationTickResult(at=reference, reminders=reminders, escalations=escalations)


@app.post("/v1/medication-plans", response_model=MedicationPlan, status_code=201)
def create_medication_plan(
    request: MedicationPlanCreate, authorization: Optional[str] = Header(default=None),
) -> MedicationPlan:
    require_auth(authorization)
    for item in request.times:
        parse_medication_time(item)
    plan = MedicationPlan(id=uuid4(), created_at=now(), **request.model_dump())
    repository.medication_plans[plan.id] = plan
    repository.save_medication_plans()
    return plan


@app.get("/v1/medication-plans", response_model=list[MedicationPlan])
def list_medication_plans(authorization: Optional[str] = Header(default=None)) -> list[MedicationPlan]:
    require_auth(authorization)
    return sorted(repository.medication_plans.values(), key=lambda plan: plan.created_at)


@app.patch("/v1/medication-plans/{plan_id}", response_model=MedicationPlan)
def update_medication_plan(
    plan_id: UUID, request: MedicationPlanUpdate, authorization: Optional[str] = Header(default=None),
) -> MedicationPlan:
    require_auth(authorization)
    plan = repository.medication_plans.get(plan_id)
    if plan is None:
        raise HTTPException(status_code=404, detail="Medication plan not found")
    changes = request.model_dump(exclude_unset=True)
    if "times" in changes:
        for item in changes["times"]:
            parse_medication_time(item)
    updated = plan.model_copy(update=changes)
    repository.medication_plans[plan_id] = updated
    repository.save_medication_plans()
    return updated


@app.delete("/v1/medication-plans/{plan_id}", status_code=204, response_class=Response)
def delete_medication_plan(plan_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    repository.medication_plans.pop(plan_id, None)
    repository.save_medication_plans()
    return Response(status_code=204)


@app.get("/v1/medication-doses", response_model=list[MedicationDose])
def list_medication_doses(
    day: Optional[str] = None, authorization: Optional[str] = Header(default=None),
) -> list[MedicationDose]:
    require_auth(authorization)
    zone = family_zone()
    if day:
        try:
            target = datetime.strptime(day, "%Y-%m-%d").date()
        except ValueError as error:
            raise HTTPException(status_code=422, detail="La fecha debe ser YYYY-MM-DD") from error
    else:
        target = now().astimezone(zone).date()
    return sorted(
        [
            dose for dose in repository.medication_doses.values()
            if dose.scheduled_at.astimezone(zone).date() == target
        ],
        key=lambda dose: dose.scheduled_at,
    )


@app.post("/v1/medication-doses/{dose_id}/confirm", response_model=MedicationDose)
def confirm_medication_dose(dose_id: UUID, authorization: Optional[str] = Header(default=None)) -> MedicationDose:
    require_auth(authorization)
    dose = repository.medication_doses.get(dose_id)
    if dose is None:
        raise HTTPException(status_code=404, detail="Medication dose not found")
    if dose.status == "taken":
        return dose
    confirmed = dose.model_copy(update={"status": "taken", "confirmed_at": now()})
    repository.medication_doses[dose_id] = confirmed
    repository.save_medication_doses()
    repository.add_event(EventCreate(
        kind="routine", source="glasses", severity="info",
        summary=(
            f"Medicación confirmada: {dose.medication} a las "
            f"{dose.scheduled_at.astimezone(family_zone()).strftime('%H:%M')}"
        ),
        metadata={"dose_id": str(dose.id), "status": "taken"},
    ))
    return confirmed


@app.post("/v1/medication-tick", response_model=MedicationTickResult)
def medication_tick(
    at: Optional[datetime] = None, authorization: Optional[str] = Header(default=None),
) -> MedicationTickResult:
    require_auth(authorization)
    return run_medication_tick(at)


@app.post("/v1/memories", response_model=Memory, status_code=201)
def create_memory(request: MemoryCreate, authorization: Optional[str] = Header(default=None)) -> Memory:
    require_auth(authorization)
    if request.person_id is not None:
        person_or_404(request.person_id)
    memory = Memory(id=uuid4(), created_at=now(), **request.model_dump())
    repository.memories[memory.id] = memory
    repository.save_memories()
    return memory


@app.get("/v1/memories", response_model=list[Memory])
def list_memories(authorization: Optional[str] = Header(default=None)) -> list[Memory]:
    require_auth(authorization)
    return list(repository.memories.values())


COGNITIVE_TEMPLATES = {
    "recall": "Cuéntame con tus palabras: {summary}",
    "orientation": "¿Cuándo ocurrió esto? {summary}",
    "naming": "¿Quién o qué aparece en este recuerdo? {summary}",
}


@app.post("/v1/cognitive-exercises", response_model=CognitiveExercise, status_code=201)
def create_cognitive_exercise(
    request: CognitiveExerciseCreate, authorization: Optional[str] = Header(default=None),
) -> CognitiveExercise:
    require_auth(authorization)
    memory = repository.memories.get(request.memory_id)
    if memory is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    template = COGNITIVE_TEMPLATES.get(request.category, COGNITIVE_TEMPLATES["recall"])
    exercise = CognitiveExercise(
        id=uuid4(), memory_id=memory.id, category=request.category,
        question=template.format(summary=memory.summary), expected_answer=memory.summary,
        created_at=now(), status="pending",
    )
    repository.cognitive_exercises[exercise.id] = exercise
    repository.save_cognitive_exercises()
    return exercise


@app.get("/v1/cognitive-exercises", response_model=list[CognitiveExercise])
def list_cognitive_exercises(authorization: Optional[str] = Header(default=None)) -> list[CognitiveExercise]:
    require_auth(authorization)
    refresh_abandoned()
    return sorted(repository.cognitive_exercises.values(), key=lambda item: item.created_at, reverse=True)


@app.get("/v1/cognitive-exercises/summary", response_model=CognitiveExerciseSummary)
def cognitive_exercise_summary(authorization: Optional[str] = Header(default=None)) -> CognitiveExerciseSummary:
    require_auth(authorization)
    items = list(repository.cognitive_exercises.values())
    completed = [item for item in items if item.status == "completed"]
    correct = sum(1 for item in completed if item.correct)
    accuracy = round(correct / len(completed) * 100, 1) if completed else 0.0
    return CognitiveExerciseSummary(
        total=len(items), pending=len(items) - len(completed),
        completed=len(completed), correct=correct, accuracy=accuracy,
    )


@app.post("/v1/cognitive-exercises/{exercise_id}/answer", response_model=CognitiveExercise)
def answer_cognitive_exercise(
    exercise_id: UUID, request: CognitiveExerciseAnswer, authorization: Optional[str] = Header(default=None),
) -> CognitiveExercise:
    require_auth(authorization)
    exercise = repository.cognitive_exercises.get(exercise_id)
    if exercise is None:
        raise HTTPException(status_code=404, detail="Cognitive exercise not found")
    updated = exercise.model_copy(update={
        "status": "completed", "correct": request.correct,
        "answered_at": now(), "notes": request.notes,
    })
    repository.cognitive_exercises[exercise_id] = updated
    repository.save_cognitive_exercises()
    repository.add_event(EventCreate(
        kind="routine", source="portal", severity="info",
        summary=("Ejercicio cognitivo completado correctamente" if request.correct
                 else "Ejercicio cognitivo completado con dificultad"),
        metadata={"exercise_id": str(updated.id), "category": updated.category, "correct": request.correct},
    ))
    return updated


@app.post("/v1/cognitive-exercises/{exercise_id}/response", response_model=CognitiveExercise)
def save_cognitive_exercise_response(
    exercise_id: UUID, request: CognitiveExerciseResponse,
    authorization: Optional[str] = Header(default=None),
) -> CognitiveExercise:
    """KAN-170: guarda la respuesta libre del paciente cuando Faro pregunta el ejercicio por voz."""
    require_auth(authorization)
    exercise = repository.cognitive_exercises.get(exercise_id)
    if exercise is None:
        raise HTTPException(status_code=404, detail="Cognitive exercise not found")
    updated = exercise.model_copy(update={"patient_answer": request.answer.strip()})
    repository.cognitive_exercises[exercise_id] = updated
    repository.save_cognitive_exercises()
    return updated


@app.post("/v1/cognitive-exercises/scheduled", response_model=CognitiveExercise, status_code=201)
def schedule_cognitive_exercise(
    request: ScheduledExerciseCreate, authorization: Optional[str] = Header(default=None),
) -> CognitiveExercise:
    require_auth(authorization)
    exercise = CognitiveExercise(
        id=uuid4(), memory_id=None, category=request.category,
        question=request.question.strip(), expected_answer=request.expected_answer.strip(),
        created_at=now(), status="pending", notes=request.notes, scheduled_at=request.scheduled_at,
    )
    repository.cognitive_exercises[exercise.id] = exercise
    repository.save_cognitive_exercises()
    return exercise


def refresh_abandoned(reference: Optional[datetime] = None) -> int:
    """Marca como abandonados los ejercicios preguntados sin respuesta (posible frustración)."""
    reference = reference or now()
    changed = 0
    for exercise in list(repository.cognitive_exercises.values()):
        if (
            exercise.status == "pending" and exercise.asked_at is not None
            and exercise.patient_answer is None and not exercise.abandoned
            and exercise.asked_at < reference - EXERCISE_ABANDON_WINDOW
        ):
            repository.cognitive_exercises[exercise.id] = exercise.model_copy(update={"abandoned": True})
            changed += 1
    if changed:
        repository.save_cognitive_exercises()
    return changed


def run_exercise_tick(reference: Optional[datetime] = None) -> int:
    reference = reference or now()
    ensure_daily_generic_exercises(reference)
    refresh_abandoned(reference)
    # KAN-241: se descarta la cola vieja y se redistribuye el atraso en el tiempo.
    purged = repository.purge_stale_exercise_reminders(reference - EXERCISE_LATE_GRACE)
    if purged:
        logging.getLogger("aura.exercises").info(
            "ejercicios en cola descartados por antiguos: %s", purged
        )
    queued_ids = repository.pending_voice_reminder_event_ids()
    due = [
        exercise
        for exercise in repository.cognitive_exercises.values()
        if exercise.status == "pending"
        and exercise.scheduled_at is not None
        and exercise.scheduled_at <= reference
        and exercise.patient_answer is None
        and not exercise.abandoned
        and exercise.asked_at is None
        and str(exercise.id) not in queued_ids
    ]
    due.sort(key=lambda item: item.scheduled_at)
    deliverable = [
        exercise
        for exercise in due
        if exercise.scheduled_at >= reference - EXERCISE_DELIVERY_MAX_AGE
    ]
    stale = [exercise for exercise in due if exercise not in deliverable]
    for index, exercise in enumerate(stale + deliverable[1:], start=1):
        # El resto del atraso se reparte cada 30 min para no preguntarlo en cadena.
        slot = reference + EXERCISE_RESCHEDULE_STEP * index
        repository.cognitive_exercises[exercise.id] = exercise.model_copy(
            update={"scheduled_at": slot}
        )
    if stale or len(deliverable) > 1:
        repository.save_cognitive_exercises()
        logging.getLogger("aura.exercises").info(
            "ejercicios atrasados redistribuidos en el tiempo: %s", len(stale) + len(deliverable[1:])
        )
    if not deliverable:
        return 0
    last_enqueued = repository.last_voice_reminder_at("exercise")
    if last_enqueued is not None and reference - last_enqueued < EXERCISE_MIN_SPACING:
        return 0
    exercise = deliverable[0]
    repository.enqueue_voice_reminder(exercise.id, exercise.question, kind="exercise")
    logging.getLogger("aura.exercises").info("ejercicio encolado para anunciar: 1")
    return 1


@app.post("/v1/cognitive-exercises/tick")
def cognitive_exercise_tick(at: Optional[datetime] = None, authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    return {"asked": run_exercise_tick(at)}


@app.post("/v1/cognitive-exercises/auto-daily")
def generate_daily_generic_exercises(authorization: Optional[str] = Header(default=None)) -> dict:
    """KAN-131: fuerza la generacion diaria de ejercicios genericos (idempotente por dia)."""
    require_auth(authorization)
    return {"created": ensure_daily_generic_exercises()}


@app.get("/v1/cognitive-exercises/report", response_model=CognitiveExerciseReport)
def cognitive_exercise_report(period: str = "daily", authorization: Optional[str] = Header(default=None)) -> CognitiveExerciseReport:
    require_auth(authorization)
    zone = family_zone()
    days = {"daily": 1, "weekly": 7, "monthly": 30}.get(period)
    if days is None:
        raise HTTPException(status_code=422, detail="period debe ser daily, weekly o monthly")
    end = now().astimezone(zone)
    since = end - timedelta(days=days)
    items = [
        exercise for exercise in repository.cognitive_exercises.values()
        if exercise.answered_at is not None and exercise.answered_at.astimezone(zone) >= since
    ]
    completed = len(items)
    correct = sum(1 for exercise in items if exercise.correct)
    accuracy = round(correct / completed * 100, 1) if completed else 0.0
    label = {"daily": "diario", "weekly": "semanal", "monthly": "mensual"}[period]
    summary = (
        f"Informe {label}: {completed} ejercicios realizados y {correct} correctos ({accuracy}% de aciertos)."
        if completed else f"Informe {label}: sin ejercicios completados en este periodo."
    )
    return CognitiveExerciseReport(
        period=period, since=since, completed=completed, correct=correct, accuracy=accuracy, summary=summary,
    )


@app.get("/v1/stats/evolution", response_model=StatsEvolution)
def stats_evolution(days: int = 30, authorization: Optional[str] = Header(default=None)) -> StatsEvolution:
    """Evolución diaria del paciente: ejercicios cognitivos + alertas, en modo gráfico/cronológico."""
    require_auth(authorization)
    return compute_stats(days)


LONGITUDINAL_NOTES = (
    "Clasificación: help_requests=peticiones de ayuda; hazards=avisos preventivos; "
    "impacts=caídas o golpes; disorientation=pérdidas u orientación; "
    "location_incidents=incidentes de ubicación; escalations=acciones de la red de cuidados; "
    "urgent=eventos de gravedad urgente."
)


def _longitudinal_bucket() -> dict[str, int]:
    return {
        "help_requests": 0, "hazards": 0, "disorientation": 0, "location_incidents": 0,
        "escalations": 0, "impacts": 0, "urgent": 0,
    }


def _longitudinal_classify(event) -> Optional[str]:
    if event.kind == "help_request":
        return "help_requests"
    if event.kind == "hazard":
        summary = (event.summary or "").lower()
        if any(marker in summary for marker in ("caída", "caida", "golpe", "impacto", "desmayo")):
            return "impacts"
        return "hazards"
    if event.kind == "episode":
        return "disorientation"
    if event.kind == "location":
        return "location_incidents"
    if event.kind == "caregiver_action":
        return "escalations"
    return None


def compute_longitudinal(days: int = 30) -> LongitudinalPanel:
    """KAN-37: evolución longitudinal por día y hora para cuidadores y personal autorizado."""
    if days < 7 or days > 180:
        days = 30
    zone = family_zone()
    end = now().astimezone(zone)
    since = end - timedelta(days=days)
    previous_since = since - timedelta(days=days)
    totals = _longitudinal_bucket()
    previous = _longitudinal_bucket()
    severity = {"info": 0, "attention": 0, "urgent": 0}
    by_day_map: dict[date, dict[str, int]] = {}
    by_hour = [0] * 24
    for event in repository.list_events(500, None):
        moment = event.occurred_at.astimezone(zone)
        if moment < previous_since:
            continue
        category = _longitudinal_classify(event)
        if moment < since:
            if category:
                previous[category] += 1
            continue
        if category:
            totals[category] += 1
        severity[event.severity] = severity.get(event.severity, 0) + 1
        day_row = by_day_map.setdefault(moment.date(), _longitudinal_bucket())
        if category:
            day_row[category] += 1
        if event.severity == "urgent":
            totals["urgent"] += 1
            day_row["urgent"] += 1
        by_hour[moment.hour] += 1
    delta_percent = {}
    for key, value in totals.items():
        base = previous.get(key, 0)
        delta_percent[key] = round((value - base) / base * 100, 1) if base else (100.0 if value else 0.0)
    by_day = []
    for offset in range(days, 0, -1):
        day = (end - timedelta(days=offset)).date()
        row = by_day_map.get(day, _longitudinal_bucket())
        by_day.append(LongitudinalSeriesPoint(date=day, **row))
    return LongitudinalPanel(
        period_days=days, since=since, until=end, totals=totals, previous_totals=previous,
        delta_percent=delta_percent, by_day=by_day, by_hour=by_hour, severity=severity,
        notes=LONGITUDINAL_NOTES,
    )


@app.get("/v1/stats/longitudinal", response_model=LongitudinalPanel)
def stats_longitudinal(days: int = 30, authorization: Optional[str] = Header(default=None)) -> LongitudinalPanel:
    """KAN-37: panel longitudinal de crisis, riesgos y evolución del paciente."""
    require_auth(authorization)
    return compute_longitudinal(days)


def compute_stats(days: int = 30) -> StatsEvolution:
    if days < 7 or days > 180:
        days = 30
    refresh_abandoned()
    zone = family_zone()
    today = now().astimezone(zone).date()
    buckets: dict[date, dict[str, object]] = {
        today - timedelta(days=days - 1 - index): {"exercises": 0, "correct": 0, "alerts": 0, "urgent": 0, "abandoned": 0, "movement": 0, "responses": []}
        for index in range(days)
    }
    category_totals: dict[str, dict[str, int]] = {}
    for exercise in repository.cognitive_exercises.values():
        if exercise.answered_at is not None:
            day = exercise.answered_at.astimezone(zone).date()
            if day in buckets:
                buckets[day]["exercises"] = int(buckets[day]["exercises"]) + 1
                if exercise.correct:
                    buckets[day]["correct"] = int(buckets[day]["correct"]) + 1
                if exercise.category == "movement":
                    buckets[day]["movement"] = int(buckets[day]["movement"]) + 1
                if exercise.response_seconds is not None:
                    buckets[day]["responses"].append(exercise.response_seconds)  # type: ignore[union-attr]
                entry = category_totals.setdefault(exercise.category, {"exercises": 0, "correct": 0})
                entry["exercises"] += 1
                if exercise.correct:
                    entry["correct"] += 1
        elif exercise.abandoned and exercise.asked_at is not None:
            day = exercise.asked_at.astimezone(zone).date()
            if day in buckets:
                buckets[day]["abandoned"] = int(buckets[day]["abandoned"]) + 1
    for event in repository.list_events(1000, None):
        day = event.occurred_at.astimezone(zone).date()
        if day in buckets and event.severity in {"urgent", "attention"}:
            buckets[day]["alerts"] = int(buckets[day]["alerts"]) + 1
            if event.severity == "urgent":
                buckets[day]["urgent"] = int(buckets[day]["urgent"]) + 1

    def avg_response(bucket: dict[str, object]) -> Optional[float]:
        responses = bucket["responses"]  # type: ignore[index]
        return round(sum(responses) / len(responses)) if responses else None

    series = [
        StatsDay(
            date=day.isoformat(),
            exercises=int(bucket["exercises"]),
            exercises_correct=int(bucket["correct"]),
            accuracy=round(int(bucket["correct"]) / int(bucket["exercises"]) * 100, 1) if int(bucket["exercises"]) else 0.0,
            alerts=int(bucket["alerts"]),
            urgent=int(bucket["urgent"]),
            abandoned=int(bucket["abandoned"]),
            movement=int(bucket["movement"]),
            avg_response_seconds=avg_response(bucket),
        )
        for day, bucket in sorted(buckets.items())
    ]
    total_exercises = sum(item.exercises for item in series)
    total_correct = sum(item.exercises_correct for item in series)
    overall_accuracy = round(total_correct / total_exercises * 100, 1) if total_exercises else 0.0
    all_responses = [item.avg_response_seconds for item in series if item.avg_response_seconds is not None]

    def accuracy_of(items: list[StatsDay]) -> Optional[float]:
        total = sum(item.exercises for item in items)
        correct = sum(item.exercises_correct for item in items)
        return (correct / total * 100) if total else None

    half = days // 2
    first, second = accuracy_of(series[:half]), accuracy_of(series[half:])
    if first is None or second is None:
        trend = "sin-datos"
    elif second - first >= 5:
        trend = "mejora"
    elif first - second >= 5:
        trend = "deterioro"
    else:
        trend = "estable"
    categories = [
        StatsCategory(
            category=name,
            exercises=totals["exercises"],
            correct=totals["correct"],
            accuracy=round(totals["correct"] / totals["exercises"] * 100, 1) if totals["exercises"] else 0.0,
        )
        for name, totals in sorted(category_totals.items(), key=lambda item: item[1]["exercises"], reverse=True)
    ]
    return StatsEvolution(
        generated_at=now(), days=series, categories=categories,
        summary=StatsSummary(
            exercises_completed=total_exercises, accuracy=overall_accuracy,
            alerts=sum(item.alerts for item in series), trend=trend,
            abandoned=sum(item.abandoned for item in series),
            movement=sum(item.movement for item in series),
            avg_response_seconds=round(sum(all_responses) / len(all_responses)) if all_responses else None,
        ),
    )


def _openai_response_text(data: dict) -> Optional[str]:
    for item in data.get("output", []) or []:
        for content in item.get("content", []) or []:
            if content.get("text"):
                return str(content["text"]).strip()
    if isinstance(data.get("output_text"), str):
        return data["output_text"].strip()
    return None


def build_stats_insight(evolution: StatsEvolution, days: int) -> tuple[str, str]:
    """Valoración del estado del paciente a partir de las estadísticas (IA o resumen determinista)."""
    summary = evolution.summary
    profile = repository.get_patient_profile()
    patient_name = profile.preferred_name if profile and profile.preferred_name else "el paciente"
    category_text = "; ".join(
        f"{item.category}: {item.exercises} ejercicios, {item.accuracy}% de aciertos"
        for item in evolution.categories
    ) or "sin datos por categoría"
    api_key = os.getenv("AURA_OPENAI_API_KEY") or os.getenv("OPENAI_API_KEY")
    if api_key:
        try:
            payload = json.dumps({
                "model": os.getenv("AURA_OPENAI_MODEL", "gpt-4.1-mini"),
                "instructions": (
                    "Eres Faro, asistente de acompañamiento de personas con problemas de memoria. A partir "
                    "de las estadísticas de ejercicios cognitivos y alertas del paciente, redacta una "
                    "valoración breve (máximo 6 frases, en español, tono cercano y claro) de lo que crees que "
                    "está pasando con el paciente y una recomendación concreta para la familia. No hagas "
                    "diagnósticos médicos ni alarmes sin motivo."
                ),
                "input": (
                    f"Paciente: {patient_name}. Periodo: últimos {days} días.\n"
                    f"Ejercicios completados: {summary.exercises_completed}. Aciertos: {summary.accuracy}%.\n"
                    f"Tiempo medio de respuesta: {summary.avg_response_seconds} s. "
                    f"Sin respuesta (posible frustración): {summary.abandoned}. "
                    f"Ejercicios de movimiento/deporte: {summary.movement}.\n"
                    f"Alertas: {summary.alerts}. Tendencia general: {summary.trend}.\n"
                    f"Por categoría: {category_text}.\n"
                    "Redacta la valoración y la recomendación."
                ),
            }).encode("utf-8")
            request = urllib.request.Request(
                "https://api.openai.com/v1/responses", data=payload, method="POST",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                data = json.loads(response.read().decode("utf-8"))
            text = _openai_response_text(data)
            if text:
                return text, "openai"
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError, OSError):
            pass
    trend_text = {
        "mejora": "una evolución positiva", "deterioro": "un cierto deterioro", "estable": "una evolución estable",
    }.get(summary.trend, "datos todavía insuficientes")
    return (
        f"Valoración automática: en los últimos {days} días {patient_name} completó "
        f"{summary.exercises_completed} ejercicios con un {summary.accuracy}% de aciertos, lo que sugiere "
        f"{trend_text}. Se registraron {summary.alerts} avisos y {summary.abandoned} ejercicios sin respuesta. "
        "Recomendación: mantener una rutina diaria de ejercicios variados (memoria, orientación y movimiento), "
        "acompañar sin presionar y revisar los avisos con la red de cuidados.",
        "summary",
    )


@app.get("/v1/stats/insights", response_model=StatsInsight)
def stats_insights(
    days: int = 30, refresh: bool = False, authorization: Optional[str] = Header(default=None),
) -> StatsInsight:
    """Valoración de la IA sobre la evolución del paciente (con caché de 10 min)."""
    require_auth(authorization)
    cache_key = str(days)
    cached = repository.stats_insights.get(cache_key)
    if cached is not None and not refresh and cached[0] > now() - STATS_INSIGHT_TTL:
        return StatsInsight(insight=cached[1], generated_at=cached[0], generated_by="cache", cached=True)
    evolution = compute_stats(days)
    insight, generated_by = build_stats_insight(evolution, days)
    generated_at = now()
    repository.stats_insights[cache_key] = (generated_at, insight)
    return StatsInsight(insight=insight, generated_at=generated_at, generated_by=generated_by, cached=False)


def calendar_reminder_message(event: CalendarEvent) -> str:
    momento = event.start_at.astimezone(family_zone()).strftime("%H:%M")
    if event.category == "medication":
        return f"Lembrete: {event.title} ás {momento}."
    return f"Acórdache: {event.title} ás {momento}."


def add_months(moment: datetime, months: int) -> datetime:
    index = moment.month - 1 + months
    year = moment.year + index // 12
    month = index % 12 + 1
    day = min(moment.day, calendar.monthrange(year, month)[1])
    return moment.replace(year=year, month=month, day=day)


def next_calendar_occurrence(event: CalendarEvent, reference: datetime) -> Optional[datetime]:
    """Siguiente inicio de un evento recurrente, o None si ya no se repite."""
    interval = max(1, event.recurrence_interval)
    base = event.start_at
    if event.recurrence == "daily":
        candidate = base + timedelta(days=interval)
        while candidate <= reference:
            candidate += timedelta(days=interval)
    elif event.recurrence == "weekly":
        weekdays = sorted({int(day) for day in (event.recurrence_weekdays or []) if 0 <= int(day) <= 6})
        if event.recurrence_weekdays and not weekdays:
            return None
        if weekdays:
            candidate = base
            for _ in range(366 * 2):
                candidate += timedelta(days=1)
                if candidate > reference and candidate.weekday() in weekdays:
                    break
            else:
                return None
        else:
            candidate = base + timedelta(weeks=interval)
            while candidate <= reference:
                candidate += timedelta(weeks=interval)
    elif event.recurrence == "monthly":
        candidate = add_months(base, interval)
        for _ in range(480):
            if candidate > reference:
                break
            candidate = add_months(candidate, interval)
        else:
            return None
    else:
        return None
    if event.recurrence_until is not None and candidate.astimezone(family_zone()).date() > event.recurrence_until:
        return None
    return candidate


def calendar_family_message(event: CalendarEvent) -> str:
    momento = event.start_at.astimezone(family_zone()).strftime("%H:%M")
    return f"Recordatorio de Faro: {event.title} a las {momento}."


def dispatch_calendar_family_reminder(message: str) -> dict:
    """Avisa por WhatsApp a la red de cuidados de un recordatorio de la familia."""
    contacts = enabled_alert_contacts()
    if not contacts:
        return {"status": "no_contact", "recipients_delivered": 0, "recipient_failures": ""}
    deliveries, failures = send_alert_to_contacts(contacts, EmergencyAlertCreate(
        kind="reminder", spoken_message=message, explicit_help_request=False,
        detected_by="Faro",
    ))
    delivered = sum(1 for _, delivery in deliveries if delivery.message_id)
    if failures:
        logging.getLogger("aura.calendar").warning("aviso de agenda no entregado: %s", "; ".join(failures))
    return {
        "status": "sent" if delivered else "test_mode",
        "recipients_delivered": delivered,
        "recipient_failures": "; ".join(failures)[:300],
    }


@app.post("/v1/calendar-events", response_model=CalendarEvent, status_code=201)
def create_calendar_event(
    request: CalendarEventCreate, authorization: Optional[str] = Header(default=None),
) -> CalendarEvent:
    require_auth(authorization)
    event = CalendarEvent(id=uuid4(), created_at=now(), **request.model_dump())
    repository.calendar_events[event.id] = event
    repository.save_calendar_events()
    return event


@app.get("/v1/calendar-events", response_model=list[CalendarEvent])
def list_calendar_events(
    days: int = 30, authorization: Optional[str] = Header(default=None),
) -> list[CalendarEvent]:
    require_auth(authorization)
    limite = now() + timedelta(days=max(1, min(days, 365)))
    events = [
        event for event in repository.calendar_events.values()
        if event.enabled and event.start_at <= limite
    ]
    return sorted(events, key=lambda event: event.start_at)


@app.patch("/v1/calendar-events/{event_id}", response_model=CalendarEvent)
def update_calendar_event(
    event_id: UUID, request: CalendarEventUpdate, authorization: Optional[str] = Header(default=None),
) -> CalendarEvent:
    require_auth(authorization)
    event = repository.calendar_events.get(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail="Calendar event not found")
    changes = request.model_dump(exclude_unset=True)
    if any(field in changes for field in ("start_at", "reminder_minutes_before", "enabled")):
        changes["reminded_at"] = None
    updated = event.model_copy(update=changes)
    repository.calendar_events[event_id] = updated
    repository.save_calendar_events()
    return updated


@app.delete("/v1/calendar-events/{event_id}", status_code=204, response_class=Response)
def delete_calendar_event(event_id: UUID, authorization: Optional[str] = Header(default=None)) -> Response:
    require_auth(authorization)
    repository.calendar_events.pop(event_id, None)
    repository.save_calendar_events()
    return Response(status_code=204)


def run_calendar_tick(reference: Optional[datetime] = None) -> CalendarTickResult:
    reference = medication_reference(reference)
    reminders: list[CalendarReminder] = []
    for event in list(repository.calendar_events.values()):
        if not event.enabled or event.reminded_at is not None:
            continue
        aviso = event.start_at - timedelta(minutes=event.reminder_minutes_before)
        if not (aviso <= reference <= event.start_at + timedelta(minutes=1)):
            continue
        message = calendar_reminder_message(event)
        reminders.append(CalendarReminder(
            event_id=event.id, title=event.title, category=event.category,
            start_at=event.start_at, message=message, for_patient=event.for_patient,
        ))
        delivery: dict = {"status": "queued", "recipients_delivered": 0, "recipient_failures": ""}
        if not event.for_patient:
            delivery = dispatch_calendar_family_reminder(calendar_family_message(event))
        else:
            repository.enqueue_voice_reminder(event.id, message)
        repository.add_event(EventCreate(
            kind="routine", source="backend", severity="info",
            summary=(
                f"Recordatorio de agenda: {event.title} a las "
                f"{event.start_at.astimezone(family_zone()).strftime('%H:%M')}"
            ),
            metadata={"calendar_event_id": str(event.id), "category": event.category,
                      "for_patient": event.for_patient,
                      "family_alert_status": delivery.get("status"),
                      "recipients_delivered": delivery.get("recipients_delivered", 0),
                      "recipient_failures": delivery.get("recipient_failures", "")},
        ))
        next_start = next_calendar_occurrence(event, reference) if event.recurrence != "none" else None
        if next_start is not None:
            repository.calendar_events[event.id] = event.model_copy(
                update={"start_at": next_start, "reminded_at": None}
            )
        else:
            repository.calendar_events[event.id] = event.model_copy(update={"reminded_at": reference})
    repository.save_calendar_events()
    return CalendarTickResult(at=reference, reminders=reminders)


@app.post("/v1/calendar-tick", response_model=CalendarTickResult)
def calendar_tick(
    at: Optional[datetime] = None, authorization: Optional[str] = Header(default=None),
) -> CalendarTickResult:
    require_auth(authorization)
    return run_calendar_tick(at)


GLASSES_NOT_WORN_DEDUP = timedelta(minutes=10)


@app.post("/v1/glasses/not-worn")
def glasses_not_worn(authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    last = repository.last_glasses_not_worn.get("default")
    if last is not None and now() - last < GLASSES_NOT_WORN_DEDUP:
        return {"status": "ignored"}
    repository.last_glasses_not_worn["default"] = now()
    repository.add_event(EventCreate(
        kind="routine", source="glasses", severity="attention",
        summary="El paciente no lleva las gafas puestas", metadata={"glasses_not_worn": True},
    ))
    repository.enqueue_voice_reminder(uuid4(), "Pon las gafas, por favor.")
    return {"status": "reminded"}


def _voice_reminder_response(item: dict) -> VoiceReminder:
    return VoiceReminder(
        event_id=UUID(item["event_id"]), message=item["message"],
        created_at=item["created_at"], kind=item.get("kind") or "reminder",
        id=UUID(str(item["id"])) if item.get("id") else None,
    )


@app.get("/v1/voice-reminders", response_model=list[VoiceReminder])
def list_voice_reminders(
    peek: bool = False, authorization: Optional[str] = Header(default=None),
) -> list[VoiceReminder]:
    """KAN-195: `peek=1` devuelve sin consumir; sin peek mantiene el comportamiento KAN-158."""
    require_auth(authorization)
    items = repository.peek_voice_reminders() if peek else repository.take_voice_reminders()
    return [_voice_reminder_response(item) for item in items]


@app.post("/v1/voice-reminders/claim", response_model=VoiceReminderClaim)
def claim_voice_reminders(authorization: Optional[str] = Header(default=None)) -> VoiceReminderClaim:
    """KAN-195: reserva (peek+lease) sin marcar hablado; confirma despues con /ack."""
    require_auth(authorization)
    items = repository.claim_voice_reminders()
    return VoiceReminderClaim(
        reminders=[_voice_reminder_response(item) for item in items],
        lease_seconds=VOICE_REMINDER_LEASE_SECONDS,
    )


@app.post("/v1/voice-reminders/ack")
def ack_voice_reminders(
    payload: VoiceReminderAck, authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-195: marca como hablado solo lo que se ha reproducido de verdad."""
    require_auth(authorization)
    return {"acked": repository.ack_voice_reminders([str(item) for item in payload.ids])}


@app.post("/v1/voice-reminders/release")
def release_voice_reminders(
    payload: VoiceReminderRelease, authorization: Optional[str] = Header(default=None),
) -> dict:
    """KAN-196: suelta reservas fallidas (sin sesion o reproduccion rota) para reintentarlas."""
    require_auth(authorization)
    return {"released": repository.release_voice_reminders([str(item) for item in payload.ids])}


@app.post("/v1/voice-reminders/{event_id}/retry")
def retry_voice_reminder(event_id: UUID, authorization: Optional[str] = Header(default=None)) -> dict:
    """KAN-169: devuelve a la cola un recordatorio cuya entrega fallo (p. ej. WS caido)."""
    require_auth(authorization)
    if not repository.retry_voice_reminder(event_id):
        raise HTTPException(status_code=404, detail="Reminder not found")
    return {"success": True}


def start_tick_scheduler(interval_seconds: int = 20) -> None:
    """Hilo que ejecuta los ticks periódicamente para que los avisos actúen solos."""

    def loop() -> None:
        stop = threading.Event()
        while not stop.wait(max(15, interval_seconds)):
            try:
                run_medication_tick()
                run_calendar_tick()
                run_exercise_tick()
                check_pending_confirmations()
            except Exception as error:  # noqa: BLE001 - el planificador no debe morir
                logging.getLogger("aura.scheduler").warning("tick error: %s", error)

    threading.Thread(target=loop, daemon=True, name="aura-tick-scheduler").start()


@app.on_event("startup")
def _start_tick_scheduler() -> None:
    if os.getenv("AURA_TICK_SCHEDULER", "1").lower() in {"0", "false", "no", "off"}:
        return
    try:
        interval = int(os.getenv("AURA_TICK_INTERVAL_SECONDS", "20"))
    except ValueError:
        interval = 20
    start_tick_scheduler(interval)


class AcousticDetectionCreate(BaseModel):
    signal: str = Field(min_length=1, max_length=40)
    confidence: float = Field(ge=0, le=1)
    occurred_at: Optional[datetime] = None


class AcousticResponseCreate(BaseModel):
    text: str = Field(min_length=1, max_length=500)
    occurred_at: Optional[datetime] = None


acoustic_listening = EnvironmentalListeningEngine(ListeningConfig())
ACOUSTIC_ALERT_DEDUP = timedelta(minutes=10)


def _acoustic_context(escalation: dict, label: str) -> str:
    """KAN-221: explica en el aviso que sonido se detecto y como respondio el paciente."""
    description = str(escalation.get("description") or "").strip()
    if description:
        return description[:800]
    reason = str(escalation.get("reason") or "").strip()
    pieces = [f"Posible {label}: la IA ha detectado un sonido compatible"]
    if reason == "no_response":
        pieces.append("y el paciente no ha respondido a la comprobación")
    elif reason == "no_visual_confirmation":
        pieces.append("y la cámara no ha podido confirmarlo")
    elif reason:
        pieces.append(f"(motivo: {reason})")
    return " ".join(pieces)[:800]


def dispatch_acoustic_escalation(escalation: dict) -> dict:
    """KAN-207: aviso cauteloso con tipologia, descripcion y ubicacion garantizadas."""
    contacts = enabled_alert_contacts()
    signal = str(escalation.get("signal", ""))
    signal_label = escalation.get("alert_type") or ACOUSTIC_SIGNAL_LABELS.get(signal, signal)
    result = {
        "status": "no_contact", "recipients_attempted": 0, "recipients_delivered": 0,
        "recipient_failures": "", "alert_type": signal_label,
        "description": escalation.get("description", escalation.get("spoken_message", "")),
        "alert_id": None, "latitude": None, "longitude": None, "location_source": None,
    }
    if not contacts:
        return result
    result["recipients_attempted"] = len(contacts)
    deduplication_key = f"acoustic:{signal}:{escalation['reason']}"
    previous = repository.last_auto_alert.get(deduplication_key)
    if previous and previous > now() - ACOUSTIC_ALERT_DEDUP:
        result["status"] = "suppressed_recent"
        return result
    repository.last_auto_alert[deduplication_key] = now()
    alert_request = resolve_alert_location(EmergencyAlertCreate(
        kind=escalation["kind"], alert_type=signal_label,
        spoken_message=escalation["spoken_message"],
        context=_acoustic_context(escalation, signal_label),
        explicit_help_request=escalation["explicit_help_request"],
    ))
    draft = EmergencyAlert(id=uuid4(), created_at=now(), delivery_status="pending", **alert_request.model_dump())
    deliveries, failures = send_alert_to_contacts(contacts, alert_request)
    message_id = next((delivery.message_id for _, delivery in deliveries if delivery.message_id), None)
    delivery_status = "sent" if message_id else ("test_mode" if deliveries else "failed")
    alert = draft.model_copy(update={"delivery_status": delivery_status, "provider_message_id": message_id})
    repository.save_emergency_alert(alert)
    result.update({
        "status": delivery_status,
        "alert_id": str(alert.id),
        "latitude": alert.latitude, "longitude": alert.longitude,
        "location_source": alert.location_source,
    })
    result["recipients_delivered"] = len(deliveries)
    result["recipient_failures"] = " | ".join(failures[:3])
    return result


def _apply_acoustic_outcome(outcome: dict, at: datetime, signal: str) -> dict:
    """Record the acoustic episode in the timeline and dispatch any escalation."""
    label = ACOUSTIC_SIGNAL_LABELS.get(signal, signal)
    action = outcome.get("action")
    if action == "ask":
        repository.add_event(EventCreate(
            kind="episode",
            summary=f"Posible {label}: se pregunta al paciente «{outcome['question']}»",
            source="glasses", severity="attention", occurred_at=at,
            metadata={"acoustic_signal": signal, "acoustic_stage": "check_in",
                      "episode_id": outcome.get("episode_id", "")},
        ))
        outcome["alert"] = None
    elif action == "escalate":
        escalation = outcome["escalation"]
        alert = dispatch_acoustic_escalation(escalation)
        repository.add_event(EventCreate(
            kind="hazard", summary=escalation["spoken_message"], source="glasses",
            severity="urgent", occurred_at=at,
            latitude=alert.get("latitude"), longitude=alert.get("longitude"),
            metadata={"acoustic_signal": escalation["signal"], "acoustic_stage": "escalated",
                      "acoustic_reason": escalation["reason"], "alert_status": alert["status"],
                      "alert_id": alert.get("alert_id") or "",
                      "alert_type": alert.get("alert_type", ""),
                      "alert_description": alert.get("description", ""),
                      "location_included": alert.get("latitude") is not None and alert.get("longitude") is not None,
                      "location_source": alert.get("location_source"),
                      "recipients_attempted": alert["recipients_attempted"],
                      "recipients_delivered": alert["recipients_delivered"]},
        ))
        outcome["alert"] = alert
    elif action == "closed":
        repository.add_event(EventCreate(
            kind="episode",
            summary=f"Posible {label}: el paciente responde que está bien; sin aviso",
            source="glasses", severity="info", occurred_at=at,
            metadata={"acoustic_signal": signal, "acoustic_stage": "reassured",
                      "episode_id": outcome.get("episode_id", ""),
                      "outcome": outcome.get("outcome", "reassured")},
        ))
        outcome["alert"] = None
    return outcome


@app.post("/v1/acoustic-events")
def register_acoustic_event(request: AcousticDetectionCreate, authorization: Optional[str] = Header(default=None)) -> dict:
    """Report an acoustic detection from the glasses and get the next action."""
    require_auth(authorization)
    at = request.occurred_at or now()
    outcome = acoustic_listening.detect(request.signal, request.confidence, at)
    return _apply_acoustic_outcome(outcome, at, request.signal)


@app.post("/v1/acoustic-events/response")
def respond_to_acoustic_check_in(request: AcousticResponseCreate, authorization: Optional[str] = Header(default=None)) -> dict:
    """Register the patient's answer to the check-in question."""
    require_auth(authorization)
    at = request.occurred_at or now()
    signal = acoustic_listening.active_episode.signal if acoustic_listening.active_episode else ""
    outcome = acoustic_listening.respond(request.text, at)
    return _apply_acoustic_outcome(outcome, at, signal)


@app.post("/v1/acoustic-events/tick")
def tick_acoustic_listening(authorization: Optional[str] = Header(default=None)) -> dict:
    """Advance time-based logic (response timeout and limited retries)."""
    require_auth(authorization)
    at = now()
    signal = acoustic_listening.active_episode.signal if acoustic_listening.active_episode else ""
    outcome = acoustic_listening.tick(at)
    return _apply_acoustic_outcome(outcome, at, signal)


@app.get("/v1/acoustic-episodes")
def list_acoustic_episodes(authorization: Optional[str] = Header(default=None)) -> dict:
    require_auth(authorization)
    active = acoustic_listening.active_episode
    return {
        "active": active.snapshot() if active else None,
        "history": [episode.snapshot() for episode in reversed(acoustic_listening.history)],
    }


ACOUSTIC_CAPTURE_SIGNALS = {
    "low": {"fall", "scream"},
    # KAN-79: un golpe de puerta entra como ruido; con sensibilidad media ya se manda foto
    # del ojo para comprobar si la puerta ha quedado abierta o la persona se marcha.
    "medium": {"fall", "scream", "cry", "cough", "noise"},
    "high": {"fall", "scream", "cry", "cough", "noise", "shout"},
}
ACOUSTIC_CAPTURE_COOLDOWN = timedelta(minutes=2)
_last_acoustic_capture: dict = {"at": None}


def maybe_request_acoustic_capture(events: list) -> Optional[str]:
    """KAN-187: un sonido relevante dispara una foto del ojo (como las gafas)."""
    signals = {getattr(event, "signal", "") for event in events}
    if not signals:
        return None
    patrol = load_camera_patrol()
    allowed = ACOUSTIC_CAPTURE_SIGNALS.get(patrol.sensitivity, ACOUSTIC_CAPTURE_SIGNALS["medium"])
    if not signals & allowed:
        return None
    with _camera_eye_lock:
        moment = now()
        last = _last_acoustic_capture.get("at")
        if last is not None and moment - last < ACOUSTIC_CAPTURE_COOLDOWN:
            return None
        request_id = uuid4().hex
        _camera_capture.update({
            "request_id": request_id, "requested_at": moment, "fulfilled_at": None,
        })
        _last_acoustic_capture["at"] = moment
    print(f"Acoustic capture requested ({', '.join(sorted(signals))}, sensibilidad {patrol.sensitivity})", flush=True)
    return request_id


@app.post("/v1/acoustic-audio")
async def analyze_acoustic_audio(
    request: Request,
    occurred_at: Optional[datetime] = None,
    authorization: Optional[str] = Header(default=None),
) -> dict:
    """Analyse a WAV chunk captured by the glasses and run the listening engine.

    The body is the raw WAV file (PCM). Each detected acoustic event is fed to
    the same engine used by ``/v1/acoustic-events`` so a single isolated sound
    never alerts, while a repeated pattern asks once and escalates only when
    appropriate.
    """
    require_auth(authorization)
    data = await request.body()
    if not data:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="audio vacío")
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="audio demasiado grande")
    try:
        events, duration, sample_rate = analyze_wav(data)
    except AudioFormatError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    started_at = occurred_at or (now() - timedelta(seconds=duration))
    outcomes = feed_engine(acoustic_listening, events, started_at)
    capture_requested = maybe_request_acoustic_capture(events)
    applied = []
    for event, outcome in zip(events, outcomes):
        at = started_at + timedelta(seconds=event.offset_seconds)
        applied.append({
            "event": event.as_dict(),
            "outcome": _apply_acoustic_outcome(outcome, at, event.signal),
        })
    return {
        "sample_rate": sample_rate,
        "duration_seconds": round(duration, 3),
        "events": [event.as_dict() for event in events],
        "results": applied,
        "capture_requested": capture_requested,
    }
