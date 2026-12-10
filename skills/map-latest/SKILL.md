---
name: map-latest
description: >-
  Make a map of THIS chat from its whole history (what's done, what's in flight, plans and open
  decisions) and open it in the browser, with the phone (tailnet) link. Run again, it refreshes the
  same map and keeps its ticks and answers. Starts the local server only if nothing is listening,
  never restarts it. Use when asked for /replies:map-latest, to map this chat, or to see where this
  chat stands as a map.
---

# map-latest

One job: this chat's map is made (or brought up to date) from the whole chat, and open in the browser.

1. Run this, exactly once, with a Bash timeout of 300000 ms: the map takes up to three minutes (the
   paths are filled in for you):

```bash
# Make or refresh this chat's map from its whole history, then open it in the browser
REPLIES_PLUGIN_DATA="${CLAUDE_PLUGIN_DATA}" python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/doctor.py" map "${CLAUDE_CODE_SESSION_ID:-}"
```

It prints `{"ok": true, "name", "items", "local", "phone"}` and opens `local` in the browser, or
`{"ok": false, "error"}`.

2. Reply in a few lines:
   - `ok`: "Map of this chat (<items> items) is open." Then the local link on its own line, and the
     phone link on the next if there is one. No phone link: say "Run /replies-setup to connect your
     phone."
   - not `ok`: say what `error` says, in one line. "No messages to map yet" means the chat is empty
     so far; "already being made" means an earlier run (or an automatic refresh) is still going, so
     try again in a minute.

The map is this chat's one map, the same one its new replies keep up to date when it has one: a
second run refreshes it, keeping each item's ticks and answers. Decisions sent from the map are typed
back into this chat. The model reads the chat's messages and one-line notes of its tool calls, never
tool output, thinking or subagents, and makes one headless Claude call with the plugin's `model`.

The links end in `#k=<key>`: they are for the user's own browser and phone. Never post one in a PR,
issue, Slack or any shared place.

Never kill or restart a running server from this skill. If it says the page is an older version,
the running server moves to the installed one by itself; wait a minute and run it again.
