import pytest

from hbrowser.config import ConfigError, load, parse_duration


def write(tmp_path, text):
    path = tmp_path / "client.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_minimal_file_gets_the_documented_defaults(tmp_path):
    config = load(write(tmp_path, '[host]\naddress = "browser-host.example"\n'))
    assert (config.host.user, config.host.port, config.host.host_key_policy) == ("hbrowser", 22, "yes")
    assert config.client.allow_shell is False
    assert config.notifier.kind == "none"
    assert config.browser_host.chrome_flags == ()


def test_notifier_subtables_are_read(tmp_path):
    config = load(write(tmp_path, """
[host]
transport = "local"
[notifier]
kind = "command"
[notifier.command]
argv = ["notify-send", "hbrowser"]
"""))  # fmt: skip
    assert config.notifier.argv == ("notify-send", "hbrowser")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[host]\naddress = ", "not valid TOML"),
        ("[host]\n", "address is required"),
        ('[host]\ntransport = "local"\nadress = "typo"\n', r"unknown key\(s\) in \[host\]: adress"),
        ('[host]\ntransport = "local"\nport = "22"\n', "port must be int"),
        ('[host]\ntransport = "local"\nhost_key_policy = "no"\n', "host_key_policy"),
        ('[host]\ntransport = "local"\n[client]\nallow_shell = 1\n', "allow_shell must be bool"),
        ('[host]\ntransport = "local"\n[client]\nhelp_max_unattended = "soon"\n', "bad duration"),
        ('[host]\ntransport = "local"\n[notifier]\nkind = "json"\n', "exactly one of url_file or url_env"),
        ('[host]\ntransport = "local"\n[notifier]\nkind = "command"\n', "argv cannot be empty"),
        ('[host]\ntransport = "local"\n[extra]\n', r"unknown section\(s\)"),
        ('[host]\ntransport = "local"\n[browser_host]\ngeometry = "wide"\n', "geometry must look like"),
        ('[host]\ntransport = "local"\n[browser_host]\nmax_chrome = 0\n', "max_chrome must be at least 1"),
        ('[host]\ntransport = "local"\n[browser_host]\ninput_pause_ms = -1\n', "input_pause_ms cannot be negative"),
    ],
)
def test_a_wrong_file_is_rejected_with_the_reason(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load(write(tmp_path, text))


def test_a_missing_file_says_where_it_looked(tmp_path):
    with pytest.raises(ConfigError, match="no config file at .*missing.toml"):
        load(tmp_path / "missing.toml")


def test_durations():
    assert [parse_duration(value) for value in ("90s", "15m", "1h")] == [90, 900, 3600]
    for bad in ("15", "0m", "1d", "-5m", ""):
        with pytest.raises(ConfigError):
            parse_duration(bad)
