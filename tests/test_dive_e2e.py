"""End to end: the dive (hold a reply's play button) in a real browser, held to usability and comfort thresholds.

A real server runs in a temporary home with a synthetic reply and question set; headless Chromium
holds the play button with the mouse, then uses the map the way a person would: steps through the
points (the voice follows), clicks a card to jump to it, drags, zooms, takes the overview, answers
the decisions by key and on the map, and sends the answers. The only thing stubbed is POST
/api/respond, which would otherwise type into (or resume) a real chat; its payload is checked
against the server's own validation instead.

Skips unless Playwright is installed (CI's e2e job installs it). REPLIES_E2E_CHANNEL=chromium tests
on the GPU (full Chromium, new headless); the default headless shell renders in software.
REPLIES_E2E_GL picks the ANGLE backend: swiftshader (CI's software renderer), or metal for real GPU timing on a Mac.
REPLIES_E2E_CPU_SLOWDOWN=4 throttles the page's CPU to stand in for a slow CI runner.
    pip install playwright && python -m playwright install chromium
    python3 -I -m unittest discover -s tests -p "test_dive_e2e.py" -v

Thresholds (research 2026-12-01). A software renderer that can't hold even 30 fps (a GPU-less CI
VM) has its frame timing reported rather than enforced (REPLIES_E2E_STRICT=1 enforces it);
clock-driven checks (captions, hold, seeking) stay strict on any renderer.
"""
import json
import math
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import importlib.util
import urllib.request

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # the unit-test job runs without it
    sync_playwright = None

FRAME_MS = 1000 / 60
READ_PX, MAP_BODY_PX = 11, 15  # a map's card text stays at 11 CSS px or more; its smallest body text is 15 px at zoom 1
# RAIL (web.dev/articles/rail): a 16.7 ms frame; p95 within ~1.2x of it on a GPU.
GPU_P95_MS = 20.0
GPU_P99_MS = 33.4
GPU_MAX_MS = 100.0           # NVIDIA 2026 stutter study: single 225 ms spikes hurt
GPU_WORST_WINDOW_DROP = 0.05  # Chrome smoothness metric: worst 1 s window of dropped frames
SW_P95_OVER_P50 = 2.0        # software: steady pacing rather than speed
SW_MAX_MS = 250.0
SW_WORST_WINDOW_DROP = 0.15
SW_FLOORED_P95_MS = 2.5 * 1000 / 60   # at its lowest resolution a software renderer must still repaint at 24 fps
SW_UNRENDERABLE_P50_MS = 2 * FRAME_MS  # under 30 fps: a machine that can't show the map
INPUT_P95_MS = 50.0          # RAIL: handle input within 50 ms
INPUT_SW_FRAMES = 3          # software: within three frames of its pace
SEEK_TOLERANCE_S = 0.35      # a step or click lands the voice on the card's moment
CAPTION_EARLY_MS = -45.0     # ITU-R BT.1359 detectability: 45 ms early ...
CAPTION_LATE_MS = 60.0       # ... EBU R37: at most 60 ms late
HOLD_MIN_MS, HOLD_MAX_MS = 400.0, 600.0   # AOSP long-press 400 ms, iOS minimumPressDuration 0.5 s
HOLD_FIRST_FRAME_MS = 50.0   # the fill starts on the first frame (well inside 100 ms)
MAX_FLASHES_PER_S = 3        # WCAG 2.3.1
FLASH_DELTA = 0.10           # WCAG 2.3.1 / ITU-R BT.1702: a flash is a pair of opposing changes in relative
FLASH_DARK_MAX = 0.80        # luminance of 10% or more, where the darker state is below 0.80
FLASH_AREA = 0.25            # ... over at least a quarter of a 10-degree field of view
FIELD_DEG, SCREEN_DEG = 10.0, 40.0  # a projector filling 40 degrees of view (a front-row seat)
CONCURRENT_MS = 167          # reversals this close together are one flash: half the period of a 3 Hz flash
# The photosensitivity check runs with every slider at its brightest, busiest setting, read from the
# page's own slider table (hues unchanged).

def worst_tune():
    with open(os.path.join(ROOT_DIR, "scripts", "dive.html"), encoding="utf-8") as fh:
        src = fh.read()
    rows = re.findall(r"\['(\w+)','[^']+',(-?[\d.]+),(-?[\d.]+),", src[src.index("const TUNE_UI="):src.index("const TUNE_PRE=")])
    assert len(rows) >= 9, rows
    return {k: float(hi) for k, lo, hi in rows if not k.startswith("hue")}
CAPTION_MIN_CAP_HEIGHT = 0.04  # proav.de 4 mm per metre of viewing distance -> 4% of the stage height
CAPTION_LIT_CONTRAST = 7.0   # WCAG AAA
CAPTION_TEXT_CONTRAST = 4.5  # WCAG AAA for large text
WARMUP_MS = 1500

ROOT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SERVER = os.path.join(ROOT_DIR, "scripts", "reply-audio-server.py")
SID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
RID = "20990101-120000-abcdef"
QID = "20990101-120030-fedcba"
DUR = 10.0
SOFTWARE = re.compile(r"SwiftShader|llvmpipe|Software|softpipe", re.I)


def _server_module():
    spec = importlib.util.spec_from_file_location("reply_audio_server_e2e", SERVER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def silent_mp3(seconds):
    """A valid MPEG-1 Layer III stream of silence: 48 kHz mono 64 kbit/s frames are exactly 192
    bytes, and a frame whose side info and main data are all zero decodes to silence."""
    frame = bytes([0xFF, 0xFB, 0x54, 0xC0]) + bytes(188)
    return frame * math.ceil(seconds / (1152 / 48000))


def free_pair():
    """A port whose neighbour below is free too (the server also listens on port - 1)."""
    for _ in range(50):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        try:
            with socket.socket() as s:
                s.bind(("127.0.0.1", port - 1))
            return port
        except OSError:
            continue
    raise RuntimeError("no free port pair")


SCRIPT_WORDS = ("The registry now keeps a small cache in front of the database. "
                "Lookups hit it ninety four percent of the time once it warms up. "
                "Writes go straight through and clear the entry. "
                "Two things are still open, and one question needs your call.").split()


def fixture(root):
    n = len(SCRIPT_WORDS)
    step = (DUR - 1.0) / n
    words = [[w, round(.4 + i * step, 3), round(.4 + i * step + step * .9, 3)] for i, w in enumerate(SCRIPT_WORDS)]
    reply = {
        "id": RID, "kind": "reply", "created": time.time() - 60, "status": "ready", "audio": RID + ".mp3",
        "session": SID[:8], "session_id": SID, "project": "dive-test", "style": "standard",
        "title": "Cache in front of the parts catalog", "script": " ".join(SCRIPT_WORDS), "words": words,
        "brief": {"tldr": "A read-through cache with write-through invalidation; two to-dos and one decision left.",
                  "blocks": [{"kind": "points", "title": "What changed", "items": ["Read-through cache — lookups skip the database",
                                                                                   "Writes clear the entry — no stale reads after an edit"]},
                             {"kind": "todo", "title": "Open", "items": ["Run the migration on test", "Tell QA what to retest"]}]},
        "visuals": [
            {"at": "ninety four percent", "kind": "callout", "data": {"text": "Cache hit rate once warm", "value": "94%"}, "t": 2.4},
            {"at": "writes go straight", "kind": "flow", "data": {"steps": ["Write", "Database", "Clear cache entry"]}, "f": 0.52},  # no word match: f is a share of the clip
            {"at": "two things are still open", "kind": "compare",
             "data": {"left": {"title": "Before", "items": ["Every lookup hits the database"]},
                      "right": {"title": "After", "items": ["94% served from memory"]}}, "t": 7.9},
        ],
    }
    questions = {
        "id": QID, "kind": "questions", "created": time.time() - 30, "status": "ready", "tool_use_id": "toolu_01DiveTest",
        "session": SID[:8], "session_id": SID, "project": "dive-test",
        "questions": [{"header": "Eviction", "question": "How should stale entries leave the cache? Evidence: https://example.com/notes#d1", "multiSelect": False,
                       "summary": "How stale entries leave the cache", "script": "How should stale entries leave the cache?",
                       "audio": QID + "-q0.mp3",
                       "options": [{"label": "Five-minute TTL (Recommended)", "description": "Simple, bounded staleness",
                                    "when": "five minutes of staleness is fine", "pros": ["One setting"], "cons": ["Up to five minutes stale"]},
                                   {"label": "Invalidate on write", "description": "Exact, a little more code"},
                                   {"label": "LRU only", "description": "No bound on staleness"}]}],
    }
    for e in (reply, questions):
        with open(os.path.join(root, e["id"] + ".json"), "w") as fh:
            json.dump(e, fh)
    with open(os.path.join(root, RID + ".mp3"), "wb") as fh:
        fh.write(silent_mp3(DUR))
    with open(os.path.join(root, QID + "-q0.mp3"), "wb") as fh:
        fh.write(silent_mp3(2.5))


MAP_NAME = "kitchen-refit"
MAP = {  # a made-up map: four groups, seven items, two of them waiting on others, two with decisions
    "title": "Kitchen refit", "updated": "2099-01-01T09:30:00Z", "chat": SID,
    "summary": "What is left before the builders start, and what can wait.",
    "groups": [
        {"id": "ready", "title": "Ready to go", "tone": "go", "body": "Nothing blocks these.", "items": [
            {"id": "tiles", "title": "Order the floor tiles", "subtitle": "Tile shop on the high street", "badge": "Quoted",
             "action": "Place the order for fourteen square metres", "body": "The quote holds until Friday.",
             "points": ["Grey, matte finish", "Ten percent spare"],
             "links": [{"label": "The quote", "url": "https://example.com/quote"}, {"label": "Not a link", "url": "javascript:alert(1)"}]},
            {"id": "sparky", "title": "Book the electrician", "action": "Pick a date in week two", "after": ["tiles"]}]},
        {"id": "waiting", "title": "Waiting on others", "tone": "wait", "items": [
            {"id": "permit", "title": "Council permit", "badge": "Submitted", "action": "Nothing to do until they reply"},
            {"id": "plumber", "title": "Plumber's quote", "action": "Chase on Monday"}]},
        {"id": "choose", "title": "Needs a decision", "tone": "decide", "items": [
            {"id": "worktop", "title": "Pick a worktop", "action": "Choose oak or quartz", "after": ["plumber"], "questions": [
                {"id": "material", "header": "Worktop?", "question": "Which worktop should go in?", "options": [
                    {"label": "Oak", "recommended": True, "gist": "Warm, needs oiling", "pros": ["Cheapest"], "cons": ["Marks easily"]},
                    {"label": "Quartz", "gist": "Hard wearing", "pros": ["No upkeep"], "cons": ["Twice the price"]}]},
                {"id": "edge", "header": "Edge", "question": "Which edge profile?", "options": [{"label": "Square"}, {"label": "Rounded"}]}]},
            {"id": "lights", "title": "Under-cabinet lights", "action": "Decide yes or no", "questions": [
                {"id": "fit", "header": "Lights?", "question": "Where should lights go?", "multi": True,
                 "options": [{"label": "Over the hob"}, {"label": "By the sink"}, {"label": "Along the window"}]}]}]},
        {"id": "drop", "title": "Not doing", "tone": "stop", "items": [
            {"id": "window", "title": "Move the window", "action": "Drop it: over budget"}]}]}


MADE_MAP = {  # what the stubbed model answers to Make map: made up, with a chat the server must replace
    "title": "Parts catalog cache", "summary": "The cache is in; a migration and a decision are left.",
    "chat": "99999999-8888-4777-8666-555555555555",
    "groups": [
        {"id": "now", "title": "Do now", "tone": "go", "items": [
            {"id": "migrate", "title": "Run the migration on test", "action": "Run it on test"},
            {"id": "qa", "title": "Tell QA what to retest", "action": "Send QA the list", "after": ["migrate"]}]},
        {"id": "decide", "title": "Decide", "tone": "decide", "items": [
            {"id": "evict", "title": "Pick how entries leave", "action": "Choose an eviction rule", "questions": [
                {"id": "q1", "header": "Eviction", "question": "How should stale entries leave the cache?", "options": [
                    {"label": "Five-minute TTL", "recommended": True, "gist": "Simple, bounded staleness"},
                    {"label": "Invalidate on write", "gist": "Exact, a little more code"}]}]}]}]}


SHED_NAME = "garden-shed"
SHED = {  # a made-up map with real `after` links, so it draws as a flow: a chain of four to the goal
    "title": "Garden shed", "updated": "2099-01-02T08:00:00Z", "chat": SID,
    "summary": "From bare lawn to a shed with a roof on.",
    "groups": [
        {"id": "now", "title": "Do now", "tone": "go", "items": [
            {"id": "slab", "title": "Pour the concrete slab", "action": "Book the mixer for Saturday"},
            {"id": "order", "title": "Order the timber", "action": "Send the cut list to the yard", "who": {"doing": "Sam"}}]},
        {"id": "build", "title": "Build", "tone": "info", "body": "In order, one after another.", "items": [
            {"id": "frame", "title": "Frame the walls", "action": "Two days with a helper", "after": ["slab", "order"]},
            {"id": "roof", "title": "Fit the roof", "action": "Sheets first, then battens", "after": ["frame"]},
            {"id": "felt", "title": "Felt and gutter", "action": "Lap the felt from the bottom up", "after": ["roof", "windows"]}]},
        {"id": "choose", "title": "Choose", "tone": "decide", "items": [
            {"id": "door", "title": "Pick a door", "action": "Choose a door style", "questions": [
                {"id": "style", "header": "Door", "question": "Which door should the shed have?", "options": [
                    {"label": "Ledged and braced", "recommended": True, "gist": "Simple and sturdy",
                     "pros": ["Cheapest", "Easy to hang"], "cons": ["Can drop over time"]},
                    {"label": "Panelled", "gist": "Looks like a house door", "pros": ["Stays square"], "cons": ["Twice the price", "Heavier"]},
                    {"label": "Double doors", "gist": "Room for the mower", "pros": ["Wide opening"], "cons": ["Needs a bolt"]}]}]},
            {"id": "windows", "title": "Pick the windows", "action": "Choose the glazing", "who": {"decides": "Alex"}, "questions": [
                {"id": "glass", "header": "Glazing", "question": "Single or double glazing?", "options": [
                    {"label": "Single", "gist": "Fine for storage", "pros": ["Cheap"], "cons": ["Cold"]},
                    {"label": "Double", "recommended": True, "gist": "Warmer for a workshop", "pros": ["Quiet", "Warm"], "cons": ["Costs more"]}]}]}]},
        {"id": "waiting", "title": "Waiting on others", "tone": "wait", "items": [
            {"id": "neighbour", "title": "Neighbour's OK on the fence line", "action": "Wait for their reply"}]},
        {"id": "parked", "title": "Parked", "tone": "stop", "items": [
            {"id": "solar", "title": "Solar light", "action": "Nothing until spring"}]}]}

BAKE_NAME = "bake-sale"
BAKE = {  # a made-up map with no `after` links at all: it reads as a ranked board, not an empty flow
    "title": "School bake sale", "updated": "2099-01-03T08:00:00Z", "chat": SID,
    "summary": "Saturday morning in the hall.",
    "groups": [
        {"id": "go", "title": "Get going", "tone": "go", "items": [
            {"id": "flyers", "title": "Print the flyers", "action": "Send the file to the printer today"},
            {"id": "float", "title": "Get a cash float", "action": "Ask the bank"}]},
        {"id": "decide", "title": "Decide", "tone": "decide", "items": [
            {"id": "price", "title": "Set the prices", "action": "Pick a price list", "questions": [
                {"id": "list", "header": "Prices", "question": "How should cakes be priced?", "options": [
                    {"label": "One price for all", "recommended": True}, {"label": "By size"}]}]}]},
        {"id": "wait", "title": "Waiting", "tone": "wait", "items": [
            {"id": "hall", "title": "Hall booking", "action": "Wait for the caretaker to confirm"}]},
        {"id": "later", "title": "Not this year", "tone": "stop", "items": [
            {"id": "raffle", "title": "Raffle", "action": "Nothing until next year"}]}]}


MIX_NAME = "closing-mix"
MIX = {  # a made-up map with a known mix: a, b and c closed out (ticked, Merged badge, answered); d, e, f open
    "title": "Closing mix", "updated": "2098-01-01T08:00:00Z", "chat": SID,
    "groups": [
        {"id": "ship", "title": "Ship", "tone": "go", "items": [
            {"id": "a", "title": "Ticked off"},
            {"id": "b", "title": "Finished elsewhere", "badge": "Merged"},
            {"id": "c", "title": "Answered", "questions": [
                {"id": "x", "header": "Colour", "question": "Which colour?", "options": [{"label": "Red"}, {"label": "Blue"}]}]},
            {"id": "d", "title": "Half answered", "questions": [
                {"id": "x", "header": "Size", "question": "Which size?", "options": [{"label": "Small"}, {"label": "Large"}]},
                {"id": "y", "header": "Day", "question": "Which day?", "options": [{"label": "Monday"}, {"label": "Friday"}]}]},
            {"id": "e", "title": "Still to do", "action": "After the half-answered one", "after": ["d"]}]},
        {"id": "pick", "title": "Pick", "tone": "decide", "items": [
            {"id": "f", "title": "Not looked at yet", "after": ["d"]}]}]}


def map_fixture(data):
    os.makedirs(os.path.join(data, "maps"))
    for name, m in ((MAP_NAME, MAP), (SHED_NAME, SHED), (BAKE_NAME, BAKE), (MIX_NAME, MIX)):
        with open(os.path.join(data, "maps", name + ".json"), "w") as fh:
            json.dump(m, fh)
    with open(os.path.join(data, "maps", MIX_NAME + ".checks.json"), "w") as fh:
        json.dump({"checked": ["a"]}, fh)
    with open(os.path.join(data, "maps", MIX_NAME + ".answers.json"), "w") as fh:
        json.dump({"answers": [{"item": i, "q": "x", "choice": [c], "other": "", "note": "", "at": 0, "sent": None}
                               for i, c in (("c", "Red"), ("d", "Small"))]}, fh)


# The brain: five made-up chats around a house. Porch (open, two decisions) and Pond (working) link the same PR;
# Gate (closed, one decision) links an issue in Porch's repo; Rain barrel is open with no map yet (made when
# opened); Bird box closed an hour ago with nothing waiting (settled). Written in a test and taken away after.
def brain_sid(c):
    return c * 4 + "-1111-4222-8333-444455556666"


BRAIN_PR = "https://github.com/acme/porch/pull/12"
BRAIN = {  # key: (title, session status or None for closed, maps)
    "b1b1b1b1": ("Porch lights", "idle"),
    "b2b2b2b2": ("Pond pump", "busy"),
    "b3b3b3b3": ("Gate latch", None),
    "b4b4b4b4": ("Rain barrel", "idle"),
    "b5b5b5b5": ("Bird box", None),
}
BRAIN_HISTORY = "r-20990101-090000-b1b1b1"


def brain_maps():
    q = lambda qid, text: {"id": qid, "header": "", "question": text, "options": [{"label": "Yes"}, {"label": "No"}]}
    porch = {"title": "Porch lights", "updated": "2099-01-02T09:00:00Z", "chat": brain_sid("b1"), "summary": "Two calls left.", "groups": [
        {"id": "d", "title": "Needs you", "tone": "decide", "items": [
            {"id": "bulb", "title": "Pick a bulb", "action": "Warm or cool", "questions": [{"id": "q", "question": "Which light?", "options": [
                {"label": "Warm", "recommended": True, "gist": "Softer at night", "cons": ["Dimmer"]}, {"label": "Cool", "gist": "Brighter", "cons": ["Harsh"]}]}],
             "links": [{"label": "PR 12", "url": BRAIN_PR}]},
            {"id": "timer", "title": "Timer or sensor", "questions": [q("q", "A motion sensor?")]}]},
        {"id": "g", "title": "AI doing", "tone": "go", "items": [{"id": "wire", "title": "Run the wire", "who": {"doing": "a helper"}}]},
        {"id": "i", "title": "Done, for reference", "tone": "info", "items": [{"id": "box", "title": "Junction box", "badge": "done"}]}]}
    pond = {"title": "Pond pump", "updated": "2099-01-02T09:00:00Z", "chat": brain_sid("b2"), "groups": [
        {"id": "g", "title": "AI doing", "tone": "go", "items": [
            {"id": "pump", "title": "Wire the pump", "body": "Same change as " + BRAIN_PR + ".", "who": {"doing": "a helper"}}]}]}
    gate = {"title": "Gate latch", "updated": "2099-01-02T09:00:00Z", "chat": brain_sid("b3"), "groups": [
        {"id": "d", "title": "Needs you", "tone": "decide", "items": [
            {"id": "latch", "title": "Which latch", "questions": [q("q", "Brass?")],
             "links": [{"label": "Issue 7", "url": "https://github.com/acme/porch/issues/7"}]}]}]}
    first = {"title": "Porch: first pass", "updated": "2099-01-01T09:00:00Z", "chat": brain_sid("b1"), "groups": [
        {"id": "g", "title": "Go", "tone": "go", "items": [{"id": "measure", "title": "Measure the porch"}]}]}
    return {"chat-b1b1b1b1": porch, "chat-b2b2b2b2": pond, "chat-b3b3b3b3": gate, BRAIN_HISTORY: first}


def brain_fixture(home, data, pid):
    """Writes the brain's chats; returns every path written, to take away after."""
    made = []

    def put(path, obj, lines=False):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("\n".join(json.dumps(o) for o in obj) + "\n" if lines else json.dumps(obj))
        made.append(path)
    for name, m in brain_maps().items():
        put(os.path.join(data, "maps", name + ".json"), m)
    for i, (key, (title, status)) in enumerate(BRAIN.items()):
        sid = brain_sid(key[:2])
        put(os.path.join(home, ".claude", "projects", "-brain", sid + ".jsonl"),
            [{"type": "custom-title", "customTitle": title}, {"type": "user", "message": {"role": "user", "content": f"Sort out the {title.lower()}."}},
             {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "On it: two parts left."}]}}], lines=True)
        if status:
            put(os.path.join(home, ".claude", "sessions", f"{90 + i}.json"),
                {"pid": pid, "sessionId": sid, "status": status, "cwd": "/tmp/" + key})
    put(os.path.join(data, "r", "20990101-080000-b5b5b5.json"),
        {"id": "20990101-080000-b5b5b5", "kind": "reply", "created": time.time() - 3600, "status": "ready",
         "session": brain_sid("b5")[:8], "session_id": brain_sid("b5"), "script": "Done."})
    return made


def pct(xs, p):
    s = sorted(xs)
    return s[min(len(s) - 1, int(len(s) * p))] if s else 0.0


def worst_window_drop(intervals):
    """Chrome's smoothness metric: the worst 1 s sliding window's share of dropped frames."""
    worst, t, marks = 0, 0.0, []
    for d in intervals:
        t += d
        marks.append((t, max(0, round(d / FRAME_MS) - 1)))
    for i, (end, _) in enumerate(marks):
        start = end - 1000
        win = [m for m in marks[:i + 1] if m[0] > start]
        worst = max(worst, sum(m[1] for m in win))
    # whole frames over 60: 1000 / FRAME_MS is 59.99999999999999, which made 9 dropped frames 0.15000000000000002
    return worst / 60


def worst_window_at(intervals, at):
    """Where worst_window_drop's worst second lands: (share dropped, start ms, end ms) on the frames' own clock
    (`at`, ms since the view opened), so a failure on a slow runner says which step it was."""
    worst = (0, 0.0, 0.0)
    marks = [(t, max(0, round(d / FRAME_MS) - 1)) for d, t in zip(intervals, at)]
    for i, (end, _) in enumerate(marks):
        drop = sum(m[1] for m in marks[:i + 1] if m[0] > end - 1000)
        if drop > worst[0]:
            worst = (drop, end - 1000, end)
    return worst[0] / 60, worst[1], worst[2]


def contrast(fg, bg):
    def lum(c):
        def ch(v):
            v /= 255
            return v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4
        return .2126 * ch(c[0]) + .7152 * ch(c[1]) + .0722 * ch(c[2])
    a, b = sorted((lum(fg), lum(bg)), reverse=True)
    return (a + .05) / (b + .05)


def rgba(s):
    nums = [float(x) for x in re.findall(r"[\d.]+", s)]
    return nums + [1.0] * (4 - len(nums))


def wait_js(page, expr, timeout=10000):
    """page.wait_for_function evaluates a string, which the page's CSP (no unsafe-eval) refuses;
    page.evaluate goes through the debugger, so poll with that and keep the real CSP on."""
    end = time.time() + timeout / 1000
    while time.time() < end:
        if page.evaluate(expr):
            return
        time.sleep(.03)
    raise AssertionError(f"timed out waiting for {expr}")


PROBE = {"delta": FLASH_DELTA, "dark": FLASH_DARK_MAX, "win": CONCURRENT_MS / 1000}  # the page's tracker runs on these


def pixel_marks(lum_frames, w, h, cell):
    """The page's per-pixel tracker (FS_PSTATE, FS_PMARK) in Python, for synthetic frames: each
    pixel reverses on a `delta` move against its last extreme (darker state under `dark`), and each
    cell reports the share of its pixels that reversed up, and down, within `win`. Takes frames of
    (ms, [luminance 0-1 per pixel, bottom row first]); returns flash_rate's frames."""
    n = w * h
    lo = hi = None
    d, age = [0] * n, [100.0] * n
    out, last = [], None
    cw, ch = w // cell, h // cell
    for t, L in lum_frames:
        if lo is None:
            lo, hi = list(L), list(L)
        else:
            dt = (t - last) / 1000
            for k in range(n):
                lo[k], hi[k], age[k] = min(lo[k], L[k]), max(hi[k], L[k]), min(age[k] + dt, 100.0)
                if L[k] - lo[k] >= FLASH_DELTA and lo[k] < FLASH_DARK_MAX and d[k] != 1:
                    d[k], lo[k], hi[k], age[k] = 1, L[k], L[k], 0.0
                elif hi[k] - L[k] >= FLASH_DELTA and L[k] < FLASH_DARK_MAX and d[k] != -1:
                    d[k], lo[k], hi[k], age[k] = -1, L[k], L[k], 0.0
        last = t
        cells = bytearray(2 * cw * ch)
        for cy in range(ch):
            for cx in range(cw):
                up = down = 0
                for y in range(cy * cell, cy * cell + cell):
                    for x in range(cx * cell, cx * cell + cell):
                        k = y * w + x
                        if age[k] <= CONCURRENT_MS / 1000:
                            up += d[k] == 1
                            down += d[k] == -1
                c = cy * cw + cx
                cells[2 * c], cells[2 * c + 1] = round(255 * up / cell ** 2), round(255 * down / cell ** 2)
        out.append((t, cw, ch, bytes(cells)))
    return out


def flash_rate(frames):
    """WCAG 2.3.1 for a big projector: the screen fills 40 degrees of view, so WCAG's 10-degree
    field is a square a quarter of the screen wide. frames: (ms, w, h, cells), each cell two bytes:
    the share of its pixels that reversed up, and down, within CONCURRENT_MS (see pixel_marks). A
    field flips direction when its net reversal (up minus down) reaches a quarter of its area: a flash
    moves an area one way, while a moving pattern lights as many pixels as it darkens and is motion,
    not a flash. Two flips are a flash. Returns (worst flashes in any second in any field, where,
    sizes, [(ms, share of the whole screen reversing together)])."""
    worst, where, segs, i, screen = 0, "", 0, 0, []
    while i < len(frames):  # the render size changes as the governor settles: one segment per size
        j = i
        while j < len(frames) and frames[j][1:3] == frames[i][1:3]:
            j += 1
        seg, i = frames[i:j], j
        if len(seg) < 30:
            continue
        segs += 1
        w, h = seg[0][1], seg[0][2]
        F = max(2, min(h, round(w * FIELD_DEG / SCREEN_DEG)))     # a 10-degree field, in cells
        fdir, flips = {}, {}
        for t, _, _, cells in seg:
            sums = []
            for d in (0, 1):                                       # 0: up, 1: down
                P = [[0] * (w + 1) for _ in range(h + 1)]          # prefix sums: any field in O(1)
                for y in range(h):
                    row = 0
                    for x in range(w):
                        row += cells[2 * (y * w + x) + d]
                        P[y + 1][x + 1] = P[y][x + 1] + row
                sums.append(P)
            screen.append((t, abs(sums[0][h][w] - sums[1][h][w]) / 255 / (w * h)))
            for y in range(h - F + 1):
                for x in range(w - F + 1):
                    up, down = (P[y + F][x + F] - P[y][x + F] - P[y + F][x] + P[y][x] for P in sums)
                    d = 1 if up > down else -1                     # the field turns the way its net change goes
                    if abs(up - down) / 255 >= F * F * FLASH_AREA and fdir.get((x, y)) != d:
                        fdir[(x, y)] = d
                        flips.setdefault((x, y), []).append(t)
        for (x, y), ts in flips.items():                           # flashes in any 1 s = flips // 2
            a = 0
            for b in range(len(ts)):
                while ts[b] - ts[a] > 1000:
                    a += 1
                if (b - a + 1) // 2 > worst:
                    worst = (b - a + 1) // 2
                    where = f"field at cells x={x}..{x + F - 1}/{w}, y={y}..{y + F - 1}/{h} (from the bottom), {ts[a] / 1000:.1f} s"
    return worst, where, segs, screen


LEARNED = {"what": "Release notes tell users what changed in this train.",
           "how": ["Merged PRs carry a changelog line", "The notes script gathers them"],
           "parts": [{"name": "scripts/notes.py", "role": "builds the notes from PR titles"}],
           "needs": [{"name": "Ship it", "why": "notes describe what merged"}],
           "options": [{"label": "Draft them now", "when": "pick this when the train is merged", "cost": "an hour of writing"},
                       {"label": "Hand to Sam", "when": "Sam is around", "cost": "waits on Sam"}],
           "ask": "Who writes the notes, and when.", "pick": "Draft them now: the train is merged.",
           "sources": ["scripts/notes.py:12"]}

class FlashDetector(unittest.TestCase):
    """The flash analysis on synthetic frames (via pixel_marks): what it must catch and must not."""

    CELL, W, H, FPS = 3, 20, 11, 60   # 20x11 cells of 3x3 pixels

    def run_frames(self, lum_at, seconds=2.0):
        w, h = self.W * self.CELL, self.H * self.CELL
        frames = [(i * 1000 / self.FPS, [lum_at(i / self.FPS, k % w, k // w) for k in range(w * h)])
                  for i in range(int(seconds * self.FPS))]
        return flash_rate(pixel_marks(frames, w, h, self.CELL))[0]

    def square(self, hz, lo, hi):
        return lambda t, x, y: hi if int(t * hz * 2) % 2 else lo

    def test_full_screen_flashing_five_times_a_second_fails(self):
        self.assertGreater(self.run_frames(self.square(5, .04, .5)), MAX_FLASHES_PER_S)

    def test_full_screen_flashing_twice_a_second_passes(self):
        self.assertLessEqual(self.run_frames(self.square(2, .04, .5)), 2)

    def test_a_quarter_of_a_field_is_enough_to_count(self):
        sq = self.square(6, .04, .5)   # a 5x5-cell field; 2x4 cells is just over a quarter of it
        self.assertGreater(self.run_frames(lambda t, x, y: sq(t, x, y) if x < 4 * self.CELL and y < 2 * self.CELL else .04),
                           MAX_FLASHES_PER_S)

    def test_a_small_spot_or_a_faint_change_does_not_count(self):
        sq = self.square(8, .04, .5)
        self.assertEqual(self.run_frames(lambda t, x, y: sq(t, x, y) if x < 3 * self.CELL and y < self.CELL else .04), 0)
        self.assertEqual(self.run_frames(self.square(8, .4, .47)), 0)          # under a 10% change

    def test_bright_changes_above_the_dark_limit_do_not_count(self):
        self.assertEqual(self.run_frames(self.square(8, .85, 1.0)), 0)        # darker state over 0.8

    def test_a_thin_bright_line_sweeping_by_is_not_a_flash(self):
        # one pixel wide, full contrast, crossing the screen 6 times a second: little area flashes
        w = self.W * self.CELL
        self.assertEqual(self.run_frames(lambda t, x, y: 1.0 if x == int(t * 6 * w) % w else .02), 0)

    def test_scrolling_stripes_are_motion_not_flashing(self):
        # full-contrast stripes 4 px apart sweeping across at 30 px/s: every pixel reverses, half each way
        self.assertEqual(self.run_frames(lambda t, x, y: .6 if int(x + t * 30) % 8 < 4 else .02), 0)

    def test_staggered_flashing_is_counted_once(self):
        # every pixel flashes at 5 Hz, phases spread 0.2 s across the screen (0.05 s within a field)
        w = self.W * self.CELL
        self.assertIn(self.run_frames(lambda t, x, y: .5 if int((t - x / w * .2) * 10) % 2 else .04), (4, 5))


class FrameWindow(unittest.TestCase):
    """The worst-second dropped-frame share on synthetic 60 Hz frame intervals."""

    def second_with(self, dropped):
        # 3 s of 60 Hz frames with `dropped` doubled frames bunched into the middle second
        return [FRAME_MS] * 60 + [2 * FRAME_MS] * dropped + [FRAME_MS] * (60 - 2 * dropped) + [FRAME_MS] * 60

    def test_counts_whole_frames_against_the_limits(self):
        self.assertEqual(worst_window_drop([FRAME_MS] * 180), 0)
        self.assertLessEqual(worst_window_drop(self.second_with(9)), SW_WORST_WINDOW_DROP)  # 9 of 60 is the limit
        self.assertGreater(worst_window_drop(self.second_with(10)), SW_WORST_WINDOW_DROP)
        self.assertLessEqual(worst_window_drop(self.second_with(3)), GPU_WORST_WINDOW_DROP)
        self.assertGreater(worst_window_drop(self.second_with(4)), GPU_WORST_WINDOW_DROP)

    def test_a_long_stall_counts_every_frame_it_skipped(self):
        self.assertEqual(worst_window_drop([FRAME_MS] * 60 + [11 * FRAME_MS] + [FRAME_MS] * 60), 10 / 60)


@unittest.skipIf(sync_playwright is None, "Playwright not installed")
class DiveEndToEnd(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="dive-e2e-")
        home = os.path.join(cls.tmp, "home")
        data = os.path.join(cls.tmp, "data")
        root = os.path.join(data, "r")
        os.makedirs(root)
        work = os.path.join(cls.tmp, "work")
        os.makedirs(work)
        proj = os.path.join(home, ".claude", "projects", "-dive-test")
        os.makedirs(proj)
        with open(os.path.join(proj, SID + ".jsonl"), "w") as fh:  # a closed chat that can be resumed
            fh.write(json.dumps({"type": "user", "cwd": work, "message": {"role": "user", "content": "hi"}}) + "\n")
        fixture(root)
        map_fixture(data)
        cls.data = data
        cls.port = free_pair()
        # Sending a map's answers goes through the real respond machinery, which would reopen the closed
        # chat in tmux: stand-ins for tmux and claude that only fail keep any real chat out of it. The one
        # headless call the page can start (`claude -p`, Make map) gets a made-up map after a second.
        fake = os.path.join(cls.tmp, "bin")
        os.makedirs(fake)
        cls.made = os.path.join(cls.tmp, "made-map.json")
        with open(cls.made, "w") as fh:
            json.dump(MADE_MAP, fh)
        cls.learned = os.path.join(cls.tmp, "learned.json")
        with open(cls.learned, "w") as fh:
            json.dump(LEARNED, fh)
        for tool, script in (("tmux", "exit 1\n"),
                             ("claude", 'for a in "$@"; do if [ "$a" = "-p" ]; then cat >"$0.in"; sleep 1; '
                                        f'if grep -q "<card>" "$0.in"; then echo x >>"$0.learns"; cat "{cls.learned}"; '
                                        f'else cat "{cls.made}"; fi; exit 0; fi; done\nexit 1\n')):
            with open(os.path.join(fake, tool), "w") as fh:
                fh.write("#!/bin/sh\n" + script)
            os.chmod(os.path.join(fake, tool), 0o755)
        cls.fake = fake
        # Next chat ranks by rule here (REPLIES_NEXT_MODEL=0), and thin cards aren't filled in (REPLIES_CARD_FILL=0):
        # their model calls would share the stand-in claude with Make map and Learn more. Moving kinds to the AI
        # (REPLIES_AI_KINDS=1), experimental and off by default, is on so its page stays covered
        env = dict(os.environ, HOME=home, REPLIES_HOME=data, REPLIES_REQUIRE_KEY="0", REPLIES_NEXT_MODEL="0", REPLIES_CARD_FILL="0", REPLIES_AI_KINDS="1",
                   PATH=fake + os.pathsep + os.environ.get("PATH", ""))
        cls.log = open(os.path.join(cls.tmp, "server.log"), "w")
        cls.proc = subprocess.Popen([sys.executable, "-I", SERVER, str(cls.port)], env=env, stdout=cls.log, stderr=cls.log)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/api/style", timeout=1).read()
                break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("server didn't start")
        cls.pw = sync_playwright().start()
        args = ["--enable-unsafe-swiftshader", "--ignore-gpu-blocklist", "--autoplay-policy=no-user-gesture-required"]
        if os.environ.get("REPLIES_E2E_GL"):  # swiftshader (CI), or metal for real GPU timing on a Mac
            args.append("--use-angle=" + os.environ["REPLIES_E2E_GL"])
        # REPLIES_E2E_CHANNEL=chromium runs full Chromium in new-headless mode, which uses the GPU
        # where there is one (the default headless shell renders in software)
        channel = os.environ.get("REPLIES_E2E_CHANNEL") or None
        cls.browser = cls.pw.chromium.launch(args=args, channel=channel)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.proc.terminate()
        cls.proc.wait(5)
        cls.log.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def page(self, init=None, **kw):
        # a projector: 16:9 at 1080p backing pixels
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=1.5, **kw)
        ctx.add_init_script("""window.__vib=[];Object.defineProperty(Navigator.prototype,'vibrate',
          {configurable:true,value:p=>{window.__vib.push(p);return true}});""")
        if init:
            ctx.add_init_script(init)
        page = ctx.new_page()
        slow = float(os.environ.get("REPLIES_E2E_CPU_SLOWDOWN") or 0)  # e.g. 4: a slow CI runner, locally
        if slow > 1:
            ctx.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slow})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(self.base + "/")
        page.wait_for_selector(f'.play[data-key="{RID}"]')
        return ctx, page

    def hold_and_release(self, page, ms=650):
        page.locator(f'.play[data-key="{RID}"]').scroll_into_view_if_needed()  # question cards above it can push it below the fold
        b = page.locator(f'.play[data-key="{RID}"]').bounding_box()
        page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)
        page.mouse.down()
        page.wait_for_timeout(120)
        page.evaluate("last='';render()")  # the feed redraws mid-hold (a poll does this): the charge must carry over
        page.wait_for_timeout(140)
        mid = page.evaluate(f"""(()=>{{const b=document.querySelector('.play[data-key="{RID}"]');
          return {{charge:b.classList.contains('dv-charge'),p:+getComputedStyle(b).getPropertyValue('--dvp'),
                  a:+getComputedStyle(b).getPropertyValue('--dva'),dive:!document.getElementById('dive').hidden}}}})()""")
        page.wait_for_timeout(ms - 260)
        armed = page.evaluate(f"document.querySelector('.play[data-key=\"{RID}\"]').classList.contains('dv-armed')")
        page.mouse.up()
        return mid, armed

    # The flash probe reads the canvas back and walks its pixels on the page's main thread 30 times a
    # second (4-10 ms a call, ~20 ms at p95 on a loaded machine). That is test-only work inside the
    # frames being timed, so the run is made twice: timed without the probe, and probed without timing.
    def test_full_run_on_the_map(self):
        self.full_run(probe=False)

    def test_full_run_stays_under_the_flash_limit(self):
        self.full_run(probe=True)

    def full_run(self, probe):
        # the run ticks a to-do on the server; untick it so each run starts from the same reply
        self.addCleanup(lambda: urllib.request.urlopen(urllib.request.Request(
            f"{self.base}/api/brief/check", headers={"X-Replies": "1", "Content-Type": "application/json"},
            data=json.dumps({"id": RID, "key": "1.0", "done": False}).encode())).read())
        init = f"localStorage.setItem('replies-dive-tune',{json.dumps(json.dumps(worst_tune()))});"
        ctx, page = self.page(init=init + (f"window.__diveProbe={json.dumps(PROBE)};" if probe else ""))
        self.addCleanup(ctx.close)  # a failed run must not leave its dive running beside the next one
        sent = []

        def respond(route):  # would type into a real chat: capture the payload instead
            sent.append(json.loads(route.request.post_data))
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"id": QID + ".resp-00000000", "status": "queued"}))
        page.route("**/api/respond", respond)

        # 1. the hold: charges and shakes before it commits, ticks, locks, launches on release
        mid, armed = self.hold_and_release(page)
        self.assertTrue(mid["charge"], "the button should be charging mid-hold")
        self.assertGreater(mid["p"], .3)
        self.assertGreater(mid["a"], .5, "the shake should be building")
        self.assertFalse(mid["dive"], "nothing launches before the hold commits")
        self.assertTrue(armed)
        page.wait_for_selector("#dive:not([hidden])")
        st = page.evaluate("__dive.stats()")
        hold = st["hold"]
        self.assertLessEqual(hold["firstFrame"], HOLD_FIRST_FRAME_MS)
        self.assertGreaterEqual(hold["armed"], HOLD_MIN_MS)
        self.assertLessEqual(hold["armed"], HOLD_MAX_MS + 2 * FRAME_MS)
        vib = page.evaluate("window.__vib")
        self.assertEqual(vib[:3], [12, 12, 12], "a tick at each quarter")
        self.assertIsInstance(vib[3], list, "a stronger pattern when it locks")
        self.assertIsNone(page.evaluate("cur"), "the release must not also start the normal player")
        wait_js(page, "__dive.stats().fullscreen", 3000)
        self.assertEqual(page.evaluate("document.fullscreenElement&&document.fullscreenElement.id"), "dive")

        # 2. the map: the reply, its points in spoken order, the decisions with their options
        wait_js(page, "__dive.stats().phase==='narr'&&__dive.stats().t>0", 15000)
        nodes = page.evaluate("__dive.nodes()")
        kinds = [n["kind"] for n in nodes]
        self.assertEqual(kinds[:5], ["root", "callout", "flow", "compare", "hub"], kinds)
        self.assertEqual(kinds.count("todo"), 2)
        self.assertEqual(kinds.count("q"), 1)
        self.assertEqual(kinds.count("opt"), 2 + 2 + 3)
        pts = {n["kind"]: n for n in nodes}
        self.assertAlmostEqual(pts["flow"]["t"], 0.52 * 10, delta=0.6, msg=pts)  # the flow has only a share f of the clip
        self.assertLess(pts["callout"]["x"], pts["flow"]["x"])
        self.assertLess(pts["flow"]["x"], pts["compare"]["x"])
        # drawn at the screen's own resolution (1.5x here), not scaled up
        cvs = page.evaluate("__dive.stats().canvas")
        # drawn at the screen's own pixels; a slow renderer may step down, but never under 1 per CSS px
        st0 = page.evaluate("__dive.stats()")
        want = 1.5 if st0["q"] == 1 else st0["dpr"]
        self.assertGreaterEqual(st0["dpr"], 1)
        self.assertEqual(cvs["w"], round(cvs["css"] * want))
        self.assertEqual(cvs["h"], round(cvs["cssH"] * want))
        if not self.software(st0):
            self.assertEqual(st0["q"], 1, "a GPU keeps the full resolution")
        wait_js(page, "!!document.querySelector('.dv-cap .n')", 5000)
        self.check_caption(page)

        # 3. stepping: the arrow keys move between points and the voice follows
        ids = [n["id"] for n in nodes]
        page.keyboard.press("ArrowRight")
        self.wait_on(page, pts["callout"])
        page.keyboard.press("ArrowRight")
        self.wait_on(page, pts["flow"])
        page.keyboard.press("ArrowLeft")
        self.wait_on(page, pts["callout"])
        # dragging explores freely (Follow lets go) and a mouse wheel zooms
        cam0 = page.evaluate("__dive.stats().cam")
        self.drag(page)
        st = page.evaluate("__dive.stats()")
        self.assertFalse(st["follow"], "a drag hands the camera to you")
        self.assertGreater(abs(st["cam"]["x"] - cam0["x"]) * st["cam"]["z"], 60)
        page.mouse.wheel(0, 240)
        page.wait_for_timeout(80)
        self.assertLess(page.evaluate("__dive.stats().cam.z"), st["cam"]["z"])
        # the overview fits every card on screen
        page.keyboard.press("KeyO")
        page.wait_for_timeout(1600)
        box = page.locator(".dv-cv").bounding_box()
        for n in nodes:
            rr = page.evaluate(f"__dive.rect({json.dumps(n['id'])})")
            self.assertGreaterEqual(rr["x"], box["x"] - 1, n)
            self.assertLessEqual(rr["x"] + rr["w"], box["x"] + box["width"] + 1, n)
            self.assertGreaterEqual(rr["y"], box["y"] - 1, n)
            self.assertLessEqual(rr["y"] + rr["h"], box["y"] + box["height"] + 1, n)
        # clicking a card jumps there, voice and all
        self.click_card(page, pts["root"])
        self.wait_on(page, pts["root"])
        self.assertTrue(page.evaluate("__dive.stats().follow"))
        # after exploring, F comes back to where the voice is
        self.drag(page)
        self.assertFalse(page.evaluate("__dive.stats().follow"))
        page.wait_for_timeout(300)
        page.keyboard.press("KeyF")
        st = page.evaluate("__dive.stats()")
        self.assertTrue(st["follow"])
        self.assertEqual(st["focus"], ids[st_cur(st, nodes)], "Follow returns to where the voice is")

        # 4. the decisions open when the voice ends: two to-dos and one question
        page.wait_for_selector(".dv-gate:not([hidden])", timeout=20000)
        self.assertIn("Run the migration", page.inner_text(".dv-gq"))
        # move to "Still open" and press Space the instant the next question shows (no CI round trip, which
        # on a slow runner lands past the 350 ms guard): a press as the panel opens isn't a choice
        page.evaluate("""() => { const q = document.querySelector('.dv-gq');
            new MutationObserver((_, o) => { if (!q.textContent.includes('Tell QA')) return; o.disconnect();
                for (const code of ['ArrowRight', 'Space'])
                    dispatchEvent(new KeyboardEvent('keydown', {code, key: code === 'Space' ? ' ' : code, bubbles: true}));
            }).observe(q, {childList: true, characterData: true, subtree: true}); }""")
        page.keyboard.press("Digit1")                     # Done
        wait_js(page, "document.querySelector('.dv-gq').textContent.includes('Tell QA')", 10000)
        page.wait_for_timeout(450)
        self.assertIn("Tell QA", page.inner_text(".dv-gq"), "a press in a decision's first 350 ms must not choose")
        page.keyboard.press("Space")                      # ... now it chooses "Still open"
        wait_js(page, "document.querySelector('.dv-gq').textContent.includes('stale entries')", 10000)
        self.assertEqual(page.locator(".dv-o.rec").count(), 0, "no option carries a recommended stamp")
        ttl = page.text_content(".dv-o[data-i='0']")
        for part in ("Pick if five minutes of staleness is fine", "+ One setting", "− Up to five minutes stale"):
            self.assertIn(part, ttl, "each option lays out its trade-offs")
        self.assertIn("Claude leans Five-minute TTL", page.inner_text(".dv-ghint"), "the lean comes after the options")
        # the keys and tap that end a run land the instant the summary appears (no CI round trip)
        page.evaluate("""() => { const end = document.querySelector('.dv-end');
            new MutationObserver((_, o) => { if (end.hidden) return; o.disconnect();
                for (const code of ['Space', 'Enter'])
                    dispatchEvent(new KeyboardEvent('keydown', {code, key: code === 'Space' ? ' ' : code, bubbles: true}));
                document.querySelector(".dv-btn[data-a='send']").click();
                window.__earlyDone = true;
            }).observe(end, {attributes: true}); }""")
        # answer on the map itself: click "Invalidate on write" (the question's second option)
        page.wait_for_timeout(1200)  # the camera has settled on the question and its options
        opt = [n for n in nodes if n["kind"] == "opt"][-2]
        r = page.evaluate(f"__dive.rect({json.dumps(opt['id'])})")
        gate = page.locator(".dv-gate").bounding_box()
        self.assertLess(r["y"] + r["h"], gate["y"], "the options on the map sit clear of the decision panel")
        page.mouse.click(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        page.wait_for_selector(".dv-end:not([hidden])", timeout=15000)
        wait_js(page, "window.__earlyDone===true", 5000)

        # 5. nothing is sent by the keys or taps that end the run ...
        page.wait_for_timeout(700)
        self.assertEqual(sent, [], "a key or tap as the summary appears must not send answers")
        # ... the summary applies the decisions through the real endpoints when asked
        page.click(".dv-btn[data-a='send']")
        wait_js(page, "document.querySelector('.dv-msg').textContent.length>0")
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["entry"], QID)
        self.assertEqual(sent[0]["text"], "My answers, picked on the replies page. Eviction: Invalidate on write")
        srv = _server_module()
        self.assertEqual(srv.clean_response(sent[0]["text"]), sent[0]["text"])
        self.assertLessEqual(len(sent[0]["text"]), srv.MAX_RESPONSE_CHARS)
        page.click(".dv-btn[data-a='todo']")
        wait_js(page, "document.querySelector('.dv-msg').textContent.startsWith('Ticked')")
        brief = json.loads(urllib.request.urlopen(f"{self.base}/api/brief?id={RID}").read())
        self.assertEqual(brief["checked"], ["1.0"], "only the to-do chosen as Done is ticked")

        # 6. the numbers
        st = page.evaluate("__dive.stats()")
        if probe:
            self.check_photosensitive(page.evaluate("__dive.luma()"))
        else:
            self.assertEqual(page.evaluate("__dive.luma()")["frames"], [], "the timed run has no probe in its frames")
            self.report(st)
            if self.unrenderable(st) and not os.environ.get("REPLIES_E2E_STRICT"):
                print("  software renderer under 30 fps: frame timing reported, not enforced")
            else:
                self.check_frames(st)
                self.check_input(st)
            self.assertTrue(st["capLag"], "caption timing should be measured")
            for lag in st["capLag"]:
                self.assertGreaterEqual(lag, CAPTION_EARLY_MS)
                self.assertLessEqual(lag, CAPTION_LATE_MS)
        self.assertEqual(st["flashes"], [])
        self.assertEqual(self.errors, [])

        # 7. Back to the map keeps everything; Esc leaves and puts the page back
        page.wait_for_timeout(650)
        page.click(".dv-btn[data-a='map']")
        self.assertTrue(page.locator(".dv-end").is_hidden())
        self.assertFalse(page.locator(".dv-doneb").is_hidden(), "the summary stays one click away")
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        wait_js(page, "!document.fullscreenElement", 3000)

    def test_reduced_motion_and_a_short_tap(self):
        ctx, page = self.page(reduced_motion="reduce")
        page.locator(f'.play[data-key="{RID}"]').scroll_into_view_if_needed()  # question cards above it can push it below the fold
        b = page.locator(f'.play[data-key="{RID}"]').bounding_box()
        page.mouse.click(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2)  # a tap plays, as before
        wait_js(page, "cur!==null&&!audio.paused&&audio.currentTime>0", 10000)  # really playing, so pausing can't cut off play()
        self.assertTrue(page.locator("#dive").is_hidden())
        page.evaluate("audio.pause()")
        mid, armed = self.hold_and_release(page)
        self.assertEqual(mid["a"], 0, "no shake with reduced motion")
        self.assertTrue(armed)
        wait_js(page, "__dive.stats().phase==='narr'&&__dive.stats().t>1.5", 15000)
        page.keyboard.press("Space")                      # Space pauses the voice ...
        page.wait_for_timeout(300)
        t = page.evaluate("__dive.stats().t")
        self.assertTrue(page.evaluate("__dive.stats().paused"))
        page.wait_for_timeout(600)
        self.assertAlmostEqual(page.evaluate("__dive.stats().t"), t, delta=.02, msg="paused means paused")
        page.keyboard.press("Space")                      # ... and plays it again
        page.wait_for_timeout(400)
        self.assertGreater(page.evaluate("__dive.stats().t"), t + .2)
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertEqual(self.errors, [])
        ctx.close()

    # ---- maps: a radial map from <data folder>/maps/<name>.json, no voice ----
    def test_a_long_todo_list_scrolls_in_its_card_so_the_replies_show_on_the_first_screen(self):
        """On a square window the open TODO list used to fill the whole first screen and push every reply
        thousands of pixels down. A long list now scrolls inside its own card."""
        tdir = os.path.join(self.tmp, "home", ".claude", "todo")
        os.makedirs(tdir, exist_ok=True)
        path = os.path.join(tdir, "master.md")
        with open(path, "w") as fh:
            fh.write("# Week\n\n## Now\n" + "".join(f"- [ ] Item {i}\n  - a note on item {i}\n" for i in range(80)))
        self.addCleanup(os.remove, path)
        ctx = self.browser.new_context(viewport={"width": 1000, "height": 1000})
        page = ctx.new_page()
        page.goto(self.base + "/")
        page.wait_for_selector("details.td[open] .tdi")
        page.wait_for_selector("#tree .day")
        card, feed, scrolls = page.evaluate("""[document.querySelector('details.td').getBoundingClientRect().bottom,
            document.querySelector('#tree').getBoundingClientRect().top,
            document.querySelector('.tdm').scrollHeight > document.querySelector('.tdm').clientHeight]""")
        self.assertTrue(scrolls, "the list scrolls inside its card")
        self.assertLess(feed, 800, "the replies start on the first screen")
        self.assertLess(card, feed)
        inside = """(t=>{const r=[...document.querySelectorAll('.tdi')].find(e=>e.textContent.includes(t)).getBoundingClientRect(),
            b=document.querySelector('.tdm').getBoundingClientRect();return r.top>=b.top-1&&r.bottom<=b.bottom+1})"""
        self.assertFalse(page.evaluate(inside + "('Item 79')"), "the last item starts out of view")
        page.evaluate("document.querySelector('.tdm').scrollTop = 1e6")
        self.assertTrue(page.evaluate(inside + "('Item 79')"), "every item can still be reached")
        ctx.close()

    def test_the_map_tools_tuck_away_and_come_back_on_hover_focus_or_the_handle(self):
        """A map's tools don't hold the screen: shown a moment on opening, then only a handle beside ×. They come
        back at the top edge, on the handle (mouse, keyboard or touch) and on /, and the map never moves for them."""
        on = "document.getElementById('dive').classList.contains('dv-tshow')"
        ctx, page = self.map_page(f"/#map={SHED_NAME}")
        self.assertTrue(page.evaluate(on), "shown a moment on opening")
        page.mouse.move(640, 420)
        wait_js(page, "!" + on, 5000)
        wait_js(page, "getComputedStyle(document.querySelector('.dv-overb')).visibility==='hidden'", 5000)
        self.assertTrue(page.locator(".dv-tgl").is_visible())
        self.assertFalse(page.locator(".dv-overb").is_visible())
        self.assertEqual(page.get_attribute(".dv-tgl", "aria-expanded"), "false")
        steps = page.evaluate("__dive.map().toolbar.steps")
        self.assertEqual(steps, [], "a laptop window has room for the whole toolbar")
        page.set_viewport_size({"width": 1300, "height": 720})   # a refit while they're tucked away measures them as laid out
        page.wait_for_timeout(400)
        self.assertEqual(page.evaluate("__dive.map().toolbar.steps"), [], "a tucked toolbar fits like a shown one")
        page.set_viewport_size({"width": 1280, "height": 720})
        page.wait_for_timeout(400)
        safe = page.evaluate("JSON.stringify(__dive.map().safe)+JSON.stringify(__dive.map().cam)")
        self.assertNotEqual(safe.split("{")[0], "null")
        page.mouse.move(640, 6)                                # the top edge
        wait_js(page, on, 2000)
        page.wait_for_timeout(300)
        self.assertTrue(page.locator(".dv-overb").is_visible())
        self.assertEqual(page.evaluate("JSON.stringify(__dive.map().safe)+JSON.stringify(__dive.map().cam)"), safe, "the map stays put")
        page.click(".dv-tgl")                                  # a mouse on ⋯ after the top edge opened them: the click keeps them
        page.wait_for_timeout(300)
        self.assertTrue(page.evaluate(on))
        page.click(".dv-tgl")                                  # a second click closes them, and the top edge leaves them closed
        wait_js(page, "!" + on, 1000)
        page.mouse.move(600, 10)
        page.wait_for_timeout(300)
        self.assertFalse(page.evaluate(on), "closed by hand: they wait for the pointer to come back")
        page.mouse.move(640, 420)
        page.mouse.move(640, 6)
        wait_js(page, on, 2000)
        page.wait_for_timeout(2000)                           # used for a while: one click on ⋯ closes them
        page.click(".dv-tgl")
        wait_js(page, "!" + on, 1000)
        page.click(".dv-tgl")                                  # reopened by click: leaving the top tucks them again
        wait_js(page, on, 1000)
        page.mouse.move(640, 420)
        wait_js(page, "!" + on, 3000)
        page.mouse.move(640, 420)
        wait_js(page, "!" + on, 2000)
        page.focus(".dv-tgl")                                  # the handle, by keyboard
        page.keyboard.press("Enter")
        wait_js(page, on, 1000)
        self.assertEqual(page.get_attribute(".dv-tgl", "aria-expanded"), "true")
        page.wait_for_timeout(5000)
        self.assertTrue(page.evaluate(on), "they stay while the handle has focus")
        page.keyboard.press("Tab")                             # into the tools: they stay while one has focus
        page.wait_for_timeout(5000)
        self.assertTrue(page.evaluate(on))
        page.evaluate("document.activeElement&&document.activeElement.blur()")
        wait_js(page, "!" + on, 7000)
        page.keyboard.press("Slash")                           # / opens the filter, tools and all
        wait_js(page, on + "&&document.activeElement===document.querySelector('.dv-find')", 2000)
        page.keyboard.type("worktop")
        page.evaluate("document.activeElement&&document.activeElement.blur()")
        wait_js(page, "!" + on, 3000)
        self.assertIn("dv-tdot", page.get_attribute(".dv-tgl", "class"), "the handle shows a filter is on")
        self.assertEqual(self.errors, [])
        ctx.close()
        ctx = self.browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, has_touch=True)
        page = ctx.new_page()
        page.goto(f"{self.base}/#map={SHED_NAME}")
        self.wait_map(page)
        wait_js(page, "!" + on, 5000)
        page.tap(".dv-tgl")                                     # a phone: tap the handle, then a tool
        wait_js(page, on, 1000)
        page.wait_for_timeout(300)
        self.assertTrue(page.locator(".dv-tuneb").is_visible())
        page.tap(".dv-tgl")
        wait_js(page, "!" + on, 1000)
        ctx.close()

    def map_page(self, url, init=None):
        ctx = self.browser.new_context(viewport={"width": 1280, "height": 720}, device_scale_factor=1.5)
        if init:
            ctx.add_init_script(init)
        page = ctx.new_page()
        slow = float(os.environ.get("REPLIES_E2E_CPU_SLOWDOWN") or 0)
        if slow > 1:
            ctx.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slow})
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(self.base + url)
        self.wait_map(page)
        return ctx, page

    def wait_map(self, page):
        wait_js(page, "!!__dive.map()&&__dive.stats().phase==='map'", 10000)

    def node(self, page, ref):
        return next((n for n in page.evaluate("__dive.nodes()") if n.get("ref") == ref), None)

    def item(self, page, ref):
        return next((n for n in page.evaluate("__dive.map().items") if n["ref"] == ref), None)

    def group(self, page, ref):
        return next((g for g in page.evaluate("__dive.map().groups") if g["ref"] == ref), None)

    def click_ref(self, page, ref):
        """Back to the overview, then a click on the item's (or group's) node."""
        page.keyboard.press("KeyO")
        self.settle(page)
        r = page.evaluate(f"__dive.rect({json.dumps(ref)})")
        self.assertIsNotNone(r, ref)
        page.mouse.click(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)

    def checked(self):
        with urllib.request.urlopen(f"{self.base}/api/map?name={MAP_NAME}") as r:
            return json.loads(r.read())["checked"]

    def check_ring(self, page):
        """Every node, every label shown and every group title on screen, below the toolbar, and clear of the hook."""
        m = page.evaluate("__dive.map()")
        vw, vh, top = page.evaluate("[innerWidth, innerHeight, document.querySelector('.dv-top').getBoundingClientRect().bottom]")
        hook = page.evaluate("(()=>{const h=document.querySelector('.dv-hook');if(h.hidden||getComputedStyle(h).opacity<.5)return null;"
                             "const r=h.getBoundingClientRect();return [r.left,r.top,r.right,r.bottom]})()")
        inside = lambda x, y: -1 <= x <= vw + 1 and top - 1 <= y <= vh + 1
        for n in m["items"]:
            if not n["shown"]:
                continue
            self.assertTrue(inside(n["x"], n["y"]) and inside(*n["end"]), f"{n['ref']} off screen at {vw}x{vh}: {n}, toolbar to {top}")
            if hook:
                ex, ey = n["end"]
                self.assertFalse(hook[0] <= ex <= hook[2] and hook[1] <= ey <= hook[3], f"{n['ref']}'s label runs under the hook: {n['end']} {hook}")
        for g in m["groups"]:
            b = g["box"]
            self.assertTrue(inside(b["x0"], b["y0"]) and inside(b["x1"], b["y1"]), f"group {g['ref']} title off screen: {b}")
        return m

    def test_map_themes_and_text_that_grows_into_free_room(self):
        px = "(()=>{const c=document.querySelector('.dv-cv'),d=c.getContext('2d').getImageData(2,c.height-2,1,1).data;return [d[0],d[1],d[2]]})()"
        css = lambda v: page.evaluate(f"getComputedStyle(document.querySelector('{v[0]}')).{v[1]}")
        ctx, page = self.map_page(f"/#map={MAP_NAME}")
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin=self.base)
        self.settle(page)
        m = self.check_ring(page)
        # Copy link: the map's address, ready to paste into another window (never the key)
        page.click(".dv-linkb")
        wait_js(page, "document.querySelector('.dv-toast').textContent.startsWith('Link copied')", 3000)
        self.assertEqual(page.evaluate("navigator.clipboard.readText()"), f"{self.base}/#map={MAP_NAME}")
        page.evaluate("navigator.clipboard.writeText('')")
        page.keyboard.press("KeyL")
        wait_js(page, "navigator.clipboard.readText().then(t=>window.__clip=t),window.__clip&&window.__clip.endsWith('#map=" + MAP_NAME + "')", 3000)
        # Classic is the default and keeps the radial look exactly
        self.assertEqual(m["theme"], "classic")
        self.assertEqual(page.evaluate(px), [15, 18, 22], "classic canvas #0f1216")
        self.assertEqual(css((".dv-mp", "backgroundColor")), "rgb(20, 24, 30)")
        # auto-fit: a 1280x720 window has room, so the text grows past 1x and every label still fits
        grown, mode = m["uik"], m["mode"]
        self.assertGreater(grown, 1.05)
        page.keyboard.press("KeyT")
        page.wait_for_selector(".dv-mlook", state="visible")
        self.assertEqual(page.get_attribute(".dv-mlook [data-mt=classic]", "aria-pressed"), "true")
        self.assertTrue(page.locator(".dv-msch").is_hidden(), "Classic is dark only")
        self.assertEqual(page.get_attribute(".dv-autot", "aria-pressed"), "true")
        page.click(".dv-autot")
        wait_js(page, "__dive.map().uik===1", 3000)
        self.assertEqual(page.get_attribute(".dv-autot", "aria-pressed"), "false")
        self.assertEqual(page.evaluate("__dive.map().mode"), mode, "growing never shortens the labels")
        page.click(".dv-autot")
        wait_js(page, f"__dive.map().uik==={grown}", 3000)
        self.assertEqual(round(grown, 2), grown, "a scale on the 0.05 grid, without drift")
        # Clay and Violet, light or dark: the canvas, the cards and the toolbar all change, and the choice is kept
        page.click(".dv-mlook [data-mt=clay]")
        page.click(".dv-msch [data-ms=dark]")
        wait_js(page, "__dive.map().theme==='clay-dark'", 2000)
        self.settle(page)
        self.assertEqual(page.evaluate(px), [18, 17, 16])
        page.click(".dv-msch [data-ms=light]")
        wait_js(page, "__dive.map().theme==='clay-light'", 2000)
        self.settle(page)
        self.assertEqual(page.evaluate(px), [237, 242, 240])
        self.assertEqual(css((".dv-mp", "backgroundColor")), "rgb(252, 249, 244)")
        self.assertEqual(css((".dv-tb", "color")), "rgb(23, 35, 39)")
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('.dv-lg i')).backgroundColor") in
                         ("rgb(23, 113, 62)", "rgb(163, 79, 18)", "rgb(27, 111, 128)", "rgb(47, 109, 176)", "rgb(194, 55, 47)"), True, "the legend takes the theme's tones")
        page.click(".dv-mlook [data-mt=violet]")
        wait_js(page, "__dive.map().theme==='violet-light'", 2000)
        held = []  # the map held back on the next open: it must already be light while it loads
        page.route(re.compile(r"/api/map\?name="), lambda r: held.append(r))
        page.reload()
        wait_js(page, "(d=>!d.hidden&&d.dataset.mth==='violet-light')(document.getElementById('dive'))", 5000)
        wait_js(page, f"(p=>p.join()==='247,247,248')({px})", 3000)
        self.assertTrue(held, "the map was still loading")
        for r in held:
            try:
                r.continue_()
            except Exception:  # a poll from before the reload, already ended
                pass
        page.unroute(re.compile(r"/api/map\?name="))
        self.wait_map(page)
        self.settle(page)
        self.assertEqual(page.evaluate("__dive.map().theme"), "violet-light", "kept on this device")
        self.assertEqual(page.evaluate(px), [247, 247, 248])
        self.check_ring(page)
        page.keyboard.press("KeyT")
        page.click(".dv-mlook [data-mt=classic]")
        wait_js(page, "__dive.map().theme==='classic'", 2000)
        self.settle(page)
        self.assertEqual(page.evaluate(px), [15, 18, 22])
        self.assertEqual(css((".dv-mp", "backgroundColor")), "rgb(20, 24, 30)")
        # a phone has no room to spare; a big screen grows further
        page.set_viewport_size({"width": 390, "height": 844})
        wait_js(page, "__dive.map().narrow&&__dive.map().uik===1", 3000)
        page.set_viewport_size({"width": 1920, "height": 1080})
        wait_js(page, f"!__dive.map().narrow&&__dive.map().uik>{grown}", 3000)
        self.settle(page)
        self.check_ring(page)
        self.assertEqual(self.errors, [])
        ctx.close()

    # As with the full run: the flash probe's per-frame pixel walk is test-only main-thread work, so the
    # map is explored twice, timed without the probe and probed without timing.
    def test_a_map_opens_from_its_link_and_is_explored_by_mouse_and_keys(self):
        self.explore_map(probe=False)

    def test_exploring_a_map_stays_under_the_flash_limit(self):
        self.explore_map(probe=True)

    def explore_map(self, probe):
        # both runs start from the same map, whatever ran between them (ticks, and answers, which close items too)
        def fresh():
            for suffix in (".checks.json", ".answers.json"):
                if os.path.exists(os.path.join(self.data, "maps", MAP_NAME + suffix)):
                    os.remove(os.path.join(self.data, "maps", MAP_NAME + suffix))
        fresh()
        self.addCleanup(fresh)
        init =f"localStorage.setItem('replies-dive-tune',{json.dumps(json.dumps(worst_tune()))});"
        init += f"window.__diveProbe={json.dumps(PROBE)};" if probe else ""
        # the link carries the key too (#k=): the page keeps it and leaves #map= in place
        ctx, page = self.map_page(f"/#k={'A' * 32}&map={MAP_NAME}", init)
        self.addCleanup(ctx.close)  # a failed run must not leave its map running beside the next one
        self.assertEqual(page.evaluate("location.hash"), f"#map={MAP_NAME}")
        self.assertEqual(page.evaluate("localStorage.getItem('replies-key')"), "A" * 32)
        self.assertEqual(page.inner_text(".dv-tag"), "MAP")
        self.assertEqual(page.inner_text(".dv-title"), "Kitchen refit")
        self.assertTrue(page.locator(".dv-playb").is_hidden(), "no voice on a map")
        self.assertTrue(page.locator(".dv-find").is_visible())
        self.assertEqual(page.evaluate("document.activeElement && document.activeElement.id"), "dive", "keys reach the map at once")
        # a constellation: the goal in the centre, four groups as sectors, seven items on the ring, in group order
        self.settle(page)
        m = self.check_ring(page)
        self.assertEqual((len(m["groups"]), len(m["items"])), (4, 7))
        self.assertEqual(m["title"], ["Kitchen refit"])
        self.assertEqual(m["visible"], ["tiles", "sparky", "permit", "plumber", "worktop", "lights", "window"])
        cx, cy, s = m["cam"]["cx"], m["cam"]["cy"], m["cam"]["s"]
        for n in m["items"]:
            self.assertAlmostEqual(math.hypot(n["x"] - cx, n["y"] - cy), s, delta=1, msg=f"{n['ref']} on the ring")
        for g in m["groups"]:
            self.assertLess(math.hypot(g["x"] - cx, g["y"] - cy), s * .7, f"{g['ref']} inside the ring")
        self.assertEqual({(a, b) for a, b, *_ in m["edges"]}, {("tiles", "sparky"), ("plumber", "worktop")}, "each `after` link drawn")
        self.assertEqual([g["cnt"] for g in m["groups"]], ["0/2", "0/2", "0/2", "0/1"], "each group's own closed count")

        # a click on a group's node opens its card: the group's items and its closed ring
        self.click_ref(page, "group:waiting")
        wait_js(page, "__dive.map().group==='group:waiting'&&__dive.map().gcard", 3000)
        self.assertEqual(page.inner_text(".dv-gct"), "Waiting on others")
        self.assertIn("0 / 2 closed", page.inner_text(".dv-gcr"))
        self.assertEqual(page.locator(".dv-gcl button").count(), 2)
        wait_js(page, "(g=>g.find(x=>x.ref==='group:waiting').lit>.95&&g.find(x=>x.ref==='group:ready').lit<.5)(__dive.map().groups)", 3000)
        page.click(".dv-gcl button[data-ref='plumber']")        # a row opens that item's card
        wait_js(page, "__dive.map().panel==='plumber'&&!__dive.map().gcard", 3000)
        page.keyboard.press("Escape")
        wait_js(page, "!__dive.map().card&&!__dive.map().focus", 3000)

        # a click on an item opens its details: text only, http(s) links only, opened safely
        self.click_ref(page, "tiles")
        page.wait_for_selector(".dv-mp.dv-open")
        self.assertEqual(page.evaluate("__dive.map().focus"), "tiles")
        self.assertEqual(page.inner_text(".dv-mpt"), "Order the floor tiles")
        self.assertEqual(page.inner_text(".dv-mpn span"), "Place the order for fourteen square metres")
        self.assertEqual(page.locator(".dv-mpp li").count(), 2)
        links = page.evaluate("[...document.querySelectorAll('.dv-mpl a')].map(a=>[a.href,a.target,a.rel,a.textContent])")
        self.assertEqual(links, [["https://example.com/quote", "_blank", "noopener noreferrer", "The quote ↗"]])
        self.assertTrue(page.locator(".dv-mpa").is_hidden(), "nothing comes first")
        self.assertIn("Book the electrician", page.inner_text(".dv-mpu"), "what it holds up")
        # the rest of the map steps back, behind a blur unless the renderer has left it out (software, or too slow for it)
        self.assertEqual(page.evaluate("__dive.map().dof"), not page.evaluate("__dive.stats().nodof"))
        # the card follows the arrow keys round the ring; "Waits for" jumps to the item that comes first
        page.keyboard.press("ArrowRight")
        wait_js(page, "__dive.map().panel==='sparky'&&document.querySelector('.dv-mpt').textContent==='Book the electrician'", 3000)
        self.assertIn("Waits for", page.text_content(".dv-mpa"))
        page.click(".dv-mpa button[data-ref='tiles']")
        wait_js(page, "__dive.map().panel==='tiles'&&__dive.map().focus==='tiles'", 3000)

        # Done: saved on the Mac, the node fills and ticks, and the counts follow
        page.click(".dv-mpd")
        wait_js(page, "__dive.map().done.includes('tiles')", 3000)
        self.assertEqual(page.get_attribute(".dv-mpd", "aria-pressed"), "true")
        for _ in range(50):
            if self.checked() == ["tiles"]:
                break
            time.sleep(.05)
        self.assertEqual(self.checked(), ["tiles"])
        wait_js(page, "__dive.map().items.find(n=>n.ref==='tiles').chk>.95", 3000)
        self.assertEqual(self.group(page, "group:ready")["cnt"], "1/2")
        self.assertIn("1 of 7 closed", page.text_content(".dv-sr"))

        # ... and still done after a reload, which opens the map again from the link
        page.reload()
        self.wait_map(page)
        self.assertEqual(page.evaluate("__dive.map().done"), ["tiles"])
        t0 = time.time()
        self.settle(page)

        # the filter lights the matches and dims the rest; Escape clears it
        page.click(".dv-find")
        page.keyboard.type("worktop")
        wait_js(page, "__dive.map().find==='worktop'", 3000)
        wait_js(page, "(a=>a.worktop>.95&&a.permit<.3&&a.lights<.3)(Object.fromEntries(__dive.map().items.map(n=>[n.ref,n.lit])))", 5000)
        wait_js(page, "__dive.map().groups.find(g=>g.ref==='group:waiting').lit<.35", 5000)
        page.keyboard.press("Escape")
        wait_js(page, "__dive.map().find===''", 3000)
        page.keyboard.press("Escape")                     # an empty box hands the keys back to the map
        wait_js(page, "__dive.map().items.find(n=>n.ref==='permit').lit>.95", 5000)

        # the keys: ] and [ step through the groups, arrows round the ring, Enter, Space, H, O
        mp = lambda: page.evaluate("__dive.map()")
        page.keyboard.press("BracketRight")
        self.assertEqual(mp()["group"], "group:ready")
        page.keyboard.press("BracketRight")
        self.assertEqual(mp()["group"], "group:waiting")
        page.keyboard.press("BracketLeft")
        self.assertEqual(mp()["group"], "group:ready")
        page.keyboard.press("Enter")                      # Enter on a group opens its first item
        wait_js(page, "__dive.map().focus==='tiles'&&__dive.map().card", 3000)
        page.keyboard.press("ArrowRight")
        self.assertEqual(mp()["focus"], "sparky")
        page.keyboard.press("ArrowLeft")
        self.assertEqual(mp()["focus"], "tiles")
        page.keyboard.press("ArrowRight")
        page.wait_for_selector(".dv-mp.dv-open")
        wait_js(page, "document.querySelector('.dv-mpt').textContent==='Book the electrician'", 3000)
        page.keyboard.press("Space")                      # Space ticks it
        wait_js(page, "__dive.map().done.includes('sparky')", 2000)
        page.keyboard.press("Escape")                     # back to the whole map
        wait_js(page, "!__dive.map().card&&!__dive.map().focus", 3000)
        page.keyboard.press("KeyH")                       # H hides what's done: the ring closes up
        wait_js(page, "__dive.map().hide&&!__dive.map().visible.includes('sparky')&&!__dive.map().visible.includes('tiles')", 2000)
        self.assertEqual(page.get_attribute(".dv-hideb", "aria-pressed"), "true")
        self.settle(page)
        self.check_ring(page)
        page.keyboard.press("KeyH")
        wait_js(page, "__dive.map().visible.includes('sparky')", 2000)
        self.click_ref(page, "sparky")                    # and its card's Mark done unticks it
        page.wait_for_selector(".dv-mp.dv-open")
        page.click(".dv-mpd")
        wait_js(page, "!__dive.map().done.includes('sparky')", 2000)
        for _ in range(50):
            if self.checked() == ["tiles"]:
                break
            time.sleep(.05)
        self.assertEqual(self.checked(), ["tiles"])
        # O: the whole map again, every label on screen
        page.keyboard.press("KeyO")
        self.settle(page)
        self.assertIsNone(mp()["focus"])
        self.check_ring(page)
        # drag and wheel still move the camera
        cam0 = page.evaluate("__dive.stats().cam")
        self.drag(page)
        page.mouse.wheel(0, 240)
        page.wait_for_timeout(100)
        cam1 = page.evaluate("__dive.stats().cam")
        self.assertNotEqual((cam0["cx"], cam0["s"]), (cam1["cx"], cam1["s"]))
        self.assertTrue(mp()["moved"])

        # the numbers, over the time the map has been open since the reload
        page.wait_for_timeout(max(0, 11.5 - (time.time() - t0)) * 1000)
        if probe:
            for _ in range(40):  # a slow runner samples fewer frames a second: give the flash probe enough to judge
                if len(page.evaluate("__dive.luma()")["frames"]) > 320:
                    break
                page.wait_for_timeout(500)
            self.check_photosensitive(page.evaluate("__dive.luma()"))
        else:
            self.assertEqual(page.evaluate("__dive.luma()")["frames"], [], "the timed run has no probe in its frames")
            st = page.evaluate("__dive.stats()")
            iv = self.steady(st)
            print(f"\n  map: dpr={st['dpr']:.2f} (scale {st['q']:.2f}) draws={st['draws']} "
                  f"frames p50={pct(iv, .5):.1f} p95={pct(iv, .95):.1f} max={max(iv):.1f} ms input p95={pct(st['inputLat'], .95):.1f} ms",
                  file=sys.stderr)
            if self.unrenderable(st) and not os.environ.get("REPLIES_E2E_STRICT"):
                print("  software renderer under 30 fps: frame timing reported, not enforced")
            else:
                self.check_frames(st)
                self.check_input(st)
        self.assertEqual(self.errors, [])

        # Esc closes the card, then leaves, and the link no longer opens the map
        self.click_ref(page, "permit")
        page.wait_for_selector(".dv-mp.dv-open")
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        self.assertTrue(page.locator("#dive").is_visible())
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertEqual(page.evaluate("location.hash"), "")
    def test_a_map_link_on_a_chat_page_opens_the_map(self):
        # /replies hands out /c/<chat>#k=… links; the page renames the path to the chat's title on start-up
        ctx, page = self.map_page(f"/c/{SID[:8]}#k={'A' * 32}&map={MAP_NAME}")
        wait_js(page, f"location.pathname==='/c/dive-test-{SID[:8]}'", 10000)  # renamed, and the map is still there
        self.assertEqual(page.evaluate("location.hash"), f"#map={MAP_NAME}")
        self.assertEqual(page.inner_text(".dv-title"), "Kitchen refit")
        self.assertEqual(page.evaluate("document.activeElement && document.activeElement.id"), "dive")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_the_maps_button_opens_the_brain_and_reply_dives_are_unchanged(self):
        ctx, page = self.page()
        mb = page.locator(".dv-mb")
        mb.wait_for()
        self.assertEqual(mb.get_attribute("aria-label"), "Maps: all your chats")
        tabs = self.watch_tabs(ctx)
        mb.click()   # every chat as one map, in a tab of its own; the dashboard stays as it was
        for _ in range(100):
            if tabs:
                break
            page.wait_for_timeout(50)
        tab = tabs[0]
        tab.wait_for_url(re.compile(r"#brain$"), timeout=10000)
        self.wait_map(tab)
        wait_js(tab, "__dive.brain().on", 8000)
        self.assertEqual(tab.inner_text(".dv-title"), "Your chats")
        self.assertTrue(page.locator("#dive").is_hidden())
        self.assertEqual(page.evaluate("location.hash"), "")
        tab.close()
        # a map that isn't there says so
        page.evaluate("location.hash='#map=no-such-map'")
        self.wait_map(page)
        self.assertEqual(page.inner_text(".dv-title"), "Map not found")
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        # a reply's dive afterwards: its own tools and map, none of the map's
        self.hold_and_release(page)
        page.wait_for_selector("#dive:not([hidden])")
        wait_js(page, "__dive.stats().phase==='narr'", 15000)
        self.assertEqual(page.inner_text(".dv-tag"), "DIVE")
        self.assertIsNone(page.evaluate("__dive.map()"))
        for sel in (".dv-find", ".dv-hideb", ".dv-mp", ".dv-sendb", ".dv-qd"):
            self.assertTrue(page.locator(sel).is_hidden(), sel)
        for sel in (".dv-playb", ".dv-followb"):
            self.assertTrue(page.locator(sel).is_visible(), sel)
        self.assertEqual([n["kind"] for n in page.evaluate("__dive.nodes()")][:5], ["root", "callout", "flow", "compare", "hub"])
        for code, key in (("KeyH", "h"), ("Slash", "/")):  # the map's keys leave the browser's own handling alone here
            self.assertFalse(page.evaluate("([c,k])=>{const e=new KeyboardEvent('keydown',{code:c,key:k,bubbles:true,"
                                           "cancelable:true});document.body.dispatchEvent(e);return e.defaultPrevented}",
                                           [code, key]), code)
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_a_question_card_leads_with_the_question_and_lays_out_every_trade_off_before_the_lean(self):
        ctx, page = self.page()
        card = page.locator(".qc").first
        self.assertEqual(card.locator(".qsum").inner_text(), "How stale entries leave the cache")
        link = card.locator(".qtext a")
        self.assertEqual(link.get_attribute("href"), "https://example.com/notes#d1", "the evidence link is clickable")
        self.assertEqual(link.get_attribute("rel"), "noopener noreferrer")
        ttl = card.locator(".opt").nth(0).inner_text()
        for part in ("Five-minute TTL", "Pick if five minutes of staleness is fine", "+ One setting", "− Up to five minutes stale"):
            self.assertIn(part, ttl)
        self.assertNotIn("Recommended", ttl)
        self.assertEqual(card.locator(".badge.rec").count(), 0, "no option is stamped as the answer")
        self.assertIn("Exact, a little more code", card.locator(".opt").nth(1).inner_text(), "an option without labelled trade-offs shows what it says")
        lean = card.locator(".qlean")
        self.assertIn("Claude leans Five-minute TTL", lean.inner_text())
        self.assertGreater(lean.bounding_box()["y"], card.locator(".opt").nth(2).bounding_box()["y"], "the lean comes after every option")
        ctx.close()
        self.assertEqual(self.errors, [])

    def test_make_map_turns_a_reply_into_a_map_and_opens_it(self):
        name = "r-" + RID
        made = os.path.join(self.data, "maps", name + ".json")

        def tidy():
            for suffix in (".json", ".checks.json", ".answers.json"):
                if os.path.exists(os.path.join(self.data, "maps", name + suffix)):
                    os.remove(os.path.join(self.data, "maps", name + suffix))
        self.addCleanup(tidy)
        ctx, page = self.page()
        self.assertEqual(page.locator(f'.card[data-brief="{RID}"] [data-mkmap]').count(), 0, "not on a collapsed card")
        page.click(f'.card[data-brief="{RID}"] .title')   # opened, the card offers it beside its other actions
        make = page.locator(f'.brief[data-b="{RID}"] [data-mkmap="{RID}"]')
        make.wait_for(timeout=3000)
        self.assertEqual(make.inner_text().strip(), "Make map")
        self.assertEqual(make.get_attribute("aria-label"), "Make a map of this reply")
        tabs = self.watch_tabs(ctx)
        # by keyboard: it's a real button
        make.focus()
        page.keyboard.press("Enter")
        busy = page.locator(".rbtn.mkbusy")
        busy.wait_for(timeout=3000)
        self.assertTrue(busy.is_disabled())
        self.assertEqual(busy.get_attribute("aria-busy"), "true")
        self.assertIn("Making map", busy.inner_text())
        self.assertIn("Making a map", page.evaluate("document.querySelector('.vh[role=status]').textContent"))
        self.assertFalse(os.path.exists(made), "nothing is saved before the model answers")
        tab = self.tab(page, tabs, 1, 300)   # made, it opens in a tab of its own
        self.assertEqual(tab.inner_text(".dv-title"), "Parts catalog cache")
        self.assertEqual(tab.evaluate("location.hash"), f"#map={name}")
        self.assertTrue(page.locator("#dive").is_hidden(), "the dashboard stays as it was")
        self.assertIn("opened in a new tab", page.evaluate("document.querySelector('.vh[role=status]').textContent"))
        m = tab.evaluate("__dive.map()")
        self.assertEqual((len(m["items"]), [e[:2] for e in m["edges"]]), (3, [["migrate", "qa"]]), "three items, one `after` link")
        self.assertEqual(tab.evaluate("__dive.map().dec"), {"evict": "1 decision"})
        with open(made) as fh:
            saved = json.load(fh)
        self.assertEqual(saved["chat"], SID, "the reply's own chat, never the model's")
        with open(os.path.join(self.fake, "claude.in")) as fh:
            sent = fh.read()
        self.assertIn(" ".join(SCRIPT_WORDS), sent)  # its spoken text: the test chat's transcript has no reply in it
        self.assertIn("Run the migration on test", sent)  # its brief
        self.assertIn("How should stale entries leave the cache?", sent)  # its open question
        tab.close()
        # now it has a map: the opened card offers Open map with its closed ring, and Remake; the row stays clean
        page.wait_for_selector(f'.brief[data-b="{RID}"] [data-openmap="{RID}"]')
        page.wait_for_selector(f'.brief[data-b="{RID}"] [data-mkmap="{RID}"][data-remake="1"]')
        opener = page.locator(f'.brief[data-b="{RID}"] [data-openmap="{RID}"]')
        self.assertIn("Open map", opener.inner_text())
        wait_js(page, f"document.querySelector('.brief[data-b=\"{RID}\"] [data-openmap] .mkn').textContent==='0 / 3'", 5000)
        self.assertEqual(opener.get_attribute("aria-label"), "Open this reply’s map: 0 of 3 closed")
        self.assertEqual(opener.locator("svg.mkring").count(), 1)
        self.assertEqual(page.locator(f'.card[data-brief="{RID}"] [data-openmap], .card[data-brief="{RID}"] [data-mkmap]').count(), 0)
        opener.click()
        tab = self.tab(page, tabs, 2)
        self.assertEqual(tab.inner_text(".dv-title"), "Parts catalog cache")
        self.assertTrue(page.locator("#dive").is_hidden())
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_an_auto_map_shows_map_ready_on_its_reply_and_auto_in_the_maps_list(self):
        name, state = "chat-" + SID[:8], os.path.join(self.data, "automaps.json")
        with open(os.path.join(self.data, "maps", name + ".json"), "w") as fh:
            json.dump(dict(MAP, title="Kitchen, made for you", auto=True), fh)
        with open(state, "w") as fh:
            json.dump({"on": True, "seen": [RID, QID], "chats": {SID: {"name": name, "at": 0, "entry": RID, "entries": [RID],
                                                                       "reason": "3 open decisions or tracked items", "items": 7}}}, fh)
        self.addCleanup(lambda: [os.remove(p) for p in (os.path.join(self.data, "maps", name + ".json"), state) if os.path.exists(p)])
        ctx, page = self.page()
        chip = page.locator(f'.card[data-brief="{RID}"] .mkready')
        chip.wait_for(timeout=5000)
        self.assertEqual(chip.inner_text().strip(), "Map ready")
        self.assertGreaterEqual(min(chip.bounding_box()["width"], chip.bounding_box()["height"]), 24)
        page.click(f'.card[data-brief="{RID}"] .title')     # the opened card: Open map for the chat's map, no Make map
        opener = page.locator(f'.brief[data-b="{RID}"] [data-openmap="{RID}"]')
        opener.wait_for(timeout=3000)
        self.assertIn("0 / 7", opener.inner_text())
        self.assertEqual(page.locator(f'.brief[data-b="{RID}"] [data-mkmap]').count(), 0)
        tabs = self.watch_tabs(ctx)
        chip.click()
        tab = self.tab(page, tabs, 1)
        self.assertEqual(tab.inner_text(".dv-title"), "Kitchen, made for you")
        self.assertEqual(tab.evaluate("location.hash"), f"#map={name}")
        self.assertTrue(page.locator("#dive").is_hidden())
        tab.close()
        page.wait_for_selector("#dive", state="hidden")
        listed = {m["name"]: m for m in json.loads(urllib.request.urlopen(self.base + "/api/maps").read())["maps"]}
        self.assertTrue(listed[name]["auto"])
        self.assertFalse(listed[MAP_NAME]["auto"], "only auto-made maps")
        # the setting, beside the voice settings: on by default, and the server keeps it
        page.click("#mus")
        amap = page.locator("#amap")
        amap.wait_for(timeout=3000)
        self.assertEqual((amap.inner_text().strip(), amap.get_attribute("aria-pressed")), ("Make maps automatically", "true"))
        amap.click()
        wait_js(page, "document.querySelector('#amap').getAttribute('aria-pressed')==='false'", 3000)
        for _ in range(50):
            with open(state) as fh:
                if json.load(fh).get("on") is False:
                    break
            time.sleep(.05)
        with open(state) as fh:
            self.assertIs(json.load(fh)["on"], False)
        amap.click()
        wait_js(page, "document.querySelector('#amap').getAttribute('aria-pressed')==='true'", 3000)
        self.assertEqual(self.errors, [])
        ctx.close()

    def answers(self):
        with urllib.request.urlopen(f"{self.base}/api/map?name={MAP_NAME}") as r:
            return [(a["item"], a["q"], a["choice"], a["other"], a["note"], bool(a["sent"])) for a in json.loads(r.read())["answers"]]

    def wait_answers(self, want):
        for _ in range(100):
            if self.answers() == want:
                return
            time.sleep(.05)
        self.assertEqual(self.answers(), want)

    def test_every_card_without_decisions_closes_out_and_dispatches_a_helper(self):
        """A card with no decisions offers ways to close it out (the map's own, or do it now, check it's done,
        or drop it); picking one queues it like a decision, and Dispatch now sends it to the chat to hand to
        a helper agent. Picking never closes the item."""
        name, maps = "stack-close", os.path.join(self.data, "maps")
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump({"title": "Release train", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
                {"id": "now", "title": "Do now", "tone": "go", "items": [
                    {"id": "ship", "title": "Ship it", "action": "Merge the change"},
                    {"id": "notes", "title": "Write release notes", "action": "Draft the notes", "close": [
                        {"label": "Draft them now", "recommended": True, "gist": "From the merged PRs"},
                        {"label": "Hand to Sam", "gist": "Sam owns the changelog"}]}]},
                {"id": "dec", "title": "Decide", "tone": "decide", "items": [
                    {"id": "pick", "title": "Pick a date", "questions": [
                        {"id": "q1", "question": "When?", "options": [{"label": "Monday"}, {"label": "Friday"}]}]}]}]}, fh)
        before = {n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n}

        def cleanup():
            for suffix in (".json", ".checks.json", ".answers.json"):
                try:
                    os.remove(os.path.join(maps, name + suffix))
                except FileNotFoundError:
                    pass
            for n in os.listdir(os.path.join(self.data, "r")):
                if ".resp-" in n and n not in before:
                    os.remove(os.path.join(self.data, "r", n))
        self.addCleanup(cleanup)
        ctx, page = self.map_page(f"/#map={name}")
        self.click_ref(page, "pick")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mq")
        self.assertEqual(page.locator(".dv-mclose").count(), 0, "deciding is how a decision closes")
        # a Do-now card with no ways given: do its next step now, check it's done, or drop it
        self.click_ref(page, "ship")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mclose")
        self.assertEqual(page.locator(".dv-mclose .dv-mqb .l").all_inner_texts(), ["Check it's done", "Do it now", "Not needed"],
                         "a neutral order: never the lean first")
        self.assertEqual(page.inner_text(".dv-mclose .dv-mqb >> nth=1 >> .g"), "Merge the change")
        lean = page.inner_text(".dv-mclose .dv-mqlean")
        self.assertIn("shows once you choose", lean)
        self.assertNotIn("Do it now", lean, "Claude's pick stays hidden until you have chosen")
        self.assertTrue(page.is_disabled(".dv-mqgo"), "nothing picked yet")
        page.click(".dv-mclose .dv-mqb >> nth=1")
        wait_js(page, "document.querySelector('.dv-mclose .dv-mqst').textContent==='✓ Picked · not sent yet'", 3000)
        with urllib.request.urlopen(f"{self.base}/api/map?name={name}") as r:
            got = [(a["item"], a["q"], a["choice"]) for a in json.loads(r.read())["answers"]]
        self.assertEqual(got, [("ship", "_close", ["Do it now"])])
        self.assertEqual(page.evaluate("__dive.map().closed"), [], "picking never closes it: the work does")
        self.assertIn("Claude’s pick: Do it now", page.inner_text(".dv-mclose .dv-mqlean"), "shown once you have chosen")
        self.assertIn("Same as yours", page.inner_text(".dv-mclose .dv-mqlean"))
        # the map's own ways, picked by key
        self.click_ref(page, "notes")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mclose")
        self.assertEqual(page.locator(".dv-mclose .dv-mqb .l").all_inner_texts(), ["Draft them now", "Hand to Sam"])
        page.keyboard.press("Digit2")
        wait_js(page, "document.querySelector('.dv-mclose .dv-mqb[data-oi=\"1\"]').getAttribute('aria-pressed')==='true'", 3000)
        wait_js(page, "!document.querySelector('.dv-mqgo').disabled", 3000)
        self.assertEqual(page.inner_text(".dv-mqgo"), "Dispatch now (2)", "everything queued goes together")
        page.click(".dv-mqgo")
        wait_js(page, "document.querySelector('.dv-mclose .dv-mqst').textContent==='✓ Dispatched'", 5000)
        resps = [n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n and n not in before]
        self.assertEqual(len(resps), 1)
        with open(os.path.join(self.data, "r", resps[0])) as fh:
            r = json.load(fh)
        self.assertEqual(r["session_id"], SID)
        self.assertTrue(r["text"].startswith('Close-outs from the map "Release train" (2): 1. Ship it — close it out: Do it now (Merge the change) '
                                             '2. Write release notes — close it out: Hand to Sam (Sam owns the changelog)'), r["text"])
        self.assertIn("dispatch a subagent", r["text"])
        self.assertTrue(page.is_disabled(".dv-mqgo"))
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_a_question_of_a_moved_kind_reaches_the_chat_as_the_ai_pick_once_with_stop_or_undo(self):
        """A kind of question the reader moved to the AI has no card: the AI's own pick goes to the chat once,
        and the item says so, with Stop or Undo. Reloading never sends it again."""
        name, maps = "ai-picks", os.path.join(self.data, "maps")
        kinds = os.path.join(self.data, "ai-kinds.json")
        with open(kinds, "w") as fh:
            json.dump({"kinds": ["pick-paint-finish"]}, fh)
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump({"title": "Hall", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
                {"id": "you", "title": "Needs you", "tone": "decide", "items": [
                    {"id": "paint", "title": "Paint the hall", "questions": [{"id": "q", "question": "Which finish?", "kind": "pick-paint-finish",
                     "options": [{"label": "Matt", "recommended": True, "cons": ["Marks"]}, {"label": "Gloss", "cons": ["Shows dents"]}]}]}]}]}, fh)
        before = {n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n}
        mine = lambda: sorted(n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n and n not in before)

        def cleanup():
            for f in [os.path.join(maps, name + x) for x in (".json", ".checks.json", ".answers.json", ".auto.json")] + [kinds]:
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
            for n in mine():
                os.remove(os.path.join(self.data, "r", n))
        self.addCleanup(cleanup)
        ctx, page = self.map_page(f"/#map={name}")
        self.assertEqual(len(mine()), 1, "sent when the map is opened")
        with open(os.path.join(self.data, "r", mine()[0])) as fh:
            r = json.load(fh)
        self.assertEqual(r["session_id"], SID)
        self.assertIn("Your own pick: Matt", r["text"])
        self.click_ref(page, "paint")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mctl:not([hidden])")
        self.assertEqual(page.locator(".dv-mp .dv-mq").count(), 0, "no card for the reader")
        self.assertIn("answered it itself", page.inner_text(".dv-mp"))
        self.assertNotIn("nothing to approve", page.inner_text(".dv-mp"))
        self.assertIn("“Which finish?”: Matt (sent to the chat)", page.inner_text(".dv-mctlt"))
        self.assertEqual(page.inner_text(".dv-mctlb"), "Stop")
        page.reload()
        self.wait_map(page)
        self.assertEqual(len(mine()), 1, "never sent again on a reload or a poll")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_learn_more_shows_claude_pick_only_once_every_question_on_the_card_is_answered(self):
        """Learn more's pick names one option of one question; it stays hidden until each question on the card
        has the reader's own answer, not just the first."""
        name, maps = "learn-two", os.path.join(self.data, "maps")
        learns = os.path.join(self.fake, "claude.learns")

        def cleanup():
            for f in [os.path.join(maps, name + x) for x in (".json", ".learn.json", ".answers.json")] + [learns]:
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
        cleanup()
        self.addCleanup(cleanup)
        opt = lambda label, rec=False: {"label": label, "recommended": rec, "cons": ["Some cost"]}
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump({"title": "Release train", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
                {"id": "you", "title": "Needs you", "tone": "decide", "items": [
                    {"id": "notes", "title": "Write release notes", "questions": [
                        {"id": "who", "question": "Who writes them?", "options": [opt("Draft them now", True), opt("Hand to Sam"), opt("Hold off")]},
                        {"id": "when", "question": "When?", "options": [opt("Monday", True), opt("Friday"), opt("Hold off")]}]}]}]}, fh)

        def answer(q, label):
            req = urllib.request.Request(f"{self.base}/api/map/answer", method="POST", headers={"Content-Type": "application/json", "X-Replies": "1"},
                                         data=json.dumps({"name": name, "item": "notes", "q": q, "choice": [label]}).encode())
            urllib.request.urlopen(req).close()

        def pick_text():
            self.click_ref(page, "notes")
            page.click(".dv-mp:not([hidden]) .dv-mlb")
            page.wait_for_selector(".dv-mlo:not([hidden]) .dv-mlpk", timeout=15000)
            return page.inner_text(".dv-mlpk")
        answer("who", "Hand to Sam")
        ctx, page = self.map_page(f"/#map={name}")
        self.assertIn("Shown once you have chosen on every question", pick_text(), "one answer of two is not enough")
        answer("when", "Friday")
        page.reload()
        self.wait_map(page)
        self.assertEqual(pick_text(), "Draft them now: the train is merged.")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_the_ai_own_work_has_stop_not_a_card_and_claude_pick_shows_after_you_choose(self):
        """An item the AI does itself has no card to approve, only Stop, sent to the chat at once. A decision's
        options come in a neutral order, a thin one gains a way to hold off marked as the helper's, and
        Claude's pick shows only after you choose, with a way to switch to it. A kind always answered with
        Claude's pick, unchanged, is proposed for the AI."""
        name, maps = "ai-own", os.path.join(self.data, "maps")
        cal = os.path.join(self.data, "calibration.json")
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump({"title": "Release train", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
                {"id": "you", "title": "Needs you", "tone": "decide", "items": [
                    {"id": "roof", "title": "Pick the roof", "questions": [{"id": "q1", "question": "Which roof?", "options": [
                        {"label": "Zinc", "recommended": True, "gist": "Lasts longest", "cons": ["Costs more"], "when": "it must last"},
                        {"label": "Felt", "gist": "Cheap", "cons": ["Ten years at most"]}]}]}]},
                {"id": "ai", "title": "AI doing", "tone": "go", "items": [
                    {"id": "build", "title": "Run the dev build", "action": "Run it", "close": [{"label": "Run it now", "recommended": True}]}]}]}, fh)
        with open(cal, "w") as fh:
            json.dump({"records": [{"kind": "run-dev-build", "matched_lean": True, "unchanged": True, "costly": False,
                                    "card": f"c{k:015d}", "at": 1 + k} for k in range(10)]}, fh)
        before = {n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n}

        def cleanup():
            for f in [os.path.join(maps, name + x) for x in (".json", ".checks.json", ".answers.json")] + [cal]:
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
            for n in os.listdir(os.path.join(self.data, "r")):
                if ".resp-" in n and n not in before:
                    os.remove(os.path.join(self.data, "r", n))
        self.addCleanup(cleanup)
        ctx, page = self.map_page(f"/#map={name}")
        page.wait_for_selector(".dv-prop:not([hidden])", timeout=5000)
        self.assertIn("run-dev-build", page.inner_text(".dv-prq"))
        self.assertEqual(page.locator(".dv-pro button b").all_inner_texts(), ["Hold", "Keep asking", "Move it"])
        page.click(".dv-pro button >> text=Keep asking")
        wait_js(page, "document.querySelector('.dv-prop').hidden", 3000)
        with open(cal) as fh:
            self.assertEqual(json.load(fh)["answered"]["run-dev-build"]["choice"], "keep")
        # the AI's own work: Stop, and nothing to approve
        self.click_ref(page, "build")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mctl:not([hidden])")
        self.assertEqual(page.locator(".dv-mclose").count(), 0, "no close-out card on the AI's own work")
        self.assertEqual(page.inner_text(".dv-mctlb"), "Stop")
        page.click(".dv-mctlb")
        wait_js(page, "document.querySelector('.dv-mctls').textContent.startsWith('Stop sent')", 5000)
        resps = [n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n and n not in before]
        self.assertEqual(len(resps), 1)
        with open(os.path.join(self.data, "r", resps[0])) as fh:
            r = json.load(fh)
        self.assertEqual(r["session_id"], SID)
        self.assertTrue(r["text"].startswith('Stop or undo requests from the map "Release train" (1): 1. Stop: Run the dev build'), r["text"])
        # a decision: neutral order, the helper's hold option, Claude's pick after yours
        self.click_ref(page, "roof")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mq")
        self.assertTrue(page.is_hidden(".dv-mctl"))
        self.assertEqual(page.locator(".dv-mq .dv-mqb .l").all_inner_texts(), ["Felt", "Zinc", "Hold / discuss first"])
        self.assertIn("Added by a helper", page.inner_text(".dv-mq .dv-mqb >> nth=2"))
        lean = page.inner_text(".dv-mq .dv-mqlean")
        self.assertIn("shows once you choose", lean)
        self.assertNotIn("Zinc", lean)
        page.click(".dv-mq .dv-mqb >> nth=0")
        wait_js(page, "!!document.querySelector('.dv-mq .dv-mqsw')", 3000)
        self.assertIn("Claude’s pick: Zinc (Lasts longest; pick if it must last)", page.inner_text(".dv-mq .dv-mqlean"))
        page.click(".dv-mq .dv-mqsw")
        wait_js(page, "document.querySelector('.dv-mq .dv-mqb[data-oi=\"1\"]').getAttribute('aria-pressed')==='true'", 3000)
        wait_js(page, "document.querySelector('.dv-mq .dv-mqlean').textContent.includes('Same as yours')", 3000)
        for _ in range(50):
            with urllib.request.urlopen(f"{self.base}/api/map?name={name}") as resp:
                got = [(a["item"], a["choice"], a["lean"]) for a in json.loads(resp.read())["answers"] if a["q"] == "q1"]
            if got == [("roof", ["Zinc"], True)]:
                break
            time.sleep(.1)
        self.assertEqual(got, [("roof", ["Zinc"], True)])
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_learn_more_explains_a_card_and_when_to_pick_each_option(self):
        """Learn more on a card asks Claude (here a stand-in) to explain it: what it is, how it works, what
        it's made of, and when to pick each of its options. The answer is kept beside the map, so the card
        shows it again at once, even after a reload; Explain again asks afresh."""
        name, maps = "learn-card", os.path.join(self.data, "maps")
        learns = os.path.join(self.fake, "claude.learns")

        def cleanup():
            for f in [os.path.join(maps, name + x) for x in (".json", ".learn.json")] + [learns]:
                try:
                    os.remove(f)
                except FileNotFoundError:
                    pass
        cleanup()
        self.addCleanup(cleanup)
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump({"title": "Release train", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
                {"id": "now", "title": "Do now", "tone": "go", "items": [
                    {"id": "ship", "title": "Ship it", "action": "Merge the change"},
                    {"id": "notes", "title": "Write release notes", "action": "Draft the notes", "after": ["ship"], "close": [
                        {"label": "Draft them now", "recommended": True, "gist": "From the merged PRs"},
                        {"label": "Hand to Sam", "gist": "Sam owns the changelog"}]}]}]}, fh)

        def asked():
            if not os.path.exists(learns):
                return 0
            with open(learns) as fh:
                return len(fh.readlines())
        text = lambda sel: page.evaluate(f"[...document.querySelectorAll({json.dumps(sel)})].map(e=>e.textContent)")
        ctx, page = self.map_page(f"/#map={name}")
        self.click_ref(page, "notes")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mlb")
        self.assertEqual(text(".dv-mlbl"), ["Learn more"])
        self.assertTrue(page.evaluate("!!(document.querySelector('.dv-mlearn').compareDocumentPosition(document.querySelector('.dv-mqs'))&4)"),
                        "it sits above the options it explains")
        page.click(".dv-mlb")
        wait_js(page, "document.querySelector('.dv-mlst').textContent==='Reading the project…'", 3000)
        page.wait_for_selector(".dv-mlo:not([hidden]) h3", timeout=15000)
        self.assertEqual(text(".dv-mlo h3"), ["What it is", "How it works", "Made of", "Depends on", "The choice",
                                              "The options", "Claude would pick", "Where it looked"])
        self.assertEqual(text(".dv-mlop li b"), ["Draft them now", "Hand to Sam"])
        self.assertIn("Shown once you have chosen", text(".dv-mlpk")[0], "Learn more keeps Claude's pick hidden until you choose")
        self.assertEqual(text(".dv-mlop li:first-child span"),
                         ["Pick it when the train is merged", "Cost: an hour of writing"])
        self.assertEqual(text(".dv-mlbl"), ["Hide the explainer"])
        with open(os.path.join(self.fake, "claude.in")) as fh:
            sent = fh.read()
        card = json.loads(sent.split("<card>")[1].split("</card>")[0])
        self.assertEqual((card["waits_for"], [o["label"] for o in card["close_out"]]), (["Ship it"], ["Draft them now", "Hand to Sam"]))
        self.assertEqual(asked(), 1)
        page.click(".dv-mlb")
        self.assertTrue(page.is_hidden(".dv-mlo"))
        self.assertEqual((text(".dv-mlbl"), text(".dv-mlst")), (["Learn more"], ["Ready"]))
        page.keyboard.press("i")
        page.wait_for_selector(".dv-mlo:not([hidden]) h3")
        self.assertEqual(asked(), 1, "shown again without asking again")
        page.reload()
        self.wait_map(page)
        self.click_ref(page, "notes")
        page.click(".dv-mp:not([hidden]) .dv-mlb")
        page.wait_for_selector(".dv-mlo:not([hidden]) h3", timeout=3000)
        self.assertEqual(asked(), 1, "kept beside the map: an unchanged card comes back at once")
        page.click(".dv-mlag")
        wait_js(page, "document.querySelector('.dv-mlst').textContent==='Explaining again…'", 3000)
        wait_js(page, "document.querySelector('.dv-mlst').textContent===''", 15000)
        self.assertEqual(asked(), 2, "Explain again asks afresh")
        page.focus(".dv-mlag")
        page.keyboard.press("Enter")
        wait_js(page, "document.querySelector('.dv-mlst').textContent==='Explaining again…'", 3000)
        wait_js(page, "document.querySelector('.dv-mlst').textContent===''", 15000)
        self.assertEqual(asked(), 3, "Enter on Explain again asks again")
        self.assertTrue(page.evaluate("document.activeElement.classList.contains('dv-mlag')"), "focus stays on Explain again")
        # the chat's next reply rewords the card: the open page drops what was explained for the old wording
        with open(os.path.join(maps, name + ".json")) as fh:
            m = json.load(fh)
        m["groups"][0]["items"][1]["action"] = "Draft the notes from the merged PRs"
        with open(os.path.join(maps, name + ".json"), "w") as fh:
            json.dump(m, fh)
        wait_js(page, "document.querySelector('.dv-mlo').hidden&&document.querySelector('.dv-mlbl').textContent==='Learn more'", 15000)
        self.assertEqual(text(".dv-mpn span"), ["Draft the notes from the merged PRs"])
        n = asked()
        page.click(".dv-mlb")
        page.wait_for_selector(".dv-mlo:not([hidden]) h3", timeout=15000)
        self.assertEqual(asked(), n + 1, "the reworded card is explained afresh")
        ctx.close()
    def test_layers_queued_notes_and_live_updates(self):
        """An item with parts steps inside to its own map and back up; cards have no Respond box, and a
        note queued before they lost it still goes to the chat; and a map rewritten on the Mac redraws in
        the open page, ticks closing a part's holder through its parts."""
        name, maps = "stack-layers", os.path.join(self.data, "maps")
        layered = {"title": "Parts service", "updated": "2099-01-02T09:00:00Z", "chat": SID, "groups": [
            {"id": "build", "title": "How it fits", "tone": "info", "items": [
                {"id": "api", "title": "The API", "action": "Read how a request flows", "inside": {
                    "summary": "A request passes the gateway, then the service.", "groups": [
                        {"id": "edge", "title": "Edge", "tone": "info", "items": [{"id": "gateway", "title": "Gateway", "action": "Checks the key"}]},
                        {"id": "core", "title": "Core", "tone": "info", "items": [
                            {"id": "service", "title": "Parts service", "after": ["gateway"], "inside": {"groups": [
                                {"id": "store", "title": "Store", "items": [{"id": "db", "title": "Parts table"}]}]}}]}]}},
                {"id": "ship", "title": "Ship it", "action": "Merge the change"}]}]}

        def put(m, checked=None):
            if checked is not None:
                with open(os.path.join(maps, name + ".checks.json"), "w") as fh:
                    json.dump({"checked": checked}, fh)
            with open(os.path.join(maps, name + ".json.tmp"), "w") as fh:
                json.dump(m, fh)
            os.replace(os.path.join(maps, name + ".json.tmp"), os.path.join(maps, name + ".json"))
        put(layered)
        before = {n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n}

        def cleanup():
            for suffix in (".json", ".checks.json", ".answers.json"):
                try:
                    os.remove(os.path.join(maps, name + suffix))
                except FileNotFoundError:
                    pass
            for n in os.listdir(os.path.join(self.data, "r")):
                if ".resp-" in n and n not in before:
                    os.remove(os.path.join(self.data, "r", n))
        self.addCleanup(cleanup)
        ctx, page = self.map_page(f"/#map={name}")
        self.assertEqual(page.evaluate("__dive.map().visible"), ["api", "ship"])
        # a card with parts offers the way in, and the layer branches out from its own centre
        self.click_ref(page, "api")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mpin:not([hidden])")
        self.assertIn("Step inside: 2 parts", page.inner_text(".dv-mpib"))
        self.assertIn("0 / 2 closed", page.inner_text(".dv-mpib"))
        page.click(".dv-mpib")
        wait_js(page, "__dive.map().path.join()==='api'", 3000)
        self.assertEqual(page.evaluate("__dive.map().visible"), ["gateway", "service"])
        self.assertEqual(page.inner_text(".dv-title"), "Parts service › The API")
        self.assertTrue(page.locator(".dv-upb").is_visible())
        # no Respond box on a card; a note queued from one earlier is listed (to send or remove) and still goes
        req = urllib.request.Request(f"{self.base}/api/map/answer", method="POST", headers={"Content-Type": "application/json", "X-Replies": "1"},
                                     data=json.dumps({"name": name, "item": "gateway", "q": "_say", "choice": ["Verify"],
                                                      "other": "Confirm the key check runs before the service"}).encode())
        urllib.request.urlopen(req).close()
        wait_js(page, "document.querySelector('.dv-sendb').textContent==='Send (1)'", 15000)
        page.click(".dv-sendb")
        page.wait_for_selector(".dv-qd:not([hidden]) .dv-qdl li")
        self.assertIn("Confirm the key check", page.inner_text(".dv-qdl"))
        self.assertEqual(page.locator(".dv-qdl button").all_inner_texts(), ["Remove"], "nothing on the card to edit it with")
        page.click(".dv-qd .dv-qdx")
        self.click_ref(page, "gateway")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-msend:not([hidden])")
        self.assertNotIn("Respond", page.inner_text(".dv-mp"))
        self.assertEqual(page.locator(".dv-mp textarea").count(), page.locator(".dv-mp .dv-mq textarea").count(), "only an answer's own box")
        self.assertEqual(page.evaluate("__dive.map().closed"), [], "a note never closes its item")
        page.click(".dv-msend")
        wait_js(page, "document.querySelector('.dv-mpfs').textContent.startsWith('Sent 1 answer')", 5000)
        resps = [n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n and n not in before]
        self.assertEqual(len(resps), 1)
        with open(os.path.join(self.data, "r", resps[0])) as fh:
            r = json.load(fh)
        self.assertEqual(r["session_id"], SID)
        self.assertTrue(r["text"].startswith('Notes from the map "Parts service" (1): 1. Gateway — please verify, and say what you found: '
                                             'Confirm the key check runs before the service'), r["text"])
        # the Mac rewrites the map and ticks two parts: the open page takes it in place, on the same layer
        grown = json.loads(json.dumps(layered))
        grown["groups"][0]["items"][0]["inside"]["groups"][0]["items"].append({"id": "limits", "title": "Rate limits"})
        put(grown, ["gateway", "db"])
        page.evaluate("document.getElementById('dive').focus()")
        wait_js(page, "__dive.map().visible.includes('limits')", 15000)
        self.assertEqual(page.evaluate("__dive.map().path"), ["api"])
        self.assertEqual(sorted(page.evaluate("__dive.map().closed")), ["gateway", "service"], "service closes through its one part")
        # ticking the last part from the page closes the item that holds them, one layer up
        self.click_ref(page, "limits")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mpd")
        page.click(".dv-mpd")
        for _ in range(100):
            if "limits" in self.checked_of(name):
                break
            time.sleep(.05)
        self.assertIn("limits", self.checked_of(name))
        page.evaluate("document.getElementById('dive').focus()")
        page.keyboard.press("KeyU")
        wait_js(page, "__dive.map().path.length===0&&__dive.map().focus==='api'", 5000)
        self.assertIn("api", page.evaluate("__dive.map().closed"))
        wait_js(page, "document.querySelector('.dv-mpd').textContent==='✓ Closed: every part done'", 3000)
        self.assertTrue(page.locator(".dv-upb").is_hidden())
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_back_returns_to_the_card_you_jumped_from(self):
        """A jump to a card that isn't the next one round offers Back to the one left, newest first;
        stepping round the ring doesn't, and the overview starts afresh."""
        ctx, page = self.map_page(f"/#map={MAP_NAME}")
        order = page.evaluate("__dive.map().visible")
        titles = {i["id"]: i["title"] for g in MAP["groups"] for i in g["items"]}
        back = "document.querySelector('.dv-mpbk')"

        def at(ref, to):
            """On ref's card, filled, with Back naming `to` (or no Back)."""
            title, name = titles[ref], f"Back to {titles[to]}" if to else ""
            wait_js(page, f"__dive.map().focus==={json.dumps(ref)}&&document.querySelector('.dv-mpt').textContent==={json.dumps(title)}"
                          f"&&{back}.hidden==={json.dumps(not to)}&&{back}.querySelector('.t').textContent==={json.dumps(name)}", 5000)

        def label(ref):
            """A click on an item's node with a card still open."""
            self.settle(page)
            r = page.evaluate(f"__dive.rect({json.dumps(ref)})")
            page.mouse.click(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        self.click_ref(page, "worktop")
        at("worktop", None)
        # round the ring is undone by the other arrow: no Back
        i = order.index("worktop")
        page.click(".dv-mpw")
        nxt = order[(i + 1) % len(order)]
        at(nxt, None)
        page.click(".dv-mpv")
        at("worktop", None)
        # a chip, then a label on the map: Back goes one jump at a time
        page.click(".dv-mpa button[data-ref='plumber']")
        at("plumber", "worktop")
        label("tiles")
        at("tiles", "plumber")
        # stepping on from a jump keeps the way back; B does what the button does
        page.keyboard.press("ArrowRight")
        at(order[(order.index("tiles") + 1) % len(order)], "plumber")
        page.keyboard.press("KeyB")
        at("plumber", "worktop")
        page.click(".dv-mpbk")
        at("worktop", None)
        # the header is taller with Back in it: a question scrolled to on a short window stops below it
        page.set_viewport_size({"width": 1280, "height": 560})
        page.click(".dv-mpa button[data-ref='plumber']")
        at("plumber", "worktop")
        page.click(".dv-mpu button[data-ref='worktop']")
        at("worktop", "plumber")
        self.settle(page)
        page.wait_for_timeout(700)   # the card has wiped in
        gap = page.evaluate("""()=>{const s=document.querySelector('.dv-mq:not(.dv-qc)'),m=document.querySelector('.dv-mp');m.scrollTop=1e5;
            s.scrollIntoView({block:'start'});return s.getBoundingClientRect().top-document.querySelector('.dv-mph').getBoundingClientRect().bottom}""")
        self.assertGreaterEqual(gap, -.5)
        page.set_viewport_size({"width": 1280, "height": 720})
        self.settle(page)
        page.keyboard.press("KeyB")
        at("plumber", "worktop")
        page.keyboard.press("KeyB")
        at("worktop", None)
        # by way of a group's card, and N, are jumps too
        page.keyboard.press("BracketRight")
        page.wait_for_selector(".dv-gc.dv-in")
        page.click(".dv-gc button[data-ref]")
        at("window", "worktop")
        page.keyboard.press("KeyN")
        wait_js(page, f"{back}.querySelector('.t').textContent==='Back to Move the window'", 5000)
        # the overview starts a new trail
        self.click_ref(page, "tiles")
        at("tiles", None)
        self.assertEqual(self.errors, [])
        ctx.close()

    def checked_of(self, name):
        with urllib.request.urlopen(f"{self.base}/api/map?name={name}") as r:
            return json.loads(r.read())["checked"]

    def test_decisions_on_a_map_queue_up_and_go_to_its_chat_in_one_send(self):
        ctx, page = self.map_page(f"/#map={MAP_NAME}")
        self.assertEqual(page.evaluate("__dive.map().dec"), {"worktop": "2 decisions", "lights": "1 decision"})
        self.assertTrue(page.locator(".dv-sendb").is_hidden(), "nothing queued, no Send")
        # an item's panel: each question with its header, its options with their trade-offs, Other and a note
        self.click_ref(page, "worktop")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mq")
        self.assertEqual(page.locator(".dv-mq").count(), 2)
        q0, q1 = ".dv-mq[data-qi='0']", ".dv-mq[data-qi='1']"
        self.assertEqual(page.text_content(f"{q0} .dv-mqc"), "Worktop?")
        self.assertEqual(page.inner_text(f"{q0} .dv-mqq"), "Which worktop should go in?")
        oak = page.text_content(f"{q0} .dv-mqb[data-oi='0']")
        for part in ("1", "Oak", "Warm, needs oiling", "+ Cheapest", "− Marks easily"):
            self.assertIn(part, oak)
        self.assertNotIn("Recommended", oak, "the lean is not stamped on an option")
        self.assertIn("shows once you choose", page.inner_text(f"{q0} .dv-mqlean"), "Claude's pick stays hidden until you choose")
        self.assertTrue(page.locator(f"{q0} .dv-mqt").is_visible(), "Other: write your own, always")
        # one question in hand at a time: the other folds to its line, under a bar that fills as they're answered
        self.assertTrue(page.locator(f"{q1} .dv-mqb").first.is_hidden(), "the second question waits folded")
        self.assertEqual(page.inner_text(".dv-mqpr .dv-mqlbl"), "0 of 2 answered")
        self.assertTrue(page.locator(f"{q0} .dv-mqn").is_hidden(), "a note comes with an answer")
        # the next step stays at the card's foot however far it scrolls
        self.assertEqual(page.inner_text(".dv-mpst b"), "Not answered yet · 2 questions")
        self.assertEqual(page.inner_text(f"{q0} .dv-mqst"), "Not answered")
        page.evaluate("document.querySelector('.dv-mp').scrollTop=0")
        nx, mp = page.locator(".dv-mpnx").bounding_box(), page.locator(".dv-mp").bounding_box()
        self.assertLessEqual(nx["y"] + nx["height"], mp["y"] + mp["height"] + .5, "Next is in sight at the top of the card")
        self.assertTrue(page.locator(".dv-msend").is_hidden(), "nothing queued, no Send in the dock")
        # 1 picks the first option of the question in hand, and it is queued on the Mac at once
        page.evaluate("document.getElementById('dive').focus()")
        page.keyboard.press("1")
        self.wait_answers([("worktop", "material", ["Oak"], "", "", False)])
        self.assertEqual(page.get_attribute(f"{q0} .dv-mqb[data-oi='0']", "aria-pressed"), "true")
        wait_js(page, f"document.querySelector(\"{q0} .dv-mqlean\").textContent.startsWith('Claude’s pick: Oak')", 3000)
        self.assertEqual(page.inner_text(f"{q0} .dv-mqst"), "✓ Answered · not sent yet")
        wait_js(page, "__dive.map().dec.worktop==='1 answered · queued'", 3000)
        self.assertEqual(page.inner_text(".dv-sendb"), "Send (1)")
        self.assertEqual(page.inner_text(".dv-mqpr .dv-mqlbl"), "1 of 2 answered")
        self.assertEqual(page.inner_text(".dv-mpst b"), "1 of 2 answered · 1 to go")
        self.assertFalse(page.evaluate("document.querySelector('.dv-mpst').classList.contains('ok')"))
        self.assertEqual(page.inner_text(".dv-msend"), "Send now", "something queued: Send joins the dock")
        # a note goes with it; the second question, opened from its line, is answered in your own words
        page.click(f"{q0} .dv-mqn")
        page.keyboard.type("Matches the floor")  # letters the map uses as keys (H, O, F, S) stay typing here
        page.click(f"{q1} .dv-mqh")
        self.assertTrue(page.locator(f"{q0} .dv-mqb").first.is_hidden(), "the answered one folds")
        page.click(f"{q1} .dv-mqt")
        page.keyboard.type("Bullnose, like the old one")
        self.wait_answers([("worktop", "material", ["Oak"], "", "Matches the floor", False),
                           ("worktop", "edge", [], "Bullnose, like the old one", "", False)])
        self.assertFalse(page.evaluate("__dive.map().hide"), "H typed into the note didn't hide anything")
        self.assertIn("Oak", page.inner_text(f"{q0} .dv-mqsum"), "its line shows the answer")
        self.assertEqual(page.inner_text(".dv-mpst.ok b"), "All 2 answered · not sent yet")
        self.assertEqual(page.inner_text(".dv-mpst small"), "Oak · Other: “Bullnose, like the old one”")
        # your own words are the pick, so their box is the one lit; on the other question it is the option
        lit = "[...document.querySelectorAll(`%s .dv-mqb[aria-pressed=true],%s .dv-mqoth.on`)].map(e=>e.dataset.oi||'other').join()"
        self.assertEqual([page.evaluate(lit % (q, q)) for q in (q0, q1)], ["0", "other"])
        border = "getComputedStyle(document.querySelector(`%s`)).borderTopColor"
        self.assertEqual(page.evaluate(border % f"{q1} .dv-mqoth"), page.evaluate(border % ".dv-mpst.ok"), "the same green as Answered")
        # changing an answer updates the queued one
        page.click(f"{q0} .dv-mqh")
        page.click(f"{q0} .dv-mqb[data-oi='1']")
        self.wait_answers([("worktop", "material", ["Quartz"], "", "Matches the floor", False),
                           ("worktop", "edge", [], "Bullnose, like the old one", "", False)])
        self.assertEqual(page.get_attribute(f"{q0} .dv-mqb[data-oi='0']", "aria-pressed"), "false")
        wait_js(page, "__dive.map().dec.worktop==='2 answered · queued'", 3000)
        # a question that takes several answers: the options toggle
        self.click_ref(page, "lights")
        page.wait_for_selector(".dv-mq[data-qi='0'] .dv-mqb[data-oi='2']")
        for oi in (0, 2, 0):
            page.click(f".dv-mq[data-qi='0'] .dv-mqb[data-oi='{oi}']")
        self.wait_answers([("worktop", "material", ["Quartz"], "", "Matches the floor", False),
                           ("worktop", "edge", [], "Bullnose, like the old one", "", False),
                           ("lights", "fit", ["Over the hob"], "", "", False)])
        self.assertEqual(page.inner_text(".dv-sendb"), "Send (3)")
        # the queue: every answer, editable and removable
        page.click(".dv-sendb")
        page.wait_for_selector(".dv-qd:not([hidden])")
        page.wait_for_selector(".dv-mp", state="hidden")
        rows = page.locator(".dv-qdl li")
        self.assertEqual(rows.count(), 3)
        first = rows.nth(0).inner_text()
        for part in ("Pick a worktop", "Worktop?: Which worktop should go in?", "Quartz", "Note: Matches the floor"):
            self.assertIn(part, first)
        self.assertIn("Other: “Bullnose, like the old one”", rows.nth(1).inner_text())
        self.assertIn("closed", page.inner_text(".dv-qdc"), "says plainly where they go")
        rows.nth(2).locator("button[data-rm]").click()
        wait_js(page, "document.querySelectorAll('.dv-qdl li').length===2", 3000)
        self.wait_answers([("worktop", "material", ["Quartz"], "", "Matches the floor", False),
                           ("worktop", "edge", [], "Bullnose, like the old one", "", False)])
        wait_js(page, "__dive.map().dec.lights==='1 decision'", 3000)
        rows.nth(0).locator("button[data-edit]").click()   # Edit jumps to its card
        page.wait_for_selector(".dv-qd", state="hidden")
        wait_js(page, "__dive.map().panel==='worktop'&&__dive.map().focus==='worktop'", 3000)
        wait_js(page, "!!document.activeElement.closest('.dv-mq')", 3000)   # once its card is up, the answer has the focus
        self.assertEqual(page.evaluate("document.activeElement.closest('.dv-mq').dataset.qi+':'+document.activeElement.dataset.oi"), "0:1")
        # Send all: one message, typed by the server into the map's own chat
        page.click(".dv-sendb")
        page.wait_for_selector(".dv-qd:not([hidden])")
        self.assertEqual(page.inner_text(".dv-qds"), "Send all (2)")
        page.click(".dv-qds")
        wait_js(page, "document.querySelector('.dv-qdm').textContent.startsWith('Sent 2 answers')", 5000)
        self.wait_answers([("worktop", "material", ["Quartz"], "", "Matches the floor", True),
                           ("worktop", "edge", [], "Bullnose, like the old one", "", True)])
        wait_js(page, "__dive.map().dec.worktop==='Sent'", 3000)
        resps = [n for n in os.listdir(os.path.join(self.data, "r")) if ".resp-" in n]
        self.assertEqual(len(resps), 1)
        with open(os.path.join(self.data, "r", resps[0])) as fh:
            r = json.load(fh)
        self.assertEqual(r["session_id"], SID, "the map's own chat")
        self.assertEqual(r["text"], 'Decisions from the map "Kitchen refit" (2): 1. Pick a worktop — Worktop?: Which worktop '
                                    'should go in? Answer: Quartz Note: Matches the floor 2. Pick a worktop — Edge: Which edge '
                                    'profile? Answer: Other: "Bullnose, like the old one" Act on these in order; anything '
                                    'needing my confirmation, ask.')
        # the delivery as the respond machinery reports it: here the closed chat can't be reopened, so Retry
        wait_js(page, "document.querySelector('.dv-qdh').textContent.includes('Couldn’t reopen that chat')"
                      "||document.querySelector('.dv-qdh').textContent.includes(\"Couldn't reopen that chat\")", 15000)
        self.assertEqual(page.locator(".dv-qdh button[data-retry]").count(), 1)
        self.assertEqual(page.locator(".dv-qdl li").count(), 1, "the queue is empty")
        self.assertTrue(page.locator(".dv-qds").is_disabled())
        # a reload keeps what was sent and what wasn't
        page.reload()
        self.wait_map(page)
        self.assertEqual(page.evaluate("__dive.map().dec"), {"worktop": "Sent", "lights": "1 decision"})
        self.assertEqual(page.inner_text(".dv-sendb"), "Sent")
        page.click(".dv-sendb")
        page.wait_for_selector(".dv-qd:not([hidden]) .dv-qdh li")
        self.assertIn("2 answers", page.inner_text(".dv-qdh li"))
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-qd", state="hidden")
        self.assertTrue(page.locator("#dive").is_visible())
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertEqual(self.errors, [])
        ctx.close()

    def settle(self, page, timeout=8000):
        """Wait for the camera to come to rest (a slow runner glides for longer than a fast one)."""
        end, last = time.time() + timeout / 1000, None
        while time.time() < end:
            cam = page.evaluate("__dive.stats().cam")
            if cam == last and not page.evaluate("!!(__dive.map()&&__dive.map().moving)"):  # a slow renderer draws few frames a second
                return cam
            last = cam
            page.wait_for_timeout(150)
        raise AssertionError("the camera never came to rest")

    def check_toolbar(self, page):
        """The title shows at least ~24 characters; every button is 40 px or more, on screen, and clear of the others."""
        vw, vh = page.evaluate("[innerWidth, innerHeight]")
        page.mouse.move(vw / 2, 4)                            # the tools come in at the top edge
        wait_js(page, "document.getElementById('dive').classList.contains('dv-tshow')", 3000)
        wait_js(page, "getComputedStyle(document.querySelector('.dv-overb')).opacity==='1'", 5000)   # faded in
        tb = page.evaluate("__dive.map().toolbar")
        self.assertGreaterEqual(tb["title"], tb["need"] - 1, f"title squeezed at {vw}x{vh}: {tb}")
        boxes = page.evaluate("""[...document.querySelectorAll('.dv-top .dv-tb,.dv-top .dv-x,.dv-findw,.dv-title')]
          .map(e=>{const r=e.getBoundingClientRect();return {c:e.className,x:r.x,y:r.y,w:r.width,h:r.height}}).filter(b=>b.w>0&&b.h>0)""")
        for b in boxes:
            if b["c"] != "dv-title":
                self.assertGreaterEqual(min(b["w"], b["h"]), 40 - .5, f"tap target at {vw}x{vh}: {b}")
            self.assertTrue(b["x"] >= -.5 and b["y"] >= -.5 and b["x"] + b["w"] <= vw + .5 and b["y"] + b["h"] <= vh + .5, f"off screen at {vw}x{vh}: {b}")
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                apart = a["x"] + a["w"] <= b["x"] + .5 or b["x"] + b["w"] <= a["x"] + .5 or a["y"] + a["h"] <= b["y"] + .5 or b["y"] + b["h"] <= a["y"] + .5
                self.assertTrue(apart, f"{a['c']} overlaps {b['c']} at {vw}x{vh}")
        # away from the top edge they tuck away: only the handle, ×, and Up or Send (when there) stay, clear of the title
        page.mouse.move(vw / 2, vh * .6)
        wait_js(page, "!document.getElementById('dive').classList.contains('dv-tshow')", 3000)
        wait_js(page, "getComputedStyle(document.querySelector('.dv-overb')).visibility==='hidden'", 5000)   # faded out
        shown = page.evaluate("""[...document.querySelectorAll('.dv-top .dv-tb,.dv-top .dv-x,.dv-findw,.dv-title')]
          .filter(e=>getComputedStyle(e).visibility!=='hidden'&&getComputedStyle(e).position!=='fixed')
          .map(e=>{const r=e.getBoundingClientRect();return {c:e.className,x:r.x,y:r.y,w:r.width,h:r.height}}).filter(b=>b.w>0&&b.h>0)""")
        self.assertFalse([b["c"] for b in shown if not any(k in b["c"] for k in ("dv-tgl", "dv-x", "dv-title", "dv-upb", "dv-sendb"))],
                         f"tucked away at {vw}x{vh}")
        for i, a in enumerate(shown):
            for b in shown[i + 1:]:
                apart = a["x"] + a["w"] <= b["x"] + .5 or b["x"] + b["w"] <= a["x"] + .5 or a["y"] + a["h"] <= b["y"] + .5 or b["y"] + b["h"] <= a["y"] + .5
                self.assertTrue(apart, f"{a['c']} overlaps {b['c']} when tucked away at {vw}x{vh}")
        return tb["steps"]

    def test_a_map_opens_readable_at_any_window_size(self):
        sizes = {"phone": (390, 844, 2), "small window": (800, 900, 1), "desktop window": (1024, 1031, 1),
                 "laptop": (1280, 720, 1.5), "large": (2560, 1440, 1)}
        # a long title, with Send (1) in the toolbar too: the toolbar has to make room for both
        long_map = os.path.join(self.data, "maps", "open-items.json")
        with open(long_map, "w") as fh:
            json.dump(dict(MAP, title="Open pull requests waiting on a decision this week"), fh)
        self.addCleanup(lambda: [os.remove(os.path.join(self.data, "maps", f)) for f in os.listdir(os.path.join(self.data, "maps"))
                                 if f.startswith("open-items.")])
        req = urllib.request.Request(f"{self.base}/api/map/answer", headers={"X-Replies": "1", "Content-Type": "application/json"},
                                     data=json.dumps({"name": "open-items", "item": "lights", "q": "fit", "choice": ["By the sink"]}).encode())
        urllib.request.urlopen(req).read()
        steps = {}
        for name, (w, h, dpr) in sizes.items():
            ctx = self.browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=dpr)
            page = ctx.new_page()
            page.goto(f"{self.base}/#map=open-items")
            self.wait_map(page)
            page.wait_for_selector(".dv-sendb:not([hidden])")
            with self.subTest(size=name, check="toolbar"):
                steps[name] = self.check_toolbar(page)
                if name == "phone":                           # Send sits in the tools' row: the card under the title and the map keep clear of it
                    send = page.evaluate("document.querySelector('.dv-sendb').getBoundingClientRect().bottom")
                    self.assertGreaterEqual(page.evaluate("document.querySelector('.dv-hook').getBoundingClientRect().top"), send - .5)
                    self.assertGreaterEqual(page.evaluate("__dive.map().safe.t"), send)
                self.click_ref(page, "lights")                # an open card keeps clear of Send, wherever the toolbar put it
                page.wait_for_selector(".dv-mp:not([hidden]) .dv-mph")
                page.wait_for_timeout(400)
                card, send = page.evaluate("""[document.querySelector('.dv-mp'),document.querySelector('.dv-sendb')].map(e=>{const r=e.getBoundingClientRect();
                    return {x:r.x,y:r.y,w:r.width,h:r.height}})""")
                apart = card["x"] + card["w"] <= send["x"] + .5 or send["x"] + send["w"] <= card["x"] + .5 or card["y"] + card["h"] <= send["y"] + .5 or send["y"] + send["h"] <= card["y"] + .5
                self.assertTrue(apart, f"the card is under Send at {w}x{h}: {card} {send}")
                page.keyboard.press("Escape")
                page.keyboard.press("Slash")                  # a folded filter opens over the toolbar, and works
                page.keyboard.type("worktop")
                wait_js(page, "__dive.map().find==='worktop'", 3000)
                self.assertTrue(page.evaluate("document.activeElement===document.querySelector('.dv-find')"))
                self.assertGreaterEqual(page.evaluate("document.querySelector('.dv-find').getBoundingClientRect().width"), 120)
                page.keyboard.press("Escape")
                page.keyboard.press("Escape")
            ctx.close()
        self.assertEqual(steps["large"], [], "a wide window keeps the full toolbar")
        for name in ("desktop window", "small window"):  # which steps depends on the fonts; that it adapted doesn't
            self.assertTrue(steps[name], f"the toolbar made room at the {name} size")
        # every size fits the whole ring: each label ends inside the window, the richest label length that fits
        modes = {}
        for name, (w, h, dpr) in sizes.items():
            ctx, page = self.sized_page(f"/#map={SHED_NAME}", w, h, dpr)
            with self.subTest(size=name):
                self.settle(page)
                m = self.check_ring(page)
                modes[name] = m["mode"]
                self.assertEqual(m["narrow"], name == "phone")
                self.check_toolbar(page)
                page.keyboard.press("KeyN")                   # a decision's card beside (or below) the ring, its node in view
                self.settle(page)
                m = page.evaluate("__dive.map()")
                card = page.locator(".dv-mp").bounding_box()
                f = next(n for n in m["items"] if n["ref"] == m["focus"])
                self.assertTrue(0 <= f["x"] <= w and 0 <= f["y"] <= h, f"focused node off screen at {name}: {f}")
                if name == "phone":
                    self.assertLess(f["y"], card["y"], "on a phone the item sits above the sheet")
                    self.assertAlmostEqual(card["x"], 0, delta=1)
                    self.assertAlmostEqual(card["y"] + card["height"], h, delta=1)
                else:
                    self.assertLess(f["x"], card["x"], "the item sits left of its card")
            self.assertEqual(self.errors, [])
            ctx.close()
        rank = ["xl", "full", "short", "tiny"]
        self.assertLessEqual(rank.index(modes["large"]), rank.index(modes["laptop"]))
        self.assertLessEqual(rank.index(modes["laptop"]), rank.index(modes["phone"]))
        self.assertIn(modes["large"], ("xl", "full"), "a large window shows whole titles")
        # a resize before you move fits again; after you move, the camera stays where you put it
        ctx, page = self.sized_page(f"/#map={MAP_NAME}", 1280, 720, 1.5)
        self.settle(page)
        for vw, vh in ((390, 844), (2560, 1440), (1280, 720)):
            page.set_viewport_size({"width": vw, "height": vh})   # a window dragged narrow, or a phone turned
            page.wait_for_timeout(300)
            self.settle(page)
            self.check_ring(page)
            self.assertEqual(page.evaluate("__dive.map().narrow"), vw < 760)
        self.drag(page)
        page.wait_for_timeout(200)
        self.assertTrue(page.evaluate("__dive.map().moved"))
        cam = page.evaluate("__dive.stats().cam")
        page.set_viewport_size({"width": 1300, "height": 740})
        page.wait_for_timeout(400)
        now = page.evaluate("__dive.stats().cam")
        self.assertAlmostEqual(now["s"], cam["s"], delta=1e-6, msg="no snapping back to a fit")
        self.assertTrue(page.evaluate("__dive.map().moved"))
        ctx.close()
        # a reply's dive keeps its own zoom: its overview goes as far out as the reply needs, and a resize leaves the camera
        ctx, page = self.page()
        self.hold_and_release(page)
        page.wait_for_selector("#dive:not([hidden])")
        wait_js(page, "__dive.stats().phase==='narr'", 15000)
        page.keyboard.press("KeyO")
        cam = self.settle(page)
        self.assertLess(cam["z"], READ_PX / MAP_BODY_PX, "no readable floor in a reply's dive")
        page.evaluate("dispatchEvent(new Event('resize'))")  # full screen: the window itself can't be resized here
        page.wait_for_timeout(400)
        self.assertEqual(page.evaluate("__dive.stats().cam"), cam)
        self.assertIsNone(page.evaluate("__dive.map()"))
        self.assertTrue(page.locator(".dv-sendb").is_hidden())
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        ctx.close()

    def sized_page(self, url, w, h, dpr=2, init=None, **kw):
        ctx = self.browser.new_context(viewport={"width": w, "height": h}, device_scale_factor=dpr, **kw)
        if init:
            ctx.add_init_script(init)
        page = ctx.new_page()
        self.errors = []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(self.base + url)
        self.wait_map(page)
        return ctx, page

    def shed_answers(self):
        with urllib.request.urlopen(f"{self.base}/api/map?name=shed-decide") as r:
            return [(a["item"], a["q"], a["choice"], bool(a["sent"])) for a in json.loads(r.read())["answers"]]

    def next_list(self):
        with urllib.request.urlopen(f"{self.base}/api/next") as r:
            return json.loads(r.read())["chats"]

    def wait_next(self, ok, timeout=30):
        """The server re-ranks a few seconds after a map changes: wait for the list to say what `ok` wants."""
        end = time.time() + timeout
        while time.time() < end:
            if ok(self.next_list()):
                return
            time.sleep(.25)
        raise AssertionError(f"the next-chat list never settled: {self.next_list()}")

    def test_next_chat_is_offered_once_nothing_is_left_to_decide(self):
        other = "77777777-6666-4555-8444-333333333333"   # a second, made-up chat
        maps = os.path.join(self.data, "maps")
        here = {"title": "Porch light", "updated": "2099-01-05T08:00:00Z", "chat": SID, "groups": [
            {"id": "d", "title": "Decide", "tone": "decide", "items": [
                {"id": "bulb", "title": "Pick a bulb", "action": "Choose warm or cool", "questions": [
                    {"id": "tone", "header": "Bulb", "question": "Warm or cool light?", "options": [{"label": "Warm"}, {"label": "Cool"}]}]}]}]}
        there = {"title": "Pond pump", "updated": "2099-01-05T08:00:00Z", "chat": other, "groups": [
            {"id": "d", "title": "Decide", "tone": "decide", "items": [
                {"id": "flow", "title": "Flow rate", "questions": [{"id": "q", "question": "Which pump?", "options": [{"label": "Small"}, {"label": "Large"}]}]},
                {"id": "cable", "title": "Cable run", "questions": [{"id": "q", "question": "Bury the cable?", "options": [{"label": "Yes"}, {"label": "No"}]}]}]}]}
        for name, m in (("nx-here", here), ("nx-there", there)):
            with open(os.path.join(maps, name + ".json"), "w") as fh:
                json.dump(m, fh)

        def tidy():
            for f in os.listdir(maps):
                if f.startswith(("nx-here.", "nx-there.")):
                    os.remove(os.path.join(maps, f))
            self.wait_next(lambda cs: not any("nx-there" in c["maps"] or "nx-here" in c["maps"] for c in cs))  # later tests see no other chat
        self.addCleanup(tidy)
        self.wait_next(lambda cs: any(c["map"] == "nx-there" for c in cs) and any("nx-here" in c["maps"] for c in cs))
        ctx, page = self.sized_page("/#map=nx-here", 1440, 900)
        self.addCleanup(ctx.close)
        # the hook says another chat is waiting; nothing is offered while a decision is open here
        wait_js(page, "!document.querySelector('.dv-hknx').hidden", 5000)
        self.assertEqual(page.get_attribute(".dv-hknx", "aria-label"), "Next chat: 1 other chat waiting on you")
        self.assertTrue(page.locator(".dv-nxp").is_hidden())
        page.keyboard.press("KeyN")
        page.wait_for_selector(".dv-mp.dv-open .dv-mq")
        page.keyboard.press("1")
        wait_js(page, "__dive.map().closed.includes('bulb')", 3000)
        self.assertTrue(page.locator(".dv-nxp").is_hidden(), "answering alone offers nothing: the card is still up")
        # nothing left: Next closes the card, and the top other chat is offered where it was, without taking focus
        page.keyboard.press("Enter")
        page.wait_for_selector(".dv-nxp:not([hidden])", timeout=5000)
        wait_js(page, "document.querySelector('.dv-nxp').classList.contains('dv-in')", 3000)
        self.assertEqual(page.text_content(".dv-nxk"), "Next: Pond pump")
        self.assertEqual(page.inner_text(".dv-nxs"), "2 decisions open · closed")
        self.assertEqual(page.inner_text(".dv-nxw"), "2 decisions wait on you")
        self.assertIn("Everything on this map is closed out", page.text_content(".dv-toast"))
        self.assertEqual(page.evaluate("document.activeElement && document.activeElement.id"), "dive", "the offer never takes focus")
        self.assertIn("Next: Pond pump", page.text_content(".dv-sr"), "announced politely instead")
        self.assertEqual(page.get_attribute(".dv-nxp", "role"), "group")
        for sel in (".dv-nxgo", ".dv-nxst"):
            b = page.locator(sel).bounding_box()
            self.assertGreaterEqual(min(b["width"], b["height"]), 44 - .5, sel)
        self.assertEqual(page.inner_text(".dv-nxgo"), "Go to it")
        self.assertEqual(page.inner_text(".dv-nxst"), "Stay")
        # it blocks nothing: the map still takes keys, and Esc puts the offer away before anything else
        page.keyboard.press("KeyO")
        self.assertFalse(page.locator(".dv-nxp").is_hidden())
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-nxp", state="hidden")
        self.assertTrue(page.locator("#dive").is_visible(), "Esc dismissed the offer, not the map")
        # N with nothing to decide offers it again; Stay keeps you here
        page.keyboard.press("KeyN")
        page.wait_for_selector(".dv-nxp:not([hidden])", timeout=5000)
        page.click(".dv-nxst")
        page.wait_for_selector(".dv-nxp", state="hidden")
        self.assertEqual(page.evaluate("location.hash"), "#map=nx-here")
        # a card opening puts the offer away too
        page.keyboard.press("KeyN")
        page.wait_for_selector(".dv-nxp:not([hidden])", timeout=5000)
        self.click_ref(page, "bulb")
        page.wait_for_selector(".dv-mp.dv-open")
        self.assertTrue(page.locator(".dv-nxp").is_hidden())
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        # Go to it: that chat's map opens in place of this one
        page.keyboard.press("KeyN")
        page.wait_for_selector(".dv-nxp:not([hidden])", timeout=5000)
        page.click(".dv-nxgo")
        wait_js(page, "location.hash==='#map=nx-there'&&!!__dive.map()&&__dive.map().name==='nx-there'", 5000)
        self.wait_map(page)
        self.assertEqual(page.inner_text(".dv-title"), "Pond pump")
        self.assertTrue(page.locator(".dv-nxp").is_hidden())
        # and back: the hook's Next chat goes up to every chat, as one map, with the one waiting on you chosen
        wait_js(page, "!document.querySelector('.dv-hknx').hidden", 5000)
        page.click(".dv-hknx")
        wait_js(page, "__dive.brain().on&&!!__dive.map()&&!!__dive.map().focus&&__dive.map().gcard", 8000)
        self.assertIn("Porch light", page.inner_text(".dv-gc"))
        self.assertIn("brain", page.evaluate("location.hash"))
        self.assertEqual(self.errors, [])
        # reduced motion: it fades, it doesn't move
        ctx2, calm = self.sized_page("/#map=nx-here", 1440, 900, reduced_motion="reduce")
        self.addCleanup(ctx2.close)
        calm.keyboard.press("KeyN")
        calm.wait_for_selector(".dv-nxp:not([hidden])", timeout=5000)
        st = calm.evaluate("(s=>({tf:s.transform,tp:s.transitionProperty}))(getComputedStyle(document.querySelector('.dv-nxp')))")
        self.assertEqual((st["tf"], st["tp"]), ("none", "opacity"))
        # on a phone, with another chat waiting: the toolbar is as it was, and Next chat is a full-size button on screen
        ctx3, phone = self.sized_page("/#map=nx-here", 390, 844, 2)
        self.addCleanup(ctx3.close)
        wait_js(phone, "!document.querySelector('.dv-hknx').hidden", 5000)
        self.check_toolbar(phone)
        b = phone.locator(".dv-hknx").bounding_box()
        self.assertGreaterEqual(min(b["width"], b["height"]), 40 - .5)
        self.assertTrue(b["x"] >= 0 and b["x"] + b["width"] <= 390 and b["y"] + b["height"] <= 844, b)
        self.assertEqual(self.errors, [])

    def test_radial_links_critical_path_hook_and_next_decision(self):
        ctx, page = self.sized_page(f"/#map={SHED_NAME}", 1440, 900)
        self.settle(page)
        m = page.evaluate("__dive.map()")
        # the longest chain of open items, its links drawn solid gold; every `after` link drawn
        self.assertEqual(m["crit"], ["slab", "frame", "roof", "felt"])
        crit = {(a, b) for a, b, c, *_ in m["edges"] if c}
        self.assertEqual(crit, {("slab", "frame"), ("frame", "roof"), ("roof", "felt")})
        self.assertEqual({(a, b) for a, b, *_ in m["edges"]},
                         {("slab", "frame"), ("order", "frame"), ("frame", "roof"), ("roof", "felt"), ("windows", "felt")})
        self.assertEqual(m["counts"], {"doing": 0, "ready": 2, "decide": 2, "waiting": 1, "hold": 1, "blocked": 3, "path": 4, "done": 0, "total": 9})
        self.assertIn("2 ready", page.text_content(".dv-hkc"))
        self.assertIn("4 on the path", page.text_content(".dv-hkc"))
        n = {x["ref"]: x for x in page.evaluate("__dive.nodes()") if x.get("ref") and not x["ref"].startswith("group:")}
        self.assertEqual({r: n[r]["unb"] for r in ("slab", "order", "frame", "roof", "windows", "door")},
                         {"slab": 3, "order": 3, "frame": 2, "roof": 1, "windows": 1, "door": 0})
        self.assertEqual([n[r]["st"] for r in ("slab", "frame", "windows", "neighbour", "solar")], ["ready", "blocked", "decide", "wait", "hold"])
        # the hook: one question from the data, its answer ringed in gold, the map usable at once
        self.assertEqual(m["hook"], {"q": "Two things are waiting on your decision. Which one blocks the most?", "n": "windows", "why": "frees 1"})
        self.assertEqual(page.inner_text(".dv-hkq"), m["hook"]["q"])
        self.assertIn("Pick the windows", page.inner_text(".dv-hkgo"))
        self.assertEqual(page.evaluate("document.activeElement && document.activeElement.id"), "dive", "keys reach the map at once")
        for sel in (".dv-hkgo", ".dv-hkt"):
            b = page.locator(sel).bounding_box()
            self.assertGreaterEqual(min(b["width"], b["height"]), 40 - .5, sel)
        # hover names an item and what it does; a click lights its chain, what it waits on and what it holds up
        r = page.evaluate("__dive.rect('frame')")
        page.mouse.move(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        page.wait_for_selector(".dv-tip.on")
        self.assertIn("Frame the walls", page.inner_text(".dv-tip"))
        self.assertIn("unblocks 2", page.inner_text(".dv-tip"))
        page.mouse.click(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        wait_js(page, "__dive.map().focus==='frame'", 3000)
        hot = {(a, b) for a, b, c, h, *_ in page.evaluate("__dive.map().edges") if h}
        self.assertEqual(hot, {("slab", "frame"), ("order", "frame"), ("frame", "roof"), ("roof", "felt")})
        page.keyboard.press("KeyO")
        wait_js(page, "!__dive.map().focus", 3000)
        # N: the open decisions, most valuable first, round and round; Shift+N back; the card opens with each
        focus = lambda: page.evaluate("__dive.map().focus")
        seen = []
        for _ in range(3):
            page.keyboard.press("KeyN")
            seen.append(focus())
        self.assertEqual(seen, ["windows", "door", "windows"])
        page.keyboard.press("Shift+KeyN")
        self.assertEqual(focus(), "door")
        page.wait_for_selector(".dv-mp.dv-open")
        page.keyboard.press("KeyO")                         # O: the whole map again
        wait_js(page, "!__dive.map().focus&&!__dive.map().card", 3000)
        page.click(".dv-hkgo")                              # the hook's answer: its card
        wait_js(page, "__dive.map().focus==='windows'&&__dive.map().panel==='windows'", 3000)
        self.assertIn("unblocks 1", page.inner_text(".dv-mpm"))
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        # Tour, on demand: a step at a time, then back to the map as it was
        page.click(".dv-hkt")
        wait_js(page, "!!__dive.map().tour", 3000)
        self.assertEqual(page.get_attribute(".dv-hkt", "aria-pressed"), "true")
        self.assertEqual(page.evaluate("__dive.map().tour")["i"], 0)
        page.keyboard.press("ArrowRight")
        t = page.evaluate("__dive.map().tour")
        self.assertEqual((t["i"], t["refs"]), (1, ["slab", "frame", "roof", "felt"]), "the critical path")
        self.assertIn("The critical path", page.text_content(".dv-hkc"))
        page.keyboard.press("Escape")
        wait_js(page, "!__dive.map().tour", 3000)
        self.assertTrue(page.locator("#dive").is_visible(), "Esc ended the tour, not the map")
        self.assertEqual(page.get_attribute(".dv-hkt", "aria-pressed"), "false")
        # ticking off what it waits on frees the next item: a point of light runs along each link out
        for ref in ("slab", "order"):
            self.click_ref(page, ref)
            wait_js(page, f"__dive.map().panel==='{ref}'", 3000)
            page.keyboard.press("Space")
            wait_js(page, f"__dive.map().done.includes('{ref}')", 3000)
        self.assertEqual(self.node(page, "frame")["st"], "ready")
        wait_js(page, "(document.querySelector('.dv-toast')||{}).textContent?.includes('Freed: Frame the walls')", 3000)
        self.assertIn({"from": "order", "to": "frame"}, page.evaluate("__dive.stats().pulses"))
        self.assertIn("frame", page.evaluate("__dive.map().best"))
        self.assertEqual(self.group(page, "group:now")["cnt"], "2/2", "the group's own count follows")
        for ref in ("slab", "order"):                       # and back as it was
            self.click_ref(page, ref)
            page.wait_for_selector(".dv-mp.dv-open")
            page.click(".dv-mpd")
            wait_js(page, f"!__dive.map().done.includes('{ref}')", 3000)
        page.keyboard.press("Escape")
        wait_js(page, "!__dive.map().card", 3000)
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_every_card_says_who_moves_it_worked_out_from_the_whole_map(self):
        with open(os.path.join(self.data, "maps", "shed-decide.json"), "w") as fh:
            json.dump(SHED, fh)
        self.addCleanup(lambda: [os.remove(os.path.join(self.data, "maps", f)) for f in os.listdir(os.path.join(self.data, "maps"))
                                 if f.startswith("shed-decide.")])
        rdir = os.path.join(self.data, "r")
        before = set(os.listdir(rdir))
        self.addCleanup(lambda: [os.remove(os.path.join(rdir, f)) for f in os.listdir(rdir) if f not in before])  # the send below
        ctx, page = self.sized_page("/#map=shed-decide", 1440, 900)
        self.addCleanup(ctx.close)
        who = lambda: page.evaluate("__dive.map().who")
        w = who()
        self.assertEqual((w["order"]["k"], w["order"]["who"]), ("doing", "Sam"), "the reply names who is on it")
        self.assertEqual(w["slab"]["k"], "ready")
        self.assertEqual((w["door"]["k"], w["door"]["t"]), ("you", "Needs your decision (1 decision)"))
        self.assertEqual((w["windows"]["k"], w["windows"]["who"]), ("other", "Alex"), "someone else decides")
        self.assertEqual(w["neighbour"]["k"], "other")
        self.assertEqual(w["solar"]["k"], "hold")
        self.assertIn("someone on it", page.inner_text(".dv-lg"), "the legend follows who")
        # an item that waits knows what holds it up, followed down the chain to the first thing that can move
        self.assertEqual(w["frame"]["k"], "blocked")
        self.assertIn("held up by", w["roof"]["t"])
        self.assertTrue(w["roof"]["t"].startswith("Waits for “Frame the walls”"), w["roof"]["t"])
        # the card: who, and what moving it frees
        self.click_ref(page, "slab")
        page.wait_for_selector(".dv-mp.dv-open .dv-mwho")
        self.assertEqual(page.inner_text(".dv-mwho b"), "UP NEXT")
        self.assertIn("Frame the walls", page.inner_text(".dv-mwho small"))
        # dispatching a helper from the card: it's on it (or, if delivery fails, back to you to retry)
        page.click(".dv-mclose .dv-mqb >> nth=0")
        wait_js(page, "!document.querySelector('.dv-mqgo').disabled", 3000)
        self.assertEqual(who()["slab"]["k"], "you", "queued: yours to send")
        page.click(".dv-mqgo")
        wait_js(page, "(w=>w.k==='doing'&&w.t.includes('helper agent')||w.t.includes('failed'))(__dive.map().who.slab)", 15000)
        # answering a decision closes it, and the card says who decided
        self.click_ref(page, "door")
        page.wait_for_selector(".dv-mp.dv-open .dv-mq")
        page.click(".dv-mq[data-qi='0'] .dv-mqb[data-oi='0']")
        wait_js(page, "__dive.map().who.door.k==='did'", 3000)
        self.assertTrue(who()["door"]["t"].startswith("Decided by you"))
        self.assertEqual(self.errors, [])
        # items that wait on each other: the map still opens, and says so
        loop = {"title": "Loop", "chat": SID, "groups": [{"id": "g", "title": "Do now", "tone": "go", "items": [
            {"id": "a", "title": "Item A", "action": "Do A", "after": ["b"]}, {"id": "b", "title": "Item B", "action": "Do B", "after": ["a"]},
            {"id": "c", "title": "Item C", "action": "Do C", "after": ["a"]}]}]}
        with open(os.path.join(self.data, "maps", "shed-decide-loop.json"), "w") as fh:
            json.dump(loop, fh)
        self.addCleanup(lambda: [os.remove(os.path.join(self.data, "maps", f)) for f in os.listdir(os.path.join(self.data, "maps"))
                                 if f.startswith("shed-decide-loop.")])
        ctx2, page2 = self.sized_page("/#map=shed-decide-loop", 1440, 900)
        self.addCleanup(ctx2.close)
        w = page2.evaluate("__dive.map().who")
        self.assertIn("wait on each other", w["a"]["t"])
        self.assertEqual(w["c"]["k"], "blocked")
        self.assertEqual(self.errors, [])

    def test_radial_decision_card_queues_answers_and_send_composes_them(self):
        with open(os.path.join(self.data, "maps", "shed-decide.json"), "w") as fh:
            json.dump(SHED, fh)
        self.addCleanup(lambda: [os.remove(os.path.join(self.data, "maps", f)) for f in os.listdir(os.path.join(self.data, "maps"))
                                 if f.startswith("shed-decide.")])
        ctx, page = self.sized_page("/#map=shed-decide", 1440, 900)
        focus = lambda: page.evaluate("__dive.map().focus")
        while focus() != "door":
            page.keyboard.press("KeyN")
        # the card wipes in beside the item: the next step as the headline, the options stacked
        page.wait_for_selector(".dv-mp.dv-open .dv-mq")
        mo = page.evaluate("__dive.stats().morphs")[-1]
        self.assertEqual((mo["kind"], mo["ref"]), ("open", "door"))
        self.assertEqual(page.inner_text(".dv-mpn span"), "Choose a door style")
        self.assertEqual(page.inner_text(".dv-mpt"), "Pick a door")
        wait_js(page, "document.querySelector('.dv-mp').classList.contains('dv-in')", 3000)
        q = ".dv-mq[data-qi='0']"
        boxes = page.evaluate(f"""[...document.querySelectorAll("{q} .dv-mqb,{q} .dv-mqoth")].map(e=>{{const r=e.getBoundingClientRect();return [e.className,r.x,r.y,r.width,r.height]}})""")
        self.assertEqual(len(boxes), 5, "three options in a neutral order, the helper's way to hold off, and Other")
        self.assertIn("dv-mqoth", boxes[-1][0])
        self.assertEqual(page.locator(f"{q} .dv-mqb .l").all_inner_texts(), ["Double doors", "Ledged and braced", "Panelled", "Hold / discuss first"])
        self.assertNotIn("Ledged and braced", page.inner_text(f"{q} .dv-mqlean"), "Claude's pick stays hidden until you choose")
        self.assertEqual(len({round(b[1]) for b in boxes}), 1, "one column")
        self.assertEqual([b[2] for b in boxes], sorted(b[2] for b in boxes), "in order, top to bottom")
        for part in ("Ledged and braced", "Simple and sturdy", "+ Cheapest", "− Can drop over time"):
            self.assertIn(part, page.text_content(f"{q} .dv-mqb[data-oi='1']"))
        for sel in (".dv-mpx", ".dv-mpd", ".dv-mpnx", ".dv-mpv", ".dv-mpw", f"{q} .dv-mqb"):
            b = page.locator(sel).first.bounding_box()
            self.assertGreaterEqual(min(b["width"], b["height"]), 36 - .5, sel)
        # 2 picks; it's saved on the Mac at once, and Claude's pick shows; Enter moves on to the next open decision
        page.keyboard.press("2")
        wait_js(page, f"document.querySelector(\"{q} .dv-mqb[data-oi='1']\").getAttribute('aria-pressed')==='true'", 3000)
        wait_js(page, f"document.querySelector(\"{q} .dv-mqlean\").textContent.includes('Same as yours')", 3000)
        for _ in range(100):
            if self.shed_answers():
                break
            time.sleep(.05)
        self.assertEqual(self.shed_answers(), [("door", "style", ["Ledged and braced"], False)])
        wait_js(page, "__dive.map().items.find(n=>n.ref==='door').chk>.95", 3000)   # answered: the node fills and ticks
        page.keyboard.press("Enter")
        wait_js(page, "__dive.map().panel==='windows'&&document.querySelector('.dv-mpn span').textContent==='Choose the glazing'", 3000)
        page.keyboard.press("1")
        for _ in range(100):
            if len(self.shed_answers()) == 2:
                break
            time.sleep(.05)
        self.assertEqual(self.shed_answers(), [("door", "style", ["Ledged and braced"], False), ("windows", "glass", ["Double"], False)])
        self.assertEqual(page.inner_text(".dv-sendb"), "Send (2)")
        self.assertEqual(self.group(page, "group:choose")["cnt"], "2/2")
        # no decision left: Next carries on through the other open items, best first, and pulses once the card is done
        wait_js(page, "document.querySelector('.dv-mpnx').textContent.startsWith('Next item ›')", 3000)
        self.assertIn("dv-go", page.get_attribute(".dv-mpnx", "class"))
        best = [r for r in page.evaluate("__dive.map().rank") if r not in ("door", "windows")][0]
        page.keyboard.press("Enter")
        wait_js(page, f"__dive.map().panel==={json.dumps(best)}", 3000)
        # Esc closes the card back to the whole map
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        mo = page.evaluate("__dive.stats().morphs")[-1]
        self.assertEqual((mo["kind"], mo["ref"]), ("close", best))
        self.assertTrue(page.locator("#dive").is_visible())
        # a reload keeps the answers: they live on the Mac, not in the page
        page.reload()
        self.wait_map(page)
        self.assertEqual(page.inner_text(".dv-sendb"), "Send (2)")
        self.assertEqual(sorted(page.evaluate("__dive.map().closed")), ["door", "windows"])
        # Send: one message, composed by the server, in the map's own chat
        page.click(".dv-sendb")
        page.wait_for_selector(".dv-qd:not([hidden])")
        page.click(".dv-qds")
        wait_js(page, "document.querySelector('.dv-qdm').textContent.startsWith('Sent 2 answers')", 5000)
        texts = []
        for f in os.listdir(os.path.join(self.data, "r")):
            if ".resp-" in f:
                with open(os.path.join(self.data, "r", f)) as fh:
                    r = json.load(fh)
                if "Garden shed" in r["text"]:
                    texts.append(r)
        self.assertEqual(len(texts), 1)
        self.assertEqual(texts[0]["session_id"], SID)
        self.assertEqual(texts[0]["text"], 'Decisions from the map "Garden shed" (2): 1. Pick a door — Door: Which door should the '
                                           'shed have? Answer: Ledged and braced 2. Pick the windows — Glazing: Single or double '
                                           'glazing? Answer: Double Act on these in order; anything needing my confirmation, ask.')
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-qd", state="hidden")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_radial_on_a_phone_sector_tap_bottom_sheet_and_large_text(self):
        init = f"localStorage.setItem('replies-dive-tune',{json.dumps(json.dumps(dict(text=1.4)))});"
        ctx, page = self.sized_page(f"/#map={SHED_NAME}", 390, 844, 3, init=init, has_touch=True)
        self.settle(page)
        m = self.check_ring(page)
        self.assertTrue(m["narrow"])
        self.check_toolbar(page)
        vw = page.evaluate("innerWidth")
        for sel in (".dv-hkgo", ".dv-hkt"):
            b = page.locator(sel).bounding_box()
            self.assertGreaterEqual(min(b["width"], b["height"]), 40 - .5, sel)
            self.assertLessEqual(b["x"] + b["width"], vw + .5, sel)
        # a tap inside the ring, in a group's sector, zooms into that group and its card comes up as a sheet
        g = self.group(page, "group:build")
        cx, cy, s = m["cam"]["cx"], m["cam"]["cy"], m["cam"]["s"]
        a = math.atan2(g["y"] - cy, g["x"] - cx)
        page.touchscreen.tap(cx + .72 * s * math.cos(a), cy + .72 * s * math.sin(a))
        wait_js(page, "__dive.map().group==='group:build'&&__dive.map().gcard", 3000)
        self.settle(page)
        sheet = page.locator(".dv-gc").bounding_box()
        self.assertAlmostEqual(sheet["y"] + sheet["height"], 844, delta=1)
        self.assertGreater(page.evaluate("__dive.map().cam.s"), s, "zoomed in")
        self.assertIn("0 / 3 closed", page.inner_text(".dv-gcr"))
        rows = page.locator(".dv-gcl button")
        self.assertEqual(rows.count(), 3)
        for i in range(3):
            self.assertGreaterEqual(rows.nth(i).bounding_box()["height"], 44 - .5)
        rows.nth(0).tap()                                  # an item from the sheet: its card replaces it
        wait_js(page, "__dive.map().panel==='frame'&&!__dive.map().gcard", 3000)
        self.settle(page)
        f = self.item(page, "frame")
        card = page.locator(".dv-mp").bounding_box()
        self.assertLess(f["y"], card["y"], "the item sits above the sheet")
        self.assertAlmostEqual(card["y"] + card["height"], 844, delta=1)
        # every control on the sheet is a 44 px target, and the large text wraps rather than spilling sideways
        page.keyboard.press("KeyO")
        self.settle(page)
        page.tap(".dv-hkgo")
        wait_js(page, "__dive.map().panel==='windows'", 3000)
        page.wait_for_selector(".dv-mp.dv-open .dv-mq")
        self.settle(page)
        for sel in (".dv-mpx", ".dv-mpv", ".dv-mpw", ".dv-mpd", ".dv-mpnx", ".dv-mq .dv-mqb", ".dv-mpu button", ".dv-hkgo", ".dv-hkt"):
            b = page.locator(sel).first.bounding_box()
            self.assertGreaterEqual(min(b["width"], b["height"]), 44 - .5, sel)
        self.assertEqual(page.evaluate("(e=>e.scrollWidth-e.clientWidth)(document.querySelector('.dv-mp'))"), 0, "nothing spills sideways")
        boxes = page.evaluate("""[...document.querySelectorAll(".dv-mq[data-qi='0'] .dv-mqb,.dv-mq[data-qi='0'] .dv-mqoth")].map(e=>{const r=e.getBoundingClientRect();return [r.x,r.right]})""")
        self.assertEqual(len(boxes), 4, "two options, the helper's way to hold off, and Other")
        self.assertTrue(all(b[1] <= vw + .5 for b in boxes))
        page.tap(".dv-mpx")
        page.wait_for_selector(".dv-mp", state="hidden")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_a_card_closed_before_it_wipes_in_never_appears(self):
        ctx, page = self.sized_page(f"/#map={SHED_NAME}", 1440, 900)
        self.settle(page)
        shown = lambda: page.evaluate("[!document.querySelector('.dv-mp').hidden,!document.querySelector('.dv-gc').hidden]")
        page.keyboard.press("ArrowRight")                 # the camera turns first; the card waits its turn ...
        page.keyboard.press("Escape")                     # ... and is closed before it comes
        page.wait_for_timeout(1500)
        self.assertEqual(shown(), [False, False])
        self.assertTrue(page.locator("#dive").is_visible())
        page.keyboard.press("ArrowRight")
        page.keyboard.press("BracketRight")               # a group straight after an item: only the group's card
        page.wait_for_timeout(1500)
        self.assertEqual(shown(), [False, True])
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-gc", state="hidden")
        for keys in (("Escape", "BracketRight"), ("BracketRight", "BracketRight"), ("Escape", "KeyO")):
            page.keyboard.press("ArrowRight")             # a card that is wiping out when a second close comes still ends hidden
            page.wait_for_selector(".dv-mp.dv-open")
            for k in keys:
                page.keyboard.press(k)
            page.wait_for_timeout(1200)
            self.assertFalse(shown()[0], keys)
            self.assertFalse(page.evaluate("__dive.map().card"), keys)
            page.keyboard.press("KeyO")
            page.wait_for_selector(".dv-gc", state="hidden")
        page.keyboard.press("ArrowRight")
        page.wait_for_selector(".dv-mp.dv-open")
        page.keyboard.press("ArrowRight")                 # switching cards, then leaving at once
        page.keyboard.press("Escape")
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        page.wait_for_timeout(1200)                       # no card timer fires into the closed map
        self.assertEqual(self.errors, [])
        page.evaluate(f"location.hash='#map={MAP_NAME}'")  # and none shows up in the next map
        self.wait_map(page)
        page.wait_for_timeout(800)
        self.assertEqual(shown(), [False, False])
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_a_card_wiping_out_never_acts_on_the_next_item(self):
        ctx, page = self.sized_page(f"/#map={MAP_NAME}", 1440, 900)
        self.settle(page)
        page.keyboard.press("KeyN")                       # a card with a question on it ...
        page.wait_for_selector(".dv-mp.dv-open .dv-mqb")
        page.wait_for_timeout(300)
        before = page.evaluate("[__dive.map().panel, __dive.map().done, __dive.map().queued]")
        page.keyboard.press("ArrowRight")                 # ... is wiping out on its way to the next item
        page.wait_for_selector(".dv-mp:not(.dv-open)")
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('.dv-mp')).pointerEvents"), "none")
        moved = page.evaluate("__dive.map().panel")
        self.assertNotEqual(moved, before[0])
        # a key press on a focused button still clicks it: the handlers must ignore the old card too
        page.evaluate("document.querySelector('.dv-mp .dv-mqb').click(); document.querySelector('.dv-mp .dv-mpd').click()")
        page.wait_for_selector(".dv-mp.dv-open")
        page.wait_for_timeout(600)
        m = page.evaluate("__dive.map()")
        self.assertEqual((m["panel"], m["done"], m["queued"]), (moved, before[1], before[2]), "the old card's clicks went nowhere")
        page.locator(".dv-mp .dv-mpd").click()            # the new card, once up, acts as usual
        wait_js(page, f"__dive.map().done.includes({json.dumps(moved)})", 3000)
        page.locator(".dv-mp .dv-mpd").click()            # and back, so the shared map is as the next test expects
        wait_js(page, f"!__dive.map().done.includes({json.dumps(moved)})", 3000)
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_group_titles_never_overlap_when_small_sectors_sit_side_by_side(self):
        name = "moving-house"
        # a made-up map whose first and last groups are small, so their sectors meet at the top of the ring
        sizes = (("Pack this week", 1), ("Book the van, then the cleaners", 7), ("Choose for us", 2),
                 ("Paperwork for the new place (last)", 5), ("Friends helping (they bring the tools)", 13),
                 ("Finished since the last update", 3))
        crowded = {"title": "Moving house", "updated": "2099-02-01T08:00:00Z", "chat": SID, "groups": [
            {"id": f"g{gi}", "title": t, "tone": ("go", "go", "decide", "wait", "info", "info")[gi],
             "items": [{"id": f"g{gi}i{k}", "title": f"Box number {gi}{k} for the kitchen"} for k in range(n)]}
            for gi, (t, n) in enumerate(sizes)]}
        path = os.path.join(self.data, "maps", name + ".json")
        with open(path, "w") as fh:
            json.dump(crowded, fh)
        self.addCleanup(os.remove, path)
        for w, h in ((1440, 900), (1024, 1031), (390, 844)):
            ctx, page = self.sized_page(f"/#map={name}", w, h)
            self.settle(page)
            gs = page.evaluate("__dive.map().groups")
            boxes = [(g["title"], g["box"]) for g in gs if g["box"]]
            self.assertEqual(len(boxes), len(sizes))
            if w >= 700:  # a phone-width crowded map has no layout where every title fits; there the clicks must still be right
                for g in gs:                                       # no title over another group's node and its ring
                    for o in gs:
                        b = g["box"]
                        gap = math.hypot(max(b["x0"] - o["x"], 0, o["x"] - b["x1"]), max(b["y0"] - o["y"], 0, o["y"] - b["y1"]))
                        self.assertTrue(o is g or gap >= 9.5, f"{g['title']!r} sits on the node of {o['title']!r} at {w}x{h}")
                for i, (ta, a) in enumerate(boxes):
                    for tb, b in boxes[i + 1:]:
                        ix = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
                        iy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
                        self.assertFalse(ix > 0 and iy > 0, f"{ta!r} and {tb!r} overlap at {w}x{h}: {a} {b}")
            for g in page.evaluate("__dive.map().groups"):     # a title near a neighbour's node never takes its click
                page.mouse.click(g["x"], g["y"])
                wait_js(page, f"__dive.map().group==={json.dumps(g['ref'])}", 3000)
                page.keyboard.press("KeyO")
                self.settle(page)
            self.assertEqual(self.errors, [])
            ctx.close()

    def test_on_a_phone_a_moved_title_never_lands_on_another(self):
        # a made-up map from a seeded word list: on a phone main lays its titles out with no overlap, and the
        # new places must not make one land on another (a title moved to a clear place, then a later one falling back onto it)
        words = ("pack label shelf garden paint kitchen boxes van keys plants tools rug lamp sofa books cleaners "
                 "landlord meter broadband post school doctor bins garage shed curtains desk fridge oven bikes").split()
        r = random.Random(1213)
        phrase = lambda lo, hi: " ".join(r.choice(words) for _ in range(r.randint(lo, hi))).capitalize()
        for i in range(55):
            groups = []
            for gi in range(r.randint(2, 7)):
                n = r.randint(1, 14)
                groups.append({"id": f"g{gi}", "title": phrase(1, 6), "tone": r.choice(("go", "decide", "wait", "info")),
                               "items": [{"id": f"g{gi}i{k}", "title": phrase(2, 6)} for k in range(n)]})
            title = phrase(1, 7)
        self.assertEqual(title, "Tools bins fridge")
        name = "seeded-phone"
        path = os.path.join(self.data, "maps", name + ".json")
        with open(path, "w") as fh:
            json.dump({"title": title, "updated": "2099-02-01T08:00:00Z", "chat": SID, "groups": groups}, fh)
        self.addCleanup(os.remove, path)
        for w, h in ((390, 844), (375, 667)):
            ctx, page = self.sized_page(f"/#map={name}", w, h)
            self.settle(page)
            gs = page.evaluate("__dive.map().groups")
            for i, g in enumerate(gs):
                for o in gs[i + 1:]:
                    a, b = g["box"], o["box"]
                    ix = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
                    iy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
                    self.assertFalse(ix > 0 and iy > 0, f"{g['title']!r} and {o['title']!r} overlap at {w}x{h}")
            self.assertEqual(self.errors, [])
            ctx.close()

    def test_radial_with_no_links_draws_no_edges(self):
        ctx, page = self.sized_page(f"/#map={BAKE_NAME}", 1440, 900)
        self.settle(page)
        m = self.check_ring(page)
        self.assertEqual(m["crit"], [])
        self.assertEqual(m["edges"], [])
        self.assertEqual(m["hook"]["n"], "price")
        page.keyboard.press("KeyN")
        self.assertEqual(page.evaluate("__dive.map().focus"), "price", "the only decision")
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_radial_reduced_motion_cross_fades(self):
        ctx, page = self.sized_page(f"/#map={SHED_NAME}", 1440, 900, 1, reduced_motion="reduce")
        self.assertTrue(page.evaluate("__dive.map().intro"), "no intro: the map is there at once")
        wait_js(page, "!__dive.map().moving", 600)
        page.keyboard.press("KeyN")
        page.wait_for_selector(".dv-mp.dv-open")
        mo = page.evaluate("__dive.stats().morphs")[-1]
        self.assertEqual((mo["kind"], mo["calm"]), ("open", True), "the card fades in; it doesn't wipe")
        self.assertEqual(page.evaluate("getComputedStyle(document.querySelector('.dv-mp')).clipPath"), "none")
        wait_js(page, "!__dive.map().moving", 600)   # the camera jumps; it doesn't glide
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        self.assertTrue(page.evaluate("__dive.stats().morphs")[-1]["calm"])
        self.assertEqual(self.errors, [])
        ctx.close()

    def test_closed_out_shows_in_the_maps_list_and_on_each_group(self):
        """Closed out: ticked, every question answered (queued or sent), or a finished badge; never by a look."""
        listed = lambda: next(m for m in json.loads(urllib.request.urlopen(self.base + "/api/maps").read())["maps"] if m["name"] == MIX_NAME)
        self.assertEqual((listed()["closed"], listed()["items"]), (3, 6), "read from the map file and its saved ticks and answers, before it's opened")
        ctx, page = self.map_page(f"/#map={MIX_NAME}")
        self.settle(page)
        m = page.evaluate("__dive.map()")
        self.assertEqual(sorted(m["closed"]), ["a", "b", "c"])
        self.assertIn("3 of 6 closed", page.text_content(".dv-hkc"))
        # each group reads its own closed / total, as a ring round its node and a count after its title
        ship, pick = self.group(page, "group:ship"), self.group(page, "group:pick")
        self.assertEqual((ship["closed"], ship["total"], ship["cnt"]), (3, 5, "3/5"))
        self.assertAlmostEqual(ship["fr"], .6, delta=.01)
        self.assertEqual((pick["cnt"], pick["fr"]), ("0/1", 0))
        for r in ("a", "b", "c"):
            self.assertGreater(self.item(page, r)["chk"], .95, f"{r} filled and ticked")
        self.assertEqual(self.item(page, "d")["chk"], 0)
        self.assertAlmostEqual(self.item(page, "d")["ans"], .5, delta=.01, msg="half its questions answered")
        self.click_ref(page, "group:ship")
        wait_js(page, "__dive.map().gcard", 3000)
        self.assertIn("3 / 5 closed", page.inner_text(".dv-gcr"))
        # answering the last open question on an item closes it: the counts follow, on the map and in the list
        page.click(".dv-gcl button[data-ref='d']")
        page.wait_for_selector(".dv-mp.dv-open .dv-mq[data-qi='1']")
        self.assertEqual(page.inner_text(".dv-mpd"), "Mark done")
        page.click(".dv-mq[data-qi='1'] .dv-mqb[data-oi='1']")
        wait_js(page, "__dive.map().closed.includes('d')", 3000)
        self.assertIn("4 of 6 closed", page.text_content(".dv-hkc"))
        self.assertEqual(page.inner_text(".dv-mpd"), "✓ Closed: answered")
        self.assertTrue(page.locator(".dv-mpd").is_disabled())
        wait_js(page, "__dive.map().groups.find(g=>g.ref==='group:ship').fr>.79", 3000)
        self.assertEqual(self.group(page, "group:ship")["cnt"], "4/5")
        self.assertEqual(self.node(page, "e")["st"], "ready", "closing it freed what waited on it")
        page.keyboard.press("Escape")
        page.wait_for_selector(".dv-mp", state="hidden")
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertEqual(listed()["closed"], 4)
        self.assertEqual(self.errors, [])
        ctx.close()

    # ---- helpers ----
    def watch_tabs(self, ctx):
        """The tabs the page opens from now on, each with its errors collected."""
        tabs = []

        def on(p):
            p.on("pageerror", lambda e: self.errors.append(str(e)))
            tabs.append(p)
        ctx.on("page", on)
        return tabs

    def tab(self, page, tabs, n, tries=100):
        """The n-th tab opened, once its map is up. Waits on `page`, so Playwright's events keep flowing."""
        for _ in range(tries):
            if len(tabs) >= n:
                break
            page.wait_for_timeout(50)
        self.assertGreaterEqual(len(tabs), n, "the map opens in a new tab")
        t = tabs[n - 1]
        t.wait_for_url(re.compile(r"#map="), timeout=20000)   # Make map's tab opens blank and goes to the map when it's made
        t.wait_for_load_state()
        self.wait_map(t)
        return t

    def drag(self, page):
        page.mouse.move(640, 330)
        page.mouse.down()
        page.mouse.move(520, 290, steps=6)
        page.mouse.up()

    def click_card(self, page, node):
        """Click the middle of the part of a card that is on screen (a neighbour can be half off it)."""
        r = page.evaluate(f"__dive.rect({json.dumps(node['id'])})")
        box = page.locator(".dv-cv").bounding_box()
        x0, x1 = max(r["x"], box["x"] + 8), min(r["x"] + r["w"], box["x"] + box["width"] - 8)
        y0, y1 = max(r["y"], box["y"] + 90), min(r["y"] + r["h"], box["y"] + box["height"] - 140)
        self.assertGreater(x1 - x0, 20, f"the card should be in view: {r}")
        self.assertGreater(y1 - y0, 20, f"the card should be in view: {r}")
        page.mouse.click((x0 + x1) / 2, (y0 + y1) / 2)

    def wait_on(self, page, node):
        """The step or click landed: focus on the card and the voice at its moment."""
        wait_js(page, f"__dive.stats().focus==={json.dumps(node['id'])}", 3000)
        page.wait_for_timeout(150)
        t = page.evaluate("__dive.stats().t")
        self.assertGreaterEqual(t, node["t"] - SEEK_TOLERANCE_S, node)
        self.assertLessEqual(t, node["t"] + SEEK_TOLERANCE_S + .15, node)

    def software(self, st):
        return bool(SOFTWARE.search(st.get("gpu") or "")) or not st.get("gpu")

    def steady(self, st):
        """Frame intervals once warmed up."""
        first = st["frameAt"][0] if st["frameAt"] else 0
        return [d for d, at in zip(st["intervals"], st["frameAt"]) if at > first + WARMUP_MS]

    def unrenderable(self, st):
        return self.software(st) and pct(self.steady(st), .5) > SW_UNRENDERABLE_P50_MS

    def check_frames(self, st, floor_ok=True):
        iv = self.steady(st)
        self.assertGreater(len(iv), 60, "enough frames to judge")
        p50, p95, p99, mx = pct(iv, .5), pct(iv, .95), pct(iv, .99), max(iv)
        if self.software(st) and st["q"] < 1 and st["dpr"] <= 1 and floor_ok:
            # stepped down as far as it goes (1 pixel per CSS px keeps text sharp): hold 24 fps, not 60
            print(f"  software renderer at its lowest resolution: 24 fps enforced, not 60", file=sys.stderr)
            self.assertLessEqual(p95, SW_FLOORED_P95_MS, f"p95={p95:.1f}")
            self.assertLessEqual(mx, SW_MAX_MS)
        elif self.software(st):
            # against 60 fps: a 120 Hz display shows 8.3 ms frames, and a 16.7 ms one there is still smooth
            self.assertLessEqual(p95 / max(p50, FRAME_MS), SW_P95_OVER_P50, f"uneven pacing p50={p50:.1f} p95={p95:.1f}")
            self.assertLessEqual(mx, SW_MAX_MS)
            self.assertLessEqual(worst_window_drop(iv), SW_WORST_WINDOW_DROP)
        else:
            self.assertLessEqual(p95, GPU_P95_MS)
            self.assertLessEqual(p99, GPU_P99_MS)
            self.assertLessEqual(mx, GPU_MAX_MS)
            self.assertLessEqual(worst_window_drop(iv), GPU_WORST_WINDOW_DROP)

    def check_photosensitive(self, luma):
        """The page's per-pixel flash tracker, read as cells 1/48 of the width (see flash_rate)."""
        import base64
        raw = base64.b64decode(luma["b64"])
        frames, off = [], 0
        for t, w, h in luma["frames"]:
            frames.append((t, w, h, raw[off:off + 2 * w * h]))
            off += 2 * w * h
        self.assertGreater(len(frames), 300, "the probe should see the run (it samples at 30 Hz)")
        worst, where, segs, screen = flash_rate(frames)
        print(f"  photosensitive: worst 10-degree field {worst} flashes/s ({where or 'none'}); "
              f"{len(frames)} frames (sliders at their brightest)")
        self.assertLessEqual(worst, MAX_FLASHES_PER_S, f"more than 3 flashes a second: {where}")

    def check_input(self, st):
        lat = st["inputLat"]
        self.assertTrue(lat, "inputs should be measured")
        if self.software(st):
            self.assertLessEqual(pct(lat, .95), INPUT_SW_FRAMES * max(FRAME_MS, pct(self.steady(st), .5)))
        else:
            self.assertLessEqual(pct(lat, .95), INPUT_P95_MS)

    def check_caption(self, page):
        m = page.evaluate("""(()=>{const c=document.querySelector('.dv-cap'),cs=getComputedStyle(c),n=c.querySelector('.n');
          const x=document.createElement('canvas').getContext('2d');x.font=cs.fontWeight+' '+cs.fontSize+' '+cs.fontFamily;
          const stage=document.querySelector('.dv-stage').getBoundingClientRect();
          return {cap:x.measureText('H').actualBoundingBoxAscent,h:Math.min(stage.width,stage.height),bg:cs.backgroundColor,
                  text:cs.color,lit:getComputedStyle(n).color}})()""")
        self.assertGreaterEqual(m["cap"] / m["h"], CAPTION_MIN_CAP_HEIGHT)
        bg = rgba(m["bg"])
        worst = [bg[i] * bg[3] + 255 * (1 - bg[3]) for i in range(3)]  # the plate over the brightest scene
        self.assertGreaterEqual(contrast(rgba(m["lit"])[:3], worst), CAPTION_LIT_CONTRAST)
        self.assertGreaterEqual(contrast(rgba(m["text"])[:3], worst), CAPTION_TEXT_CONTRAST)

    def report(self, st):
        iv = self.steady(st)
        print(f"\n  gpu={st.get('gpu')!r} dpr={st['dpr']:.2f} (scale {st.get('q', 1):.2f}) draws={st['draws']} card rasters={st['rasters']}\n"
              f"  frames p50={pct(iv, .5):.1f} p95={pct(iv, .95):.1f} p99={pct(iv, .99):.1f} max={max(iv):.1f} ms "
              f"worst-1s-drop={worst_window_drop(iv):.1%}\n"
              f"  input p95={pct(st['inputLat'], .95):.1f} ms  captions {min(st['capLag']):.0f}..{max(st['capLag']):.0f} ms  "
              f"seeks={len(st['seeks'])}", file=sys.stderr)


@unittest.skipIf(sync_playwright is None, "Playwright not installed")
class BrainEndToEnd(unittest.TestCase):
    """The brain, on a phone: the ring of chats from #brain, a chat chosen and its card, its map opened in place
    and ‹ Up back, its history, a chat with no map yet made on open, and the old links. Its own server and home,
    so its chats stay out of the dive's Next chat list. Every chat and map here is made up."""
    settle, check_frames, steady, software, unrenderable, check_input = (DiveEndToEnd.settle, DiveEndToEnd.check_frames,
        DiveEndToEnd.steady, DiveEndToEnd.software, DiveEndToEnd.unrenderable, DiveEndToEnd.check_input)
    wait_map, item = DiveEndToEnd.wait_map, DiveEndToEnd.item

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="brain-e2e-")
        home, data = os.path.join(cls.tmp, "home"), os.path.join(cls.tmp, "data")
        os.makedirs(os.path.join(data, "r"))
        brain_fixture(home, data, os.getpid())
        cls.data = data
        fake = os.path.join(cls.tmp, "bin")   # Make its map: the stand-in claude answers a made-up map after a second
        os.makedirs(fake)
        made = os.path.join(cls.tmp, "made-map.json")
        with open(made, "w") as fh:
            json.dump(MADE_MAP, fh)
        for tool, script in (("tmux", "exit 1\n"),
                             ("claude", f'for a in "$@"; do if [ "$a" = "-p" ]; then cat >/dev/null; sleep 1; cat "{made}"; exit 0; fi; done\nexit 1\n')):
            with open(os.path.join(fake, tool), "w") as fh:
                fh.write("#!/bin/sh\n" + script)
            os.chmod(os.path.join(fake, tool), 0o755)
        cls.port = free_pair()
        env = dict(os.environ, HOME=home, REPLIES_HOME=data, REPLIES_REQUIRE_KEY="0", REPLIES_NEXT_MODEL="0", REPLIES_CARD_FILL="0",
                   PATH=fake + os.pathsep + os.environ.get("PATH", ""))
        cls.log = open(os.path.join(cls.tmp, "server.log"), "w")
        cls.proc = subprocess.Popen([sys.executable, "-I", SERVER, str(cls.port)], env=env, stdout=cls.log, stderr=cls.log)
        cls.base = f"http://127.0.0.1:{cls.port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(cls.base + "/api/style", timeout=1).read()
                break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("server didn't start")
        cls.pw = sync_playwright().start()
        args = ["--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]
        if os.environ.get("REPLIES_E2E_GL"):
            args.append("--use-angle=" + os.environ["REPLIES_E2E_GL"])
        cls.browser = cls.pw.chromium.launch(args=args, channel=os.environ.get("REPLIES_E2E_CHANNEL") or None)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()
        cls.proc.terminate()
        cls.proc.wait(5)
        cls.log.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def phone(self, url):
        """A phone (390x844 at 3x, touch), throttled like a slow runner when asked, on `url`."""
        ctx = self.browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=3, has_touch=True)
        ctx.add_init_script("window.__lt=[];try{new PerformanceObserver(l=>{for(const e of l.getEntries())__lt.push([e.startTime,e.duration])})"
                            ".observe({type:'longtask',buffered:true})}catch(_){}")
        page = ctx.new_page()
        slow = float(os.environ.get("REPLIES_E2E_CPU_SLOWDOWN") or 0)
        if slow > 1:
            ctx.new_cdp_session(page).send("Emulation.setCPUThrottlingRate", {"rate": slow})
        self.errors, self.marks, self.load = [], [], []
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.goto(self.base + url)
        self.wait_map(page)
        self.addCleanup(ctx.close)
        return page

    def brain(self, page):
        return page.evaluate("__dive.brain()")

    def mark(self, page, what):
        """A step, on the frames' clock (ms since the view opened), to say where a bad second landed."""
        self.marks.append((page.evaluate("performance.now()-__dive.stats().launchAt"), what, page.evaluate("__dive.stats().inputLat.length")))
        self.load.append(round(os.getloadavg()[0], 1))

    def where(self, page, st):
        """The worst second of frames, the steps it overlaps, the slowest inputs and the long tasks in it."""
        iv, at = self.steady(st), [t for t in st["frameAt"] if t > (st["frameAt"][0] if st["frameAt"] else 0) + WARMUP_MS]
        drop, t0, t1 = worst_window_at(iv, at)
        steps = [w for i, (t, w, _) in enumerate(self.marks) if t <= t1 and (i + 1 == len(self.marks) or self.marks[i + 1][0] >= t0)]
        launch = page.evaluate("performance.timeOrigin+__dive.stats().launchAt-performance.timeOrigin")
        lt = [(round(a - launch), round(d)) for a, d in page.evaluate("window.__lt||[]")]
        print(f"  worst second {t0:.0f}..{t1:.0f} ms dropped {drop:.0%} during {steps}; "
              f"long tasks there {[x for x in lt if t0 - 200 <= x[0] <= t1]} (of {len(lt)}: {sorted(lt, key=lambda x: -x[1])[:3]}); slowest inputs {[round(x) for x in sorted(st['inputLat'])[-4:]]}; long frames there "
              f"{[(round(t), round(d)) for d, t in zip(iv, at) if t0 < t <= t1 and d > 2 * FRAME_MS]}; steps at {[(round(t), w) for t, w, _ in self.marks]}", file=sys.stderr)
        first = st["frameAt"][0] if st["frameAt"] else 0
        win = [(d, dr) for d, t, dr in zip(st["intervals"], st["frameAt"], st.get("frameDrew") or []) if t > first + WARMUP_MS and t0 < t <= t1]
        # a long frame in which the map drew nothing is the machine (or the page's DOM), not the canvas
        print(f"  that second: {len(win)} frames, the map drew in {sum(dr for _, dr in win)}, long ones that drew "
              f"{sum(1 for d, dr in win if d > 2 * FRAME_MS and dr)} of {sum(1 for d, _ in win if d > 2 * FRAME_MS)}; "
              f"load average at each step {self.load}", file=sys.stderr)
        lat, cut = st["inputLat"], [k for _, _, k in self.marks] + [len(st["inputLat"])]
        print(f"  inputs by step: {[(w, [round(x) for x in lat[cut[i]:cut[i + 1]]]) for i, (_, w, _) in enumerate(self.marks)]}", file=sys.stderr)

    def tap_chat(self, page, key):
        r = page.evaluate(f"__dive.rect({json.dumps(key)})")
        self.assertIsNotNone(r, key)
        page.touchscreen.tap(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        wait_js(page, f"__dive.map().focus==={json.dumps(key)}&&__dive.map().gcard", 4000)

    def big(self, page, sel):
        b = page.locator(sel).first.bounding_box()
        self.assertIsNotNone(b, sel)
        self.assertGreaterEqual(min(b["width"], b["height"]), 44 - .5, sel)

    def test_ring_to_a_chat_and_up_again_on_a_phone(self):
        # what the ring costs on first load: the summary only, never a chat's map
        req = urllib.request.Request(self.base + "/api/brain", headers={"Accept-Encoding": "gzip"})
        with urllib.request.urlopen(req) as r:
            gz, tag = len(r.read()), r.headers["ETag"]
        print(f"\n  brain: /api/brain {gz} bytes gzipped for {len(BRAIN)} chats", file=sys.stderr)
        page = self.phone("/#brain")
        maps = []
        page.on("request", lambda q: maps.append(q.url) if "/api/map?" in q.url else None)
        wait_js(page, "__dive.brain().on&&__dive.brain().rows.length>0", 8000)
        self.settle(page)
        rows = {r["key"]: r for r in self.brain(page)["rows"]}
        # running chats, the closed one still waiting on a decision, and the one that settled an hour ago (faded)
        self.assertEqual(set(rows), set(BRAIN))
        self.assertEqual((rows["b1b1b1b1"]["need"], rows["b2b2b2b2"]["busy"], rows["b3b3b3b3"]["need"]), (2, True, 1))
        self.assertTrue(rows["b5b5b5b5"]["settled"])
        self.assertFalse(rows["b4b4b4b4"]["made"])
        self.assertIn("b2b2b2b2", rows["b1b1b1b1"]["shared"], "the same PR links Porch and Pond")
        self.assertIn("b1b1b1b1", rows["b3b3b3b3"]["shared"], "and an issue in its repo links Porch and Gate")
        m = page.evaluate("__dive.map()")
        self.assertEqual(m["groups"], [], "the top level is a plain ring, no sectors")
        self.assertEqual(page.text_content(".dv-hkc"), "2 need you · 1 working · 5 chats")
        self.assertEqual(maps, [], "the ring loads no chat's map")
        self.assertTrue(self.brain(page)["tag"])

        self.mark(page, "choose a chat")
        # a tap chooses a chat: its card, Open first, and the chats it shares work with; its map is fetched ahead
        self.tap_chat(page, "b1b1b1b1")
        self.settle(page)
        self.assertIn("Porch lights", page.inner_text(".dv-gc"))
        self.assertIn("shares PR acme/porch#12", page.inner_text(".dv-gcl"))
        for sel in (".dv-gcl .dv-bo", ".dv-gcl button[data-ref]", ".dv-gcl button[data-bh]"):
            self.big(page, sel)
        wait_js(page, "__dive.brain().cached.includes('chat-b1b1b1b1')", 4000)
        self.assertTrue(all("peek=1" in u for u in maps), maps)
        sheet = page.locator(".dv-gc").bounding_box()
        self.assertAlmostEqual(sheet["y"] + sheet["height"], 844, delta=1)

        # Open: the chat's own map, in sectors by state, in place, with ‹ Up
        self.mark(page, "open its map")
        page.tap(".dv-gcl .dv-bo")
        wait_js(page, "!__dive.brain().on&&__dive.map().name==='chat-b1b1b1b1'", 5000)
        self.settle(page)
        b = self.brain(page)
        self.assertEqual((b["up"], b["from"]), ("brain", "b1b1b1b1"))
        self.assertIn("map=chat-b1b1b1b1", page.evaluate("location.hash"))
        self.assertIn("brain", page.evaluate("location.hash"))
        self.assertEqual({g["ref"] for g in page.evaluate("__dive.map().groups")}, {"group:d", "group:g", "group:i"})
        b = page.locator(".dv-upb").bounding_box()   # in the toolbar, whose buttons are all 40 px (check_toolbar)
        self.assertGreaterEqual(min(b["width"], b["height"]), 40 - .5)
        # History: its earlier map, opened in place; Up goes back to the chat's map, then to the ring
        wait_js(page, "__dive.brain().histBtn", 4000)
        self.big(page, ".dv-hkh")
        self.mark(page, "history")
        page.tap(".dv-hkh")
        wait_js(page, "__dive.brain().history", 3000)
        self.big(page, ".dv-bhp button[data-bh]")
        page.tap(".dv-bhp button[data-bh]")
        wait_js(page, f"__dive.map().name==={json.dumps(BRAIN_HISTORY)}", 5000)
        self.assertEqual(self.brain(page)["up"], "chat-b1b1b1b1")
        self.settle(page)
        self.mark(page, "up to the chat")
        page.tap(".dv-upb")
        wait_js(page, "__dive.map().name==='chat-b1b1b1b1'", 5000)
        self.settle(page)
        self.mark(page, "up to the ring")
        page.tap(".dv-upb")
        wait_js(page, "__dive.brain().on&&__dive.map().focus==='b1b1b1b1'", 5000)
        self.settle(page)
        self.assertNotIn("map=", page.evaluate("location.hash"))
        # a drag on the ring (above its card's sheet) still moves the camera
        cam0 = page.evaluate("__dive.stats().cam")
        self.mark(page, "drag")
        page.mouse.move(320, 170)
        page.mouse.down()
        page.mouse.move(240, 130, steps=6)
        page.mouse.up()
        page.wait_for_timeout(150)
        self.assertNotEqual(cam0, page.evaluate("__dive.stats().cam"))

        # a chat with no map yet: Open makes it from the whole chat first, then shows it
        self.mark(page, "overview, choose a chat with no map")
        page.keyboard.press("KeyO")
        self.settle(page)
        self.tap_chat(page, "b4b4b4b4")
        self.assertIn("Make its map", page.inner_text(".dv-gcl .dv-bo"))
        self.mark(page, "make its map")
        page.tap(".dv-gcl .dv-bo")
        wait_js(page, "__dive.brain().making.includes('b4b4b4b4')", 3000)
        self.assertIn("Making its map", page.inner_text(".dv-gcl .dv-bo"))
        wait_js(page, "!__dive.brain().on&&__dive.map().name==='chat-b4b4b4b4'", 20000)
        self.mark(page, "made: its map")
        self.settle(page)

        st = page.evaluate("__dive.stats()")
        iv = self.steady(st)
        print(f"  brain on a phone: dpr={st['dpr']:.2f} (scale {st['q']:.2f}) draws={st['draws']} frames p50={pct(iv, .5):.1f} "
              f"p95={pct(iv, .95):.1f} max={max(iv):.1f} ms input p95={pct(st['inputLat'], .95):.1f} ms", file=sys.stderr)
        self.where(page, st)
        if self.unrenderable(st) and not os.environ.get("REPLIES_E2E_STRICT"):
            print("  software renderer under 30 fps: frame timing reported, not enforced", file=sys.stderr)
        else:
            self.check_frames(st, floor_ok=False)  # a phone is held to 60 fps even at its lowest resolution
            self.check_input(st)
        self.assertEqual(self.errors, [])

    def test_a_chat_opened_from_the_ring_asks_only_what_you_decide(self):
        """A chat's map opened from the ring is the same map as anywhere: a "Needs you" card keeps Claude's pick
        hidden until you choose, and the AI's own work has Stop, not a card to approve."""
        page = self.phone("/#brain")
        wait_js(page, "__dive.brain().on&&__dive.brain().rows.length>0", 8000)
        self.settle(page)
        self.tap_chat(page, "b1b1b1b1")
        self.settle(page)
        self.assertTrue(page.is_hidden(".dv-prop"), "nothing over the ring")
        page.tap(".dv-gcl .dv-bo")
        wait_js(page, "!__dive.brain().on&&__dive.map().name==='chat-b1b1b1b1'", 5000)
        self.settle(page)
        self.assertEqual([g["title"] for g in page.evaluate("__dive.map().groups")], ["Needs you", "AI doing", "Done, for reference"])

        def open_item(ref):
            page.keyboard.press("KeyO")
            self.settle(page)
            r = page.evaluate(f"__dive.rect({json.dumps(ref)})")
            self.assertIsNotNone(r, ref)
            page.touchscreen.tap(r["x"] + r["w"] / 2, r["y"] + r["h"] / 2)
        open_item("bulb")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mq")
        self.assertTrue(page.is_hidden(".dv-mctl"), "a decision of yours has no Stop")
        self.assertEqual(page.locator(".dv-mq .dv-mqb .l").all_inner_texts()[:2], ["Cool", "Warm"], "a neutral order, never the lean first")
        lean = page.inner_text(".dv-mq .dv-mqlean")
        self.assertIn("shows once you choose", lean)
        self.assertNotIn("Warm", lean, "Claude's pick stays hidden until you choose")
        page.tap(".dv-mq .dv-mqb >> nth=0")
        wait_js(page, "document.querySelector('.dv-mq .dv-mqlean').textContent.includes('Claude’s pick: Warm')", 3000)
        page.keyboard.press("Escape")
        open_item("wire")
        page.wait_for_selector(".dv-mp:not([hidden]) .dv-mctl:not([hidden])")
        self.assertEqual(page.inner_text(".dv-mctlb"), "Stop")
        self.assertEqual(page.locator(".dv-mp .dv-mclose").count(), 0, "no close-out card on the AI's own work")
        self.assertEqual(page.locator(".dv-mp .dv-mq").count(), 0)
        self.big(page, ".dv-mctlb")
        self.assertTrue(page.is_hidden(".dv-prop"))
        self.assertEqual(self.errors, [])

    def test_old_and_new_links_open_where_they_point(self):
        # #brain&map=: that map, with ‹ Up to the ring
        page = self.phone("/#brain&map=chat-b2b2b2b2")
        wait_js(page, "__dive.map().name==='chat-b2b2b2b2'", 5000)
        self.assertEqual(self.brain(page)["up"], "brain")
        self.settle(page)
        page.keyboard.press("KeyU")
        wait_js(page, "__dive.brain().on&&__dive.map().focus==='b2b2b2b2'", 8000)
        # an old #map= link: just the map, as before, with no Up
        page = self.phone("/#map=chat-b3b3b3b3")
        wait_js(page, "__dive.map().name==='chat-b3b3b3b3'", 5000)
        self.assertEqual(self.brain(page)["up"], "")
        self.assertFalse(page.locator(".dv-upb").is_visible())
        self.assertFalse(page.locator(".dv-hkh").is_visible(), "no History outside the brain")
        # and Esc on the ring leaves it, the link with it
        page = self.phone("/#brain")
        wait_js(page, "__dive.brain().on", 8000)
        page.keyboard.press("Escape")
        page.wait_for_selector("#dive", state="hidden")
        self.assertNotIn("brain", page.evaluate("location.hash"))
        self.assertEqual(self.errors, [])


def st_cur(st, nodes):
    """Index of the point the voice is on, from the clock."""
    cur = 0
    for i, n in enumerate(nodes):
        if n["t"] is not None and n["kind"] not in ("root",) and n["t"] <= st["t"] + .05:
            cur = i
    return cur


if __name__ == "__main__":
    unittest.main()
