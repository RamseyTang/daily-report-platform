"""Pure guard: research projections/assessments cannot be ordinary apply payloads."""
import json

PURPOSE = "historical_research_only"


def reject_historical_execution_payload(value):
    if isinstance(value, dict):
        types = {"historical_research_projection", "historical_research_assessment", "historical_research_input"}
        if value.get("purpose") == PURPOSE or any(isinstance(value.get(key), str) and value[key] in types for key in ("artifact_type", "result_type")):
            raise ValueError("历史研究投影/评估仅供研究，不能提交或应用为正式决策、实盘建议或正式复盘")
        for child in value.values():
            reject_historical_execution_payload(child)
    elif isinstance(value, list):
        for child in value:
            reject_historical_execution_payload(child)
    elif isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return
        reject_historical_execution_payload(parsed)
