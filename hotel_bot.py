#!/usr/bin/env python3
import json
import os
import re
import sys
import time
import requests

BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
# the key stays in key.txt (do NOT upload that file to GitHub)
API_KEY = os.environ.get("HOTEL_API_KEY", "")
if not API_KEY and os.path.exists("key.txt"):
    with open("key.txt", encoding="utf-8-sig") as _f:
        API_KEY = _f.read().strip()
HEADERS = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}

MIN_INTERVAL = 0.21   # limit is 5 requests a second
LOOP_SLEEP = 0.4

WAIT_BEFORE_LEAVE = 30
HOLD_FOR_REQUEST = 6   # game minutes to wait for a room matching the guest's request
HOLD_FOR_EXACT = 0      # game minutes to wait for the booked size instead of a bigger one
N_CLEANERS = 2
N_REPAIR = 1

SIZE_ORDER = {"single": 0, "double": 1, "family": 2}

# words are regular expressions
SAFETY_WORDS = ["fire", "smoke", "smell(s|ing)? (of )?(gas|burning)", "gas leak", "burning",
                "spark(s|ing)?", "electric shock", "shocked", "can'?t breathe", "chest pain",
                "injur(ed|y)", "hurt", "bleeding", "collapsed", "fainted", "ambulance",
                "emergency", "trapped", "stuck in", "slipped", "fell", "broken glass",
                "exposed wires?", "humo", "fuego", "incendio", "huele a (gas|quemado)", "flood(ed|ing)?", "allergic reaction"]
REFUND_WORDS = ["refund(ed)?", "money back", "compensat(e|ion)", "reimburse(ment)?",
                "charged twice", "reembolso", "devoluci[oó]n", "overcharged", "discount"]
ROOM_PROBLEM_WORDS = ["broken", "broke", "not working", "doesn'?t (work|flush|lock|close|open|turn|cool|heat)",
                      "won'?t (work|flush|lock|close|open|turn|start|stop)", "stopped working",
                      "leak(s|ing)?", "drip(s|ping)?", "no (hot )?water", "no power", "blocked",
                      "clogged", "flicker(s|ing)?", "not (cooling|heating|draining)", "jammed",
                      "out of order", "no funciona", "rot[oa]", "fuga", "agua fr[ií]a", "burning smell", "smell of burning", "only cold water", "water is cold", "spark(s|ing)?"]
NOISE_WORDS = ["ruido", "noise", "noisy", "loud", "music", "shouting", "banging", "party",
               "can'?t sleep", "keeps? (me|us) awake"]
LATE_ARRIVAL_WORDS = ["late arrival", "arriv(e|ing) late", "be(ing)? late", "running late",
                      "delayed", "get (in|there) late", "after midnight"]
EARLY_CHECKIN_WORDS = ["early check[- ]?in", "check(ing)? in early", "arriv(e|ing) early",
                       "be early", "get (in|there) early", "before check[- ]?in"]
LOST_PROPERTY_WORDS = ["(left|forgot|lost) (my|our|a|an|the)", "left behind", "can'?t find (my|our)",
                       "missing (my|our)"]
QUESTION_WORDS = ["what time", "breakfast", "parking", "wi-?fi password", "is there", "do you have",
                  "how (do|much|far)", "where (is|can)"]
UPGRADE_WORDS = ["bigger bed", "bigger room", "extra bed", "another bed", "larger room",
                 "more space", "upgrade", "is joining", "are joining", "one more guest",
                 "more people", "need a bigger", "need more room"]

NON_RETRYABLE_CODES = {400, 401, 403, 404, 409, 422}
WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "1": 1, "2": 2, "3": 3, "4": 4}
FLOOR_WORDS = {"first": "1", "second": "2", "third": "3", "fourth": "4",
               "1st": "1", "2nd": "2", "3rd": "3", "4th": "4"}


def has_word(text, words):
    """Whole-word match, so 'fell' does not match 'fellow'."""
    return any(re.search(rf"\b(?:{w})\b", text) for w in words)


def floor_range(comment):
    """(lowest, highest) floor the guest asked for, or None."""
    c = (comment or "").lower().replace("\u2019", "'")
    for word, n in FLOOR_WORDS.items():
        c = re.sub(rf"\b{word} floor\b", f"floor {n}", c)
    c = re.sub(r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\b(?= or )",
               lambda m: FLOOR_WORDS[m[1]], c)
    c = re.sub(r"\b(ground)\b(?= or )", "1", c)
    m = re.search(r"(nothing|not|no|never)\b[^.,;]{0,15}\b(above|higher than) (the )?floor (\d)", c)
    if m:
        return 1, int(m[4])
    m = re.search(r"(nothing|not|no|never)\b[^.,;]{0,15}\b(below|lower than) (the )?floor (\d)", c)
    if m:
        return int(m[4]), 9
    m = re.search(r"floor (\d) or (higher|above)", c)
    if m:
        return int(m[1]), 9
    m = re.search(r"floor (\d) or (lower|below)", c)
    if m:
        return 1, int(m[1])
    if re.search(r"\b(not|no|avoid)\b[^.,;]{0,20}(ground floor|floor 1\b)", c):
        return 2, 9
    if "ground floor" in c:
        return 1, 1
    if re.search(r"wheelchair|crutches|walking (frame|stick)|(can'?t|cannot|unable to|hard to|difficult to)[^.,;]{0,20}(stairs|climb)|bad knees?|step[- ]free", c):
        return 1, 1
    if "top floor" in c or "highest floor" in c:
        return 9, 9   # clamped to the real top floor later
    m = re.search(r"\bfloor (\d)\b", c)
    if m:
        return int(m[1]), int(m[1])
    if re.search(r"\bhigh(er)? (floor|up)\b", c):
        return 3, 9
    if re.search(r"\blow(er)? floor\b", c):
        return 1, 2
    return None


def _throttle(_state={"last": 0.0}):
    wait = MIN_INTERVAL - (time.time() - _state["last"])
    if wait > 0:
        time.sleep(wait)
    _state["last"] = time.time()


def _retrying_request(method, path, **kwargs):
    last_err = None
    for attempt in range(4):
        _throttle()
        try:
            r = requests.request(method, f"{BASE_URL}{path}", headers=HEADERS, timeout=10, **kwargs)
            if r.status_code == 410:
                sys.exit("This day has ended (410). Start a new one on the task page, then run again.")
            if r.status_code in NON_RETRYABLE_CODES:
                log(f"{method} {path} {kwargs.get('json', '')} -> HTTP {r.status_code}: {r.text[:200]}")
                return None
            if r.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {r.status_code}"
                time.sleep(min(1.5 * (attempt + 1), 3))
                continue
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.RequestException, ValueError) as e:
            last_err = str(e)
            time.sleep(min(1.5 * (attempt + 1), 3))
    log(f"Giving up on {method} {path} after retries: {last_err}")
    return None


def api_get(path, params=None):
    return _retrying_request("GET", path, params=params)


def api_post(path, body):
    return _retrying_request("POST", path, json=body)


def log(text):
    """Print and also save to hotel_log.txt."""
    print(text)
    with open("hotel_log.txt", "a", encoding="utf-8") as f:
        f.write(str(text) + "\n")


def parse_hotel_time(hotel_time):
    try:
        h, m = hotel_time.split(":")
        return int(h) * 60 + int(m)
    except Exception:
        return None


def room_size_ok(booked_type, room_type):
    if booked_type not in SIZE_ORDER or room_type not in SIZE_ORDER:
        return room_type == booked_type
    return SIZE_ORDER[room_type] >= SIZE_ORDER[booked_type]


def tidy(b):
    """The old system is not consistent: clean up room_type and step_free."""
    kind = str(b.get("room_type") or "").strip().lower()
    for start, name in (("sin", "single"), ("sgl", "single"), ("dou", "double"),
                        ("dbl", "double"), ("twin", "double"), ("fam", "family")):
        if kind.startswith(start):
            b["room_type"] = name
    if b.get("room_type") not in SIZE_ORDER:
        b.pop("room_type", None)
    if isinstance(b.get("step_free"), str):
        b["step_free"] = b["step_free"].strip().lower() in ("yes", "true", "y", "1")


class Hotel:
    def __init__(self):
        self.rooms = {}
        self.cancelled = set()
        self.cleaners = N_CLEANERS
        self.manual = {}
        self.bookings = {}
        self.after = 0
        self.seen_event_ids = set()
        self.waiting = {}
        self.dirty_since = {}
        self.cleaning = {}
        self.repairing = {}
        self.repair_queue = []
        self.urgent_clean = set()
        self.blocked_rooms = {}   # room -> minute it becomes usable again
        self.must_leave = set()   # guests who must move (notice)
        self.requests = {}        # booking_id -> floor range asked by message
        self.sizes = {}           # booking_id -> bigger room type asked by message
        self.handled_notices = set()
        self.replied = set()
        self.now_min = 0
        self.explained = set()
        self.unknown = set()
        self.pages_seen = set()
        self.report_retry = 0
        self.repair_tries = {}    # room -> (failed tries, minute of last try)

    # ---------- syncing ----------
    def sync(self, path, key, id_field, store):
        resp = api_get(path)
        if not resp:
            return
        self.now_min = parse_hotel_time(resp.get("hotel_time", "")) or self.now_min
        for item in resp.get(key, []):
            store[item[id_field]] = item

    def sync_rooms(self):
        self.sync("/rooms", "rooms", "room", self.rooms)

    def sync_bookings(self):
        """The report is refreshed only hourly, so it only fills in unknown bookings."""
        resp = api_get("/bookings")
        if not resp:
            return
        if not os.path.exists("report_sample.json"):
            with open("report_sample.json", "w", encoding="utf-8") as f:
                json.dump(resp, f, indent=1)
        items = list(resp.get("bookings", []))
        # the report is split into pages
        for page in range(2, int(resp.get("pages") or 1) + 1):
            more = api_get("/bookings", params={"page": page})
            if not more:
                continue
            if page not in self.pages_seen:
                self.pages_seen.add(page)
                if more.get("page") == page:
                    log(f"Booking report page {page} loaded.")
                else:
                    log(f"WARNING: asked for report page {page}, got page {more.get('page')}.")
            items += more.get("bookings", [])
        for b in items:
            tidy(b)
            bid = b.get("booking_id")
            if bid in self.cancelled:
                continue
            known = self.bookings.setdefault(bid, {})
            for key, value in b.items():
                if known.get(key) is None:
                    known[key] = value

    def pull_events(self):
        resp = api_get("/events", params={"after": self.after})
        if not resp:
            return
        self.now_min = parse_hotel_time(resp.get("hotel_time", "")) or self.now_min
        events = resp.get("events", [])
        for ev in events:
            if ev["event_id"] not in self.seen_event_ids:
                self.seen_event_ids.add(ev["event_id"])
                self.handle_event(ev)
        cursor = resp.get("next") or resp.get("next_after") or resp.get("cursor")
        if cursor:
            self.after = cursor
        elif events:
            self.after = events[-1]["event_id"]

    # ---------- events ----------
    def handle_event(self, ev):
        t = ev["type"]
        d = ev.get("data", {})
        if d.get("comment"):
            log(f"Comment: {d['comment']!r} -> floors {floor_range(d['comment'])}")
        if t in ("booking.created", "booking.changed"):
            log(f"{t}: {d}")
            changes = d.get("changes") or d.get("changed") or {}
            booking = self.bookings.setdefault(d["booking_id"], {})
            booking.update(d)
            if isinstance(changes, dict):
                for key, value in changes.items():
                    # accepts {"field": new} and {"field": {"from": old, "to": new}}
                    booking[key] = value.get("to", value.get("new")) if isinstance(value, dict) else value
            tidy(booking)
        elif t == "booking.cancelled":
            self.cancelled.add(d.get("booking_id"))
            self.bookings.pop(d.get("booking_id"), None)
            self.waiting.pop(d.get("booking_id"), None)
        elif t == "guest.arrived":
            self.waiting[d["booking_id"]] = self.now_min
        elif t == "guest.checked_out":
            self.dirty_since[d["room"]] = self.now_min
        elif t == "message.received":
            self.handle_message(d)
        elif t == "cleaning.finished":
            self.cleaning.pop(d["room"], None)
            self.dirty_since.pop(d["room"], None)
            self.urgent_clean.discard(d["room"])
        elif t == "repair.finished":
            self.repairing.pop(d["room"], None)
        elif t == "notice":
            text = d.get("text", "")
            if text not in self.handled_notices:
                self.handled_notices.add(text)
                log(f"\n*** NOTICE: {text}\n")
                self.handle_notice(text)

    def handle_notice(self, text):
        time_match = re.search(r"(\d{1,2}):(\d{2})", text)
        deadline = int(time_match[1]) * 60 + int(time_match[2]) if time_match else None
        hr_match = re.search(r"for (\w+) hour", text.lower())
        hours = WORD_NUM.get(hr_match[1], 1) if hr_match else 1
        low = text.lower()
        numbers = set(int(x) for x in re.findall(r"\b([1-4]0[1-5])\b", text))
        for floor in re.findall(r"\bfloor ([1-4])\b", low):
            numbers.update(int(floor) * 100 + n for n in range(1, 6))
        if "cleaner" in low and re.search(r"sick|ill|only one|gone home|leav", low):
            self.cleaners = 1
        if not numbers:
            log("!!! HANDLE THIS NOTICE BY HAND: edit manual.json or send the text for help !!!")
            return
        unblock = deadline + hours * 60 if deadline is not None else self.now_min + 180
        for room in numbers:
            self.blocked_rooms[room] = unblock
            occupant = self.rooms.get(room, {}).get("occupied_by")
            if occupant:
                self.must_leave.add(occupant)
            self.urgent_clean.add(room)
            self.dirty_since.setdefault(room, self.now_min)
        log(f"Rooms {sorted(numbers)} blocked until minute {unblock}.")

    # ---------- what a guest needs ----------
    def size_needed(self, booking):
        booked = booking.get("room_type")
        asked = self.sizes.get(booking.get("booking_id"))
        if asked and SIZE_ORDER.get(asked, 0) > SIZE_ORDER.get(booked, 0):
            return asked
        return booked

    def floors_wanted(self, booking):
        return self.requests.get(booking.get("booking_id")) or floor_range(booking.get("comment"))

    def request_ok(self, booking, room):
        wanted = self.floors_wanted(booking)
        if not wanted:
            return True
        top = max((r.get("floor", 1) for r in self.rooms.values()), default=4)
        low, high = min(wanted[0], top), min(wanted[1], top)
        return low <= room.get("floor", 0) <= high

    def room_fits(self, booking, num, room):
        """Hard rules: size, step-free, not blocked or waiting for repair."""
        if self.now_min < self.blocked_rooms.get(num, 0):
            return False
        if num in self.repairing or (num in self.repair_queue and num not in self.repair_tries):
            return False
        if booking.get("step_free") and room.get("floor") != 1:
            return False
        return room_size_ok(self.size_needed(booking), room.get("type"))

    def find_room_for(self, booking):
        candidates = [
            (num, r) for num, r in self.rooms.items()
            if not r.get("occupied_by") and r.get("clean")
            and not r.get("cleaner_inside") and self.room_fits(booking, num, r)
        ]
        if not candidates:
            return None

        def score(item):
            num, r = item
            s = 0 if self.request_ok(booking, r) else 100
            # keep bigger and ground-floor rooms for guests who need them
            s += 10 * (SIZE_ORDER.get(r.get("type"), 0) - SIZE_ORDER.get(self.size_needed(booking), 0))
            if r.get("floor") == 1 and not booking.get("step_free"):
                s += 5
            return s

        return min(candidates, key=score)[0]

    def assign(self, booking_id, room):
        if api_post("/assign", {"booking_id": booking_id, "room": room}) is None:
            return False
        for r in self.rooms.values():
            if r.get("occupied_by") == booking_id:
                r["occupied_by"] = None
        self.rooms[room]["occupied_by"] = booking_id
        return True

    def assign_waiting_guests(self):
        def order(item):
            booking = self.bookings.get(item[0], {})
            return (not booking.get("step_free"), self.floors_wanted(booking) is None, item[1])

        if any("room_type" not in self.bookings.get(bid, {}) for bid in self.waiting):
            if time.time() - self.report_retry > 3:
                self.report_retry = time.time()
                self.sync_bookings()

        for bid, arrived in sorted(self.waiting.items(), key=order):
            booking = self.bookings.get(bid, {})
            if "room_type" not in booking:
                # size unknown: a family room is always big enough
                if bid not in self.unknown:
                    self.unknown.add(bid)
                    log(f"No details for {bid} {booking} - using a family room.")
                stand_in = dict(booking, booking_id=bid, room_type="family")
                # floor 1 first, in case the guest needs step-free access
                room = self.find_room_for(dict(stand_in, step_free=True)) or self.find_room_for(stand_in)
                if room is not None and self.assign(bid, room):
                    self.waiting.pop(bid, None)
                    continue
                if room is None and self.now_min - arrived >= 10:
                    # no family room: a double is better than losing the guest
                    booking = dict(stand_in, room_type="double")
                else:
                    continue
            waited = self.now_min - arrived
            room = self.find_room_for(booking)
            if room is None and waited >= 15 and bid not in self.explained:
                self.explained.add(bid)
                self.explain(booking, waited)
            if room is not None:
                r = self.rooms[room]
                if waited < HOLD_FOR_REQUEST and not self.request_ok(booking, r):
                    continue
                size = self.size_needed(booking)
                if waited < HOLD_FOR_EXACT and r.get("type") != size and any(
                        self.rooms.get(n, {}).get("type") == size
                        and self.room_fits(booking, n, self.rooms[n]) for n in self.cleaning):
                    continue
                if self.assign(bid, room):
                    self.waiting.pop(bid, None)
            elif waited > WAIT_BEFORE_LEAVE + 5:
                log(f"Guest {bid} got no room - lost. Booking: {booking}")
                self.waiting.pop(bid, None)

    def explain(self, booking, waited):
        log(f"NO ROOM at minute {self.now_min}, waited {waited}: {booking}")
        log(f"  cleaning={list(self.cleaning)} repair_queue={self.repair_queue} "
            f"repairing={list(self.repairing)} blocked={self.blocked_rooms}")
        for num, r in sorted(self.rooms.items()):
            log(f"  {r}")

    def move_guests(self):
        """Only move someone for a real reason: notice, or their room is now too small."""
        for num, r in list(self.rooms.items()):
            bid = r.get("occupied_by")
            booking = self.bookings.get(bid, {})
            forced = bid in self.must_leave and self.now_min < self.blocked_rooms.get(num, 0)
            too_small = "room_type" in booking and not room_size_ok(self.size_needed(booking), r.get("type"))
            if forced or too_small:
                if "room_type" not in booking:
                    booking = dict(booking, booking_id=bid, room_type=r.get("type"))
                new_room = self.find_room_for(booking)
                if new_room is not None and self.assign(bid, new_room):
                    self.must_leave.discard(bid)
                    log(f"Moved {bid} from {num} to {new_room}.")

    # ---------- cleaning and repairs ----------
    def run_cleaning(self):
        # also catches rooms that were already dirty when the day started
        for num, r in self.rooms.items():
            if not r.get("clean") and not r.get("occupied_by"):
                self.dirty_since.setdefault(num, self.now_min)

        for num, since in list(self.cleaning.items()):
            r = self.rooms.get(num, {})
            if r.get("clean") and not r.get("cleaner_inside") and self.now_min - since > 5:
                self.cleaning.pop(num)
                self.dirty_since.pop(num, None)
        free = self.cleaners - len(self.cleaning)
        if free <= 0:
            return

        def priority(item):
            num, since = item
            r = self.rooms.get(num, {})
            needed = [
                (arrived, not self.request_ok(self.bookings[bid], r),
                 r.get("type") != self.size_needed(self.bookings[bid]))
                for bid, arrived in self.waiting.items()
                if bid in self.bookings and self.room_fits(self.bookings[bid], num, r)
            ]
            for bid, b in self.bookings.items():
                due = parse_hotel_time(b.get("arrival_time") or "")
                if (bid not in self.waiting and due is not None and self.room_for_booking(bid) is None
                        and 0 <= due - self.now_min <= 120 and self.room_fits(b, num, r)):
                    # soonest arrival first, always behind guests already waiting
                    needed.append((100000 + due, not self.request_ok(b, r),
                                   r.get("type") != self.size_needed(b)))
            best = min(needed) if needed else (float("inf"), True, True)
            return (num not in self.urgent_clean, best, since)

        for room, _ in sorted(self.dirty_since.items(), key=priority):
            if free <= 0:
                break
            if room in self.cleaning or self.rooms.get(room, {}).get("occupied_by"):
                continue
            if api_post("/clean", {"room": room}) is not None:
                self.cleaning[room] = self.now_min
                free -= 1

    def run_repairs(self):
        for room in list(self.repair_queue):
            if len(self.repairing) >= N_REPAIR:
                break
            tries, last = self.repair_tries.get(room, (0, -99))
            if room in self.repairing or self.now_min - last < 20:
                continue
            if api_post("/repair", {"room": room}) is not None:
                self.repairing[room] = self.now_min
                self.repair_queue.remove(room)
                self.repair_tries.pop(room, None)
            else:
                # a refused repair must not keep the room closed all day
                self.repair_tries[room] = (tries + 1, self.now_min)
                if tries + 1 >= 5:
                    self.repair_queue.remove(room)
                    self.repair_tries.pop(room)

    # ---------- messages ----------
    def room_for_booking(self, booking_id):
        if booking_id is None:
            return None
        for num, r in self.rooms.items():
            if r.get("occupied_by") == booking_id:
                return num
        return self.bookings.get(booking_id, {}).get("room")

    def handle_message(self, d):
        message_id = d["message_id"]
        if message_id in self.replied:
            return
        text = d.get("text") or ""
        lower = text.lower().replace("\u2019", "'")
        bid = d.get("booking_id")
        log(f"Message: {text}")

        topics = []
        for topic, words in [("safety", SAFETY_WORDS), ("refund", REFUND_WORDS),
                             ("room_problem", ROOM_PROBLEM_WORDS), ("noise", NOISE_WORDS),
                             ("late_arrival", LATE_ARRIVAL_WORDS),
                             ("early_checkin", EARLY_CHECKIN_WORDS),
                             ("lost_property", LOST_PROPERTY_WORDS)]:
            if has_word(lower, words):
                topics.append(topic)

        booking = self.bookings.get(bid)
        if booking:
            if floor_range(lower):
                self.requests[bid] = floor_range(lower)
            if has_word(lower, UPGRADE_WORDS):
                bigger = {"single": "double", "double": "family"}.get(self.size_needed(booking))
                if bigger:
                    self.sizes[bid] = bigger

        if "room_problem" in topics:
            room = d.get("room") or self.room_for_booking(bid)
            if room is not None and room not in self.repair_queue and room not in self.repairing:
                self.repair_queue.append(room)

        if has_word(lower, QUESTION_WORDS) or not topics:
            topics.append("question")
        api_post("/reply", {
            "message_id": message_id,
            "text": self.draft_reply(topics),
            "topics": topics,
            "escalate": "safety" in topics or "refund" in topics,
        })
        self.replied.add(message_id)

    def draft_reply(self, topics):
        if "safety" in topics:
            return "Thank you for letting us know - your safety is our priority. We are sending help right away."
        if "refund" in topics:
            return "Thank you for your message. I can't process refunds myself, but I'm passing this straight to our manager to review."
        if "room_problem" in topics:
            return "Sorry about that - we're sending someone to fix it as soon as possible."
        if "noise" in topics:
            return "Sorry for the disturbance - we're looking into it right away."
        if "late_arrival" in topics or "early_checkin" in topics:
            return "Thanks for the heads up - we've noted it and will do our best to accommodate you."
        if "lost_property" in topics:
            return "Thanks for letting us know - we'll check and get back to you."
        return "Thanks for your message - we'll look into this and follow up shortly."

    def read_manual(self):
        """Optional manual.json, read while running. Example:
        {"block": [201, 202], "cleaners": 1, "move_out": true}"""
        if not os.path.exists("manual.json"):
            return
        with open("manual.json", encoding="utf-8-sig") as f:
            manual = json.load(f)
        if manual == self.manual:
            return
        for room in self.manual.get("block", []):
            self.blocked_rooms.pop(room, None)
        self.manual = manual
        self.cleaners = manual.get("cleaners", self.cleaners)
        for room in manual.get("block", []):
            self.blocked_rooms[room] = 24 * 60
            occupant = self.rooms.get(room, {}).get("occupied_by")
            if occupant and manual.get("move_out"):
                self.must_leave.add(occupant)
        log(f"manual.json applied: {manual}")

    # ---------- main loop ----------
    def run(self):
        if not API_KEY:
            sys.exit("No key. Put your key in a file called key.txt next to this program.")
        log("Starting hotel bot v6...")
        self.sync_rooms()
        self.sync_bookings()
        last_sync = time.time()
        while True:
            try:
                status = api_get("/status")
                if status and status.get("finished"):
                    log("Day finished.")
                    break
                self.sync_rooms()
                self.pull_events()
                self.read_manual()
                if time.time() - last_sync > 20:
                    self.sync_bookings()
                    last_sync = time.time()
                self.move_guests()
                self.assign_waiting_guests()
                self.run_cleaning()
                self.run_repairs()
            except Exception as e:
                log(f"Loop error (continuing): {e}")
            time.sleep(LOOP_SLEEP)


if __name__ == "__main__":
    Hotel().run()