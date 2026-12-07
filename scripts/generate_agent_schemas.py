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
    schemas["tools"] = {"schema_version": "agent.tools/1", "tools": tool_definitions()}
    for name, payload in schemas.items():
        (directory / f"agent_{name}.v1.json").write_text(
            json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
