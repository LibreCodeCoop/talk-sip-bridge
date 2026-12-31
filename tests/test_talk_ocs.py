# talk-sip-bridge - tests/test_talk_ocs.py
# The OCS call sequence, with nothing on the other end.
#
#   Copyright (C) 2026 Thorsten Schnebeck <thorsten.schnebeck@gmx.net>
#   Produced by Thorsten Schnebeck - the idea, the decisions, the testing.
#   Written by Anthropic Claude Opus 5 - AI generated content.
#
#   Free software under the GNU General Public License, version 3 or later.
#   There is no warranty, to the extent permitted by law. The full text is
#   in LICENSES/GPL-3.0-or-later.txt.
#
# SPDX-FileCopyrightText: (C) 2026 Thorsten Schnebeck <thorsten.schnebeck@gmx.net>
# SPDX-FileContributor: Anthropic Claude Opus 5 (AI generated content)
# SPDX-License-Identifier: GPL-3.0-or-later

"""The OCS call sequence, with nothing on the other end.

No network: a fake opener records every request the module would send, so
the order and shape of the sequence can be asserted. The order is not
cosmetic - joining the call before establishing a room session is rejected
with 404, which is how this sequence came to look the way it does.
"""
import asyncio
import io
import json
import threading
import time
import unittest
import urllib.error
from unittest import mock
from xml.sax.saxutils import escape

from tests.support import StubLine, needs_media_stack
from tests.support import env  # noqa: F401  (imported first: sets the environment talk_ocs needs)
import talk_ocs

ROOM = "room-token"
USER = "lobby"
PASSWORD = "app-password"
API = "/ocs/v2.php/apps/spreed/api/v4"


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


class RecordingOpener:
    """Stands in for urllib's opener: records requests, replies from a
    scripted list, and can be told to fail at a given step."""

    def __init__(self, replies=None, fail_at=None, error=None):
        self.requests = []
        self.replies = list(replies or [])
        self.fail_at = fail_at
        self.error = error or urllib.error.URLError("boom")

    def open(self, req, timeout=None):
        self.requests.append({
            "method": req.get_method(),
            "url": req.full_url,
            "body": json.loads(req.data) if req.data else None,
            "headers": {k.lower(): v for k, v in req.header_items()},
            "timeout": timeout,
        })
        if self.fail_at is not None and len(self.requests) == self.fail_at:
            raise self.error
        payload = self.replies.pop(0) if self.replies else {"ocs": {"data": {}}}
        return FakeResponse(json.dumps(payload).encode())

    @property
    def paths(self):
        return [r["url"].split("/ocs/v2.php/apps/spreed/api/v4")[-1] for r in self.requests]

    @property
    def calls(self):
        return [(r["method"], p) for r, p in zip(self.requests, self.paths, strict=True)]


def join_reply(session_id="session-1"):
    return {"ocs": {"data": {"sessionId": session_id}}}


def participants_reply(*attendees):
    return {"ocs": {"data": list(attendees)}}


def attendee(actor_id, attendee_id, actor_type="users"):
    return {"actorType": actor_type, "actorId": actor_id, "attendeeId": attendee_id}


class StartRingTest(unittest.TestCase):
    def ring(self, opener):
        with env(), mock.patch("urllib.request.build_opener", return_value=opener):
            entered, session_id = talk_ocs.enter_room(ROOM, USER, PASSWORD)
            if entered is None:
                return None, None
            return talk_ocs.start_ring(entered, ROOM, USER, PASSWORD), session_id

    def test_the_room_session_is_established_before_the_call_is_joined(self):
        """Reversing these two gets a 404 from Talk's RequireParticipant
        check - confirmed live."""
        opener = RecordingOpener([join_reply(), {}, participants_reply()])
        self.ring(opener)
        self.assertEqual(opener.calls[0], ("POST", f"/room/{ROOM}/participants/active"))
        self.assertEqual(opener.calls[1], ("POST", f"/call/{ROOM}"))

    def test_joining_the_call_announces_being_in_it(self):
        opener = RecordingOpener([join_reply(), {}, participants_reply()])
        self.ring(opener)
        self.assertEqual(opener.requests[1]["body"], {"flags": 1})

    def test_the_room_session_id_is_returned_so_it_can_be_excluded_later(self):
        """The signaling server broadcasts this session joining the call to
        everyone including the bridge, which must not mistake its own ring
        for somebody answering."""
        opener = RecordingOpener([join_reply("ring-session"), {}, participants_reply()])
        _, session_id = self.ring(opener)
        self.assertEqual(session_id, "ring-session")

    def test_every_request_carries_the_ocs_header_and_credentials(self):
        opener = RecordingOpener([join_reply(), {}, participants_reply()])
        self.ring(opener)
        for request in opener.requests:
            self.assertEqual(request["headers"].get("Ocs-apirequest".lower()), "true")
            self.assertTrue(request["headers"].get("authorization", "").startswith("Basic "))

    def test_an_unreachable_server_is_reported_rather_than_raised(self):
        """A call that cannot ring must not take down the message loop."""
        opener = RecordingOpener(fail_at=1)
        self.assertEqual(self.ring(opener), (None, None))

    def test_no_credentials_means_no_requests_at_all(self):
        opener = RecordingOpener()
        with env(), mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertEqual(talk_ocs.enter_room(ROOM, "", ""), (None, None))
        self.assertEqual(opener.requests, [])

    def test_no_answer_in_time_may_still_be_a_ringing_room(self):
        """Talk answers once every device has been notified. Somebody picked
        up in Talk while the bridge had stopped waiting for them."""
        for error in (TimeoutError("read"), urllib.error.URLError(TimeoutError("connect")),
                      urllib.error.HTTPError("url", 504, "Gateway Timeout", {}, None)):
            with self.subTest(repr(error)):
                opener = RecordingOpener([join_reply()], fail_at=2, error=error)
                self.assertEqual(self.ring(opener), (True, "session-1"))
                self.assertEqual(opener.requests[1]["timeout"], 30)

    def test_a_refused_call_is_not_a_ringing_room(self):
        for code in (400, 403, 404):
            with self.subTest(code):
                opener = RecordingOpener([join_reply()], fail_at=2,
                                         error=urllib.error.HTTPError("url", code, "no", {}, None))
                self.assertEqual(self.ring(opener), (False, "session-1"))


class RingEveryoneTest(unittest.TestCase):
    PEOPLE = participants_reply(attendee("user-a", 11), attendee(USER, 12), attendee("user-b", 14),
                                attendee("guest", 13, actor_type="guests"))

    def ring(self, opener, **kwargs):
        with env(), mock.patch("urllib.request.build_opener", return_value=opener), \
                mock.patch("builtins.print") as printed:
            talk_ocs.ring_everyone(ROOM, USER, PASSWORD, **kwargs)
        return " ".join(str(c.args[0]) for c in printed.call_args_list)

    def test_real_users_are_rung_individually_except_the_ringing_account(self):
        """Joining the call alone leaves a stale client painting an
        incoming-call screen that does nothing, so each attendee is rung."""
        opener = RecordingOpener([self.PEOPLE])
        self.ring(opener)
        self.assertCountEqual(opener.calls[1:], [("POST", f"/call/{ROOM}/ring/11"),
                                                 ("POST", f"/call/{ROOM}/ring/14")])

    def test_nobody_waits_for_somebody_elses_notification(self):
        both = threading.Barrier(2, timeout=5)

        class Meeting(RecordingOpener):
            def open(self, req, timeout=None):
                if "/ring/" in req.full_url:
                    both.wait()   # breaks unless the other ring is under way too
                return super().open(req, timeout)

        opener = Meeting([self.PEOPLE])
        self.ring(opener)
        self.assertEqual(len(opener.calls), 3)

    def test_a_failure_to_ring_one_does_not_keep_the_others_from_ringing(self):
        opener = RecordingOpener([self.PEOPLE], fail_at=2,
                                 error=urllib.error.HTTPError("u", 400, "Bad", {}, io.BytesIO(b"dnd")))
        said = self.ring(opener)
        self.assertEqual(len(opener.calls), 3)
        self.assertIn("Could not ring", said)
        self.assertIn("Rang", said)

    def test_a_call_that_is_over_rings_nobody(self):
        opener = RecordingOpener([self.PEOPLE])
        self.ring(opener, wanted=lambda: False)
        self.assertEqual(len(opener.calls), 1)

    def test_an_unreachable_server_is_reported_rather_than_raised(self):
        self.assertIn("Could not list", self.ring(RecordingOpener(fail_at=1, error=urllib.error.URLError("x"))))


class NameRoomTest(unittest.TestCase):
    def name(self, opener, name="Call from +4930123"):
        with env(), mock.patch("urllib.request.build_opener", return_value=opener), \
                mock.patch("builtins.print") as printed:
            result = talk_ocs.name_room(ROOM, USER, PASSWORD, name)
        return result, " ".join(str(c.args[0]) for c in printed.call_args_list)

    def test_the_room_is_renamed_once_and_not_put_back(self):
        """Each change is a line in the conversation."""
        opener = RecordingOpener()
        self.assertTrue(self.name(opener)[0])
        self.assertEqual(opener.calls, [("PUT", f"/room/{ROOM}")])
        self.assertEqual(opener.requests[0]["body"], {"roomName": "Call from +4930123"})

    def test_it_waits_less_than_the_requests_the_call_depends_on(self):
        opener = RecordingOpener()
        self.name(opener)
        self.assertLessEqual(opener.requests[0]["timeout"], 2)

    def test_a_name_talk_would_refuse_for_its_length_is_cut(self):
        opener = RecordingOpener()
        self.name(opener, "x" * 300)
        self.assertEqual(len(opener.requests[0]["body"]["roomName"]), 255)

    def test_failing_is_reported_and_not_raised(self):
        for error in (urllib.error.URLError("down"), TimeoutError(),
                      urllib.error.HTTPError("u", 500, "Oops", {}, io.BytesIO(b""))):
            with self.subTest(error=error):
                named, said = self.name(RecordingOpener(fail_at=1, error=error))
                self.assertFalse(named)
                self.assertIn("Could not rename room", said)

    def test_missing_moderator_rights_are_named_as_the_reason(self):
        error = urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b""))
        self.assertIn("moderator", self.name(RecordingOpener(fail_at=1, error=error))[1])


class WriteCallerTest(unittest.TestCase):
    def write(self, text, **opener):
        opener = RecordingOpener(**opener)
        with env(), mock.patch("urllib.request.build_opener", return_value=opener), \
                mock.patch("builtins.print") as printed:
            talk_ocs.write_caller(ROOM, USER, PASSWORD, text)
        return opener.requests[0], " ".join(str(c.args[0]) for c in printed.call_args_list)

    def test_it_is_a_message_that_notifies_nobody(self):
        sent, _ = self.write("Call from +4930123")
        self.assertTrue(sent["url"].endswith(f"/ocs/v2.php/apps/spreed/api/v1/chat/{ROOM}"))
        self.assertEqual(sent["body"], {"message": "Call from +4930123", "silent": True})

    def test_a_name_from_an_address_book_is_only_text(self):
        sent, _ = self.write('Call from @all **M_aria** [x](https://a.example) `<b>`\n# (Example), +4930123')
        self.assertEqual(sent["body"]["message"],
                         "Call from all M aria x (https a.example) b (Example), +4930123")

    def test_a_long_one_is_cut(self):
        self.assertEqual(len(self.write("x" * 300)[0]["body"]["message"]), 255)

    def test_failing_is_reported_without_the_caller(self):
        _, said = self.write("Call from +4930123", fail_at=1, error=urllib.error.URLError("down"))
        self.assertIn("Could not write", said)
        self.assertNotIn("4930123", said)


EVERYONE = ("everyone", True)


@needs_media_stack
class RingOrderTest(unittest.TestCase):
    """InboundCalls.ring, with everything that would reach a server
    replaced by a note of when it was called."""

    CALL = "call-1"
    KNOWN = '"Somebody" <sip:+4930123@192.0.2.1>;tag=1'

    def ring(self, caller, hang_up_while_naming=False, known_as="", while_starting=None, starts=True, **line):
        import inbound_call
        from call import INBOUND, Call
        sessions = {self.CALL: Call(sip_call_id=self.CALL, kind=INBOUND, number=caller)}
        client = mock.Mock(_call_sessions=sessions, _call_sessions_lock=threading.Lock())
        client.ws.send = mock.AsyncMock()
        client._room_joined_event.wait = mock.AsyncMock()
        client.call_manager.line = StubLine(default_room_token=ROOM, notify_user=USER,
                                            notify_app_password=PASSWORD, **line)
        happened = []

        def name_room(roomid, user, password, name):
            happened.append(name)
            if hang_up_while_naming:
                sessions.clear()
            return False

        def start_ring(*args):
            happened.append("ring")
            if while_starting:
                while_starting(sessions)
            return starts

        def ring_everyone(roomid, user, password, wanted):
            happened.append(("everyone", wanted()))

        with mock.patch.object(talk_ocs, "name_room", name_room), \
                mock.patch.object(talk_ocs, "enter_room", lambda *a: (object(), "session")), \
                mock.patch.object(talk_ocs, "start_ring", start_ring), \
                mock.patch.object(talk_ocs, "stop_ring", lambda *a: happened.append("stop")), \
                mock.patch.object(talk_ocs, "write_caller", lambda *a: happened.append(("wrote", a[-1]))), \
                mock.patch.object(talk_ocs, "ring_everyone", ring_everyone):
            calls = inbound_call.InboundCalls(client)
            calls.contacts = mock.Mock()
            calls.contacts.name_for.return_value = known_as
            asyncio.run(calls.ring(self.CALL, caller))
        return happened

    def test_the_room_has_its_name_before_anybody_is_rung(self):
        """The notification keeps the name it was sent with. And the fake
        reports failure, which must not cost the ringing."""
        self.assertEqual(self.ring(self.KNOWN, ring_room_name="Call from {caller}"),
                         ["Call from +4930123", "ring", EVERYONE])

    def test_a_withheld_number_is_said_to_be_one(self):
        self.assertEqual(self.ring("<sip:anonymous@anonymous.invalid>",
                                   ring_room_name="Call from {caller}", unknown_caller="nobody"),
                         ["Call from nobody", "ring", EVERYONE])

    def test_nothing_is_renamed_unless_asked_for(self):
        self.assertEqual(self.ring(self.KNOWN), ["ring", EVERYONE])

    def test_a_known_caller_is_named_beside_their_number(self):
        """The number is what one calls back, and the only part of this
        that did not come out of an address book."""
        self.assertEqual(self.ring(self.KNOWN, known_as="Maria (Example)",
                                   ring_room_name="Call from {caller}"),
                         ["Call from Maria (Example), +4930123", "ring", EVERYONE])

    def test_a_withheld_number_is_not_looked_up(self):
        self.assertEqual(self.ring("<sip:anonymous@anonymous.invalid>", known_as="Maria",
                                   ring_room_name="Call from {caller}"),
                         ["Call from unknown number", "ring", EVERYONE])

    def test_a_caller_who_gives_up_meanwhile_does_not_ring(self):
        self.assertEqual(self.ring(self.KNOWN, hang_up_while_naming=True,
                                   ring_room_name="Call from {caller}"), ["Call from +4930123"])

    def test_the_line_in_the_conversation_follows_the_start_of_the_call(self):
        happened = self.ring(self.KNOWN, known_as="Maria", ring_room_name="Call from {caller}",
                             ring_chat_message=True)
        self.assertEqual(happened[:2], ["Call from Maria, +4930123", "ring"])
        self.assertCountEqual(happened[2:], [EVERYONE, ("wrote", "Call from Maria, +4930123")])

    def test_nobody_else_is_rung_for_a_call_that_is_over(self):
        def answered(sessions):
            sessions[self.CALL].waiting_for_accept = False
        for what, happens in (("given up", dict.clear), ("answered", answered)):
            with self.subTest(what):
                self.assertEqual(self.ring(self.KNOWN, while_starting=happens), ["ring", ("everyone", False)])

    def test_a_refused_ring_leaves_the_room_again(self):
        self.assertEqual(self.ring(self.KNOWN, starts=False, ring_chat_message=True), ["ring", "stop"])


@needs_media_stack
class SlowStartTest(unittest.TestCase):
    """What the room does while Talk is still busy starting the call."""

    CALL = "call-1"

    def ring(self, *steps):
        """Rings, and plays the steps before Talk answers: a session that
        enters the call, or None for the caller hanging up."""
        import inbound_call
        from call import INBOUND, Call
        from room_presence import RoomPresence
        from room_state import RoomCallState
        from talk_client import TalkClient
        sessions = {self.CALL: Call(sip_call_id=self.CALL, kind=INBOUND, number="1", roomid=ROOM)}
        happened, later = [], []

        async def scenario():
            loop = asyncio.get_running_loop()
            client = mock.Mock(_call_sessions=sessions, _call_sessions_lock=threading.Lock(),
                               own_sessionid="bridge", _room_call=RoomCallState())
            client.ws.send = mock.AsyncMock()
            client._room_joined_event.wait = mock.AsyncMock()
            client._entry_roomid.return_value = ROOM
            client.run_later = lambda coro, label: later.append(asyncio.ensure_future(coro))
            client.call_manager.line = StubLine(default_room_token=ROOM, notify_user=USER,
                                                notify_app_password=PASSWORD)
            client.call_manager.answer = lambda: happened.append("answered")
            client.presence.leave = mock.AsyncMock()
            client.inbound = inbound_call.InboundCalls(client)
            presence = RoomPresence(client)
            await presence.updated({"users": []})

            def start_ring(*args):
                for step in steps:
                    coro = (TalkClient._teardown_call(client, self.CALL, ROOM) if step is None else
                            presence.updated({"changed": [{"sessionId": step, "inCall": 1}]}))
                    asyncio.run_coroutine_threadsafe(coro, loop).result(5)
                happened.append("started")
                return True

            with mock.patch.object(talk_ocs, "enter_room", lambda *a: (object(), "ring-session")), \
                    mock.patch.object(talk_ocs, "start_ring", start_ring), \
                    mock.patch.object(talk_ocs, "ring_everyone", lambda *a: None), \
                    mock.patch.object(talk_ocs, "stop_ring", lambda *a: happened.append("stopped")):
                await client.inbound.ring(self.CALL, "<sip:1@192.0.2.1>")
                await asyncio.gather(*later)

        asyncio.run(scenario())
        return happened

    def test_the_bridge_does_not_answer_its_own_ring(self):
        self.assertEqual(self.ring("ring-session"), ["started"])

    def test_somebody_who_picks_up_is_answered_at_once(self):
        """And the ring is stopped only after it has started."""
        self.assertEqual(self.ring("ring-session", "human"), ["answered", "started", "stopped"])

    def test_a_caller_who_gives_up_has_the_ring_stopped_after_it_started(self):
        self.assertEqual(self.ring("ring-session", None), ["started", "stopped"])


@needs_media_stack
class LeftoverSessionTest(unittest.TestCase):
    """A session of the notify account that nobody is behind any more."""

    def in_call(self, user, age):
        import room_presence
        client = mock.Mock()
        client.call_manager.line = StubLine(notify_user=USER)
        update = {"users": [{"sessionId": "s", "inCall": 1, "userId": user, "lastPing": time.time() - age}],
                  "changed": [{"sessionId": "t", "inCall": 1}]}
        seen = room_presence.RoomPresence(client).without_leftovers(update)
        self.assertEqual(seen["changed"], update["changed"])
        return bool(seen["users"][0]["inCall"])

    def test_only_the_accounts_own_silent_session_is_not_in_the_call(self):
        self.assertFalse(self.in_call(USER, age=600))
        self.assertTrue(self.in_call(USER, age=10), "somebody may answer with this account")
        self.assertTrue(self.in_call("somebody", age=600))


@needs_media_stack
class IdleRoomNameTest(unittest.TestCase):
    """The room is called after a caller only while that call lasts."""

    def run_calls(self, scenario, **line):
        import inbound_call
        from talk_client import TalkClient
        named = []
        client = mock.Mock(_call_sessions={}, _call_sessions_lock=threading.Lock())
        client.ws.send = mock.AsyncMock()
        client._room_joined_event.wait = mock.AsyncMock()
        client.presence.leave = mock.AsyncMock()
        client.call_manager.line = StubLine(default_room_token=ROOM, notify_user=USER, notify_app_password=PASSWORD,
                                            **{"ring_room_name": "Call from {caller}", "idle_room_name": "Telephone", **line})

        async def main():
            client.run_later = lambda coro, label: asyncio.ensure_future(coro)
            client.inbound = inbound_call.InboundCalls(client)
            with mock.patch.object(talk_ocs, "name_room", lambda *a, **k: named.append(a[3])), \
                    mock.patch.object(talk_ocs, "enter_room", lambda *a: (object(), "session")), \
                    mock.patch.object(talk_ocs, "start_ring", lambda *a: True), \
                    mock.patch.object(talk_ocs, "ring_everyone", lambda *a: None), \
                    mock.patch.object(talk_ocs, "end_room_call", lambda *a: None), \
                    mock.patch.object(talk_ocs, "stop_ring", lambda *a: None):
                await scenario(client, lambda call_id: TalkClient._teardown_call(client, call_id, ROOM))

        asyncio.run(main())
        return named

    @staticmethod
    async def ring(client, call_id, number):
        from call import INBOUND, Call
        client._call_sessions[call_id] = Call(sip_call_id=call_id, kind=INBOUND, number=number)
        await client.inbound.ring(call_id, f"<sip:{number}@192.0.2.1>")

    def test_the_name_comes_back_when_the_call_is_over(self):
        for answered in (False, True):
            async def scenario(client, end, answered=answered):
                await self.ring(client, "a", "111")
                client._call_sessions["a"].waiting_for_accept = not answered
                await end("a")
            with self.subTest(answered=answered):
                self.assertEqual(self.run_calls(scenario), ["Call from 111", "Telephone"])

    def test_the_name_of_the_next_caller_is_left_alone(self):
        async def scenario(client, end):
            await self.ring(client, "a", "111")
            await self.ring(client, "b", "222")
            await end("a")
            await end("b")
        self.assertEqual(self.run_calls(scenario), ["Call from 111", "Call from 222", "Telephone"])

    def test_starting_gives_the_room_its_name_back(self):
        async def scenario(client, end):
            await client.inbound.restore_room_name()
        self.assertEqual(self.run_calls(scenario), ["Telephone"])

    def test_without_a_name_for_it_the_room_keeps_the_callers(self):
        async def scenario(client, end):
            await client.inbound.restore_room_name()
            await self.ring(client, "a", "111")
            await end("a")
        self.assertEqual(self.run_calls(scenario, idle_room_name=""), ["Call from 111"])


class StopRingTest(unittest.TestCase):
    def test_the_call_is_left_before_the_room(self):
        opener = RecordingOpener()
        with env():
            talk_ocs.stop_ring(opener, ROOM, USER, PASSWORD)
        self.assertEqual(opener.calls, [
            ("DELETE", f"/call/{ROOM}"),
            ("DELETE", f"/room/{ROOM}/participants/active"),
        ])

    def test_leaving_affects_only_this_participant(self):
        opener = RecordingOpener()
        with env():
            talk_ocs.stop_ring(opener, ROOM, USER, PASSWORD)
        self.assertEqual(opener.requests[0]["body"], {"all": False})


def room_reply(has_call):
    return {"ocs": {"data": {"token": ROOM, "hasCall": has_call}}}


class EndRoomCallTest(unittest.TestCase):
    def end(self, opener):
        with env(), mock.patch("urllib.request.build_opener", return_value=opener):
            talk_ocs.end_room_call(ROOM, USER, PASSWORD)

    def test_the_call_is_ended_for_everyone(self):
        """Left running, the person who answered sits in a call whose phone
        is gone, and Talk plays its waiting tone at them."""
        opener = RecordingOpener(replies=[{}, {}, room_reply(False), {}])
        self.end(opener)
        self.assertEqual(opener.calls, [
            ("POST", f"/room/{ROOM}/participants/active"),
            ("DELETE", f"/call/{ROOM}"),
            ("GET", f"/room/{ROOM}"),
            ("DELETE", f"/room/{ROOM}/participants/active"),
        ])

    def test_all_travels_in_the_body_where_talk_reads_it(self):
        """As a query parameter it is ignored, and ignoring it means only
        this participant leaves - which looks exactly like success."""
        opener = RecordingOpener(replies=[{}, {}, room_reply(False), {}])
        self.end(opener)
        leave = opener.requests[1]
        self.assertEqual(leave["body"], {"all": True})
        self.assertNotIn("all=", leave["url"])

    def test_a_call_that_is_still_running_is_reported_as_such(self):
        """Talk answers 200 whether it ended the call or only left it, so
        the room is asked afterwards. Without moderator rights this is the
        normal outcome, and it has to be visible."""
        opener = RecordingOpener(replies=[{}, {}, room_reply(True), {}])
        with mock.patch("builtins.print") as printed:
            self.end(opener)
        said = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("still running", said)
        self.assertIn("moderator", said)

    def test_the_session_is_left_even_when_the_call_could_not_be_ended(self):
        """Staying joined would leave the bridge account in the room."""
        opener = RecordingOpener(replies=[{}, {}, room_reply(True), {}])
        self.end(opener)
        self.assertEqual(opener.calls[-1], ("DELETE", f"/room/{ROOM}/participants/active"))

    def test_a_room_that_does_not_say_is_not_reported_as_a_failure(self):
        opener = RecordingOpener(replies=[{}, {}, {"ocs": {"data": {}}}, {}])
        with mock.patch("builtins.print") as printed:
            self.end(opener)
        said = " ".join(str(c.args[0]) for c in printed.call_args_list)
        self.assertIn("Ended the call", said)

    def test_missing_moderator_rights_are_survived(self):
        """Older servers refuse with 403 instead of falling through."""
        opener = RecordingOpener(
            fail_at=2, error=urllib.error.HTTPError("u", 403, "Forbidden", {}, io.BytesIO(b"no")))
        with env(), mock.patch("urllib.request.build_opener", return_value=opener):
            talk_ocs.end_room_call(ROOM, USER, PASSWORD)  # must not raise


def card(*lines):
    return "\r\n".join(("BEGIN:VCARD", "VERSION:3.0", *lines, "END:VCARD", ""))


class ReadCardTest(unittest.TestCase):
    def test_the_parts_that_are_used(self):
        self.assertEqual(
            talk_ocs.read_card(card("FN:Maria Silva", "ORG:Example\\, Inc.;Sales",
                                    'item1.TEL;TYPE="cell,voice":+55 21 98888-0000',
                                    "TEL;VALUE=uri;TYPE=home:tel:+49-30-123456")),
            ("Maria Silva", "Example, Inc.", ["+55 21 98888-0000", "tel:+49-30-123456"]))

    def test_a_folded_line_is_one_line(self):
        self.assertEqual(talk_ocs.read_card(card("FN:Maria", "  Silva"))[0], "Maria Silva")

    def test_a_company_without_a_person_goes_by_its_own_name(self):
        self.assertEqual(talk_ocs.read_card(card("FN:", "ORG:Example"))[0], "Example")

    def test_a_name_is_one_short_line_of_visible_text(self):
        """Somebody else wrote it, and it ends up in front of everybody in
        the room. U+202E turns the writing around it backwards."""
        name = talk_ocs.read_card(card("FN:Ma\u202eria\\n\x07Silva " + "x" * 300))[0]
        self.assertTrue(name.startswith("Ma ria Silva x"))
        self.assertLessEqual(len(name), talk_ocs.MAX_NAME_LENGTH)


HOME = "/cloud/remote.php/dav/addressbooks/users/lobby/"


class DavServer:
    """Stands in for urllib's opener on the address book side."""

    def __init__(self, **books):
        self.books = books
        self.down = set()
        self.requests = []

    def open(self, req, timeout=None):
        path = req.full_url.removeprefix("https://nextcloud.example")
        self.requests.append((req.get_method(), path))
        name = path.removeprefix(HOME).strip("/")
        if name in self.down:
            raise urllib.error.URLError("down")
        if req.get_method() == "PROPFIND":
            entries = "".join(
                f"<d:response><d:href>{href}</d:href><d:propstat><d:prop><d:resourcetype><d:collection/>"
                f"{kind}</d:resourcetype></d:prop></d:propstat></d:response>"
                for href, kind in [(HOME, ""), ("/elsewhere/", "<c:addressbook/>")]
                + [(f"{HOME}{book}/", "<c:addressbook/>") for book in self.books])
        else:
            entries = "".join(
                f"<d:response><d:href>x.vcf</d:href><d:propstat><d:prop><c:address-data>{escape(text)}"
                f"</c:address-data></d:prop></d:propstat></d:response>" for text in self.books[name])
        return FakeResponse(('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:" '
                             'xmlns:c="urn:ietf:params:xml:ns:carddav">' + entries
                             + "</d:multistatus>").encode())


class ContactDirectoryTest(unittest.TestCase):
    MARIA = card("FN:Maria", "ORG:Example", "TEL:(21) 98888-0000")
    CALLER = "+5521988880000"

    def directory(self, server):
        directory = talk_ocs.ContactDirectory(StubLine(
            notify_user=USER, notify_app_password=PASSWORD, country_code="55", area_code="21"))
        self.refresh(directory, server)
        return directory

    def refresh(self, directory, server):
        with mock.patch.object(talk_ocs.config, "backend_url", "https://nextcloud.example/cloud/"), \
                mock.patch("urllib.request.build_opener", return_value=server), \
                mock.patch("builtins.print") as printed:
            directory.refresh()
        return " ".join(str(c.args[0]) for c in printed.call_args_list)

    def named(self, *cards):
        return self.directory(DavServer(shared=cards)).name_for(self.CALLER)

    def test_a_caller_is_named_with_their_organisation(self):
        self.assertEqual(self.named(self.MARIA), "Maria (Example)")

    def test_a_number_nobody_has_gets_no_name(self):
        self.assertEqual(self.named(card("FN:Maria", "TEL:(21) 97777-0000")), "")

    def test_the_same_person_in_two_books_is_one_person(self):
        self.assertEqual(self.named(self.MARIA, card("FN:maria", "TEL:+5521988880000")), "Maria (Example)")

    def test_a_shared_number_is_named_after_what_its_owners_share(self):
        self.assertEqual(self.named(self.MARIA, card("FN:Jose", "ORG:Example", "TEL:98888-0000")), "Example")

    def test_a_number_of_strangers_is_named_after_none_of_them(self):
        for other in ("ORG:Another", "NOTE:none"):
            with self.subTest(other=other):
                self.assertEqual(self.named(self.MARIA, card("FN:Jose", other, "TEL:98888-0000")), "")

    def test_only_the_accounts_own_address_books_are_read(self):
        server = DavServer(one=[], two=[])
        self.directory(server)
        self.assertEqual(server.requests, [("PROPFIND", HOME), ("REPORT", HOME + "one/"),
                                           ("REPORT", HOME + "two/")])

    def test_a_changed_contact_is_picked_up(self):
        server = DavServer(shared=[self.MARIA])
        directory = self.directory(server)
        server.books["shared"] = [self.MARIA.replace("FN:Maria", "FN:Ana")]
        self.refresh(directory, server)
        self.assertEqual(directory.name_for(self.CALLER), "Ana (Example)")

    def test_an_address_book_no_longer_shared_is_forgotten(self):
        server = DavServer(shared=[self.MARIA])
        directory = self.directory(server)
        del server.books["shared"]
        self.refresh(directory, server)
        self.assertEqual(directory.name_for(self.CALLER), "")

    def test_what_was_read_last_outlives_an_outage(self):
        for part in ("", "shared"):
            with self.subTest(down=part or "everything"):
                server = DavServer(shared=[self.MARIA])
                directory = self.directory(server)
                server.down.add(part)
                self.refresh(directory, server)
                self.assertEqual(directory.name_for(self.CALLER), "Maria (Example)")

    def test_the_same_news_is_told_once_and_without_names(self):
        server = DavServer(shared=[self.MARIA])
        directory = talk_ocs.ContactDirectory(StubLine(notify_user=USER, notify_app_password=PASSWORD))
        said = self.refresh(directory, server)
        self.assertIn("1 contacts", said)
        self.assertNotIn("Maria", said)
        self.assertEqual(self.refresh(directory, server), "")


class RequestTest(unittest.TestCase):
    def test_a_body_makes_it_a_json_request(self):
        opener = RecordingOpener()
        talk_ocs.request(opener, "https://nc.example", "Basic x", "POST", "/p", {"flags": 1})
        self.assertEqual(opener.requests[0]["headers"].get("content-type"), "application/json")
        self.assertEqual(opener.requests[0]["body"], {"flags": 1})

    def test_without_a_body_no_content_type_is_sent(self):
        opener = RecordingOpener()
        talk_ocs.request(opener, "https://nc.example", "Basic x", "DELETE", "/p")
        self.assertIsNone(opener.requests[0]["headers"].get("content-type"))
        self.assertIsNone(opener.requests[0]["body"])

    def test_requests_do_not_wait_forever(self):
        """A caller is waiting on these; an unbounded request would hold the
        SIP side past the point where anyone is still listening."""
        opener = RecordingOpener()
        talk_ocs.request(opener, "https://nc.example", "Basic x", "GET", "/p")
        self.assertIsNotNone(opener.requests[0]["timeout"])


if __name__ == "__main__":
    unittest.main()
