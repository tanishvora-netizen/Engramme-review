import json

import pytest

from app.config import Config, load_config


def policy_file(tmp_path, body) -> str:
    path = tmp_path / "takehome.json"
    path.write_text(json.dumps(body))
    return str(path)


def test_defaults(tmp_path):
    config = load_config({"TAKEHOME_CONFIG": policy_file(tmp_path, {"redelete_policy": "permanent"})})
    assert config == Config(
        database_url="postgres://postgres:takehome@localhost:5432/postgres",
        memkit_url="http://localhost:7070",
        port=8080,
        max_inflight=20,
        policy="permanent",
    )


def test_env_overrides(tmp_path):
    config = load_config({
        "DATABASE_URL": "postgres://u:p@db:5432/x",
        "MEMKIT_URL": "http://memkit:7070",
        "PORT": "9000",
        "SIDECAR_MAX_INFLIGHT": "5",
        "TAKEHOME_CONFIG": policy_file(tmp_path, {"redelete_policy": "newer_version_restores"}),
    })
    assert config == Config("postgres://u:p@db:5432/x", "http://memkit:7070", 9000, 5, "newer_version_restores")


def test_policy_file_defaults_to_takehome_json_in_the_working_directory(tmp_path, monkeypatch):
    policy_file(tmp_path, {"redelete_policy": "newer_version_restores"})
    monkeypatch.chdir(tmp_path)
    assert load_config({}).policy == "newer_version_restores"


def test_policy_key_missing_means_permanent_like_the_harness(tmp_path):
    assert load_config({"TAKEHOME_CONFIG": policy_file(tmp_path, {})}).policy == "permanent"


@pytest.mark.parametrize("policy", ["forever", "", None, "PERMANENT"])
def test_rejects_unknown_policy(tmp_path, policy):   # R7
    with pytest.raises(ValueError, match="redelete_policy"):
        load_config({"TAKEHOME_CONFIG": policy_file(tmp_path, {"redelete_policy": policy})})


def test_missing_policy_file_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config({"TAKEHOME_CONFIG": str(tmp_path / "nope.json")})


@pytest.mark.parametrize("env", [{"SIDECAR_MAX_INFLIGHT": "0"}, {"SIDECAR_MAX_INFLIGHT": "x"}, {"PORT": "http"}])
def test_rejects_bad_numbers(tmp_path, env):
    with pytest.raises(ValueError):
        load_config({"TAKEHOME_CONFIG": policy_file(tmp_path, {"redelete_policy": "permanent"})} | env)


def test_describe_hides_the_database_password():
    config = Config("postgres://postgres:s3cret@db:5432/postgres", "http://memkit:7070", 8080, 20, "permanent")
    line = config.describe()
    assert "s3cret" not in line
    assert "db:5432" in line and "http://memkit:7070" in line and "permanent" in line and "8080" in line
