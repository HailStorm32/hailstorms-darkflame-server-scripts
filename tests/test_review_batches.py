"""Offline regression tests; no Discord, OpenAI, or MariaDB credentials required."""

import importlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from ASSEMBLY_bot_files.review_batches import completed_output_text, parse_whitelist_batch


def fake_module(name, **attrs):
    module = ModuleType(name)
    module.__dict__.update(attrs)
    return module


def identity_decorator(*args, **kwargs):
    return lambda function: function


class NotFound(Exception):
    pass


class FakeTree:
    def command(self, *, name, **kwargs):
        def register(function):
            setattr(self, name, function)
            function.error = lambda handler: handler
            return function
        return register


class ReviewerTests(unittest.TestCase):
    def test_non_final_and_refused_responses_have_no_usable_text(self):
        for status in ("incomplete", "failed", "cancelled"):
            self.assertIsNone(completed_output_text(NS(status=status, output_text="[]")))
        refusal = NS(type="message", content=[NS(type="refusal")])
        self.assertIsNone(completed_output_text(NS(status="completed", output=[refusal], output_text="[]")))
        self.assertEqual(completed_output_text(NS(status="completed", output=[], output_text="[]")), "[]")

    def test_invalid_whitelist_results(self):
        for result in (None, "[]", "{}", '{"1":["ok"],"2":[]}', '{"1":[],"1":[]}', '{"1":["x\\ny"]}'):
            with self.subTest(result=result), self.assertRaises((ValueError, TypeError)):
                parse_whitelist_batch(result, {"1"})


class WhitelistCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = tempfile.TemporaryDirectory()
        self.addCleanup(stack.cleanup)
        self.whitelist = Path(stack.name) / "chat.txt"
        self.whitelist.write_text("existing")
        self.cache = self.whitelist.with_suffix(".dcf")
        self.cache.write_text("cache")
        fake_discord = fake_module(
            "discord", Interaction=object, User=object, Member=object, NotFound=NotFound,
            HTTPException=type("HTTPException", (Exception,), {}),
            app_commands=NS(
                describe=identity_decorator, choices=identity_decorator,
                Choice=lambda **kwargs: NS(**kwargs), checks=NS(has_role=identity_decorator),
            ),
            utils=NS(get=lambda channels, **kwargs: channels[0]),
        )
        settings = fake_module(
            "ASSEMBLY_bot_files.ASSEMBLY_botSettings", COMMAND_ROLE="mod", BOT_CHANNEL="bot",
            WHITELIST_CHANNEL="requests", WHITELIST_FILE=str(self.whitelist), GPT_API_KEY="unused",
        )
        with patch.dict(sys.modules, {
            "discord": fake_discord, settings.__name__: settings,
            "openai": fake_module("openai", OpenAI=MagicMock()),
        }):
            sys.modules.pop("ASSEMBLY_bot_files._commands", None)
            command_module = importlib.import_module("ASSEMBLY_bot_files._commands")
        self.addCleanup(sys.modules.pop, command_module.__name__, None)
        self.bot = command_module.BotCommands()
        self.bot._MODULE_NAME = "test"
        self.bot.record_type = NS(ALL=99, NOTE=0, OFFENSE=1, WARNING=2)
        self.tree = FakeTree()
        self.bot._bot = NS(tree=self.tree)
        self.bot._setup_commands()
        self.messages = {i: NS(id=i, content=str(i), delete=AsyncMock()) for i in range(1, 5)}
        self.deleted = []
        for key, message in self.messages.items():
            message.delete.side_effect = lambda key=key: self.deleted.append(key)

        async def history(**kwargs):
            for key in (1, 2, 3):
                yield self.messages[key]

        self.channel = NS(history=history, fetch_message=AsyncMock(side_effect=self.messages.__getitem__))
        self.interaction = NS(
            guild=NS(text_channels=[self.channel]),
            response=NS(defer=AsyncMock(), is_done=lambda: True),
            edit_original_response=AsyncMock(),
        )

    async def test_invalid_batch_leaves_whitelist_and_queue_alone(self):
        for result in (None, '{"1":["skip because missing IDs"]}'):
            self.bot._send_to_gpt = Mock(return_value=result)
            await self.tree.updatewhitelist(self.interaction)
        self.assertEqual(self.whitelist.read_text(), "existing")
        self.assertTrue(self.cache.exists())
        self.assertEqual(self.deleted, [])
        self.assertIn("No changes made", self.interaction.edit_original_response.call_args.kwargs["content"])

    async def test_only_successfully_applied_unchanged_messages_are_cleared(self):
        def model(_, payload):
            self.assertEqual(json.loads(payload), {"1": "1", "2": "2", "3": "3"})
            self.messages[2].content = "edited while reviewing"
            return '{"1":["hello","hello","existing"],"2":["edited"],"3":[]}'
        self.bot._send_to_gpt = model
        await self.tree.updatewhitelist(self.interaction)
        self.assertEqual(self.whitelist.read_text(), "existing\nhello\n")
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.deleted, [1])
        self.assertNotIn(4, [call.args[0] for call in self.channel.fetch_message.call_args_list])


class SQLiteCursor:
    def __init__(self, db):
        self.cursor = db.cursor()

    def execute(self, sql, args):
        # SQLite comparisons use binary collation here. MariaDB syntax differs.
        self.cursor.execute(sql.replace("BINARY ", "").replace("%s", "?"), args)

    def __getattr__(self, key):
        return getattr(self.cursor, key)


class NameReviewTests(unittest.TestCase):
    def setUp(self):
        config = fake_module(
            "ASSEMBLY_bot_files.ASSEMBLY_botSettings",
            **dict.fromkeys("GPT_API_KEY DATABASE_IP DATABASE_NAME DATABASE_USER DATABASE_PASS "
                            "NAME_CHECK_FREQ LOG_TO_FILE LOG_FILE DEBUG FULL_NAME_APPROVAL_GPT_SYSTEM_MESSAGE "
                            "TRACK_OFFENSES".split(), None), MAX_NAMES=2,
        )
        connector = fake_module("mysql.connector", Error=Exception)
        with patch.dict(sys.modules, {
            config.__name__: config, "openai": fake_module("openai", OpenAI=object),
            "mysql": fake_module("mysql", connector=connector), "mysql.connector": connector,
        }):
            sys.modules.pop("ASSEMBLY_bot_files.services.autoNameApproval", None)
            self.reviewer = importlib.import_module("ASSEMBLY_bot_files.services.autoNameApproval")
        self.addCleanup(sys.modules.pop, self.reviewer.__name__, None)

    def test_failed_page_aborts_all_name_review_results(self):
        ok = NS(status="completed", output=[], output_text="[]")
        for bad in (
            NS(status="incomplete", output_text="[]"),
            NS(status="completed", output=[], output_text='[{"name":"NotSubmitted","reason":"reason"}]'),
        ):
            client = NS(responses=NS(create=Mock(side_effect=[ok, bad])))
            self.assertIsNone(self.reviewer.check_names(client, ["Oak", "Elm", "Ash"]))

    def test_only_unchanged_pending_ids_are_updated(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            CREATE TABLE charinfo (id INTEGER PRIMARY KEY, name TEXT, pending_name TEXT, needs_rename INT);
            INSERT INTO charinfo VALUES (1,'Original','Oak',0),(2,'Original','ELM',0),
                (3,'Original','Oak',0),(4,'Original','Ash',0),(5,'Original','Oak',1);
            CREATE TABLE pet_names (id INTEGER PRIMARY KEY, pet_name TEXT, approved INT);
            INSERT INTO pet_names VALUES (1,'Fluffy',1),(2,'Spot',1),(3,'Fluffy',1),(4,'Rex',1),(5,'Fluffy',2);
        """)
        connection = NS(cursor=lambda: SQLiteCursor(db), commit=db.commit, rollback=db.rollback)
        chars = self.reviewer.apply_reviewed_names(
            connection, [(1, "Oak"), (2, "Elm"), (4, "Ash"), (5, "Oak")],
            [{"name": "Oak", "reason": "fixture"}], "character",
        )
        pets = self.reviewer.apply_reviewed_names(
            connection, [(1, "Fluffy"), (2, "Fluffy"), (4, "Rex"), (5, "Fluffy")],
            [{"name": "Fluffy", "reason": "fixture"}], "pet",
        )
        self.assertEqual(chars, (2, [{"id": 1, "name": "Oak", "reason": "fixture"}]))
        self.assertEqual(pets, (2, [{"id": 1, "name": "Fluffy", "reason": "fixture"}]))
        self.assertEqual(db.execute("SELECT name,pending_name,needs_rename FROM charinfo ORDER BY id").fetchall(),
                         [("Original","Oak",1),("Original","ELM",0),("Original","Oak",0),("Ash","",0),("Original","Oak",1)])
        self.assertEqual(db.execute("SELECT approved FROM pet_names ORDER BY id").fetchall(),
                         [(0,), (1,), (1,), (2,), (2,)])


if __name__ == "__main__":
    unittest.main()
