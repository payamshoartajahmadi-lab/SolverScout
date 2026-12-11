
from pathlib import Path

import pytest

from p_mc_optimizer.llm.provider import (
    build_request,
    prepare_provider_request,
    freeze_prompt_bundle,
)
from test_narrative_closure_policy import snapshot


PROMPTS = (
    Path(__file__).parents[1]
    / "src"
    / "p_mc_optimizer"
    / "llm"
    / "prompts"
)


@pytest.mark.parametrize(
    ("schema_id", "prompt_name"),
    [
        ("advisor.v2", "advisor.v2"),
        ("advisor.v2.1", "advisor.v2.1"),
    ],
)
def test_advisor_prompt_is_loaded_and_contains_ela_guidance(
    schema_id, prompt_name
):
    prompt_path = PROMPTS / f"{prompt_name}.txt"

    assert prompt_path.is_file()

    prompt_text = prompt_path.read_text(encoding="utf-8").strip()

    # Verify that the runtime prompt bundle contains the exact file.
    assert freeze_prompt_bundle()[prompt_name] == prompt_text

    # Verify actual system message construction.
    request = build_request(snapshot(), schema_id, {})
    system_message = request["messages"][0]["content"]

    assert system_message.startswith(prompt_text)

    # Verify that ELA guidance reaches the Advisor.
    assert "landscape_features" in system_message
    assert "landscape_interpretation" in system_message
    assert "interaction_strength" in system_message
    assert "quadratic_model_r2" in system_message

    # Verify prompt provenance.
    prepared = prepare_provider_request(
        snapshot(), schema_id, None
    )

    assert prepared.provenance["prompt_name"] == prompt_name
    assert prepared.provenance["prompt_version"] == (
        "2.0" if schema_id == "advisor.v2" else "2.1"
    )
