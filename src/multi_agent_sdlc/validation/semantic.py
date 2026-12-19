from pydantic import ValidationError

from multi_agent_sdlc.agents.contracts import SemanticEvaluationResult
from multi_agent_sdlc.agents.provider import ModelGateway


class AISemanticEvaluator:
    """Layer 2 bounded AI semantic validator; supplements without overriding hard blockers."""

    def __init__(self, gateway: ModelGateway | None = None) -> None:
        self.gateway = gateway

    def evaluate(self, department_code: str, context_payload: dict) -> list[dict[str, str]]:
        if not context_payload:
            return []
        gateway = self.gateway or ModelGateway(max_calls=1)
        try:
            raw = gateway.evaluate_semantic(department_code, context_payload)
            parsed = SemanticEvaluationResult.model_validate(raw)
        except (RuntimeError, ValueError, ValidationError) as exc:
            return [
                {
                    "check_id": "ai_semantic_unavailable",
                    "method": "ai_semantic",
                    "severity": "MINOR",
                    "status": "NEEDS_HUMAN_REVIEW",
                    "description": f"AI semantic evaluator could not complete: {str(exc)[:200]}",
                    "evidence_ref": f"department:{department_code}",
                }
            ]
        return [
            {
                "check_id": item.check_id,
                "method": "ai_semantic",
                "severity": item.severity,
                "status": item.status,
                "description": item.description,
                "evidence_ref": item.evidence_ref,
            }
            for item in parsed.findings
        ]
