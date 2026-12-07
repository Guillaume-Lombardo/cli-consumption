"""Usage report options shared with the CLI without loading the aggregation layer."""

from enum import StrEnum


class ReportView(StrEnum):
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"
    SESSION = "session"


class Breakdown(StrEnum):
    MODEL = "model"
    PROVIDER = "provider"
    PROJECT = "project"
    MACHINE = "machine"
