"""Integration tests for the bot handlers, without a live Telegram bot.

The handlers are exercised with real python-telegram-bot objects (so attribute
access and mention rendering are genuine) and a fake Bot that records every
API call. All database helpers are replaced with async mocks, so no Supabase
project and no bot token are required.

Run: python -m unittest discover -s tests -v
"""

import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SUPABASE_URL", "https://test.supabase.co")
os.environ.setdefault("SUPABASE_KEY", "test-service-key")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "123456:TEST-TOKEN")

from telegram import (  # noqa: E402  (env must be set before importing main)
    CallbackQuery,
    Chat,
    ChatMemberLeft,
    ChatMemberMember,
    Message,
    Update,
    User,
)
from telegram.constants import ChatMemberStatus, ChatType  # noqa: E402
from telegram.error import BadRequest  # noqa: E402

import main  # noqa: E402


def make_chat(chat_id=-1001234567890, chat_type=ChatType.SUPERGROUP, title="Test Group"):
    return Chat(id=chat_id, type=chat_type, title=title)


def make_user(user_id=555, first_name="Ada", username="ada"):
    return User(id=user_id, first_name=first_name, username=username, is_bot=False)


def make_message(chat, user=None, text="hello", message_id=10, **kwargs):
    return Message(
        message_id=message_id,
        date=datetime.now(timezone.utc),
        chat=chat,
        from_user=user,
        text=text,
        **kwargs,
    )


class FakeBot:
    """Records the Telegram methods the handlers actually call."""

    id = 999000111
    username = "grouppilot_test_bot"

    def __init__(self, member_status=ChatMemberStatus.MEMBER, admins=None,
                 delete_error=None, linked_chat_id=None):
        self.calls = []
        self.member_status = member_status
        self.admins = admins or []
        self.delete_error = delete_error
        self.linked_chat_id = linked_chat_id

    def names(self):
        return [name for name, _, _ in self.calls]

    def calls_to(self, name):
        return [call for call in self.calls if call[0] == name]

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def _member(self, user_id):
        return SimpleNamespace(
            status=self.member_status,
            user=User(id=int(user_id), first_name="Member", is_bot=False),
        )

    async def send_message(self, chat_id=None, text=None, **kwargs):
        self._record("send_message", chat_id, text, **kwargs)
        return Message(
            message_id=4242,
            date=datetime.now(timezone.utc),
            chat=Chat(id=int(chat_id or 0), type=ChatType.SUPERGROUP),
        )

    async def delete_message(self, *args, **kwargs):
        self._record("delete_message", *args, **kwargs)
        if self.delete_error:
            raise self.delete_error
        return True

    async def ban_chat_member(self, *args, **kwargs):
        self._record("ban_chat_member", *args, **kwargs)
        return True

    async def restrict_chat_member(self, *args, **kwargs):
        self._record("restrict_chat_member", *args, **kwargs)
        return True

    async def get_chat_member(self, chat_id=None, user_id=None, **kwargs):
        self._record("get_chat_member", chat_id, user_id, **kwargs)
        return self._member(user_id)

    async def get_chat_administrators(self, *args, **kwargs):
        self._record("get_chat_administrators", *args, **kwargs)
        return self.admins

    async def get_chat(self, chat_id=None, **kwargs):
        self._record("get_chat", chat_id, **kwargs)
        return SimpleNamespace(id=int(chat_id or 0), linked_chat_id=self.linked_chat_id)

    async def answer_callback_query(self, *args, **kwargs):
        self._record("answer_callback_query", *args, **kwargs)
        return True


class FakeBackend:
    """Minimal stand-in for the Supabase client."""

    def __init__(self):
        self.store = []

    def table(self, name):
        return FakeTable(name, self.store)


class FakeTable:
    def __init__(self, name, store):
        self.name = name
        self.store = store

    def insert(self, payload):
        self.store.append((self.name, payload))
        return self

    def update(self, payload):
        self.store.append((self.name + ":update", payload))
        return self

    def execute(self):
        return SimpleNamespace(data=[])


class HandlerTestCase(unittest.IsolatedAsyncioTestCase):
    """Shared fake Bot/context and patched database helpers."""

    chat_id = -1001234567890

    async def asyncSetUp(self):
        self.bot = FakeBot()
        self.context = SimpleNamespace(bot=self.bot)
        self.chat = make_chat(self.chat_id)
        self.chat.set_bot(self.bot)
        self.user = make_user()

        self.real_log_moderation = main.log_moderation
        self.settings = {}
        self.db = {
            name: AsyncMock()
            for name in (
                "log_moderation", "bump_daily_stat", "create_captcha",
                "set_captcha_status", "get_captcha", "restore_member",
                "restrict_member", "send_welcome_message", "add_mute",
                "add_warning", "upsert_user", "upsert_group_member",
                "increment_member_count", "remove_group_member",
                "decrement_member_count", "update_setting", "alert_admins",
                "update_join_request_status", "schedule_message_deletion",
                "get_banned_words", "get_domain_policy", "get_enabled_automation",
                "check_force_sub", "get_user_warnings", "get_active_force_subs",
            )
        }
        # Never let an unmocked helper reach the network in a test run.
        self.db["get_banned_words"].return_value = []
        self.db["get_domain_policy"].return_value = (set(), set())
        self.db["get_enabled_automation"].return_value = None
        self.db["check_force_sub"].return_value = []
        self.db["get_user_warnings"].return_value = []
        self.settings_mock = AsyncMock(side_effect=lambda *_: self.settings)
        patchers = [
            patch.object(main, name, mock) for name, mock in self.db.items()
        ] + [patch.object(main, "get_group_settings", self.settings_mock)]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.original_app = main.ptb_application
        main.ptb_application = SimpleNamespace(bot=self.bot)
        self.addCleanup(setattr, main, "ptb_application", self.original_app)
        main._linked_chat_cache.clear()
        self.addCleanup(main._linked_chat_cache.clear)

    def message(self, **kwargs):
        message = make_message(self.chat, self.user, **kwargs)
        message.set_bot(self.bot)
        return message

    def update(self, message):
        return Update(update_id=1, message=message)


class CaptchaHandlerTests(HandlerTestCase):
    async def test_issue_captcha_mutes_and_sends_challenge(self):
        self.settings = {
            "captcha_enabled": True, "captcha_mode": "button", "captcha_timeout": 90,
        }
        started = await main.start_captcha(self.chat, self.user, self.context, self.settings)

        self.assertTrue(started)
        self.db["restrict_member"].assert_awaited_once_with(self.chat.id, self.user.id)
        self.assertEqual(len(self.bot.calls_to("send_message")), 1)
        self.db["create_captcha"].assert_awaited_once()
        chat_id, user_id, answer, message_id, timeout = self.db["create_captcha"].await_args.args
        self.assertEqual((chat_id, user_id, answer, timeout), (self.chat.id, self.user.id, "ok", 90))
        self.db["log_moderation"].assert_awaited()

    async def test_correct_button_verifies_member(self):
        expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        self.settings = {"welcome_message": "Welcome!"}
        self.db["get_captcha"].return_value = {
            "status": "pending", "answer": "ok", "attempts": 0, "expires_at": expires,
        }
        message = self.message()
        query = CallbackQuery(
            id="cb-1", from_user=self.user, chat_instance="ci",
            data=f"cp_{self.chat.id}_{self.user.id}_ok", message=message,
        )
        query.set_bot(self.bot)

        await main.captcha_callback(Update(update_id=2, callback_query=query), self.context)

        self.db["set_captcha_status"].assert_awaited_with(self.chat.id, self.user.id, "passed")
        self.db["restore_member"].assert_awaited_with(self.chat.id, self.user.id)
        self.db["send_welcome_message"].assert_awaited()
        self.db["log_moderation"].assert_awaited_with(
            self.chat.id, "captcha_passed", target_id=self.user.id)

    async def test_third_wrong_answer_removes_member(self):
        expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        self.db["get_captcha"].return_value = {
            "status": "pending", "answer": "ok", "attempts": 2, "expires_at": expires,
        }
        message = self.message()
        query = CallbackQuery(
            id="cb-2", from_user=self.user, chat_instance="ci",
            data=f"cp_{self.chat.id}_{self.user.id}_nope", message=message,
        )
        query.set_bot(self.bot)

        await main.captcha_callback(Update(update_id=3, callback_query=query), self.context)

        self.db["set_captcha_status"].assert_awaited_with(self.chat.id, self.user.id, "failed")
        self.bot.calls_to("ban_chat_member")
        self.db["log_moderation"].assert_awaited_with(
            self.chat.id, "captcha_failed", target_id=self.user.id,
            metadata={"attempts": 3})

    async def test_wrong_answer_below_limit_does_not_punish(self):
        expires = (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
        self.db["get_captcha"].return_value = {
            "status": "pending", "answer": "ok", "attempts": 0, "expires_at": expires,
        }
        message = self.message()
        query = CallbackQuery(
            id="cb-3", from_user=self.user, chat_instance="ci",
            data=f"cp_{self.chat.id}_{self.user.id}_nope", message=message,
        )
        query.set_bot(self.bot)

        await main.captcha_callback(Update(update_id=4, callback_query=query), self.context)

        self.assertNotIn("ban_chat_member", self.bot.names())
        self.db["set_captcha_status"].assert_not_awaited()

    async def test_text_mode_keeps_send_permission(self):
        self.settings = {
            "captcha_enabled": True, "captcha_mode": "text", "captcha_timeout": 90,
        }
        started = await main.start_captcha(self.chat, self.user, self.context, self.settings)

        self.assertTrue(started)
        _, kwargs = self.db["restrict_member"].await_args
        self.assertIs(kwargs.get("permissions"), main.TEXT_ONLY_PERMISSIONS)
        self.assertTrue(main.TEXT_ONLY_PERMISSIONS.can_send_messages)

    async def test_captcha_storage_failure_unmutes_and_alerts(self):
        self.settings = {
            "captcha_enabled": True, "captcha_mode": "button", "captcha_timeout": 90,
        }
        self.db["create_captcha"].return_value = False

        started = await main.start_captcha(self.chat, self.user, self.context, self.settings)

        self.assertFalse(started)
        self.db["restore_member"].assert_awaited_once_with(self.chat.id, self.user.id)
        self.db["alert_admins"].assert_awaited()
        self.db["log_moderation"].assert_not_awaited()

    async def test_captcha_answer_from_another_user_is_rejected(self):
        self.db["get_captcha"].return_value = {
            "status": "pending", "answer": "ok", "attempts": 0,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
        }
        message = self.message()
        other = make_user(user_id=777)
        query = CallbackQuery(
            id="cb-4", from_user=other, chat_instance="ci",
            data=f"cp_{self.chat.id}_{self.user.id}_ok", message=message,
        )
        query.set_bot(self.bot)

        await main.captcha_callback(Update(update_id=5, callback_query=query), self.context)
        self.db["set_captcha_status"].assert_not_awaited()
        self.db["restore_member"].assert_not_awaited()


class AnonymousAdminTests(unittest.IsolatedAsyncioTestCase):
    async def test_group_anonymous_bot_counts_as_admin(self):
        context = SimpleNamespace(bot=SimpleNamespace())
        self.assertTrue(await main.is_user_admin(
            -1001234567890, main.ANONYMOUS_ADMIN_ID, context))


class CaptchaExpiryTests(unittest.TestCase):
    def test_aware_deadline_is_compared(self):
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        future = (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()
        self.assertTrue(main.captcha_is_expired({"expires_at": past}))
        self.assertFalse(main.captcha_is_expired({"expires_at": future}))

    def test_z_suffix_and_naive_values_are_supported(self):
        self.assertTrue(main.captcha_is_expired({
            "expires_at": "2000-01-01T00:00:00Z"}))
        self.assertFalse(main.captcha_is_expired({
            "expires_at": "2999-01-01T00:00:00"}))

    def test_unparseable_deadline_never_reports_expired(self):
        self.assertFalse(main.captcha_is_expired({"expires_at": "not a date"}))
        self.assertFalse(main.captcha_is_expired({}))


class FloodTests(HandlerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        main.moderation.flood_tracker.clear(self.chat.id, self.user.id)

    async def test_flood_limit_triggers_mute_and_log(self):
        self.settings = {
            "anti_flood_enabled": True, "flood_limit": 3, "flood_window": 10,
            "flood_action": "mute", "flood_mute_minutes": 5,
        }
        message = self.message()
        results = [
            await main.enforce_flood(self.chat, message, self.user, self.settings)
            for _ in range(3)
        ]
        self.assertEqual(results, [False, False, True])
        self.assertIn("delete_message", self.bot.names())
        self.db["restrict_member"].assert_awaited_once_with(
            self.chat.id, self.user.id, 300)
        self.db["add_mute"].assert_awaited()
        self.db["log_moderation"].assert_awaited_with(
            self.chat.id, "anti_flood", target_id=self.user.id,
            reason="3 messages / 10s", metadata={"action": "mute"})

    async def test_flood_ban_action_uses_telegram_ban(self):
        self.settings = {
            "anti_flood_enabled": True, "flood_limit": 2, "flood_window": 10,
            "flood_action": "ban", "flood_mute_minutes": 5,
        }
        main.moderation.flood_tracker.clear(self.chat.id, self.user.id)
        message = self.message()
        await main.enforce_flood(self.chat, message, self.user, self.settings)
        handled = await main.enforce_flood(self.chat, message, self.user, self.settings)
        self.assertTrue(handled)
        self.assertTrue(self.bot.calls_to("ban_chat_member"))

    async def test_disabled_anti_flood_never_punishes(self):
        self.settings = {"anti_flood_enabled": False}
        message = self.message()
        for _ in range(20):
            self.assertFalse(
                await main.enforce_flood(self.chat, message, self.user, self.settings))
        self.assertFalse(self.bot.calls_to("restrict_chat_member"))


class RaidTests(HandlerTestCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        main.moderation.raid_tracker.reset(self.chat.id)
        self.settings = {
            "anti_raid_enabled": True, "raid_join_threshold": 3, "raid_window": 60,
            "raid_action": "lockdown", "lockdown": False,
            "captcha_enabled": False, "auto_approve": False,
        }

    def join_update(self, user_id):
        user = make_user(user_id=user_id)
        return Update(update_id=10 + user_id,
                      chat_member=_chat_member_updated(self.chat, user))

    async def test_raid_threshold_locks_down_and_bans_joiner(self):
        for offset in range(3):
            await main.user_chat_member(self.join_update(900 + offset), self.context)

        self.db["log_moderation"].assert_any_await(
            self.chat.id, "anti_raid_activated", target_id=902,
            reason="3 joins in 60s",
            metadata={"threshold": 3, "window": 60, "action": "lockdown"})
        self.db["alert_admins"].assert_awaited()
        self.db["update_setting"].assert_awaited_with(self.chat.id, lockdown=True)
        self.assertTrue(self.bot.calls_to("ban_chat_member"))

    async def test_notify_only_raid_does_not_punish(self):
        self.settings["raid_action"] = "notify"
        for offset in range(3):
            await main.user_chat_member(self.join_update(910 + offset), self.context)

        self.db["alert_admins"].assert_awaited()
        self.db["update_setting"].assert_not_awaited()
        self.assertFalse(self.bot.calls_to("ban_chat_member"))


def _chat_member_updated(chat, user):
    """Build ChatMemberUpdated without importing its class in every test."""
    from telegram import ChatMemberUpdated

    return ChatMemberUpdated(
        chat=chat,
        from_user=user,
        date=datetime.now(timezone.utc),
        old_chat_member=ChatMemberLeft(user=user),
        new_chat_member=ChatMemberMember(user=user),
    )


class ModerationLogTests(HandlerTestCase):
    async def test_log_is_persisted_and_mirrored_to_log_channel(self):
        backend = FakeBackend()
        original = main.supabase
        main.supabase = backend
        self.addCleanup(setattr, main, "supabase", original)
        self.settings = {"log_channel_id": -100777}

        await self.real_log_moderation(
            self.chat.id, "banned_word", target_id=self.user.id,
            reason="<script>alert(1)</script>")

        self.assertEqual(backend.store[0][0], "moderation_logs")
        payload = backend.store[0][1]
        self.assertEqual(payload["chat_id"], self.chat.id)
        self.assertEqual(payload["action"], "banned_word")
        self.assertEqual(payload["target_id"], self.user.id)

        mirrored = self.bot.calls_to("send_message")
        self.assertEqual(len(mirrored), 1)
        chat_id, text = mirrored[0][1][0], mirrored[0][1][1]
        self.assertEqual(chat_id, -100777)
        self.assertIn("&lt;script&gt;", text)
        self.assertNotIn("<script>", text)

    async def test_log_write_failure_does_not_raise(self):
        class BrokenBackend:
            def table(self, name):
                raise RuntimeError("database unavailable")

        original = main.supabase
        main.supabase = BrokenBackend()
        self.addCleanup(setattr, main, "supabase", original)
        self.settings = {}

        await self.real_log_moderation(self.chat.id, "test_action")  # must not raise
        self.assertFalse(self.bot.calls_to("send_message"))


class ForwardAndChannelTests(HandlerTestCase):
    async def test_forwarded_message_is_deleted_for_member(self):
        self.settings = {"block_forwards": True}
        message = self.message(forward_origin=SimpleNamespace(type="hidden_user"))
        await main.check_message(self.update(message), self.context)

        self.assertIn("delete_message", self.bot.names())
        self.db["log_moderation"].assert_awaited_with(
            self.chat.id, "forward_blocked", target_id=self.user.id,
            reason="forwarded message")

    async def test_forwarded_message_is_deleted_for_group_admin_too(self):
        self.bot.member_status = ChatMemberStatus.ADMINISTRATOR
        self.settings = {"block_forwards": True}
        message = self.message(forward_origin=SimpleNamespace(type="user"))
        await main.check_message(self.update(message), self.context)

        self.assertIn("delete_message", self.bot.names())

    async def test_linked_channel_automatic_forward_is_allowed(self):
        self.settings = {"block_forwards": True}
        message = self.message(forward_origin=SimpleNamespace(type="channel"),
                               is_automatic_forward=True)
        await main.check_message(self.update(message), self.context)

        self.assertNotIn("delete_message", self.bot.names())

    async def test_blocked_forward_setting_off_keeps_forward(self):
        self.settings = {"block_forwards": False}
        message = self.message(forward_origin=SimpleNamespace(type="user"))
        await main.check_message(self.update(message), self.context)

        self.assertNotIn("delete_message", self.bot.names())

    def test_legacy_forward_fields_are_detected(self):
        class LegacyMessage:
            forward_origin = None
            forward_from = object()
            forward_from_chat = None
            forward_sender_name = None

        self.assertTrue(main.is_forwarded_message(LegacyMessage()))
        self.assertFalse(main.is_forwarded_message(SimpleNamespace(
            forward_origin=None, forward_from=None,
            forward_from_chat=None, forward_sender_name=None)))

    async def test_channel_that_is_not_group_admin_cannot_post(self):
        self.settings = {"block_forwards": True}
        channel = Chat(id=-100555000111, type=ChatType.CHANNEL, title="Outsider")
        message = Message(
            message_id=11, date=datetime.now(timezone.utc), chat=self.chat,
            sender_chat=channel, text="channel post")
        message.set_bot(self.bot)  # member_status defaults to MEMBER

        await main.check_message(self.update(message), self.context)

        self.assertIn("delete_message", self.bot.names())
        self.db["log_moderation"].assert_awaited_with(
            self.chat.id, "channel_message_blocked", target_id=channel.id,
            reason="channel is not a group admin")

    async def test_linked_channel_can_post(self):
        channel = Chat(id=-100555000333, type=ChatType.CHANNEL, title="Linked")
        self.bot.linked_chat_id = channel.id
        self.settings = {"block_forwards": True}
        message = Message(
            message_id=13, date=datetime.now(timezone.utc), chat=self.chat,
            sender_chat=channel, text="linked channel post")
        message.set_bot(self.bot)

        await main.check_message(self.update(message), self.context)

        self.assertNotIn("delete_message", self.bot.names())

    async def test_channel_group_admin_can_post(self):
        self.bot.member_status = ChatMemberStatus.ADMINISTRATOR
        self.settings = {"block_forwards": True}
        channel = Chat(id=-100555000222, type=ChatType.CHANNEL, title="Admin channel")
        message = Message(
            message_id=12, date=datetime.now(timezone.utc), chat=self.chat,
            sender_chat=channel, text="channel post")
        message.set_bot(self.bot)

        await main.check_message(self.update(message), self.context)

        self.assertNotIn("delete_message", self.bot.names())


class CommandCleanupTests(HandlerTestCase):
    async def test_group_command_is_deleted(self):
        self.settings = {"delete_commands": True}
        message = self.message(text="/ban 555")
        await main.delete_group_command(self.update(message), self.context)
        self.assertIn("delete_message", self.bot.names())

    async def test_command_is_kept_when_cleanup_is_disabled(self):
        self.settings = {"delete_commands": False}
        message = self.message(text="/ban 555")
        await main.delete_group_command(self.update(message), self.context)
        self.assertNotIn("delete_message", self.bot.names())

    async def test_missing_delete_right_does_not_break_command(self):
        self.bot.delete_error = BadRequest("Not enough rights to delete a message")
        self.settings = {"delete_commands": True}
        message = self.message(text="/rules")
        await main.delete_group_command(self.update(message), self.context)
        self.assertIn("delete_message", self.bot.names())

    async def test_private_chat_messages_are_not_deleted(self):
        private = make_chat(chat_id=555, chat_type=ChatType.PRIVATE, title=None)
        private.set_bot(self.bot)
        message = make_message(private, self.user, text="/start")
        message.set_bot(self.bot)
        await main.delete_group_command(self.update(message), self.context)
        self.assertNotIn("delete_message", self.bot.names())


if __name__ == "__main__":
    unittest.main()
