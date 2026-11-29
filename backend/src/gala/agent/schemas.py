"""Strict schemas for the four roles. References are run-local aliases."""

from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from gala.models import Contract

SCHEMA_VERSION = "glide.agent-report.v1"
PROMPT_VERSION = "m3.prompts.v1"
SELECTOR_VERSION = "m3.selector.v1"
OUTBOUND_VERSION = "m3.outbound.v1"
FACT_VERSION = "m3.facts.v1"

EntityAlias = Annotated[str, StringConstraints(pattern=r"^S[0-9]{3,5}$")]
FactAlias = Annotated[str, StringConstraints(pattern=r"^E[0-9]{5}$")]
EdgeAlias = Annotated[str, StringConstraints(pattern=r"^G[0-9]{3,5}$")]
Score = Annotated[float, Field(ge=0, le=1)]
FactAliases = Annotated[list[FactAlias], Field(max_length=12)]
Mechanism = Literal["unknown", "cpu_saturation", "memory_pressure", "server_errors",
                    "server_latency", "dependency_impact"]
Gap = Literal["insufficient_metrics", "insufficient_traces", "insufficient_logs",
              "scope_uncertain", "identity_conflict", "timing_uncertain", "counterevidence_unresolved"]
Gaps = Annotated[list[Gap], Field(max_length=7)]
Action = Literal["inspect_resources", "inspect_server_errors", "inspect_dependencies",
                 "review_capacity", "reproduce_in_test", "improve_monitoring", "add_regression_test",
                 "collect_evidence"]


class Candidate(Contract):
    entity: EntityAlias
    mechanism: Mechanism
    score: Score
    fact_ids: FactAliases


class Consolidation(Contract):
    candidates: list[Candidate] = Field(max_length=12)


class ThresholdClaim(Contract):
    fact_id: FactAlias
    value: float = Field(ge=0)


class Investigation(Contract):
    entity: EntityAlias
    mechanism: Mechanism
    score: Score
    support_ids: FactAliases
    counter_fact_ids: FactAliases = Field(default_factory=list)
    gaps: Gaps = Field(default_factory=list)
    threshold: ThresholdClaim | None = None


class FinalCandidate(Candidate):
    counter_fact_ids: FactAliases = Field(default_factory=list)
    gaps: Gaps = Field(default_factory=list)
    threshold: ThresholdClaim | None = None


class Impact(Contract):
    source: EntityAlias
    target: EntityAlias
    edge: EdgeAlias


class Synthesis(Contract):
    candidates: list[FinalCandidate] = Field(max_length=14)
    impacts: list[Impact] = Field(default_factory=list, max_length=8)
    conflicts: FactAliases = Field(default_factory=list)
    gaps: Gaps = Field(default_factory=list)


class Suggestion(Contract):
    entity: EntityAlias
    category: Literal["mitigate", "repair", "prevent"]
    action: Action
    fact_ids: FactAliases = Field(min_length=1)


class Remediation(Contract):
    suggestions: list[Suggestion] = Field(max_length=9)
