# talk-sip-bridge - bridge/talk_ocs.py
# Talk's own OCS call API, for what the signaling protocol cannot express.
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

"""Talk's own OCS call API, for what the signaling protocol cannot express.

There is no ringing or accept-decline exchange for an inbound call in the
signaling protocol, so making a person's devices ring means acting as a
Talk client would: establish a room session, join the call, ring the
attendees. Joining the call without a room session first fails with 404.

Every call here is blocking HTTP and belongs on a worker thread. The room
session lives in a cookie jar, so the opener returned by enter_room has to
be handed back to stop_ring for Talk to attribute the leave correctly.
"""
import base64
import http.cookiejar
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor

from config import config
from sip_messages import number_forms

# Each is a PHP process on the server for as long as its push takes.
RINGS_AT_ONCE = 8

# As long as a caller may be expected to wait.
START_TIMEOUT = 30


def request(opener, base: str, auth_header: str, method: str, path: str, body: dict = None,
            timeout: float = 5):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"OCS-APIREQUEST": "true", "Accept": "application/json", "Authorization": auth_header}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        return resp.read()


def name_room(roomid: str, nc_user: str, nc_app_password: str, name: str, timeout: float = 2) -> bool:
    """Names the room after whoever is calling, before it rings - or, with
    IDLE_ROOM_NAME set, gives it its own name back afterwards.

    Without that setting the name is left in place. Every change of it is a line in
    the conversation, so putting the old one back would write two per call
    where one already says who rang and when; and Talk words a missed call
    with the name the room has when somebody looks, which would by then be
    the wrong one. Talk writes nothing when the name does not change.

    Best effort, and on a short leash: a caller is waiting, and a phone
    that rings under yesterday's name is better than one that does not
    ring. Needs moderator rights in the room, like ending its call does."""
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    try:
        request(urllib.request.build_opener(), base, auth_header, "PUT",
                f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}", {"roomName": name[:255]}, timeout=timeout)
        return True
    except urllib.error.HTTPError as e:
        hint = (f" - {nc_user} needs moderator rights there (occ talk:room:promote)"
                if e.code in (403, 404) else "")
        print(f"[talk] Could not rename room {roomid}: HTTP {e.code}{hint}")
    except (urllib.error.URLError, OSError) as e:
        print(f"[talk] Could not rename room {roomid}: {e!r}")
    return False


def write_caller(roomid: str, nc_user: str, nc_app_password: str, text: str):
    """Leaves a line in the conversation saying who is calling.

    Talk's own line says that this account started a call, which is the
    same for every caller, and the conversation list shows the last line
    rather than the room's name. Silent, because the call itself is what
    notifies. Best effort, and nothing waits for it.

    The text may hold a name from somebody's address book, so whatever Talk
    would read as a mention, a link or formatting is taken out."""
    text = " ".join(re.sub(r"://|[@*_~`#<>|\\\[\]\x00-\x1f]", " ", text).split())[:255]
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    try:
        request(urllib.request.build_opener(), base, auth_header, "POST",
                f"/ocs/v2.php/apps/spreed/api/v1/chat/{roomid}", {"message": text, "silent": True})
    except (urllib.error.URLError, OSError) as e:
        print(f"[talk] Could not write who is calling in room {roomid}: {e!r}")


def enter_room(roomid: str, nc_user: str, nc_app_password: str):
    """Establishes the room session that start_ring needs: joining the call
    without one fails with 404 - confirmed live, Talk's RequireParticipant
    check rejects it. The session lives in cookies, like a browser's, so
    the returned opener has to be kept for start_ring and stop_ring -
    joining a fresh session there and leaving immediately would end the
    call before anyone had a chance to answer it.

    Returns (opener, session_id), or (None, None) if the feature isn't
    configured or it failed. The signaling server broadcasts this session
    joining the call to every room member including our own internal
    client, so it has to be recognized and excluded from "a human accepted"
    detection. That can happen long before start_ring returns, which is why
    this is a step of its own."""
    if not nc_user or not nc_app_password:
        return None, None
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        joined = request(opener, base, auth_header, "POST",
                         f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}/participants/active", {}, timeout=15)
        return opener, json.loads(joined)["ocs"]["data"].get("sessionId")
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(f"[talk] Entering room {roomid} to ring it failed: {e!r}")
        return None, None


def start_ring(opener, roomid: str, nc_user: str, nc_app_password: str) -> bool:
    """Uses Talk's own OCS call-signaling API (POST .../call/{token}) to
    make the bridge's Nextcloud account one more device joining the room's
    call - confirmed live that this is what actually triggers real ringing
    (push notification, full-screen call UI) on every other device logged
    into that account or already in the room, not just a chat message or a
    custom notification.

    Returns whether the room may be ringing. Talk starts the call first and
    answers only once it has delivered the notifications, one device after
    another, so no answer in time does not mean no call: somebody picked up
    in Talk while the bridge had given up on them after five seconds."""
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    started = time.monotonic()
    try:
        request(opener, base, auth_header, "POST", f"/ocs/v2.php/apps/spreed/api/v4/call/{roomid}",
                {"flags": 1}, timeout=START_TIMEOUT)
        # Talk clients have been showing an incoming call for about this
        # long. A caller waits about twenty seconds, so how much of that
        # it takes is worth knowing on every call.
        print(f"[talk] Talk is ringing for room {roomid} ({time.monotonic() - started:.1f}s to join the call)")
        return True
    except (urllib.error.URLError, OSError) as e:
        if (isinstance(e, TimeoutError) or isinstance(getattr(e, "reason", None), TimeoutError)
                or getattr(e, "code", None) == 504):
            print(f"[talk] Talk did not say within {time.monotonic() - started:.0f}s whether room {roomid} "
                  f"is ringing, waiting for somebody to answer anyway")
            return True
        print(f"[talk] Starting Talk call ring for room {roomid} failed: {e!r}")
        return False


def ring_everyone(roomid: str, nc_user: str, nc_app_password: str, wanted=lambda: True):
    """Asks Talk to ring every real user in the room for the call that was
    just started. Joining the call alone does make Talk show an incoming
    call, but confirmed live: a client whose signaling session has gone
    stale still paints that screen and then does nothing when it is tapped -
    no session ever joins the call. This is Talk's own "ring a participant
    for the ongoing call" path and delivers a fresh call notification, which
    is what gets the app to open a live session again. Best effort: the
    join-driven ring stays in place regardless of what happens here.

    Everybody at once: Talk delivers the push notification before it
    answers, which took 2.5s a person on one server, and the last of four
    was rung when the caller had half given up. Without the cookies of the
    session that started the call, because requests sharing one may be made
    to wait for each other; Talk only asks that the account is in the call.

    `wanted` is asked before each ring, for a call that is over or answered
    by then. One that slips through is refused by Talk once this account
    has left the call."""
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    try:
        raw = request(urllib.request.build_opener(), base, auth_header, "GET",
                      f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}/participants")
        participants = json.loads(raw)["ocs"]["data"]
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(f"[talk] Could not list participants of room {roomid} to ring them: {e!r}")
        return

    def ring(participant):
        if not wanted():
            return
        who = participant.get("actorId")
        try:
            request(urllib.request.build_opener(), base, auth_header, "POST",
                    f"/ocs/v2.php/apps/spreed/api/v4/call/{roomid}/ring/{participant['attendeeId']}", {})
            print(f"[talk] Rang {who} for the call in room {roomid}")
        except urllib.error.HTTPError as e:
            # Talk refuses with "status" for do-not-disturb and stays silent
            # for someone already in the call - neither is a bridge fault.
            print(f"[talk] Could not ring {who}: HTTP {e.code} {e.read()[:200]!r}")
        except (urllib.error.URLError, OSError) as e:
            print(f"[talk] Could not ring {who}: {e!r}")

    people = [p for p in participants if p.get("actorType") == "users"
              and p.get("actorId") != nc_user and p.get("attendeeId") is not None]
    with ThreadPoolExecutor(max_workers=RINGS_AT_ONCE) as pool:
        list(pool.map(ring, people))


def end_room_call(roomid: str, nc_user: str, nc_app_password: str):
    """Ends the room's call once the phone call behind it is over.

    The room's call only exists because this bridge started it for an
    inbound call, so it has to end with that call. Without this the person
    who answered is left alone in a call with nobody on the other end, and
    any call notification that went out for it stays alive with it.

    `all` goes in the body, which is where Talk's own client puts it and
    where its controller reads it from; as a query parameter it is ignored.

    Ending it for everyone also requires moderator rights in the room. An
    account without them is not refused - Talk's leaveCall falls through to
    disconnecting just this participant and answers 200, so the bridge's
    own participant leaves and the person who answered stays in a call
    with nobody on the other end. That is why the room is asked afterwards
    whether a call is still running rather than the 200 being believed."""
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    try:
        request(opener, base, auth_header, "POST",
                          f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}/participants/active", {})
        request(opener, base, auth_header, "DELETE",
                          f"/ocs/v2.php/apps/spreed/api/v4/call/{roomid}", {"all": True})
        still_running = room_has_call(opener, base, auth_header, roomid)
        request(opener, base, auth_header, "DELETE",
                          f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}/participants/active")
        if still_running:
            print(f"[talk] Left the call in room {roomid}, but it is still running - "
                  f"ending it for everyone needs moderator rights for {nc_user} in that room "
                  f"(occ talk:room:promote)")
        else:
            print(f"[talk] Ended the call in room {roomid} - the phone call behind it is over")
    except urllib.error.HTTPError as e:
        print(f"[talk] Could not end the call in room {roomid}: HTTP {e.code} {e.read()[:200]!r}")
    except (urllib.error.URLError, OSError) as e:
        print(f"[talk] Could not end the call in room {roomid}: {e!r}")


def room_has_call(opener, base: str, auth_header: str, roomid: str):
    """Whether the room still has a call running, or None if the room did
    not say. Read back rather than assumed: the request to end the call
    answers 200 whether it ended it or only left it."""
    try:
        room = json.loads(request(opener, base, auth_header, "GET",
                                  f"/ocs/v2.php/apps/spreed/api/v4/room/{roomid}"))
        return room["ocs"]["data"].get("hasCall")
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError):
        return None


def stop_ring(opener, roomid: str, nc_user: str, nc_app_password: str):
    """Ends what start_ring started - leaves the call, then the
    room, using the same session (opener) so Talk attributes it to the
    right participant. This one only ever leaves: the call belongs to
    whoever answered it, not to the account that made it ring."""
    base = config.backend_url.rstrip('/')
    auth_header = "Basic " + base64.b64encode(f"{nc_user}:{nc_app_password}".encode()).decode()
    # Leaving the room is worth trying even where leaving the call failed: a
    # session left behind stands in the call long after it.
    for path, body in ((f"/call/{roomid}", {"all": False}), (f"/room/{roomid}/participants/active", None)):
        try:
            request(opener, base, auth_header, "DELETE", f"/ocs/v2.php/apps/spreed/api/v4{path}", body, timeout=15)
        except (urllib.error.URLError, OSError) as e:
            print(f"[talk] Stopping Talk call ring for room {roomid} failed: {e!r}")


DAV = "{DAV:}"
CARDDAV = "{urn:ietf:params:xml:ns:carddav}"
LIST_ADDRESS_BOOKS = b'''<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/></d:prop></d:propfind>'''
# Only cards with a telephone number, and of those only what is shown. The
# photographs alone would be most of the traffic.
CARDS_WITH_A_NUMBER = b'''<?xml version="1.0"?>
<c:addressbook-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:carddav"><d:prop><c:address-data>
<c:prop name="VERSION"/><c:prop name="FN"/><c:prop name="ORG"/><c:prop name="TEL"/>
</c:address-data></d:prop><c:filter><c:prop-filter name="TEL"/></c:filter></c:addressbook-query>'''
MAX_ADDRESS_BOOK_BYTES = 32 * 1024 * 1024
MAX_NAME_LENGTH = 60

CARD_LINE = re.compile(r'(?:[\w-]+\.)?([\w-]+)((?:;(?:"[^"]*"|[^":])*)?):(.*)')


def _shown(text: str) -> str:
    """A value from somebody's address book, as one short line. Control
    characters and the ones that reverse the direction of writing go."""
    text = re.sub(r"\\[nN]", " ", text)
    text = re.sub(r"\\(.)", r"\1", text)
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())[:MAX_NAME_LENGTH].strip()


def read_card(card: str):
    """(name, organisation, numbers) from one vCard."""
    name, organisation, numbers = "", "", []
    for line in re.sub(r"\r?\n[ \t]", "", card).splitlines():
        match = CARD_LINE.fullmatch(line)
        if not match:
            continue
        key, value = match.group(1).upper(), match.group(3)
        if key == "FN" and not name:
            name = _shown(value)
        elif key == "ORG" and not organisation:
            # The departments behind the organisation are not shown.
            organisation = _shown(re.split(r"(?<!\\);", value, maxsplit=1)[0])
        elif key == "TEL":
            numbers.append(value)
    return name or organisation, organisation, numbers


class ContactDirectory:
    """Whose number is whose, from the address books one account can see.

    Read in the background and answered from memory, so a slow or absent
    server costs a caller nothing. What was read last stays valid until
    something newer has been read."""

    def __init__(self, line):
        self.line = line
        self._address_books = {}   # href -> [(forms, name, organisation)]
        self._said = None

    def start(self):
        threading.Thread(target=self._keep_reading, daemon=True).start()

    def _keep_reading(self):
        while True:
            self.refresh()
            time.sleep(config.contacts_refresh)

    def refresh(self):
        try:
            hrefs = self._list_address_books()
        except (urllib.error.URLError, OSError, ValueError, ET.ParseError) as e:
            self._say(f"Could not list the address books of {self.line.notify_user}: {e!r}")
            return
        address_books, failures = {}, 0
        for href in hrefs:
            try:
                address_books[href] = self._read_address_book(href)
            except (urllib.error.URLError, OSError, ValueError, ET.ParseError):
                failures += 1
                address_books[href] = self._address_books.get(href, [])
        self._address_books = address_books
        self._say(f"{sum(map(len, address_books.values()))} contacts with a number in "
                  f"{len(address_books)} address books of {self.line.notify_user}"
                  + (f", {failures} of them unreadable just now" if failures else ""))

    def name_for(self, number: str) -> str:
        """What to call the owner of a number, or "" when that is not
        certain. A number several people share is announced as the
        organisation they share, if they do, and as nobody otherwise."""
        wanted = self._forms(number)
        found = [(name, organisation) for book in list(self._address_books.values())
                 for forms, name, organisation in book if wanted & forms]
        organisations = {organisation for _, organisation in found if organisation}
        organisation = organisations.pop() if len(organisations) == 1 else ""
        if len({name.casefold() for name, _ in found}) == 1:
            name = found[0][0]
            return f"{name} ({organisation})" if organisation and organisation != name else name
        return organisation if found and all(o for _, o in found) else ""

    def _forms(self, number: str) -> set:
        return number_forms(number, self.line.country_code, self.line.area_code,
                            self.line.trunk_prefix)

    def _say(self, what: str):
        """Every few minutes the same line would bury the others."""
        if what != self._said:
            self._said = what
            print(f"[talk] {what}")

    def _list_address_books(self) -> list:
        home = (urllib.parse.urlsplit(config.backend_url.rstrip("/")).path
                + f"/remote.php/dav/addressbooks/users/{urllib.parse.quote(self.line.notify_user)}/")
        tree = self._dav("PROPFIND", home, LIST_ADDRESS_BOOKS, depth="1")
        hrefs = [response.findtext(f"{DAV}href", "") for response in tree.iter(f"{DAV}response")
                 if response.find(f".//{CARDDAV}addressbook") is not None]
        return [href for href in hrefs if href.startswith(home)]

    def _read_address_book(self, href: str) -> list:
        contacts = []
        for card in self._dav("REPORT", href, CARDS_WITH_A_NUMBER, depth="1").iter(f"{CARDDAV}address-data"):
            name, organisation, numbers = read_card(card.text or "")
            forms = set().union(*map(self._forms, numbers))
            if name and forms:
                contacts.append((forms, name, organisation))
        return contacts

    def _dav(self, method: str, path: str, body: bytes, depth: str):
        origin = "{0.scheme}://{0.netloc}".format(urllib.parse.urlsplit(config.backend_url))
        credentials = f"{self.line.notify_user}:{self.line.notify_app_password}"
        req = urllib.request.Request(origin + path, data=body, method=method, headers={
            "Authorization": "Basic " + base64.b64encode(credentials.encode()).decode(),
            "Content-Type": "application/xml; charset=utf-8", "Depth": depth})
        with urllib.request.build_opener().open(req, timeout=20) as resp:
            raw = resp.read(MAX_ADDRESS_BOOK_BYTES + 1)
        if len(raw) > MAX_ADDRESS_BOOK_BYTES:
            raise ValueError("address book too large")
        return ET.fromstring(raw)
