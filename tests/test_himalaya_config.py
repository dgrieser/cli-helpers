from pathlib import Path
import subprocess

import tomlkit


LIB = Path(__file__).resolve().parents[1] / "lib/cli-helpers"
HIMALAYA = LIB / "himalaya"
ACCOUNT = "mail@david-grieser.de"

# settings himalaya 2 knew and himalaya 3 refuses, next to the user's own
OLD_CONFIG = f'''table.preset = "   "

[accounts."{ACCOUNT}"]
signature = "Regards"
envelope.list.page-size = 20
envelope.list.table.unseen-char = "*"
envelope.list.table.id-color = "ansi_(38)"
mailbox.alias.table = "INBOX.Table"

[accounts.table]
email = "table@example.org"
mailbox.list.table.preset = "   "
'''


def test_shipped_configs_have_no_table_settings():
    for config in HIMALAYA.glob("*.toml"):
        assert "table" not in config.read_text()


def test_upgrade_removes_table_settings(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(OLD_CONFIG)
    merge = [LIB / "config-merge", HIMALAYA, tmp_path]

    subprocess.run([*merge, "--dry-run"], check=True)
    assert config.read_text() == OLD_CONFIG
    subprocess.run(merge, check=True)

    merged = tomlkit.parse(config.read_text()).unwrap()
    assert "table" not in merged
    account = merged["accounts"][ACCOUNT]
    assert account["signature"] == "Regards"
    assert account["mailbox"]["alias"]["table"] == "INBOX.Table"
    assert account["envelope"]["list"] == {"page-size": 100, "datetime-local-tz": True, "datetime-fmt": "%+"}
    assert merged["accounts"]["table"]["email"] == "table@example.org"
    assert "mailbox" not in merged["accounts"]["table"]
    assert "is up to date" in subprocess.run(merge, check=True, capture_output=True, text=True).stderr


def test_table_blocks_of_other_configs_are_kept(tmp_path):
    source, target = tmp_path / "other", tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "config.toml").write_text("a = 1\n")
    (target / "config.toml").write_text("[table]\nb = 2\n")
    subprocess.run([LIB / "config-merge", source, target], check=True)
    assert tomlkit.parse((target / "config.toml").read_text()).unwrap() == {"a": 1, "table": {"b": 2}}
