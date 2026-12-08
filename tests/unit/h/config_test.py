import pytest

from h.app import create_app
from h.config import configure
from h.settings import SettingError


@pytest.mark.parametrize(
    "env_var,env_val,setting_name,setting_val",
    [
        (None, None, "h.db_session_checks", True),
        ("DB_SESSION_CHECKS", "False", "h.db_session_checks", False),
        ("SECRET_KEY", "dont_tell_anyone", "secret_key", b"dont_tell_anyone"),
        ("SECRET_SALT", "best_with_pepper", "secret_salt", b"best_with_pepper"),
        ("SENTRY_ENVIRONMENT", "test-env", "h.sentry_environment", "test-env"),
        (
            "SENTRY_ENVIRONMENT",
            "test-env",
            "h_pyramid_sentry.init.environment",
            "test-env",
        ),
        # There are many other settings that can be updated from env vars.
        # These are not currently tested.
    ],
)
def test_configure_updates_settings_from_env_vars(
    env_var, env_val, setting_name, setting_val
):
    environ = {env_var: env_val} if env_var else {}
    settings_from_conf = {
        "h.db_session_checks": True,
        # Required settings
        "es.url": "https://es6-search-cluster",
        "mathpix.api_key": "test-key",
        "secret_key": "notasecret",
        "h_api_auth_cookie_secret_key": b"test_h_api_auth_cookie_secret_key",
        "h_api_auth_cookie_salt": b"test_h_api_auth_cookie_salt",
        "sqlalchemy.url": "postgres://user@dbhost/dbname",
    }

    config = configure(environ=environ, settings=settings_from_conf)

    assert config.registry.settings[setting_name] == setting_val


@pytest.fixture
def required_settings():
    return {
        "es.url": "http://127.0.0.1:1",
        "secret_key": "notasecret",
        "h_api_auth_cookie_secret_key": b"test_h_api_auth_cookie_secret_key",
        "h_api_auth_cookie_salt": b"test_h_api_auth_cookie_salt",
        "sqlalchemy.url": "postgresql://localhost:1/unreachable",
    }


@pytest.mark.parametrize(
    "environ,config_key",
    [
        ({}, {}),
        ({"MATHPIX_API_KEY": ""}, {}),
        ({"MATHPIX_API_KEY": "   \t"}, {}),
        ({}, {"mathpix.api_key": None}),
        ({}, {"mathpix.api_key": ""}),
        ({}, {"mathpix.api_key": "   "}),
        ({}, {"mathpix.api_key": 123}),
        ({"MATHPIX_API_KEY": ""}, {"mathpix.api_key": "file-key"}),
        ({"MATHPIX_API_KEY": "unsafe\nvalue"}, {}),
    ],
)
def test_configure_rejects_unusable_mathpix_credentials(
    environ, config_key, required_settings
):
    with pytest.raises(SettingError, match="MATHPIX_API_KEY") as failure:
        configure(environ=environ, settings=required_settings | config_key)

    assert "unsafe" not in str(failure.value)
    assert "file-key" not in str(failure.value)


@pytest.mark.parametrize(
    "environ,config_key,expected",
    [
        ({"MATHPIX_API_KEY": "env-key"}, {}, "env-key"),
        ({}, {"mathpix.api_key": "file-key"}, "file-key"),
        ({"MATHPIX_API_KEY": "env-key"}, {"mathpix.api_key": "file-key"}, "env-key"),
    ],
)
def test_configure_resolves_mathpix_credential(
    environ, config_key, expected, required_settings
):
    config = configure(environ=environ, settings=required_settings | config_key)

    assert config.registry.settings["mathpix.api_key"] == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_web_application_refuses_to_start_without_mathpix_key(
    value, monkeypatch, required_settings
):
    if value is None:
        monkeypatch.delenv("MATHPIX_API_KEY", raising=False)
    else:
        monkeypatch.setenv("MATHPIX_API_KEY", value)

    with pytest.raises(SettingError, match="MATHPIX_API_KEY"):
        create_app(None, **required_settings)
