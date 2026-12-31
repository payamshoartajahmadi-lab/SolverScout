"""Public contracts for the native tool-calling engine."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, model_validator

from .problems import AgentProblem
from .problems.executable import EXECUTABLE_SCHEMA_VERSION, ExecutableProblem
from .problems.structured_solver import AssignmentTemplate


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


Ref = Annotated[str, Field(min_length=1, max_length=160)]
Positive = Annotated[float, Field(gt=0)]
Seed = Annotated[int, Field(ge=0, le=2**32 - 1)]


class Budget(Contract):
    model_calls: int = Field(20, ge=1, le=100)
    tool_invocations: int = Field(40, ge=1, le=200)
    search_invocations: int = Field(4, ge=1, le=40)
    fresh_documents: int = Field(8, ge=1, le=80)
    python_invocations: int = Field(8, ge=1, le=40)
    output_tokens: int = Field(4096, ge=1, le=8192)
    context_characters: int = Field(64000, ge=1000, le=64000)
    active_seconds: float = Field(600, gt=0, le=3600)
    compute_seconds: float = Field(180, gt=0, le=1800)
    verification_reserve_seconds: float = Field(10, gt=0, le=180)
    per_tool_seconds: float = Field(60, gt=0, le=60)
    model_timeout_seconds: float = Field(90, gt=0, le=90)
    objective_evaluations: int | None = Field(None, ge=1, le=1000000)

    @model_validator(mode="after")
    def validate_reserve(self):
        if self.verification_reserve_seconds >= self.compute_seconds:
            raise ValueError("Verification reserve must be below total compute time")
        return self


class ListCapabilities(Contract):
    query: str | None = Field(None, max_length=300)
    problem_ref: Ref | None = None
    cursor: Ref | None = None
    limit: int = Field(50, ge=1, le=100)


class SearchSources(Contract):
    query: str = Field(min_length=1, max_length=500)
    mode: Literal["local", "web", "auto"] = "auto"
    source_ids: list[Ref] = Field(default_factory=list, max_length=20)
    limit: int = Field(5, ge=1, le=10)
    freshness: Literal["current", "allow_cached"] = "allow_cached"


class ReadSource(Contract):
    source_ref: Ref | None = None
    artifact_ref: Ref | None = None
    offset: int = Field(0, ge=0)
    limit: int = Field(6000, ge=1, le=12000)

    @model_validator(mode="after")
    def require_one_reference(self):
        if (self.source_ref is None) == (self.artifact_ref is None):
            raise ValueError("Provide exactly one of source_ref or artifact_ref")
        return self


class ReadData(Contract):
    artifact_ref: Ref = Field(description="Exact file alias from input_files (for example input_1) or its artifact_ref.")
    operation: Literal["inspect", "read"] = "inspect"
    sheet: str | None = Field(None, max_length=128)
    columns: list[str] | None = Field(None, max_length=2000)
    offset: int = Field(0, ge=0)
    limit: int = Field(50, ge=1, le=500)


class ProblemInput(Contract):
    problem_ref: Ref | None = None
    problem: AgentProblem | None = None

    @model_validator(mode="after")
    def check_reference(self):
        if self.problem is not None and self.problem_ref is not None:
            raise ValueError("Use only one of problem and problem_ref")
        return self


def problem_representation(value):
    version = value.get("schema_version") if isinstance(value, dict) else getattr(value, "schema_version", None)
    if version == "agent.assignment_problem/1":
        return "assignment"
    return "executable" if version == EXECUTABLE_SCHEMA_VERSION else "expression"


class RegisterProblem(Contract):
    problem: Annotated[
        Annotated[AgentProblem, Tag("expression")] | Annotated[ExecutableProblem, Tag("executable")]
        | Annotated[AssignmentTemplate, Tag("assignment")],
        Discriminator(problem_representation),
    ]
    supersedes_ref: Ref | None = None
    routing_requirement: Literal["auto", "global_approximate", "global_optimality_required"] = "auto"


class AdaptiveStage(Contract):
    phase: Literal["comparison", "main", "refinement"]
    basis: Literal["explicit", "comparison", "progress", "selector"] = "explicit"
    peer_solver_id: Ref | None = None
    peer_config_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None
    source_candidate_ref: Ref | None = None

    @model_validator(mode="after")
    def stage_fields(self):
        if self.phase == "comparison":
            if self.peer_solver_id is None or self.peer_config_id is None or self.source_candidate_ref is not None:
                raise ValueError("A comparison stage requires its exact Catalog peer and no starting candidate")
        elif self.phase == "refinement":
            if self.source_candidate_ref is None or self.peer_solver_id is not None or self.peer_config_id is not None:
                raise ValueError("A refinement requires the verified source_candidate_ref")
        elif any(value is not None for value in (self.peer_solver_id, self.peer_config_id, self.source_candidate_ref)):
            raise ValueError("A main stage does not accept a peer or a warm start")
        return self


CARD_PATTERN = r"^card_[0-9a-f]{20}$"
CardRef = Annotated[str, Field(pattern=CARD_PATTERN)]


class PairedComparison(Contract):
    """Two ordered, qualified Catalog cards. Each pilot receives the full stated limits."""
    schema_version: Literal["agent.comparison/1"] = "agent.comparison/1"
    card_refs: list[CardRef] = Field(min_length=2, max_length=2, json_schema_extra={"uniqueItems": True})
    reason: str = Field(min_length=1, max_length=400, pattern=r"\S")
    evaluation_limit: int = Field(ge=1, le=1000000)
    time_limit_seconds: Positive = Field(le=60)

    @model_validator(mode="after")
    def distinct_cards(self):
        if self.card_refs[0] == self.card_refs[1]:
            raise ValueError("Two distinct cards are required")
        return self


class ComparisonRequest(Contract):
    problem_ref: Ref
    comparison: PairedComparison
    profile_ref: Ref | None = None


class RunSolver(ProblemInput):
    solver_id: Ref
    config_id: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = Field(
        None, description="Exact config_id returned with this Catalog solver by list_capabilities."
    )
    profile_ref: Ref | None = Field(
        None, description="Optional attribution to this revision's profile recommendation. Pass its matching card_ref or exact solver_id and config_id."
    )
    parameters: dict[str, bool | int | float | str | list[float] | None] = Field(default_factory=dict, max_length=50)
    seed: Seed | None = None
    time_limit_seconds: Positive = 30
    evaluation_limit: int | None = Field(None, ge=1, le=1000000)
    adaptive_stage: AdaptiveStage | None = Field(
        None, exclude_if=lambda value: value is None,
        description="Only for the opted-in P7 policy. Omit for a direct, fixed, exact or unsupported solve."
    )

    @model_validator(mode="after")
    def require_problem(self):
        if self.problem is None and self.problem_ref is None:
            raise ValueError("Supply a problem or a problem_ref")
        return self


class ProfileProblem(Contract):
    problem_ref: Ref
    time_limit_seconds: Annotated[float, Field(gt=0, le=60)] = 30


class RunPython(ProblemInput):
    code: str = Field(min_length=1, max_length=262144)
    input_artifact_refs: list[Ref] = Field(
        default_factory=list, max_length=20,
        description="Only pass needed file aliases from input_files (or their exact artifact_refs).",
    )
    purpose: Literal["prepare_data", "analyze", "solve", "plot"]
    time_limit_seconds: Positive = 30


class VerifySolution(Contract):
    target_ref: Ref
    problem_ref: Ref


TOOLS = {
    "list_capabilities": (ListCapabilities, "List available adapters, libraries, and runtime support. "
                          "Search for a Catalog implementation and page through its exact configurations."),
    "search_sources": (SearchSources, "Search only the sources authorized for the current job."),
    "read_source": (ReadSource, "Read an exact saved source_ref or a job-owned PDF, Markdown or text file alias. "
                    "Use next_offset for pagination. Offsets count Unicode code points. No URLs or network access."),
    "read_data": (ReadData, "Inspect or page through a permitted data or output artifact."),
    "register_problem": (RegisterProblem, """Register an expression or executable formulation without evaluating it.
For numeric expressions use agent.problem/1. Use ** for powers (x**2), * for multiplication, pi and cos(...).
Translate mathematical notation to the expression syntax. Do not use ^, LaTeX or a Python evaluator for this.
Use schema_version agent.executable_problem/1 for structured decisions. Set deterministic=true, one objective,
an object solution_schema with additionalProperties=false and required/properties, and a Python
evaluate(solution, ctx). Set maxItems and items on arrays and maxLength on strings. Use exact job input
aliases and source refs. Omit supersedes_ref at first registration and pass the active problem_ref for a revision.
For a standard square one-to-one assignment, read_data first and register agent.assignment_problem/1
with exact artifact_ref, row_id_column, row_entity, column_entity, cost_unit, sense="minimize", one_to_one=true,
and additional_constraints=[] only when the user confirms these semantics. Use the resulting MILP problem_ref.
For a required global guarantee or approximate global search, set routing_requirement explicitly.
For executable models with registered routing.tsp_cycle.v1 or scheduling.job_shop.v1, check registered solver cards;
otherwise use the returned problem_ref in run_python. Follow the solve with verify_solution."""),
    "run_solver": (RunSolver, "Run an eligible registered numerical solver against the active immutable problem. "
                   "For OR-Tools routing/job-shop use the registered executable problem_ref. "
                   "Pass problem_ref and card_ref from one eligible list_capabilities row, or use solver_id "
                   "and the exact config_id for a Catalog configuration."),
    "profile_problem": (ProfileProblem, "Optionally profile the active registered expression problem before solving. "
                        "A new analysis can use 500 objective evaluations. Reuse its profile_ref and matching "
                        "card_ref or exact solver_id and config_id if you choose its adjustment. Direct solves may skip this."),
    "run_python": (RunPython, """Run Python in the configured backend. Use the same alias in input_artifact_refs,
inside Python, and in proposed_problem.data_refs. Example for input_artifact_refs=["input_1"]:
import os, runpy
from pathlib import Path
rt = runpy.run_path(str(Path(os.environ.get("SOLVERSCOUT_INPUTS", "/inputs")) / "solverscout_runtime.py"))
csv_path = rt["input_files"]["input_1"]
# Read csv_path, build problem with data_refs=["input_1"], and compute values and cost here.
rt["emit_result"](summary="Solved from CSV", proposed_problem=problem,
                  candidates=[{"values": values, "reported_objective_values": [float(cost)]}], artifacts=[])
Pass the actual variable-value mapping and an array of objective values in model order. The helper
writes and validates result.json and supplies claims by default. For output files, pass relative
{path, media_type, title} records in artifacts. For an executable model use its registered problem_ref,
purpose="solve", and all model-bound file aliases are staged even with an empty input_artifact_refs list.
Compute a solution that matches the registered solution_schema. Example using the same helper rt:
evaluation = rt["evaluate"](solution)
rt["emit_result"](summary="Solved", structured_candidates=[
    {"solution": solution, "reported_objective_values": list(evaluation["objective_values"].values())}
], solver_metadata={"name": "method used", "status": "feasible"}, artifacts=[])
Use the returned run_ref and problem_ref for verify_solution. The callback aids search and does not
replace verification. Do not supply proposed_problem, values, candidates, or claims with structured_candidates."""),
    "verify_solution": (VerifySolution, "Independently check a candidate or run against its exact problem revision."),
}


def tool_definitions(*, configuration_policy="off", execution_policy="off", fixed_method_requested=False):
    definitions = []
    for name, (contract, description) in TOOLS.items():
        if name == "profile_problem" and configuration_policy == "off":
            continue
        schema = contract.model_json_schema()
        if name == "run_solver":
            # The model may send a short reference. Only canonical IDs reach RunSolver.
            schema["required"].remove("solver_id")
            if not schema["required"]:
                del schema["required"]
            card = {"type": "string", "pattern": CARD_PATTERN}
            schema["properties"]["card_ref"] = {
                **card, "description": "Use with the active problem_ref instead of copying solver_id/config_id."
            }
            schema["$defs"]["AdaptiveStage"]["properties"]["peer_card_ref"] = {
                **card, "description": "Exact other Catalog card for phase comparison instead of peer_solver_id/peer_config_id."
            }
            if execution_policy == "adaptive_v1" and not fixed_method_requested:
                schema["properties"]["comparison"] = PairedComparison.model_json_schema()
                description += (" Optional paired comparison: send only problem_ref and comparison in one tool call, "
                                "plus profile_ref only for the first matching card. No other calls in that turn.")
        if name == "run_solver" and configuration_policy == "off":
            schema["properties"].pop("profile_ref", None)
        if name == "run_solver" and (execution_policy != "adaptive_v1" or fixed_method_requested):
            schema["properties"].pop("adaptive_stage", None)
            schema.get("$defs", {}).pop("AdaptiveStage", None)
        definitions.append({"type": "function", "function": {
            "name": name, "description": description, "parameters": schema,
        }})
    return definitions


class Question(Contract):
    id: Ref
    text_fa: str = Field(min_length=1, max_length=500)


class AskUser(Contract):
    kind: Literal["ask_user"]
    message_fa: str = Field(min_length=1, max_length=1500)
    questions: list[Question] = Field(min_length=1, max_length=3)

    @model_validator(mode="after")
    def unique_questions(self):
        if len({item.id for item in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique")
        return self


class Final(Contract):
    kind: Literal["final"]
    answer_type: Literal["conceptual", "computed_result", "partial_result"]
    answer_markdown: str = Field(min_length=1, max_length=16000)
    problem_ref: Ref | None = None
    result_refs: list[Ref] = Field(default_factory=list, max_length=40)
    verification_refs: list[Ref] = Field(default_factory=list, max_length=40)
    source_refs: list[Ref] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def require_result(self):
        if self.answer_type == "computed_result" and not self.result_refs:
            raise ValueError("computed_result requires a result_ref")
        return self


class CreateJob(Contract):
    message: str = Field(min_length=1, max_length=24000)
    upload_refs: list[Ref] = Field(default_factory=list, max_length=20)
    provider_profile_id: Ref | None = None
    source_policy_id: Ref | None = None
    source_ids: list[Ref] = Field(default_factory=list, max_length=20)
    search_allowed: bool = True
    web_allowed: bool = False
    allow_stale_sources: bool = False
    budget_overrides: dict[str, int | float] = Field(default_factory=dict, max_length=20)
    base_seed: Seed = 1405
    review_formulation: bool = False
    configuration_policy: Literal["off", "ela_de_v1"] = "off"
    execution_policy: Literal["off", "adaptive_v1"] = "off"
    fixed_method_requested: bool = False
    adaptive_evaluation_limit: int | None = Field(
        None, ge=1, le=1_000_000,
        description="Conditional cap for compatible registered nonlinear expressions. Other routes keep time limits.",
    )

    @model_validator(mode="after")
    def check_conditional_budget(self):
        if self.adaptive_evaluation_limit is not None:
            if self.execution_policy != "adaptive_v1" or self.fixed_method_requested:
                raise ValueError("An automatic evaluation budget requires adaptive execution without a fixed method")
            if "objective_evaluations" in self.budget_overrides:
                raise ValueError("Choose either an unconditional FE limit or a conditional adaptive limit")
        return self


class FormulationReview(Contract):
    review_id: Ref
    problem_ref: Ref
    problem_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    revision: int | None = Field(None, ge=1)
    decision: Literal["approve", "revise"]
    comment: str | None = Field(None, max_length=6000)

    @model_validator(mode="after")
    def require_correction(self):
        if self.decision == "revise" and not (self.comment or "").strip():
            raise ValueError("Provide the requested correction")
        if self.decision == "approve" and self.comment is not None:
            raise ValueError("Approval does not accept a correction")
        return self


class UserMessage(Contract):
    client_message_id: Ref
    message: str = Field(min_length=1, max_length=24000)


class ToolUsage(Contract):
    elapsed_seconds: float = Field(0, ge=0)
    compute_seconds: float = Field(0, ge=0)
    cleanup_seconds: float = Field(0, ge=0)
    objective_evaluations: int | None = Field(None, ge=0)
    evaluation_accounting: Literal["not_applicable", "metered", "unmetered", "partial"] = "not_applicable"
    solve_seconds: float | None = Field(None, ge=0, exclude_if=lambda value: value is None)
    evaluator_seconds: float | None = Field(None, ge=0, exclude_if=lambda value: value is None)
    checker_seconds: float | None = Field(None, ge=0, exclude_if=lambda value: value is None)
    observed_evaluator_calls: int | None = Field(None, ge=0, exclude_if=lambda value: value is None)


class ToolError(Contract):
    code: str
    message_fa: str
    details: dict[str, Any] = Field(default_factory=dict)
    retryable: bool = False


class ToolResult(Contract):
    schema_version: Literal["agent.tool_result/1"] = "agent.tool_result/1"
    invocation_id: str | None
    tool: str
    status: Literal["succeeded", "partial", "rejected", "failed", "timed_out", "cancelled", "outcome_unknown"]
    data: dict[str, Any] | None = None
    artifact_refs: list[str] = Field(default_factory=list)
    error: ToolError | None = None
    usage: ToolUsage = Field(default_factory=ToolUsage)


class AgentReportSnapshot(Contract):
    schema_version: Literal["agent.report/1"] = "agent.report/1"
    execution_engine: Literal["agent_v1"] = "agent_v1"
    job_id: str
    status: str
    termination_reason: str
    narrative_origin: Literal["llm", "deterministic_fallback"]
    answer_markdown: str
    final: Final | None = None
    facts: dict[str, Any]
    usage: dict[str, Any]
