from dataclasses import FrozenInstanceError

import pytest

from novare import NovareError
from novare.settings import load_settings


def test_defaults_and_local_paths(tmp_path):
    config = tmp_path / "settings.toml"
    config.write_text('repo = "./source"\ndata = "data"\n')
    settings = load_settings(config)
    assert settings.repo == str(tmp_path / "source")
    assert (settings.data, settings.branch, settings.ssh_key, settings.check_every) == (
        tmp_path / "data",
        "main",
        None,
        60,
    )
    assert (settings.vault_password_file, settings.time_limit_minutes, settings.keep_logs_days) == (
        None,
        60,
        30,
    )
    with pytest.raises(FrozenInstanceError):
        settings.branch = "other"


@pytest.mark.parametrize(
    "address", ["ssh://git@example.com/source", "git@example.com:source", "https://example.com/source"]
)
def test_addresses_and_custom_settings(tmp_path, address):
    config = tmp_path / "settings.toml"
    config.write_text(
        f'repo = "{address}"\ndata = "data"\nbranch = "stable"\nssh_key = "key"\ncheck_every = 10'
    )
    settings = load_settings(config)
    assert (settings.repo, settings.branch, settings.ssh_key, settings.check_every) == (
        address,
        "stable",
        tmp_path / "key",
        10,
    )


@pytest.mark.parametrize(
    ("source", "key"),
    [
        ('data = "data"', "repo"),
        ('repo = "local"', "data"),
        ('repo = 1\ndata = "data"', "repo"),
        ('repo = "local"\ndata = false', "data"),
        ('repo = "local"\ndata = "data"\nssh_key = []', "ssh_key"),
        ('repo = "local"\ndata = "data"\nbranch = false', "branch"),
        ('repo = "local"\ndata = "data"\ncheck_every = 9', "check_every"),
        ('repo = "local"\ndata = "data"\ncheck_every = true', "check_every"),
        ('repo = "local"\ndata = "data"\ncheck_every = 10.5', "check_every"),
        ('repo = "local"\ndata = "data"\nextra = 1', "extra"),
        ('repo = "local"\ndata = "a:b"', "data"),
        ('repo = "local"\ndata = "data"\nvault_password_file = ""', "vault_password_file"),
        ('repo = "local"\ndata = "data"\ntime_limit_minutes = 0', "time_limit_minutes"),
        ('repo = "local"\ndata = "data"\nkeep_logs_days = 1.5', "keep_logs_days"),
    ],
)
def test_invalid_settings_name_the_key(tmp_path, source, key):
    config = tmp_path / "settings.toml"
    config.write_text(source)
    with pytest.raises(NovareError, match=key):
        load_settings(config)


def test_address_errors_and_repr_hide_passwords(tmp_path):
    config = tmp_path / "settings.toml"
    config.write_text('repo = "http://git:fake-password@example.com/source"\ndata = "data"')
    with pytest.raises(NovareError, match="repo") as error:
        load_settings(config)
    assert "fake-password" not in str(error.value)
    config.write_text('repo = "https://git:fake-password@example.com/source"\ndata = "data"')
    assert "fake-password" not in repr(load_settings(config))


def test_deploy_settings(tmp_path):
    config = tmp_path / "settings.toml"
    config.write_text(
        'repo = "local"\ndata = "data"\nvault_password_file = "vault"\n'
        "time_limit_minutes = 5\nkeep_logs_days = 2"
    )
    settings = load_settings(config)
    assert (settings.vault_password_file, settings.time_limit_minutes, settings.keep_logs_days) == (
        tmp_path / "vault",
        5,
        2,
    )


def test_reads_the_telegram_settings(tmp_path):
    path = tmp_path / "novare.toml"
    path.write_text("repo='repo'\ndata='data'\ntelegram_token_file='token'\ntelegram_chat_id=-100\n")
    settings = load_settings(path)
    assert (settings.telegram_token_file, settings.telegram_chat_id) == (tmp_path / "token", "-100")


@pytest.mark.parametrize(
    "extra",
    ["telegram_chat_id=1", "telegram_token_file='token'", "telegram_token_file='t'\ntelegram_chat_id='x y'"],
)
def test_refuses_half_or_wrong_telegram_settings(tmp_path, extra):
    path = tmp_path / "novare.toml"
    path.write_text(f"repo='repo'\ndata='data'\n{extra}\n")
    with pytest.raises(NovareError, match="telegram"):
        load_settings(path)
