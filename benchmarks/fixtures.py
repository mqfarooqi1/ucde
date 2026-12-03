"""Synthetic event history and question labels independent of search results."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from random import Random


NOW = datetime(2026, 8, 1, tzinfo=timezone.utc)
ARCHIVED_REPORT = "2024-01-15T00:00:00Z"
PRE_CORRECTION_OBSERVATIONS = "2023-12-31T23:59:59Z"
REPORT_OBSERVATIONS = "2026-01-01T00:00:00Z"


@dataclass(frozen=True)
class Event:
    id: str
    revision: int
    recorded_at: str
    observed_at: str
    text: str
    subject: str
    variable: str
    method: str
    scale: str
    context: dict[str, str]
    confidence: float
    importance: float
    source: str
    locator: str
    retracted: bool = False


@dataclass(frozen=True)
class Question:
    cohort: str
    domain: str
    question_type: str
    query: str
    subject: str
    variable: str
    method: str
    scale: str
    context: dict[str, str]
    grades: dict[tuple[str, int], int]
    known_at: str | None = None
    observed_before: str | None = None
    target_at: str | None = None

    @property
    def name(self) -> str:
        return f"{self.cohort}/{self.question_type}"


def scope_matches(event, question: Question) -> bool:
    return (
        all(getattr(event, key) == getattr(question, key)
            for key in ("subject", "variable", "method", "scale"))
        and all(event.context.get(key) == value for key, value in question.context.items())
    )


def snapshot(events: list[Event], question: Question) -> dict[str, Event]:
    """Construct the latest recorded state from the fixture event stream."""
    cutoff = question.known_at or NOW.strftime("%Y-%m-%dT%H:%M:%SZ")
    versions = {}
    for event in events:
        if event.recorded_at <= cutoff:
            versions[event.id] = event
    return versions


def eligible_snapshot(events: list[Event], question: Question) -> dict[str, Event]:
    return {
        identifier: event for identifier, event in snapshot(events, question).items()
        if not event.retracted and scope_matches(event, question)
        and (question.observed_before is None or event.observed_at <= question.observed_before)
    }


def build_workload(seed: int, cohorts: int) -> tuple[list[Event], list[Question]]:
    rng = Random(seed)
    events = []
    cases = []
    for index in range(cohorts):
        domain = "assay" if index % 3 == 2 else "wheat"
        prefix = f"{domain}-{index:02}"
        if domain == "wheat":
            topic, subject, method, scale = "grain yield", f"line-{index:02}", "weighed-harvest", "kg/plot"
            other_method, other_scale = "visual-estimate", "t/ha"
            environment = "dryland" if index % 2 == 0 else "irrigated"
            other_environment = "irrigated" if environment == "dryland" else "dryland"
        else:
            topic, subject, method, scale = "reference fluorescence", f"reference-{index:02}", "plate-reader-a", "RFU"
            other_method, other_scale = "plate-reader-b", "relative-ratio"
            environment = "bench-a" if index % 2 == 0 else "bench-b"
            other_environment = "bench-b" if environment == "bench-a" else "bench-a"
        context = {"trial": prefix, "environment": environment, "source_collection": f"{prefix}-ledger"}
        marker = f"receipt{index:03}x"

        rows = (
            ("early", "2022-06-11", "independent earlier measurement", 0.91),
            ("season-primary", "2023-06-12", "validated season measurement and checklist", 0.92),
            ("season-replicate", "2023-07-21", "independent replicate measurement", 0.88),
            ("season-note", "2023-06-15", "tentative summary, follow up required", 0.32),
            ("adjusted", "2023-06-16", "individual measurement included in archived report", 0.82),
            ("withdrawn", "2023-06-17", "second measurement included in archived report", 0.78),
            ("bridge", "2024-05-28", f"independent bridge measurement, receipt {marker}", 0.88),
            ("last-replicate", "2025-09-29", "verified recent replicate", 0.83),
            ("last-primary", "2025-10-05", "verified recent primary measurement", 0.93),
            ("routine-note", "2025-10-17", "recent checklist and preliminary observation", 0.46),
            ("after-report", "2026-07-22", "later verified measurement", 0.83),
        )
        originals = {}
        for label, day, note, confidence in rows:
            framing = rng.choice(("study entry", "manually reviewed worksheet", "record excerpt", "lab or field log"))
            lead = topic if rng.random() < 0.65 else f"{topic} {topic}"
            event = Event(
                id=f"{prefix}-{label}", revision=1, recorded_at=f"{day}T19:00:00Z",
                observed_at=f"{day}T09:00:00Z", text=f"{lead} {note}. {framing}.",
                subject=subject, variable=topic, method=method, scale=scale, context=context,
                confidence=min(1.0, max(0.0, confidence + rng.uniform(-0.1, 0.1))),
                importance=round(rng.uniform(0.45, 0.85), 3),
                source=f"synthetic://{prefix}/log-v1", locator=f"observations:{label}",
            )
            events.append(event)
            originals[label] = event

        # These high-overlap rows make a missing hard selector observable.
        template = originals["season-primary"]
        for label, updates in (
            ("wrong-method", {"method": other_method}),
            ("wrong-scale", {"scale": other_scale}),
            ("wrong-environment", {"context": {**context, "environment": other_environment}}),
            ("wrong-subject", {"subject": f"other-{subject}"}),
            ("wrong-source", {"context": {**context, "source_collection": "alternate-notebook"}}),
        ):
            events.append(replace(
                template, id=f"{prefix}-{label}", text=f"{topic} {topic} {topic} measurement",
                source=f"synthetic://{prefix}/alternates", locator=f"observations:{label}", **updates,
            ))
        # The archive contained both revisions below before the changes were recorded.
        events.append(replace(
            originals["adjusted"], revision=2, recorded_at="2024-03-22T12:00:00Z",
            context={**context, "environment": other_environment},
            text=f"{topic} corrected environment attribution after record review",
            source=f"synthetic://{prefix}/correction-log", locator="amendments:adjusted",
        ))
        events.append(replace(
            originals["withdrawn"], revision=2, recorded_at="2024-04-02T12:00:00Z", retracted=True,
            source=f"synthetic://{prefix}/correction-log", locator="amendments:withdrawn",
        ))

        def question(kind: str, labels: dict[str, int], query: str = topic, **overrides) -> Question:
            fields = {
                "cohort": prefix, "domain": domain, "question_type": kind, "query": query,
                "subject": subject, "variable": topic, "method": method, "scale": scale,
                "context": context, "observed_before": REPORT_OBSERVATIONS,
                "grades": {(f"{prefix}-{label}", 1): grade for label, grade in labels.items()},
            }
            return Question(**(fields | overrides))

        # Grade 3 answers the question directly. Grade 2 corroborates it.
        # Grade 1 supplies useful context. Unjudged rows are treated as irrelevant.
        cases.extend((
            question(
                "season-reference", {"season-primary": 3, "season-replicate": 2, "season-note": 1},
                target_at="2023-06-15T00:00:00Z",
            ),
            question(
                "historical-audit", {"adjusted": 3, "withdrawn": 3, "season-primary": 2},
                known_at=ARCHIVED_REPORT, observed_before=PRE_CORRECTION_OBSERVATIONS,
            ),
            question(
                "current-audit", {"season-primary": 3, "season-replicate": 2, "season-note": 1},
                observed_before=PRE_CORRECTION_OBSERVATIONS,
            ),
            question(
                "corrected-attribution", {}, context={**context, "environment": other_environment},
                grades={(f"{prefix}-adjusted", 2): 3, (f"{prefix}-wrong-environment", 1): 1},
                query=f"{topic} environment",
            ),
            question("cross-season", {"early": 3, "bridge": 3, "last-primary": 3, "season-replicate": 2}),
            question("recent-report", {"last-primary": 3, "last-replicate": 2, "routine-note": 1}),
            question("source-receipt", {"bridge": 3}, query=marker),
            question("method-specific", {"wrong-method": 3}, method=other_method),
            question("missing-context", {}, context={**context, "environment": "unrecorded-environment"}),
            question("missing-lexeme", {}, query=f"unrecordedmarker{index:03}x"),
        ))

    events.sort(key=lambda event: (event.recorded_at, event.id))
    # Give independent fixture events distinct recording instants before computing the oracle.
    last_recorded = datetime.min.replace(tzinfo=timezone.utc)
    for index, event in enumerate(events):
        instant = max(datetime.fromisoformat(event.recorded_at), last_recorded + timedelta(microseconds=1))
        events[index] = replace(event, recorded_at=instant.isoformat().replace("+00:00", "Z"))
        last_recorded = instant
    for case in cases:
        eligible = eligible_snapshot(events, case)
        if any(identifier not in eligible or eligible[identifier].revision != revision
               for identifier, revision in case.grades):
            raise ValueError(f"Question labels refer to ineligible evidence in {case.name}")
    return events, cases
