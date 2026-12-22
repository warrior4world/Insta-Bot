import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from bot import Config, InstagramGroupBot, Store, parse_command


class ParseCommandTests(unittest.TestCase):
    def test_regular_message(self):
        self.assertIsNone(parse_command("hello there"))

    def test_simple_command(self):
        self.assertEqual(parse_command("!ping"), ("ping", []))

    def test_quoted_argument(self):
        self.assertEqual(parse_command('!warn @person "posting spam"'), ("warn", ["@person", "posting spam"]))

    def test_malformed_quotes(self):
        self.assertEqual(parse_command('!warn @person "oops'), ("__parse_error__", []))


class FakeInstagramClient:
    user_id = "999"

    def __init__(self):
        self.sent = []

    def direct_answer(self, thread_id, text):
        self.sent.append((thread_id, text))

    def user_id_from_username(self, username):
        return {"demo": 555}.get(username, 777)


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = str(Path(self.temp_dir.name) / "bot.db")
        self.store = Store(self.db, "100", ["200", "300"])

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_owner_and_seed_admins(self):
        self.assertTrue(self.store.is_admin("100"))
        self.assertTrue(self.store.is_admin("200"))
        self.assertTrue(self.store.is_admin("300"))
        self.assertFalse(self.store.is_admin("400"))

    def test_owner_can_add_and_remove_admin(self):
        self.assertTrue(self.store.add_admin("400", "100"))
        self.assertTrue(self.store.is_admin("400"))
        self.assertTrue(self.store.remove_admin("400"))
        self.assertFalse(self.store.is_admin("400"))

    def test_warning_and_filter_storage(self):
        self.store.add_warning("555", "100", "spam")
        self.assertEqual(self.store.warnings("555")[0]["reason"], "spam")
        self.assertTrue(self.store.add_filter("Bad Phrase"))
        self.assertEqual(self.store.matching_filters("This has BAD PHRASE"), ["bad phrase"])
        self.assertTrue(self.store.remove_filter("bad phrase"))

    def test_message_deduplication(self):
        self.assertTrue(self.store.mark_processed("msg-1"))
        self.assertFalse(self.store.mark_processed("msg-1"))

    def test_only_authorised_admins_can_run_commands(self):
        client = FakeInstagramClient()
        config = Config("x" * 40, "12345", "100", ("200",), "!", self.db, False)
        bot = InstagramGroupBot(client, config, self.store)
        bot.target_thread_id = "12345"

        bot.process_message(SimpleNamespace(id="admin-msg", user_id="200", text="!ping"))
        self.assertEqual(len(client.sent), 1)
        self.assertEqual(client.sent[0][0], 12345)
        self.assertIn("Pong", client.sent[0][1])

        bot.process_message(SimpleNamespace(id="member-msg", user_id="400", text="!say hello"))
        self.assertEqual(len(client.sent), 1)

    def test_warn_command_records_history(self):
        client = FakeInstagramClient()
        config = Config("x" * 40, "12345", "100", ("200",), "!", self.db, False)
        bot = InstagramGroupBot(client, config, self.store)
        bot.target_thread_id = "12345"
        bot.process_message(SimpleNamespace(id="warn-msg", user_id="200", text='!warn @demo "posting links"'))
        self.assertEqual(self.store.warnings("555")[0]["reason"], "posting links")
        self.assertIn("Warning recorded", client.sent[-1][1])


if __name__ == "__main__":
    unittest.main()
