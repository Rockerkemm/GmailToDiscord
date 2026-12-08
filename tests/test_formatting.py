from auth import parse_pasted_response
from config import ConfigError, load_config
from gmail_watcher import build_email_embed, format_addresses, parse_message

import pytest


def test_format_addresses_single_and_multiple():
    assert format_addresses('"Ann Lee" <ann@x.com>') == "Ann Lee (ann@x.com)"
    assert format_addresses("bob@y.com") == "bob@y.com"
    assert format_addresses('"Lee, Ann" <ann@x.com>, bob@y.com') == "Lee, Ann (ann@x.com), bob@y.com"
    many = ", ".join(f"u{i}@x.com" for i in range(8))
    assert format_addresses(many).endswith("+3 more")
    assert format_addresses("") == "Unknown"


def _msg(labels, subject="Hi"):
    return {
        "id": "m1",
        "labelIds": labels,
        "internalDate": "1700000000123",
        "payload": {"headers": [
            {"name": "From", "value": "Ann <ann@x.com>"},
            {"name": "To", "value": "me@x.com"},
            {"name": "Subject", "value": subject},
        ]},
    }


def test_parse_message_kinds_and_filters():
    assert parse_message(_msg(["INBOX"]))["kind"] == "incoming"
    assert parse_message(_msg(["SENT"]))["kind"] == "outgoing"
    assert parse_message(_msg(["SENT", "INBOX"]))["kind"] == "outgoing"
    for skipped in ("DRAFT", "SCHEDULED", "SPAM", "TRASH"):
        assert parse_message(_msg([skipped])) is None
    item = parse_message(_msg(["INBOX"], subject="  "))
    assert item["subject"] == "(no subject)"
    assert item["timestamp"] == 1700000000


def test_embed_escapes_and_truncates():
    item = parse_message(_msg(["INBOX"], subject="**bold** " + "x" * 400))
    embed = build_email_embed(item)
    assert "\\*\\*bold\\*\\*" in embed.description
    assert "<t:1700000000:f>" in embed.description
    assert "📬" in embed.title
    assert len(embed.description) < 600


def test_parse_pasted_response():
    url = "http://localhost:1/?state=abc&code=4/0Ab-xyz&scope=https://www.googleapis.com/auth/gmail.readonly"
    assert parse_pasted_response(url) == ("4/0Ab-xyz", "abc", None)
    assert parse_pasted_response("  ?code=C1&state=S  ") == ("C1", "S", None)
    assert parse_pasted_response("http://localhost:1/?error=access_denied&state=s") == (None, "s", "access_denied")
    assert parse_pasted_response("4/0Ab-bare") == ("4/0Ab-bare", None, None)
    assert parse_pasted_response("") == (None, None, None)


def test_config_validation():
    cfg = load_config({"DISCORD_BOT_TOKEN": "t", "DISCORD_CHANNEL_ID": "1", "DISCORD_OWNER_ID": "2"})
    assert cfg.check_interval == 10 and cfg.token_path.endswith("token.json")
    with pytest.raises(ConfigError) as e:
        load_config({"DISCORD_CHANNEL_ID": "abc"})
    assert "DISCORD_BOT_TOKEN" in str(e.value) and "DISCORD_OWNER_ID" in str(e.value)
