"""
Autonomous Hotel Operations Agent
Run after starting a hotel day on the interview page.

Install: pip install requests python-dotenv
Configure HOTEL_API_KEY in .env, then: python hotel_agent.py

Assumption to verify: booking pagination uses GET /bookings?page=N.
The API's event cursor is numeric `seq` / response `next`; event_id (e.g. E1)
is an opaque identifier and must never be converted to int.
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from threading import Lock

import requests
from dotenv import load_dotenv

load_dotenv()

BASE_URL = os.getenv(
    "HOTEL_API_URL",
    "https://ai-interview.azzurrohotels.com:3007/api/hotel/v1",
).rstrip("/")
API_KEY = os.getenv("HOTEL_API_KEY", "").strip()
POLL_INTERVAL = float(os.getenv("POLL_INTERVAL", "3"))
BOOKING_REFRESH_SECONDS = float(os.getenv("BOOKING_REFRESH_SECONDS", "45"))
REQUEST_INTERVAL = float(os.getenv("REQUEST_INTERVAL", "0.27"))
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "12"))
GET_RETRIES = int(os.getenv("GET_RETRIES", "2"))
ACTION_RETRY_SECONDS = float(os.getenv("ACTION_RETRY_SECONDS", "15"))
STATE_PATH = Path(os.getenv("HOTEL_STATE_PATH", "hotel_state.json"))

if not API_KEY:
    raise SystemExit("Missing HOTEL_API_KEY. Set it in your .env file.")

logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler("hotel_agent.log", encoding="utf-8"),
    ],
)
log = logging.getLogger("hotel-agent")


def make_default_state():
    return {
        "event_cursor": 0,
        "processed_events": [],
        "pending_arrivals": [],
        "replied_messages": [],
        "clean_queue": [],
        "active_cleaning": [],
        "repair_queue": [],
        "active_repairs": [],
        "handled_notices": [],
        "last_booking_refresh": 0.0,
        "action_retry_after": {},
    }


def load_state():
    state = make_default_state()
    if STATE_PATH.exists():
        try:
            saved = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                state.update(saved)
        except (OSError, json.JSONDecodeError):
            log.exception("Could not read state file; using default state.")
    defaults = make_default_state()
    for key, value in defaults.items():
        if key not in state or not isinstance(state[key], type(value)):
            state[key] = value
    return state


state = load_state()


def save_state():
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp = STATE_PATH.with_suffix(STATE_PATH.suffix + ".tmp")
    temp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    temp.replace(STATE_PATH)


def remember(key, value, limit=5000):
    value = str(value)
    if value not in state[key]:
        state[key].append(value)
        state[key] = state[key][-limit:]
        save_state()


def get_value(payload, key, default=None):
    if not isinstance(payload, dict):
        return default
    if key in payload:
        return payload[key]
    nested = payload.get("data")
    if isinstance(nested, dict):
        return nested.get(key, default)
    return default


def get_list(payload, key):
    value = get_value(payload, key, [])
    return value if isinstance(value, list) else []


def api_failed(result):
    return isinstance(result, dict) and (
        result.get("ok") is False
        or result.get("success") is False
        or result.get("error") is not None
    )


class HotelAPI:
    """Rate-limited HTTP client. GETs may retry; POSTs never retry blindly."""

    TRANSIENT = {429, 502, 503, 504}

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        })
        self.lock = Lock()
        self.last_request = 0.0

    def _once(self, method, path, params=None, body=None):
        with self.lock:
            delay = REQUEST_INTERVAL - (time.monotonic() - self.last_request)
            if delay > 0:
                time.sleep(delay)
            try:
                response = self.session.request(
                    method,
                    BASE_URL + path,
                    params=params,
                    json=body,
                    timeout=REQUEST_TIMEOUT,
                )
            except requests.RequestException as exc:
                log.warning("%s %s network error: %s", method, path, exc)
                return None

            self.last_request = time.monotonic()

        if response.status_code in self.TRANSIENT:
            log.warning(
                "%s %s temporary HTTP %s: %s",
                method, path, response.status_code, response.text[:250],
            )
            return None
        if not response.ok:
            log.error(
                "%s %s HTTP %s: %s",
                method, path, response.status_code, response.text[:500],
            )
            return None
        if not response.content:
            return {"ok": True}
        try:
            return response.json()
        except ValueError:
            log.error("%s %s returned non-JSON content", method, path)
            return None

    def call(self, method, path, params=None, body=None):
        method = method.upper()
        attempts = GET_RETRIES + 1 if method == "GET" else 1
        for attempt in range(attempts):
            result = self._once(method, path, params, body)
            if result is not None:
                return result
            if method != "GET" or attempt == attempts - 1:
                return None
            delay = min(0.5 * (2 ** attempt), 3.0)
            log.warning("Retrying GET %s in %.1fs", path, delay)
            time.sleep(delay)
        return None

    def status(self):
        return self.call("GET", "/status")

    def rooms(self):
        return self.call("GET", "/rooms")

    def bookings(self, page=None):
        params = {"page": page} if page is not None else None
        return self.call("GET", "/bookings", params=params)

    def events(self):
        return self.call(
            "GET", "/events", params={"after": state["event_cursor"]}
        )

    def assign(self, booking_id, room):
        return self.call(
            "POST", "/assign",
            body={"booking_id": booking_id, "room": room},
        )

    def clean(self, room):
        return self.call("POST", "/clean", body={"room": room})

    def repair(self, room):
        return self.call("POST", "/repair", body={"room": room})

    def reply(self, message_id, text, topics, escalate):
        return self.call("POST", "/reply", body={
            "message_id": message_id,
            "text": text,
            "topics": topics,
            "escalate": escalate,
        })


api = HotelAPI()


class Hotel:
    ROOM_RANK = {"single": 1, "double": 2, "family": 3}

    def __init__(self):
        self.rooms = []
        self.bookings = []
        self.booking_by_id = {}


    def refresh_rooms(self):
        result = api.rooms()

        if result is None or api_failed(result):
            log.error("Room refresh failed; discarding stale room data")
            self.rooms = []
            return False

        rooms = get_list(result, "rooms")
        self.rooms = [room for room in rooms if isinstance(room, dict)]
        return True



    def refresh_bookings(self):
        first = api.bookings()
        if first is None:
            log.error("Failed to fetch first booking page")
            return self.bookings

        combined = list(get_list(first, "bookings"))

        try:
            pages = max(1, int(get_value(first, "pages", 1)))
        except (ValueError, TypeError):
            pages = 1

        # Log first page
        log.info(
            "BOOKING PAGE 1: report_time=%s, pages=%s, count=%s, IDs=%s",
            get_value(first, "report_time"),
            pages,
            len(get_list(first, "bookings")),
            [b.get("booking_id") for b in get_list(first, "bookings")
             if isinstance(b, dict)],
        )

        for page in range(2, pages + 1):
            response = api.bookings(page=page)

            if response is None:
                log.error("Could not fetch booking page %s/%s", page, pages)
                return self.bookings

            page_bookings = get_list(response, "bookings")

            # Log each subsequent page
            log.info(
                "BOOKING PAGE %s: report_time=%s, pages=%s, count=%s, IDs=%s",
                page,
                get_value(response, "report_time"),
                get_value(response, "pages"),
                len(page_bookings),
                [b.get("booking_id") for b in page_bookings
                 if isinstance(b, dict)],
            )

            combined.extend(page_bookings)

        self.bookings = [b for b in combined if isinstance(b, dict)]

        self.booking_by_id = {
            str(b["booking_id"]): b
            for b in self.bookings
            if b.get("booking_id") is not None
        }

        state["last_booking_refresh"] = time.time()
        save_state()

        log.info(
            "Loaded %s bookings from %s page(s)",
            len(self.bookings),
            pages,
        )

        return self.bookings


    def refresh_bookings_if_stale(self):
        if time.time() - float(state["last_booking_refresh"]) >= BOOKING_REFRESH_SECONDS:
            self.refresh_bookings()

    def booking(self, booking_id):
        return self.booking_by_id.get(str(booking_id))

    def room(self, number):
        return next(
            (r for r in self.rooms if str(r.get("room")) == str(number)),
            None,
        )


hotel = Hotel()


class RoomAllocator:
    def rank(self, room):
        kind = str(room.get("type", "")).lower()
        if kind in Hotel.ROOM_RANK:
            return Hotel.ROOM_RANK[kind]
        try:
            suffix = int(str(room["room"])[-1])
        except (KeyError, ValueError, TypeError):
            return 0
        return 1 if suffix in (1, 2) else 2 if suffix in (3, 4) else 3 if suffix == 5 else 0

    def suitable(self, booking, room):
        number = room.get("room", "unknown")
        if room.get("occupied_by") not in (None, "", False):
            return False
        if not room.get("clean", False) or room.get("cleaner_inside", False):
            return False
        try:
            floor = int(room.get("floor", int(number) // 100))
        except (ValueError, TypeError):
            return False
        if booking.get("step_free") and floor != 1:
            return False
        required = Hotel.ROOM_RANK.get(
            str(booking.get("room_type", "single")).lower(), 1
        )
        return self.rank(room) >= required

    def comment_score(self, booking, room):
        comment = str(booking.get("comment") or "").lower()
        number = str(room.get("room", "0"))
        try:
            floor, suffix = int(room.get("floor", int(number) // 100)), int(number[-1])
        except (ValueError, TypeError):
            return 0
        score = 0
        if any(x in comment for x in ("ground floor", "first floor", "floor 1", "lower floor")):
            score += 100 if floor == 1 else -100
        if "upper floor" in comment and floor > 1:
            score += 15
        if any(x in comment for x in ("quiet", "away from lift", "away from elevator")):
            score += 5 if suffix in (1, 2, 5) else 0
        if any(x in comment for x in ("near lift", "near elevator")):
            score += 5 if suffix in (3, 4) else 0
        return score

    def choose(self, booking):
        options = [r for r in hotel.rooms if self.suitable(booking, r)]
        options.sort(key=lambda r: (
            -self.comment_score(booking, r),
            self.rank(r),
            int(r["room"]),
        ))
        return options[0] if options else None

    def assign_arrival(self, booking_id):
        booking = hotel.booking(booking_id)

        if booking is None:
            log.warning(
                "Booking %s missing. Forcing a full booking refresh...",
                booking_id,
            )

            hotel.refresh_bookings()
            booking = hotel.booking(booking_id)

        if booking is None:
            log.error(
                "Booking %s STILL missing after refresh. "
                "Loaded booking count: %s",
                booking_id,
                len(hotel.bookings),
            )
            return False

        status = str(booking.get("status", "")).lower().replace("-", "_")

        if booking.get("room") and status in {
            "in_house", "checked_in", "checkedin", "staying", "arrived"
        }:
            log.info(
                "Booking %s already assigned to room %s",
                booking_id,
                booking["room"],
            )
            return True

        if not hotel.refresh_rooms():
            log.warning(
                "Skipping assignment for %s: fresh room availability unavailable",
                booking_id,
            )
            return False

        room = self.choose(booking)

        if room is None:
            log.warning("No suitable clean room for booking %s", booking_id)
            return False

        room_number = room["room"]
        result = api.assign(booking_id, room_number)

        if result is None:
            hotel.refresh_rooms()
            hotel.refresh_bookings()

            latest = hotel.booking(booking_id)
            if latest and latest.get("room"):
                log.info(
                    "Assignment appears committed despite timeout: %s -> %s",
                    booking_id,
                    latest["room"],
                )
                return True

            log.warning(
                "Assignment outcome uncertain for %s / room %s",
                booking_id,
                room_number,
            )
            return False

        if api_failed(result):
            log.error(
                "Assignment rejected for %s / %s: %s",
                booking_id,
                room_number,
                result,
            )
            return False

        log.info(
            "Assignment accepted: booking %s -> room %s",
            booking_id,
            room_number,
        )

        hotel.refresh_rooms()
        return True

    def retry_pending(self):
        if not state["pending_arrivals"]:
            return
        hotel.refresh_bookings_if_stale()
        for booking_id in list(state["pending_arrivals"]):
            if self.assign_arrival(booking_id):
                state["pending_arrivals"].remove(booking_id)
                save_state()


allocator = RoomAllocator()


class Housekeeping:
    def add_dirty(self, room):
        if room is None:
            return
        room = str(room)
        if room not in state["clean_queue"] and room not in state["active_cleaning"]:
            state["clean_queue"].append(room)
            save_state()

    def run(self):
        hotel.refresh_rooms()
        if not hotel.rooms:
            return

        # Reconcile with live room state; the API is authoritative.
        state["active_cleaning"] = [
            str(r["room"]) for r in hotel.rooms if r.get("cleaner_inside")
        ]

        for room in hotel.rooms:
            if not room.get("clean", False):
                self.add_dirty(room.get("room"))

        for number in list(state["clean_queue"]):
            room = hotel.room(number)
            if room and room.get("clean", False):
                state["clean_queue"].remove(number)

        while state["clean_queue"] and len(state["active_cleaning"]) < 2:
            dispatched = False
            for number in list(state["clean_queue"]):
                room = hotel.room(number)
                if room is None or room.get("clean", False):
                    continue
                if room.get("occupied_by") not in (None, "", False):
                    continue
                if room.get("cleaner_inside"):
                    continue

                key = f"clean:{number}"
                if time.time() < float(state["action_retry_after"].get(key, 0)):
                    continue

                result = api.clean(number)
                if result is not None and not api_failed(result):
                    state["clean_queue"].remove(number)
                    state["active_cleaning"].append(number)
                    state["action_retry_after"].pop(key, None)
                    log.info("Cleaning dispatched to room %s", number)
                    save_state()
                    dispatched = True
                    break

                # Reconcile after timeout before considering another POST.
                hotel.refresh_rooms()
                latest = hotel.room(number)
                if latest and latest.get("cleaner_inside"):
                    state["clean_queue"].remove(number)
                    if number not in state["active_cleaning"]:
                        state["active_cleaning"].append(number)
                    log.info("Cleaning confirmed in room %s after uncertain response", number)
                    save_state()
                    dispatched = True
                    break

                state["action_retry_after"][key] = time.time() + ACTION_RETRY_SECONDS
                log.warning("Cleaning result uncertain for room %s; retry delayed", number)
                break

            if not dispatched:
                break
        save_state()

    def finished(self, room):
        room = str(room)
        if room in state["active_cleaning"]:
            state["active_cleaning"].remove(room)
        if room in state["clean_queue"]:
            state["clean_queue"].remove(room)
        state["action_retry_after"].pop(f"clean:{room}", None)
        save_state()
        log.info("Cleaning finished in room %s", room)


housekeeping = Housekeeping()


class Maintenance:
    def add_job(self, room):
        if room is None:
            return
        room = str(room)
        if room not in state["repair_queue"] and room not in state["active_repairs"]:
            state["repair_queue"].append(room)
            save_state()

    def run(self):
        if state["active_repairs"]:
            return
        hotel.refresh_rooms()
        if not state["repair_queue"]:
            return

        number = state["repair_queue"][0]
        if hotel.room(number) is None:
            log.warning("Repair room %s not present in room report", number)
            return

        key = f"repair:{number}"
        if time.time() < float(state["action_retry_after"].get(key, 0)):
            return

        result = api.repair(number)
        if result is not None and not api_failed(result):
            state["repair_queue"].pop(0)
            state["active_repairs"] = [number]
            state["action_retry_after"].pop(key, None)
            save_state()
            log.info("Repair dispatched to room %s", number)
            return

        hotel.refresh_rooms()
        latest = hotel.room(number)
        if latest and latest.get("under_repair"):
            state["repair_queue"].pop(0)
            state["active_repairs"] = [number]
            save_state()
            log.info("Repair confirmed for room %s after uncertain response", number)
            return

        state["action_retry_after"][key] = time.time() + ACTION_RETRY_SECONDS
        save_state()
        log.warning("Repair result uncertain for room %s; retry delayed", number)

    def finished(self, room):
        room = str(room)
        if room in state["active_repairs"]:
            state["active_repairs"].remove(room)
        state["action_retry_after"].pop(f"repair:{room}", None)
        save_state()
        log.info("Repair finished in room %s", room)


maintenance = Maintenance()


class GuestMessages:
    PATTERNS = {
        "safety": r"\b(injur\w*|hurt|unsafe|danger\w*|fire|smoke|medical|emergency|accident|slipped|threat)\b",
        "refund": r"\b(refund|money back|reimburse\w*|compensation)\b",
        "room_problem": r"\b(broken|not working|leak\w*|no hot water|air conditioning|a/c|ac\b|toilet|shower|electricity|light|door lock|heating)\b",
        "noise": r"\b(noise|loud|neighbou?r|party|music)\b",
        "late_arrival": r"\b(late arrival|arriving late|after midnight|delayed)\b",
        "early_checkin": r"\b(early check.?in|arrive early)\b",
        "lost_property": r"\b(lost|left behind|forgot|missing item|lost property)\b",
    }

    def classify(self, text):
        topics = [
            name for name, pattern in self.PATTERNS.items()
            if re.search(pattern, text.lower())
        ]
        return topics or ["question"]

    def response(self, topics):
        if "safety" in topics:
            return (
                "We are sorry this has happened. Your safety is our priority. "
                "We are escalating this to the hotel manager immediately. "
                "If you are in immediate danger, contact emergency services "
                "and the front desk now."
            )
        if "refund" in topics:
            return (
                "We have received your refund request and referred it to the "
                "hotel manager for review. Only the manager can approve a refund."
            )
        if "room_problem" in topics:
            return (
                "We are sorry about the problem in your room. We have notified "
                "our maintenance team and requested assistance. Please contact "
                "the front desk immediately if this creates a safety risk."
            )
        if "noise" in topics:
            return "We are sorry about the disturbance. We will ask the hotel team to investigate."
        if "lost_property" in topics:
            return "Thank you for letting us know. We have passed your lost-property message to the hotel team."
        if "early_checkin" in topics:
            return "Early check-in depends on room availability and housekeeping. The front desk will check."
        if "late_arrival" in topics:
            return "Thank you for informing us. We have noted your expected late arrival."
        return "Thank you for contacting us. The hotel team will assist you."

    def handle(self, event):
        data = event.get("data") or {}
        message_id = data.get("message_id")
        text = str(data.get("text") or "")
        if message_id is None or not text:
            log.error("Message event missing message_id or text: %s", data)
            return True
        if str(message_id) in state["replied_messages"]:
            return True

        topics = self.classify(text)
        escalate = "refund" in topics or "safety" in topics

        if "room_problem" in topics:
            hotel.refresh_bookings_if_stale()
            booking = hotel.booking(data.get("booking_id"))
            if booking and booking.get("room") is not None:
                maintenance.add_job(booking["room"])
            else:
                log.error("Cannot identify room for message %s; manual review needed", message_id)

        result = api.reply(message_id, self.response(topics), topics, escalate)
        if result is None or api_failed(result):
            log.error("Reply failed for message %s; event will be retried", message_id)
            return False

        remember("replied_messages", message_id)
        log.info("Replied to %s; topics=%s escalate=%s", message_id, topics, escalate)
        return True


messages = GuestMessages()


class NoticeHandler:
    ROOM_RE = re.compile(r"\b([1-4]0[1-5])\b")

    def handle(self, event):
        event_id = str(event.get("event_id"))
        if event_id in state["handled_notices"]:
            return True

        data = event.get("data") or {}
        text = str(data.get("text") or data.get("notice") or data.get("message") or json.dumps(data))
        lower = text.lower()
        log.warning("HOTEL NOTICE [%s]: %s", event_id, text)

        match = self.ROOM_RE.search(lower)
        room_number = match.group(1) if match else None
        safety = any(word in lower for word in (
            "fire", "smoke", "gas leak", "unsafe", "danger", "evacuate", "injury", "flood"
        ))

        if safety:
            log.critical("SAFETY NOTICE: manager intervention required: %s", text)

        if not room_number:
            log.error("Notice %s has no room number; manager review required", event_id)
            remember("handled_notices", event_id)
            return True

        hotel.refresh_rooms()
        room = hotel.room(room_number)
        if room is None:
            log.error("Notice %s refers to unknown room %s", event_id, room_number)
            remember("handled_notices", event_id)
            return True

        if any(word in lower for word in ("broken", "repair", "fault", "leak", "maintenance", "not working")):
            maintenance.add_job(room_number)
        if any(word in lower for word in ("dirty", "cleaning", "housekeeping")):
            housekeeping.add_dirty(room_number)

        must_vacate = safety or any(phrase in lower for phrase in (
            "uninhabitable", "cannot stay", "must vacate", "must move"
        ))
        if must_vacate and room.get("occupied_by"):
            log.critical(
                "Occupied room %s may need evacuation/relocation. "
                "Manager action required; no replacement room was guessed.",
                room_number,
            )

        remember("handled_notices", event_id)
        return True


notices = NoticeHandler()


def process_event(event):
    event_id = event.get("event_id")
    event_type = event.get("type")
    if event_type == "guest.arrived":
        log.info(
            "FULL GUEST ARRIVAL EVENT: %s",
            event
        )
    data = event.get("data") or {}

    if event_id is not None and str(event_id) in state["processed_events"]:
        return True

    log.info(
        "Event seq=%s id=%s type=%s",
        event.get("seq"), event_id, event_type,
    )

    if event_type == "guest.arrived":
        booking_id = data.get("booking_id")
        if booking_id is None:
            log.error("Arrival event missing booking_id: %s", data)
        else:
            booking_id = str(booking_id)
            if booking_id not in state["pending_arrivals"]:
                state["pending_arrivals"].append(booking_id)
                save_state()
            hotel.refresh_bookings_if_stale()
            allocator.assign_arrival(booking_id)

    elif event_type == "guest.checked_out":
        housekeeping.add_dirty(data.get("room"))

    elif event_type == "message.received":
        if not messages.handle(event):
            return False

    elif event_type == "cleaning.finished":
        housekeeping.finished(data.get("room"))

    elif event_type == "repair.finished":
        maintenance.finished(data.get("room"))

    elif event_type in ("booking.created", "booking.changed", "booking.cancelled"):
        hotel.refresh_bookings()
        if event_type == "booking.cancelled":
            booking_id = str(data.get("booking_id"))
            state["pending_arrivals"] = [
                item for item in state["pending_arrivals"] if item != booking_id
            ]
            save_state()

    elif event_type == "notice":
        if not notices.handle(event):
            return False

    else:
        log.info("No handler for event type %r; acknowledging", event_type)

    # Commit only after the event handler completed.
    if event_id is not None:
        remember("processed_events", event_id)

    seq = event.get("seq")
    if seq is not None:
        try:
            state["event_cursor"] = max(int(state["event_cursor"]), int(seq))
        except (TypeError, ValueError):
            log.error("Invalid event seq %r", seq)
            return False

    save_state()
    return True


def process_event_batch(batch):
    for event in get_list(batch, "events"):
        event_id = event.get("event_id")
        if event_id is not None and str(event_id) in state["processed_events"]:
            seq = event.get("seq")
            if seq is not None:
                state["event_cursor"] = max(int(state["event_cursor"]), int(seq))
            continue

        if not process_event(event):
            log.warning("Event %s failed; leaving cursor for retry", event_id)
            save_state()
            return False

    # The server's `next` field is the high-water event cursor. Adopt it only
    # after all returned events have been handled successfully.
    next_cursor = get_value(batch, "next")
    if next_cursor is not None:
        try:
            state["event_cursor"] = max(int(state["event_cursor"]), int(next_cursor))
        except (TypeError, ValueError):
            log.error("Invalid events.next value: %r", next_cursor)
            return False

    save_state()
    return True


def debug_arrival_history():
    """
    Read historical events from the API without modifying
    the agent's saved event cursor or pending arrival queue.
    """
    cursor = 0
    found = 0

    log.info("Starting read-only historical arrival inspection")

    for _ in range(200):
        batch = api.call(
            "GET",
            "/events",
            params={"after": cursor},
        )

        if batch is None:
            log.error("Could not retrieve historical events at cursor %s", cursor)
            break

        events = get_list(batch, "events")

        for event in events:
            if event.get("type") == "guest.arrived":
                log.warning(
                    "HISTORICAL ARRIVAL EVENT: %s",
                    json.dumps(event, ensure_ascii=False),
                )
                found += 1

        next_cursor = get_value(batch, "next")

        if next_cursor is None:
            break

        try:
            next_cursor = int(next_cursor)
        except (TypeError, ValueError):
            log.error("Invalid historical event cursor: %r", next_cursor)
            break

        if next_cursor <= cursor:
            break

        cursor = next_cursor

        if not events:
            break

    log.info("Historical inspection finished; found %s arrival events", found)


def day_finished(status):
    finished = get_value(status, "finished")
    if finished is None:
        finished = get_value(status, "day_finished", False)
    return bool(finished)


def main():
    log.info("Hotel agent starting; API=%s", BASE_URL)
    log.info("State file=%s; event cursor=%s", STATE_PATH.resolve(), state["event_cursor"])
    debug_arrival_history()

    # Initial snapshots. If the hotel day has not started, the main loop
    # continues polling status until the server becomes available.
    hotel.refresh_rooms()
    hotel.refresh_bookings()

    while True:
        try:
            status = api.status()
            if status is None:
                log.warning("Status unavailable; retrying")
                time.sleep(POLL_INTERVAL)
                continue

            hotel_time = get_value(status, "hotel_time", "unknown")
            finished = day_finished(status)
            log.info(
                "Hotel time=%s finished=%s cursor=%s",
                hotel_time, finished, state["event_cursor"],
            )

            if finished:
                log.info("Hotel day finished; stopping.")
                save_state()
                break

            batch = api.events()
            if batch is not None:
                process_event_batch(batch)

            hotel.refresh_rooms()
            hotel.refresh_bookings_if_stale()
            allocator.retry_pending()
            housekeeping.run()
            maintenance.run()

            time.sleep(POLL_INTERVAL)

        except KeyboardInterrupt:
            log.warning("Stopped by keyboard; state saved.")
            save_state()
            break
        except Exception:
            log.exception("Unexpected main-loop error; continuing")
            save_state()
            time.sleep(POLL_INTERVAL)

    log.info("Agent stopped. Review hotel_agent.log and hotel_state.json.")


if __name__ == "__main__":
    main()
