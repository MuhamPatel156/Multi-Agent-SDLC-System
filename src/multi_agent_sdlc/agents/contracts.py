from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class RequirementItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    statement: str = Field(min_length=8, max_length=4000)
    source: str = Field(min_length=1, max_length=1000)
    acceptance_criteria: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    verification_method: Literal["TEST", "INSPECTION", "ANALYSIS", "DEMONSTRATION"]

    @field_validator("id", "statement", "source")
    @classmethod
    def reject_whitespace_only(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Value must contain non-whitespace characters")
        return value

    @field_validator("acceptance_criteria")
    @classmethod
    def reject_blank_criteria(cls, values: list[str]) -> list[str]:
        if any(not value.strip() for value in values):
            raise ValueError("Acceptance criteria must not be blank")
        return values


class EvidenceReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["source", "artifact"]
    ref: str = Field(min_length=1, max_length=500)

    @field_validator("ref")
    @classmethod
    def reject_empty_reference(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Evidence reference must not be blank")
        return value


class WorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    requirements: list[RequirementItem] = Field(min_length=1)
    evidence: list[EvidenceReference] = Field(min_length=1)


class EstimateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_item: str = Field(min_length=1, max_length=200)
    effort_hours: float = Field(gt=0, le=100_000)
    confidence: float = Field(ge=0, le=1)


class RiskItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=8, max_length=2000)
    likelihood: int = Field(ge=1, le=5)
    impact: int = Field(ge=1, le=5)
    mitigation: str = Field(min_length=1, max_length=2000)


class MilestoneItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    duration_days: int = Field(gt=0, le=3650)


class PlanningDependency(BaseModel):
    model_config = ConfigDict(extra="forbid")
    work_item: str = Field(min_length=1, max_length=200)
    depends_on: str = Field(min_length=1, max_length=200)


class FeasibilityAssessment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["FEASIBLE", "CONDITIONAL", "NOT_FEASIBLE"]
    rationale: str = Field(min_length=1, max_length=2000)


class PlanningWorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    estimates: list[EstimateItem] = Field(min_length=1)
    milestones: list[MilestoneItem] = Field(min_length=1)
    risks: list[RiskItem] = Field(min_length=1)
    dependencies: list[PlanningDependency]
    feasibility: FeasibilityAssessment
    evidence: list[EvidenceReference] = Field(min_length=1)


class DesignDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    decision: str = Field(min_length=1, max_length=1000)
    rationale: str = Field(min_length=1, max_length=2000)
    alternatives: list[str] = Field(min_length=1)
    requirement_refs: list[str] = Field(default_factory=list)


class ComponentDesign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    responsibility: str = Field(min_length=1, max_length=2000)


class DataEntityDesign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    fields: list[str] = Field(min_length=1)


class ApiContractDesign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(min_length=1, max_length=500)
    purpose: str = Field(min_length=1, max_length=1000)


class SecurityControlDesign(BaseModel):
    model_config = ConfigDict(extra="forbid")
    control: str = Field(min_length=1, max_length=500)
    threat: str = Field(min_length=1, max_length=1000)


class SystemDesignWorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    design_decisions: list[DesignDecision] = Field(min_length=1)
    components: list[ComponentDesign] = Field(min_length=1)
    data_entities: list[DataEntityDesign] = Field(min_length=1)
    api_contracts: list[ApiContractDesign] = Field(min_length=1)
    security_controls: list[SecurityControlDesign] = Field(min_length=1)
    evidence: list[EvidenceReference] = Field(min_length=1)


class DevelopmentChangeProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str = Field(min_length=1, max_length=500)
    summary: str = Field(min_length=1, max_length=1000)
    content: str = Field(min_length=1, max_length=60000)

    @field_validator("content", mode="before")
    @classmethod
    def _strip_outer_markdown_fence(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        import re

        stripped = value.strip()
        if not stripped.startswith("```"):
            return value
        match = re.match(r"^```[A-Za-z0-9_+-]*\r?\n(.*?)\r?\n```(?:\s|$)", stripped, re.DOTALL)
        if match:
            return match.group(1).strip() + "\n"
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip() + "\n" if lines else value


class DevelopmentCheckEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    status: Literal["PASS", "FAIL", "NOT_RUN"]
    evidence: str = Field(min_length=1, max_length=2000)


class DevelopmentWorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    proposed_changes: list[DevelopmentChangeProposal] = Field(min_length=1)
    checks: list[DevelopmentCheckEvidence] = Field(min_length=1)
    evidence: list[EvidenceReference] = Field(min_length=1)


class TestCaseProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=1, max_length=64)
    category: Literal[
        "FUNCTIONAL", "INTEGRATION", "SECURITY", "PERFORMANCE", "RELIABILITY", "REGRESSION"
    ]
    requirement_ref: str = Field(min_length=1, max_length=500)
    scenario: str = Field(min_length=1, max_length=2000)
    expected_result: str = Field(min_length=1, max_length=2000)
    defect_severity_if_failed: Literal["BLOCKER", "MAJOR", "MINOR"]


class TestingWorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    test_cases: list[TestCaseProposal] = Field(min_length=1)
    execution_status: Literal["NOT_RUN"]
    evidence: list[EvidenceReference] = Field(min_length=1)


class DeploymentConfigProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    value: str = Field(min_length=1, max_length=2000)


class ReleaseCheckProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    status: Literal["NOT_RUN"]
    evidence: str = Field(min_length=1, max_length=1000)


class RollbackStepProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: int = Field(ge=1, le=50)
    action: str = Field(min_length=1, max_length=1000)
    trigger: str = Field(min_length=1, max_length=1000)


class DeploymentWorkerResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    infrastructure_config: list[DeploymentConfigProposal] = Field(min_length=1)
    release_checks: list[ReleaseCheckProposal] = Field(min_length=1)
    rollback_steps: list[RollbackStepProposal]
    required_approvals: list[str]
    execution_status: Literal["NOT_RUN"]
    evidence: list[EvidenceReference] = Field(min_length=1)


class SemanticFinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: str = Field(min_length=1, max_length=128)
    severity: Literal["MINOR", "INFORMATIONAL", "MAJOR", "CRITICAL"]
    status: Literal["PASS", "WARNING", "NEEDS_HUMAN_REVIEW"]
    description: str = Field(min_length=1, max_length=2000)
    evidence_ref: str = Field(min_length=1, max_length=500)


class SemanticEvaluationResult(BaseModel):
    model_config = ConfigDict(extra="allow")
    overall_status: Literal["PASS", "WARNING", "NEEDS_HUMAN_REVIEW"]
    summary: str = Field(min_length=1, max_length=2000)
    findings: list[SemanticFinding] = Field(default_factory=list)


class JudgeEvidenceCitation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(min_length=1, max_length=64)
    ref: str = Field(min_length=1, max_length=500)
    detail: str = Field(min_length=1, max_length=1000)


class JudgeLLMAnalysis(BaseModel):
    model_config = ConfigDict(extra="forbid")
    responsibility: Literal["A_AT_FAULT", "B_AT_FAULT", "BOTH_AT_FAULT", "INCONCLUSIVE"]
    human_review_required: bool
    root_cause: str = Field(min_length=1, max_length=2000)
    analysis_summary: str = Field(min_length=1, max_length=2000)
    cited_evidence: list[JudgeEvidenceCitation] = Field(default_factory=list)


class JudgeReport(BaseModel):
    model_config = ConfigDict(extra="allow")
    responsibility: Literal["A_AT_FAULT", "B_AT_FAULT", "BOTH_AT_FAULT", "INCONCLUSIVE"]
    strategy: Literal["SEQUENTIAL", "PARALLEL", "HYBRID"]
    dependency_graph_valid: bool
    human_review_required: bool
    analysis_summary: str = Field(min_length=1, max_length=2000)
    evidence_refs: list[dict] = Field(default_factory=list)
    task_ids: list[str] = Field(min_length=1)
    root_cause: str = ""
    affected_departments: list[str] = Field(default_factory=list)
    recommended_order: list[str] = Field(default_factory=list)
    evidence_count: int = 0


class StageDecision(BaseModel):
    transition_permitted: bool
    gate_results: dict[str, bool]
    blocking_reasons: list[str] = Field(default_factory=list)
