"""Call tasks that live beside the sequence, never in front of it."""

from calls.aircall import AircallQueueClient, apply_plan, basic_auth, sync_queues
from calls.aircall_voice import AircallVoiceProvider
from calls.consent import ConsentPolicy, ConsentRecord
from calls.dispositions import TagMap, apply_disposition, parse_aircall
from calls.hold import Hold, HoldBook, HoldPlanner, OutboxItem, SequenceRef
from calls.phone import normalise_phone
from calls.queue import PhoneMap, QueueEntry, QueuePlan, plan_queue_sync
from calls.store import CallStore
from calls.tasks import (
    CallTask,
    EngagementEvent,
    Lead,
    TaskEngine,
    TransitionError,
    TriggerRules,
)
from calls.voice import FakeVoiceProvider, VoiceDispatcher, VoiceProvider

__version__ = "0.0.29"

__all__ = [
    "AircallQueueClient",
    "AircallVoiceProvider",
    "CallStore",
    "CallTask",
    "ConsentPolicy",
    "ConsentRecord",
    "EngagementEvent",
    "FakeVoiceProvider",
    "Hold",
    "HoldBook",
    "HoldPlanner",
    "Lead",
    "OutboxItem",
    "PhoneMap",
    "QueueEntry",
    "QueuePlan",
    "SequenceRef",
    "TagMap",
    "TaskEngine",
    "TransitionError",
    "TriggerRules",
    "VoiceDispatcher",
    "VoiceProvider",
    "apply_disposition",
    "apply_plan",
    "basic_auth",
    "normalise_phone",
    "parse_aircall",
    "plan_queue_sync",
    "sync_queues",
]
