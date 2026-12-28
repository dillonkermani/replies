"""Regression tests for two /replies behaviours that are easy to lose when the scripts are edited:

- one spoken script, and so one mp3, per reply (no extra clips), and
- a question settled in the chat itself (dialog dismissed, answer typed) shows as settled on the page, and
- an answer sent from the page closes the open question in a cmux chat, as it does in tmux.

Run: python3 -I -m unittest discover -s tests
Only outside calls are faked (the headless Claude call, text-to-speech, the cmux CLI, sleep,
exec and exit); everything else is the real script.
"""
import importlib.util
import io
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from unittest import mock

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts")


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(SCRIPTS, name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


hook = load("reply-audio")
server = load("reply-audio-server")
server.FILL_ON = False  # the background helper fill calls claude: only the tests that stub it turn it on
_LOGS = tempfile.TemporaryDirectory()
hook.LOG_PATH = os.path.join(_LOGS.name, "reply-audio.log")  # failures the tests provoke stay out of the real log


class OneMp3PerReply(unittest.TestCase):
    MODEL_OUT = ("Audio hook back to one clip\n\nThe audio is one recording again. It plays as before.\n"
                 "---\nDecision: keep the old clips\nOld entries still play their extra clips.")

    def test_rewrite_is_one_script_even_if_the_model_adds_a_divider(self):
        with mock.patch.object(hook, "ask_claude", return_value=self.MODEL_OUT):
            result = hook.conversational("written reply " * 80)
        self.assertEqual(len(result), 2)
        title, script = result
        self.assertEqual(title, "Audio hook back to one clip")
        self.assertIn("one recording again", script)
        self.assertNotIn("---", script)

    def test_render_voices_exactly_one_file_and_records_no_parts(self):
        with tempfile.TemporaryDirectory() as out:
            rid = "20990101-000000-abcdef"
            with open(os.path.join(out, rid + ".txt"), "w") as fh:
                fh.write("written reply " * 80)
            hook.write_json(os.path.join(out, rid + ".json"),
                            {"id": rid, "kind": "reply", "status": "rendering", "audio": rid + ".mp3"})
            with mock.patch.object(hook, "OUT_DIR", out), \
                    mock.patch.object(hook, "STYLE_FILE", os.path.join(out, "style.json")), \
                    mock.patch.object(hook, "ask_claude", return_value=self.MODEL_OUT), \
                    mock.patch.object(hook._NO_PROXY, "open", side_effect=OSError("no network in tests")), \
                    mock.patch.object(hook, "render") as tts:
                hook.render_reply(rid)
            meta = json.load(open(os.path.join(out, rid + ".json")))
        self.assertEqual(tts.call_count, 1)
        self.assertEqual(meta["status"], "ready")
        self.assertFalse(meta.get("parts"))


TID = "toolu_01TestQuestion"
SID = "11111111-2222-3333-4444-555555555555"


def ask():
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": TID, "name": "AskUserQuestion", "input": {"questions": []}}]}}


def result(is_error, answers=None):
    rec = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": TID, "is_error": is_error, "content": "x"}]}}
    rec["toolUseResult"] = {"questions": [], "answers": answers} if answers else "User rejected tool use"
    return rec


def typed(text):
    return {"type": "user", "message": {"content": text}}


class AnswersGivenInTheChat(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.makedirs(os.path.join(self.tmp.name, "proj"))
        self.path = os.path.join(self.tmp.name, "proj", SID + ".jsonl")
        self.patch = mock.patch.object(server, "PROJECTS", self.tmp.name)
        self.patch.start()
        server._answer_scan.clear()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def write(self, *recs):
        with open(self.path, "a") as fh:
            for r in recs:
                fh.write(json.dumps(r) + "\n")

    def test_dismissed_dialog_then_typed_answer_is_reported_as_replied_in_chat(self):
        self.write(ask(), result(True), typed("[Request interrupted by user for tool use]"),
                   typed("<task-notification>\n<task-id>x</task-id>"), typed("go with the private beta"))
        self.assertEqual(server.answer_in_transcript(TID, SID), {"in_chat": "go with the private beta"})

    def test_message_typed_while_busy_counts(self):
        self.write(ask(), result(True),
                   {"type": "attachment", "attachment": {"type": "queued_command", "prompt": "option two"}})
        self.assertEqual(server.answer_in_transcript(TID, SID), {"in_chat": "option two"})

    def test_dialog_answer_the_hook_missed_is_recovered(self):
        self.write(ask(), result(False, {"Which one?": "B"}))
        self.assertEqual(server.answer_in_transcript(TID, SID), {"answers": {"Which one?": "B"}})

    def test_open_question_stays_open_until_something_settles_it(self):
        self.write(ask())
        self.assertIsNone(server.answer_in_transcript(TID, SID))
        self.write(result(True))
        self.assertIsNone(server.answer_in_transcript(TID, SID))  # dismissed, nothing typed yet
        self.write(typed("later answer"))
        self.assertEqual(server.answer_in_transcript(TID, SID), {"in_chat": "later answer"})

    def test_feed_marks_the_card_and_stops_offering_picks(self):
        with tempfile.TemporaryDirectory() as root:
            rid = "20990101-000000-abcdef"
            server.write_json(os.path.join(root, rid + ".json"),
                              {"id": rid, "kind": "questions", "tool_use_id": TID, "session_id": SID,
                               "created": 1, "questions": []})
            server.write_json(os.path.join(root, TID + ".answers.json"),
                              {"tool_use_id": TID, "answers": {}, "in_chat": "typed it in the chat"})
            with mock.patch.object(server, "ROOT", root):
                entry = next(e for e in server.entries_and_chats()["entries"] if e["id"] == rid)
        self.assertEqual(entry["in_chat"], "typed it in the chat")
        self.assertEqual(entry["answers"], {})


class CloseQuestionInCmux(unittest.TestCase):
    QUESTION = "Merge api#935 first, then api#936 after dev is merged into its branch?"
    TERM = {"kind": "cmux", "surface": "SURFACE-1"}

    def run_close(self, screen, answered=False):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            out = screen if "read-screen" in cmd else ""
            return mock.Mock(returncode=0, stdout=out, stderr="")

        with tempfile.TemporaryDirectory() as root:
            rid, tid = "20990101-000000-abcdef", "toolu_close_q"
            server.write_json(os.path.join(root, rid + ".json"),
                              {"id": rid, "kind": "questions", "tool_use_id": tid,
                               "questions": [{"question": self.QUESTION}]})
            if answered:
                server.write_json(os.path.join(root, tid + ".answers.json"),
                                  {"tool_use_id": tid, "answers": {self.QUESTION: "Merge"}})
            with mock.patch.object(server, "ROOT", root), \
                    mock.patch.object(server.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(server.time, "sleep"):
                closed = server.close_question(self.TERM, rid, asking=lambda: False)
        return closed, [c for c in calls if "send-key" in c]

    def test_presses_escape_when_that_question_is_on_screen(self):
        closed, keys = self.run_close("  ☐ api#935  ☐ api#936\n│ " + self.QUESTION + "\n❯ 1. Merge")
        self.assertTrue(closed)
        self.assertEqual(len(keys), 1)
        self.assertEqual(keys[0][1:], ["send-key", "--surface", "SURFACE-1", "escape"])

    def test_never_presses_escape_when_another_screen_is_showing(self):
        closed, keys = self.run_close("❯ some other prompt the chat is busy with")
        self.assertFalse(closed)
        self.assertEqual(keys, [])

    def test_never_presses_escape_on_another_dialog_once_the_question_was_answered(self):
        # Answered in the chat already: its text is still in the transcript, but the open
        # dialog is a different one, so Esc would dismiss that instead.
        closed, keys = self.run_close("· " + self.QUESTION + " → Merge\n\nDo you want to proceed?\n❯ 1. Yes",
                                      answered=True)
        self.assertFalse(closed)
        self.assertEqual(keys, [])


class FollowPluginUpdates(unittest.TestCase):
    """A running server moves itself onto a newly installed plugin version, in the same process."""

    RID = "20990101-000000-abcdef.resp-0123abcd"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cache = os.path.join(self.tmp.name, "cache", "the-marketplace", "replies")
        self.old = self.script("0.2.2")
        self.installed = os.path.join(self.tmp.name, "installed_plugins.json")
        self.root = os.path.join(self.tmp.name, "r")
        os.makedirs(self.root)
        self.patches = [mock.patch.object(server, "INSTALLED", self.installed),
                        mock.patch.object(server, "ROOT", self.root)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def script(self, version, cache=None):
        d = os.path.join(cache or self.cache, version, "scripts")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "reply-audio-server.py")
        open(path, "w").close()
        return path

    def install(self, path):
        with open(self.installed, "w") as fh:
            json.dump({"plugins": {"replies@the-marketplace": [
                {"installPath": os.path.dirname(os.path.dirname(path))}]}}, fh)

    def response(self, status):
        server.write_json(os.path.join(self.root, self.RID + ".json"), {"id": self.RID, "status": status})

    def run_once(self, me, execv=None):
        """One pass of follow_installs: ("exec", argv, lock held), ("exit",), or None when it kept
        running."""
        def stop(*args):
            raise SystemExit(args)
        execv = execv or (lambda exe, argv: stop("exec", argv, server._resp_lock.locked()))
        with mock.patch.object(server.time, "sleep", side_effect=[None, StopIteration]), \
                mock.patch.object(server.os, "execv", side_effect=execv), \
                mock.patch.object(server.os, "_exit", side_effect=lambda code: stop("exit")):
            try:
                server.follow_installs(me)
            except SystemExit as done:
                return done.code
            except StopIteration:
                return None

    def test_switches_to_the_newly_installed_version(self):
        new = self.script("0.2.3")
        self.install(new)
        self.response("queued")  # waiting its turn, not being typed: no reason to hold the switch
        kind, argv, locked = self.run_once(self.old)
        self.assertEqual((kind, argv[1:3]), ("exec", ["-I", new]))
        self.assertTrue(locked, "exec'd without the lock deliver() needs to start typing")

    def test_stays_put_while_a_message_is_being_typed(self):
        self.install(self.script("0.2.3"))
        self.response("sending")
        self.assertIsNone(self.run_once(self.old))

    def test_stays_put_when_it_is_the_installed_version(self):
        self.install(self.old)
        self.assertIsNone(self.run_once(self.old))

    def test_ignores_a_replies_plugin_from_another_marketplace(self):
        other = self.script("9.9.9", cache=os.path.join(self.tmp.name, "cache", "elsewhere", "replies"))
        self.install(other)
        self.assertEqual(server.installed_server(self.old), "")

    def test_a_malformed_install_record_is_ignored(self):
        for body in ('{"plugins": "x"}', '{"plugins": []}', '{"plugins": {"replies@the-marketplace": ["x"]}}',
                     '{"plugins": {"replies@the-marketplace": [{"installPath": 5}]}}', "[" * 100000, "{"):
            with open(self.installed, "w") as fh:
                fh.write(body)
            self.assertEqual(server.installed_server(self.old), "", body[:40])
            self.assertIsNone(self.run_once(self.old), body[:40])

    def test_exits_once_its_files_are_gone_and_nothing_is_installed(self):
        os.remove(self.old)
        self.assertEqual(self.run_once(self.old), ("exit",))

    def test_an_update_that_removed_its_files_switches_rather_than_exits(self):
        new = self.script("0.2.3")
        self.install(new)
        os.remove(self.old)
        self.assertEqual(self.run_once(self.old)[0], "exec")
        self.response("sending")  # and while a message is being typed it neither switches nor exits
        self.assertIsNone(self.run_once(self.old))

    def test_a_failed_exec_keeps_it_running(self):
        def fail(exe, argv):
            raise OSError("exec failed")
        self.install(self.script("0.2.3"))
        self.assertIsNone(self.run_once(self.old, execv=fail))
        self.assertFalse(server._resp_lock.locked())


class TodoInProgress(unittest.TestCase):
    """To-do items can be open "[ ]", in progress "[/]" or done "[x]"; in progress counts as not done."""

    LIST = "# Things <!-- auto:on -->\n\n## Now\n- [ ] write it\n- [/] test it\n- [x] plan it\n"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "TODO_DIR", self.tmp.name)
        self.patch.start()
        with open(os.path.join(self.tmp.name, "master.md"), "w") as fh:
            fh.write(self.LIST)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def lines(self):
        with open(os.path.join(self.tmp.name, "master.md")) as fh:
            return fh.read().split("\n")

    def test_ticking_an_in_progress_item_marks_it_done(self):
        code, _ = server.toggle_todo(4, "test it", True, "master", state="done")
        self.assertEqual(code, 200)
        self.assertEqual(self.lines()[4], "- [x] test it")

    def test_pages_from_before_in_progress_still_tick_and_untick(self):
        self.assertEqual(server.toggle_todo(3, "write it", True, "master")[0], 200)
        self.assertEqual(self.lines()[3], "- [x] write it")
        self.assertEqual(server.toggle_todo(3, "write it", False, "master")[0], 200)
        self.assertEqual(self.lines()[3], "- [ ] write it")

    def test_in_progress_does_not_count_as_done(self):
        master = next(x for x in server.todo_lists() if x["id"] == "master")
        self.assertEqual((master["done"], master["total"]), (1, 3))

    def test_ai_can_tick_an_in_progress_item_but_not_a_done_one(self):
        rid = "20990101-000000-abcdef"
        results = server.auto_apply("master", [
            {"op": "check", "list": "master", "line": 4, "text": "test it", "reply": rid, "reason": "shipped"},
            {"op": "check", "list": "master", "line": 5, "text": "plan it", "reply": rid, "reason": "again"},
        ], {rid})
        why = {e["text"]: reason for e, reason in results}
        self.assertIsNone(why["test it"])
        self.assertEqual(why["plan it"], "already ticked")
        self.assertTrue(self.lines()[4].startswith("- [x] test it"))

    def test_the_toggle_route_passes_the_state_through(self):
        toggle = server.TODO_POSTS["/api/todo/toggle"]
        self.assertEqual(toggle({"list": "master", "line": 3, "text": "write it", "state": "progress"})[0], 200)
        self.assertEqual(self.lines()[3], "- [/] write it")

    def test_a_bad_state_is_refused(self):
        for bad in ("blocked", ["done"], {"a": 1}, 1):
            self.assertEqual(server.toggle_todo(3, "write it", None, "master", state=bad)[0], 400)

    def test_undoing_an_ai_tick_puts_an_in_progress_item_back_in_progress(self):
        rid = "20990101-000000-abcdef"
        server.auto_apply("master", [
            {"op": "check", "list": "master", "line": 4, "text": "test it", "reply": rid, "reason": "shipped"},
            {"op": "check", "list": "master", "line": 3, "text": "write it", "reply": rid, "reason": "shipped"},
        ], {rid})
        ticked = self.lines()
        self.assertEqual(server.undo_todo("master", 4, ticked[4][len("- [x] "):], "done")[0], 200)
        self.assertEqual(server.undo_todo("master", 3, ticked[3][len("- [x] "):], "done")[0], 200)
        self.assertEqual(self.lines()[3:5], ["- [ ] write it", "- [/] test it"])

    def test_undo_of_an_ai_tick_is_refused_once_the_item_is_no_longer_ticked(self):
        rid = "20990101-000000-abcdef"
        with open(os.path.join(self.tmp.name, "master.md"), "w") as fh:
            fh.write(self.LIST.replace("- [/] test it", f"- [/] test it <!-- ai done={rid} -->"))
        code, out = server.undo_todo("master", 4, f"test it <!-- ai done={rid} -->", "done")
        self.assertNotEqual(code, 200)
        self.assertEqual(self.lines()[4], f"- [/] test it <!-- ai done={rid} -->")


class RetryStuckResponses(unittest.TestCase):
    """Retry on a message held or failed on its way to a chat, driven through the real deliver()
    with only the terminal (tmux, cmux and ps) and sleep faked."""

    RID = "20990101-000000-abcdef.resp-0123abcd"
    SID = "11111111-2222-3333-4444-555555555555"
    SURFACE = "AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE"
    BLOCK = "block:01a23d90-d933-762a-91ea-3eb4b9b375dd"
    REX_SERVER = "unix:///Users/me/Library/Application%20Support/rex/server.sock"
    RULE = "─" * 40
    MESSAGE = "From the replies panel: please run the tests"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.kind, self.status = "cmux", "idle"
        self.suggestion, self.typed, self.cursor_at_start = "", "", False
        self.screen = None  # a whole screen to show instead of the input box
        self.box_rows = 0  # when set, the box shows only its last rows of text, as Claude scrolls a tall one
        self.folded = 0  # when set, Claude folded that many leading characters into "[Pasted text #1]"
        self.vt_gaps = False  # when set, Rex's vt capture draws the typed text's spaces as cursor moves
        self.name = ""  # when set, the chat's name, which Claude draws in the line above the box
        self.question_opens_while_typing = False
        self.submitted, self.started, self.rex_calls = [], [], []
        self.new_session_ok, self.tmux_session_alive = True, True
        for name in ("ROOT", "SESSIONS", "PROJECTS"):
            os.makedirs(os.path.join(self.root, name))
        patches = [mock.patch.object(server, n, os.path.join(self.root, n)) for n in ("ROOT", "SESSIONS", "PROJECTS")]
        patches += [mock.patch.object(server.subprocess, "run", side_effect=self.fake_run),
                    mock.patch.object(server.time, "sleep", side_effect=self.nap),
                    mock.patch.object(server, "REQUIRE_KEY", False),
                    mock.patch.dict(server._terminals, clear=True), mock.patch.dict(server._cwds, clear=True),
                    mock.patch.dict(server._reopening, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.chat_open(True)

    def nap(self, seconds):
        if seconds == server.DELIVERY_POLL:
            raise KeyboardInterrupt  # one pass of delivery_loop is enough

    def resumable(self):
        """Give the chat a transcript that names an existing folder, so it can be reopened."""
        os.makedirs(os.path.join(server.PROJECTS, "proj"), exist_ok=True)
        with open(os.path.join(server.PROJECTS, "proj", self.SID + ".jsonl"), "a") as fh:
            fh.write(json.dumps({"type": "user", "cwd": self.root}) + "\n")

    def chat_open(self, is_open):
        path = os.path.join(server.SESSIONS, "chat.json")
        if is_open:
            server.write_json(path, {"sessionId": self.SID, "pid": os.getpid(), "status": self.status})
        elif os.path.exists(path):
            os.remove(path)

    def set_status(self, status):
        self.status = status
        self.chat_open(True)

    def box(self, styled=True):
        if self.screen is not None:
            return self.screen
        # cmux sends plain text, so Claude's dim suggestion reads like typed text; tmux and Rex (vt) keep the dim code
        dim = styled and self.kind in ("tmux", "rex")
        top = f"{self.RULE} {self.name} ─" if self.name else self.RULE
        gaps = (lambda t: t.replace(" ", "\x1b[1C")) if self.vt_gaps and styled and self.kind == "rex" else str
        top = gaps(top)
        shown = self.typed or (self.suggestion and ("\x1b[2m" + self.suggestion + "\x1b[0m" if dim
                                                    else self.suggestion))
        if self.typed and self.folded:
            shown = "[Pasted text #1]" + self.typed[self.folded:]
        if self.typed and self.box_rows:
            rows = [shown[i:i + 30] for i in range(0, len(shown), 30)]
            if len(rows) > self.box_rows:
                hidden, rows = len(rows) - self.box_rows, rows[-self.box_rows:]
                body = "\n".join("  " + gaps(r) for r in rows)
                more = f" ↑ {hidden} more "  # dim, so tmux and Rex (vt) keep only the rule around it
                more = f"\x1b[2m{more}\x1b[0m" if dim else more
                return f"───{more}{top}\n{body}\n{self.RULE}\n"
        shown = gaps(shown) if self.typed else shown
        return f"{top}\n❯ {shown}\n{self.RULE}\n" if shown else f"{top}\n❯\n{self.RULE}\n"

    def type_text(self, text):
        self.typed = text if not self.typed else text + self.typed if self.cursor_at_start else self.typed + text
        if self.question_opens_while_typing:
            self.set_status("waiting")

    def fake_run(self, cmd, **kw):
        ok = lambda out="": mock.Mock(returncode=0, stdout=out, stderr="")
        if "new-session" in cmd:
            self.started.append(cmd)
            return mock.Mock(returncode=0 if self.new_session_ok else 1, stdout="", stderr="")
        if "has-session" in cmd:
            return mock.Mock(returncode=0 if self.tmux_session_alive else 1, stdout="", stderr="")
        if cmd[0] == "ps":
            env = {"tmux": "TMUX=/tmp/sock,1,0 TMUX_PANE=%1", "cmux": f"CMUX_SURFACE_ID={self.SURFACE}",
                   # a Rex server started from a cmux shell hands its panes cmux's variable too
                   "rex": f"CMUX_SURFACE_ID={self.SURFACE} REX_BLOCK={self.BLOCK} REX_SERVER={self.REX_SERVER}",
                   }.get(self.kind, "")
            return ok(f"claude {env}\n")
        if "read-screen" in cmd or "capture-pane" in cmd:
            return ok(self.box())
        if cmd[0] == server.REX:
            self.rex_calls.append(cmd)
            if "capture" in cmd:  # Rex prints the scrollback above the screen
                return ok("old scrollback\n" * 100 + self.box(styled="--format=vt" in cmd))
            if "send" in cmd:
                self.type_text(kw["input"])
                return ok()
        if "surface.send_text" in cmd:
            self.type_text(json.loads(cmd[-1])["text"])
        elif "send-keys" in cmd and "-l" in cmd:
            self.type_text(cmd[-1])
        elif cmd[-1] in ("enter", "Enter"):  # the chat takes the line and writes it to its transcript
            self.submitted.append(self.typed)
            os.makedirs(os.path.join(server.PROJECTS, "proj"), exist_ok=True)
            with open(os.path.join(server.PROJECTS, "proj", self.SID + ".jsonl"), "a") as fh:
                fh.write(json.dumps({"type": "user", "message": {"content": self.typed}}) + "\n")
            self.typed = ""
        return ok()

    def put(self, **r):
        server.write_json(server.resp_path(self.RID), dict(
            {"id": self.RID, "text": "please run the tests", "session_id": self.SID, "status": "queued",
             "created": 1}, **r))

    def get(self):
        return server.load(server.resp_path(self.RID))

    def deliver(self):
        r = self.get()
        if r and r.get("status") == "queued":
            server.deliver(r)
        return self.get()

    def post_retry(self):
        """POST /api/respond/retry through the real request handler, as the page sends it."""
        body = json.dumps({"id": self.RID}).encode()
        h = server.Handler.__new__(server.Handler)
        h.command, h.path, h.request_version, h.requestline = "POST", "/api/respond/retry", "HTTP/1.1", ""
        h.client_address, h.server = ("127.0.0.1", 0), mock.Mock(server_address=("127.0.0.1", 0))
        h.headers = {"Host": "127.0.0.1", "X-Replies": "1", "Content-Length": str(len(body))}
        h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
        with mock.patch.object(h, "log_message"):
            h.do_POST()
        return int(h.wfile.getvalue().split(b" ", 2)[1])

    def held_by_a_suggestion(self):
        self.suggestion = "try: summarise the diff"
        self.put()
        r = self.deliver()
        self.assertEqual((r["hold"], self.submitted), ("draft", []))
        return r

    def test_a_cmux_suggestion_is_typed_over_once_on_retry(self):
        self.assertTrue(server.public_resp(self.held_by_a_suggestion())["retryable"])
        self.assertEqual(self.post_retry(), 200)
        self.assertEqual(self.deliver()["status"], "sent")
        self.assertEqual(server.retry_response(self.RID)[0], 409)
        self.deliver()
        self.assertEqual(self.submitted, [self.MESSAGE])

    def test_a_real_draft_is_never_sent_mixed_in(self):
        for at_start in (False, True):
            with self.subTest(cursor_at_start=at_start):
                self.cursor_at_start, self.typed, self.submitted = at_start, "my own half-written thought", []
                self.put(hold="draft", retryable=True, force_at=server.time.time())
                r = self.deliver()
                self.assertEqual(self.submitted, [])
                self.assertEqual((r["status"], r["retryable"]), ("failed", False))
                self.assertIn("other text", r["error"])

    def test_retry_types_nothing_without_a_one_line_input_box(self):
        self.screen = f"{self.RULE}\n❯ 1. Yes\n  2. No\n{self.RULE}\n"
        self.put(hold="draft", retryable=True, force_at=server.time.time())
        r = self.deliver()
        self.assertEqual((r["hold"], self.typed, "force_at" in r, r["retryable"]), ("draft", "", False, False))

    def test_a_stale_retry_lapses(self):
        self.suggestion = "try: summarise the diff"
        self.put(hold="draft", retryable=True, force_at=server.time.time() - server.RETRY_SECONDS - 1)
        r = self.deliver()
        self.assertEqual((r["hold"], self.typed, "force_at" in r), ("draft", "", False))

    def test_retry_waits_while_a_question_is_open(self):
        self.held_by_a_suggestion()
        self.assertEqual(server.retry_response(self.RID)[0], 200)
        self.set_status("waiting")
        r = self.deliver()
        self.assertEqual((r["hold"], r["retryable"], self.typed), ("dialog", False, ""))
        self.assertEqual(server.retry_response(self.RID)[0], 409)

    def test_a_held_message_whose_chat_is_reopening_is_not_retried(self):
        self.held_by_a_suggestion()
        self.chat_open(False)
        self.resumable()
        self.put(hold="draft", retryable=True, reopen=True)
        self.assertEqual(self.deliver()["hold"], "resuming")
        self.assertEqual(server.retry_response(self.RID)[0], 409)

    def test_a_rex_chat_is_typed_into_over_its_dim_suggestion(self):
        self.kind, self.suggestion = "rex", "try: summarise the diff"
        self.put()
        self.assertEqual(self.deliver()["status"], "sent")
        self.assertEqual(self.submitted, [self.MESSAGE])
        self.assertEqual(server.terminal_of(os.getpid(), self.SID),
                         {"kind": "rex", "block": self.BLOCK, "server": self.REX_SERVER})
        for cmd in self.rex_calls:  # every call goes to the chat's own Rex server and pane
            self.assertEqual(cmd[1:3], ["-S", self.REX_SERVER])
            self.assertIn(self.BLOCK, cmd)
        self.assertIn(["send-key", "-b", self.BLOCK, "enter"], [c[3:] for c in self.rex_calls])

    LONG = "Decisions from the map: 1. keep the sizing rule from the trial parts pull. " * 6

    def test_a_message_taller_than_the_input_box_is_sent(self):
        # the box scrolls, so its ❯ line and the message's start are out of sight under "↑ N more"
        for kind in ("rex", "tmux", "cmux"):
            with self.subTest(kind=kind):
                self.kind, self.box_rows, self.submitted = kind, 3, []
                self.put(text=self.LONG.strip())
                self.assertEqual(self.deliver()["status"], "sent")
                self.assertEqual(self.submitted, ["From the replies panel: " + self.LONG.strip()])

    def test_a_long_paste_folded_into_a_placeholder_is_sent(self):
        # Rex types a long message in chunks; Claude folds the first into "[Pasted text #1]"
        for rows in (0, 3):
            with self.subTest(box_rows=rows):
                self.kind, self.folded, self.vt_gaps, self.box_rows, self.submitted = "rex", 50, True, rows, []
                self.put(text=self.LONG.strip())
                self.assertEqual(self.deliver()["status"], "sent")
                self.assertEqual(len(self.submitted), 1)

    def test_a_rex_box_read_without_its_spaces_is_sent(self):
        self.kind, self.vt_gaps = "rex", True
        self.put()
        self.assertEqual(self.deliver()["status"], "sent")
        self.assertEqual(self.submitted, [self.MESSAGE])

    def test_a_named_chat_is_typed_into(self):
        # Claude draws a named chat's name in the line above its box: "──── my chat ─"
        for kind in ("rex", "tmux", "cmux"):
            for name in ("repo-cleanup-skill", "my long chat name"):
                for gaps in (False, True):
                    for rows in (0, 3):
                        with self.subTest(kind=kind, name=name, vt_gaps=gaps, box_rows=rows):
                            self.kind, self.name, self.vt_gaps, self.box_rows = kind, name, gaps, rows
                            self.submitted = []
                            self.put(text=self.LONG.strip())
                            self.assertEqual(self.deliver()["status"], "sent")
                            self.assertEqual(self.submitted, ["From the replies panel: " + self.LONG.strip()])

    def test_a_draft_in_a_named_chat_is_still_held(self):
        for kind in ("rex", "tmux", "cmux"):
            with self.subTest(kind=kind):
                self.kind, self.name, self.typed = kind, "my-chat", "my own half-written thought"
                self.put()
                r = self.deliver()
                self.assertEqual((r["status"], r["hold"], self.submitted), ("queued", "draft", []))

    def test_a_named_cmux_chat_showing_a_suggestion_can_be_retried(self):
        self.name = "my-chat"
        self.assertTrue(server.public_resp(self.held_by_a_suggestion())["retryable"])
        self.assertEqual(self.post_retry(), 200)
        self.assertEqual(self.deliver()["status"], "sent")
        self.assertEqual(self.submitted, [self.MESSAGE])

    def test_a_box_holding_something_else_is_left_unsent_and_says_so(self):
        self.kind = "rex"
        self.put()
        with mock.patch.object(self, "type_text", lambda text: setattr(self, "typed", "something else")):
            r = self.deliver()
        self.assertEqual((r["status"], self.submitted), ("failed", []))
        self.assertIn("didn't show", r["error"])

    def test_a_rex_draft_is_held_and_never_offered_a_retry(self):
        self.kind, self.typed = "rex", "my own half-written thought"
        self.put()
        r = self.deliver()
        self.assertEqual((r["hold"], r["retryable"], self.submitted), ("draft", False, []))

    def test_retry_is_not_offered_where_the_draft_is_real(self):
        self.kind, self.typed = "tmux", "my own half-written thought"  # tmux shows dim text, so this is typed
        self.put()
        r = self.deliver()
        self.assertEqual((r["hold"], r["retryable"]), ("draft", False))
        self.assertEqual(server.retry_response(self.RID)[0], 409)

    def test_a_message_that_may_have_reached_the_chat_is_never_retried(self):
        self.question_opens_while_typing = True
        self.put()
        r = self.deliver()
        self.assertEqual((r["status"], self.submitted), ("failed", []))
        self.assertEqual(server.retry_response(self.RID)[0], 409)
        self.put(status="failed", error="Interrupted. Check the chat.")  # a record from before Retry
        self.assertEqual(server.retry_response(self.RID)[0], 409)

    def test_a_chat_that_closed_is_reopened_on_retry(self):
        self.chat_open(False)
        self.put()
        self.assertEqual(self.deliver()["error"], "That chat has closed.")
        self.assertEqual(server.retry_response(self.RID)[0], 409)  # nothing to reopen it from
        self.resumable()
        self.put()
        self.assertTrue(self.deliver()["retryable"])
        self.assertEqual(server.retry_response(self.RID)[0], 200)
        r = self.get()
        self.assertEqual((r["status"], "error" in r, "retryable" in r), ("queued", False, False))
        self.deliver()
        self.assertEqual(len(self.started), 1)
        self.chat_open(True)
        self.deliver()
        self.assertEqual(self.submitted, [self.MESSAGE])

    def test_a_chat_that_could_not_reopen_is_started_again_on_retry(self):
        self.chat_open(False)
        self.resumable()
        for cause in ("start failed", "chat exited"):
            with self.subTest(cause):
                self.started = []
                server._reopening.clear()
                self.new_session_ok, self.tmux_session_alive = cause != "start failed", cause != "chat exited"
                self.put(reopen=True)
                r = self.deliver() if cause == "start failed" else (self.deliver(), self.deliver())[1]
                self.assertEqual((r["error"], r["retryable"]), (server.CANT_REOPEN, True))
                self.assertEqual(server.retry_response(self.RID)[0], 200)
                self.new_session_ok = True
                self.deliver()
                self.assertEqual(len(self.started), 2)

    def test_only_the_first_message_to_a_chat_can_be_retried(self):
        self.suggestion = "try: summarise the diff"
        self.put(hold="draft", retryable=True, created=2)  # it was first, until an earlier one came in
        first = "20990101-000000-abcdef.resp-99999999"
        server.write_json(server.resp_path(first), {"id": first, "text": "first", "session_id": self.SID,
                                                    "status": "queued", "created": 1})
        with self.assertRaises(KeyboardInterrupt):
            server.delivery_loop()
        self.assertEqual((self.get()["hold"], self.get()["retryable"]), ("draft", False))
        self.assertEqual(server.retry_response(self.RID)[0], 409)

    def test_a_failure_retry_cannot_fix_offers_no_retry(self):
        with self.subTest("chat left tmux and cmux"):
            self.kind = "plain"
            self.put(hold="draft", retryable=True)
            r = self.deliver()
            self.assertEqual((r["error"], r["retryable"]), (server.NO_TERMINAL, False))
        with self.subTest("no folder to reopen it in"):
            self.chat_open(False)
            self.put(reopen=True)
            r = self.deliver()
            self.assertEqual((r["error"], r["retryable"], self.started), (server.CANT_REOPEN, False, []))

    def test_a_message_cancelled_while_its_chat_is_checked_stays_cancelled(self):
        self.chat_open(False)
        self.resumable()
        self.put()
        r = self.get()  # the delivery loop's copy
        self.assertEqual(server.cancel_response(self.RID)[0], 200)
        server.deliver(r)
        self.assertIsNone(self.get())
        self.assertEqual(server.retry_response(self.RID)[0], 404)

    def test_a_retried_message_can_still_be_cancelled(self):
        self.held_by_a_suggestion()
        self.assertEqual(server.retry_response(self.RID)[0], 200)
        self.assertEqual(server.cancel_response(self.RID)[0], 200)
        self.assertIsNone(self.deliver())
        self.assertEqual(self.typed, "")

    def test_unknown_or_malformed_ids_are_refused(self):
        self.assertEqual(server.retry_response(self.RID)[0], 404)
        for bad in ("../x", "", None, "20990101-000000-abcdef"):
            self.assertEqual(server.retry_response(bad)[0], 400, bad)


class CaptionScripts(unittest.TestCase):
    """GET /api/script serves the spoken script of exactly the clip asked for."""

    RID = "20990101-000000-abcdef"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(server, "ROOT", self.tmp.name)
        self.patch.start()
        server.write_json(os.path.join(self.tmp.name, self.RID + ".json"), {
            "id": self.RID, "kind": "questions", "audio": self.RID + ".mp3", "script": "The reply itself.",
            "questions": [{"audio": self.RID + "-q0.mp3", "script": "First question, spoken."},
                          {"audio": self.RID + "-q1.mp3"}]})

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_each_clip_gets_its_own_script(self):
        self.assertEqual(server.clip_script(self.RID + ".mp3"), (200, {"text": "The reply itself."}))
        self.assertEqual(server.clip_script(self.RID + "-q0.mp3"), (200, {"text": "First question, spoken."}))

    def test_a_clip_without_a_script_is_not_found(self):
        self.assertEqual(server.clip_script(self.RID + "-q1.mp3")[0], 404)
        self.assertEqual(server.clip_script("20990101-000000-000000.mp3")[0], 404)

    def test_only_clip_file_names_are_accepted(self):
        for bad in ("../../etc/passwd", self.RID + ".json", "", None, 5):
            self.assertEqual(server.clip_script(bad)[0], 400, bad)


class VoiceSwitch(unittest.TestCase):
    """The page's Voice switch: off, a chat's replies make no spoken clip (no rewrite, no voice engine)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "r")
        os.makedirs(self.out)
        voice = os.path.join(self.tmp.name, "voice.json")
        self.patches = [mock.patch.object(server, "ROOT", self.out),
                        mock.patch.object(server, "VOICE_FILE", voice),
                        mock.patch.object(hook, "VOICE_FILE", voice),
                        mock.patch.object(hook, "OUT_DIR", self.out)]
        for pt in self.patches:
            pt.start()

    def tearDown(self):
        for pt in self.patches:
            pt.stop()
        self.tmp.cleanup()

    def test_voice_is_on_until_turned_off_and_the_hook_reads_the_switch(self):
        self.assertTrue(hook.voice_on())
        self.assertTrue(server.voice_on())
        self.assertEqual(server.set_voice_on(False), (200, {"on": False}))
        self.assertEqual((server.voice_on(), hook.voice_on()), (False, False))
        self.assertEqual(server.set_voice_on(True), (200, {"on": True}))
        self.assertTrue(hook.voice_on())

    def test_only_true_or_false_is_saved(self):
        server.set_voice_on(False)
        for bad in ("off", 0, None, []):
            self.assertEqual(server.set_voice_on(bad)[0], 400, bad)
        self.assertFalse(hook.voice_on())

    def test_a_hand_edited_or_broken_file_leaves_voice_on(self):
        for raw in ('{"on": 0}', '{"on": "no"}', '[false]', "false", "not json", ""):
            with open(hook.VOICE_FILE, "w") as fh:
                fh.write(raw)
            self.assertTrue(hook.voice_on(), raw)

    def test_off_a_long_reply_still_rolls_in_as_text_with_no_rewrite_or_voice(self):
        server.set_voice_on(False)
        written = "Voice stays off for now. " + "a long written reply " * 40
        with mock.patch.object(hook, "last_reply_text", return_value=written), \
                mock.patch.object(hook, "spawn") as spawn, mock.patch.object(hook, "ask_claude") as rewrite, \
                mock.patch.object(hook, "render") as tts:
            hook.on_stop({"session_id": "s1"})
        spawn.assert_not_called()
        rewrite.assert_not_called()
        tts.assert_not_called()
        self.assertEqual(sorted(n.rsplit(".", 1)[1] for n in os.listdir(self.out)), ["json", "txt"])
        (rid,) = {n.split(".")[0] for n in os.listdir(self.out)}
        e = json.load(open(os.path.join(self.out, rid + ".json")))
        self.assertEqual((e["kind"], e["status"], e["title"]), ("reply", "text", "Voice stays off for now."))
        self.assertEqual(open(os.path.join(self.out, rid + ".txt")).read(), written)
        feed = server.entries_and_chats()["entries"]
        self.assertEqual([(x["id"], x["status"]) for x in feed], [(rid, "text")])

    def test_off_a_short_reply_still_makes_no_row(self):
        server.set_voice_on(False)
        with mock.patch.object(hook, "last_reply_text", return_value="ok, done"):
            hook.on_stop({"session_id": "s1"})
        self.assertEqual(os.listdir(self.out), [])

    def text_entry(self, rid="20990101-000000-abcdef"):
        server.set_voice_on(False)
        with mock.patch.object(hook, "last_reply_text", return_value="a long written reply " * 40), \
                mock.patch.object(hook, "new_id", return_value=rid):
            hook.on_stop({"session_id": "s1"})
        return rid

    def test_play_on_a_text_row_voices_it_through_the_hooks_own_render(self):
        rid = self.text_entry()
        with mock.patch.object(server.subprocess, "Popen") as popen:
            self.assertEqual(server.voice_now(rid), (200, {"status": "rendering"}))
            self.assertEqual(server.voice_now(rid), (200, {"status": "rendering"}))  # a second tap: no second render
        popen.assert_called_once()
        self.assertEqual(popen.call_args.kwargs["env"]["REPLIES_MODEL"], server.map_model())
        argv = popen.call_args[0][0]
        self.assertEqual(argv[-2:], ["--render-reply", rid])
        self.assertEqual(os.path.basename(argv[-3]), "reply-audio.py")
        self.assertTrue(os.path.isfile(argv[-3]))
        self.assertEqual(json.load(open(os.path.join(self.out, rid + ".json")))["status"], "rendering")
        # The child it starts is the same render a voiced reply gets: rewrite, voice, ready.
        with mock.patch.object(hook, "ask_claude", return_value="Spoken title\n\nSpoken body here."), \
                mock.patch.object(hook, "STYLE_FILE", os.path.join(self.tmp.name, "style.json")), \
                mock.patch.object(hook, "render_timed", return_value=None), \
                mock.patch.object(hook, "plan_visuals", return_value=[]), \
                mock.patch.object(hook, "plan_brief", return_value=None):
            hook.render_reply(rid)
        e = json.load(open(os.path.join(self.out, rid + ".json")))
        self.assertEqual((e["status"], e["title"]), ("ready", "Spoken title"))
        self.assertFalse(os.path.exists(os.path.join(self.out, rid + ".txt")))

    def test_voicing_is_refused_for_bad_ids_unknown_rows_and_lost_text(self):
        for bad in ("../x", "", None, 5, "20990101-000000-ABCDEF"):
            self.assertEqual(server.voice_now(bad)[0], 400, bad)
        self.assertEqual(server.voice_now("20990101-000000-000000")[0], 404)
        rid = self.text_entry()
        os.remove(os.path.join(self.out, rid + ".txt"))
        with mock.patch.object(server.subprocess, "Popen") as popen:
            self.assertEqual(server.voice_now(rid)[0], 410)
        popen.assert_not_called()
        self.assertEqual(json.load(open(os.path.join(self.out, rid + ".json")))["status"], "text")

    def test_a_voice_that_wont_start_leaves_the_row_as_text(self):
        rid = self.text_entry()
        with mock.patch.object(server.subprocess, "Popen", side_effect=OSError):
            self.assertEqual(server.voice_now(rid)[0], 500)
        self.assertEqual(json.load(open(os.path.join(self.out, rid + ".json")))["status"], "text")

    def test_an_already_voiced_reply_is_left_alone(self):
        rid = "20990101-000000-abcdef"
        server.write_json(os.path.join(self.out, rid + ".json"), {"id": rid, "kind": "reply", "status": "ready"})
        with mock.patch.object(server.subprocess, "Popen") as popen:
            self.assertEqual(server.voice_now(rid), (200, {"status": "ready"}))
        popen.assert_not_called()

    def test_a_text_rows_card_shows_the_written_reply(self):
        rid = self.text_entry()
        code, out = server.reply_brief(rid)
        self.assertEqual(code, 200)
        self.assertTrue(out["written"])
        self.assertFalse(out["final"])  # an open card keeps asking, so it shows the brief once voiced
        self.assertIn("a long written reply", out["text"])

    def test_off_entries_older_than_a_week_are_still_pruned(self):
        server.set_voice_on(False)
        old = os.path.join(self.out, "20990101-000000-abcdef.json")
        with open(old, "w") as fh:
            fh.write("{}")
        week_ago = os.path.getmtime(old) - (hook.KEEP_DAYS + 1) * 86400
        os.utime(old, (week_ago, week_ago))
        with mock.patch.object(hook, "last_reply_text", return_value="a long written reply " * 40):
            hook.on_stop({"session_id": "s1"})
        self.assertFalse(os.path.exists(old))

    def test_on_the_same_reply_is_voiced(self):
        with mock.patch.object(hook, "last_reply_text", return_value="a long written reply " * 40), \
                mock.patch.object(hook, "spawn") as spawn:
            hook.on_stop({"session_id": "s1"})
        self.assertEqual(spawn.call_args[0][0], "--render-reply")

    def test_off_a_question_card_still_shows_ready_with_no_audio_or_rewrite(self):
        server.set_voice_on(False)
        payload = {"session_id": "s1", "tool_use_id": "t1", "tool_input": {"questions": [{
            "header": "Pick", "question": "Which way? More detail here.",
            "options": [{"label": "A", "description": "Go left. Slower."},
                        {"label": "B", "description": "Go right."}]}]}}
        with mock.patch.object(hook, "spawn") as spawn, mock.patch.object(hook, "ask_claude") as rewrite, \
                mock.patch.object(hook, "render") as tts:
            hook.on_questions(payload)
        spawn.assert_not_called()
        rewrite.assert_not_called()
        tts.assert_not_called()
        (name,) = os.listdir(self.out)
        e = json.load(open(os.path.join(self.out, name)))
        self.assertEqual(e["status"], "ready")
        q = e["questions"][0]
        self.assertEqual(q["summary"], "Which way?")
        self.assertEqual([o["gist"] for o in q["options"]], ["Go left.", "Go right."])
        self.assertNotIn("audio", q)
        self.assertEqual([(o["pros"], o["cons"], o["when"]) for o in q["options"]], [([], [], "")] * 2,
                         "no trade-offs are made up for a description that doesn't give them")

    def question_entry(self, options):
        server.set_voice_on(False)
        hook.on_questions({"session_id": "s1", "tool_use_id": "t1", "tool_input": {"questions": [{
            "header": "Test rows", "question": "Should a test and its results live on separate rows?", "options": options}]}})
        (name,) = os.listdir(self.out)
        return name[:-5], lambda: json.load(open(os.path.join(self.out, name)))["questions"][0]

    def test_a_grill_style_option_is_laid_out_word_for_word(self):
        _, q = self.question_entry([
            {"label": "Split them (Recommended)", "description": "Pro: history survives every build. Con: two tables to keep in step. Pick if: you ship more than once."},
            {"label": "Keep one row", "description": "Fastest today. Pro: nothing to migrate. Con: 1.0.3 results are overwritten."}])
        a, b = q()["options"]
        self.assertEqual((a["pros"], a["cons"], a["when"]),
                         (["history survives every build"], ["two tables to keep in step"], "you ship more than once"))
        self.assertEqual((b["pros"], b["cons"], b["when"]), (["nothing to migrate"], ["1.0.3 results are overwritten"], ""))

    def test_the_summary_model_fills_trade_offs_only_where_the_description_has_no_labels(self):
        rid, q = self.question_entry([
            {"label": "Split them", "description": "Pro: history survives. Con: two tables."},
            {"label": "Keep one row", "description": "Nothing to migrate, but old results are overwritten."}])
        said = {"questions": [{"summary": "Should tests and results be split?", "options": [
            {"label": "Split them", "gist": "g", "pros": ["made up"], "cons": [], "when": "made up"},
            {"label": "Keep one row", "gist": "g", "pros": ["Nothing to migrate"], "cons": ["Old results are overwritten", 7], "when": ""}]}]}
        ask = lambda prompt, text: json.dumps(said) if prompt == hook.QUESTIONS_PROMPT else "word " * 30
        with mock.patch.object(hook, "ask_claude", side_effect=ask), mock.patch.object(hook, "render"):
            hook.render_questions(rid)
        a, b = q()["options"]
        self.assertEqual((a["pros"], a["cons"], a["when"]), (["history survives"], ["two tables"], ""),
                         "a labelled description is taken word for word, never the model's restatement")
        self.assertEqual((b["pros"], b["cons"]), (["Nothing to migrate"], ["Old results are overwritten"]))

    def test_the_page_reads_and_posts_the_switch_on_an_allowed_route(self):
        handler = open(os.path.join(SCRIPTS, "reply-audio-server.py"), encoding="utf-8").read()
        posts = handler[handler.index('elif path in ("/api/respond"'):handler.index("or path in TODO_POSTS")]
        self.assertIn('"/api/voice"', posts)
        self.assertIn("post('/api/voice'", server.PAGE)
        self.assertIn("fetch('/api/voice'", server.PAGE)
        self.assertIn('id="von"', server.PAGE)
        self.assertIn('"/api/voice/now"', posts)
        self.assertIn("post('/api/voice/now'", server.PAGE)


class VoiceStyle(unittest.TestCase):
    """The page saves Relaxed, Standard or Brief; the reply hook writes and voices new replies in it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = os.path.join(self.tmp.name, "r")
        os.makedirs(root)
        self.patches = [mock.patch.object(server, "ROOT", root),
                        mock.patch.object(server, "STYLE_FILE", os.path.join(self.tmp.name, "style.json")),
                        mock.patch.object(hook, "STYLE_FILE", os.path.join(self.tmp.name, "style.json"))]
        for pt in self.patches:
            pt.start()

    def tearDown(self):
        for pt in self.patches:
            pt.stop()
        self.tmp.cleanup()

    def test_the_hook_reads_what_the_page_saved(self):
        self.assertEqual(hook.voice_style(), "standard")
        self.assertEqual(server.set_voice_style("relaxed"), (200, {"style": "relaxed"}))
        self.assertEqual((server.voice_style(), hook.voice_style()), ("relaxed", "relaxed"))

    def test_only_known_styles_are_saved(self):
        for bad in ("slow", "", None, ["brief"]):
            self.assertEqual(server.set_voice_style(bad)[0], 400, bad)
        self.assertEqual(hook.voice_style(), "standard")

    def test_a_hand_edited_style_file_falls_back_to_standard(self):
        for raw in ('{"style": []}', '{"style": {}}', '["brief"]', '"brief"', "not json", ""):
            with open(hook.STYLE_FILE, "w") as fh:
                fh.write(raw)
            self.assertEqual(hook.voice_style(), "standard", raw)

    def test_a_new_reply_is_written_and_voiced_in_the_saved_style(self):
        out = os.path.join(self.tmp.name, "r")
        rid = "20990101-000000-abcdef"
        for style, speed in (("relaxed", 0.85), ("standard", 1.0), ("brief", 1.1)):
            server.set_voice_style(style)
            with open(os.path.join(out, rid + ".txt"), "w") as fh:
                fh.write("written reply " * 80)
            hook.write_json(os.path.join(out, rid + ".json"),
                            {"id": rid, "kind": "reply", "status": "rendering", "audio": rid + ".mp3"})
            with mock.patch.object(hook, "OUT_DIR", out), \
                    mock.patch.object(hook, "ask_claude", return_value=OneMp3PerReply.MODEL_OUT) as rewrite, \
                    mock.patch.object(hook._NO_PROXY, "open", side_effect=OSError("no network in tests")), \
                    mock.patch.object(hook, "render") as tts:
                hook.render_reply(rid)
            self.assertIn(hook.rewrite_prompt(style), [c[0][0] for c in rewrite.call_args_list])
            self.assertEqual(tts.call_args[0][2], speed)
            self.assertEqual(json.load(open(os.path.join(out, rid + ".json")))["style"], style)

    def test_the_page_posts_its_style_to_an_allowed_route(self):
        handler = open(os.path.join(SCRIPTS, "reply-audio-server.py"), encoding="utf-8").read()
        posts = handler[handler.index('elif path in ("/api/respond"'):handler.index("or path in TODO_POSTS")]
        self.assertIn('"/api/style"', posts)
        self.assertIn("post('/api/style'", server.PAGE)

    def test_each_style_changes_the_script_length_asked_for(self):
        prompts = {st: hook.rewrite_prompt(st) for st in hook.STYLES}
        self.assertEqual(len(set(prompts.values())), 3)
        self.assertNotIn("@@LENGTH@@", "".join(prompts.values()))

    LONG = ("The deploy is done. " + " ".join(f"Item {i} has a few more words to say here." for i in range(60))
            + " Two smaller items are in the written reply. Should I merge it now?")

    def test_an_over_long_script_keeps_its_outcome_and_question_and_names_the_cut(self):
        cap = hook.STYLES["standard"]["cap"]
        out = hook.fit_script(self.LONG, cap)
        self.assertLessEqual(len(out.split()), cap)
        self.assertTrue(out.startswith("The deploy is done. Item 0 "))
        self.assertTrue(out.endswith(hook.LEFT_FOR_TEXT + " Should I merge it now?"))
        self.assertNotIn("Two smaller items", out)  # the model's count no longer holds after the cut
        self.assertNotIn("Item 59", out)  # ranked most important first, so the end of the body goes

    def test_the_cap_holds_for_scripts_that_cant_be_cut_by_sentence(self):
        cap = hook.STYLES["standard"]["cap"]
        long_opening = "Here is everything: " + "item, " * 300 + "done. Next one. Should I merge?"
        two_sentences = "word " * 300 + "end. Should I merge?"
        no_punctuation = "\n".join(["a list line with no stop at all"] * 60)
        for script in (long_opening, two_sentences, no_punctuation):
            self.assertLessEqual(len(hook.fit_script(script, cap).split()), cap)

    def test_an_abbreviation_does_not_end_a_sentence_when_cutting(self):
        script = ("The deploy is done. It covers small tools, e.g. the linter and the formatter. "
                  + " ".join(f"Item {i} has a few more words to say here." for i in range(60)) + " Should I merge?")
        self.assertEqual(hook.sentences("It covers small tools, e.g. the linter. Then more. Done?"),
                         ["It covers small tools, e.g. the linter.", "Then more.", "Done?"])
        out = hook.fit_script(script, hook.STYLES["standard"]["cap"])
        self.assertIn("e.g. the linter and the formatter.", out)

    def test_the_models_own_leftover_count_goes_wherever_it_sits(self):
        script = ("The deploy is done. Two smaller items are in the written reply. "
                  + " ".join(f"Item {i} has a few more words to say here." for i in range(60)) + " Should I merge?")
        out = hook.fit_script(script, hook.STYLES["standard"]["cap"])
        self.assertEqual(out.count("written reply"), 1)

    def test_a_script_within_the_cap_is_left_alone(self):
        short = "The deploy is done. Nothing needs you. Two smaller items are in the written reply."
        self.assertEqual(hook.fit_script(short, hook.STYLES["standard"]["cap"]), short)

    def test_only_standard_scripts_are_cut_to_the_cap(self):
        out = os.path.join(self.tmp.name, "r")
        rid = "20990101-000000-abcdef"
        for style, cut in (("standard", True), ("relaxed", False), ("brief", False)):
            server.set_voice_style(style)
            with open(os.path.join(out, rid + ".txt"), "w") as fh:
                fh.write("written reply " * 80)
            hook.write_json(os.path.join(out, rid + ".json"),
                            {"id": rid, "kind": "reply", "status": "rendering", "audio": rid + ".mp3"})
            claude = lambda prompt, text: "[]" if prompt == hook.VISUALS_PROMPT else "Deploy Status\n\n" + self.LONG
            with mock.patch.object(hook, "OUT_DIR", out), \
                    mock.patch.object(hook, "ask_claude", side_effect=claude), \
                    mock.patch.object(hook._NO_PROXY, "open", side_effect=OSError("no network in tests")), \
                    mock.patch.object(hook, "render"):
                hook.render_reply(rid)
            script = json.load(open(os.path.join(out, rid + ".json")))["script"]
            self.assertEqual(len(script.split()) <= hook.STYLES["standard"]["cap"], cut, style)

    def test_brief_asks_for_a_short_script(self):
        # Brief asked for "40 to 100 words" and came out at 172-185: the model reads a range as room.
        # It now states one hard ceiling, no longer than the shortest Standard script.
        brief = hook.STYLES["brief"]["length"]
        # Standard reads a range as room the same way (asked 130 to 170, wrote ~200), so it states a
        # ceiling too; Brief's stays below it.
        ceiling = re.findall(r"at most (\d+) words", brief)
        standard = re.findall(r"at most (\d+) words", hook.STYLES["standard"]["length"])
        self.assertEqual(len(ceiling), 1, brief)
        self.assertEqual(len(standard), 1)
        for text in (brief, hook.STYLES["standard"]["length"]):
            self.assertNotRegex(text, r"\d+ to \d+ words")
        self.assertLess(int(ceiling[0]), int(standard[0]))
        self.assertIn(brief, hook.rewrite_prompt("brief"))

    def test_relaxed_and_brief_are_voiced_slower_and_quicker(self):
        sent = []
        with mock.patch.object(hook, "_post", side_effect=lambda url, payload, tmp, out: sent.append(payload)), \
                mock.patch.object(hook, "voicemode_tts", return_value=("http://127.0.0.1:8880/v1/audio/speech", "af_sky")):
            for st in ("relaxed", "standard", "brief"):
                hook.render("hello", os.path.join(self.tmp.name, st + ".mp3"), hook.STYLES[st]["speed"])
        speeds = [p.get("speed", 1.0) for p in sent]
        self.assertTrue(speeds[0] < speeds[1] == 1.0 < speeds[2], speeds)


class VisualCaptions(unittest.TestCase):
    """A reply's visual plan: cleaned beats, timed to the voice's own word timings, served with the script."""

    SCRIPT = "The login test was failing. I made it wait for the cookie. It passed fifty runs."
    WORDS = [[w, round(i * 0.4, 2), round(i * 0.4 + 0.35, 2)] for i, w in enumerate(SCRIPT.replace(".", "").split())]

    def test_beats_are_cleaned_to_what_the_page_draws(self):
        beats = [{"at": "The login", "kind": "chips", "data": {"items": ["a" * 99, 7, "ok"]}},
                 {"at": "x", "kind": "iframe", "data": {}},
                 {"at": "", "kind": "list", "data": {"items": ["a"]}},
                 {"at": "made it", "kind": "code", "data": {"lines": "not a list", "highlight": [0]}},
                 "nonsense"]
        cleaned = [c for c in map(hook.clean_beat, beats) if c]
        self.assertEqual(cleaned, [{"at": "The login", "kind": "chips", "data": {"items": ["a" * 40, "ok"]}}])

    def test_each_beat_starts_when_its_words_are_spoken(self):
        beats = [{"at": "I made it wait", "kind": "list", "data": {"items": ["x"]}},
                 {"at": "passed fifty runs", "kind": "list", "data": {"items": ["y"]}}]
        out = hook.align_beats(beats, self.WORDS, self.SCRIPT)
        self.assertEqual([b["t"] for b in out], [round(5 * 0.4, 2), round(13 * 0.4, 2)])

    def test_without_word_timings_a_beat_gets_its_share_of_the_script(self):
        out = hook.align_beats([{"at": "passed fifty", "kind": "list", "data": {"items": ["y"]}}], None, self.SCRIPT)
        self.assertTrue(0.7 < out[0]["f"] < 1, out)

    def test_a_plan_comes_from_claude_json_or_not_at_all(self):
        reply = 'Sure: {"beats": [{"at": "The login", "kind": "callout", "data": {"text": "flaky", "value": "1 in 10"}}]}'
        with mock.patch.object(hook, "ask_claude", return_value=reply):
            self.assertEqual(hook.plan_visuals(self.SCRIPT)[0]["data"], {"text": "flaky", "value": "1 in 10"})
        for bad in (None, "no json here", '{"beats": "x"}'):
            with mock.patch.object(hook, "ask_claude", return_value=bad):
                self.assertEqual(hook.plan_visuals(self.SCRIPT), [], bad)

    def test_timed_voice_saves_the_audio_and_returns_word_timings(self):
        body = json.dumps({"audio": "SUQz", "timestamps": [{"word": "The", "start_time": 0.0, "end_time": 0.2}]}).encode()
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(body)
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(hook, "voicemode_tts", return_value=("http://127.0.0.1:8880/v1/audio/speech", "af_sky")), \
                mock.patch.object(hook._NO_PROXY, "open", return_value=resp) as opened:
            words = hook.render_timed("The", os.path.join(d, "a.mp3"))
            self.assertEqual(open(os.path.join(d, "a.mp3"), "rb").read(), b"ID3")
        self.assertEqual(words, [["The", 0.0, 0.2]])
        self.assertTrue(opened.call_args[0][0].full_url.endswith("/dev/captioned_speech"))

    def test_timed_voice_falls_back_to_the_plain_voice(self):
        with mock.patch.object(hook, "voicemode_tts", return_value=("http://127.0.0.1:8880/v1/audio/speech", "af_sky")), \
                mock.patch.object(hook._NO_PROXY, "open", side_effect=OSError("down")), \
                mock.patch.object(hook, "render") as plain:
            self.assertIsNone(hook.render_timed("hi", "/tmp/x.mp3", 0.85))
        plain.assert_called_once_with("hi", "/tmp/x.mp3", 0.85)

    URL = ("http://127.0.0.1:8880/v1/audio/speech", "af_sky")

    def timed_body(self):
        resp = mock.MagicMock()
        resp.__enter__.return_value = io.BytesIO(json.dumps(
            {"audio": "SUQz", "timestamps": [{"word": "The", "start_time": 0.0, "end_time": 0.2}]}).encode())
        return resp

    def test_timed_voice_tries_again_once_kokoro_is_back_after_dropping_the_connection(self):
        import http.client
        models_ok = mock.MagicMock()  # revive_kokoro's /models check: Kokoro is up again
        calls = [http.client.RemoteDisconnected("gone"), models_ok, self.timed_body()]
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(hook, "voicemode_tts", return_value=self.URL), \
                mock.patch.object(hook, "_kokoro_dead", False), \
                mock.patch.object(hook.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                mock.patch.object(hook._NO_PROXY, "open", side_effect=calls) as opened, \
                mock.patch.object(hook, "render") as plain:
            words = hook.render_timed("The", os.path.join(d, "a.mp3"))
        self.assertEqual(words, [["The", 0.0, 0.2]])
        plain.assert_not_called()
        self.assertTrue(opened.call_args_list[2][0][0].full_url.endswith("/dev/captioned_speech"))

    def test_timed_voice_tries_again_only_once(self):
        import http.client
        calls = [http.client.RemoteDisconnected("gone"), mock.MagicMock(), http.client.RemoteDisconnected("gone again")]
        with mock.patch.object(hook, "voicemode_tts", return_value=self.URL), \
                mock.patch.object(hook, "_kokoro_dead", False), \
                mock.patch.object(hook.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                mock.patch.object(hook._NO_PROXY, "open", side_effect=calls) as opened, \
                mock.patch.object(hook, "render") as plain:
            self.assertIsNone(hook.render_timed("hi", "/tmp/x.mp3"))
        self.assertEqual(opened.call_count, 3)
        plain.assert_called_once()

    def test_a_timed_voice_timeout_is_not_tried_again(self):
        with mock.patch.object(hook, "voicemode_tts", return_value=self.URL), \
                mock.patch.object(hook, "_kokoro_dead", False), \
                mock.patch.object(hook.subprocess, "run", return_value=mock.Mock(returncode=0)), \
                mock.patch.object(hook._NO_PROXY, "open", side_effect=TimeoutError("slow")) as opened, \
                mock.patch.object(hook, "render") as plain:
            self.assertIsNone(hook.render_timed("hi", "/tmp/x.mp3"))
        self.assertEqual(opened.call_count, 1)
        plain.assert_called_once()

    def test_a_refused_connection_counts_as_dropped(self):
        import urllib.error
        self.assertTrue(hook._dropped(urllib.error.URLError(ConnectionRefusedError(61, "refused"))))
        self.assertFalse(hook._dropped(urllib.error.URLError("timed out")))
        self.assertFalse(hook._dropped(TimeoutError()))

    def test_the_script_route_carries_the_words_and_the_plan(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(server, "ROOT", root):
            rid = "20990101-000000-abcdef"
            server.write_json(os.path.join(root, rid + ".json"), {"id": rid, "audio": rid + ".mp3", "script": self.SCRIPT,
                                                                   "words": self.WORDS, "visuals": [{"t": 1}]})
            code, out = server.clip_script(rid + ".mp3")
        self.assertEqual((code, out["words"], out["visuals"]), (200, self.WORDS, [{"t": 1}]))

    def test_malformed_beats_are_dropped_without_losing_the_plan(self):
        good = {"at": "The login", "kind": "list", "data": {"items": ["x"]}}
        for bad in ({"at": "made it", "kind": "code", "data": {"lines": ["a"], "highlight": 3}},
                    {"at": "made it", "kind": "code", "data": {"lines": ["a"], "highlight": {"0": 1}}},
                    {"at": "made it", "kind": "compare", "data": {"left": "before", "right": {"title": "after"}}}):
            with mock.patch.object(hook, "ask_claude", return_value=json.dumps({"beats": [good, bad]})):
                self.assertEqual(len(hook.plan_visuals(self.SCRIPT)), 2, bad)

    def _render(self, plan_reply):
        """render_reply with only the outside calls faked: Claude (rewrite and plan) and the voice server."""
        writes = []
        body = json.dumps({"audio": "SUQz", "timestamps": [{"word": w, "start_time": a, "end_time": b}
                                                           for w, a, b in self.WORDS]}).encode()
        resp = mock.MagicMock()
        resp.__enter__.side_effect = lambda: io.BytesIO(body)
        claude = lambda prompt, text: plan_reply if prompt == hook.VISUALS_PROMPT else self.SCRIPT
        real_write = hook.write_json
        with tempfile.TemporaryDirectory() as out:
            rid = "20990101-000000-abcdef"
            with open(os.path.join(out, rid + ".txt"), "w") as fh:
                fh.write("written reply " * 80)
            real_write(os.path.join(out, rid + ".json"), {"id": rid, "kind": "reply", "status": "rendering", "audio": rid + ".mp3"})
            with mock.patch.object(hook, "OUT_DIR", out), \
                    mock.patch.object(hook, "STYLE_FILE", os.path.join(out, "style.json")), \
                    mock.patch.object(hook, "ask_claude", side_effect=claude), \
                    mock.patch.object(hook, "voicemode_tts", return_value=("http://127.0.0.1:8880/v1/audio/speech", "af_sky")), \
                    mock.patch.object(hook._NO_PROXY, "open", return_value=resp), \
                    mock.patch.object(hook, "write_json", side_effect=lambda p, o: (writes.append(json.loads(json.dumps(o))), real_write(p, o))):
                hook.render_reply(rid)
            meta = json.load(open(os.path.join(out, rid + ".json")))
        return meta, writes

    def test_a_reply_is_playable_before_its_plan_then_gets_it(self):
        plan = json.dumps({"beats": [{"at": "passed fifty runs", "kind": "callout", "data": {"text": "green", "value": "50 of 50"}}]})
        meta, writes = self._render(plan)
        ready = next(w for w in writes if w.get("status") == "ready")
        self.assertNotIn("visuals", ready)  # the first ready write does not wait for the plan
        self.assertEqual(ready["words"], self.WORDS)
        self.assertEqual([(b["kind"], b["t"]) for b in meta["visuals"]], [("callout", round(13 * 0.4, 2))])

    def test_a_failed_plan_is_stored_empty_so_the_page_stops_asking(self):
        meta, _ = self._render("no json here")
        self.assertEqual((meta["status"], meta["visuals"]), ("ready", []))

    def test_only_the_replys_own_clip_carries_words_and_plan(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(server, "ROOT", root):
            rid = "20990101-000000-abcdef"
            server.write_json(os.path.join(root, rid + ".json"), {
                "id": rid, "audio": rid + ".mp3", "script": self.SCRIPT, "words": self.WORDS, "visuals": [{"t": 1}],
                "parts": [{"audio": rid + "-p1.mp3", "script": "a part"}]})
            self.assertEqual(server.clip_script(rid + "-p1.mp3"), (200, {"text": "a part"}))

    def test_the_polled_feed_leaves_out_words_and_plan(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(server, "ROOT", root):
            rid = "20990101-000000-abcdef"
            server.write_json(os.path.join(root, rid + ".json"), {"id": rid, "kind": "reply", "status": "ready", "created": 1,
                                                                   "audio": rid + ".mp3", "script": self.SCRIPT,
                                                                   "words": self.WORDS, "visuals": [{"t": 1}]})
            entry = next(e for e in server.entries_and_chats()["entries"] if e["id"] == rid)
        self.assertFalse({"script", "words", "visuals"} & set(entry), entry)


NODE = shutil.which("node")


@unittest.skipUnless(NODE or os.environ.get("CI"), "node is not installed")  # CI must run these
class CaptionWordTiming(unittest.TestCase):
    """The page's own caption code (cut from the served page, run in node) lines each script word
    up with the voice's timed tokens, so the highlighted word is the one being spoken."""

    def run_js(self, expr):
        page = server.PAGE
        code = page[page.index("const CC_END="):page.index("// With the voice's word timings, each phrase")]
        out = subprocess.run([NODE, "-e", code + "\nprocess.stdout.write(JSON.stringify(" + expr + "))"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def align(self, script, timed):
        return self.run_js(f"ccAlign({json.dumps(script.split())}, {json.dumps(timed)})")

    def test_each_word_starts_when_the_voice_says_it(self):
        timed = [["The", -0.01, 0.09], ["move", 0.09, 0.37], ["is", 0.37, 0.5], ["done", 0.5, 0.9],
                 [".", 0.9, 1.0], ["It's", 1.0, 1.2], ["live", 1.2, 1.6], [",", 1.6, 1.7], ["now", 1.7, 2.0]]
        self.assertEqual(self.align("The move is done. It's live, now", timed),
                         [0, 0.09, 0.37, 0.5, 1.0, 1.2, 1.7])

    def test_a_word_the_voice_splits_starts_at_its_first_part(self):
        timed = [["a", 0, 0.1], ["follow", 0.1, 0.4], ["-", 0.4, 0.45], ["up", 0.45, 0.7], ["call", 0.7, 1.0]]
        self.assertEqual(self.align("a follow-up call", timed), [0, 0.1, 0.7])

    def test_a_word_spoken_differently_gets_a_time_between_its_neighbours(self):
        timed = [["costs", 0, 0.4], ["five", 0.4, 0.8], ["dollars", 0.8, 1.2], ["today", 1.2, 1.6]]
        self.assertEqual(self.align("costs 5 dollars today", timed), [0, 0.4, 0.8, 1.2])

    def test_a_word_the_voice_skipped_does_not_derail_the_rest(self):
        timed = [["one", 0, 0.3], ["two", 0.3, 0.6], ["three", 0.6, 0.9], ["four", 0.9, 1.2]]
        self.assertEqual(self.align("one um two three four", timed), [0, 0.15, 0.3, 0.6, 0.9])

    def test_a_token_that_only_starts_a_word_is_not_a_match(self):
        timed = [["test", 0, 0.4], ["done", 0.4, 0.8]]
        self.assertEqual(self.align("testing done", timed), [None, 0.4])

    def test_reading_resumes_after_all_the_parts_of_a_split_word(self):
        timed = [["follow", 0.1, 0.4], ["-", 0.4, 0.45], ["up", 0.45, 0.7], ["up", 0.7, 1.0]]
        self.assertEqual(self.align("follow-up up", timed), [0.1, 0.7])

    def test_capitals_do_not_matter(self):
        self.assertEqual(self.align("GitHub Pages", [["github", 0, 0.5], ["pages", 0.5, 0.9]]), [0, 0.5])

    def test_timing_catches_up_after_a_link_read_out_piece_by_piece(self):
        spelled = [[c, 0.5 + i * 0.1, 0.6 + i * 0.1] for i, c in enumerate("h t t p s colon slash slash example dot com slash a b c d e f g h".split())]
        end = spelled[-1][2]
        timed = [["Open", 0, 0.5]] + spelled + [["to", end, end + 0.2], ["review", end + 0.2, end + 0.6], ["it", end + 0.6, end + 0.8]]
        out = self.align("Open https://example.com/abcdefgh to review it", timed)
        self.assertEqual(out[0], 0)
        self.assertEqual(out[2:], [round(end, 10), round(end + 0.2, 10), round(end + 0.6, 10)])

    def test_a_common_word_far_ahead_does_not_pull_the_timing_forward(self):
        timed = [["a", 0, 0.1]] + [["x%d" % i, 0.1 * i, 0.1 * i + 0.1] for i in range(1, 30)] + [["the", 3.0, 3.1], ["zebra", 3.1, 3.5]]
        out = self.align("a the cat", timed)
        self.assertIsNone(out[1])

    def test_resuming_after_a_pause_starts_the_clock_where_it_stopped(self):
        page = server.PAGE
        code = page[page.index("let ccBeat="):page.index("function ccRender(")]
        js = ("const audio={currentTime:2.05,paused:true,playbackRate:1};" + code +
              "ccNow();const t0=Date.now();while(Date.now()-t0<120){}"
              "audio.paused=false;const first=ccNow();while(Date.now()-t0<240){}const later=ccNow();"
              "process.stdout.write(JSON.stringify([first,later]))")
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        first, later = json.loads(out.stdout)
        self.assertEqual(first, 2.05)
        self.assertGreater(later, 2.05)
        self.assertLessEqual(later, 2.05 + 0.25)

    def test_phrases_keep_every_word_with_its_index_and_share(self):
        script = "The move to GitHub is done, and your Mac updates from there too. Nothing else changed."
        chunks = self.run_js(f"ccSplit({json.dumps(script)})")
        words = script.split()
        self.assertEqual([w for c in chunks for w in c["ws"]], words)
        for c in chunks:
            self.assertEqual(c["ws"], words[c["i0"]:c["i0"] + len(c["ws"])])
            self.assertEqual(c["f"][0], 0)
            self.assertEqual(c["f"], sorted(c["f"]))
            self.assertLess(c["f"][-1], 1)

    def test_the_phrase_above_is_the_one_just_spoken(self):
        script = "The move to GitHub is done, and your Mac updates from there too. Nothing else changed."
        texts = self.run_js(f"ccSplit({json.dumps(script)}).map(c=>c.t)")
        prev = self.run_js(f"(()=>{{const ch=ccSplit({json.dumps(script)});return ch.map((_,i)=>ccPrev(ch,i))}})()")
        self.assertGreater(len(texts), 2)
        self.assertEqual(prev, [""] + texts[:-1])

    def test_the_page_draws_the_previous_phrase_above_the_caption(self):
        page = server.PAGE
        self.assertIn('<div class="ccls" aria-hidden="true"></div>', page)
        self.assertIn("ccRender(ch[i],ccPrev(ch,i))", page)
        self.assertIn(".ccl.prev{transform:translateY(", page)

    def test_the_previous_phrase_is_a_caption_option_and_a_tap_outside_closes_captions(self):
        page = server.PAGE
        pill = page[page.index('<div class="ccsize"'):page.index("</div>", page.index('<div class="ccsize"'))]
        self.assertIn('id="ccl"', pill)
        self.assertIn("localStorage.getItem('replies-cc-prev')", page)
        self.assertIn("$('#cc').addEventListener('click',e=>{if(!e.target.closest('.ccsize'))ccSet(false)})", page)
        cc_rule = page[page.index(".cc{position:fixed"):page.index("}", page.index(".cc{position:fixed"))]
        self.assertNotIn("pointer-events:none", cc_rule)


@unittest.skipUnless(NODE or os.environ.get("CI"), "node is not installed")  # CI must run these
class AutoPlayNewReplies(unittest.TestCase):
    """The page's own Auto code (cut from the served page, run in node): which replies count as new,
    and which one starts when."""

    NOW = 1_000_000

    def run_js(self, body):
        page = server.PAGE
        code = page[page.index("const AUTO_FRESH="):page.index("let autoOn=")]
        out = subprocess.run([NODE, "-e", code + "\nprocess.stdout.write(JSON.stringify((()=>{" + body + "})()))"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def reply(self, rid, age=10, status="ready"):
        return {"id": rid, "kind": "reply", "status": status, "created": self.NOW - age,
                "audio": rid + ".mp3" if status == "ready" else None}

    def note_then_next(self, before, after, heard=None, busy=False, on=True):
        return self.run_js(
            f"const w=new Set();let k=autoNote({json.dumps(before)},null,w,{json.dumps(on)});"
            f"k=autoNote({json.dumps(after)},k,w,{json.dumps(on)});"
            f"const e=autoNext({json.dumps(after)},w,{json.dumps(heard or {})},{self.NOW},{json.dumps(busy)});"
            "return [e&&e.id,[...w]]")

    def test_replies_already_on_the_page_when_it_loaded_never_play(self):
        old = [self.reply("a"), self.reply("b")]
        self.assertEqual(self.note_then_next(old, old), [None, []])

    def test_a_new_ready_reply_plays(self):
        self.assertEqual(self.note_then_next([self.reply("a")], [self.reply("a"), self.reply("b")]), ["b", ["b"]])

    def test_a_reply_still_being_voiced_waits_and_then_plays(self):
        before = [self.reply("a")]
        voicing = before + [self.reply("b", status="voicing")]
        ready = before + [self.reply("b")]
        out = self.run_js(
            f"const w=new Set();let k=autoNote({json.dumps(before)},null,w,true);k=autoNote({json.dumps(voicing)},k,w,true);"
            f"const first=autoNext({json.dumps(voicing)},w,{{}},{self.NOW},false);k=autoNote({json.dumps(ready)},k,w,true);"
            f"const then=autoNext({json.dumps(ready)},w,{{}},{self.NOW},false);return [first,then&&then.id]")
        self.assertEqual(out, [None, "b"])

    def test_a_text_only_reply_never_waits_in_the_queue(self):
        self.assertEqual(self.note_then_next([self.reply("a")], [self.reply("a"), self.reply("b", status="text")]),
                         [None, []])

    def test_the_oldest_new_reply_goes_first(self):
        after = [self.reply("n", age=5), self.reply("o", age=50), self.reply("m", age=20)]
        self.assertEqual(self.note_then_next([self.reply("x")], [self.reply("x")] + after)[0], "o")

    def test_nothing_starts_while_something_else_has_the_speaker_but_the_reply_keeps_waiting(self):
        self.assertEqual(self.note_then_next([self.reply("a")], [self.reply("a"), self.reply("b")], busy=True),
                         [None, ["b"]])

    def test_a_reply_already_heard_elsewhere_is_dropped(self):
        self.assertEqual(self.note_then_next([self.reply("a")], [self.reply("a"), self.reply("b")], heard={"b.mp3": 1}),
                         [None, []])

    def test_failed_stale_and_question_entries_are_dropped(self):
        stale = self.run_js("return AUTO_FRESH") + 1
        after = [self.reply("a"), self.reply("f", status="failed"), self.reply("s", age=stale),
                 {"id": "q", "kind": "questions", "status": "ready", "created": self.NOW, "questions": []}]
        self.assertEqual(self.note_then_next([self.reply("a")], after), [None, []])

    def test_replies_that_arrive_while_auto_is_off_are_not_played_later(self):
        self.assertEqual(self.note_then_next([self.reply("a")], [self.reply("a"), self.reply("b")], on=False),
                         [None, []])

    def busy(self, **state):
        page = server.PAGE
        start = page.index("const autoBusy=")
        line = page[start:page.index("\n", start)]
        s = {"hold": None, "wantPlay": None, "playLoading": 0, "queue": [], "cur": None, "autoLetGo": "",
             "audio": {"ended": False, "paused": True, "currentTime": 0}, **state}
        stubs = "".join(f"let {k}={json.dumps(v)};" for k, v in s.items())
        return self.run_js(stubs + line + "return autoBusy()")

    def test_nothing_starts_while_the_mic_is_still_opening(self):
        self.assertFalse(self.busy())
        self.assertTrue(self.busy(hold={"on": False}))
        self.assertTrue(self.busy(hold={"on": True}))

    def test_nothing_starts_while_a_tapped_or_queued_clip_is_still_downloading(self):
        self.assertTrue(self.busy(playLoading=1))

    def test_a_reply_paused_part_way_holds_auto_until_an_answer_is_sent(self):
        paused = {"cur": {"key": "r1"}, "audio": {"ended": False, "paused": True, "currentTime": 4.2}}
        self.assertTrue(self.busy(**paused))
        self.assertFalse(self.busy(**paused, autoLetGo="r1"))
        self.assertTrue(self.busy(**paused, autoLetGo="other"))
        playing = dict(paused, audio={"ended": False, "paused": False, "currentTime": 4.2})
        self.assertTrue(self.busy(**playing, autoLetGo="r1"))  # still sounding: never cut off

    def test_sending_an_answer_lets_go_of_the_paused_reply_only(self):
        page = server.PAGE
        start = page.index("function autoAnswered(")
        fn = page[start:page.index("\n", start)]
        out = self.run_js("let autoOn=true,autoLetGo='';const autoPump=()=>{};const setTimeout=f=>f();"
                          "let cur={key:'r1'},audio={paused:true},queue=[];" + fn + "autoAnswered();const a=autoLetGo;"
                          "autoLetGo='';audio.paused=false;autoAnswered();return [a,autoLetGo]")
        self.assertEqual(out, ["r1", ""])
        self.assertIn("closeSheet();buzz('ok');autoAnswered();", page)  # the Send button
        self.assertIn("delete picks[id];buzz('ok');autoAnswered();", page)  # tapped question picks

    def test_sending_an_answer_drops_the_rest_of_a_paused_play_all_but_not_a_playing_one(self):
        page = server.PAGE
        start = page.index("function autoAnswered(")
        fn = page[start:page.index("\n", start)]
        out = self.run_js("let autoOn=true,autoLetGo='';const autoPump=()=>{};const setTimeout=f=>f();"
                          "let cur={key:'q#0'},audio={paused:false},queue=[{key:'q#1'}];" + fn +
                          "autoAnswered();const kept=queue.length;audio.paused=true;autoAnswered();"
                          "return [kept,queue.length]")
        self.assertEqual(out, [1, 0])
        paused = {"cur": {"key": "q#0"}, "audio": {"ended": False, "paused": True, "currentTime": 3.1}}
        self.assertTrue(self.busy(**paused, queue=[{"key": "q#1"}], autoLetGo="q#0"))
        self.assertFalse(self.busy(**paused, autoLetGo="q#0"))

    def test_with_auto_off_sending_leaves_a_paused_reply_and_its_play_all_alone(self):
        page = server.PAGE
        start = page.index("function autoAnswered(")
        fn = page[start:page.index("\n", start)]
        out = self.run_js("let autoOn=false,autoLetGo='';const autoPump=()=>{};const setTimeout=f=>f();"
                          "let cur={key:'q#0'},audio={paused:true},queue=[{key:'q#1'}];" + fn +
                          "autoAnswered();return [autoLetGo,queue.length]")
        self.assertEqual(out, ["", 1])

    def test_playing_a_let_go_reply_again_puts_it_back_under_the_usual_rule(self):
        page = server.PAGE
        start = page.index("audio.addEventListener('play',()=>{autoLetGo=")
        line = page[start:page.index("\n", start)]
        out = self.run_js("let autoLetGo='r1',autoBlocked=false,cur={key:'r1'},h;const autoWait=new Set();"
                          "const paintAuto=()=>{};const audio={addEventListener:(t,f)=>{h=f}};" + line +
                          "h();return autoLetGo")
        self.assertEqual(out, "")

    def test_play_counts_a_clip_download_until_it_finishes(self):
        page = server.PAGE
        fn = page[page.index("async function play("):page.index("\n", page.index("  const p=audio.play();"))]
        stubs = ("let playLoading=0,cur=null,sounding=false,heard={},done;const audio={play(){return Promise.resolve()},"
                 "addEventListener(){}};const el={textContent:'',classList:{remove(){}}};const $=()=>el;const dur=()=>0;"
                 "const clipUrl=()=>'';const fetchClip=()=>new Promise(r=>{done=r});")
        js = stubs + fn + ("\n(async()=>{const p=play('k','k.mp3','L');const during=playLoading;done('blob:x');await p;"
                           "process.stdout.write(JSON.stringify([during,playLoading,cur&&cur.key]))})()")
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), [1, 0, "k"])

    def test_the_page_wires_auto_to_the_feed_and_the_button(self):
        page = server.PAGE
        self.assertIn('id="aut"', page)
        self.assertIn("autoNote(data.entries,autoKnown,autoWait,autoOn);autoPump()", page)


class NewChatFolder(unittest.TestCase):
    """A new chat starts in the folder picked on the page. Only tmux and the home folder are faked."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        self.started = []
        for name in ("ROOT", "SESSIONS", "PROJECTS", "home/work", "home/other", "elsewhere"):
            os.makedirs(os.path.join(self.root, name))
        patches = [mock.patch.object(server, n, os.path.join(self.root, n)) for n in ("ROOT", "SESSIONS", "PROJECTS")]
        patches += [mock.patch.object(server.subprocess, "run", side_effect=self.fake_run),
                    mock.patch.dict(os.environ, {"HOME": self.home}),
                    mock.patch.dict(server._terminals, clear=True), mock.patch.dict(server._cwds, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, cmd, **kw):
        if "new-session" in cmd:
            self.started.append(cmd)
        return mock.Mock(returncode=0, stdout="", stderr="")

    def open_chat(self, sid, cwd, started):
        server.write_json(os.path.join(server.SESSIONS, sid + ".json"),
                          {"sessionId": sid, "pid": os.getpid(), "cwd": cwd, "startedAt": started})

    def started_in(self):
        self.assertEqual(len(self.started), 1)
        cmd = self.started[0]
        return cmd[cmd.index("-c") + 1]

    def test_the_chat_starts_in_the_picked_folder(self):
        self.open_chat("a" * 8, os.path.join(self.home, "work"), 5)
        picked = os.path.join(self.root, "elsewhere")
        code, out = server.start_new_chat("hello", picked)
        self.assertEqual((code, out["folder"]), (200, "elsewhere"))
        self.assertEqual(self.started_in(), picked)

    def test_a_typed_path_may_start_with_a_tilde(self):
        self.assertEqual(server.start_new_chat("hello", " ~/other ")[0], 200)
        self.assertEqual(self.started_in(), os.path.join(self.home, "other"))

    def test_without_a_pick_it_is_the_newest_open_chats_folder(self):
        self.open_chat("a" * 8, os.path.join(self.home, "other"), 5)
        self.open_chat("b" * 8, os.path.join(self.home, "work"), 9)
        self.assertEqual(server.start_new_chat("hello")[0], 200)
        self.assertEqual(self.started_in(), os.path.join(self.home, "work"))

    def test_without_a_pick_or_an_open_chat_it_is_home(self):
        self.assertEqual(server.start_new_chat("hello", "")[0], 200)
        self.assertEqual(self.started_in(), self.home)

    def test_a_folder_that_is_missing_or_not_a_full_path_starts_nothing(self):
        for bad in (os.path.join(self.root, "gone"), "work", "../elsewhere", 7, ["~"]):
            code, out = server.start_new_chat("hello", bad)
            self.assertEqual(code, 400, bad)
            self.assertIn("folder", out["error"])
        self.assertEqual(self.started, [])

    def test_a_folder_that_exists_but_is_not_a_full_path_starts_nothing(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        for bad in (".", "elsewhere", "home/work"):
            self.assertTrue(os.path.isdir(bad))
            self.assertEqual(server.start_new_chat("hello", bad)[0], 400, bad)
        self.assertEqual(self.started, [])

    def test_the_page_sends_the_folder_and_the_route_passes_it_on(self):
        handler = open(os.path.join(SCRIPTS, "reply-audio-server.py"), encoding="utf-8").read()
        self.assertIn('start_new_chat(req.get("text"), req.get("folder"))', handler)
        self.assertIn("JSON.stringify(e.newChat?{text,folder}:", server.PAGE)
        self.assertIn("const folder=e.newChat?fsPath||'':''", server.PAGE)

    def test_the_page_shows_the_folder_row_for_a_new_chat_only(self):
        page = server.PAGE
        self.assertIn('<div class="sdir" id="sdir" hidden>', page)
        self.assertIn("$('#sdir').hidden=!e.newChat;if(e.newChat)showFolders();", page)
        close = page[page.index("function closeSheet("):page.index("function closeSheet(") + 400]
        self.assertIn("$('#sdir').hidden=true", close)

    def test_the_feed_offers_the_default_first_then_other_chats_folders_then_home(self):
        work, other = os.path.join(self.home, "work"), os.path.join(self.home, "other")
        elsewhere = os.path.join(self.root, "elsewhere")
        self.open_chat("a" * 8, other, 5)
        self.open_chat("b" * 8, work, 9)
        self.open_chat("c" * 8, work + "/", 1)  # the same folder twice is offered once
        closed = "11111111-2222-3333-4444-555555555555"
        os.makedirs(os.path.join(server.PROJECTS, "proj"))
        with open(os.path.join(server.PROJECTS, "proj", closed + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "cwd": elsewhere}) + "\n")
        folders = server.new_chat_folders(chats=[{"id": closed, "open": False, "agent": "claude"}])
        self.assertEqual(folders, [{"path": work, "label": "~/work"}, {"path": other, "label": "~/other"},
                                   {"path": elsewhere, "label": elsewhere}, {"path": self.home, "label": "~"}])
        self.assertEqual(server.entries_and_chats()["folders"][0], {"path": work, "label": "~/work"})

    def test_a_long_list_is_cut_but_still_ends_with_home(self):
        for i in range(server.MAX_NEW_CHAT_FOLDERS + 3):
            path = os.path.join(self.root, "many", str(i))
            os.makedirs(path)
            self.open_chat("%08d" % i, path, 100 - i)
        folders = server.new_chat_folders()
        self.assertEqual(len(folders), server.MAX_NEW_CHAT_FOLDERS)
        self.assertEqual(folders[0]["path"], os.path.join(self.root, "many", "0"))
        self.assertEqual(folders[-1]["path"], self.home)

    def test_home_is_still_offered_when_it_is_an_old_chats_folder_past_the_cut(self):
        for i in range(server.MAX_NEW_CHAT_FOLDERS + 3):
            path = os.path.join(self.root, "many", str(i))
            os.makedirs(path)
            self.open_chat("%08d" % i, self.home if i == server.MAX_NEW_CHAT_FOLDERS else path, 100 - i)
        folders = server.new_chat_folders()
        self.assertEqual(len(folders), server.MAX_NEW_CHAT_FOLDERS)
        self.assertEqual(folders[-1], {"path": self.home, "label": "~"})
        self.assertEqual(len({f["path"] for f in folders}), len(folders))

    def test_a_list_exactly_at_the_cap_is_left_whole(self):
        for i in range(server.MAX_NEW_CHAT_FOLDERS - 1):
            path = os.path.join(self.root, "many", str(i))
            os.makedirs(path)
            self.open_chat("%08d" % i, path, 100 - i)
        paths = [f["path"] for f in server.new_chat_folders()]
        self.assertEqual(paths, [os.path.join(self.root, "many", str(i))
                                 for i in range(server.MAX_NEW_CHAT_FOLDERS - 1)] + [self.home])


class NewChatFolderBrowser(unittest.TestCase):
    """The folder browser's listing: the folders inside any folder on the machine. Nothing is faked
    but the home folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "home")
        for name in ("SESSIONS", "PROJECTS", "home/beta", "home/Alpha", "home/.secret", "home/gamma/inner", "outside"):
            os.makedirs(os.path.join(self.root, name))
        with open(os.path.join(self.home, "notes.txt"), "w") as fh:
            fh.write("a file, never listed")
        os.symlink(os.path.join(self.root, "outside"), os.path.join(self.home, "link"))
        os.symlink(os.path.join(self.root, "gone"), os.path.join(self.home, "broken"))
        patches = [mock.patch.object(server, n, os.path.join(self.root, n)) for n in ("SESSIONS", "PROJECTS")]
        patches += [mock.patch.dict(os.environ, {"HOME": self.home}), mock.patch.dict(server._cwds, clear=True)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_it_lists_the_folders_inside_by_name_and_leaves_out_files_and_dot_folders(self):
        code, out = server.list_folders(self.home)
        self.assertEqual(code, 200)
        self.assertEqual(out["entries"], ["Alpha", "beta", "gamma", "link"])
        self.assertEqual((out["path"], out["parent"], out["home"], out["more"]),
                         (self.home, self.root, self.home, False))

    def test_dot_folders_show_when_asked_for(self):
        self.assertEqual(server.list_folders(self.home, hidden=True)[1]["entries"],
                         [".secret", "Alpha", "beta", "gamma", "link"])

    def test_any_folder_on_the_machine_can_be_opened_up_to_the_top(self):
        out = server.list_folders(os.path.join(self.root, "outside"))[1]
        self.assertEqual((out["path"], out["entries"]), (os.path.join(self.root, "outside"), []))
        code, top = server.list_folders("/")
        self.assertEqual((code, top["path"], top["parent"]), (200, "/", None))
        self.assertIn(self.root.split("/")[1], top["entries"])

    def test_a_tilde_and_a_roundabout_path_come_back_as_the_plain_path(self):
        for asked in ("~/gamma", " ~/gamma/ ", os.path.join(self.home, "beta", "..", "gamma"), "/" + self.home + "/gamma"):
            code, out = server.list_folders(asked)
            self.assertEqual((code, out["path"], out["entries"]), (200, os.path.join(self.home, "gamma"), ["inner"]), asked)

    def test_without_a_path_it_opens_where_a_new_chat_would_start(self):
        self.assertEqual(server.list_folders()[1]["path"], self.home)
        server.write_json(os.path.join(server.SESSIONS, "a.json"),
                          {"sessionId": "a" * 8, "pid": os.getpid(), "cwd": os.path.join(self.home, "gamma"), "startedAt": 1})
        self.assertEqual(server.list_folders("")[1]["path"], os.path.join(self.home, "gamma"))

    def test_a_missing_folder_a_file_or_a_path_that_is_not_full_is_refused(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)  # so the relative ones do exist
        for bad, code in ((os.path.join(self.root, "gone"), 404), (os.path.join(self.home, "notes.txt"), 404),
                          (self.home + "/\0", 404), ("home", 400), (".", 400), (7, 400), (["~"], 400), ({}, 400)):
            got, out = server.list_folders(bad)
            self.assertEqual(got, code, bad)
            self.assertIn("folder", out["error"])

    def test_a_folder_the_mac_will_not_open_says_so(self):
        locked = os.path.join(self.home, "beta")
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o700)
        if os.access(locked, os.R_OK):
            self.skipTest("running as a user no folder is closed to")
        self.assertEqual(server.list_folders(locked)[0], 403)

    def test_a_very_full_folder_is_cut_and_says_there_are_more(self):
        with mock.patch.object(server, "MAX_FS_ENTRIES", 3):
            out = server.list_folders(self.home)[1]
        self.assertEqual((out["entries"], out["more"]), (["Alpha", "beta", "gamma"], True))

    def test_a_new_chat_with_no_folder_and_no_home_reports_it_cleanly(self):
        with mock.patch.dict(os.environ, {"HOME": os.path.join(self.root, "nowhere")}), \
                mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="")):
            self.assertEqual(server.new_chat_folders(), [])
            self.assertEqual(server.start_new_chat("hello")[0], 500)

    def test_the_page_asks_through_a_route_that_takes_posts_only(self):
        handler = open(os.path.join(SCRIPTS, "reply-audio-server.py"), encoding="utf-8").read()
        posts = handler[handler.index('elif path in ("/api/respond"'):handler.index("or path in TODO_POSTS")]
        self.assertIn('"/api/fs"', posts)
        self.assertIn('list_folders(req.get("path"), req.get("hidden") is True)', handler)
        gets = handler[handler.index("def do_GET("):handler.index("def do_POST(")]
        self.assertNotIn("/api/fs", gets)
        self.assertIn("post('/api/fs',JSON.stringify({path:path||'',hidden:fsHidden})", server.PAGE)


@unittest.skipUnless(NODE, "node is not installed")
class NewChatFolderPicker(unittest.TestCase):
    """The page's own folder browser code (cut from the served page, run in node)."""

    FOLDERS = [{"path": "/a/work", "label": "~/work"}, {"path": "/a/<b>", "label": "~/<b>"}]

    def run_js(self, body):
        page = server.PAGE
        esc = page.index("const esc=")
        code = page[esc:page.index("\n", esc)] + "\n" \
            + page[page.index("function folderFill("):page.index("function fsNote(")]
        out = subprocess.run([NODE, "-e", code + "\nprocess.stdout.write(JSON.stringify((()=>{" + body + "})()))"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    def test_the_recent_list_shows_the_open_folder_when_it_is_one_of_them(self):
        fill = lambda path: self.run_js(f"return folderFill({json.dumps(self.FOLDERS)},{json.dumps(path)})")
        self.assertEqual(fill("/a/work")["value"], "/a/work")
        self.assertEqual(fill("/a/work/deeper")["value"], "")
        self.assertEqual(fill(None)["value"], "")
        self.assertTrue(fill(None)["html"].startswith('<option value="">Recent folders</option>'))

    def test_recent_folder_names_are_escaped(self):
        html = self.run_js(f"return folderFill({json.dumps(self.FOLDERS)},null).html")
        self.assertIn('<option value="/a/&lt;b&gt;">~/&lt;b&gt;</option>', html)

    def test_each_part_of_the_path_is_a_crumb_that_opens_that_folder(self):
        self.assertEqual(self.run_js("return [fsCrumbs('/'),fsCrumbs('/Users/me/code')]"),
                         [[{"label": "/", "path": "/"}],
                          [{"label": "/", "path": "/"}, {"label": "Users", "path": "/Users"},
                           {"label": "me", "path": "/Users/me"}, {"label": "code", "path": "/Users/me/code"}]])
        html = self.run_js("return fsCrumbHtml('/a/<b>')")
        self.assertEqual(html, '<button type="button" class="crumb" data-fs="/">/</button>'
                               '<button type="button" class="crumb" data-fs="/a">a</button><span class="sep">/</span>'
                               '<button type="button" class="crumb" data-fs="/a/&lt;b&gt;" aria-current="true">&lt;b&gt;</button>')

    def test_a_folder_in_the_list_opens_the_path_below_the_one_shown(self):
        self.assertEqual(self.run_js("return [fsJoin('/','Users'),fsJoin('/a','b c')]"), ["/Users", "/a/b c"])
        html = self.run_js("return fsListHtml({path:'/a',entries:['x','\"q\"&<i>'],more:false})")
        self.assertEqual(html, '<button type="button" class="fsitem" data-fs="/a/x">x</button>'
                               '<button type="button" class="fsitem" data-fs="/a/&quot;q&quot;&amp;&lt;i&gt;">&quot;q&quot;&amp;&lt;i&gt;</button>')

    def test_an_empty_folder_and_a_cut_list_say_so(self):
        self.assertIn("No folders inside", self.run_js("return fsListHtml({path:'/a',entries:[],more:false})"))
        self.assertIn("More folders than fit", self.run_js("return fsListHtml({path:'/a',entries:['x'],more:true})"))


class DiveModePage(unittest.TestCase):
    """The dive (hold a play button) ships as scripts/dive.html, spliced into the page. Under the
    page's CSP a script without this load's nonce never runs, silently, so check the served page.
    The browser side is covered by test_dive_e2e.py."""

    def served(self):
        h = server.Handler.__new__(server.Handler)
        got = {}
        h._send = lambda code, ctype, body, extra=None, csp=None: got.update(code=code, body=body.decode(), csp=csp)
        h._send_page()
        return got

    def test_every_script_including_the_dive_carries_the_nonce(self):
        got = self.served()
        nonce = re.search(r"'nonce-([^']+)'", got["csp"]).group(1)
        tags = re.findall(r"<script[^>]*>", got["body"])
        self.assertEqual(len(tags), 3)  # theme bootstrap, the page, the dive
        for tag in tags:
            self.assertEqual(tag, f'<script nonce="{nonce}">')
        self.assertNotEqual(nonce, re.search(r"'nonce-([^']+)'", self.served()["csp"]).group(1), "fresh per load")

    def test_the_dive_comes_after_the_page_script_it_builds_on(self):
        body = self.served()["body"]
        self.assertEqual(body.count('id="dive"'), 1)
        self.assertLess(body.index("function sendPicks"), body.index('id="dive"'))
        self.assertLess(body.index('id="dive"'), body.rindex("</body>"))
        # the gates send answers in the same words as a question card
        self.assertIn("text:picksText(e,p)", body)
        self.assertIn("const text=picksText(e,p);", body)


class ReplyBrief(unittest.TestCase):
    """Tapping a reply's row opens a written brief (summary and open to-dos) instead of the chat."""
    RID = "20990101-000000-abcdef"
    BRIEF = {"tldr": "Sync control shipped in 0.2.29.", "blocks": [
        {"kind": "todo", "title": "Your move", "items": ["Reload the page", "Tune Sync by ear — the delay can't be measured"]},
        {"kind": "facts", "title": "Numbers", "items": ["Lead at 1x: 0.19 s"]},
        {"kind": "chart", "title": "x", "items": ["dropped: unknown kind"]},
        {"kind": "points", "title": "Empty", "items": []}]}

    def fake_claude(self, system_prompt, user_input):
        if system_prompt == hook.BRIEF_PROMPT:
            self.brief_input = user_input
            return "Here it is: " + json.dumps(self.BRIEF)
        if system_prompt == hook.VISUALS_PROMPT:
            return '{"beats": []}'
        return "Sync shipped\n\nThe sync control is live. Reload to get it."

    def test_the_hook_writes_a_brief_from_the_written_reply(self):
        with tempfile.TemporaryDirectory() as out:
            with open(os.path.join(out, self.RID + ".txt"), "w") as fh:
                fh.write("The full written reply with `code` " * 40)
            hook.write_json(os.path.join(out, self.RID + ".json"),
                            {"id": self.RID, "kind": "reply", "status": "rendering", "audio": self.RID + ".mp3"})
            with mock.patch.object(hook, "OUT_DIR", out), \
                    mock.patch.object(hook, "STYLE_FILE", os.path.join(out, "style.json")), \
                    mock.patch.object(hook, "ask_claude", side_effect=self.fake_claude), \
                    mock.patch.object(hook._NO_PROXY, "open", side_effect=OSError("no network in tests")), \
                    mock.patch.object(hook, "render"):
                hook.render_reply(self.RID)
            meta = json.load(open(os.path.join(out, self.RID + ".json")))
        self.assertIn("full written reply", self.brief_input)  # the brief reads the written reply, not the short script
        self.assertEqual(meta["brief"]["tldr"], "Sync control shipped in 0.2.29.")
        self.assertEqual([b["kind"] for b in meta["brief"]["blocks"]], ["todo", "facts"])

    def test_an_unusable_brief_is_left_out(self):
        self.assertIsNone(hook.clean_brief({"tldr": " ", "blocks": [{"kind": "todo", "items": []}]}))
        self.assertIsNone(hook.clean_brief("not a dict"))

    def test_the_server_serves_the_brief_off_the_feed_and_keeps_ticks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = os.path.join(tmp, "r")
            os.mkdir(root)
            hook.write_json(os.path.join(root, self.RID + ".json"),
                            {"id": self.RID, "kind": "reply", "status": "ready", "audio": self.RID + ".mp3",
                             "created": 1, "script": "Spoken.", "visuals": [], "brief": hook.clean_brief(self.BRIEF)})
            with mock.patch.object(server, "ROOT", root), \
                    mock.patch.object(server, "BRIEF_CHECKS_FILE", os.path.join(tmp, "brief-checks.json")):
                code, out = server.reply_brief(self.RID)
                self.assertEqual(code, 200)
                self.assertEqual(out["brief"]["blocks"][0]["items"][0], "Reload the page")
                self.assertTrue(out["final"])
                self.assertEqual(server.check_brief(self.RID, "0.1", True), (200, {"checked": ["0.1"]}))
                self.assertEqual(server.reply_brief(self.RID)[1]["checked"], ["0.1"])
                self.assertEqual(server.check_brief(self.RID, "0.1", False), (200, {"checked": []}))
                self.assertEqual(server.check_brief(self.RID, "../x", True)[0], 400)
                self.assertEqual(server.check_brief(self.RID, "0.1", "yes")[0], 400)
                self.assertEqual(server.reply_brief("../etc")[0], 400)
                feed = server.entries_and_chats()
                entries = feed[0] if isinstance(feed, tuple) else feed["entries"]
                self.assertNotIn("brief", entries[0])

    @unittest.skipUnless(NODE or os.environ.get("CI"), "node is not installed")
    def test_the_page_draws_the_brief_with_a_checklist(self):
        page = server.PAGE
        esc = page.index("const esc=")
        code = page[esc:page.index("\n", esc)] + "\nlet view='';const data={chats:[{id:'c1'}]};const chatPath=c=>'/c/'+c.id;\n" \
            + page[page.index("const openAttr="):page.index("// A finished question card")]
        body = ("briefs.set('r1',{brief:" + json.dumps(hook.clean_brief(self.BRIEF)) + ",checked:['0.1']});"
                "return [briefHTML({id:'r1',chat:'c1'}),briefAttr({id:'r1',kind:'reply'}),briefAttr({id:'q',kind:'questions',chat:'c1'}),"
                "(briefs.set('r2',{text:'One. Two. Three. Four.',final:true}),briefHTML({id:'r2',chat:'zz'}))]")
        out = subprocess.run([NODE, "-e", code + "\nprocess.stdout.write(JSON.stringify((()=>{" + body + "})()))"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        html, reply_attr, q_attr, fallback = json.loads(out.stdout)
        self.assertIn('data-k="0.1" checked', html)
        self.assertIn('data-k="0.0">', html)
        self.assertIn("1/2", html)
        self.assertIn('<b>Tune Sync by ear</b><span class="bw"> — the delay can&#39;t be measured</span>', html)
        self.assertIn("<b>Lead at 1x:</b> 0.19 s", html)
        self.assertIn('data-open="c1"', html)  # the chat is still one tap away
        self.assertIn('data-brief="r1"', reply_attr)
        self.assertIn('data-open="c1"', q_attr)  # question cards still open the chat
        self.assertEqual(fallback.count("<p>"), 2)
        self.assertNotIn("data-open", fallback)

    @unittest.skipUnless(NODE or os.environ.get("CI"), "node is not installed")
    def test_make_map_is_only_in_the_opened_card_and_a_map_shows_open_with_its_ring(self):
        page = server.PAGE
        esc = page.index("const esc=")
        code = page[esc:page.index("\n", esc)] + "\nlet view='';const data={chats:[{id:'c1'}]};const chatPath=c=>'/c/'+c.id;\n" \
            + page[page.index("const openAttr="):page.index("// A finished question card")]
        body = ("const r={id:'20990101-000000-abcdef',kind:'reply',status:'ready',chat:'c1'};briefs.set(r.id,{text:'One.',final:true});"
                "const out={row:mapBtns(r,false),make:mapBtns(r,true),brief:briefHTML(r)};"
                "r.map={name:'r-'+r.id,closed:2,items:5};out.ownRow=mapBtns(r,false);out.own=mapBtns(r,true);"
                "const a={...r,map:undefined,automap:{name:'chat-0a0a0a0a',closed:1,items:4}};out.autoRow=mapBtns(a,false);out.auto=mapBtns(a,true);"
                "making.set(r.id,{t0:1});out.busy=mapBtns(r,true);out.busyRow=mapBtns(r,false);making.set(r.id,{err:'No <b>map</b>'});out.err=mapErr(r);"
                "out.none=[mapBtns({...r,legacy:true},true),mapBtns({...r,kind:'questions'},true),mapBtns({...r,status:'voicing'},true)];return out")
        out = subprocess.run([NODE, "-e", code + "\nprocess.stdout.write(JSON.stringify((()=>{" + body + "})()))"],
                             capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        self.assertEqual((got["row"], got["ownRow"], got["busyRow"]), ("", "", ""), "a collapsed card has no Make map or Open")
        self.assertIn('<button type="button" class="rbtn" data-mkmap="20990101-000000-abcdef" aria-label="Make a map of this reply"', got["make"])
        self.assertIn("<span>Make map</span>", got["make"])
        self.assertIn('data-mkmap="20990101-000000-abcdef"', got["brief"])
        self.assertIn('data-open="c1"', got["brief"])  # the chat link stays
        # a reply with its own map: Open map with the closed ring and count, and Remake; no Make map
        self.assertIn('data-openmap="20990101-000000-abcdef" data-map="r-20990101-000000-abcdef"', got["own"])
        self.assertIn('aria-label="Open this reply’s map: 2 of 5 closed"', got["own"])
        self.assertIn('class="mkring"', got["own"])
        self.assertIn('<b class="mkn">2 / 5</b>', got["own"])
        self.assertIn('data-remake="1"', got["own"])
        self.assertEqual(got["own"].count("data-mkmap"), 1, "only Remake")
        # a reply that made its chat's auto map: a Map ready chip on the row, Open map in the card
        self.assertIn('data-map="chat-0a0a0a0a"', got["autoRow"])
        self.assertIn("<span>Map ready</span>", got["autoRow"])
        self.assertIn('data-map="chat-0a0a0a0a"', got["auto"])
        self.assertIn('<b class="mkn">1 / 4</b>', got["auto"])
        self.assertNotIn("data-mkmap", got["auto"])
        self.assertIn('disabled aria-busy="true"', got["busy"])
        self.assertIn("Making map", got["busy"])
        self.assertEqual(got["err"], '<div class="mkerr" role="alert">No &lt;b&gt;map&lt;/b&gt;</div>')
        self.assertEqual(got["none"], ["", "", ""])

class MapRoutes(unittest.TestCase):
    """Maps (<data folder>/maps/<name>.json, opened in the dive) through the real handler on a real
    socket: GET /api/maps, GET /api/map and POST /api/map/check. The browser side is covered by
    test_dive_e2e.py."""
    KEY = "k" * 43
    MAP = {"title": "Garden plan", "updated": "2099-01-01T09:00:00Z", "summary": "What to plant first.", "extra": "ignored",
           "groups": [{"id": "now", "title": "This week", "tone": "go", "body": "Dry days only.", "colour": "ignored", "items": [
               {"id": "beans", "title": "Sow beans", "subtitle": "Bed two", "badge": "Ready", "action": "Sow a row by the fence",
                "body": "They need the sun.", "points": ["Soak first", 7, ""],
                "links": [{"label": "Guide", "url": "https://example.com/beans"}, {"label": "Bad", "url": "javascript:alert(1)"},
                          {"label": "Rel", "url": "/etc/passwd"}, "not a link"],
                "after": ["water", "nowhere", "beans"], "who": {"will": "Sam", "doing": "", "boss": "ignored", "decides": 7}},
               {"id": "water", "title": "Fix the hose", "action": "Buy a washer", "who": "not a dict"},
               {"id": "beans", "title": "A second item with the same id"}]},
               {"id": "later", "title": "Later", "tone": "purple", "items": "not a list"}]}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.maps = os.path.join(self.home, "data", "maps")
        os.makedirs(self.maps)
        for p in (mock.patch.object(server, "MAPS_DIR", self.maps), mock.patch.object(server, "REQUIRE_KEY", False),
                  mock.patch.object(server, "KEY", self.KEY)):
            p.start()
            self.addCleanup(p.stop)
        self.put("garden", self.MAP)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never a system proxy

    def put(self, name, obj, raw=None):
        with open(os.path.join(self.maps, name + ".json"), "w", encoding="utf-8") as fh:
            fh.write(raw if raw is not None else json.dumps(obj))

    def call(self, path, body=None, headers=None, raw=None):
        h = {"X-Replies": "1", "Content-Type": "application/json"} if body is not None or raw is not None else {}
        h.update(headers or {})
        data = raw if raw is not None else json.dumps(body).encode() if body is not None else None
        try:
            with self.http.open(urllib.request.Request(self.base + path, data=data, headers=h), timeout=5) as r:
                code, text = r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            code, text = e.code, e.read().decode("utf-8", "replace")
        self.assertNotIn(self.home, text, "never a file path in a response")
        try:
            return code, json.loads(text)
        except ValueError:
            return code, text

    def get_map(self, name):
        return self.call("/api/map?name=" + urllib.parse.quote(name, safe=""))

    def check(self, name, item, done, headers=None):
        return self.call("/api/map/check", {"name": name, "id": item, "done": done}, headers)

    def test_the_list_holds_only_valid_maps(self):
        self.put("broken", None, raw="{not json")
        self.put("a-list", [1, 2])
        self.put("no-groups", {"title": "x"})
        self.put("Upper", self.MAP)  # not a valid name
        outside = os.path.join(self.home, "outside.json")
        with open(outside, "w") as fh:
            json.dump(self.MAP, fh)
        os.symlink(outside, os.path.join(self.maps, "linked.json"))
        os.mkfifo(os.path.join(self.maps, "pipe.json"))  # must not hang the request
        self.assertEqual(self.check("garden", "water", True)[0], 200)  # writes garden.checks.json, which isn't a map
        code, out = self.call("/api/maps")
        self.assertEqual(code, 200)
        self.assertEqual(out, {"maps": [{"name": "garden", "title": "Garden plan", "updated": "2099-01-01T09:00:00Z", "items": 2,
                                         "closed": 1, "auto": False}]})

    def test_a_map_comes_back_cleaned_with_its_ticks(self):
        code, m = self.get_map("garden")
        self.assertEqual(code, 200)
        self.assertNotIn("extra", m)
        self.assertEqual(m["checked"], [])
        now, later = m["groups"]
        self.assertNotIn("colour", now)
        self.assertEqual(later, {"id": "later", "title": "Later", "tone": "info", "body": "", "items": []})  # unknown tone: info
        beans, water = now["items"]  # the duplicate id is dropped
        self.assertEqual(beans["links"], [{"label": "Guide", "url": "https://example.com/beans"}])  # http(s) only
        self.assertEqual(beans["points"], ["Soak first"])
        self.assertEqual(beans["after"], ["water"])  # only ids that exist, never itself
        self.assertEqual(beans["who"], {"will": "Sam"})  # known roles with a name only; none at all leaves it out
        self.assertEqual(water, {"id": "water", "title": "Fix the hose", "subtitle": "", "badge": "", "action": "Buy a washer",
                                 "body": "", "points": [], "links": [], "after": [], "owner": "you",
                                 "close": [{"label": "Check it's done", "recommended": False, "gist": "Verify it, and say what you found"},
                                           {"label": "Do it now", "recommended": True, "gist": "Buy a washer"},
                                           {"label": "Not needed", "recommended": False, "gist": "Drop it from the plan"}]})

    def test_ticks_persist_in_one_atomic_write(self):
        self.assertEqual(self.check("garden", "water", True), (200, {"checked": ["water"]}))
        self.assertEqual(self.check("garden", "beans", True), (200, {"checked": ["water", "beans"]}))
        self.assertEqual(self.get_map("garden")[1]["checked"], ["water", "beans"])
        self.assertEqual(self.check("garden", "water", False), (200, {"checked": ["beans"]}))
        with open(os.path.join(self.maps, "garden.checks.json")) as fh:
            self.assertEqual(json.load(fh)["checked"], ["beans"])
        self.assertEqual(sorted(os.listdir(self.maps)), ["garden.checks.json", "garden.json"], "no temp files left")
        # the writer replaces the map: ticks for items it no longer has are dropped
        self.put("garden", {"title": "Garden plan", "groups": [{"id": "g", "items": [{"id": "water", "title": "Fix the hose"}]}]})
        self.assertEqual(self.get_map("garden")[1]["checked"], [])
        self.assertEqual(self.check("garden", "beans", True)[0], 400)
        self.assertEqual(self.check("garden", "water", "yes")[0], 400)
        self.assertEqual(self.check("garden", 7, True)[0], 400)

    def test_names_are_strict_and_nothing_outside_the_folder_is_read(self):
        secret = {"title": "secret", "groups": []}
        with open(os.path.join(self.home, "data", "secret.json"), "w") as fh:
            json.dump(secret, fh)
        os.symlink(os.path.join(self.home, "data", "secret.json"), os.path.join(self.maps, "linked.json"))
        for name in ("../secret", "..%2Fsecret", "../data/maps/garden", "/etc/passwd", "Garden", "garden.json", "garden.checks",
                     ".hidden", "-garden", "a/b", "", "a" * 41, "garden\x00", "linked"):
            self.assertEqual(self.get_map(name)[0], 404, name)
            self.assertEqual(self.check(name, "water", True)[0], 404, name)
        self.assertEqual(self.call("/api/map")[0], 404)
        self.assertEqual(self.call("/api/map?name=garden&name=../secret")[0], 200)  # only the first name counts
        self.assertFalse(os.path.exists(os.path.join(self.home, "data", "secret.checks.json")))
        self.assertEqual(self.call("/api/map/check", ["garden", "water", True])[0], 400)

    def test_a_missing_or_oversized_map_is_not_found(self):
        self.assertEqual(self.get_map("nope"), (404, {"error": "Not found."}))
        self.assertEqual(self.check("nope", "water", True)[0], 404)
        big = dict(self.MAP, summary="x" * server.MAP_MAX_BYTES)
        self.put("big", big)
        self.assertEqual(self.get_map("big")[0], 404)
        self.assertNotIn("big", [m["name"] for m in self.call("/api/maps")[1]["maps"]])

    def test_a_map_nested_too_deep_is_not_found_and_the_list_still_works(self):
        self.put("deep", None, raw="[" * 200_000)
        with open(os.path.join(self.maps, "garden.checks.json"), "w") as fh:
            fh.write("[" * 200_000)
        self.assertEqual(self.get_map("deep"), (404, {"error": "Not found."}))
        code, out = self.call("/api/maps")
        self.assertEqual(code, 200)
        self.assertEqual([m["name"] for m in out["maps"]], ["garden"])
        code, m = self.get_map("garden")
        self.assertEqual((code, m["checked"]), (200, []))

    def test_the_key_is_required_when_it_is_on(self):
        with mock.patch.object(server, "REQUIRE_KEY", True):
            for path in ("/api/maps", "/api/map?name=garden"):
                self.assertEqual(self.call(path)[0], 401, path)
                self.assertEqual(self.call(path, headers={"X-Replies-Key": "x" * 43})[0], 401, path)
                self.assertEqual(self.call(path, headers={"X-Replies-Key": self.KEY})[0], 200, path)
            self.assertEqual(self.check("garden", "water", True)[0], 401)
            self.assertFalse(os.path.exists(os.path.join(self.maps, "garden.checks.json")))
            self.assertEqual(self.check("garden", "water", True, {"X-Replies-Key": self.KEY})[0], 200)

    def test_posts_need_the_page_header_and_a_small_body(self):
        self.assertEqual(self.check("garden", "water", True, {"X-Replies": "0"})[0], 403)
        self.assertEqual(self.call("/api/map/check", raw=b"{" + b" " * server.MAX_JSON_BODY + b"}")[0], 413)
        self.assertFalse(os.path.exists(os.path.join(self.maps, "garden.checks.json")))



class MapDecisions(unittest.TestCase):
    """Decisions on map items through the real handler on a real socket: POST /api/map/answer queues
    answers in <name>.answers.json, POST /api/map/send composes them into one message for the map's own
    chat. Only the delivery boundary (queue_response, which types into a chat) is replaced."""
    CHAT = "0f0f0f0f-1111-2222-3333-444455556666"
    MAP = {"title": "Shed build", "chat": CHAT, "groups": [{"id": "g", "title": "Choices", "items": [
        {"id": "roof", "title": "Pick the roof", "questions": [
            {"id": "q1", "header": "Roof?", "question": "Which roof should the shed get?", "multi": False, "options": [
                {"label": "Felt", "recommended": True, "gist": "Cheap and quick", "pros": ["Lowest cost", 3, ""], "cons": ["Lasts ten years"],
                 "when": "the shed must be up this week"},
                {"label": "Metal", "gist": "Loud in rain"}, {"label": "Felt", "gist": "a duplicate label"},
                {"label": "Slate"}, {"label": "Tile"}, {"label": "Fifth"}]},
            {"id": "q1", "question": "a duplicate id"}, {"id": "", "question": "no id"}, {"id": "q9"}]},
        {"id": "paint", "title": "Paint colour", "questions": [
            {"id": "c", "header": "Colour", "question": "Which colour?", "options": [{"label": "Green"}, {"label": "Grey"}]},
            {"id": "extras", "header": "Extras", "question": "Which extras?", "multi": True,
             "options": [{"label": "Shelf"}, {"label": "Window"}, {"label": "Gutter"}]}]},
        {"id": "plain", "title": "No decisions here"}]}]}
    KEY = MapRoutes.KEY
    put, call, get_map = MapRoutes.put, MapRoutes.call, MapRoutes.get_map  # the same real server and helpers

    def setUp(self):
        MapRoutes.setUp(self)
        os.remove(os.path.join(self.maps, "garden.json"))  # each test writes the map it needs
        self.root = os.path.join(self.home, "data", "r")
        os.makedirs(self.root)
        for p in (mock.patch.object(server, "ROOT", self.root),
                  mock.patch.object(server, "SESSIONS", os.path.join(self.home, "sessions")),
                  mock.patch.object(server, "PROJECTS", os.path.join(self.home, "projects"))):
            p.start()
            self.addCleanup(p.stop)
        self.sent = []

    def answer(self, body, name="shed", headers=None):
        return self.call("/api/map/answer", dict({"name": name}, **body), headers)

    def send(self, name="shed", headers=None):
        return self.call("/api/map/send", {"name": name}, headers)

    def fake_queue(self, fail_after=None):
        """queue_response as the delivery loop would see it, recording what it was given."""
        def queue(entry_id, text, chat=None):
            if fail_after is not None and len(self.sent) >= fail_after:
                return 409, {"error": "That chat has closed."}
            self.sent.append((entry_id, text, chat))
            return 200, {"id": f"20990101-000000-abcdef.resp-{len(self.sent):08x}", "status": "queued"}
        return mock.patch.object(server, "queue_response", side_effect=queue)

    def saved(self, name="shed"):
        with open(os.path.join(self.maps, name + ".answers.json")) as fh:
            return json.load(fh)["answers"]

    def test_questions_come_back_cleaned_and_the_chat_id_stays_on_the_server(self):
        self.put("shed", self.MAP)
        code, m = self.get_map("shed")
        self.assertEqual(code, 200)
        self.assertNotIn(self.CHAT, json.dumps(m), "the page never learns which chat answers go to")
        self.assertEqual(m["chat"], {"title": "", "open": False})
        roof, paint, plain = m["groups"][0]["items"]
        self.assertNotIn("questions", plain, "an item without decisions reads as before")
        (q1,) = roof["questions"]  # duplicate ids, a missing id and a missing question are dropped
        self.assertEqual([o["label"] for o in q1["options"]], ["Felt", "Metal", "Slate", "Tile"])  # unique labels, at most four
        self.assertEqual(q1["options"][0], {"label": "Felt", "recommended": True, "gist": "Cheap and quick",
                                            "pros": ["Lowest cost"], "cons": ["Lasts ten years"], "when": "the shed must be up this week"})
        self.assertEqual((q1["header"], q1["multi"], q1["options"][1]["recommended"]), ("Roof?", False, False))
        self.assertEqual([q["multi"] for q in paint["questions"]], [False, True])
        self.assertEqual(m["answers"], [])
        for chat in (None, "not-a-session", self.CHAT[:8], 7):
            self.put("shed", dict(self.MAP, chat=chat))
            self.assertIsNone(self.get_map("shed")[1]["chat"], chat)

    def test_closed_out_counts_ticks_full_answers_and_finished_badges_only(self):
        m = {"title": "Closing", "groups": [{"id": "g", "title": "Go now", "tone": "go", "items": [
            {"id": "ticked", "title": "Ticked off"},
            {"id": "merged", "title": "Has a finished badge", "badge": "Merged"},
            {"id": "said", "title": "Badge that only mentions it", "badge": "Not merged"},
            {"id": "both", "title": "Two questions, one answered", "questions": [
                {"id": "a", "question": "First?", "options": [{"label": "Yes"}, {"label": "No"}]},
                {"id": "b", "question": "Second?", "options": [{"label": "Yes"}, {"label": "No"}]}]},
            {"id": "one", "title": "One question, answered", "questions": [
                {"id": "a", "question": "Only?", "options": [{"label": "Yes"}, {"label": "No"}]}]},
            {"id": "plain", "title": "In a go group, nothing else"}]}]}
        self.put("closing", m)
        listed = lambda: next(x for x in self.call("/api/maps")[1]["maps"] if x["name"] == "closing")
        self.assertEqual((listed()["closed"], listed()["items"]), (1, 6), "only the Merged badge: not the group's tone")
        self.get_map("closing")
        self.assertEqual(listed()["closed"], 1, "opening it closes nothing")
        self.assertEqual(self.call("/api/map/check", {"name": "closing", "id": "ticked", "done": True})[0], 200)
        self.assertEqual(self.answer({"item": "both", "q": "a", "choice": ["Yes"]}, name="closing")[0], 200)
        self.assertEqual(self.answer({"item": "one", "q": "a", "other": "Later this week"}, name="closing")[0], 200)
        self.assertEqual(listed()["closed"], 3, "ticked, merged, one (both still has a question open)")
        self.assertEqual(self.answer({"item": "both", "q": "b", "choice": ["No"]}, name="closing")[0], 200)
        self.assertEqual(listed()["closed"], 4)
        self.assertEqual(self.answer({"item": "one", "q": "a", "clear": True}, name="closing")[0], 200)
        self.assertEqual(listed()["closed"], 3, "clearing an answer opens the item again")
        self.assertEqual(server.map_closed(server.read_map("closing"), ["ticked", "gone"], []), {"ticked", "merged"})

    def test_a_respond_note_queues_on_any_item_and_never_closes_it(self):
        self.put("shed", self.MAP)
        for bad in ({"other": ""}, {"choice": ["Reply", "Ask"], "other": "x"}, {"choice": ["Shout"], "other": "x"}):
            self.assertEqual(self.answer(dict({"item": "plain", "q": "_say"}, **bad))[0], 400, bad)
        self.assertEqual(self.answer({"item": "gone", "q": "_say", "other": "x"})[0], 400)
        claims = json.loads(json.dumps(self.MAP))
        claims["groups"][0]["items"][2]["questions"] = [{"id": "_say", "question": "A map can't take this id", "options": [{"label": "Yes"}]}]
        self.put("claims", claims)
        self.assertNotIn("questions", self.get_map("claims")[1]["groups"][0]["items"][2], "the Respond note's id is reserved")
        self.answer({"item": "plain", "q": "_say", "other": "Just a note"}, name="claims")
        m = server.read_map("claims")
        self.assertNotIn("plain", server.map_closed(m, [], server._map_answers("claims", m)))
        code, out = self.answer({"item": "plain", "q": "_say", "other": "  Why is this here?  ", "note": "dropped"})
        self.assertEqual(code, 200)
        (a,) = out["answers"]
        self.assertEqual((a["item"], a["choice"], a["other"], a["note"]), ("plain", ["Reply"], "Why is this here?", ""), "Reply when no kind")
        self.answer({"item": "plain", "q": "_say", "choice": ["Verify"], "other": "Check the shed door shuts"})
        self.answer({"item": "roof", "q": "q1", "choice": ["Felt"]})
        m = server.read_map("shed")
        self.assertEqual(server.map_closed(m, [], server._map_answers("shed", m)), {"roof"}, "a note never closes its item")
        with self.fake_queue():
            self.assertEqual(self.send()[0], 200)
        self.assertEqual(self.sent[0][1], "\n".join([
            'Decisions and notes from the map "Shed build" (2):',
            "1. Pick the roof — Roof?: Which roof should the shed get?",
            "   Answer: Felt",
            "2. No decisions here — please verify, and say what you found:",
            "   Check the shed door shuts",
            server.MAP_SEND_FOOT_SAY]))
        self.answer({"item": "paint", "q": "_say", "choice": ["Ask"], "other": "Is sage too dark?"})
        with self.fake_queue():
            self.send()
        self.assertEqual(self.sent[1][1].splitlines()[:3], ['Notes from the map "Shed build" (1):',
                                                             "1. Paint colour — my question:", "   Is sage too dark?"])

    def test_every_item_without_decisions_can_be_closed_out_and_sent_for_a_helper_to_do(self):
        m = json.loads(json.dumps(self.MAP))
        m["groups"][0]["tone"] = "go"
        m["groups"].append({"id": "ref", "title": "Reference", "tone": "info", "items": [{"id": "old", "title": "Old shed", "action": "Nothing"}]})
        m["groups"][0]["items"] += [
            {"id": "door", "title": "Hang the door", "action": "Fit the hinges", "close": [
                {"label": "Hang it now", "recommended": True, "gist": "Fit the hinges today", "pros": ["Done today"],
                 "cons": ["Wood may still swell"], "when": "the wood is dry"}, {"label": "Hang it now"},
                {"label": "Ask Sam to hang it"}, {"label": ""}, {"label": "Wait for dry wood"}, {"label": "Skip"}, {"label": "Sixth"}]},
            {"id": "tap", "title": "Fit a tap", "action": "Buy a tap", "questions": [
                {"id": "_close", "question": "A map can't take this id", "options": [{"label": "Yes"}]}]}]
        self.put("shed", m)
        got = self.get_map("shed")[1]["groups"]
        items = {it["id"]: it for g in got for it in g["items"]}
        self.assertNotIn("close", items["old"], "a reference item has no ways of its own")
        self.assertNotIn("close", items["roof"], "deciding is how an item with decisions closes")
        self.assertEqual([o["label"] for o in items["door"]["close"]],
                         ["Ask Sam to hang it", "Hang it now", "Skip", "Wait for dry wood"],
                         "the map's own ways, unique, at most four, in a neutral order: never the lean first")
        first = items["door"]["close"][1]
        self.assertEqual((first["pros"], first["cons"], first["when"]), (["Done today"], ["Wood may still swell"], "the wood is dry"),
                         "a way to close it out keeps the trade-offs the reply gives")
        self.assertEqual(items["plain"]["close"][1], {"label": "Do it now", "recommended": True, "gist": ""})
        self.assertEqual(items["tap"]["close"][1], {"label": "Do it now", "recommended": True, "gist": "Buy a tap"},
                         "with none given: do the next step now, check it's done, or drop it")
        self.assertEqual([o["label"] for o in items["tap"]["close"]], sorted([server.MAP_CLOSE_FIRST["go"]] + [k for k, _ in server.MAP_CLOSE_DEFAULT]))
        self.assertNotIn("questions", items["tap"], "the close-out's id is reserved")
        for bad in ({"choice": ["Hang it now", "Skip"]}, {"choice": ["Burn it"]}, {"choice": ["Skip"], "other": "and this"}):
            self.assertEqual(self.answer(dict({"item": "door", "q": "_close"}, **bad))[0], 400, bad)
        self.assertEqual(self.answer({"item": "roof", "q": "_close", "choice": ["Do it now"]})[0], 400, "not on an item with decisions")
        self.assertEqual(self.answer({"item": "door", "q": "_close", "choice": ["Hang it now"], "note": "use the brass hinges"})[0], 200)
        self.assertEqual(self.answer({"item": "tap", "q": "_close", "other": "Reuse the old tap"})[0], 200)
        self.answer({"item": "plain", "q": "_say", "other": "Why is this here?"})
        mm = server.read_map("shed")
        self.assertEqual(server.map_closed(mm, [], server._map_answers("shed", mm)), set(), "a close-out never closes its item: the work does")
        with self.fake_queue():
            self.assertEqual(self.send()[0], 200)
        self.assertEqual(self.sent[0][1], "\n".join([
            'Close-outs and notes from the map "Shed build" (3):',
            "1. No decisions here — my reply:",
            "   Why is this here?",
            "2. Hang the door — close it out: Hang it now (Fit the hinges today)",
            "   Note: use the brass hinges",
            '3. Fit a tap — close it out: "Reuse the old tap"',
            server.MAP_SEND_FOOT_CLOSE]))
        self.assertIn("dispatch a subagent", server.MAP_SEND_FOOT_CLOSE)

        # a refresh rewords the map's ways: a pick is kept, as words, not dropped
        self.answer({"item": "door", "q": "_close", "choice": ["Ask Sam to hang it"]})
        m["groups"][0]["items"][3]["close"] = [{"label": "Hang it today"}, {"label": "Leave it off"}]
        self.put("shed", m)
        door = [a for a in self.get_map("shed")[1]["answers"] if a["item"] == "door"]
        self.assertEqual([(a["choice"], a["other"]) for a in door], [([], "Ask Sam to hang it")])
        wait = json.loads(json.dumps(m))
        wait["groups"][0]["tone"] = "wait"
        wait["groups"][0]["items"][3].pop("close")
        self.put("shed", wait)
        self.assertNotIn("close", self.get_map("shed")[1]["groups"][0]["items"][3], "what waits on others isn't the reader's to close")
        wait["groups"][0]["items"][3]["who"] = {"will": "you"}
        self.put("shed", wait)
        self.assertIn("Follow it up", [o["label"] for o in self.get_map("shed")[1]["groups"][0]["items"][3]["close"]])

    def test_learn_more_explains_a_card_from_its_project_read_only_and_keeps_the_answer(self):
        """POST /api/map/learn: the real handler and cleaner; only the model call (subprocess.run) is replaced."""
        work = os.path.join(self.home, "work")
        os.makedirs(work)
        proj = os.path.join(self.home, "projects", "-work")
        os.makedirs(proj)
        with open(os.path.join(proj, self.CHAT + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "cwd": work}) + "\n")
        server.write_json(os.path.join(self.root, "20991231-235959-abcdef.json"), {
            "kind": "reply", "created": 1, "session_id": self.CHAT, "script": "The shed roof needs a choice before winter."})
        m = json.loads(json.dumps(self.MAP))
        m["groups"][0]["items"][2]["after"] = ["roof"]
        self.put("shed", m)
        model = {"what": "The roof keeps the shed dry.", "how": ["Rafters carry it", "", 7], "parts": [{"name": "rafters", "role": "hold it"}, {"why": "no name"}],
                 "needs": [{"name": "Timber order", "why": "rafters first"}], "unblocks": [{"name": "Paint", "why": "paint goes on last"}],
                 "ask": "How long the roof should last for its cost.", "pick": "Felt, for now.", "sources": ["shed/plan.md:4"],
                 "options": [{"label": "Felt", "when": "pick this when cost matters", "cost": "ten years"}, {"label": "Felt", "when": "again"},
                             {"label": "Thatch", "when": "not an option on the card"}, {"label": "Metal", "when": "you want it to last"}]}
        calls = []
        reply = [json.dumps(model)]

        def run(args, **kw):
            calls.append((args, kw))
            return mock.Mock(returncode=0, stdout="Here it is:\n" + reply[0], stderr="")
        learn = lambda body: self.call("/api/map/learn", dict({"name": "shed"}, **body))
        with mock.patch.dict(server._cwds, clear=True), mock.patch.object(server.subprocess, "run", side_effect=run), \
                contextlib.redirect_stderr(io.StringIO()):
            code, out = learn({"id": "roof"})
            self.assertEqual(code, 200, out)
            self.assertTrue(out["fresh"])
            got = out["learn"]
            self.assertEqual(got["how"], ["Rafters carry it"])
            self.assertEqual(got["parts"], [{"name": "rafters", "why": "hold it"}], "a part needs a name")
            self.assertEqual([o["label"] for o in got["options"]], ["Felt", "Metal"], "only the card's own options, once each")
            self.assertEqual(got["options"][0], {"label": "Felt", "when": "pick this when cost matters", "cost": "ten years"})
            args, kw = calls[0]
            self.assertEqual(args[args.index("--tools") + 1], "Read,Grep,Glob")
            self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
            self.assertIn("--restricted", args, "file tools confined to the chat's folder")
            self.assertNotIn("--allowedTools", args, "a bare allow rule would open reads outside the folder")
            perms = json.loads(args[args.index("--settings") + 1])["permissions"]
            self.assertTrue(perms["blockReadsOutsideWorkingDirectories"])
            self.assertIn("Read(//**/.env*)", perms["deny"], "anchored at the root, so it holds in any folder")
            self.assertIn("Read(~/.ssh/**)", perms["deny"])
            self.assertIn(f"Read(/{os.path.dirname(server.ROOT)}/**)", perms["deny"], "never this plugin's own data or key")
            self.assertFalse([d for d in perms["deny"] if not d.startswith("Read(")], "Grep and Glob rules are never matched")
            self.assertEqual(kw["cwd"], work, "it reads the folder the chat works in")
            card = json.loads(kw["input"].split("<card>")[1].split("</card>")[0])
            self.assertEqual(card["blocks"], ["No decisions here"])
            self.assertEqual(card["decisions"][0]["question"], "Which roof should the shed get?")
            self.assertIn("The shed roof needs a choice before winter.", kw["input"].split("<reply>")[1])
            self.assertIn(f"<project>{work}</project>", kw["input"])

            code, again = learn({"id": "roof"})
            self.assertEqual((code, again["fresh"], again["learn"], len(calls)), (200, False, got, 1), "an unchanged card comes back at once")
            self.assertTrue(learn({"id": "roof", "again": True})[1]["fresh"])
            self.assertEqual(len(calls), 2, "Explain again asks afresh")
            m["groups"][0]["items"][0]["questions"][0]["question"] = "Which roof, now that winter is close?"
            self.put("shed", m)
            self.assertTrue(learn({"id": "roof"})[1]["fresh"], "a reworded card is explained afresh")

            os.remove(os.path.join(proj, self.CHAT + ".jsonl"))
            server._cwds.clear()
            code, plain = learn({"id": "plain"})
            self.assertEqual(code, 200)
            self.assertEqual((plain["learn"]["options"], plain["learn"]["ask"], plain["learn"]["pick"]), ([], "", ""), "no options, no choice")
            args, kw = calls[-1]
            self.assertEqual(args[args.index("--tools") + 1], "", "no project folder, no tools")
            self.assertNotIn("--permission-mode", args)
            self.assertIn("<project>none", kw["input"])

            with open(os.path.join(self.maps, "shed.learn.json")) as fh:
                saved = json.load(fh)
            saved["roof"]["learn"]["how"] = "not a list"
            saved["roof"]["learn"]["options"].append({"label": "Thatch"})
            server.write_json(os.path.join(self.maps, "shed.learn.json"), saved)
            code, kept = learn({"id": "roof"})
            self.assertEqual((code, kept["fresh"], kept["learn"]["how"]), (200, False, []), "a saved answer is cleaned again")
            self.assertEqual([o["label"] for o in kept["learn"]["options"]], ["Felt", "Metal"])
            with mock.patch.object(server, "_learning", {"shed/paint"}):
                self.assertEqual(learn({"id": "paint"})[0], 409, "one at a time per card")
            with mock.patch.object(server, "_learning", {"a/b", "c/d"}):
                self.assertEqual(learn({"id": "paint"})[0], 429, "two at a time in all")

            n = len(calls)
            for body in ({"id": "nope"}, {"id": 3}, {"id": "roof", "again": "yes"}):
                self.assertEqual(learn(body)[0], 400, body)
            self.assertEqual(self.call("/api/map/learn", {"name": "nothing", "id": "roof"})[0], 404)
            self.assertEqual(len(calls), n, "a bad request never reaches the model")
            reply[0] = "I couldn't work it out."
            self.assertEqual(learn({"id": "paint"})[0], 502)
        with mock.patch.object(server.subprocess, "run", side_effect=subprocess.TimeoutExpired("claude", 1)), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(learn({"id": "paint"})[0], 504)
        with open(os.path.join(self.maps, "shed.learn.json")) as fh:
            self.assertEqual(sorted(json.load(fh)), ["plain", "roof"], "only answers that worked are kept")
        m["groups"][0]["items"] = m["groups"][0]["items"][1:]
        self.put("shed", m)
        with mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            reply[0] = json.dumps(model)
            self.assertEqual(learn({"id": "paint"})[0], 200)
        with open(os.path.join(self.maps, "shed.learn.json")) as fh:
            self.assertEqual(sorted(json.load(fh)), ["paint", "plain"], "an item the map dropped loses its explanation")

    def test_learn_more_never_opens_the_home_folder_and_keeps_only_the_newest_explanations(self):
        """A chat started in ~ (or above it) is explained without tools; a map keeps its newest explanations."""
        import time
        home = os.path.realpath(os.path.join(self.home, "me"))
        os.makedirs(os.path.join(home, "proj"))
        proj = os.path.join(self.home, "projects", "-me")
        os.makedirs(proj)
        self.put("shed", self.MAP)
        calls = []

        def run(args, **kw):
            calls.append((args, kw))
            return mock.Mock(returncode=0, stdout=json.dumps({"what": f"Answer {len(calls)}"}), stderr="")
        learn = lambda item: self.call("/api/map/learn", {"name": "shed", "id": item})
        with mock.patch.dict(os.environ, {"HOME": home}), mock.patch.dict(server._cwds, clear=True), \
                mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            for cwd, tools in ((home, ""), (os.path.dirname(home), ""), ("/", ""), (os.path.join(home, "proj"), "Read,Grep,Glob")):
                with open(os.path.join(proj, self.CHAT + ".jsonl"), "w") as fh:
                    fh.write(json.dumps({"type": "user", "cwd": cwd}) + "\n")
                server._cwds.clear()
                self.assertEqual(self.call("/api/map/learn", {"name": "shed", "id": "plain", "again": True})[0], 200)
                args = calls[-1][0]
                self.assertEqual(args[args.index("--tools") + 1], tools, cwd)
            with mock.patch.object(server, "LEARN_MAX_SAVED", 2):
                for item in ("roof", "paint"):
                    time.sleep(1.1)  # explanations are timed to the second
                    self.assertEqual(learn(item)[0], 200)
        with open(os.path.join(self.maps, "shed.learn.json")) as fh:
            self.assertEqual(sorted(json.load(fh)), ["paint", "roof"], "the oldest goes first")

    def test_layers_nest_parts_with_ids_unique_across_them_and_parts_close_their_holder(self):
        deep = lambda d: {"groups": [{"id": "g", "items": [dict({"id": f"l{d}", "title": f"Layer {d}"}, **({"inside": deep(d + 1)} if d < 6 else {}))]}]}
        m = {"title": "Layers", "chat": self.CHAT, "groups": [{"id": "top", "title": "Top", "items": [
            {"id": "sys", "title": "System", "inside": {"summary": "Its parts", "groups": [{"id": "p", "title": "Parts", "items": [
                {"id": "a", "title": "Part A"}, {"id": "b", "title": "Part B", "after": ["a", "ghost"]}, {"id": "sys", "title": "a duplicate id"}]}]}},
            {"id": "empty", "title": "Empty inside", "inside": {"groups": [{"id": "x", "items": []}]}},
            {"id": "tower", "title": "Tower", "inside": deep(2)}]}]}
        self.put("layers", m)
        code, got = self.get_map("layers")
        self.assertEqual(code, 200)
        sys_, empty, tower = got["groups"][0]["items"]
        self.assertEqual(sys_["inside"]["summary"], "Its parts")
        self.assertEqual([it["id"] for it in sys_["inside"]["groups"][0]["items"]], ["a", "b"], "ids are unique across layers")
        self.assertEqual(sys_["inside"]["groups"][0]["items"][1]["after"], ["a"])
        self.assertNotIn("inside", empty, "no parts, no layer")
        l2 = tower["inside"]["groups"][0]["items"][0]
        self.assertEqual(l2["id"], "l2")
        self.assertNotIn("inside", l2["inside"]["groups"][0]["items"][0], f"at most {server.MAP_MAX_DEPTH} layers")
        listed = lambda: next(x for x in self.call("/api/maps")[1]["maps"] if x["name"] == "layers")
        for part in ("a", "b"):  # parts are ticked like any item
            self.assertEqual(self.call("/api/map/check", {"name": "layers", "id": part, "done": True})[0], 200)
        self.assertEqual((listed()["closed"], listed()["items"]), (1, 3), "the system closes through its parts; counts are the top layer's")
        m2 = server.read_map("layers")
        self.assertEqual(server.map_closed(m2, ["a", "b"], [], every=True), {"sys", "a", "b"})
        self.assertEqual(server.map_closed(m2, ["a"], []), set())
        self.answer({"item": "b", "q": "_say", "choice": ["Ask"], "other": "Why after A?"}, name="layers")
        with self.fake_queue():
            self.assertEqual(self.send("layers")[0], 200)
        self.assertIn("1. Part B — my question:\n   Why after A?", self.sent[0][1])

    def test_answers_are_checked_against_the_map(self):
        self.put("shed", self.MAP)
        bad = [({"item": "nope", "q": "q1", "choice": ["Felt"]}, 400), ({"item": "roof", "q": "q2", "choice": ["Felt"]}, 400),
               ({"item": "plain", "q": "q1", "choice": ["Felt"]}, 400), ({"item": "roof", "q": "q1", "choice": ["Thatch"]}, 400),
               ({"item": "roof", "q": "q1", "choice": ["Fifth"]}, 400),  # past the fourth option: not offered
               ({"item": "roof", "q": "q1", "choice": ["Felt", "Metal"]}, 400),  # one answer only
               ({"item": "roof", "q": "q1", "choice": ["Felt"], "other": "and moss"}, 400),
               ({"item": "roof", "q": "q1"}, 400), ({"item": "roof", "q": "q1", "other": "   "}, 400),
               ({"item": "roof", "q": "q1", "choice": "Felt"}, 400), ({"item": "roof", "q": "q1", "choice": [1]}, 400),
               ({"item": "roof", "q": "q1", "other": 5}, 400), ({"item": "roof", "q": "q1", "clear": "yes"}, 400),
               ({"item": ["roof"], "q": "q1", "choice": ["Felt"]}, 400),
               ({"item": "roof", "q": "q1", "other": "x" * 2001}, 413),
               ({"item": "roof", "q": "q1", "choice": ["Felt"], "note": "x" * 2001}, 413),
               ({"item": "roof", "q": "q1", "other": "x" * 1500, "note": "y" * 1500}, 413)]
        for body, want in bad:
            self.assertEqual(self.answer(body)[0], want, body)
        self.assertEqual(self.answer({"item": "roof", "q": "q1", "choice": ["Felt"]}, name="../shed")[0], 404)
        self.assertFalse(os.path.exists(os.path.join(self.maps, "shed.answers.json")), "nothing saved by a refused answer")
        self.assertEqual(self.answer({"item": "roof", "q": "q1", "other": "x" * 2000})[0], 200)  # exactly at the cap

    def test_answers_persist_in_one_atomic_write_and_follow_the_map(self):
        self.put("shed", self.MAP)
        code, out = self.answer({"item": "roof", "q": "q1", "choice": ["Felt"], "note": " cheapest first "})
        self.assertEqual(code, 200)
        self.assertEqual([(a["item"], a["q"], a["choice"], a["note"], a["sent"]) for a in out["answers"]],
                         [("roof", "q1", ["Felt"], "cheapest first", None)])
        self.answer({"item": "paint", "q": "extras", "choice": ["Gutter", "Shelf", "Gutter"], "other": "a hook"})
        self.answer({"item": "roof", "q": "q1", "choice": ["Metal"]})  # a change replaces the answer
        got = self.get_map("shed")[1]["answers"]
        self.assertEqual([(a["item"], a["choice"], a["other"], a["note"]) for a in got],
                         [("roof", ["Metal"], "", ""), ("paint", ["Gutter", "Shelf"], "a hook", "")])  # map order, labels in option order (by label)
        self.assertEqual(self.saved(), [{k: v for k, v in a.items() if k != "delivery"} for a in got])
        self.assertEqual(sorted(os.listdir(self.maps)), ["shed.answers.json", "shed.json"], "no temp files left")
        self.assertEqual(self.answer({"item": "roof", "q": "q1", "clear": True})[1]["answers"][0]["item"], "paint")
        # the writer rewrites the map without the extras question: its answer goes
        self.put("shed", dict(self.MAP, groups=[{"id": "g", "items": [self.MAP["groups"][0]["items"][0]]}]))
        self.assertEqual(self.get_map("shed")[1]["answers"], [])

    def test_send_types_one_message_into_the_maps_own_chat(self):
        self.put("shed", self.MAP)
        self.answer({"item": "paint", "q": "c", "other": "Sage green"})
        self.answer({"item": "roof", "q": "q1", "choice": ["Felt"], "note": "cheapest first"})
        self.answer({"item": "paint", "q": "extras", "choice": ["Shelf", "Window"]})
        with self.fake_queue():
            code, out = self.send()
        self.assertEqual(code, 200)
        self.assertEqual(out["sent"], 3)
        self.assertEqual(self.sent, [(None, "\n".join([
            'Decisions from the map "Shed build" (3):',
            "1. Pick the roof — Roof?: Which roof should the shed get?",
            "   Answer: Felt",
            "   Note: cheapest first",
            "2. Paint colour — Colour: Which colour?",
            '   Answer: Other: "Sage green"',
            "3. Paint colour — Extras: Which extras?",
            "   Answer: Shelf + Window",
            "Act on these in order; anything needing my confirmation, ask."]), self.CHAT)])
        rid = "20990101-000000-abcdef.resp-00000001"
        self.assertTrue(all(a["sent"]["rid"] == rid and a["sent"]["at"] > 0 for a in self.saved()))
        # the delivery status the respond machinery writes shows beside each sent answer
        with open(os.path.join(self.root, rid + ".json"), "w") as fh:
            json.dump({"id": rid, "status": "failed", "error": "That chat has closed.", "retryable": True, "text": "x"}, fh)
        got = self.get_map("shed")[1]["answers"]
        self.assertEqual(got[0]["delivery"], {"status": "failed", "hold": None, "error": "That chat has closed.",
                                              "retryable": True, "pickup": None})
        with self.fake_queue():
            self.assertEqual(self.send(), (409, {"error": "Nothing is queued.", "answers": got}))
            # picking the same answer again (a second tap on the chosen option) leaves it sent
            self.assertEqual(self.answer({"item": "roof", "q": "q1", "choice": ["Felt"], "note": "cheapest first"}),
                             (200, {"answers": got}))
            self.assertEqual(self.send()[0], 409)
            self.answer({"item": "roof", "q": "q1", "choice": ["Slate"]})  # changing a sent answer queues it again
            code, out = self.send()
        self.assertEqual((code, len(self.sent)), (200, 2))
        self.assertTrue(self.sent[1][1].startswith('Decisions from the map "Shed build" (1):\n1. Pick the roof'))
        self.assertIn("Answer: Slate", self.sent[1][1])

    def test_a_map_without_a_chat_keeps_its_answers_queued(self):
        self.put("shed", dict(self.MAP, chat=None))
        self.answer({"item": "roof", "q": "q1", "choice": ["Felt"]})
        with self.fake_queue():
            code, out = self.send()
        self.assertEqual(code, 409)
        self.assertIn("doesn't name a chat", out["error"])
        self.assertEqual(self.sent, [])
        self.assertEqual([a["sent"] for a in out["answers"]], [None])
        self.assertEqual([a["sent"] for a in self.saved()], [None])

    def test_a_closed_chat_keeps_the_answers_queued(self):
        # the real queue_response: no open session and no transcript to resume from
        self.put("shed", self.MAP)
        self.answer({"item": "roof", "q": "q1", "choice": ["Felt"]})
        code, out = self.send()
        self.assertEqual(code, 409)
        self.assertEqual(out["error"], "That chat has closed. Your answer stays queued.")
        self.assertEqual([a["sent"] for a in self.saved()], [None])
        self.assertEqual([n for n in os.listdir(self.root)], [], "no response written")

    def test_long_answers_go_in_parts_under_the_message_limit_and_a_failure_keeps_the_rest(self):
        self.put("shed", self.MAP)
        for item, q, choice in (("roof", "q1", []), ("paint", "c", []), ("paint", "extras", ["Shelf"])):
            self.answer({"item": item, "q": q, "choice": choice, "other": "o" * 1400, "note": "n" * 1000})
        with self.fake_queue():
            code, out = self.send()
        self.assertEqual((code, out["sent"]), (200, 3))
        self.assertEqual(len(self.sent), 3)
        for k, (_, text, chat) in enumerate(self.sent, 1):
            self.assertEqual(chat, self.CHAT)
            self.assertLessEqual(len(server.clean_response(text)), server.MAX_RESPONSE_CHARS)
            self.assertTrue(text.startswith(f'Decisions {k}–{k} of 3 from the map "Shed build" (part {k} of 3):'), text[:80])
        self.assertEqual(len({a["sent"]["rid"] for a in self.saved()}), 3)
        # a failure part way: what went is marked sent, the rest stay queued
        self.sent.clear()
        for item, q, choice in (("roof", "q1", []), ("paint", "c", []), ("paint", "extras", ["Shelf"])):
            self.answer({"item": item, "q": q, "choice": choice, "other": "p" * 1400, "note": "n" * 1000})
        with self.fake_queue(fail_after=1):
            code, out = self.send()
        self.assertEqual((code, out["sent"]), (409, 1))
        self.assertEqual(out["error"], "Sent 1; then: That chat has closed. The rest stay queued.")
        self.assertEqual([bool(a["sent"]) for a in self.saved()], [True, False, False])

    def test_a_long_question_with_runs_of_spaces_still_fits_one_message(self):
        # the message is measured with its whitespace collapsed, so the question is shortened the same way
        labels = [c * 120 for c in "wxyz"]
        roof = dict(self.MAP["groups"][0]["items"][0], title="t" * 200, questions=[
            {"id": "q1", "header": "h" * 40, "question": "a" * 500 + " " * 400 + "b" * 99, "multi": True,
             "options": [{"label": label} for label in labels]}])
        self.put("shed", dict(self.MAP, title="s" * 200, groups=[{"id": "g", "items": [roof]}]))
        self.assertEqual(self.answer({"item": "roof", "q": "q1", "choice": labels, "other": "o" * 1500,
                                      "note": "n" * 1000})[0], 200)
        with self.fake_queue():
            code, out = self.send()
        self.assertEqual((code, out["sent"]), (200, 1))
        self.assertLessEqual(len(server.clean_response(self.sent[0][1])), server.MAX_RESPONSE_CHARS)

    def test_the_routes_keep_the_map_protections(self):
        self.put("shed", self.MAP)
        body = {"item": "roof", "q": "q1", "choice": ["Felt"]}
        with mock.patch.object(server, "REQUIRE_KEY", True), self.fake_queue():
            self.assertEqual(self.answer(body)[0], 401)
            self.assertEqual(self.answer(body, headers={"X-Replies-Key": "x" * 43})[0], 401)
            self.assertEqual(self.send()[0], 401)
            self.assertEqual(self.answer(body, headers={"X-Replies-Key": self.KEY})[0], 200)
            self.assertEqual(self.send(headers={"X-Replies-Key": "x" * 43})[0], 401)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answer(body, headers={"X-Replies": "0"})[0], 403)
        self.assertEqual(self.send(headers={"X-Replies": "0"})[0], 403)
        for path in ("/api/map/answer", "/api/map/send"):
            self.assertEqual(self.call(path, raw=b"{" + b" " * server.MAX_JSON_BODY + b"}")[0], 413)
            self.assertEqual(self.call(path, ["shed"])[0], 400)
        for name in ("../shed", "Shed", "shed.answers", "", None):
            self.assertEqual(self.answer(body, name=name)[0], 404, name)
            self.assertEqual(self.send(name=name)[0], 404, name)
        # the page can't pick the chat: a chat in the body is ignored
        with self.fake_queue():
            self.call("/api/map/send", {"name": "shed", "chat": "9" * 8 + "-1111-2222-3333-444455556666"})
        self.assertEqual([c for _, _, c in self.sent], [self.CHAT])


class DecideNotApprove(unittest.TestCase):
    """Maps ask the reader only what is theirs to decide, through the real handler on a real socket: owners
    worked out per item (no close-out on the AI's own work, Stop and Undo instead), options in a neutral
    order with the lean kept on the answer, thin cards filled in by the helper (only subprocess.run, the
    model call, is replaced), and the agree rate that proposes moving a kind of card to the AI."""
    CHAT, MAP = MapDecisions.CHAT, MapDecisions.MAP
    KEY = MapRoutes.KEY
    put, call, get_map, check = MapRoutes.put, MapRoutes.call, MapRoutes.get_map, MapRoutes.check
    answer, send, fake_queue, saved = MapDecisions.answer, MapDecisions.send, MapDecisions.fake_queue, MapDecisions.saved

    def setUp(self):
        MapDecisions.setUp(self)
        self.data = os.path.dirname(self.maps)
        p = mock.patch.object(server, "AI_KINDS_ON", True)  # moving kinds is experimental and off by default
        p.start()
        self.addCleanup(p.stop)

    def owners(self, m):
        return {it["id"]: it["owner"] for it in server._all_items(m["groups"])}

    def test_owners_come_from_who_the_group_and_what_an_item_waits_on(self):
        m = {"title": "Release", "chat": self.CHAT, "groups": [
            {"id": "you", "title": "Needs you", "tone": "decide", "items": [
                {"id": "pick", "title": "Pick a name", "action": "Choose one", "close": [{"label": "Name it now", "recommended": True}]},
                {"id": "ask", "title": "Pick a branch", "who": {"doing": "Claude"}, "questions": [
                    {"id": "q", "question": "Which branch?", "options": [{"label": "Main"}, {"label": "Dev"}]}]},
                {"id": "sam", "title": "Sam picks the date", "who": {"decides": "Sam"}, "questions": [
                    {"id": "q", "question": "Which date?", "options": [{"label": "Monday"}, {"label": "Friday"}]}]}]},
            {"id": "ai", "title": "AI doing", "tone": "go", "items": [
                {"id": "build", "title": "Run the build", "action": "Run it", "close": [{"label": "Run it now", "recommended": True}]},
                {"id": "lint", "title": "Fix the lint", "action": "Fix it", "who": {"will": "the assistant"}}]},
            {"id": "now", "title": "Do now", "tone": "go", "items": [
                {"id": "old", "title": "An older map's next step", "action": "Merge it",
                 "close": [{"label": "Merge it now", "recommended": True}]},
                {"id": "agent", "title": "A subagent's work", "action": "Write it", "who": {"doing": "a subagent"}}]},
            {"id": "wait", "title": "Waiting on others", "tone": "wait", "items": [
                {"id": "review", "title": "Review by Sam", "action": "Wait"},
                {"id": "promise", "title": "Reply to the review", "action": "Answer it", "who": {"will": "Claude"}}]},
            {"id": "stop", "title": "Blocked or not doing", "tone": "stop", "items": [
                {"id": "deploy", "title": "Deploy after the build", "action": "Deploy", "after": ["build"]},
                {"id": "parked", "title": "Parked after merged work", "action": "Nothing", "after": ["shipped"]},
                {"id": "mine", "title": "Unblock by hand", "action": "Ask for access", "who": {"will": "you"}}]},
            {"id": "done", "title": "Done, for reference", "tone": "info", "items": [
                {"id": "shipped", "title": "Shipped the fix", "badge": "Merged", "who": {"did": "Claude"}},
                {"id": "lone", "title": "Done by you", "who": {"did": "you"}, "close": [{"label": "Look at it"}]}]}]}
        self.put("rel", m)
        code, got = self.get_map("rel")
        self.assertEqual(code, 200)
        self.assertEqual(self.owners(got), {
            "pick": "you", "ask": "you", "sam": "others", "build": "ai", "lint": "ai", "old": "you", "agent": "ai",
            "review": "others", "promise": "ai", "deploy": "ai", "parked": "others", "mine": "you", "shipped": "ai", "lone": "you"})
        items = {it["id"]: it for it in server._all_items(got["groups"])}
        for iid in ("build", "lint", "agent", "promise", "deploy", "review", "parked", "shipped"):
            self.assertNotIn("close", items[iid], f"{iid}: no card for work the reader doesn't move")
        self.assertIn("questions", items["ask"], "a question is the reader's even while the AI works on the item")
        self.assertEqual([o["label"] for o in items["pick"]["close"]], ["Check it's done", "Name it now", "Not needed"],
                         "a lone way to close it out is no choice: the defaults join it")
        self.assertEqual([o["label"] for o in items["old"]["close"]], ["Check it's done", "Merge it now", "Not needed"])
        self.assertEqual([o["label"] for o in items["mine"]["close"]], ["Check it's done", "Not needed", "Unblock it"])
        self.assertNotIn("close", items["lone"], "a done item gets no lone close-out")
        self.assertNotIn("_close", json.dumps(got), "no private field reaches the page")

    def test_the_ai_own_work_offers_stop_and_undo_through_the_answer_pipeline(self):
        self.put("rel", {"title": "Release", "chat": self.CHAT, "groups": [
            {"id": "ai", "title": "AI doing", "tone": "go", "items": [{"id": "build", "title": "Run the dev build", "action": "Run it"}]},
            {"id": "you", "title": "Needs you", "tone": "decide", "items": [{"id": "name", "title": "Pick a name", "action": "Choose"}]},
            {"id": "done", "title": "Done, for reference", "tone": "info", "items": [
                {"id": "merged", "title": "Merged the docs change", "badge": "Merged", "who": {"did": "the assistant"}}]}]})
        for bad in ({"item": "name", "q": "_ctl", "choice": ["Stop"]}, {"item": "build", "q": "_ctl", "choice": ["Stop", "Undo"]},
                    {"item": "build", "q": "_ctl", "choice": ["Stop"], "other": "now"}, {"item": "build", "q": "_ctl", "choice": ["Pause"]},
                    {"item": "build", "q": "_close", "choice": ["Do it now"]}):
            self.assertEqual(self.answer(bad, name="rel")[0], 400, bad)
        self.assertEqual(self.answer({"item": "build", "q": "_ctl", "choice": ["Stop"]}, name="rel")[0], 200)
        self.assertEqual(self.answer({"item": "merged", "q": "_ctl", "choice": ["Undo"]}, name="rel")[0], 200)
        m = server.read_map("rel")
        self.assertEqual(server.map_closed(m, [], server._map_answers("rel", m)), {"merged"}, "Stop never closes an item")
        with self.fake_queue():
            self.assertEqual(self.send(name="rel")[0], 200)
        self.assertEqual(self.sent[0][1], "\n".join([
            'Stop or undo requests from the map "Release" (2):', "1. Stop: Run the dev build", "2. Undo: Merged the docs change",
            server.MAP_SEND_FOOT_CTL]))
        self.assertEqual(self.sent[0][2], self.CHAT, "to the map's own chat")

    def test_options_come_in_a_neutral_order_and_each_answer_says_if_it_matched_the_lean(self):
        self.put("shed", {"title": "Shed", "chat": self.CHAT, "groups": [{"id": "you", "title": "Needs you", "tone": "decide", "items": [
            {"id": "roof", "title": "Pick the roof", "questions": [{"id": "q", "question": "Which roof?", "kind": "Pick roof", "options": [
                {"label": "Zinc", "recommended": True, "cons": ["Costly"]}, {"label": "Felt", "cons": ["Short life"]},
                {"label": "Hold for now", "cons": ["Rain gets in"]}]}]},
            {"id": "door", "title": "Hang the door", "action": "Hang it", "kind": "hang-door", "close": [
                {"label": "Hang it now", "recommended": True}, {"label": "Ask a friend"}]}]}]})
        got = {it["id"]: it for it in self.get_map("shed")[1]["groups"][0]["items"]}
        self.assertEqual([o["label"] for o in got["roof"]["questions"][0]["options"]], ["Felt", "Hold for now", "Zinc"], "never the lean first")
        self.assertNotIn("kind", got["roof"]["questions"][0], "a kind is kebab-case or nothing")
        self.assertNotIn("thin", got["roof"]["questions"][0], "every option has a con and there is a way to hold off")
        self.assertEqual([o["label"] for o in got["door"]["close"]], ["Ask a friend", "Hang it now"])
        self.answer({"item": "roof", "q": "q", "choice": ["Felt"]})
        self.answer({"item": "door", "q": "_close", "choice": ["Hang it now"]})
        self.assertEqual([(a["item"], a["lean"]) for a in self.get_map("shed")[1]["answers"]], [("roof", False), ("door", True)])
        self.answer({"item": "roof", "q": "q", "choice": ["Zinc"]})  # switched once Claude's pick was shown
        self.assertEqual(self.saved()[0]["lean"], True)
        with open(os.path.join(self.data, "calibration.json")) as fh:
            recs = json.load(fh)["records"]
        self.assertEqual([(r["kind"], r["matched_lean"], r["unchanged"]) for r in recs], [("hang-door", True, True)],
                         "only cards with a kind are counted")
        self.answer({"item": "door", "q": "_close", "choice": ["Hang it now"], "note": "mind the hinge"})
        with open(os.path.join(self.data, "calibration.json")) as fh:
            recs = json.load(fh)["records"]
        self.assertEqual([(r["matched_lean"], r["unchanged"]) for r in recs], [(True, False)],
                         "one record per card: a later note takes back unchanged, never adds it")

    def kinds_map(self, n, kind, costly=False, extra=()):
        items = [{"id": f"i{k}", "title": f"Step {k}", "action": "Go", "kind": kind, **({"costly": True} if costly else {}),
                  "close": [{"label": "Do it", "recommended": True}, {"label": "Skip it"}]} for k in range(n)]
        return {"title": kind, "chat": self.CHAT, "groups": [{"id": "you", "title": "Needs you", "tone": "decide", "items": items + list(extra)}]}

    def test_ten_unchanged_lean_picks_in_a_row_propose_moving_the_kind_to_the_ai_once_a_week(self):
        self.put("runs", self.kinds_map(10, "run-dev-build"))
        self.put("posts", self.kinds_map(12, "post-release-notes", costly=True))
        for k in range(12):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="posts")
        for k in range(9):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="runs")
        self.assertNotIn("proposal", self.get_map("runs")[1], "nine in a row isn't ten; a costly kind is never proposed")
        self.answer({"item": "i9", "q": "_close", "choice": ["Do it"]}, name="runs")
        prop = self.get_map("runs")[1]["proposal"]
        self.assertEqual(prop["kind"], "run-dev-build")
        self.assertEqual([o["label"] for o in prop["options"]], ["Hold", "Keep asking", "Move it"])
        self.assertTrue(all(o["pros"] and o["cons"] for o in prop["options"]), "each with its pros and cons")
        self.assertEqual(self.get_map("posts")[1]["proposal"], prop, "the same one wherever the page looks")
        self.assertEqual(self.call("/api/proposal", {"kind": "other-kind", "choice": "Move it"})[0], 409)
        self.assertEqual(self.call("/api/proposal", {"kind": "run-dev-build", "choice": "Sure"})[0], 400)
        self.assertEqual(self.call("/api/proposal", {"kind": "run-dev-build", "choice": "Move it"}), (200, {"kinds": ["run-dev-build"]}))
        with open(os.path.join(self.data, "ai-kinds.json")) as fh:
            self.assertEqual(json.load(fh)["kinds"], ["run-dev-build"])
        self.assertNotIn("proposal", self.get_map("runs")[1])
        with self.fake_queue():
            got = self.get_map("runs")[1]["groups"][0]["items"]
        self.assertEqual({(it["owner"], "close" in it) for it in got}, {("you", True)},
                         "a map written before the move keeps asking the reader: no settled or stale card is answered")
        self.assertEqual(self.sent, [])
        self.put("later", self.kinds_map(10, "run-dev-build"))  # a map written after the move
        with self.fake_queue():
            got = self.get_map("later")[1]["groups"][0]["items"]
            self.get_map("later")
        self.assertEqual({(it["owner"], "close" in it, tuple(q["id"] for q in it["auto"])) for it in got},
                         {("ai", False, ("_close",))}, "a moved kind is the AI's own work, its close-out its own pick")
        self.assertEqual(len(self.sent), 1, "sent once, not again on the next look")
        self.assertIn("1. Step 0 — close it out, your own pick: Do it", self.sent[0][1])
        self.assertTrue(self.sent[0][1].startswith('Your own picks from the map "run-dev-build" (10):'), self.sent[0][1])
        self.assertTrue(self.sent[0][1].endswith(server.MAP_SEND_FOOT_AI))
        self.assertEqual(self.answer({"item": "i0", "q": "_close", "choice": ["Skip it"]}, name="later")[0], 409)
        self.sent.clear()
        q = {"id": "q", "question": "Build now?", "options": [{"label": "Yes", "recommended": True}, {"label": "No"}]}
        self.put("mix", {"title": "Mix", "groups": [{"id": "g", "title": "Needs you", "tone": "decide", "items": [
            {"id": "a", "title": "Moved kind", "questions": [dict(q, kind="run-dev-build")]},
            {"id": "e", "title": "Moved kind, no pick of its own", "questions": [
                dict(q, kind="run-dev-build", options=[{"label": "Yes"}, {"label": "No"}])]},
            {"id": "b", "title": "Moved kind, costly this time", "questions": [dict(q, kind="run-dev-build", costly=True)]},
            {"id": "c", "title": "Costly item, moved question", "kind": "ship-it", "costly": True,
             "questions": [dict(q, kind="run-dev-build")]}]},
            {"id": "s", "title": "Blocked", "tone": "stop", "items": [
                {"id": "d", "title": "Parked, moved question", "questions": [dict(q, kind="run-dev-build")]}]}]})
        groups = self.get_map("mix")[1]["groups"]
        got = {it["id"]: it for g in groups for it in g["items"]}
        self.assertEqual(got["c"]["owner"], "you", "a costly item stays the reader's, whatever its questions' kind")
        self.assertEqual(got["d"]["owner"], "others", "a blocked item stays where its group puts it")
        self.assertNotIn("questions", got["a"])
        self.assertEqual((got["a"]["owner"], "close" in got["a"]), ("ai", False),
                         "an item whose questions all moved is the AI's work, not a close-out for the reader")
        self.assertIn("questions", got["b"], "a costly card is always asked")
        self.assertEqual((got["e"]["owner"], "auto" in got["e"]), ("you", False),
                         "with no recommended option the AI has no pick to give: the reader is asked")
        self.assertEqual(got["d"]["auto"][0]["id"], "q", "a parked item's moved question is answered by the AI too")
        # the next kind to qualify waits for the week to pass
        self.put("tests", self.kinds_map(10, "run-unit-tests"))
        for k in range(10):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="tests")
        self.assertIsNone(server.cal_proposal())
        week = time.time() + server.CAL_EVERY + 1
        self.assertEqual(server.cal_proposal(week)["kind"], "run-unit-tests")
        self.assertEqual(self.call("/api/proposal", {"kind": "run-unit-tests", "choice": "Keep asking"})[0], 200)
        self.assertIsNone(server.cal_proposal(week + server.CAL_EVERY + 1), "Keep asking starts its count over")

    def test_a_kind_named_for_costly_work_is_never_proposed_even_unflagged(self):
        for kind in ("deploy-prod", "send-customer-email", "pay-invoice", "merge-pr-master",
                     "force-push-branch", "git-reset-hard", "drop-table", "delete-rows", "reset-data",
                     "approve-pr", "merge-to-test", "merge-into-master", "notify-team", "message-reviewer", "ping-owner",
                     "slack-update", "deploy-dev", "rollout-service", "migrate-db"):
            self.assertTrue(server.CAL_COSTLY_KIND.search(kind), kind)
        for kind in ("run-dev-build", "run-unit-tests", "merge-pr-dev"):
            self.assertFalse(server.CAL_COSTLY_KIND.search(kind), kind)
        self.put("deploys", self.kinds_map(12, "deploy-prod"))
        for k in range(12):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="deploys")
        self.assertIsNone(server.cal_proposal(), "no card flagged costly, but the name says it is")

    def test_one_changed_pick_breaks_the_run(self):
        self.put("runs", self.kinds_map(11, "run-dev-build"))
        for k in range(11):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Skip it" if k == 5 else "Do it"]}, name="runs")
        self.assertIsNone(server.cal_proposal(), "five unchanged after the change")

    def moved_map(self):
        q = lambda kind, opts, **kw: dict({"id": "q", "header": "Paint", "question": "Which paint?", "kind": kind, "options": opts}, **kw)
        both = [{"label": "Matt", "recommended": True, "cons": ["Marks"]}, {"label": "Gloss", "cons": ["Shows dents"]}]
        return {"title": "Hall", "chat": self.CHAT, "groups": [{"id": "g", "title": "Needs you", "tone": "decide", "items": [
            {"id": "paint", "title": "Paint the hall", "questions": [q("pick-paint", both)]},
            {"id": "nopick", "title": "Paint the stairs", "questions": [q("pick-paint", [dict(o, recommended=False) for o in both])]},
            {"id": "dear", "title": "Paint the door", "questions": [q("pick-paint", both, costly=True)]},
            {"id": "sams", "title": "Paint Sam's room", "who": {"decides": "Sam"}, "questions": [q("pick-paint", both)]}]}]}

    def test_a_question_of_a_moved_kind_is_answered_by_the_ai_with_its_own_pick_once(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        with self.fake_queue():
            got = self.get_map("hall")[1]
        items = {it["id"]: it for it in got["groups"][0]["items"]}
        self.assertEqual((items["paint"]["owner"], "questions" in items["paint"], [q["id"] for q in items["paint"]["auto"]]),
                         ("ai", False, ["q"]), "the AI's own work now, with no card for the reader")
        for kept in ("nopick", "dear", "sams"):  # no pick of its own, costly, or someone else's to decide
            self.assertIn("questions", items[kept], kept)
            self.assertNotIn("auto", items[kept], kept)
        self.assertEqual(len(self.sent), 1, "sent at once, through the same path as the reader's answers")
        self.assertEqual(self.sent[0][1:], ("\n".join([
            'Your own picks from the map "Hall" (1):', "1. Paint the hall — Paint: Which paint?", "   Your own pick: Matt",
            server.MAP_SEND_FOOT_AI]), self.CHAT))
        self.assertEqual([(a["item"], a["choice"], a.get("by"), bool(a["sent"])) for a in got["answers"]],
                         [("paint", ["Matt"], "ai", True)])
        with self.fake_queue():
            for _ in range(3):  # polls
                self.get_map("hall")
            self.put("hall", self.moved_map())  # a refresh of the same map
            self.get_map("hall")
            os.remove(os.path.join(self.maps, "hall.answers.json"))  # a refresh that dropped it, then brought it back
            again = self.get_map("hall")[1]
        self.assertEqual(len(self.sent), 1, "once per question: never again on a poll or a refresh")
        self.assertEqual(again["answers"], [], "nothing queued again either")
        self.assertEqual(self.answer({"item": "paint", "q": "q", "choice": ["Gloss"]}, name="hall")[0], 409,
                         "the reader doesn't answer it over the AI: Stop or Undo is the way back")
        self.assertEqual(self.answer({"item": "paint", "q": "_ctl", "choice": ["Undo"]}, name="hall")[0], 200)
        with open(os.path.join(self.data, "calibration.json")) as fh:
            recs = json.load(fh)["records"]
        self.assertEqual([(r["kind"], r.get("by"), r["unchanged"]) for r in recs], [("pick-paint", "ai", False)])
        st = server._cal_state()
        st["records"] = [dict(recs[0], card=f"c{k}", at=k + 1) for k in range(server.CAL_STREAK + 2)]
        self.assertIsNone(server._cal_candidate(st, set()), "the AI's own answers never count towards a run")

    def test_an_answer_the_ai_could_not_send_stays_queued_and_goes_once_on_the_next_look(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        with self.fake_queue(fail_after=0):
            got = self.get_map("hall")[1]
        self.assertEqual([(a["item"], a.get("by"), a["sent"]) for a in got["answers"]], [("paint", "ai", None)])
        with self.fake_queue():
            self.get_map("hall")
            self.get_map("hall")
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Your own pick: Matt", self.sent[0][1])

    def test_a_stale_ai_pick_is_dropped_when_its_question_goes_back_to_the_reader(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        with self.fake_queue(fail_after=0):
            self.get_map("hall")
        m = self.moved_map()
        m["groups"][0]["items"][0]["questions"][0]["costly"] = True  # the refresh flags it costly
        self.put("hall", m)
        with self.fake_queue():
            got = self.get_map("hall")[1]
            self.assertEqual(self.send(name="hall")[0], 409, "nothing is queued: the stale pick is gone")
        self.assertEqual(self.sent, [], "never sent, by the AI or as the reader's")
        self.assertEqual(got["answers"], [])
        self.assertIn("questions", got["groups"][0]["items"][0])

    def test_a_finished_or_ticked_item_is_never_answered_by_the_ai(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        m = self.moved_map()
        m["groups"][0]["items"][1] = dict(m["groups"][0]["items"][0], id="done", badge="Done")
        self.put("hall", m)
        self.assertEqual(self.check("hall", "paint", True)[0], 200)
        with self.fake_queue():
            got = self.get_map("hall")[1]
        self.assertEqual(self.sent, [], "a ticked item and a Done one are settled")
        items = {it["id"]: it for it in got["groups"][0]["items"]}
        self.assertNotIn("auto", items["done"])

    def test_a_map_made_after_the_move_has_its_moved_question_answered_by_the_ai(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        with mock.patch.object(server, "map_claude", return_value=(json.dumps(self.moved_map()), None)):
            code, _ = server._make_map({"title": "Hall", "script": "Text", "created": 1, "session_id": self.CHAT}, "hall", "k")
        self.assertEqual(code, 200)
        with open(os.path.join(self.maps, "hall.json")) as fh:
            self.assertIn("questions", json.load(fh)["groups"][0]["items"][0], "saved as written, the move applied on read")
        with self.fake_queue():
            got = self.get_map("hall")[1]
        paint = got["groups"][0]["items"][0]
        self.assertEqual((paint["owner"], "close" in paint, [q["id"] for q in paint["auto"]]), ("ai", False, ["q"]))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Your own pick: Matt", self.sent[0][1])

    def test_send_all_never_sends_an_ai_pick_on_an_item_the_reader_ticked(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        with self.fake_queue(fail_after=0):
            self.get_map("hall")
        self.assertEqual(self.check("hall", "paint", True)[0], 200)
        self.answer({"item": "nopick", "q": "q", "choice": ["Gloss"]}, name="hall")
        with self.fake_queue():
            self.assertEqual(self.send(name="hall")[0], 200)
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("Your own pick", self.sent[0][1])
        self.assertIn("Answer: Gloss", self.sent[0][1])

    def test_a_top_level_navigation_to_a_map_sends_nothing(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        nav = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}
        with self.fake_queue():
            self.assertEqual(self.call("/api/map?name=hall", headers=nav)[0], 200)
            self.assertEqual(self.sent, [], "another site can link to it, but opening it that way acts on nothing")
            self.get_map("hall")
        self.assertEqual(len(self.sent), 1, "the page's own fetch does")

    def test_a_peek_from_the_brain_fills_nothing_and_sends_nothing(self):
        """The brain fetches a chat's map ahead (peek=1) before anyone opened it: that starts no helper fill and
        sends no AI pick. Opening it does both."""
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint"]}, fh)
        self.put("hall", self.moved_map())
        work, proj = os.path.join(self.home, "work"), os.path.join(self.home, "projects", "-work")
        os.makedirs(work)
        os.makedirs(proj)
        with open(os.path.join(proj, self.CHAT + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "cwd": work}) + "\n")
        self.put("thin", self.thin_map())
        calls = []

        def run(args, **kw):
            calls.append(args)
            return mock.Mock(returncode=1, stdout="", stderr="")
        with self.fake_queue(), mock.patch.object(server, "FILL_ON", True), mock.patch.dict(server._cwds, clear=True), \
                mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            for name in ("hall", "thin"):
                self.assertEqual(self.call(f"/api/map?name={name}&peek=1")[0], 200)
            time.sleep(.3)
            self.assertEqual((self.sent, calls), ([], []), "a peek acts on nothing")
            self.get_map("hall")
            self.get_map("thin")
            for _ in range(100):
                if calls:
                    break
                time.sleep(.02)
        self.assertEqual(len(self.sent), 1, "opening it sends the AI's pick")
        self.assertTrue(calls, "and has its thin cards filled")

    def test_move_it_is_refused_when_the_kind_was_flagged_costly_after_it_was_proposed(self):
        self.put("runs", self.kinds_map(10, "run-dev-build"))
        for k in range(10):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="runs")
        self.assertEqual(server.cal_proposal()["kind"], "run-dev-build")
        self.put("runs2", self.kinds_map(1, "run-dev-build", costly=True))
        self.answer({"item": "i0", "q": "_close", "choice": ["Do it"]}, name="runs2")
        code, out = self.call("/api/proposal", {"kind": "run-dev-build", "choice": "Move it"})
        self.assertEqual(code, 409)
        self.assertIn("costly", out["error"])
        self.assertFalse(os.path.exists(os.path.join(self.data, "ai-kinds.json")), "nothing moved")
        self.assertIsNone(server.cal_proposal(), "and the proposal is closed")

    def test_only_the_assistant_and_its_own_agents_are_the_ai(self):
        for name in ("Claude", "the AI", "the assistant", "a subagent", "two subagents", "the agent", "a helper agent",
                     "helpers", "AI assistant"):
            self.assertEqual(server._who_owner(name), "ai", name)
        for name in ("the support agent", "a travel agent", "Sam's agent", "the estate agents", "Sam", "the ops team"):
            self.assertEqual(server._who_owner(name), "others", name)

    def test_a_reserved_id_is_never_a_question_id(self):
        opts = [{"label": "Yes", "cons": ["a"]}, {"label": "No", "cons": ["b"]}]
        got = server._map_questions([{"id": i, "question": "Go?", "options": opts} for i in ("_ctl", "_close", "_say", "_x", "ok")])
        self.assertEqual([q["id"] for q in got], ["ok"])

    def test_the_fill_cache_keeps_under_its_byte_cap_dropping_cards_off_the_map_first(self):
        entry = lambda at: {"sig": "s", "at": at, "fill": {"fact": "x" * 400, "cons": []}}
        saved = {f"gone{k}": {"q": entry(k)} for k in range(10)}
        saved.update({f"live{k}": {"q": entry(100 + k)} for k in range(10)})
        live = {(f"live{k}", "q") for k in range(10)} | {("new", "q")}
        size = lambda d: len(json.dumps(d, ensure_ascii=False).encode())
        with mock.patch.object(server, "FILL_MAX_BYTES", size(saved) // 2):
            out = server._fill_keep(saved, live, ("new", "q"), entry(200))
            self.assertLessEqual(size(out), server.FILL_MAX_BYTES)
        self.assertEqual(out["new"]["q"], entry(200), "the card just filled is kept whole")
        self.assertTrue(all(f"live{k}" in out for k in range(10)), "every card on the map keeps its place")
        gone = sorted(int(i[4:]) for i in out if i.startswith("gone"))
        self.assertEqual(gone, list(range(10 - len(gone), 10)), "the oldest cards off the map go first")
        with mock.patch.object(server, "FILL_MAX_BYTES", 2000):
            out = server._fill_keep(saved, live, ("new", "q"), entry(200))
        self.assertTrue(all(i.startswith("live") or i == "new" for i in out), "past every gone card")
        self.assertEqual(out["live0"]["q"], {"sig": "s", "at": 100, "skipped": True},
                         "the oldest live cards keep only a mark, so they are never filled again")
        # a skipped card is never refilled: the cap never brings back the refill loop
        self.put("thin", self.thin_map())
        todo = []
        with mock.patch.object(server, "FILL_ON", True):
            server.read_map("thin", todo)
            sig = next(t[2] for t in todo if t[0] == "b")
            with open(os.path.join(self.maps, "thin.fill.json"), "w") as fh:
                json.dump({"b": {"q": {"sig": sig, "at": 1, "skipped": True}}}, fh)
            todo = []
            server.read_map("thin", todo)
        self.assertEqual([t[0] for t in todo], ["a", "c"], "b, skipped, is never filled again; the others still are")

    def thin_map(self):
        opt = lambda label, cons=(): {"label": label, "gist": label + " it", "cons": list(cons)}
        q = lambda qid, opts, **kw: dict({"id": qid, "question": f"Question {qid}?", "options": opts}, **kw)
        return {"title": "Thin", "summary": "Cards to fill", "chat": self.CHAT, "groups": [{"id": "g", "title": "Needs you", "tone": "decide", "items": [
            {"id": "a", "title": "Pick a cache", "questions": [q("q", [opt("Redis", ["Another service"]), opt("Memory")], recommended=True)]},
            {"id": "b", "title": "Pick a queue", "questions": [q("q", [opt("Kafka"), opt("Files", ["Slow"])])]},
            {"id": "c", "title": "Pick a store", "questions": [q("q", [opt("Postgres")])]},
            {"id": "d", "title": "Full card", "questions": [q("q", [opt("Ship", ["Risk"]), opt("Hold off", ["Delay"])])]},
            {"id": "e", "title": "No way to hold", "questions": [q("q", [opt("Left", ["Far"]), opt("Right", ["Steep"])])]}]}]}

    def wait_fills(self):
        for _ in range(200):
            if not server._filling:
                return
            time.sleep(.02)
        self.fail("the helper never finished")

    def test_thin_cards_are_filled_by_the_learn_sandbox_two_at_a_time_and_kept_by_signature(self):
        work = os.path.join(self.home, "work")
        os.makedirs(work)
        proj = os.path.join(self.home, "projects", "-work")
        os.makedirs(proj)
        with open(os.path.join(proj, self.CHAT + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "cwd": work}) + "\n")
        self.put("thin", self.thin_map())
        calls, gate = [], threading.Event()
        answer = {"fact": "The cache must survive a restart.", "cons": [
            {"label": "Memory", "cons": ["Lost on restart", ""]}, {"label": "Redis", "cons": ["Not missing: ignored"]},
            {"label": "Invented", "cons": ["Not an option"]}, {"label": "Kafka", "cons": []}]}

        def run(args, **kw):
            calls.append((args, kw))
            gate.wait(5)
            return mock.Mock(returncode=0, stdout="Found:\n" + json.dumps(answer), stderr="")
        with mock.patch.object(server, "FILL_ON", True), mock.patch.dict(server._cwds, clear=True), \
                mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            try:
                got = self.get_map("thin")[1]
                qs = {it["id"]: it["questions"][0] for it in got["groups"][0]["items"]}
                for _ in range(100):
                    if len(calls) == 2:
                        break
                    time.sleep(.02)
                self.assertEqual(len(calls), 2, "at most two at once")
                self.assertEqual({k: (q.get("thin"), q.get("prep")) for k, q in qs.items()},
                                 {"a": (True, "preparing"), "b": (True, "preparing"), "c": (True, "preparing"),
                                  "d": (None, None), "e": (True, "ready")})
                self.assertEqual([o["label"] for o in qs["e"]["options"]], ["Left", "Right", "Hold / discuss first"],
                                 "a way to hold off is added at once, last, marked as the helper's; no model needed for that")
                self.assertTrue(qs["e"]["options"][-1]["added"])
                self.assertEqual(self.answer({"item": "a", "q": "q", "choice": ["Hold / discuss first"]}, name="thin")[0], 200,
                                 "a card being prepared can be answered as it is")
                args, kw = calls[0]
                self.assertEqual(args[args.index("--tools") + 1], "Read,Grep,Glob")
                self.assertEqual(args[args.index("--permission-mode") + 1], "dontAsk")
                self.assertIn("--restricted", args)
                self.assertNotIn("--allowedTools", args)
                perms = json.loads(args[args.index("--settings") + 1])["permissions"]
                self.assertTrue(perms["blockReadsOutsideWorkingDirectories"])
                self.assertEqual(perms["deny"], server.LEARN_DENY + [f"Read(/{os.path.dirname(server.ROOT)}/**)"], "the Learn more sandbox, exactly")
                self.assertEqual(kw["cwd"], work)
                with open(server.FILL_PROMPT_FILE, encoding="utf-8") as fh:
                    self.assertEqual(args[args.index("--system-prompt") + 1], fh.read())
                self.assertIn('<missing_cons>\n["Memory"]\n</missing_cons>', [c[1]["input"] for c in calls if "Pick a cache" in c[1]["input"]][0])
            finally:
                gate.set()
                self.wait_fills()
            self.get_map("thin")  # the third starts on the page's next look
            self.wait_fills()
            self.assertEqual(len(calls), 3)
            got = self.get_map("thin")[1]
            self.wait_fills()
            self.assertEqual(len(calls), 3, "a filled card isn't filled again")
            qa = got["groups"][0]["items"][0]["questions"][0]
            self.assertEqual(qa["prep"], "ready")
            self.assertEqual(qa["fact"], "The cache must survive a restart.")
            opts = {o["label"]: o for o in qa["options"]}
            self.assertEqual(opts["Memory"]["added_cons"], ["Lost on restart"])
            self.assertNotIn("added_cons", opts["Redis"], "an option with cons of its own gets none added")
            qb = got["groups"][0]["items"][1]["questions"][0]
            self.assertEqual(([o.get("added_cons") for o in qb["options"] if o["label"] == "Kafka"], qb["prep"]), ([None], "ready"),
                             "nothing found stays empty")
            # a refresh that rewords a card has it filled afresh; a failure is kept and not retried at once
            m = self.thin_map()
            m["groups"][0]["items"][0]["questions"][0]["question"] = "Which cache, now?"
            self.put("thin", m)
            answer = "no json here"
            self.get_map("thin")
            self.wait_fills()
            self.assertEqual(len(calls), 4)
            got = self.get_map("thin")[1]
            self.wait_fills()
            self.assertEqual((len(calls), got["groups"][0]["items"][0]["questions"][0]["prep"]), (4, "failed"))
            # the map the model is given to refresh never carries what a read added
            sent = []
            with mock.patch.object(server, "map_claude", side_effect=lambda p, i: (sent.append(i), (None, "failed"))[1]):
                server.write_json(os.path.join(self.data, "ai-kinds.json"), {"kinds": ["run-dev-build", "Bad Kind"]})
                server._make_map({"title": "Thin", "script": "Text", "created": 1, "session_id": self.CHAT}, "thin", "k",
                                 previous=server.read_map("thin"))
            prev = sent[0].split("<previous_map>")[1].split("</previous_map>")[0]
            self.assertNotIn("Hold / discuss first", prev)
            for k in ('"owner"', '"thin"', '"prep"', '"fact"', "added_cons"):
                self.assertNotIn(k, prev)
            self.assertIn('<ai_kinds>\n["run-dev-build"]\n</ai_kinds>', sent[0])
        with open(os.path.join(self.maps, "thin.fill.json")) as fh:
            self.assertEqual(sorted(json.load(fh)), ["a", "b", "c"])

    def test_a_map_with_more_thin_cards_than_ever_cached_fills_each_once(self):
        n = 45
        opt = lambda label: {"label": label, "gist": label + " it", "cons": []}
        items = [{"id": f"t{k}", "title": f"Pick {k}", "questions": [
            {"id": "q", "question": f"Which {k}?", "options": [opt("Left"), opt("Right"), opt("Hold off")]}]} for k in range(n)]
        self.put("many", {"title": "Many", "chat": self.CHAT, "groups": [{"id": "g", "title": "Needs you", "tone": "decide", "items": items}]})
        calls = []

        def run(args, **kw):
            calls.append(1)
            return mock.Mock(returncode=0, stdout=json.dumps({"fact": "", "cons": [{"label": "Left", "cons": ["Far"]}]}), stderr="")
        with mock.patch.object(server, "FILL_ON", True), mock.patch.object(server.subprocess, "run", side_effect=run), \
                contextlib.redirect_stderr(io.StringIO()):
            for _ in range(n * 2):
                got = self.get_map("many")[1]
                self.wait_fills()
                if all(it["questions"][0]["prep"] == "ready" for it in got["groups"][0]["items"]):
                    break
            for _ in range(5):  # looks after every card is ready start nothing
                self.get_map("many")
                self.wait_fills()
        self.assertEqual(len(calls), n, "each card is filled once, however many the map holds")
        with open(os.path.join(self.maps, "many.fill.json")) as fh:
            self.assertEqual(len(json.load(fh)), n)

    def test_the_helper_stays_off_when_turned_off(self):
        self.put("thin", self.thin_map())
        with mock.patch.object(server.subprocess, "run", side_effect=AssertionError("no model call")):
            got = self.get_map("thin")[1]
        q = got["groups"][0]["items"][0]["questions"][0]
        self.assertEqual((q["thin"], q.get("prep")), (True, None))


class MovedKindsOff(unittest.TestCase):
    """Moving kinds to the AI is off by default (REPLIES_AI_KINDS): with an ai-kinds.json present, nothing
    is moved, nothing is sent for the AI, no proposal is made and the map prompt carries no <ai_kinds>, while
    every answer is still recorded towards the agree rate."""
    CHAT, MAP = MapDecisions.CHAT, MapDecisions.MAP
    KEY = MapRoutes.KEY
    put, call, get_map = MapRoutes.put, MapRoutes.call, MapRoutes.get_map
    answer, fake_queue = MapDecisions.answer, MapDecisions.fake_queue
    moved_map, kinds_map = DecideNotApprove.moved_map, DecideNotApprove.kinds_map

    def setUp(self):
        MapDecisions.setUp(self)
        self.data = os.path.dirname(self.maps)
        self.assertFalse(server.AI_KINDS_ON, "off unless REPLIES_AI_KINDS=1")

    def test_an_ai_kinds_file_changes_nothing_while_it_is_off(self):
        self.put("hall", self.moved_map())
        self.put("runs", self.kinds_map(3, "run-dev-build"))
        with self.fake_queue():
            plain = {n: self.get_map(n)[1] for n in ("hall", "runs")}
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["pick-paint", "run-dev-build"]}, fh)
        for n in ("hall", "runs"):
            os.utime(os.path.join(self.maps, n + ".json"), (time.time() + 60,) * 2)  # written after the move
        with self.fake_queue():
            moved = {n: self.get_map(n)[1] for n in ("hall", "runs")}
            self.get_map("hall")
        self.assertEqual(moved, plain, "the same maps as with no kinds moved")
        self.assertEqual(self.sent, [], "nothing is sent for the AI")
        self.assertFalse(os.path.exists(os.path.join(self.maps, "hall.auto.json")))
        items = server._all_items(moved["hall"]["groups"])
        self.assertTrue(all("questions" in it and "auto" not in it for it in items), "every question is still asked")
        self.assertTrue(all(it["owner"] == "you" and "close" in it for it in server._all_items(moved["runs"]["groups"])))
        self.assertEqual(server.ai_kinds(), [])
        with mock.patch.object(server, "AI_KINDS_ON", True):  # the same file, switched on, does move them
            self.assertEqual(server.ai_kinds(), ["pick-paint", "run-dev-build"])

    def test_no_proposal_while_it_is_off_but_answers_are_still_recorded(self):
        self.put("runs", self.kinds_map(12, "run-dev-build"))
        for k in range(12):
            self.answer({"item": f"i{k}", "q": "_close", "choice": ["Do it"]}, name="runs")
        with open(os.path.join(self.data, "calibration.json")) as fh:
            recs = json.load(fh)["records"]
        self.assertEqual([(r["kind"], r["matched_lean"], r["unchanged"]) for r in recs], [("run-dev-build", True, True)] * 12)
        self.assertNotIn("proposal", self.get_map("runs")[1])
        self.assertIsNone(server.cal_proposal(time.time() + server.CAL_EVERY + 1))
        self.assertEqual(self.call("/api/proposal", {"kind": "run-dev-build", "choice": "Move it"})[0], 404)
        self.assertFalse(os.path.exists(os.path.join(self.data, "ai-kinds.json")), "nothing moved")
        with mock.patch.object(server, "AI_KINDS_ON", True):
            self.assertEqual(server.cal_proposal()["kind"], "run-dev-build", "the history is there when it is turned on")

    def test_the_map_prompt_has_no_ai_kinds_while_it_is_off_but_still_asks_for_kinds(self):
        with open(os.path.join(self.data, "ai-kinds.json"), "w") as fh:
            json.dump({"kinds": ["run-dev-build"]}, fh)
        sent = []
        with mock.patch.object(server, "map_claude", side_effect=lambda p, i: (sent.append((p, i)), (None, "failed"))[1]):
            server._make_map({"title": "T", "script": "Text", "created": 1, "session_id": self.CHAT}, "t", "k")
        prompt, given = sent[0]
        self.assertNotIn("<ai_kinds>", given)
        self.assertIn('"kind"', prompt)
        self.assertIn('"costly"', prompt)


class MakeMap(unittest.TestCase):
    """Make map (POST /api/map/make) through the real handler on a real socket: a reply becomes
    maps/r-<entry id>.json. Only the model call is replaced, at the subprocess boundary."""
    SID = "0a0a0a0a-1111-2222-3333-444455556666"
    OTHER = "9" * 8 + "-1111-2222-3333-444455556666"
    RID = "20990101-120000-abcdef"
    QID = "20990101-120030-fedcba"
    MODEL = "claude-test-model"
    T = 4_070_000_000.0  # 2098-12-22, the reply's time; the transcript's records are around it
    REPLY = ("The garden shed is framed. The roof is still open: felt is cheaper, metal lasts longer, "
             "and I recommend felt. Order the screws before Friday.")
    MODEL_MAP = {"title": "Shed: what's left", "summary": "The frame is up; the roof and screws are left.",
                 "chat": OTHER, "extra": "dropped", "groups": [
                     {"id": "now", "title": "Do now", "tone": "go", "items": [
                         {"id": "screws", "title": "Order the screws", "action": "Order them before Friday",
                          "links": [{"label": "Bad", "url": "javascript:alert(1)"}], "after": ["nowhere"], "colour": "dropped"}]},
                     {"id": "decide", "title": "Decide", "tone": "decide", "items": [
                         {"id": "roof", "title": "Pick the roof", "action": "Choose felt or metal", "questions": [
                             {"id": "q1", "header": "Roof?", "question": "Which roof?", "options": [
                                 {"label": "Felt", "recommended": True, "pros": ["Cheaper"]}, {"label": "Metal", "pros": ["Lasts longer"]},
                                 {"label": "Slate"}, {"label": "Tile"}, {"label": "Fifth"}]}]}]}]}
    KEY, MAP = MapRoutes.KEY, MapRoutes.MAP
    put, call, get_map = MapRoutes.put, MapRoutes.call, MapRoutes.get_map

    def setUp(self):
        MapRoutes.setUp(self)
        os.remove(os.path.join(self.maps, "garden.json"))
        self.root = os.path.join(self.home, "data", "r")
        os.makedirs(self.root)
        projects = os.path.join(self.home, "projects")
        for p in (mock.patch.object(server, "ROOT", self.root),
                  mock.patch.object(server, "SESSIONS", os.path.join(self.home, "sessions")),
                  mock.patch.object(server, "PROJECTS", projects),
                  mock.patch.dict(os.environ, {"REPLIES_MODEL": self.MODEL})):
            p.start()
            self.addCleanup(p.stop)
        self.entry(self.RID)
        os.makedirs(os.path.join(projects, "-shed"))
        at = lambda dt: __import__("datetime").datetime.fromtimestamp(self.T + dt, __import__("datetime").timezone.utc).isoformat()
        rec = lambda kind, dt, content: json.dumps({"type": kind, "timestamp": at(dt), "message": {"role": kind, "content": content}})
        with open(os.path.join(projects, "-shed", self.SID + ".jsonl"), "w") as fh:
            fh.write("\n".join([
                rec("user", -300, "build the shed"),
                rec("assistant", -290, [{"type": "text", "text": "An earlier reply about the foundations."}]),
                rec("user", -200, "now the frame"),
                rec("assistant", -100, [{"type": "text", "text": "Framing it now."},
                                        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "true"}}]),
                rec("user", -99, [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]),
                rec("assistant", -5, [{"type": "text", "text": self.REPLY}]),
                rec("user", 60, "a later message that isn't part of the reply")]) + "\n")
        self.calls, self.out = [], "```json\n" + json.dumps(self.MODEL_MAP) + "\n```"
        self.gate = None

    def entry(self, rid, **kw):
        e = dict({"id": rid, "kind": "reply", "created": self.T, "status": "ready", "audio": rid + ".mp3",
                  "session": self.SID[:8], "session_id": self.SID, "title": "Shed frame done",
                  "script": "The shed is framed. Pick a roof and order the screws.",
                  "brief": {"tldr": "Frame up; roof and screws left.", "blocks": [
                      {"kind": "todo", "title": "Outstanding", "items": ["Order the screws — before Friday"]}]}}, **kw)
        server.write_json(os.path.join(self.root, rid + ".json"), e)

    def fake_run(self, args, **kw):
        """The headless claude call: record it, optionally wait to be let go, answer with self.out."""
        self.calls.append((args, kw))
        if self.gate:
            self.gate[0].set()
            self.gate[1].wait(5)
        if isinstance(self.out, BaseException):
            raise self.out
        return mock.Mock(returncode=0, stdout=self.out, stderr="")

    def make(self, body=None, headers=None, raw=None):
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            return self.call("/api/map/make", {"entry": self.RID} if body is None and raw is None else body, headers, raw)

    def saved(self, name="r-" + RID):
        with open(os.path.join(self.maps, name + ".json")) as fh:
            return json.load(fh)

    def test_a_reply_becomes_a_saved_map_made_by_the_rewrite_model(self):
        qs = {"id": self.QID, "kind": "questions", "created": self.T + 30, "session": self.SID[:8], "session_id": self.SID,
              "tool_use_id": "toolu_01Shed", "questions": [{"header": "Paint", "question": "Which paint colour?",
                                                          "options": [{"label": "Green", "description": "Blends in"}, {"label": "Grey"}]}]}
        server.write_json(os.path.join(self.root, self.QID + ".json"), qs)
        code, out = self.make()
        self.assertEqual((code, out["name"], out["made"]), (200, "r-" + self.RID, True))
        self.assertRegex(out["name"], "^" + server.MAP_NAME.pattern + "$")
        (args, kw), = self.calls
        self.assertEqual(args[0], server.CLAUDE)
        self.assertEqual(args[args.index("--model") + 1], self.MODEL)
        with open(server.MAP_PROMPT_FILE, encoding="utf-8") as fh:
            self.assertEqual(args[args.index("--system-prompt") + 1], fh.read())
        self.assertIn("--tools", args)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(kw["env"]["REPLY_AUDIO_CHILD"], "1", "the reply hook must not voice this run")
        sent = kw["input"]
        self.assertIn(self.REPLY, sent, "the reply as written, from its transcript")
        for other in ("earlier reply", "Framing it now", "later message"):
            self.assertNotIn(other, sent)
        self.assertIn("Order the screws — before Friday", sent)  # the brief
        self.assertIn("Which paint colour?", sent)  # its open question
        self.assertIn("Blends in", sent)
        m = self.saved()
        self.assertEqual(m["chat"], self.SID)
        self.assertEqual(m["title"], "Shed: what's left")
        self.assertEqual(sorted(os.listdir(self.maps)), ["r-" + self.RID + ".json"], "saved once, no temp files")
        code, got = self.get_map("r-" + self.RID)
        self.assertEqual(code, 200)
        self.assertEqual([it["id"] for g in got["groups"] for it in g["items"]], ["screws", "roof"])
        self.assertEqual(self.call("/api/entries")[1]["entries"][-1].get("map"), {"name": "r-" + self.RID, "closed": 0, "items": 2})

    def test_the_answer_goes_through_the_map_sanitizer(self):
        self.assertEqual(self.make()[0], 200)
        m = self.saved()
        self.assertEqual(m, server.clean_map(dict(self.MODEL_MAP, chat=self.SID, updated=m["updated"])))
        self.assertNotIn("extra", m)
        screws = m["groups"][0]["items"][0]
        self.assertEqual((screws["links"], screws["after"]), ([], []))
        self.assertNotIn("colour", screws)
        (q,) = m["groups"][1]["items"][0]["questions"]
        self.assertEqual([o["label"] for o in q["options"]], ["Felt", "Metal", "Slate", "Tile"])

    def test_what_the_reply_says_is_finished_is_ticked_and_a_refresh_is_told_what_is_closed(self):
        said = json.loads(json.dumps(self.MODEL_MAP))
        said["groups"][0]["items"][0]["done"] = True
        said["groups"][1]["items"][0]["inside"] = {"groups": [{"id": "p", "title": "Parts", "items": [
            {"id": "felt", "title": "Felt roll", "done": True}, {"id": "nails", "title": "Nails", "done": "yes"}]}]}
        self.out = json.dumps(said)
        self.assertEqual(self.make()[0], 200)
        name = "r-" + self.RID
        self.assertEqual(self.get_map(name)[1]["checked"], ["felt", "screws"], "ticked as if by hand, on any layer")
        self.assertTrue(all("done" not in it for it in server._all_items(self.saved()["groups"])), "the flag isn't kept in the map")
        self.assertEqual(self.call("/api/map/check", {"name": name, "id": "screws", "done": False})[0], 200)
        self.assertEqual(self.call("/api/map/answer", {"name": name, "item": "roof", "q": "q1", "choice": ["Felt"]})[0], 200)
        for it in server._all_items(said["groups"]):
            it.pop("done", None)  # the next reply says nothing is finished
        self.out = json.dumps(said)
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            code, _ = server._make_map(server.load(os.path.join(self.root, self.RID + ".json")), name, "refresh",
                                       previous=server.read_map(name))
        self.assertEqual(code, 200)
        sent = self.calls[-1][1]["input"]
        prev = json.loads(sent[sent.index("<previous_map>") + len("<previous_map>"):sent.index("</previous_map>")])
        self.assertEqual({it["id"]: it.get("done") for it in server._all_items(prev["groups"])},
                         {"screws": None, "roof": None, "felt": True, "nails": None},
                         "ticks go to the model; an item closed only by its answers doesn't")
        self.assertEqual(self.get_map(name)[1]["checked"], ["felt"], "a tick taken back stays off")
        self.assertEqual(self.call("/api/map/answer", {"name": name, "item": "roof", "q": "q1", "clear": True})[0], 200)
        m = server.read_map(name)
        self.assertNotIn("roof", server.map_closed(m, server._map_checks(name), server._map_answers(name, m)),
                         "clearing the answer still opens it again after a refresh")

    def test_bad_json_or_an_empty_map_is_refused_and_nothing_is_saved(self):
        for out in ("Sorry, I can't make a map of that.", "{not json}", "[1, 2]", json.dumps({"title": "No groups"}),
                    json.dumps({"title": "Empty", "groups": [{"id": "g", "title": "G", "items": []}]}), "", "{" * 50_000):
            self.out = out
            code, got = self.make()
            self.assertEqual(code, 502, out[:40])
            self.assertIn("Nothing was saved", got["error"])
        self.assertEqual(os.listdir(self.maps), [])

    def test_a_failed_or_slow_model_call_saves_nothing(self):
        self.out = subprocess.TimeoutExpired("claude", server.MAP_TIMEOUT)
        self.assertEqual(self.make(), (504, {"error": "Making the map took too long. Nothing was saved."}))
        self.out = OSError("no claude")
        self.assertEqual(self.make()[0], 502)
        with mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="{}", stderr="auth")):
            self.assertEqual(self.call("/api/map/make", {"entry": self.RID})[0], 502)
        self.assertEqual(os.listdir(self.maps), [])

    def test_the_chat_comes_from_the_reply_never_from_the_request_or_the_model(self):
        code, _ = self.make({"entry": self.RID, "chat": self.OTHER, "name": "garden"})
        self.assertEqual(code, 200)
        self.assertEqual(self.saved()["chat"], self.SID)
        self.assertNotIn(self.OTHER, json.dumps(self.saved()))
        # an older entry with only the short session id: the full id comes from its transcript
        old = "20990101-130000-123456"
        self.entry(old, session_id=None)
        self.assertEqual(self.make({"entry": old})[0], 200)
        self.assertEqual(self.saved("r-" + old)["chat"], self.SID)
        # a reply whose chat can't be found makes a map with no chat: its answers stay queued
        lost = "20990101-140000-654321"
        self.entry(lost, session_id=None, session="deadbeef")
        self.assertEqual(self.make({"entry": lost})[0], 200)
        self.assertEqual(self.saved("r-" + lost)["chat"], "")
        self.assertEqual(sum(self.OTHER in json.dumps(a) for a, _ in self.calls), 0, "the request's chat never reaches the model")

    def test_only_a_finished_reply_by_its_id_can_be_mapped(self):
        self.entry("20990101-150000-aaaaaa", status="rendering", script=None)
        server.write_json(os.path.join(self.root, self.QID + ".json"), {"id": self.QID, "kind": "questions", "created": self.T})
        for body, code in (({"entry": "../r/" + self.RID}, 400), ({"entry": self.RID + ".json"}, 400), ({"entry": 7}, 400),
                           ({}, 400), ({"entry": "20990101-000000-000000"}, 404), ({"entry": self.QID}, 404),
                           ({"entry": "20990101-150000-aaaaaa"}, 409), ({"entry": self.RID, "remake": "yes"}, 400)):
            self.assertEqual(self.make(body)[0], code, body)
        self.assertEqual(self.make(["not", "an", "object"])[0], 400)
        self.assertEqual(self.calls, [])

    def test_the_key_the_page_header_and_the_body_cap_are_enforced(self):
        with mock.patch.object(server, "REQUIRE_KEY", True):
            self.assertEqual(self.make()[0], 401)
            self.assertEqual(self.make(headers={"X-Replies-Key": "x" * 43})[0], 401)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.make(headers={"X-Replies-Key": self.KEY})[0], 200)
        os.remove(os.path.join(self.maps, "r-" + self.RID + ".json"))
        self.assertEqual(self.make(headers={"X-Replies": "0"})[0], 403)
        self.assertEqual(self.make(headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.make(raw=b"{" + b" " * server.MAX_JSON_BODY + b"}")[0], 413)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(os.listdir(self.maps), [])

    def test_a_second_make_while_one_runs_is_refused_and_a_made_map_is_reused(self):
        entered, release = threading.Event(), threading.Event()
        self.gate = (entered, release)
        first = {}
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            t = threading.Thread(target=lambda: first.update(r=self.call("/api/map/make", {"entry": self.RID})))
            t.start()
            self.assertTrue(entered.wait(5))
            self.gate = None
            code, out = self.call("/api/map/make", {"entry": self.RID, "remake": True})
            self.assertEqual((code, out["error"]), (409, "A map of this reply is already being made."))
            other = "20990101-160000-bbbbbb"
            self.entry(other)
            self.assertEqual(self.call("/api/map/make", {"entry": other})[0], 200, "another reply isn't held up")
            release.set()
            t.join(5)
        self.assertEqual(first["r"][0], 200)
        self.assertEqual(len(self.calls), 2)
        # made already: a plain make returns it without asking the model again; Remake asks again
        self.assertEqual(self.make(), (200, {"name": "r-" + self.RID, "made": False}))
        self.assertEqual(len(self.calls), 2)
        self.out = json.dumps({"title": "Again", "groups": [{"id": "g", "items": [{"id": "a", "title": "A"}]}]})
        self.assertEqual(self.make({"entry": self.RID, "remake": True})[0], 200)
        self.assertEqual((len(self.calls), self.saved()["title"]), (3, "Again"))

    def test_an_untick_during_a_refresh_stays_and_a_remake_waits_for_the_refresh(self):
        said = json.loads(json.dumps(self.MODEL_MAP))
        said["groups"][0]["items"][0]["done"] = True  # every reply says the screws are done
        self.out = json.dumps(said)
        self.assertEqual(self.make()[0], 200)
        name = "r-" + self.RID
        self.assertEqual(self.get_map(name)[1]["checked"], ["screws"])
        entered, release = threading.Event(), threading.Event()
        self.gate, got = (entered, release), {}
        e = server.load(os.path.join(self.root, self.RID + ".json"))
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            t = threading.Thread(target=lambda: got.update(r=server._make_map(e, name, "chat:" + self.SID, previous=server.read_map(name))))
            t.start()
            self.assertTrue(entered.wait(5))
            self.gate = None
            # while the refresh's model runs: the screws are unticked by hand, and a Remake of the same map is refused
            self.assertEqual(self.call("/api/map/check", {"name": name, "id": "screws", "done": False})[0], 200)
            code, out = self.call("/api/map/make", {"entry": self.RID, "remake": True})
            self.assertEqual(code, 409, "one map file is made by one make at a time, Remake or refresh")
            release.set()
            t.join(5)
        self.assertEqual(got["r"][0], 200)
        self.assertEqual(self.get_map(name)[1]["checked"], [], "the untick made while the model ran wins")

    def test_at_most_two_makes_run_at_once(self):

        entered, release = threading.Event(), threading.Event()
        self.gate = (entered, release)
        results = []
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            threads = []
            for i in range(server.MAP_MAKE_MAX):
                rid = f"20990101-17000{i}-cccccc"
                self.entry(rid)
                entered.clear()
                threads.append(threading.Thread(target=lambda rid=rid: results.append(self.call("/api/map/make", {"entry": rid})[0])))
                threads[-1].start()
                self.assertTrue(entered.wait(5))
            self.assertEqual(self.call("/api/map/make", {"entry": self.RID})[0], 429)
            release.set()
            for t in threads:
                t.join(5)
        self.assertEqual(results, [200] * server.MAP_MAKE_MAX)


class MapThisChat(unittest.TestCase):
    """/replies:map-latest (POST /api/map/chat) through the real handler on a real socket: a chat's whole
    history becomes its one map, refreshed in place on the next run. Only the model call is replaced, at
    the subprocess boundary. The chat and its replies are made up (MakeMap's shed)."""
    SID, OTHER, RID, QID, T, MODEL, REPLY, MODEL_MAP, KEY, MAP = (
        MakeMap.SID, MakeMap.OTHER, MakeMap.RID, MakeMap.QID, MakeMap.T, MakeMap.MODEL, MakeMap.REPLY,
        MakeMap.MODEL_MAP, MakeMap.KEY, MakeMap.MAP)
    NAME = "chat-" + SID[:8]
    put, call, get_map = MapRoutes.put, MapRoutes.call, MapRoutes.get_map
    entry, fake_run, saved = MakeMap.entry, MakeMap.fake_run, MakeMap.saved

    def setUp(self):
        MakeMap.setUp(self)
        self.transcript = os.path.join(self.home, "projects", "-shed", self.SID + ".jsonl")
        at = lambda dt: __import__("datetime").datetime.fromtimestamp(self.T + dt, __import__("datetime").timezone.utc).isoformat()
        with open(self.transcript, "a") as fh:  # what a person wouldn't read in the chat view never reaches the model
            for rec in ({"type": "user", "timestamp": at(70), "isMeta": True, "message": {"role": "user", "content": "injected skill text"}},
                        {"type": "assistant", "timestamp": at(71), "isSidechain": True,
                         "message": {"role": "assistant", "content": [{"type": "text", "text": "a subagent's work"}]}},
                        {"type": "assistant", "timestamp": at(72), "message": {"role": "assistant", "content": [
                            {"type": "thinking", "thinking": "private reasoning"},
                            {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "cat shed-plans.txt"}}]}},
                        {"type": "user", "timestamp": at(73), "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": "t2", "content": "the tool's own output"}]}},
                        {"type": "assistant", "timestamp": at(80), "message": {"role": "assistant", "content": [
                            {"type": "text", "text": "The door is hung; the roof is still open."}]}}):
                fh.write(json.dumps(rec) + "\n")
        qs = {"id": self.QID, "kind": "questions", "created": self.T + 30, "session": self.SID[:8], "session_id": self.SID,
              "tool_use_id": "toolu_01Shed", "questions": [{"header": "Paint", "question": "Which paint colour?",
                                                          "options": [{"label": "Green"}, {"label": "Grey"}]}]}
        server.write_json(os.path.join(self.root, self.QID + ".json"), qs)

    def map_chat(self, chat=None, headers=None, raw=None, body=None):
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            return self.call("/api/map/chat", body if body is not None else {"chat": chat or self.SID}, headers, raw)

    def sent(self, k=-1):
        return self.calls[k][1]["input"]

    def test_a_chat_becomes_its_one_map_from_its_whole_history(self):
        code, out = self.map_chat()
        self.assertEqual((code, out["name"], out["made"]), (200, self.NAME, True))
        (args, kw), = self.calls
        self.assertEqual(args[args.index("--model") + 1], self.MODEL)
        with open(server.MAP_PROMPT_FILE, encoding="utf-8") as fh:
            self.assertEqual(args[args.index("--system-prompt") + 1], fh.read(), "the same prompt as Make map")
        self.assertEqual(args[args.index("--tools") + 1], "")
        sent = kw["input"]
        self.assertTrue(sent.startswith("<chat>\n") and sent.endswith("</chat>"), sent[:40])
        history = sent[sent.index("<history>"):sent.index("</history>")]
        said = ["User: build the shed", "Assistant: An earlier reply about the foundations.", "User: now the frame",
                "Assistant: Framing it now.", "  [Bash] true", "Assistant: " + self.REPLY,
                "User: a later message that isn't part of the reply", "  [Bash] cat shed-plans.txt",
                "Assistant: The door is hung; the roof is still open."]
        self.assertEqual([x for x in history.split("\n")[1:] if x], said, "every message and tool call, oldest first")
        for hidden in ("injected skill text", "a subagent's work", "private reasoning", "the tool's own output"):
            self.assertNotIn(hidden, sent)
        self.assertIn("Which paint colour?", sent[sent.index("<questions>"):], "the latest reply's open question")
        self.assertNotIn("<previous_map>", sent)
        m = self.saved(self.NAME)
        self.assertEqual((m["chat"], m["auto"], m["title"]), (self.SID, False, "Shed: what's left"))
        self.assertEqual(sorted(os.listdir(self.maps)), [self.NAME + ".json"], "saved once, no temp files")
        self.assertEqual(self.get_map(self.NAME)[0], 200)

    def test_a_second_run_refreshes_the_same_map_and_keeps_ticks_and_answers(self):
        self.assertEqual(self.map_chat()[0], 200)
        self.assertEqual(self.call("/api/map/check", {"name": self.NAME, "id": "screws", "done": True})[0], 200)
        self.assertEqual(self.call("/api/map/answer", {"name": self.NAME, "item": "roof", "q": "q1", "choice": ["Felt"]})[0], 200)
        code, out = self.map_chat()
        self.assertEqual((code, out["name"]), (200, self.NAME))
        sent = self.sent()
        prev = json.loads(sent[sent.index("<previous_map>") + len("<previous_map>"):sent.index("</previous_map>")])
        self.assertEqual({it["id"]: it.get("done") for it in server._all_items(prev["groups"])}, {"screws": True, "roof": None})
        got = self.get_map(self.NAME)[1]
        self.assertEqual(got["checked"], ["screws"])
        self.assertEqual([(a["item"], a["choice"]) for a in got["answers"]], [("roof", ["Felt"])])
        self.assertEqual(sorted(f for f in os.listdir(self.maps) if f.endswith(".json") and "." not in f[:-5]), [self.NAME + ".json"])

    def test_the_map_its_replies_already_refresh_is_the_one_refreshed(self):
        # an auto map stays the chat's map, and stays marked auto
        self.put(self.NAME, dict(self.MAP, chat=self.SID, auto=True))
        self.assertEqual(self.map_chat()[1]["name"], self.NAME)
        self.assertIn("Garden plan", self.sent()[self.sent().index("<previous_map>"):])
        self.assertTrue(self.saved(self.NAME)["auto"])
        # without one, the newest map made from one of its replies is refreshed in place, not a second map
        os.remove(os.path.join(self.maps, self.NAME + ".json"))
        self.put("r-" + self.RID, dict(self.MAP, chat=self.SID))
        self.assertEqual(self.map_chat()[1]["name"], "r-" + self.RID)
        self.assertFalse(os.path.exists(os.path.join(self.maps, self.NAME + ".json")))
        self.assertEqual(self.saved("r-" + self.RID)["chat"], self.SID)

    def test_a_long_chat_keeps_its_first_and_newest_messages_and_drops_old_tool_calls_first(self):
        at = lambda k: __import__("datetime").datetime.fromtimestamp(self.T + 100 + k, __import__("datetime").timezone.utc).isoformat()
        with open(self.transcript, "a") as fh:
            for k in range(30):
                fh.write(json.dumps({"type": "assistant", "timestamp": at(k), "message": {"role": "assistant", "content": [
                    {"type": "text", "text": f"step {k} " + "w" * (5000 if k == 29 else 990)},
                    {"type": "tool_use", "id": f"s{k}", "name": "Edit", "input": {"file_path": "shed/" + "p" * 100 + f"/part{k}.txt"}}]}}) + "\n")
            fh.write(json.dumps({"type": "assistant", "timestamp": at(99), "message": {"role": "assistant", "content": [
                {"type": "text", "text": "Final status: " + "z" * 9000}]}}) + "\n")
        edit = lambda k: "  [Edit] shed/" + "p" * 100 + f"/part{k}.txt"
        whole = server.chat_history(self.SID).split("\n")
        self.assertIn(edit(0), whole, "under the limit nothing is left out")
        step29 = next(x for x in whole if x.startswith("Assistant: step 29 "))
        self.assertEqual(step29, "Assistant: step 29 " + "w" * (server.MAP_HISTORY_ITEM_CHARS - 8) + " […]", "one message's share")
        self.assertEqual(whole[-1], "Assistant: Final status: " + "z" * 9000, "the chat's last reply whole")
        size = len("\n".join(whole))
        # a little over: the oldest tool calls go, every message stays
        with mock.patch.object(server, "MAP_HISTORY_CHARS", size - 1000):
            history = server.chat_history(self.SID)
        lines = history.split("\n")
        self.assertLessEqual(len(history), size - 1000 + 100, "only the gap markers go over")
        self.assertNotIn("  [Bash] true", lines)
        self.assertNotIn(edit(0), lines)
        self.assertIn(edit(29), lines, "the newest tool calls stay")
        self.assertEqual([x for x in lines if not x.startswith(("  [", "["))], [x for x in whole if not x.startswith("  [")])
        # far over: every tool call goes, then the oldest messages, but never the first
        with mock.patch.object(server, "MAP_HISTORY_CHARS", size // 2):
            lines = server.chat_history(self.SID).split("\n")
        self.assertEqual(lines[0], "User: build the shed", "the first message stays")
        self.assertTrue(re.fullmatch(r"\[\d+ left out\]", lines[1]), lines[1][:40])
        self.assertFalse(any(x.startswith("  [") for x in lines))
        self.assertNotIn("Assistant: An earlier reply about the foundations.", lines)
        self.assertEqual(lines[-3:], [step29, "[1 left out]", whole[-1]], "the newest messages stay; its tool call doesn't")

    def test_only_a_real_chat_with_messages_can_be_mapped(self):
        for chat, code in ((self.SID[:8], 400), ("../" + self.SID[3:], 400), (self.SID.upper(), 400), (7, 400), (None, 400),
                           (self.OTHER, 404)):
            self.assertEqual(self.map_chat(body={"chat": chat})[0], code, chat)
        self.assertEqual(self.map_chat(body={})[0], 400)
        empty = "0b0b0b0b-1111-2222-3333-444455556666"
        with open(os.path.join(self.home, "projects", "-shed", empty + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "user", "isMeta": True, "message": {"role": "user", "content": "only injected"}}) + "\n")
        self.assertEqual(self.map_chat(empty), (404, {"error": "That chat has no messages to map yet."}))
        self.assertEqual(self.calls, [])
        self.assertEqual(os.listdir(self.maps), [])

    def test_a_failed_model_call_or_a_bad_answer_saves_nothing(self):
        self.out = subprocess.TimeoutExpired("claude", server.MAP_TIMEOUT)
        self.assertEqual(self.map_chat(), (504, {"error": "Making the map took too long. Nothing was saved."}))
        self.out = "Sorry, no map."
        self.assertEqual(self.map_chat()[0], 502)
        self.assertEqual(os.listdir(self.maps), [])

    def test_one_make_per_chat_at_a_time_whether_by_hand_or_by_its_replies(self):
        entered, release = threading.Event(), threading.Event()
        self.gate, first = (entered, release), {}
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):
            t = threading.Thread(target=lambda: first.update(r=self.call("/api/map/chat", {"chat": self.SID})))
            t.start()
            self.assertTrue(entered.wait(5))
            self.gate = None
            self.assertEqual(self.call("/api/map/chat", {"chat": self.SID}), (409, {"error": "This chat's map is already being made."}))
            e = server.load(os.path.join(self.root, self.RID + ".json"))
            self.assertEqual(server._make_map(e, self.NAME, "chat:" + self.SID)[0], 409, "an auto refresh waits for it")
            release.set()
            t.join(5)
        self.assertEqual(first["r"][0], 200)
        self.assertEqual(len(self.calls), 1)

    def test_the_route_keeps_the_map_protections(self):
        with mock.patch.object(server, "REQUIRE_KEY", True):
            self.assertEqual(self.map_chat()[0], 401)
            self.assertEqual(self.map_chat(headers={"X-Replies-Key": "x" * 43})[0], 401)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.map_chat(headers={"X-Replies-Key": self.KEY})[0], 200)
        os.remove(os.path.join(self.maps, self.NAME + ".json"))
        self.assertEqual(self.map_chat(headers={"X-Replies": "0"})[0], 403)
        self.assertEqual(self.map_chat(headers={"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(self.map_chat(headers={"Host": "evil.example"})[0], 403)
        self.assertEqual(self.map_chat(raw=b"{" + b" " * server.MAX_JSON_BODY + b"}")[0], 413)
        self.assertEqual(self.map_chat(body=[self.SID])[0], 400)
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run):  # a GET is not a make
            self.assertEqual(self.call("/api/map/chat?chat=" + self.SID)[0], 404)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(os.listdir(self.maps), [])
        # the map's chat is the one asked for, never the model's or anything else in the body
        self.assertEqual(self.map_chat(body={"chat": self.SID, "name": "garden", "entry": self.RID})[1]["name"], self.NAME)
        self.assertEqual(self.saved(self.NAME)["chat"], self.SID)
        self.assertNotIn(self.OTHER, json.dumps(self.saved(self.NAME)))
        # and over the tailnet listener, only this tailnet's owner on this machine's name
        tailnet = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=tailnet.serve_forever, daemon=True).start()
        self.addCleanup(tailnet.server_close)
        self.addCleanup(tailnet.shutdown)
        base, self.base = self.base, f"http://127.0.0.1:{tailnet.server_address[1]}"
        with mock.patch.object(server.Handler, "tailnet_port", tailnet.server_address[1]), \
                mock.patch.object(server, "tailnet_identity", return_value=("mac.example.ts.net", "owner@example.com")):
            for h in ({"Host": "mac.example.ts.net", "Tailscale-User-Login": "someone@example.com"},
                      {"Host": "localhost", "Tailscale-User-Login": "owner@example.com"}):
                self.assertEqual(self.map_chat(headers=h)[0], 403, h)
            self.assertEqual(self.map_chat(headers={"Host": "mac.example.ts.net", "Tailscale-User-Login": "owner@example.com"})[0], 200)
        self.base = base
        self.assertEqual(len(self.calls), 3)


class AutoMaps(unittest.TestCase):
    """Auto maps: the rule (auto_map_rule), and the watcher (AutoMapper) that applies it to new replies
    and makes or refreshes a chat's map through the same path as Make map. Replies are made up."""
    SID = "0a0a0a0a-1111-2222-3333-444455556666"
    T = 4_070_000_000.0

    # ---- the rule, at its boundaries ----
    TWO = ("Here is where the garden jobs stand after today's work in the yard and the shed.\n"
           "- #12 Fence posts: in review\n- #14 Gate latch: pending\n- #15 Compost bins: merged\n")
    THREE = TWO + "- The paint order is waiting on the shop.\n"

    def test_three_open_tracked_items_qualify_and_two_do_not(self):
        self.assertEqual(server.auto_map_rule(self.TWO, []), ("", 2), "a merged item isn't open")
        self.assertEqual(server.auto_map_rule(self.THREE, []), ("3 open decisions or tracked items", 3))

    def test_question_cards_count_as_decisions(self):
        q = [{"question": "Which paint?"}, {"question": "Which day?"}]
        self.assertEqual(server.auto_map_rule(self.TWO, q[:1])[0], "3 open decisions or tracked items")
        self.assertEqual(server.auto_map_rule("Two quick questions for you before I carry on with the shed roof work.", q), ("", 2))

    def test_two_items_linked_by_a_dependency_qualify_and_unlinked_ones_do_not(self):
        base = ("Both are on the list for this week, and nothing else is outstanding on the garden. The weather "
                "looks dry until Thursday, so the outside jobs come first.\n")
        self.assertEqual(server.auto_map_rule(base + "Merge #21 first, then #22 can go in.\n", []),
                         ("2 items linked by dependencies", 2))
        self.assertEqual(server.auto_map_rule(base + "- GARD-7 ships after GARD-6.\n", []), ("2 items linked by dependencies", 2))
        self.assertEqual(server.auto_map_rule(base + "#21 is done. #22 is done too.\n", [])[0], "", "named, not linked")
        self.assertEqual(server.auto_map_rule(base + "Run the tests, then push #21.\n", [])[0], "", "one item isn't a link")

    def test_short_answers_single_questions_and_explanations_never_qualify(self):
        self.assertEqual(server.auto_map_rule("Done: #1 blocked, #2 blocked, #3 blocked.", [])[0], "", "a short answer")
        self.assertEqual(server.auto_map_rule("Should I paint the shed green or grey? " * 5, [{"question": "Colour?"}])[0], "")
        explain = ("The gate sticks because the hinge post has moved. Wood swells after rain, so the latch no longer "
                   "lines up. Planing the edge fixes it for a season; resetting the post fixes it for good. ") * 3
        self.assertEqual(server.auto_map_rule(explain, [])[0], "")

    def test_prose_standards_and_finished_items_never_count(self):
        intro = ("A long note about the work, written as plain sentences rather than a list of things to do. "
                 "It mentions problems in passing but asks nothing.\n")
        prose = intro + "The old build was blocked by a lock file.\nThe import was blocked twice.\nNothing is blocked now.\n"
        self.assertEqual(server.auto_map_rule(prose, []), ("", 0), "blocked in prose isn't a tracked item")
        names = intro + "Decode as UTF-8, then hash with SHA-256.\nUse ISO-8601 after HTTP-2 is on.\n"
        self.assertEqual(server.auto_map_rule(names, []), ("", 0), "standards aren't tickets")
        merged = intro + "- PR #1 merged, no open comments\n- PR #2 merged, no open comments\n- PR #3 closed, not blocked\n"
        self.assertEqual(server.auto_map_rule(merged, []), ("", 0), "finished items and negated statuses don't count")
        opened = intro + "- PR #1 not started\n- PR #2 not yet merged\n- Ticket GARD-9 waiting on the supplier\n"
        self.assertEqual(server.auto_map_rule(opened, [])[0], "3 open decisions or tracked items")
        for line in ("- #11 merged, then #12 merged", "Merged #11, then #12. Both deployed.",
                     "ABC-7 was closed after ABC-6 shipped.", "#12 no longer depends on #11."):
            self.assertEqual(server.auto_map_rule(intro + line + "\n", [])[0], "", f"finished or negated link: {line}")
        self.assertEqual(server.auto_map_rule(intro + "Merge #11, then #12 can go in.\n", [])[0], "2 items linked by dependencies")
        bullets = intro + "- Cookies are blocked by default\n- Each task needs a name\n- A ready flag marks the row\n"
        self.assertEqual(server.auto_map_rule(bullets, []), ("", 0), "explanation bullets aren't tracked items")
        more = intro + "Compare GPT-4 then ECMA-262, after CVE-2024-1234.\n"
        self.assertEqual(server.auto_map_rule(more, []), ("", 0))
        fenced = intro + "```\n- #1 open\n- #2 open\n- #3 open\n```\n"
        self.assertEqual(server.auto_map_rule(fenced, []), ("", 0), "lines in a code block aren't items")
        self.assertEqual(server.auto_map_rule(fenced.replace("```\n", ""), [])[0], "3 open decisions or tracked items")

    # ---- the watcher ----
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "r")
        self.maps = os.path.join(tmp.name, "maps")
        os.makedirs(self.root)
        os.makedirs(self.maps)
        for p in (mock.patch.object(server, "ROOT", self.root), mock.patch.object(server, "MAPS_DIR", self.maps),
                  mock.patch.object(server, "AUTO_MAP_FILE", os.path.join(tmp.name, "automaps.json")),
                  mock.patch.object(server, "PROJECTS", os.path.join(tmp.name, "projects")),
                  mock.patch.object(server, "SESSIONS", os.path.join(tmp.name, "sessions"))):
            p.start()
            self.addCleanup(p.stop)
        self.made, self.answer = [], (200, {"name": "", "made": True, "items": 3})

    def reply(self, n, text, at, sid=SID):
        rid = f"20990101-1200{n:02d}-abcdef"
        server.write_json(os.path.join(self.root, rid + ".json"), {
            "id": rid, "kind": "reply", "created": at, "status": "ready", "session": sid[:8], "session_id": sid,
            "title": "Garden jobs", "script": text})
        return rid

    def fake_make(self, e, name, key, previous=None, auto=False):
        self.made.append({"entry": e["id"], "name": name, "key": key, "previous": previous, "auto": auto})
        return self.answer

    def mapper(self):
        return server.AutoMapper(make=self.fake_make)

    def test_old_replies_are_never_mapped_and_a_new_qualifying_one_is(self):
        self.reply(1, self.THREE, self.T - 3600)  # there before the watcher started
        m = self.mapper()
        self.assertEqual(m.tick(self.T), [])
        rid = self.reply(2, self.THREE, self.T + 100)
        self.assertEqual(m.tick(self.T + 105), [], "settling: its question cards may not be written yet")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(m.tick(self.T + 130), [(self.SID, "made")])
        self.assertEqual(self.made, [{"entry": rid, "name": "chat-0a0a0a0a", "key": "chat:" + self.SID, "previous": None, "auto": True}])
        self.assertIn("auto map: chat 0a0a0a0a reason=3 open decisions or tracked items items=3 -> maps/chat-0a0a0a0a.json", err.getvalue())
        st = server.automap_state()["chats"][self.SID]
        self.assertEqual((st["name"], st["entry"], st["entries"], st["items"]), ("chat-0a0a0a0a", rid, [rid], 3))
        self.assertEqual(m.tick(self.T + 200), [], "looked at once")

    def test_a_reply_that_does_not_qualify_makes_nothing(self):
        m = self.mapper()
        self.reply(1, self.TWO, self.T)
        self.assertEqual(m.tick(self.T + 60), [])
        self.assertEqual(self.made, [])

    def test_a_later_qualifying_reply_refreshes_the_same_map_and_never_duplicates_it(self):
        m = self.mapper()
        self.reply(1, self.THREE, self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            m.tick(self.T + 60)
        server.write_json(os.path.join(self.maps, "chat-0a0a0a0a.json"),
                          server.clean_map({"title": "Garden", "auto": True, "groups": [{"id": "g", "title": "G", "items": [{"id": "a", "title": "A"}]}]}))
        r2 = self.reply(2, self.THREE, self.T + 700)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(m.tick(self.T + 760), [(self.SID, "refreshed")])
        self.assertEqual([x["name"] for x in self.made], ["chat-0a0a0a0a", "chat-0a0a0a0a"])
        self.assertEqual(self.made[1]["previous"]["title"], "Garden", "the old map goes to the model")
        self.assertIn("(refresh)", err.getvalue())
        self.assertEqual(server.automap_state()["chats"][self.SID]["entries"][-1], r2)

    def test_a_chat_with_a_map_refreshes_it_on_every_reply_a_minute_apart(self):
        m = self.mapper()
        server.write_json(os.path.join(self.maps, "chat-0a0a0a0a.json"), server.clean_map(
            {"title": "Garden", "auto": True, "chat": self.SID, "groups": [{"id": "g", "title": "G", "items": [{"id": "a", "title": "A"}]}]}))
        quiet = "Merged #12. That's the fence done; nothing else changed today."
        self.assertEqual(server.auto_map_rule(quiet, [])[0], "", "a reply that wouldn't make a map")
        r1 = self.reply(1, quiet, self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 30), [(self.SID, "refreshed")])
            r2 = self.reply(2, quiet, self.T + 40)
            self.assertEqual(m.tick(self.T + 70), [(self.SID, "debounced")], "under a minute after the last")
            self.assertEqual(m.tick(self.T + 91), [(self.SID, "refreshed")])
        self.assertEqual([(x["entry"], x["name"], x["auto"]) for x in self.made],
                         [(r1, "chat-0a0a0a0a", True), (r2, "chat-0a0a0a0a", True)])
        self.assertEqual(self.made[0]["previous"]["title"], "Garden")

    def test_without_an_auto_map_the_newest_map_made_from_the_chat_is_refreshed(self):
        m = self.mapper()
        other = "1b1b1b1b-1111-2222-3333-444455556666"
        for name, updated, chat in (("r-old", "2099-01-01T00:00:00Z", self.SID), ("r-new", "2099-01-02T00:00:00Z", self.SID),
                                    ("r-else", "2099-01-03T00:00:00Z", other)):
            server.write_json(os.path.join(self.maps, name + ".json"), server.clean_map(
                {"title": name, "updated": updated, "chat": chat, "groups": [{"id": "g", "items": [{"id": "a", "title": "A"}]}]}))
        self.reply(1, "A short note.", self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 30), [(self.SID, "refreshed")])
        self.assertEqual([(x["name"], x["auto"], x["previous"]["title"]) for x in self.made], [("r-new", False, "r-new")])
        self.reply(2, "Another short note.", self.T + 40, sid="2c2c2c2c-1111-2222-3333-444455556666")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 70), [], "a chat with no map and a reply that doesn't qualify: nothing")

    def test_at_most_one_auto_make_per_chat_every_ten_minutes(self):
        m = self.mapper()
        self.reply(1, self.THREE, self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            m.tick(self.T + 60)
            self.reply(2, self.THREE, self.T + 400)
            self.assertEqual(m.tick(self.T + 460), [(self.SID, "debounced")], "under ten minutes after the first")
        self.assertEqual(len(self.made), 1)
        other = "1b1b1b1b-1111-2222-3333-444455556666"
        self.reply(3, self.THREE, self.T + 470, sid=other)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 530), [(self.SID, "debounced"), (other, "made")], "another chat isn't held up")
            later = self.reply(4, self.THREE, self.T + 600)
            m.tick(self.T + 640)
            self.assertEqual(len(self.made), 2, "still inside the window")
            self.assertEqual(m.tick(self.T + 661), [(self.SID, "made")], "the held chat is made once its window ends")
            for t in range(700, 2600, 30):                # a quiet chat: never made again from the same reply
                self.assertEqual(m.tick(self.T + t), [], t)
        self.assertEqual(self.made[-1]["entry"], later, "from its latest reply")
        self.assertEqual(len(self.made), 3)

    def test_a_newer_qualifying_reply_replaces_the_held_one(self):
        m = self.mapper()
        self.reply(1, self.THREE, self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            m.tick(self.T + 60)
            self.reply(2, self.THREE, self.T + 100)
            m.tick(self.T + 130)                          # held
            newer = self.reply(3, self.THREE, self.T + 640)
            self.assertEqual(m.tick(self.T + 661), [(self.SID, "made")])
            for t in range(700, 2600, 30):
                self.assertEqual(m.tick(self.T + t), [], t)
        self.assertEqual([x["entry"] for x in self.made][1:], [newer], "the older held reply is never made")

    def test_a_held_reply_is_dropped_once_a_newer_reply_does_not_qualify(self):
        m = self.mapper()
        self.reply(1, self.THREE, self.T)
        with contextlib.redirect_stderr(io.StringIO()):
            m.tick(self.T + 60)
            self.reply(2, self.THREE, self.T + 100)
            self.assertEqual(m.tick(self.T + 130), [(self.SID, "debounced")])
            self.reply(3, "Thanks, that's all for today. The shed can wait until the weekend, nothing else to do now.", self.T + 200)
            self.assertEqual(m.tick(self.T + 230), [])
            self.assertEqual(m.tick(self.T + 700), [], "the window is over, but the held reply isn't the latest any more")
        self.assertEqual(len(self.made), 1)

    def test_a_failed_make_starts_the_window_too(self):
        m = self.mapper()
        self.reply(1, self.THREE, self.T)
        self.answer = (502, {"error": "Claude didn't answer."})
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 60), [(self.SID, "failed")])
            self.answer = (200, {"name": "chat-0a0a0a0a", "made": True})
            self.reply(2, self.THREE, self.T + 100)
            self.assertEqual(m.tick(self.T + 130), [(self.SID, "debounced")], "no new call on every reply after a failure")

    def test_never_while_that_chats_map_is_being_made(self):
        m = self.mapper()
        rid = self.reply(1, self.THREE, self.T)
        self.answer = (409, {"error": "A map of this reply is already being made."})
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 60), [(self.SID, "running")])
            self.assertNotIn(rid, m.seen, "looked at again once the running make is over")
            self.answer = (200, {"name": "chat-0a0a0a0a", "made": True})
            self.assertEqual(m.tick(self.T + 70), [(self.SID, "made")])
        # and the real maker refuses a second make for the same chat while one runs
        server._making.add("chat:" + self.SID)
        self.addCleanup(server._making.discard, "chat:" + self.SID)
        code, _ = server._make_map({"id": rid, "script": "x", "session_id": self.SID}, "chat-0a0a0a0a", "chat:" + self.SID)
        self.assertEqual(code, 409)

    def test_with_the_setting_off_nothing_runs(self):
        m = self.mapper()
        self.assertEqual(server.set_automap_on(False), (200, {"on": False}))
        self.reply(1, self.THREE, self.T)
        self.assertEqual(m.tick(self.T + 60), [])
        self.assertEqual(self.made, [])
        server.set_automap_on(True)
        self.assertEqual(m.tick(self.T + 120), [], "a reply that came while it was off isn't made later")
        self.assertEqual(server.set_automap_on("yes")[0], 400)
        self.assertTrue(server.automap_on(), "on by default")

    def test_an_auto_map_is_made_through_the_make_map_path_and_marked_auto(self):
        """The real _make_map, only the model call replaced: same sanitizer, the reply's chat, auto: true,
        and a refresh hands the old map to the model while ticks and answers stay beside it."""
        model = {"title": "Garden jobs", "chat": "9" * 8 + "-1111-2222-3333-444455556666", "groups": [
            {"id": "now", "title": "Do now", "tone": "go", "items": [{"id": "posts", "title": "Fence posts", "badge": "In review"}]}]}
        sent = []
        run = lambda args, **kw: (sent.append(kw["input"]), mock.Mock(returncode=0, stdout=json.dumps(model), stderr=""))[1]
        m = server.AutoMapper()
        self.reply(1, self.THREE, self.T)
        with mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 60), [(self.SID, "made")])
        saved = server.read_map("chat-0a0a0a0a")
        self.assertEqual((saved["auto"], saved["chat"]), (True, self.SID))
        self.assertEqual(server.list_maps()["maps"][0]["auto"], True)
        server.write_json(os.path.join(self.maps, "chat-0a0a0a0a.checks.json"), {"checked": ["posts"]})
        model["groups"][0]["items"][0]["badge"] = ""  # the model keeps the id but drops the status
        self.reply(2, self.THREE + "- #16 Shed door: draft\n", self.T + 700)
        with mock.patch.object(server.subprocess, "run", side_effect=run), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(m.tick(self.T + 760), [(self.SID, "refreshed")])
        self.assertIn("<previous_map>", sent[1])
        self.assertIn('"Fence posts"', sent[1].split("<previous_map>")[1])
        again = server.read_map("chat-0a0a0a0a")
        self.assertEqual(again["groups"][0]["items"][0]["badge"], "In review", "statuses merged")
        self.assertEqual(server.map_count("chat-0a0a0a0a"), {"name": "chat-0a0a0a0a", "closed": 1, "items": 1}, "ticks kept")
        self.assertEqual(sorted(f for f in os.listdir(self.maps) if f.endswith(".json") and not f.count(".") > 1), ["chat-0a0a0a0a.json"], "one map per chat")



class NextChat(unittest.TestCase):
    """Next chat: the ranked list of chats waiting on the operator (next.json), the rule that ranks it
    when the model can't, the model's ranking through the same headless call Make map uses (only that
    call is replaced, at the subprocess boundary), the events and timer that re-evaluate it, and its
    routes. Every chat, map and answer here is made up."""
    A, B, C, D, E = (c * 4 + "-1111-2222-3333-444455556666" for c in ("0a", "0b", "0c", "0d", "0e"))
    T = 4_070_000_000.0
    KEY, MAP = MapRoutes.KEY, MapRoutes.MAP
    put, call, get_map = MapRoutes.put, MapRoutes.call, MapRoutes.get_map
    MODEL = "claude-test-model"

    def setUp(self):
        MapRoutes.setUp(self)
        os.remove(os.path.join(self.maps, "garden.json"))
        self.root = os.path.join(self.home, "data", "r")
        os.makedirs(self.root)
        self.sessions = os.path.join(self.home, "sessions")
        os.makedirs(self.sessions)
        self.projects = os.path.join(self.home, "projects")
        self.store = os.path.join(self.home, "data", "next.json")
        self.queue = server.NextQueue(evaluate=lambda reason, viewed=0: self.runs.append(reason) or "rule")
        self.runs = []
        for p in (mock.patch.object(server, "ROOT", self.root), mock.patch.object(server, "SESSIONS", self.sessions),
                  mock.patch.object(server, "PROJECTS", self.projects), mock.patch.object(server, "NEXT_FILE", self.store),
                  mock.patch.object(server, "NEXT", self.queue),
                  mock.patch.dict(os.environ, {"REPLIES_MODEL": self.MODEL, "REPLIES_NEXT_MODEL": ""})):
            p.start()
            self.addCleanup(p.stop)
        self.calls, self.out = [], ""
        self.world()

    # ---- a made-up world of five chats ----
    def put_map(self, name, chat, title, groups):
        with open(os.path.join(self.maps, name + ".json"), "w") as fh:
            json.dump({"title": title, "updated": "2099-01-01T09:00:00Z", "chat": chat, "groups": groups}, fh)

    def put_answers(self, name, answers):
        server.write_json(os.path.join(self.maps, name + ".answers.json"), {"answers": answers})

    def session(self, sid, status, n):
        server.write_json(os.path.join(self.sessions, f"{n}.json"), {"pid": os.getpid(), "sessionId": sid, "status": status,
                                                                      "cwd": "/tmp/project-" + sid[:2]})

    def resp(self, rid, status):
        server.write_json(os.path.join(self.root, rid + ".json"), {"id": rid, "status": status, "session_id": ""})

    def reply(self, rid, sid, at):
        server.write_json(os.path.join(self.root, rid + ".json"), {"id": rid, "kind": "reply", "created": at, "status": "ready",
                                                                    "session": sid[:8], "session_id": sid, "script": "Done."})

    def world(self):
        q = lambda qid, text: {"id": qid, "header": "", "question": text, "options": [{"label": "Yes"}, {"label": "No"}]}
        # A: its answers were sent, then a reply came back; one item is ready to start
        self.put_map("chat-0a0a0a0a", self.A, "Shed build", [
            {"id": "d", "title": "Decide", "tone": "decide", "items": [{"id": "roof", "title": "Pick a roof", "questions": [q("q", "Felt?")]}]},
            {"id": "g", "title": "Go", "tone": "go", "items": [{"id": "screws", "title": "Order screws"}]}])
        self.put_answers("chat-0a0a0a0a", [{"item": "roof", "q": "q", "choice": ["Yes"], "at": self.T,
                                            "sent": {"at": self.T, "rid": "20990101-000000-aaaaaa.resp-0000000a"}}])
        self.resp("20990101-000000-aaaaaa.resp-0000000a", "sent")
        self.reply("20990101-000100-aaaaaa", self.A, self.T + 100)
        self.session(self.A, "idle", 1)
        os.makedirs(os.path.join(self.projects, "-shed"))
        with open(os.path.join(self.projects, "-shed", self.A + ".jsonl"), "w") as fh:
            fh.write(json.dumps({"type": "custom-title", "customTitle": "Shed work"}) + "\n")
        # B: three open decisions, the chat closed
        self.put_map("chat-0b0b0b0b", self.B, "Garden plan", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": f"bed{i}", "title": f"Bed {i}", "questions": [q("q", f"Bed {i}?")]} for i in range(3)]}])
        # C: busy, with only items ready to start: working, nothing waits on you
        self.put_map("chat-0c0c0c0c", self.C, "Fence repair", [{"id": "g", "title": "Go", "tone": "go", "items": [
            {"id": "posts", "title": "Set the posts", "who": {"doing": "Sam"}}]}])
        self.session(self.C, "busy", 3)
        # D: a send that failed
        self.put_map("chat-0d0d0d0d", self.D, "Paint shed", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "colour", "title": "Colour", "questions": [q("q", "Green?")]}]}])
        self.put_answers("chat-0d0d0d0d", [{"item": "colour", "q": "q", "choice": ["No"], "at": self.T,
                                            "sent": {"at": self.T, "rid": "20990101-000000-dddddd.resp-0000000d"}}])
        self.resp("20990101-000000-dddddd.resp-0000000d", "failed")
        self.session(self.D, "idle", 4)
        # E: answered, not sent
        self.put_map("chat-0e0e0e0e", self.E, "Water butt", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "size", "title": "Size", "questions": [q("q", "Big?")], "who": {"decides": "you"}}]}])
        self.put_answers("chat-0e0e0e0e", [{"item": "size", "q": "q", "choice": ["Yes"], "at": self.T, "sent": None}])
        self.session(self.E, "idle", 5)
        # a map that names no chat is nobody's
        self.put_map("loose", "", "Loose ends", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "x", "title": "X", "questions": [q("q", "X?")]}]}])

    def fake_run(self, args, **kw):
        self.calls.append((args, kw))
        if isinstance(self.out, BaseException):
            raise self.out
        return mock.Mock(returncode=0, stdout=self.out, stderr="")

    def evaluate(self, viewed=None):
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run), contextlib.redirect_stderr(io.StringIO()):
            return server.evaluate_next("test", viewed=server.time.time() if viewed is None else viewed)

    def saved(self):
        with open(self.store) as fh:
            return json.load(fh)

    # ---- the rule ----
    def test_the_rule_ranks_the_chats_waiting_on_you_and_says_why(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        self.assertEqual(self.evaluate(), "rule")
        self.assertEqual(self.calls, [], "the model is off: no call at all")
        st = self.saved()
        self.assertEqual((st["v"], st["by"], st["reason"]), (1, "rule", "test"))
        rows = st["chats"]
        self.assertEqual([r["chat"] for r in rows], [self.A, self.D, self.E, self.B],
                         "responses back, then a failed send, then answers not sent, then plain decisions; the busy chat isn't listed")
        a, d, e, b = rows
        self.assertEqual((a["header"], a["subtitle"], a["why"]),
                         ("Shed build", "answers came back · 1 ready to start", "Its responses came back since you last sent answers"))
        self.assertEqual((a["map"], a["maps"], a["page"], a["open"], a["back"]), ("chat-0a0a0a0a", ["chat-0a0a0a0a"], "/c/shed-work-0a0a0a0a", True, True))
        self.assertEqual((d["subtitle"], d["why"]), ("a send failed", "A send to it failed: retry it from Send"))
        self.assertEqual((e["subtitle"], e["why"]), ("1 answer not sent", "You answered, but the answers aren't sent yet"))
        self.assertEqual((b["header"], b["subtitle"], b["why"], b["open"]), ("Garden plan", "3 decisions open · closed", "3 decisions wait on you", False))
        self.assertEqual(sorted(os.listdir(os.path.dirname(self.store))), ["maps", "next.json", "r"], "one atomic write, no temp file left")
        # the same state ranks the same way, every time
        first = [(r["chat"], r["header"], r["subtitle"], r["why"]) for r in rows]
        self.evaluate()
        self.assertEqual([(r["chat"], r["header"], r["subtitle"], r["why"]) for r in self.saved()["chats"]], first)

    def test_the_rule_weighs_a_busy_chat_after_a_waiting_one_and_lists_chats_stopped_on_a_question(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        q = {"id": "q", "question": "Now?", "options": [{"label": "Yes"}]}
        self.put_map("chat-0c0c0c0c", self.C, "Fence repair", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "gate", "title": "Gate", "questions": [q]}, {"id": "hinge", "title": "Hinge", "questions": [q]},
            {"id": "latch", "title": "Latch", "questions": [q]}]}])
        f = "0f" * 4 + "-1111-2222-3333-444455556666"
        self.session(f, "waiting", 6)  # stopped on a dialog, with no map at all
        self.evaluate()
        rows = {r["chat"]: r for r in self.saved()["chats"]}
        self.assertEqual(rows[self.C]["subtitle"], "3 decisions open · working", "open decisions wait on you even while it works")
        self.assertLess(rows[self.C]["score"], rows[self.B]["score"], "but a busy chat comes after a closed one with the same")
        self.assertEqual((rows[f]["map"], rows[f]["page"], rows[f]["subtitle"]), ("", "/c/project-0f-" + f[:8], "asking you now"))

    def test_a_question_card_waiting_in_an_open_chat_counts(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        now = server.time.time()
        card = {"id": "20990101-000200-cccccc", "kind": "questions", "created": now, "session": self.C[:8], "session_id": self.C,
                "tool_use_id": "toolu_01Card", "questions": [{"question": "Which way?"}, {"question": "When?"}]}
        server.write_json(os.path.join(self.root, card["id"] + ".json"), card)
        self.evaluate()
        row = next(r for r in self.saved()["chats"] if r["chat"] == self.C)
        self.assertEqual(row["subtitle"], "2 questions to answer · 1 ready to start · working")
        server.write_json(os.path.join(self.root, "toolu_01Card.answers.json"), {"tool_use_id": "toolu_01Card"})
        self.evaluate()
        self.assertNotIn(self.C, [r["chat"] for r in self.saved()["chats"]], "answered: nothing waits there")

    def back_after(self, sent_at, reply_at):
        """Chat A's answers sent at `sent_at` and its reply at `reply_at`, in place of the world's."""
        os.remove(os.path.join(self.root, "20990101-000100-aaaaaa.json"))
        self.put_answers("chat-0a0a0a0a", [{"item": "roof", "q": "q", "choice": ["Yes"], "at": sent_at,
                                            "sent": {"at": sent_at, "rid": "20990101-000000-aaaaaa.resp-0000000a"}}])
        self.reply("20990101-000200-aaaaaa", self.A, reply_at)

    def row(self, sid):
        return next(r for r in self.saved()["chats"] if r["chat"] == sid)

    def test_responses_came_back_until_its_map_or_chat_is_seen(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        now = server.time.time()
        self.back_after(now - 300, now - 60)
        self.evaluate()
        self.assertEqual((self.row(self.A)["back"], self.row(self.A)["subtitle"]), (True, "answers came back · 1 ready to start"),
                         "a reply after the last send: responses came back")
        # opening its map sees them, and asks for the list again because it said they came back
        self.assertEqual(self.get_map("chat-0a0a0a0a")[0], 200)
        self.assertIn("seen", self.queue.reasons)
        self.evaluate()
        a = self.row(self.A)
        self.assertEqual((a["back"], a["subtitle"]), (False, "1 ready to start"))
        self.assertGreaterEqual(self.saved()["seen"][self.A], now, "kept in the store")
        self.assertGreaterEqual(server.NextQueue().seen_map()[self.A], now, "and read back after a restart")
        # so does reading its conversation on the chat page; a chat it doesn't know changes nothing
        self.queue.looked = {}
        self.evaluate()
        self.assertTrue(self.row(self.A)["back"])
        self.assertEqual(self.call("/api/conversation?chat=" + self.A)[0], 200)
        self.assertEqual(self.call("/api/conversation?chat=" + self.B)[0], 404)
        self.assertEqual(list(self.queue.seen_map()), [self.A])
        self.evaluate()
        self.assertFalse(self.row(self.A)["back"])
        # a reply newer than the view came back again
        self.reply("20990101-000300-aaaaaa", self.A, server.time.time() + 30)
        self.evaluate()
        self.assertTrue(self.row(self.A)["back"])

    def test_responses_that_came_back_a_day_ago_no_longer_count(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        now = server.time.time()
        self.back_after(now - server.NEXT_BACK_AGE - 600, now - server.NEXT_BACK_AGE - 60)
        self.evaluate()
        a = self.row(self.A)
        self.assertEqual((a["back"], a["subtitle"]), (False, "1 ready to start"), "never seen, but too old")

    def test_a_question_card_whose_questions_are_not_a_list_counts_as_one_card(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        card = {"id": "20990101-000200-cccccc", "kind": "questions", "created": server.time.time(), "session": self.C[:8],
                "session_id": self.C, "tool_use_id": "toolu_01Card", "questions": 7}
        server.write_json(os.path.join(self.root, card["id"] + ".json"), card)
        self.assertEqual(self.evaluate(), "rule", "a malformed card must not stop every evaluation")
        self.assertEqual(self.row(self.C)["subtitle"], "1 question to answer · 1 ready to start · working")

    # ---- the model ----
    def test_the_model_ranks_and_words_them_through_the_make_map_call(self):
        self.out = "```json\n" + json.dumps({"chats": [
            {"id": "c4", "header": "Garden beds", "subtitle": "3 decisions open", "why": "Three beds wait on you"},
            {"id": "c1", "header": "Shed: the roof is in", "subtitle": "", "why": "x" * 400},
            {"id": "c1", "header": "a duplicate"}, {"id": "c9", "header": "not a chat it was given"}, "junk"]}) + "\n```"
        self.assertEqual(self.evaluate(), "model")
        (args, kw), = self.calls
        self.assertEqual(args[0], server.CLAUDE)
        self.assertEqual(args[args.index("--model") + 1], self.MODEL)
        self.assertEqual(args[args.index("--tools") + 1], "")
        self.assertEqual(args[args.index("--system-prompt") + 1], server.NEXT_PROMPT)
        self.assertEqual(kw["env"]["REPLY_AUDIO_CHILD"], "1")
        sent = kw["input"]
        for sid in (self.A, self.B, self.D, self.E):
            self.assertNotIn(sid, sent, "the model never sees a session id")
            self.assertNotIn(sid[:8], sent)
        given = json.loads(sent[sent.index("["):sent.rindex("]") + 1])
        self.assertEqual([c["id"] for c in given], ["c1", "c2", "c3", "c4"])
        self.assertEqual((given[0]["responses_came_back"], given[3]["maps"][0]["open_decisions"]), (True, 3))
        st = self.saved()
        self.assertEqual(st["by"], "model")
        self.assertEqual([r["chat"] for r in st["chats"]], [self.B, self.A, self.D, self.E], "its order, then the rest in the rule's")
        b, a = st["chats"][:2]
        self.assertEqual((b["header"], b["subtitle"], b["why"]), ("Garden beds", "3 decisions open", "Three beds wait on you"))
        self.assertEqual((a["header"], a["subtitle"], len(a["why"])), ("Shed: the roof is in", "answers came back · 1 ready to start", 160),
                         "a missing text keeps the rule's, a long one is cut")
        # the same inputs read the same way: no new call; a change asks again
        self.assertEqual(self.evaluate(), "same")
        self.assertEqual(len(self.calls), 1)
        self.put_answers("chat-0b0b0b0b", [{"item": "bed0", "q": "q", "choice": ["Yes"], "at": self.T, "sent": None}])
        self.evaluate()
        self.assertEqual(len(self.calls), 2)

    def test_a_failed_or_unusable_model_answer_keeps_the_rule_and_is_not_retried_for_the_same_state(self):
        for out in (subprocess.TimeoutExpired("claude", server.MAP_TIMEOUT), OSError("no claude"), "Sorry.", "{not json}",
                    json.dumps({"chats": [{"id": "c99", "header": "?"}]}), json.dumps({"chats": "no"})):
            self.out = out
            if os.path.exists(self.store):
                os.remove(self.store)
            n = len(self.calls)
            self.assertEqual(self.evaluate(), "rule", repr(out)[:40])
            self.assertEqual(len(self.calls), n + 1)
            st = self.saved()
            self.assertEqual((st["by"], st["tried"], st["pending"]), ("rule", st["sig"], False))
            self.assertEqual([r["chat"] for r in st["chats"]], [self.A, self.D, self.E, self.B])
            self.assertEqual(self.evaluate(), "rule")
            self.assertEqual(len(self.calls), n + 1, "tried once for this state")
        with mock.patch.object(server.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="{}", stderr="auth")), \
                contextlib.redirect_stderr(io.StringIO()):
            os.remove(self.store)
            self.assertEqual(server.evaluate_next("x", viewed=server.time.time()), "rule")

    def test_the_model_is_asked_only_while_a_page_reads_the_list(self):
        self.out = json.dumps({"chats": [{"id": "c1", "header": "Shed", "subtitle": "back", "why": "back"}]})
        self.assertEqual(self.evaluate(viewed=0), "rule")
        self.assertEqual(self.calls, [])
        self.assertEqual(self.saved()["tried"], "")
        code, out = self.call("/api/next")  # a page reads it: the list is evaluated again, now with the model
        self.assertEqual(code, 200)
        self.assertEqual(self.queue.reasons, ["viewed"])
        self.assertGreater(self.queue.viewed, 0)
        self.assertEqual(self.evaluate(viewed=self.queue.viewed), "model")
        self.queue.reasons = []
        self.call("/api/next")
        self.assertEqual(self.queue.reasons, [], "ranked by the model already: nothing to do")

    def test_nobody_waiting_is_an_empty_list_and_no_call(self):
        shutil.rmtree(self.maps)
        os.makedirs(self.maps)
        self.assertEqual(self.evaluate(), "empty")
        self.assertEqual((self.saved()["chats"], self.calls), ([], []))

    # ---- the events and the timer ----
    def test_events_are_debounced_and_a_burst_is_one_evaluation(self):
        q, t = self.queue, 1000.0
        q.ran_at = t
        self.assertIsNone(q.run_if_due(t + 1), "no event, timer not due")
        q.poke("reply", t + 10)
        q.poke("map", t + 12)
        q.poke("reply", t + 13)
        self.assertIsNone(q.run_if_due(t + 13 + server.NEXT_QUIET - 1), "still settling")
        self.assertEqual(q.run_if_due(t + 13 + server.NEXT_QUIET), "rule")
        self.assertEqual(self.runs, ["reply, map"], "one evaluation for the burst, each reason once")
        self.assertIsNone(q.run_if_due(t + 100))
        # events that never settle still run at the cap
        q.ran_at = t
        for k in range(0, server.NEXT_MAX_WAIT + 1, 2):
            q.poke("reply", t + 200 + k)
        self.assertEqual(q.run_if_due(t + 200 + server.NEXT_MAX_WAIT), "rule")
        self.assertEqual(len(self.runs), 2)
        # and the timer runs on its own
        q.ran_at = t
        self.assertIsNone(q.run_if_due(t + server.NEXT_EVERY - 1))
        self.assertEqual(q.run_if_due(t + server.NEXT_EVERY), "rule")
        self.assertEqual(self.runs[-1], "timer")

    def test_one_evaluation_at_a_time_and_events_during_it_wait_for_the_next(self):
        entered, release, results = threading.Event(), threading.Event(), []

        def slow(reason, viewed=0):
            self.runs.append(reason)
            entered.set()
            release.wait(5)
            return "rule"
        q = server.NextQueue(evaluate=slow)
        q.poke("sent", 0)
        t = threading.Thread(target=lambda: results.append(q.run_if_due(100)))
        t.start()
        self.assertTrue(entered.wait(5))
        q.poke("answered", 100)
        self.assertIsNone(q.run_if_due(1000), "single flight: never two at once")
        release.set()
        t.join(5)
        self.assertEqual(results, ["rule"])
        self.assertEqual(q.reasons, ["answered"], "kept for the next run")
        self.assertEqual(q.run_if_due(server.time.time() + 60), "rule")
        self.assertEqual(self.runs, ["sent", "answered"])

    def test_the_watcher_sees_a_new_reply_and_a_map_made_or_refreshed(self):
        q = self.queue
        q.look()
        self.assertEqual(q.reasons, [], "the first look only takes stock")
        server.write_json(os.path.join(self.maps, "chat-0b0b0b0b.answers.json"), {"answers": []})
        q.look()
        self.assertEqual(q.reasons, [], "answers and ticks aren't map changes: their own routes say when they matter")
        self.reply("20990101-000500-bbbbbb", self.B, self.T + 500)
        q.look()
        self.assertEqual(q.reasons, ["reply"])
        self.put_map("r-20990101-000500-bbbbbb", self.B, "New", [{"id": "g", "items": [{"id": "a", "title": "A"}]}])
        q.look()
        self.assertEqual(q.reasons, ["reply", "map"])

    def test_answering_the_last_decision_and_sending_are_events(self):
        for i in range(3):
            self.assertEqual(self.queue.reasons, [], i)
            self.assertEqual(self.call("/api/map/answer", {"name": "chat-0b0b0b0b", "item": f"bed{i}", "q": "q", "choice": ["Yes"]})[0], 200)
        self.assertEqual(self.queue.reasons, ["answered"], "only once nothing is left to decide on the map")
        self.queue.reasons = []
        self.call("/api/map/answer", {"name": "chat-0b0b0b0b", "item": "bed0", "q": "q", "clear": True})
        self.assertEqual(self.queue.reasons, [])

        def queue(entry_id, text, chat=None):
            return 200, {"id": "20990101-000000-abcdef.resp-0000bbbb", "status": "queued"}
        with mock.patch.object(server, "queue_response", side_effect=queue):
            self.assertEqual(self.call("/api/map/send", {"name": "chat-0b0b0b0b"})[0], 200)
        self.assertEqual(self.queue.reasons, ["sent"])

    # ---- the routes ----
    def test_the_routes_keep_the_map_protections(self):
        os.environ["REPLIES_NEXT_MODEL"] = "0"
        self.evaluate()
        with mock.patch.object(server, "REQUIRE_KEY", True):
            for args in (("/api/next",), ("/api/next", {})):
                self.assertEqual(self.call(*args)[0], 401, args)
                self.assertEqual(self.call(*args, headers={"X-Replies-Key": "x" * 43})[0], 401, args)
            self.assertEqual(self.queue.reasons, [], "refused before anything is asked for")
            self.assertEqual(self.call("/api/next", headers={"X-Replies-Key": self.KEY})[0], 200)
            self.assertEqual(self.call("/api/next", {}, headers={"X-Replies-Key": self.KEY})[0], 200)
        self.queue.reasons = []
        self.assertEqual(self.call("/api/next", {}, headers={"X-Replies": "0"})[0], 403)
        for site in ("cross-site", "same-site"):
            self.assertEqual(self.call("/api/next", {}, headers={"Sec-Fetch-Site": site})[0], 403)
            self.assertEqual(self.call("/api/next", headers={"Sec-Fetch-Site": site})[0], 403)
        self.assertEqual(self.call("/api/next", raw=b"{" + b" " * server.MAX_JSON_BODY + b"}")[0], 413)
        self.assertEqual(self.call("/api/next", ["again"])[0], 400)
        self.assertEqual(self.queue.reasons, [])
        # a POST asks for a ranking and answers at once with the list as it stands: no model call in the request
        with mock.patch.object(server.subprocess, "run", side_effect=AssertionError("no model call in a request")):
            code, out = self.call("/api/next", {})
            self.assertEqual(code, 200)
            code2, got = self.call("/api/next")
        self.assertEqual(self.queue.reasons, ["asked"])
        self.assertTrue(out["queued"])
        self.assertEqual((code2, got["by"], [c["header"] for c in got["chats"]]),
                         (200, "rule", ["Shed build", "Paint shed", "Water butt", "Garden plan"]))
        self.assertEqual(set(got["chats"][0]), {"title", "header", "subtitle", "why", "map", "maps", "page", "open", "busy", "back", "here"})
        # the open map's own chat is marked, from the map itself: here a map the list has never seen
        self.put_map("r-20990101-000900-eeeeee", self.D, "Just made", [{"id": "g", "items": [{"id": "a", "title": "A"}]}])
        got = self.call("/api/next?map=r-20990101-000900-eeeeee")[1]["chats"]
        self.assertEqual([c["header"] for c in got if c["here"]], ["Paint shed"])
        self.assertEqual([c["here"] for c in self.call("/api/next", {"map": "chat-0a0a0a0a"})[1]["chats"]], [True, False, False, False])
        for bad in ("../x", "nope", "Loose"):
            self.assertFalse(any(c["here"] for c in self.call("/api/next?map=" + bad)[1]["chats"]), bad)
        self.assertFalse(any(c["here"] for c in self.call("/api/next?map=loose")[1]["chats"]), "a map naming no chat is nobody's")
        text = json.dumps(got)
        for sid in (self.A, self.B, self.D, self.E):
            self.assertNotIn(sid, text, "the page never learns a session id")

    def test_a_broken_or_tampered_store_reads_safely(self):
        with open(self.store, "w") as fh:
            fh.write("{not json")
        self.assertEqual(self.call("/api/next")[1], {"at": 0, "by": "", "pending": False, "chats": []})
        server.write_json(self.store, {"at": "x", "by": "evil", "chats": [7, {"header": 3, "map": "../etc", "maps": ["ok-map", "../x", 5],
                                                                            "page": "javascript:alert(1)", "open": "yes"}]})
        self.assertEqual(self.call("/api/next")[1]["chats"], [
            {"title": "", "header": "", "subtitle": "", "why": "", "map": "", "maps": ["ok-map"], "page": "", "open": False, "busy": False,
             "back": False, "here": False}])


class Brain(unittest.TestCase):
    """The brain (GET /api/brain, POST /api/brain/make, ?peek=1): every chat as one map, through the real
    handler on a real socket, on Next chat's world of five made-up chats. Only the model call that makes a
    chat's map is replaced, at the subprocess boundary."""
    A, B, C, D, E, T, KEY, MAP, MODEL = NextChat.A, NextChat.B, NextChat.C, NextChat.D, NextChat.E, NextChat.T, NextChat.KEY, NextChat.MAP, NextChat.MODEL
    setUp, world, put, call, get_map, fake_run = NextChat.setUp, NextChat.world, NextChat.put, NextChat.call, NextChat.get_map, NextChat.fake_run
    put_map, put_answers, session, resp, reply = NextChat.put_map, NextChat.put_answers, NextChat.session, NextChat.resp, NextChat.reply
    MODEL_MAP = MakeMap.MODEL_MAP
    PR = "https://github.com/acme/shed/pull/4"

    def brain(self, now=None, headers=None):
        with mock.patch.object(server.time, "time", return_value=self.T + 200 if now is None else now):
            return self.call("/api/brain", headers=headers)

    def rows(self, now=None):
        code, out = self.brain(now)
        self.assertEqual(code, 200)
        return {r["key"]: r for r in out["chats"]}

    def make(self, key):
        with mock.patch.object(server.subprocess, "run", side_effect=self.fake_run), mock.patch.object(server.time, "time", return_value=self.T + 200):
            return self.call("/api/brain/make", {"chat": key})

    # ---- which chats ----
    def test_the_ring_holds_running_chats_and_closed_ones_still_waiting_on_you(self):
        rows = self.rows()
        a, b, c, d, e = (rows[k[:8]] for k in (self.A, self.B, self.C, self.D, self.E))
        self.assertEqual(set(rows), {k[:8] for k in (self.A, self.B, self.C, self.D, self.E)}, "the map that names no chat is nobody's")
        self.assertEqual((b["open"], b["need"], b["settled"], b["status"]), (False, 3, False, "3 decisions open · closed"),
                         "closed, but three decisions still wait on you")
        self.assertEqual((c["busy"], c["need"], c["status"]), (True, 0, "1 ready to start · working"), "working, nothing waiting")
        self.assertEqual((a["back"], a["need"]), (True, 1), "its responses came back: that waits on you too")
        self.assertEqual((d["need"], e["need"]), (1, 1), "a failed send, an answer not sent")
        self.assertEqual((a["title"], a["header"], a["map"], a["made"], a["page"]), ("Shed work", "Shed build", "chat-0a0a0a0a", True, "/c/shed-work-0a0a0a0a"))
        self.assertEqual(list(rows)[-1], c["key"], "waiting on you first, the chat only working after")
        out = json.dumps(self.brain()[1])
        for sid in (self.A, self.B, self.C, self.D, self.E):
            self.assertNotIn(sid, out, "never a whole session id: the server keeps those")

    def test_a_closed_chat_with_nothing_waiting_fades_then_leaves_after_a_day(self):
        f = "0f" * 4 + "-1111-2222-3333-444455556666"
        self.reply("20990101-000200-ffffff", f, self.T)   # its last reply, then the chat closed
        row = self.rows(self.T + 3600)[f[:8]]
        self.assertEqual((row["settled"], row["open"], row["need"], row["made"], row["status"]), (True, False, 0, False, "closed"))
        self.assertEqual(list(self.rows(self.T + 3600))[-1], f[:8], "settled chats come last")
        self.assertNotIn(f[:8], self.rows(self.T + 24 * 3600 + 1), "a day on, it is gone")
        self.assertIn(self.B[:8], self.rows(self.T + 30 * 24 * 3600), "one still waiting on you never fades")

    def test_a_closed_chat_with_work_ready_to_start_still_waits_on_you(self):
        f = "0f" * 4 + "-1111-2222-3333-444455556666"
        self.put_map("chat-0f0f0f0f", f, "Gate hinge", [{"id": "g", "title": "Go", "tone": "go", "items": [{"id": "oil", "title": "Oil the hinge"}]}])
        self.reply("20990101-000200-ffffff", f, self.T)   # its last reply, then the chat closed
        self.assertTrue(server.next_score(next(c for c in server.next_inputs(self.T + 3600, every=True) if c["chat"] == f))[1],
                        "Next chat counts it as waiting on you")
        row = self.rows(self.T + 3600)[f[:8]]
        self.assertEqual((row["open"], row["settled"]), (False, False))
        self.assertIn(f[:8], self.rows(self.T + 30 * 24 * 3600), "so it never fades out of the ring")

    def test_a_chats_living_map_is_its_own_and_its_earlier_maps_are_history(self):
        self.put_map("r-20990101-000000-aaaaaa", self.A, "Shed: first pass", [{"id": "g", "title": "Go", "tone": "go", "items": [{"id": "x", "title": "X"}]}])
        a = self.rows()[self.A[:8]]
        self.assertEqual((a["map"], [h["name"] for h in a["history"]]), ("chat-0a0a0a0a", ["r-20990101-000000-aaaaaa"]))
        self.assertEqual(a["history"][0]["title"], "Shed: first pass")

    def test_two_chats_whose_ids_start_alike_get_short_keys_never_more_of_the_id(self):
        twin = self.A[:8] + "-9999-2222-3333-444455556666"
        self.session(twin, "busy", 8)
        rows = self.rows()
        self.assertEqual({k for k in rows if k.startswith(self.A[:8])}, {self.A[:8], self.A[:8] + "-1"})
        self.assertTrue(all(len(k) <= 12 for k in rows), list(rows))
        code, _ = self.make(self.A[:8] + "-1")
        self.assertNotEqual(code, 400, "the counter key opens its chat")
        self.assertEqual(self.make(twin[:13])[0], 400, "more of the id is never a key")

    def test_a_renamed_chat_shows_its_new_title_on_the_next_poll(self):
        for _ in range(2):  # the second read answers from memory
            self.assertEqual(self.rows()[self.A[:8]]["title"], "Shed work")
        path = os.path.join(self.projects, "-shed", self.A + ".jsonl")
        with open(path, "a") as fh:
            fh.write(json.dumps({"type": "custom-title", "customTitle": "Shed roof"}) + "\n")
        st = os.stat(path)
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))  # a later write, even on a coarse clock
        self.assertEqual(self.rows()[self.A[:8]]["title"], "Shed roof")

    # ---- shared work ----
    def test_what_a_link_names_most_specific_first(self):
        self.assertEqual(server.brain_refs(self.PR), [("PR:acme/shed#4", "PR acme/shed#4"), ("repo:acme/shed", "repo acme/shed")])
        self.assertEqual(server.brain_refs("https://gitlab.com/Acme/Shed/-/merge_requests/9"), [("PR:acme/shed#9", "PR acme/shed#9"), ("repo:acme/shed", "repo acme/shed")])
        self.assertEqual(server.brain_refs("https://bitbucket.org/acme/shed/pull-requests/3/overview"), [("PR:acme/shed#3", "PR acme/shed#3"), ("repo:acme/shed", "repo acme/shed")])
        self.assertEqual(server.brain_refs("https://github.com/acme/shed/blob/main/plan.md"), [("repo:acme/shed", "repo acme/shed")])
        self.assertEqual(server.brain_refs("https://tickets.example.com/browse/SHED-12?focus=1"),
                         [("link:tickets.example.com/browse/shed-12", "link tickets.example.com/browse/SHED-12")])
        for nothing in ("https://github.com/", "https://github.com/settings/tokens", "https://example.com/", "not a url", "mailto:a@example.com"):
            self.assertEqual(server.brain_refs(nothing), [], nothing)

    def test_chats_that_share_a_pr_or_a_repo_are_linked_by_the_most_specific(self):
        q = {"id": "q", "question": "Go?", "options": [{"label": "Yes"}]}
        self.put_map("chat-0b0b0b0b", self.B, "Garden plan", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "bed", "title": "Bed", "questions": [q], "links": [{"label": "PR", "url": self.PR}]}]}])
        self.put_map("chat-0c0c0c0c", self.C, "Fence repair", [{"id": "g", "title": "Go", "tone": "go", "items": [
            {"id": "posts", "title": "Set the posts", "body": f"Same change as {self.PR}, see there."}]}])
        self.put_map("chat-0d0d0d0d", self.D, "Paint shed", [{"id": "d", "title": "Decide", "tone": "decide", "items": [
            {"id": "colour", "title": "Colour", "questions": [q], "links": [{"label": "Issue", "url": "https://github.com/acme/shed/issues/2"}]}]}])
        rows = self.rows()
        shared = lambda k: [(s["chat"], s["via"]) for s in rows[k[:8]]["shared"]]
        self.assertEqual(shared(self.B), [(self.C[:8], "PR acme/shed#4"), (self.D[:8], "repo acme/shed")])
        self.assertEqual(shared(self.D), [(self.B[:8], "repo acme/shed"), (self.C[:8], "repo acme/shed")])
        self.assertEqual(shared(self.A), [], "nothing in common")

    # ---- the poll ----
    def test_an_unchanged_ring_is_a_304_and_a_change_is_new_bytes(self):
        code, first = self.brain()
        self.assertEqual(code, 200)
        with self.http.open(urllib.request.Request(self.base + "/api/brain"), timeout=5) as r:
            tag = r.headers["ETag"]
        self.assertTrue(tag)
        self.assertEqual(self.brain(headers={"If-None-Match": tag})[0], 304)
        self.put_answers("chat-0b0b0b0b", [{"item": "bed0", "q": "q", "choice": ["Yes"], "at": self.T, "sent": None}])
        code, after = self.brain(headers={"If-None-Match": tag})
        self.assertEqual(code, 200)
        self.assertNotEqual(after["sig"], first["sig"])
        self.assertEqual({r["key"]: r["status"] for r in after["chats"]}[self.B[:8]], "2 decisions open · 1 answer not sent · closed")

    def test_a_peek_leaves_a_chats_responses_unseen(self):
        self.assertTrue(self.rows()[self.A[:8]]["back"])
        with mock.patch.object(server.time, "time", return_value=self.T + 200):   # a plain read marks them seen; a peek doesn't
            self.assertEqual(self.call("/api/map?name=chat-0a0a0a0a&peek=1")[0], 200)
            self.assertTrue(self.rows()[self.A[:8]]["back"], "fetched ahead: its responses are still news")
            self.assertEqual(self.call("/api/map?name=chat-0a0a0a0a")[0], 200)
        self.assertFalse(self.rows()[self.A[:8]]["back"], "opened: seen")

    # ---- opening a chat ----
    def test_opening_a_chat_with_no_map_makes_it_once_from_its_whole_history(self):
        g = "0f" * 4 + "-1111-2222-3333-444455556666"
        self.session(g, "idle", 7)
        with open(os.path.join(self.projects, "-shed", g + ".jsonl"), "w") as fh:
            for rec in ({"type": "user", "message": {"role": "user", "content": "plan the compost bins"}},
                        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Two bins, side by side."}]}}):
                fh.write(json.dumps(rec) + "\n")
        row = self.rows()[g[:8]]
        self.assertEqual((row["made"], row["map"], row["need"]), (False, "chat-" + g[:8], 0))
        self.out = "```json\n" + json.dumps(self.MODEL_MAP) + "\n```"
        code, out = self.make(g[:8])
        self.assertEqual((code, out["name"], out["made"]), (200, "chat-" + g[:8], True))
        self.assertEqual(len(self.calls), 1, "one model call, the same one /replies:map-latest makes")
        self.assertIn("plan the compost bins", self.calls[0][1]["input"])
        self.assertEqual(self.get_map("chat-" + g[:8])[1]["title"], self.MODEL_MAP["title"])
        self.assertTrue(self.rows()[g[:8]]["made"])
        # opened again: it is there, no second call
        self.assertEqual(self.make(g[:8]), (200, {"name": "chat-" + g[:8], "made": False}))
        self.assertEqual(len(self.calls), 1)

    def test_opening_a_chat_takes_only_a_key_on_the_ring(self):
        self.assertEqual(self.make(self.A[:8]), (200, {"name": "chat-0a0a0a0a", "made": False}))
        self.assertEqual(self.make("0123abcd")[0], 404, "a key not on the ring")
        for bad in ("../etc", "", None, 7, "ABCDEF12", "x" * 8):
            self.assertEqual(self.make(bad)[0], 400, bad)
        self.assertEqual(self.calls, [])
        code, _ = self.call("/api/brain/make", raw=b'{"chat": "0a0a0a0a"}', headers={"X-Replies": ""})
        self.assertNotEqual(code, 200, "a post without the page's header is refused")


class PlayLatest(unittest.TestCase):
    """/replies:play-latest: a chat asks (POST /api/play), the feed carries the request, the first page
    claims it and reports what happened. Real handler on a real socket, real entry files."""
    SID = "abcdef12-0000-4000-8000-000000000001"
    OTHER = "99999999-0000-4000-8000-000000000002"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = os.path.join(tmp.name, "r")
        os.makedirs(self.root)
        for p in (mock.patch.object(server, "ROOT", self.root), mock.patch.object(server, "REQUIRE_KEY", False),
                  mock.patch.dict(server._play, {"state": ""})):  # no request left over from another test
            p.start()
            self.addCleanup(p.stop)
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.base = f"http://127.0.0.1:{httpd.server_address[1]}"
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def entry(self, rid, sid, created, **extra):
        e = {"id": rid, "kind": "reply", "session_id": sid, "created": created, "title": rid, **extra}
        server.write_json(os.path.join(self.root, rid + ".json"), e)

    def call(self, path, body=None, headers=None):
        h = {"X-Replies": "1", "Content-Type": "application/json"} if body is not None else {}
        h.update(headers or {})
        data = json.dumps(body).encode() if body is not None else None
        try:
            with self.http.open(urllib.request.Request(self.base + path, data=data, headers=h), timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read()
            return e.code, json.loads(body) if body.startswith(b"{") else {}  # a 403 is an HTML page

    def test_the_newest_spoken_reply_of_this_chat_is_asked_for(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        self.entry("20990101-000002-bbbbbb", self.SID, 2, status="ready", audio="20990101-000002-bbbbbb.mp3")
        self.entry("20990101-000003-cccccc", self.SID, 3, kind="questions", status="voicing", questions=[])  # not a reply
        self.entry("20990101-000004-dddddd", self.OTHER, 4, status="ready", audio="x.mp3")  # another chat
        code, out = self.call("/api/play", {"chat": self.SID[:8]})
        self.assertEqual(code, 200)
        self.assertEqual(out["entry"], "20990101-000002-bbbbbb")
        self.assertTrue(out["ready"])

    def test_a_reply_still_being_voiced_counts_and_a_failed_one_does_not(self):
        # Shaped as reply-audio.py writes them: every reply carries its "audio" name from the start,
        # and a failed one keeps it.
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        self.entry("20990101-000002-bbbbbb", self.SID, 2, status="voicing", audio="20990101-000002-bbbbbb.mp3")
        self.entry("20990101-000003-cccccc", self.SID, 3, status="failed", audio="20990101-000003-cccccc.mp3")
        code, out = self.call("/api/play", {"chat": self.SID[:8]})
        self.assertEqual((code, out["entry"], out["ready"]), (200, "20990101-000002-bbbbbb", False))

    def test_a_text_only_reply_made_while_voice_was_off_is_voiced_and_asked_for(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        self.entry("20990101-000002-bbbbbb", self.SID, 2, status="text", audio="20990101-000002-bbbbbb.mp3")
        with open(os.path.join(self.root, "20990101-000002-bbbbbb.txt"), "w") as fh:
            fh.write("written reply")
        with mock.patch.object(server.subprocess, "Popen") as popen:
            code, out = self.call("/api/play", {"chat": self.SID[:8]})
        self.assertEqual((code, out["entry"], out["ready"]), (200, "20990101-000002-bbbbbb", False))
        self.assertEqual(popen.call_args[0][0][-2:], ["--render-reply", "20990101-000002-bbbbbb"])
        self.assertEqual(server.load(os.path.join(self.root, "20990101-000002-bbbbbb.json"))["status"], "rendering")

    def test_a_chat_with_no_spoken_reply_or_a_bad_id_is_refused(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="failed", audio="20990101-000001-aaaaaa.mp3")
        self.assertEqual(self.call("/api/play", {"chat": self.SID[:8]})[0], 404)
        for bad in ("ABCDEF12", "abc", 12345678, None, "../../x"):
            self.assertEqual(self.call("/api/play", {"chat": bad})[0], 400, bad)
        for bad in ("%C2%B2", "9" * 5000, "-1", ""):  # a Unicode digit, a huge number: answered, not a dropped connection
            self.assertEqual(self.call(f"/api/play?id={bad}"), (200, {"state": "gone"}), bad[:8])

    def test_the_key_is_required_and_other_sites_cannot_post(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        key = "k" * 43
        with mock.patch.object(server, "REQUIRE_KEY", True), mock.patch.object(server, "KEY", key):
            for path, body in (("/api/play", {"chat": self.SID[:8]}), ("/api/play/claim", {"id": 1}),
                               ("/api/play/result", {"id": 1, "state": "playing"}), ("/api/play?id=1", None),
                               ("/api/entries", None)):
                self.assertEqual(self.call(path, body)[0], 401, path)
                self.assertEqual(self.call(path, body, {"X-Replies-Key": "x" * 43})[0], 401, path)
            for site in ("cross-site", "same-site"):
                self.assertEqual(self.call("/api/play", {"chat": self.SID[:8]},
                                           {"X-Replies-Key": key, "Sec-Fetch-Site": site})[0], 403, site)
            self.assertEqual(self.call("/api/play", {"chat": self.SID[:8]}, {"X-Replies-Key": key, "X-Replies": ""})[0], 403)
            self.assertNotIn("play", self.call("/api/entries", None, {"X-Replies-Key": key})[1], "nothing was asked")
            code, out = self.call("/api/play", {"chat": self.SID[:8]}, {"X-Replies-Key": key})
            self.assertEqual(code, 200)
            self.assertEqual(self.call("/api/entries", None, {"X-Replies-Key": key})[1]["play"]["id"], out["id"])

    def test_the_feed_carries_it_one_page_claims_it_and_reports_back(self):
        p = mock.patch.dict(server._play, {"id": 0})
        p.start()
        self.addCleanup(p.stop)
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="a.mp3")
        rid = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        self.assertEqual(self.call("/api/entries")[1]["play"],
                         {"id": rid, "chat": self.SID[:8], "entry": "20990101-000001-aaaaaa"})
        self.assertEqual(self.call(f"/api/play?id={rid}")[1]["state"], "waiting")
        self.assertEqual(self.call("/api/play/claim", {"id": True})[0], 409)  # a JSON true is not an id
        self.assertEqual(self.call("/api/play/claim", {"id": float(rid)})[0], 409)  # nor is 3.0
        self.assertEqual(self.call("/api/play/claim", {"id": rid})[0], 200)
        self.assertEqual(self.call("/api/play/claim", {"id": rid})[0], 409)  # a second page loses
        self.assertNotIn("play", self.call("/api/entries")[1])  # no other page sees it once claimed
        self.assertEqual(self.call("/api/play/result", {"id": rid, "state": "loud"})[0], 400)
        self.assertEqual(self.call("/api/play/result", {"id": rid, "state": "blocked"})[0], 200)
        self.assertEqual(self.call(f"/api/play?id={rid}")[1]["state"], "blocked")
        self.assertEqual(self.call("/api/play/result", {"id": rid, "state": "playing"})[0], 409)  # reported once

    def test_a_newer_request_replaces_the_old_one(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="a.mp3")
        old = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        new = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        self.assertEqual(self.call("/api/play/claim", {"id": old})[0], 409)
        self.assertEqual(self.call(f"/api/play?id={old}")[1]["state"], "gone")
        self.assertEqual(self.call("/api/play/claim", {"id": new})[0], 200)

    def test_a_page_can_report_a_clip_that_would_not_load(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        rid = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        self.assertEqual(self.call("/api/play/claim", {"id": rid})[0], 200)
        self.assertEqual(self.call("/api/play/result", {"id": rid, "state": "failed"})[0], 200)
        self.assertEqual(self.call(f"/api/play?id={rid}")[1]["state"], "failed")

    def test_a_restarted_server_does_not_reuse_an_id_open_pages_have_seen(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="20990101-000001-aaaaaa.mp3")
        seen = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        restarted = load("reply-audio-server")  # a plugin update re-execs the server: module state starts over
        with mock.patch.object(restarted, "ROOT", self.root), \
                mock.patch.object(restarted.time, "time", return_value=server.time.time() + 1):
            self.assertNotEqual(restarted.request_play(self.SID[:8])[1]["id"], seen)

    def test_an_unclaimed_request_expires_so_a_later_page_stays_quiet(self):
        self.entry("20990101-000001-aaaaaa", self.SID, 1, status="ready", audio="a.mp3")
        rid = self.call("/api/play", {"chat": self.SID[:8]})[1]["id"]
        with mock.patch.object(server.time, "time", return_value=server.time.time() + server.PLAY_TTL + 1):
            self.assertNotIn("play", self.call("/api/entries")[1])
            self.assertEqual(self.call(f"/api/play?id={rid}")[1]["state"], "expired")
            self.assertEqual(self.call("/api/play/claim", {"id": rid})[0], 409)

    def test_the_page_looks_for_a_request_on_every_new_feed(self):
        self.assertIn("autoPump();playAsked()}", server.PAGE)


@unittest.skipUnless(NODE or os.environ.get("CI"), "node is not installed")  # CI must run these
class PlayLatestPage(unittest.TestCase):
    """The page's own play-latest code (playAsked, play, setWant, tryWant, cut from the served page
    and run in node). Only the browser is stood in: the audio element, the network, the DOM."""
    ENTRY = "20990101-000001-aaaaaa"
    BROWSER = """
const setTimeout=f=>f(),setInterval=()=>1,clearInterval=()=>{};
let wantPlay=null,wantTick=0,wantTry=0,playLoading=0,sounding=false,cur=null,queue=['older'],filter='x',view='',want='',conv=null,data;
const paintWant=()=>{},heard={},dur=()=>0,$=()=>({textContent:'',classList:{remove(){}}});
let buttons=[],clips={},audioMode='ok',fetchMode='ok',claimOk=true;const posted=[];
const document={hidden:false,querySelectorAll:()=>buttons};
const navigator={userActivation:{hasBeenActive:true}};
const location={pathname:'/'},history={pushState:(s,t,p)=>{location.pathname=p}};
const render=()=>{};
const clipUrl=f=>clips[f]||'',fetchClip=async f=>fetchMode==='ok'?(clips[f]='blob:'+f):'';
const audio={src:'',paused:true,addEventListener(){},play(){return audioMode==='ok'?Promise.resolve():Promise.reject(Object.assign(new Error(audioMode),{name:audioMode}))}};
const post=async(path,body)=>{posted.push([path,JSON.parse(body)]);return{ok:path!=='/api/play/claim'||claimOk}};
"""

    def run_page(self, entry, setup=""):
        page = server.PAGE
        cut = lambda a, b: page[page.index(a):page.index(b)]
        path = page[page.index("const slugify="):page.index("\n", page.index("const chatPath="))] + "\n"
        code = (self.BROWSER + path + cut("function setWant(w)", "function chosenSet(")
                + cut("async function play(key,file,label)", "// Only a button whose")
                + cut("let playSeen=0;", "window.addEventListener('popstate'"))
        data = {"chats": [{"id": "chat-full-id", "short": "abcdef12", "title": "Fix the build!"}], "entries": [dict(entry, id=self.ENTRY)],
                "play": {"id": 7, "chat": "abcdef12", "entry": self.ENTRY}}
        js = ("(async()=>{" + code + f"\ndata={json.dumps(data)};" + setup + "\nawait playAsked();"
              "process.stdout.write(JSON.stringify({posted,view,filter,path:location.pathname,"
              "cur:cur&&cur.key,want:wantPlay&&wantPlay.key,queue}))})()")
        out = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        return json.loads(out.stdout)

    READY = {"status": "ready", "audio": "20990101-000001-aaaaaa.mp3", "title": "Done"}

    def test_a_ready_clip_opens_its_chat_and_plays(self):
        out = self.run_page(self.READY)
        self.assertEqual(out["posted"], [["/api/play/claim", {"id": 7}], ["/api/play/result", {"id": 7, "state": "playing"}]])
        self.assertEqual((out["view"], out["filter"], out["path"], out["cur"], out["queue"]),
                         ("chat-full-id", "all", "/c/fix-the-build-abcdef12", self.ENTRY, []))

    def test_a_page_that_loses_the_claim_does_nothing(self):
        out = self.run_page(self.READY, "claimOk=false;")
        self.assertEqual(out["posted"], [["/api/play/claim", {"id": 7}]])
        self.assertEqual((out["view"], out["cur"], out["path"]), ("", None, "/"))

    def test_sound_the_browser_refuses_is_reported_as_blocked(self):
        out = self.run_page(self.READY, "audioMode='NotAllowedError';")
        self.assertEqual(out["posted"][-1], ["/api/play/result", {"id": 7, "state": "blocked"}])
        out = self.run_page(self.READY, "audioMode='NotSupportedError';")  # a broken clip, not the browser's sound rule
        self.assertEqual(out["posted"][-1], ["/api/play/result", {"id": 7, "state": "failed"}])

    def test_a_clip_that_will_not_load_is_reported_as_failed(self):
        out = self.run_page(self.READY, "fetchMode='down';")
        self.assertEqual(out["posted"][-1], ["/api/play/result", {"id": 7, "state": "failed"}])

    def test_a_clip_still_voicing_stays_queued_while_its_chat_loads(self):
        out = self.run_page({"status": "voicing", "audio": "20990101-000001-aaaaaa.mp3"}, "conv={ready:false};")
        self.assertEqual(out["posted"][-1], ["/api/play/result", {"id": 7, "state": "queued"}])
        self.assertEqual(out["want"], self.ENTRY, "the chat view was still loading, so its button wasn't drawn yet")

    def test_a_queued_clip_is_dropped_once_its_chat_is_left(self):
        out = self.run_page({"status": "voicing", "audio": "20990101-000001-aaaaaa.mp3"}, "conv={ready:true};")
        self.assertIsNone(out["want"])

    def test_the_same_request_is_handled_once(self):
        out = self.run_page(self.READY, "playSeen=7;")
        self.assertEqual(out["posted"], [])

    def test_an_unclicked_page_hidden_during_its_wait_leaves_it(self):
        out = self.run_page(self.READY, "navigator.userActivation.hasBeenActive=false;document.hidden=true;")
        self.assertEqual(out["posted"], [])


if __name__ == "__main__":
    unittest.main()
