import pytest

from bot.config import Config, ConfigError


def base(**kw):
    env = {"DISCORD_BOT_TOKEN": "t", "POST_CHANNEL_ID": "1", "REVEAL_CHANNEL_ID": "2"}
    env.update(kw)
    return env


def test_defaults():
    c = Config.from_env(base())
    assert c.target_emoji == "🔍" and c.post_number_start == 1 and c.backup_keep == 14
    assert str(c.db_path).endswith("data/post_data.db")


def test_empty_target_emoji_falls_back_to_default():
    """v1では TARGET_EMOJI= だと空文字になり投稿が失敗扱いになっていた。"""
    assert Config.from_env(base(TARGET_EMOJI="")).target_emoji == "🔍"
    assert Config.from_env(base(TARGET_EMOJI="  ")).target_emoji == "🔍"


def test_missing_values_are_reported_together_without_secrets():
    with pytest.raises(ConfigError) as e:
        Config.from_env({"POST_CHANNEL_ID": "abc"})
    msg = str(e.value)
    assert "DISCORD_BOT_TOKEN" in msg and "POST_CHANNEL_ID" in msg and "REVEAL_CHANNEL_ID" in msg


def test_token_not_required_when_disabled():
    Config.from_env({"POST_CHANNEL_ID": "1", "REVEAL_CHANNEL_ID": "2"}, require_token=False)


def test_invalid_numbers_rejected():
    for key, val in [("BACKUP_HOUR_JST", "24"), ("BACKUP_KEEP", "0"), ("OWNER_USER_ID", "x")]:
        with pytest.raises(ConfigError):
            Config.from_env(base(**{key: val}))


@pytest.mark.parametrize("text", ["🔍", "❤️", "👀", "1️⃣", "<:partyblob:123456789012345678>", "<a:dance:123456789012345678>"])
def test_target_emoji_accepts_standard_and_custom_emoji(text):
    assert Config.from_env(base(TARGET_EMOJI=text)).target_emoji == text


@pytest.mark.parametrize("text", [":partyblob:", "partyblob", "<:partyblob>", "123456789012345678", "partyblob:123456789012345678"])
def test_target_emoji_with_a_wrong_form_is_reported_at_startup(text):
    """書き間違いのまま動くと、リアクションが集まっても開示されない。起動のときに気づけるようにする。"""
    with pytest.raises(ConfigError, match="TARGET_EMOJI"):
        Config.from_env(base(TARGET_EMOJI=text))
