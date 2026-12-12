from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass
class MoodState:
    values: dict[str, float]
    updated_at: datetime

class MoodEngine:
    def __init__(self, persona: dict[str, Any]) -> None:
        self.config = persona["mood"]
        self.persona = persona

    def update(self, state: MoodState, event: str) -> MoodState:
        now = datetime.now(UTC)

        hours = max((now - state.updated_at).total_seconds() / 3600, 0)
        decay = float(self.config.get("decay_per_hour", 0.08))

        updated = {}
        baseline = self.config["baseline"]

        for key, current in state.values.items():
            updated[key] = current + (baseline.get(key, 0.0) - current) * min(decay * hours, 1.0)

        for key, delta in self.config.get("event_weights", {}).get(event, {}).items():
            updated[key] = max(-1.0, min(1.0, updated.get(key, 0.0) + delta))

        for key, delta in self._cycle_modifier(now).items():
            if key in updated:
                updated[key] = max(-1.0, min(1.0, updated[key] + delta))

        return MoodState(updated, now)

    def _cycle_modifier(self, now: datetime) -> dict[str, float]:
        cfg = self.persona.get("biological_cycle", {})

        if not cfg.get("enabled") or self.persona.get("profile", {}).get("gender") != "female":
            return {}

        cycle_days = max(1, int(cfg.get("cycle_days", 28)))
        offsets = {
            str(phase): int(day)
            for phase, day in (cfg.get("phase_offsets_days") or {}).items()
        }
        if not offsets:
            # Reasonable defaults when a persona omits explicit phase offsets.
            offsets = {"menstrual": 0, "follicular": 6, "ovulatory": 14, "luteal": 16}

        anchor = self._cycle_anchor(cfg, cycle_days)
        today = self._persona_date(now)
        phase_day = (today - anchor).days % cycle_days

        phase = max(
            (item for item in offsets.items() if item[1] <= phase_day),
            key=lambda item: item[1],
        )[0]

        return cfg.get("modifiers", {}).get(phase, {})

    def _persona_date(self, now: datetime) -> date:
        """Calendar date in the persona's timezone (not the server's)."""
        tz_name = (self.persona.get("profile") or {}).get("timezone")
        if tz_name:
            try:
                return now.astimezone(ZoneInfo(tz_name)).date()
            except (ZoneInfoNotFoundError, ValueError):
                pass
        return now.date()

    def _cycle_anchor(self, cfg: dict[str, Any], cycle_days: int) -> date:
        """Return the date that phase offsets are measured from.

        A persona may pin ``anchor_date`` (ISO date of a known cycle start).
        Otherwise use a stable per-persona offset from a fixed epoch, so the
        cycle does not reset on the 1st of every month and two personas do not
        share the same phase.
        """
        configured = cfg.get("anchor_date") or cfg.get("last_period_start")
        if configured:
            try:
                return date.fromisoformat(str(configured))
            except ValueError:
                pass

        identity = str(self.persona.get("id") or "persona")
        digest = int.from_bytes(identity.encode("utf-8"), "big", signed=False)
        offset = digest % cycle_days
        return date(2024, 1, 1) - timedelta(days=offset)
