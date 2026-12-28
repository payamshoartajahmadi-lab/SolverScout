from pathlib import Path

import pytest

from p_mc_optimizer.application.errors import ApiError


SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


@pytest.fixture
def runner(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import qa_dynamic_problems
    return qa_dynamic_problems


def test_campaign_reservations_remain_bound_after_reopen(tmp_path, runner):
    path = tmp_path / "private" / "campaign.sqlite3"
    path.parent.mkdir()
    campaign = runner.Campaign(path)
    plan = {"ceiling": 3, "job_caps": {"L01": 2, "L02": 2}}
    campaign.freeze(plan)
    campaign.mark("L01", "RUNNING", "job-one")
    campaign.mark("L02", "RUNNING", "job-two")
    campaign.charge("job-one", "call-one")
    with pytest.raises(ApiError, match="DUPLICATE_CAMPAIGN_SEND"):
        campaign.charge("job-one", "call-one")
    reopened = runner.Campaign(path)
    reopened.freeze(plan)
    reopened.charge("job-one", "call-two")
    with pytest.raises(ApiError, match="CAMPAIGN_SEND_CAP"):
        reopened.charge("job-one", "call-three")
    with pytest.raises(ApiError, match="UNBOUND_CAMPAIGN_JOB"):
        reopened.charge("outside", "outside-call")
    reopened.charge("job-two", "call-four")
    with pytest.raises(ApiError, match="CAMPAIGN_SEND_CAP"):
        campaign.charge("job-two", "call-five")
    with pytest.raises(ValueError, match="DYNAMIC_PLAN_CHANGED"):
        campaign.freeze(plan | {"ceiling": 4})


def test_live_preflight_and_fixture_manifest_exclude_oracle(tmp_path, runner):
    data, out = tmp_path / "private", tmp_path / "export"
    for invalid in ({}, {"profile_id": "id", "profile_source": tmp_path, "limit": 33}):
        with pytest.raises(ValueError, match="LIVE_PROFILE_SOURCE_AND_EXPLICIT_CAP_REQUIRED"):
            runner.execute("live", data, out, ("L01",), **invalid)
    assert not data.exists() and not out.exists()
    assert [runner.PLAN["cases"][key]["model_calls"] for key in runner.LIVE] == [8, 12, 12]
    assert runner.PLAN["budget"]["objective_evaluations"] is None
    assert runner.PLAN["budget"]["verification_reserve_seconds"] == 10
    assert all("oracle" not in path.name for paths in runner.INPUTS.values() for path in paths)
    assert all(value not in runner.PROMPTS["D06"] for value in ("q=6", "17", "[4,1,0]"))


def test_live_profile_copy_keeps_only_selected_keyring_metadata(tmp_path, runner):
    from p_mc_optimizer.persistence import Repository

    source, target = Repository(tmp_path / "main"), Repository(tmp_path / "private")
    with source.transaction() as conn:
        conn.executemany("INSERT INTO credential_refs VALUES (?,?,?,?)", [
            ("selected-key-ref", "provider-one", 3, "os_keyring"),
            ("another-key-ref", "provider-two", 1, "os_keyring"),
        ])
        conn.executemany("INSERT INTO provider_profiles VALUES (?,?,?,?,?)", [
            ("selected-profile", 2, "selected-key-ref", "{}", "2026-12-07"),
            ("another-profile", 1, "another-key-ref", "{}", "2026-12-07"),
        ])
    runner._copy_profile(source.data_dir, target, "selected-profile")
    runner._copy_profile(source.data_dir, target, "selected-profile")
    with target.connect() as conn:
        assert [tuple(row) for row in conn.execute("SELECT profile_id,revision FROM provider_profiles")] == [
            ("selected-profile", 2),
        ]
        assert [tuple(row) for row in conn.execute("SELECT credential_ref,generation FROM credential_refs")] == [
            ("selected-key-ref", 3),
        ]
    with source.transaction() as conn:
        conn.execute("UPDATE credential_refs SET generation=4 WHERE credential_ref='selected-key-ref'")
    with pytest.raises(ValueError, match="FROZEN_PROFILE_GENERATION_CHANGED"):
        runner._copy_profile(source.data_dir, target, "selected-profile")
