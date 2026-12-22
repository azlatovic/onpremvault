"""Reading settings from environment variables."""

from pathlib import Path

import pytest

from onpremvault.config import ConfigError, load_connection_config


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    for name in ("cert.pem", "key.pem"):
        (tmp_path / name).write_text("placeholder")
    return {
        "OPV_TENANT_ID": "tenant",
        "OPV_CLIENT_ID": "client",
        "OPV_CERT_FILE": str(tmp_path / "cert.pem"),
        "OPV_KEY_FILE": str(tmp_path / "key.pem"),
    }


def feature_names(env: dict[str, str]) -> list[str]:
    return [feature.name for feature in load_connection_config(env).features]


def test_complete_configuration(env: dict[str, str], tmp_path: Path) -> None:
    config = load_connection_config(env)

    assert (config.tenant_id, config.client_id) == ("tenant", "client")
    assert config.cert_file == tmp_path / "cert.pem"
    assert config.key_file == tmp_path / "key.pem"


def test_all_missing_variables_are_reported_together() -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_connection_config({"OPV_TENANT_ID": "  "})

    for name in ("OPV_TENANT_ID", "OPV_CLIENT_ID", "OPV_CERT_FILE", "OPV_KEY_FILE"):
        assert f"{name} is not set" in str(exc_info.value)


def test_missing_file_is_reported(env: dict[str, str], tmp_path: Path) -> None:
    env["OPV_KEY_FILE"] = str(tmp_path / "absent.pem")

    with pytest.raises(ConfigError, match=r"OPV_KEY_FILE: no such file: .*absent\.pem"):
        load_connection_config(env)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_default_features(env: dict[str, str], value: str | None) -> None:
    if value is not None:
        env["OPV_FEATURES"] = value

    assert feature_names(env) == ["mail", "calendar", "contacts", "users", "sharepoint"]


def test_selected_features(env: dict[str, str]) -> None:
    env["OPV_FEATURES"] = " todo, Mail,mail,"

    assert feature_names(env) == ["mail", "todo"]


def test_unknown_feature_is_rejected(env: dict[str, str]) -> None:
    env["OPV_FEATURES"] = "mail,teams"

    with pytest.raises(ConfigError, match="unknown feature: teams"):
        load_connection_config(env)


def test_feature_list_without_names_is_rejected(env: dict[str, str]) -> None:
    env["OPV_FEATURES"] = ","

    with pytest.raises(ConfigError, match="no feature names"):
        load_connection_config(env)
