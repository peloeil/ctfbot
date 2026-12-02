import datetime
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from ctfbot.config import load_settings
from ctfbot.errors import ConfigurationError


class ConfigTest(unittest.TestCase):
    def env(self, **overrides: str) -> dict[str, str]:
        base = {
            "DISCORD_TOKEN": "token",
            "GUILD_ID": "999",
            "CTFTEAM_CATEGORY_ID": "123",
            "CTFTEAM_ARCHIVE_CATEGORY_ID": "456",
            "CTFTEAM_ROLE_CHANNEL_ID": "789",
        }
        base.update(overrides)
        return base

    def test_common_settings_default_when_only_required_values_are_given(self) -> None:
        settings = load_settings(environ=self.env())
        self.assertEqual(settings.discord_token, "token")
        self.assertEqual(settings.guild_id, 999)
        self.assertEqual(settings.ctfteam_category_id, 123)
        self.assertEqual(settings.ctfteam_archive_category_id, 456)
        self.assertEqual(settings.ctfteam_role_channel_id, 789)
        self.assertEqual(settings.tzinfo, ZoneInfo("Asia/Tokyo"))
        self.assertEqual(settings.log_level, "INFO")
        self.assertEqual(settings.database_path, "ctfbot.db")

    def test_scheduled_times_default_in_configured_timezone(self) -> None:
        settings = load_settings(environ=self.env())
        tzinfo = settings.tzinfo
        self.assertEqual(
            settings.alpacahack_daily_time, datetime.time(0, 5, tzinfo=tzinfo)
        )
        self.assertEqual(
            settings.alpacahack_solve_time, datetime.time(23, 0, tzinfo=tzinfo)
        )
        self.assertEqual(
            settings.ctftime_notification_time, datetime.time(9, 0, tzinfo=tzinfo)
        )

    def test_ctftime_and_sudo_settings_have_defaults(self) -> None:
        settings = load_settings(environ=self.env())
        self.assertEqual(settings.ctftime_window_days, 14)
        self.assertEqual(settings.ctftime_event_limit, 20)
        self.assertEqual(settings.ctftime_user_agent, "ctfbot/2.0 (+discord)")
        self.assertIsNone(settings.admin_role_id)
        self.assertIsNone(settings.sudoer_role_id)
        self.assertEqual(settings.sudo_duration_minutes, 30)

    def test_ai_chat_and_translate_settings_have_defaults(self) -> None:
        settings = load_settings(environ=self.env())
        self.assertIsNone(settings.ai_chat_api_key)
        self.assertEqual(
            settings.ai_chat_api_url, "https://api.ai.sakura.ad.jp/v1/chat/completions"
        )
        self.assertEqual(settings.ai_chat_model, "preview/DeepSeek-V4.1-Flash-1017")
        self.assertIsNone(settings.translate_api_url)
        self.assertEqual(settings.translate_container, "plamo-translate")
        self.assertEqual(settings.translate_model, "plamo-3-translate")
        self.assertEqual(settings.translate_max_chars, 2000)

    def test_tts_settings_have_defaults_and_are_disabled(self) -> None:
        settings = load_settings(environ=self.env())
        self.assertIsNone(settings.tts_voicevox_url)
        self.assertFalse(settings.tts_enabled)
        self.assertEqual(settings.tts_speaker_ids, (3, 13, 2, 46, 8, 10))
        self.assertEqual(settings.tts_max_chars, 100)
        self.assertEqual(settings.tts_speed_scale, 1.5)
        self.assertEqual(settings.tts_voicevox_container, "voicevox")

    def test_tts_voicevox_container_is_trimmed_and_defaults_when_blank(self) -> None:
        for raw, expected in (
            ("", "voicevox"),
            ("  ", "voicevox"),
            (" other ", "other"),
        ):
            with self.subTest(raw=raw):
                settings = load_settings(environ=self.env(TTS_VOICEVOX_CONTAINER=raw))
                self.assertEqual(settings.tts_voicevox_container, expected)

    def test_tts_speed_scale_accepts_range_and_defaults_when_blank(self) -> None:
        for raw, expected in (
            ("", 1.5),
            ("  ", 1.5),
            (" 1.5 ", 1.5),
            ("0.5", 0.5),
            ("2.0", 2.0),
            ("2", 2.0),
        ):
            with self.subTest(raw=raw):
                settings = load_settings(environ=self.env(TTS_SPEED_SCALE=raw))
                self.assertEqual(settings.tts_speed_scale, expected)

    def test_tts_is_disabled_when_voicevox_url_is_blank(self) -> None:
        for blank in ("", "  "):
            with self.subTest(blank=blank):
                settings = load_settings(environ=self.env(TTS_VOICEVOX_URL=blank))
                self.assertIsNone(settings.tts_voicevox_url)
                self.assertFalse(settings.tts_enabled)

    def test_tts_is_enabled_with_trimmed_voicevox_url(self) -> None:
        settings = load_settings(
            environ=self.env(TTS_VOICEVOX_URL=" http://127.0.0.1:50021 ")
        )
        self.assertEqual(settings.tts_voicevox_url, "http://127.0.0.1:50021")
        self.assertTrue(settings.tts_enabled)

    def test_tts_speaker_ids_are_trimmed_and_deduplicated_in_first_seen_order(
        self,
    ) -> None:
        settings = load_settings(environ=self.env(TTS_SPEAKER_IDS=" 5 , 0,5, 7 "))
        self.assertEqual(settings.tts_speaker_ids, (5, 0, 7))

    def test_tts_speaker_ids_accept_a_single_id(self) -> None:
        settings = load_settings(environ=self.env(TTS_SPEAKER_IDS="1"))
        self.assertEqual(settings.tts_speaker_ids, (1,))

    def test_tts_max_chars_accepts_upper_bound(self) -> None:
        settings = load_settings(environ=self.env(TTS_MAX_CHARS="1000"))
        self.assertEqual(settings.tts_max_chars, 1000)

    def test_blank_tts_speaker_ids_fall_back_to_defaults(self) -> None:
        for blank in ("", "  "):
            with self.subTest(blank=blank):
                settings = load_settings(environ=self.env(TTS_SPEAKER_IDS=blank))
                self.assertEqual(settings.tts_speaker_ids, (3, 13, 2, 46, 8, 10))

    def test_empty_tts_max_chars_falls_back_to_default(self) -> None:
        settings = load_settings(environ=self.env(TTS_MAX_CHARS=""))
        self.assertEqual(settings.tts_max_chars, 100)

    def test_log_level_is_case_insensitive(self) -> None:
        settings = load_settings(environ=self.env(LOG_LEVEL="debug"))
        self.assertEqual(settings.log_level, "DEBUG")

    def test_unknown_log_level_is_rejected(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(environ=self.env(LOG_LEVEL="verbose"))

    def test_whitespace_only_integer_is_rejected(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(environ=self.env(TTS_MAX_CHARS="  "))

    def test_invalid_tts_numbers_are_rejected(self) -> None:
        for name, value in (
            ("TTS_SPEAKER_IDS", "-1"),
            ("TTS_SPEAKER_IDS", "x"),
            ("TTS_SPEAKER_IDS", "3,,2"),
            ("TTS_SPEAKER_IDS", "3,"),
            ("TTS_SPEAKER_IDS", "3,x"),
            ("TTS_MAX_CHARS", "0"),
            ("TTS_MAX_CHARS", "1001"),
            ("TTS_MAX_CHARS", "x"),
            *(
                ("TTS_SPEED_SCALE", value)
                for value in (
                    "0",
                    "-1",
                    "0.49",
                    "2.01",
                    "nan",
                    "NaN",
                    "inf",
                    "-inf",
                    "x",
                    "1,5",
                )
            ),
        ):
            with (
                self.subTest(name=name, value=value),
                self.assertRaises(ConfigurationError),
            ):
                load_settings(environ=self.env(**{name: value}))

    def test_blank_ai_chat_api_key_disables_ai_chat(self) -> None:
        settings = load_settings(environ=self.env(AI_CHAT_API_KEY="  "))
        self.assertIsNone(settings.ai_chat_api_key)

    def test_ai_chat_values_are_trimmed(self) -> None:
        settings = load_settings(
            environ=self.env(
                AI_CHAT_API_KEY=" secret ",
                AI_CHAT_API_URL=" https://example.test/v1/chat/completions ",
                AI_CHAT_MODEL=" custom ",
            )
        )
        self.assertEqual(settings.ai_chat_api_key, "secret")
        self.assertEqual(
            settings.ai_chat_api_url, "https://example.test/v1/chat/completions"
        )
        self.assertEqual(settings.ai_chat_model, "custom")

    def test_blank_ai_chat_model_falls_back_to_default(self) -> None:
        settings = load_settings(environ=self.env(AI_CHAT_MODEL=" "))
        self.assertEqual(settings.ai_chat_model, "preview/DeepSeek-V4.1-Flash-1017")

    def test_blank_translate_api_url_disables_translation(self) -> None:
        for blank in ("", "  "):
            with self.subTest(blank=blank):
                settings = load_settings(environ=self.env(TRANSLATE_API_URL=blank))
                self.assertIsNone(settings.translate_api_url)

    def test_translate_values_are_trimmed(self) -> None:
        settings = load_settings(
            environ=self.env(
                TRANSLATE_API_URL=" http://127.0.0.1:8080 ",
                TRANSLATE_CONTAINER=" plamo ",
                TRANSLATE_MODEL=" custom ",
                TRANSLATE_MAX_CHARS="500",
            )
        )
        self.assertEqual(settings.translate_api_url, "http://127.0.0.1:8080")
        self.assertEqual(settings.translate_container, "plamo")
        self.assertEqual(settings.translate_model, "custom")
        self.assertEqual(settings.translate_max_chars, 500)

    def test_translate_max_chars_outside_range_is_rejected(self) -> None:
        for value in ("0", "2001"):
            with (
                self.subTest(value=value),
                self.assertRaises(ConfigurationError),
            ):
                load_settings(environ=self.env(TRANSLATE_MAX_CHARS=value))

    def test_optional_channel_ids_default_to_none(self) -> None:
        env = self.env()
        del env["CTFTEAM_CATEGORY_ID"]
        del env["CTFTEAM_ARCHIVE_CATEGORY_ID"]
        del env["CTFTEAM_ROLE_CHANNEL_ID"]
        defaults = load_settings(environ=env)
        explicit_zeroes = load_settings(
            environ=self.env(
                BOT_CHANNEL_ID="0",
                CTFTEAM_CATEGORY_ID="0",
                CTFTEAM_ARCHIVE_CATEGORY_ID="0",
                CTFTEAM_ROLE_CHANNEL_ID="0",
                CTFTIME_CHANNEL_ID="0",
                ALPACAHACK_CHANNEL_ID="0",
                TIMES_CATEGORY_ID="0",
            )
        )
        for settings in (defaults, explicit_zeroes):
            self.assertIsNone(settings.bot_channel_id)
            self.assertIsNone(settings.ctfteam_category_id)
            self.assertIsNone(settings.ctfteam_archive_category_id)
            self.assertIsNone(settings.ctfteam_role_channel_id)
            self.assertIsNone(settings.ctftime_channel_id)
            self.assertIsNone(settings.alpacahack_channel_id)
            self.assertIsNone(settings.alpacahack_mention_id)
            self.assertIsNone(settings.times_category_id)

    def test_optional_channel_ids_accept_positive_values(self) -> None:
        settings = load_settings(
            environ=self.env(
                BOT_CHANNEL_ID="42",
                CTFTIME_CHANNEL_ID="44",
                ALPACAHACK_CHANNEL_ID="45",
                ALPACAHACK_MENTION_ID="47",
                TIMES_CATEGORY_ID="46",
            )
        )
        self.assertEqual(settings.bot_channel_id, 42)
        self.assertEqual(settings.ctftime_channel_id, 44)
        self.assertEqual(settings.alpacahack_channel_id, 45)
        self.assertEqual(settings.alpacahack_mention_id, 47)
        self.assertEqual(settings.times_category_id, 46)

    def test_missing_token_raises(self) -> None:
        env = self.env()
        del env["DISCORD_TOKEN"]
        with self.assertRaises(ConfigurationError):
            load_settings(environ=env)

    def test_guild_id_is_required(self) -> None:
        env = self.env()
        del env["GUILD_ID"]
        with self.assertRaises(ConfigurationError):
            load_settings(environ=env)

    def test_guild_id_must_be_positive_integer(self) -> None:
        for value in ("", "0", "-1", "not-an-int"):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                load_settings(environ=self.env(GUILD_ID=value))

    def test_ctfteam_ids_must_be_configured_together(self) -> None:
        for name in (
            "CTFTEAM_CATEGORY_ID",
            "CTFTEAM_ARCHIVE_CATEGORY_ID",
            "CTFTEAM_ROLE_CHANNEL_ID",
        ):
            with self.subTest(name=name), self.assertRaises(ConfigurationError):
                load_settings(environ=self.env(**{name: "0"}))

    def test_invalid_timezone_raises(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(environ=self.env(TIMEZONE="No/SuchZone"))

    def test_database_parent_must_exist(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(environ=self.env(DATABASE_PATH="/no/such/parent/ctfbot.db"))

    def test_database_existing_parent_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "ctfbot.db")
            settings = load_settings(environ=self.env(DATABASE_PATH=db_path))
        self.assertEqual(settings.database_path, db_path)

    def test_clock_time_is_read_in_configured_timezone(self) -> None:
        settings = load_settings(
            environ=self.env(ALPACAHACK_DAILY_TIME=" 01:23 ", TIMEZONE="UTC")
        )
        self.assertEqual(
            settings.alpacahack_daily_time,
            datetime.time(1, 23, tzinfo=ZoneInfo("UTC")),
        )

    def test_every_clock_time_setting_rejects_invalid_values(self) -> None:
        for name in (
            "ALPACAHACK_DAILY_TIME",
            "ALPACAHACK_SOLVE_TIME",
            "CTFTIME_NOTIFICATION_TIME",
        ):
            for value in ("25:99", "", "  ", "9am"):
                with (
                    self.subTest(name=name, value=value),
                    self.assertRaises(ConfigurationError),
                ):
                    load_settings(environ=self.env(**{name: value}))

    def test_period_and_count_settings_must_be_positive(self) -> None:
        for name in (
            "CTFTIME_WINDOW_DAYS",
            "CTFTIME_EVENT_LIMIT",
            "SUDO_DURATION_MINUTES",
        ):
            with self.subTest(name=name), self.assertRaises(ConfigurationError):
                load_settings(environ=self.env(**{name: "0"}))

    def test_sudo_role_ids_must_be_configured_together(self) -> None:
        for name, value in (("ADMIN_ROLE_ID", "10"), ("SUDOER_ROLE_ID", "20")):
            with self.subTest(name=name), self.assertRaises(ConfigurationError):
                load_settings(environ=self.env(**{name: value}))

    def test_sudo_settings_are_loaded_when_both_roles_are_configured(self) -> None:
        settings = load_settings(
            environ=self.env(
                ADMIN_ROLE_ID="10",
                SUDOER_ROLE_ID="20",
                SUDO_DURATION_MINUTES="45",
            )
        )
        self.assertEqual(settings.admin_role_id, 10)
        self.assertEqual(settings.sudoer_role_id, 20)
        self.assertEqual(settings.sudo_duration_minutes, 45)

    def test_sudo_role_ids_must_be_different(self) -> None:
        with self.assertRaises(ConfigurationError):
            load_settings(environ=self.env(ADMIN_ROLE_ID="10", SUDOER_ROLE_ID="10"))

    def test_integer_settings_reject_negative_and_non_integer(self) -> None:
        for value in ("-1", "not-an-int"):
            with self.subTest(value=value), self.assertRaises(ConfigurationError):
                load_settings(environ=self.env(BOT_CHANNEL_ID=value))
