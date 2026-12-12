# replies

**Spoken replies for Claude Code.** Every longer reply from Claude becomes a short audio clip on
a private web page on your Mac. Questions Claude asks show up as cards you can answer with a tap.
Answer by typing or talking, from your Mac or your phone.

![The replies page: a question card with two decisions, then spoken replies from three projects](docs/hero.png)

- **Listen instead of read:** each reply is rewritten as a 30 to 90 second spoken summary, voiced on your Mac.
- **Answer from anywhere:** tap an option on a question card, type, or tap the mic and talk. Your answer is typed into the chat for you.
- **Decide for yourself:** every question card leads with the question, links the evidence it cites, and lays out each option's trade-offs (when to pick it, pros, cons) as the source gives them, with none made up. Claude's lean comes last, after all the options.
- **Phone access** over your own [Tailscale](https://tailscale.com) network. Nothing is put on the public internet.
- **A to-do list** above the feed that Claude can keep up to date from your chats. A long list scrolls inside its card, so the replies still show on the first screen.
- **Dive:** hold a reply's play button until it locks, then let go. The reply opens full screen as a map you can put on a projector: its points in the order they're spoken, then its open to-dos and questions with their options branching off. The voice walks the map, and you can step, jump, explore and decide on it.

## Install

You need a Mac with [Claude Code](https://claude.com/claude-code). In a terminal:

```sh
claude plugin install replies --marketplace dillonkermani/replies
```

Then restart Claude Code and run `/replies-setup`. It checks your Mac, asks before installing
anything (ffmpeg, whisper.cpp, tmux), connects your phone, and ends with a spoken test reply.
After that, `/replies` opens the page on the chat you're in.
`/replies:play-latest` plays the chat's newest spoken reply on the page you have open (or opens
the page on that chat and plays it there).
`/replies:map-latest` makes a map of the chat you're in from its whole history (what's done, what's
in flight, plans and open decisions) and opens it; run it again to bring the same map up to date.

**Get updates automatically:** run `/plugin`, open **Marketplaces**, pick **replies** and choose
**Enable auto-update**. A running page switches to a new version by itself.

## Phone

`/replies-setup` walks you through it. In short: install Tailscale on the Mac and the phone,
signed in to the same account; turn on **MagicDNS** and **HTTPS Certificates** in the
[Tailscale admin](https://login.tailscale.com/admin/dns); then open the phone link the setup
prints. On an iPhone, turn off iCloud **Private Relay**, or the link won't open.

To reply from the page, the chat has to run inside tmux: `tmux new -s claude claude`. A message
waits until Claude's prompt is empty, and closes an open question only when it answers that question.

<p>
  <img src="docs/phone.png" alt="The page on a phone, in dark mode" width="300">
  <img src="docs/todo.png" alt="The to-do list in dark mode, with an item in progress and done items folded" width="520">
</p>

## Dive

Hold any reply's play button: it shakes harder as it charges, ticks at each quarter, and locks
after half a second. Let go and the reply opens full screen (sideways on a phone). A quick tap
still just plays it.

The reply becomes a map. The reply's summary comes first, then each point the voice makes (a key
number, a flow, a before-and-after, some code) as a card in the order it's spoken. After that come
the open to-dos and questions, each with its options branching off it.

- **Follow the voice.** The map glides to each card as the voice reaches it, and the cards still
  ahead wait at half strength. Space pauses.
- **Step and jump.** ← and → (or Page Up and Page Down, so a presentation clicker works) move between
  cards, and the voice jumps with you. Click or tap a card, or a mark on the timeline at the bottom,
  to jump there.
- **Explore.** Drag to look around, and scroll or pinch to zoom. Follow lets go while you explore;
  F (or the Follow button) brings you back to where the voice is. O shows the whole map.
- **Decide.** When the voice ends, each open to-do and question opens in turn. Press 1 to 4, use
  ← → and Enter, click an option in the panel, or click it on the map. S skips. You can open any
  decision from the map at any time, including while the voice is still playing.
- **At the end**, nothing has been sent yet. The summary offers to send your answers to the chat and
  tick the to-dos you marked done. Back to the map keeps everything you chose; Esc leaves.

**On AirPlay or a Bluetooth speaker**, the map and captions wait for the speaker's reported delay.
If they still run ahead or behind, `[` and `]` (or Audio sync under Tune) move them by 0.05 s, and
the setting is remembered. **Cast mode** (C, or under Tune) suits AirPlay mirroring and screen
sharing: the background moves only with the map, and the frame rate stays at an even 60. It turns
on by itself when the speaker reports more than 0.3 s of delay.

**Tune** (or T) has sliders for both accent colours and saturation; background brightness, the dot
grid, depth and card shadows; text and caption size; and how fast and how close the camera
follows. Presets (Projector, Calm, Large, Warm, Mono) are a starting point. Settings are saved on
each device.

The map is drawn with Canvas 2D at the screen's own resolution. Each card is drawn once at the
current zoom, so text stays sharp, and the map is only repainted when something moves. On a slow
machine it lowers its resolution to keep up, but never below one pixel per CSS pixel. Nothing
flashes: the only continuous motion is a slow dash on the link to the next card, and cards fade in
over a fraction of a second. The E2E checks this with a per-pixel flash tracker on the drawn map,
the way PEAT analyses video, with every slider at its brightest. The rule it applies is for a
projector filling 40 degrees of view: no 10-degree area flashes more than three times in any
second. It measures 0. The check covers the map. It does not cover the captions and panels drawn
over it, the red-flash rule, or spatial patterns. Reduced motion (your system setting) turns off
the shake and the flowing dash, and the camera moves quickly instead of gliding.

### Maps

A map is a mind map you, Claude, or a script write as a JSON file, opened full screen in the same
view with no voice. Put it in the data folder's `maps` folder, as `maps/<name>.json`, where the
name is lowercase letters, digits and dashes (up to 40). The data folder holds `heard.json` and
`r/`: it is the Data folder setting, or the plugin's own folder. The **Maps** button in the header
opens all your chats as one map (see [All your chats](#all-your-chats)), and each chat's maps from there.
A map that names no chat (no `chat` field) is not on that ring: open it by its link, below.
A map opened from the page (the **Maps** button, a reply's **Open map** or
**Map ready**, or a finished **Make map**) always opens in a new tab, so the replies page stays where
it was; only if the browser blocks new tabs does it open on the page. A link opens one directly: add `map=<name>` to the link's `#` part, as in `…/#k=<key>&map=<name>`.
**Copy link** in a map's toolbar (or L) copies its address, `…/#map=<name>`, to paste into another
window. It never carries the key, so a browser that needs one asks for it.

```json
{
  "title": "Kitchen refit",
  "updated": "2099-01-01T09:30:00Z",
  "summary": "What is left before the builders start.",
  "groups": [
    {"id": "ready", "title": "Ready to go", "tone": "go", "body": "Nothing blocks these.",
     "items": [
       {"id": "tiles", "title": "Order the floor tiles", "subtitle": "Tile shop", "badge": "Quoted",
        "action": "Place the order", "body": "The quote holds until Friday.",
        "points": ["Grey, matte"], "links": [{"label": "Quote", "url": "https://example.com/quote"}]},
       {"id": "sparky", "title": "Book the electrician", "action": "Pick a date", "after": ["tiles"]}]}
  ]
}
```

`tone` (`go`, `wait`, `decide`, `stop` or `info`) colours a group. Every item field but `id` and
`title` is optional. `action` is the next step, and `after` lists the ids of items that must be done
first. Unknown fields are ignored. Only `http` and `https` links are kept. A map is read fresh each
time it opens, up to 500 KB and 200 items (every layer counted).

**Layers.** An item can hold a map of its own parts in `inside`: `{"summary": "...", "groups": [...]}`,
with the same group and item shape, up to 3 layers deep. Use it for a system, a flow or a piece of
work with parts: its components, the steps data passes through, its sub-tasks. Item ids are unique
across every layer. On the map such an item has a dashed orbit round its node, filled by its closed
parts, and its card has **Step inside**: the layer then draws itself in from its own centre, as a map
does on opening, with the trail in the title. **‹ Up** (U, Backspace, or Esc from the overview) goes
back out to the item you came from. Ticks, answers and notes work the same on every layer.

**Live.** An open map checks the Mac every few seconds. When the map file is rewritten (a refresh
from a new reply, or by hand) it redraws in place, on the same layer and the same item, and says so;
new ticks and answers just repaint. It waits while you are typing in a card.

**How it's laid out.** Every map is a radial constellation. The goal sits in the centre, each group
is a sector around it with its own node, and the items stand on one ring, in group order, with their
titles running outward. The ring is sized to the window: labels show in full when there is room,
shorter or as numbers when there isn't, and every label ends inside the window. With room to spare, the
text grows into it (Auto-fit text, under Tune): labels, group titles and the goal get as large as the
window allows while every label still shows at the same length as at normal size. Text size under Tune
scales on top of that; turn Auto-fit text off to keep the normal size. A phone keeps the normal size;
a tablet grows a little. `after` links are drawn as curved edges inside the ring. The longest chain of
open items, the critical path, is solid gold with arrowheads; other links are dashed. Each item's card
says how many others it unblocks.

**Map themes.** Under Tune, a map can be Classic (the dark look above), Clay or Violet, the page's two
themes. Clay and Violet come in Light or Dark, or Auto to follow the system. The ring, the cards, the
toolbar and the legend all take the theme. The Accent and Decisions colour sliders tune Classic only.
The choice is saved on each device.

Above the map, top left, a count line (ready, to decide, waiting, on hold, blocked, on the path,
closed) and one question worked out from the map, such as "Two things are waiting on your decision.
Which one blocks the most?", with its answer as a button and ringed in gold. **Tour** steps through
the map (the start, the critical path, decisions, what's ready, blocked, waiting, on hold, the goal)
and is never started for you. Hovering an item names it and what it does.

Click an item and the ring turns it to 3 o'clock, its card wipes in beside it, its chain lights up
(what it waits on in gold, what it holds up in cyan, a dot travelling each link) and the rest of the
map steps back. The card has the next step as the headline, then the details, what it waits for and
what it blocks, and its decisions. Tick it **Done** there or with Space; ticks are saved beside the
map, in `maps/<name>.checks.json`, so rewriting the map keeps them. A closed item fills and draws a
check; ticking one off sends a point of light along its links. Click a group's node, or anywhere in
its sector inside the ring, for the group's card: its items and its closed count. The filter box
(`/`) lights matching items and dims the rest, and **Hide done** (H) takes closed ones off the ring.

When you jump from one item's card to another (its label on the map, a **Waits for** or **Blocks** chip, a
group's list, the next decision), the new card's header has **↩ Back to** and the name of the
card you left (or B). Several jumps go back one at a time. ‹ and › don't count as jumps, and closing the
card to the overview starts afresh.

Keys: ← → go round the ring, `[` and `]` step through the groups, **N** opens the next open decision
(Shift+N back; Prev and Next do the same), 1 to 5 answer the question in focus on the card, Enter
moves to the next decision, O shows the whole map and Esc closes the card, then the map.

**Closed out** is one rule, used by `GET /api/maps`, the count line, the goal and every group: an item
is closed when it is ticked done, when every question on it has an answer (queued or sent), when
its `badge` says it is finished (Done, Merged, Closed, Shipped, Complete, Completed or Resolved), or
when every part `inside` it is closed. Opening or reading an item never closes it, nor does
picking a way to close it out, and neither does a group's tone (`go` means ready to go). Counts are the top layer's.
On a map, each group's node carries a ring filled by its closed share and a `k/n` count after its title, and an
item with some of its questions answered shows that share as a ring round its node.

The map opens fitted to the window and fits again when the window is resized, until you pan or zoom
(drag, the wheel, or pinch); **Overview** (O, or a double-click) fits it again. On a phone the map
stays radial: tap a sector to zoom into that group, and the cards come up as a sheet from the bottom
with the item above it. Every control on a phone is at least 44 px, and large text wraps. On a narrow
window the toolbar makes room for the title: the filter folds to an icon that opens when you click it
or press `/`, and then the tools take a second row.

The toolbar tucks away so the map has the screen. It shows for a moment when a map opens, then only a
**⋯** handle stays beside ×. It fades back in when the pointer reaches the top edge, when you press the
handle (click, tap or Enter), or when you press `/`. It folds away again soon after, unless you're
typing in the filter or the queue or Tune is open. **‹ Up** (inside a layer) and **Send (N)** (with
answers queued) stay in view beside the handle. A dot on the handle means a filter is on. The map
never moves when the tools come and go. Every shortcut works while they're tucked away.

Motion follows a few easing curves over set times: the map draws itself in on opening (the ring, the
groups, the items fanning out, then the links; any input finishes it), the camera turns and glides
to what you pick, and cards wipe in with their contents a beat behind. Reduced motion turns all of it
into cross-fades. The flash and frame-time checks below cover the map.

#### Decisions

An item can carry questions for you to decide, and the map can name the Claude chat that should act
on the answers:

```json
{
  "title": "Garden shed",
  "chat": "<the chat's full session id>",
  "groups": [{"id": "build", "title": "Build", "items": [
    {"id": "roof", "title": "Pick the roof", "questions": [
      {"id": "q1", "header": "Roof?", "question": "Which roof should the shed get?", "multi": false,
       "options": [
         {"label": "Felt", "recommended": true, "gist": "Cheap and quick",
          "pros": ["Lowest cost"], "cons": ["Lasts about ten years"], "when": "it must be up this week"},
         {"label": "Metal", "gist": "Loud in the rain"}]}]}]}]
}
```

Each question needs an `id` (unique in its item) and the `question`; `header` is a short chip, `multi`
lets several options be picked, and up to four `options` are shown (up to six questions an item), each with an optional `gist`,
`pros`, `cons` and `when` (the condition for picking it, shown as "Pick if"). A free-text **Other** answer is always offered, and every answer can carry a short
note. Picking an option or typing an answer queues it at once; on the map the item shows "2 decisions",
"1 answered · queued" or "Sent". A strip at the top of its card says whether it's answered: amber and dashed
for "Not answered yet" or "1 of 2 answered", green with a check, and what you answered, once it all is,
with "not sent yet" or "sent". Each question has the same chip, and the option you picked turns green with
a check while the others go quiet. **Send (N)** in the toolbar opens the queue, where each answer can be
edited (it jumps to its card) or removed, and **Send all** types them into the map's chat as one
message, so it starts on them while you carry on. The chat is read from the map file only; the page
never chooses it. Answers are kept beside the map in `maps/<name>.answers.json`, queued or sent, so a
reload or a rewritten map keeps them. A map without `chat`, or with a chat that has closed for good,
keeps its answers queued and says so. In the card the options stand side by side, their pros and cons
in shared rows, with Other as the last column (stacked on a phone). An option with no trade-offs says
so. Options come in a neutral order (by label), and Claude's pick is not shown at all until you have
chosen (an option or your own words): then a line after them gives it, with its reason, and **Switch to
it** if yours differs. Each answer records whether it matched (`lean`), and Learn more keeps its own pick
hidden the same way, until every question on the card is answered. On a keyboard, 1–4 pick an option of the question you're on, the number after the last one goes to Other,
and Enter moves on to the next decision still open.

**Who owns an item.** The server works out an `owner` for every item: `ai` (Claude, the assistant, the AI, or a
subagent or helper agent it runs; a "support agent" or any other agent is a person, so `others`), `you` (yours to act on or decide) or `others`. An item with questions is yours unless
`who.decides` names someone else; otherwise it is whoever `who` names (doing, will, decides, did), else
its group: tone `go` titled for the AI ("AI doing") is the AI's, `decide` ("Needs you") yours, then an
item that waits on an open one takes that item's owner (followed along `after`), and what is left of
`go` (an older map's "Do now") is yours, `wait`, `stop` and `info` others'. The AI's own work never gets
a card to approve: its card shows **Stop** while it is going and **Undo** once it is done, each sent to
the chat at once as "Stop: <title>" or "Undo: <title>". Question ids starting with `_` (`_ctl`, `_close`,
`_say`) are reserved and dropped when a map uses them.

**Only full cards.** A decision is thin when it has fewer than two options, an option without cons, or
no way to hold off. A thin card gets **Hold / discuss first** at once (when it has room), and, when
options or cons are missing, a helper fills it in when a map holding it is opened: the Learn more
sandbox below, with `scripts/fill-prompt.txt`, adds the missing cons and the one fact the choice turns
on, all marked as the helper's, and invents nothing (a con it can't find stays empty). Two run at once,
and the answer is kept in `<name>.fill.json` by the card's wording. That file stays under 256 KB: cards
no longer on the map go first, oldest first; past that the oldest cards still on it keep only a mark
that they were skipped, so they show unfilled rather than being filled again on every look. Until it is done the card says it
is being prepared, and its options can be picked. `REPLIES_CARD_FILL=0` turns the helper off.

**Agree rate.** Questions and close-outs carry a `kind` (e.g. `merge-pr-dev`), and `"costly": true`
when a wrong call is costly (policy, legal, clinical, irreversible, outward-facing, production or
spend). A kind whose name says it is costly is treated the same, flagged or not: production, deploys and
releases, force-push, reset, revert, drop, delete or wipe of data, approving or merging to test, master or
main, notifying, messaging or pinging people, email, payments and secrets. Each answer to one adds a record to `calibration.json` in the data folder; your first pick on
a card is what counts.

**Moving kinds to the AI (experimental, off by default).** Set `REPLIES_AI_KINDS=1` to turn it on. Off,
the agree rate above is still recorded and maps still carry `kind` and `costly`, but no proposal is
shown, `POST /api/proposal` answers 404, and `ai-kinds.json` is ignored: the map prompt is not given it
and every question and close-out is asked as usual. It stays off until the open items in
[#51](https://github.com/dillonkermani/replies/issues/51) are done. On: after 10 unchanged picks of Claude's choice in a row for a kind that was never
costly (no card of it flagged, and no costly word in its name), the map shows one proposal, at most once a week: move that kind to the AI. **Move it** adds it
to `ai-kinds.json` (checked again first: a kind flagged costly since it was proposed is refused and
stays yours), which the map prompt is given and the server applies. A question of a moved kind is no
longer asked: the server sends the AI's own pick (the recommended option) to the chat once, through the
same path as your answers ("Your own pick: …"), records it as the AI's (`by: "ai"`, kept in
`<name>.auto.json` so a refresh or poll never sends it twice) and logs it to `calibration.json` as the
AI's, which never counts towards a run. The item then shows as the AI's, with the pick and **Stop** or
**Undo**. A close-out of a moved kind on an item you own goes the same way: the AI's recommended way
to close it out is sent as its own pick. A question or close-out with no recommended option, a costly one (by its flag, its item's, or its kind's
name), or one `who.decides` gives to someone else is still asked. Nothing is answered on an item ticked or
badged done, and a map written before the move keeps asking until it is rewritten, so an old map never
has settled questions answered. An unsent pick whose question goes back to you is dropped, never sent as
yours. Only the page's own fetch of the map acts (sends picks, starts helper fills); a top-level link
to `/api/map`, which another site can open, only reads it. **Keep asking** starts its count over; **Hold** asks again next week at the earliest.

**Close it out.** An item you own without questions has a few ways to finish it, picked like a
decision. They are the map's own, written from the reply (do its next step, another route the reply
names, hand it on, check it's done, drop it), never a lone one: a single way is joined by **Check it's
done** and **Not needed**. When the map gives none, they are **Do it now** (its next step; **Follow it
up** for a waiting item, **Unblock it** for a blocked one), **Check it's done** and **Not needed**.
Items owned by the AI or by others get none, and reference items (tone `info`, such as done work or a
system's parts) get none unless the map gives them two or more. You can also write your own. In a hand-written map an item takes
`"close": [{"label", "gist", "recommended"}]`, up to four, each with optional `pros`, `cons` and `when`. `_close` is a reserved question id. If a
refresh rewords a pick's label, the pick is kept as your own words. A pick queues
like an answer. **Dispatch now** sends it, with everything else queued, to the chat, which dispatches a
helper agent (a subagent) for each close-out and reports back. Picking never closes the item: the work
does, and the chat's next reply marks it done when the map refreshes. An item with questions closes by
deciding them, so it has no close-out.

**Learn more.** Every card has a **Learn more** button (or I) above its options. It asks the same model
that writes the spoken summary to explain the card, with the instructions in `scripts/learn-prompt.txt`:
what it is, how it works, what it's made of, what it depends on and what waits on it, and for a card
with options, what is really being decided, when to pick each option, what each costs, and which one it
would pick. It gets the card, the map's title and summary, and the reply the map came from. It can also
read the folder the chat works in, with Read, Grep and Glob only, in Claude Code's restricted mode: it
can't run anything, change anything or read outside that folder, and inside it, reads of key, secret
and credential files (`.env*`, `*.pem`, `*.key`, `*credentials*`, `*secret*` and the like) are refused.
A chat with no folder, or one started in your home folder (or above it), is explained from the card
and the reply alone. The answer is kept beside the map
in `<name>.learn.json` (the newest 15 cards), so opening the card again shows it at once. It's explained
afresh when the card changes, or when you press **Explain again**.

#### Make map

Click a finished reply to open it, and the opened card has a **Make map** button beside its other
actions. It sends the reply (its text from the chat, its brief and any questions it left open) to the
same model that writes the spoken summary, with the instructions in `scripts/make-map-prompt.txt`, and
opens it in a new tab: the tab opens at the click, says the map is being made, and shows the map a few
seconds later (if the browser blocks the tab, the map opens on the page instead). Items are grouped by who moves them (Needs you, AI doing, Waiting on others, Blocked or not doing, Done), each with one next step;
questions with options are added only where the reply leaves you a choice. The map is saved as
`maps/r-<reply id>.json`, its `chat` is the chat the reply came from, so decisions you send go back
there. After that the opened card shows **Open map** with the map's closed ring and count instead,
and **Remake**, which writes it again and keeps your ticks and answers for the items that are still
in it. If the model answers late or with something that isn't a map, nothing is saved and the card
says why. An item the reply says is finished is ticked done as if by hand (so it can be unticked), on
any layer, and the model adds `inside` layers where the reply explains a system or a flow in parts.

#### Auto maps

With **Make maps automatically** on (in the ♪ settings panel; on by default), the server makes a map
for a chat that needs one, through the same path as Make map. The rule, worked out from the reply's
text and its question cards with no model call: a chat qualifies when its latest reply carries **3 or
more open decisions or tracked items**, where an item is a question on its question cards; a list item
naming a PR, ticket, task or issue (`#12`, `ABC-12`, "PR", "pull request", "ticket", "task", "issue")
with an open status (open, pending, in progress, in review, needs review, draft, waiting, blocked, on
hold, held, queued, failing, failed, unmerged, not started, to do, todo, awaiting, approved, ready to
merge, ready for review); or a list item saying something is waiting on/for, waits on/for, or is
blocked on something. **Or** it
qualifies when one line links **2 or more** PRs or tickets with "after", "blocked by", "depends on",
"waits for" or "then". A line marked finished (merged, closed, done, shipped, deployed, resolved, fixed
and the like) never counts, as an item or a link; a negated phrase ("no open comments", "no longer
depends on") says nothing; names like UTF-8, SHA-256 or GPT-4 aren't tickets; and lines in code blocks
don't count. A reply shorter than 120 characters qualifies only on 3 or more question cards; single
questions and plain explanations never qualify.

Each chat has one map, `maps/chat-<first 8 characters of its id>.json` (`"auto": true` in
`GET /api/maps`). Once a chat has a map (its auto map, or else the newest map made from one of its replies with
Make map), **every** new reply in it refreshes that map, whether or not the reply qualifies, so what
the reply finished is ticked and what it changed is redrawn each turn. The old map goes to the model,
with what is ticked or badged finished marked, so the same work keeps its ids, done stays done, an item that
loses its status keeps the old one, and your ticks and answers stay. A refresh runs at most once a
minute per chat, a first auto map at most once every 10 minutes: a reply that comes sooner waits, and
is mapped when the time is up if it is still the chat's latest reply. A failed make starts the same
wait (a minute for a refresh, 10 minutes for a first map). It never runs while that chat's map is being made, and only for replies that arrive while
it is on. The reply that made or refreshed it shows a small **Map ready** chip that opens it. Each auto
make costs one headless Claude call, so the server log records it (chat, reason, item count).

#### Next chat

When you work across several chats, the server keeps one list, best first, of the chats where something
waits on you: responses that came back since you last sent answers from a chat's map (until you open that
map or chat, or for a day at most), a chat stopped on
a question, a send that failed, answers you queued but didn't send, open decisions, question cards, and
items that name you or are ready to start. A busy chat comes after a waiting one, and a chat where
nothing waits on you isn't listed. Each row has a header (what that chat is working on), a subtitle
(what waits there, e.g. "3 decisions open · answers came back") and a one-line why.

The list is ranked again a few seconds after answers are sent, a map's last decision is answered, a new
reply arrives or a map is made or refreshed, and every 5 minutes. A rule ranks it first; then, while a
page has read the list in the last half hour, the rewrite model ranks the same chats and words each row
through the same headless call as Make map. For each chat it is sent the chat's title (its custom title,
or the session name or folder name it runs in), whether it is open, busy or asking, whether responses came
back, its question-card count and the rule's facts, and for each of its maps: the title, the summary (up
to 300 characters), the counts above, the names in `who` of whoever is working on an item, and the titles
of up to 5 open items (80 characters each). Never a chat's id. Its answer is kept until something
changes; if the call fails the rule's list stands. `REPLIES_NEXT_MODEL=0` keeps it to the rule.
The list is `next.json` in the data folder.

On a map, **Next chat** beside **Tour** goes up to [all your chats](#all-your-chats) with the top one
chosen (shown when another chat waits on you), and once
nothing is left to decide on the map, the top chat that isn't this one is offered where the card was:
**Go to it** opens its map in place of this one (or its chat, if it has no map), **Stay** (or Esc)
puts the offer away. It never takes focus or blocks the map.

#### All your chats

The **Maps** button (or a link ending `#brain`) opens one map of every chat: the ones running, and the
closed ones where something still waits on you (the same things Next chat counts). A closed chat with
nothing waiting stays a day, faded (**H** hides it), then leaves. It is a plain ring of chats, best
first: each shows its title and a one-line status, a filled badge with the count of what waits on you,
a blue ring while it works, a grey dot when idle. Choosing one turns the ring to it, draws a line to
every chat that links the same PR, issue or repo (or the same page elsewhere), with what they share,
and opens its card. **Open its map** (Enter, or a second tap) shows that chat's own map, in sectors by
state, in place of the ring; if it has none yet it is made first from the whole chat, as
`/replies:map-latest` makes it. **‹ Up** (U) comes back. A chat's earlier maps, made from single replies,
are under **History** on its map. Old `#map=<name>` links open the map alone, as before; `#brain&map=<name>`
opens it with Up to the ring.

The page reads `GET /api/brain`, a summary about the size of the Next chat list, never every chat's
map: a chat's map is fetched when it is opened, or ahead when it is hovered or chosen (without marking
its answers seen), and kept. The ring is checked every 10 seconds, only while the tab is shown, and
unchanged it costs a 304.

#### Map this chat

`/replies:map-latest`, typed in a chat, maps that chat from its whole history rather than one reply:
its messages and one-line notes of its tool calls, read the way the chat view reads them (no tool
output, thinking, subagents or injected context), oldest first, up to about 80,000 characters (past
that the oldest tool notes go first, then the oldest messages, but never the first one). It goes to the
same model with the same prompt, plus the open questions of the chat's latest reply, and is saved as
the chat's one map: its auto map, or else the newest map made from one of its replies, or a new
`maps/chat-<first 8 characters of its id>.json`. A second run refreshes that map the way a new reply
does, keeping ids, ticks and answers, and new replies keep refreshing it after that. It then opens in
the browser, and the skill gives the phone link too.

## Privacy

- Speech is made on your Mac (a local [Kokoro](https://github.com/remsky/Kokoro-FastAPI) server if you run one, otherwise macOS's own voice). Reply text never goes to a cloud voice service.
- Speech-to-text runs on your Mac with whisper.cpp; the browser's speech recognition isn't used.
- The spoken summary, and a map when you click Make map, run `/replies:map-latest` or an auto map is made, are written by Claude through your own `claude` CLI, so reply text goes to Anthropic like the rest of your session; for `/replies:map-latest` that is the chat's messages and one-line notes of its tool calls (commands included), never tool output. Maps are saved only in the data folder on your Mac. The Next chat ranking sends the same way, for each chat waiting on you, its title (which can be a folder name), each of its maps' title, summary (up to 300 characters), item counts, the names of whoever is working on an item, and up to 5 open item titles.
- The page answers only on `localhost`, every request needs your install's secret key (the `#k=` part of your link), and the phone link works only through your own tailnet. Don't post your links.

## Settings

`claude plugin configure replies@replies`

| Option | Default | What it does |
|---|---|---|
| `model` | `claude-sonnet-5-5` | writes the spoken summary of each longer reply, and the maps Make map asks for, on your Claude account |
| `port` | `8799` | local page port; the phone listener uses the port below it |
| `phone` | `on` | `off` skips the Tailscale link |
| `install_deps` | `off` | `on` installs the helpers in the background instead of asking |

## Uninstall

```sh
claude plugin uninstall replies@replies
tailscale serve --https=8443 off
```

The page server stops by itself within a minute once the plugin is gone.

## License

[MIT](LICENSE)
