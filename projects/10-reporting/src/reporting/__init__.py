"""Outbound funnel reporting that reconciles (project 10)."""

__version__ = "0.1.0"

from .abtest import ABTest, Arm, Comparison, ab_test, two_proportion_z
from .cost import CostPerMeeting, SpendError, SpendLine, cost_per_meeting, parse_spend_line
from .events import (
    Event,
    EventError,
    EventLog,
    hubspot_meeting_outcome,
    instantly_interest_event,
    normalise_lead_key,
    parse_event,
)
from .funnel import Funnel, FunnelRow, Rate, funnel
from .leads import UNKNOWN, LeadRow, LeadTable, build_lead_table
from .reconcile import Reconciliation, ReconLine, VendorAggregate, reconcile

__all__ = [
    "ABTest",
    "Arm",
    "Comparison",
    "CostPerMeeting",
    "UNKNOWN",
    "Event",
    "EventError",
    "EventLog",
    "Funnel",
    "FunnelRow",
    "LeadRow",
    "LeadTable",
    "Rate",
    "ReconLine",
    "Reconciliation",
    "SpendError",
    "SpendLine",
    "VendorAggregate",
    "ab_test",
    "build_lead_table",
    "cost_per_meeting",
    "funnel",
    "hubspot_meeting_outcome",
    "instantly_interest_event",
    "normalise_lead_key",
    "parse_event",
    "parse_spend_line",
    "reconcile",
    "two_proportion_z",
]
