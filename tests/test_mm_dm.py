"""Self-check for the logic that needs no server."""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import pathlib
import sys
import tempfile
import time
import unittest
from unittest import mock

_path = str(pathlib.Path(__file__).resolve().parent.parent / "mm-dm")
_loader = importlib.machinery.SourceFileLoader("mm_dm", _path)
_spec = importlib.util.spec_from_loader("mm_dm", _loader)
mm = importlib.util.module_from_spec(_spec)
_loader.exec_module(mm)

ALEX = {"username": "alex", "first_name": "Alex", "last_name": "Doe"}


def at_hour(hour):
    return mock.patch.object(mm.time, "localtime", return_value=mock.Mock(tm_hour=hour))


class Greeting(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("MM_DM_GREETINGS_AM", None)
        os.environ.pop("MM_DM_GREETINGS_PM", None)

    def test_no_greeting_when_not_due(self):
        self.assertEqual(mm.greeting(ALEX, "no greeting (last spoke)"), "")

    def test_defaults_follow_time_of_day(self):
        with at_hour(9):
            self.assertIn(mm.greeting(ALEX, "greet"), mm.GREETINGS_AM)
        with at_hour(15):
            self.assertIn(mm.greeting(ALEX, "greet"), mm.GREETINGS_PM)

    def test_env_lists_replace_defaults(self):
        os.environ["MM_DM_GREETINGS_AM"] = "yo | yo"
        with at_hour(9):
            self.assertEqual(mm.greeting(ALEX, "greet"), "yo")

    def test_blank_env_list_falls_back(self):
        os.environ["MM_DM_GREETINGS_PM"] = " | "
        with at_hour(15):
            self.assertIn(mm.greeting(ALEX, "greet"), mm.GREETINGS_PM)


class Render(unittest.TestCase):
    def test_empty_hi_drops_blank_line(self):
        self.assertEqual(mm.render("{hi}\n\nhello {first_name}", ALEX, "no greeting"), "hello Alex")

    def test_due_hi_is_kept(self):
        with mock.patch.object(mm, "greeting", return_value="hey"):
            self.assertEqual(mm.render("{hi}\n\nok", ALEX, "greet"), "hey\n\nok")


class FakeApi:
    posts = []
    history = {}

    def call(self, method, path, body=None):
        if path == "/users/me":
            return {"id": "me", "username": "me"}
        if path == "/users/email/alex@example.com":
            return {"id": "a1", **ALEX}
        if path == "/users/email/sam@example.com":
            return {"id": "s1", "username": "sam"}
        if path == "/users/email/nobody@example.com":
            raise RuntimeError("HTTP 404")
        if path == "/channels/direct":
            return {"id": "dm-" + body[1]}
        if method == "GET":
            return {"posts": FakeApi.history.get(path.split("/")[2], {})}
        FakeApi.posts.append(body["message"])
        return {"id": "p1"}


class PreviewThenSend(unittest.TestCase):
    def setUp(self):
        FakeApi.posts = []
        FakeApi.history = {}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patcher in (mock.patch.object(mm, "Api", FakeApi),
                        mock.patch.object(mm, "PENDING_DIR", tmp.name),
                        mock.patch.object(mm, "CONTACTS_FILE", os.path.join(tmp.name, "contacts.json")),
                        mock.patch.object(mm, "render", lambda template, u, status: template),
                        mock.patch("sys.stdin", io.StringIO(""))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.message = os.path.join(tmp.name, "msg")

    def run_cli(self, *args):
        self.out = io.StringIO()
        with mock.patch.object(sys, "argv", ["mm-dm", *args]), contextlib.redirect_stdout(self.out):
            return mm.main()

    def preview(self, text, to):
        with open(self.message, "w") as f:
            f.write(text)
        self.run_cli("--dry-run", "--to", to, "--message-file", self.message)
        _, found, rest = self.out.getvalue().partition("--send-pending ")
        return rest.split()[0] if found else None

    def assert_refused(self, *args):
        before = list(FakeApi.posts)
        with self.assertRaises(SystemExit):
            self.run_cli("--send-pending", *args)
        self.assertEqual(FakeApi.posts, before)

    def test_sends_exactly_the_preview_once(self):
        code = self.preview("hello", "alex@example.com")
        self.assertEqual(FakeApi.posts, [])
        self.assertEqual(self.run_cli("--send-pending", code), 0)
        self.assertEqual(FakeApi.posts, ["hello"])
        self.assert_refused(code)

    def test_a_newer_preview_does_not_replace_an_older_one(self):
        first = self.preview("first", "alex@example.com")
        second = self.preview("second", "alex@example.com")
        self.run_cli("--send-pending", first)
        self.run_cli("--send-pending", second)
        self.assertEqual(FakeApi.posts, ["first", "second"])

    def test_missing_or_wrong_code_sends_nothing(self):
        code = self.preview("hello", "alex@example.com")
        self.assert_refused()
        self.assert_refused("000000" if code != "000000" else "000001")
        self.assert_refused("../" + code)

    def test_failed_preview_prints_no_code(self):
        self.assertIsNone(self.preview("new text", "nobody@example.com"))

    def test_expired_preview_is_refused_then_cleaned_up(self):
        code = self.preview("old", "alex@example.com")
        with mock.patch.object(mm.time, "time", return_value=time.time() + mm.PENDING_MAX_AGE_S + 60):
            self.assert_refused(code)
            self.preview("new", "alex@example.com")
        self.assertFalse(os.path.exists(mm.pending_path(code)))

    def talked(self, channel, days, **extra):
        now = time.time()
        FakeApi.history[channel] = {str(n): {"create_at": (now - n * 86400) * 1000, **extra} for n in range(days)}

    def auto(self, *to, flags=("--auto",)):
        with open(self.message, "w") as f:
            f.write("hello")
        return self.run_cli(*flags, *[a for t in to for a in ("--to", t)], "--message-file", self.message)

    def test_auto_sends_to_a_daily_contact(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS)
        self.auto("alex@example.com")
        self.assertEqual(FakeApi.posts, ["hello"])

    def test_auto_stops_at_the_preview_for_anyone_else(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS - 1)
        self.auto("alex@example.com")
        self.assertEqual(FakeApi.posts, [])
        self.assertIn("--send-pending ", self.out.getvalue())

    def test_auto_needs_every_recipient_to_be_a_daily_contact(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS)
        self.auto("alex@example.com", "sam@example.com")
        self.assertEqual(FakeApi.posts, [])

    def test_auto_sends_nothing_if_a_recipient_fails(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS)
        self.auto("alex@example.com", "nobody@example.com")
        self.assertEqual(FakeApi.posts, [])

    def test_system_messages_are_not_contact(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS, type="system_join")
        self.auto("alex@example.com")
        self.assertEqual(FakeApi.posts, [])

    def test_auto_refuses_a_channel(self):
        with open(self.message, "w") as f:
            f.write("hello")
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.run_cli("--auto", "--channel", "team/general", "--message-file", self.message)
        self.assertEqual(FakeApi.posts, [])

    def test_dry_run_wins_over_auto(self):
        self.talked("dm-a1", mm.FREQUENT_DAYS)
        self.auto("alex@example.com", flags=("--auto", "--dry-run"))
        self.assertEqual(FakeApi.posts, [])


if __name__ == "__main__":
    unittest.main()
