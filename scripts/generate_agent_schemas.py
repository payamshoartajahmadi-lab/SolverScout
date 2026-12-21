"""Export the versioned agent schemas from their runtime contracts."""
from pathlib import Path
import json

from p_mc_optimizer.agent.contracts import (
    AgentProblem, AgentReportSnapshot, AskUser, Budget, CreateJob, ExecutableProblem, Final, ToolResult, tool_definitions,
)


def main():
    directory = Path(__file__).resolve().parents[1] / "schemas"
    models = {"problem": AgentProblem, "executable_problem": ExecutableProblem,
              "report": AgentReportSnapshot, "question": AskUser,
              "budget": Budget, "create_job": CreateJob, "final": Final, "tool_result": ToolResult}
    schemas = {name: model.model_json_schema() for name, model in models.items()}
    defaults = tool_definitions()
    by_name = {item["function"]["name"]: item for item in defaults}
    adaptive = [item for item in tool_definitions(configuration_policy="ela_de_v1")
                if by_name.get(item["function"]["name"]) != item]
    schemas["tools"] = {"schema_version": "agent.tools/1", "tools": defaults,
                        "policy_overrides": {"ela_de_v1": adaptive}}
    for name, payload in schemas.items():
        (directory / f"agent_{name}.v1.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
