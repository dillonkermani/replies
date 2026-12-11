---
name: play-latest
description: >-
  Play THIS chat's newest spoken reply on the replies page: the page already showing on a screen
  opens the chat and plays it; with no page showing, it opens on the chat and plays there. Starts
  the local server only if nothing is listening, never restarts it. Use when asked for
  /replies:play-latest, to play the latest reply, or to hear the last answer out loud.
---

# play-latest

One job: this chat's newest spoken reply starts playing on the replies page.

1. Run this, exactly once (the paths are filled in for you):

```bash
# Ask the replies page to play this chat's newest spoken reply, opening the page if none is showing
REPLIES_PLUGIN_DATA="${CLAUDE_PLUGIN_DATA}" python3 -I "${CLAUDE_PLUGIN_ROOT}/scripts/doctor.py" play "$(printf '%s' "${CLAUDE_CODE_SESSION_ID:-}" | cut -c1-8)"
```

It prints `{"ok", "state", "title", "opened", "local"}` (or `{"ok": false, "error"}`).

2. Reply in one line, by `state`:
   - `playing`: "Playing “<title>”." Add "on the page I just opened" if `opened` is true.
   - `queued`: "“<title>” is still being voiced; it plays as soon as it's ready." If `opened` is true,
     add that the browser may hold the sound on a page nobody has clicked, so a click on its play
     button starts it, and give the `local` link.
   - `blocked`: the browser held the sound because nobody has clicked that page yet. Say so, and
     give the `local` link: one click on its play button starts it. The page that took it may be
     the phone, so say it's on whichever page is showing the chat.
   - `failed`: the page took it but the clip wouldn't load. Give the `local` link.
   - `claimed`: a page took it and is still loading the clip; say it should start in a moment.
   - `waiting` or `expired`: no page took it. Give the `local` link and suggest opening it.
   - `gone`: a newer play request replaced it, or the page server stopped answering. Say so and
     suggest running it again.
   - `error`: say what it says. No spoken reply yet means the chat's replies were all short (about
     60 spoken words or more get audio). With voice switched off on the page, the newest reply is
     voiced on this request, so the result is usually `queued` and it plays once ready.

The page that plays it is the first one showing on a screen, which may be the phone if it's open
and unlocked. Hidden tabs never take it. Never kill or restart a running server from this skill.
