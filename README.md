# replies

**Spoken replies for Claude Code.** Every longer reply from Claude becomes a short audio clip on
a private web page on your Mac. Questions Claude asks show up as cards you can answer with a tap.
Answer by typing or talking, from your Mac or your phone.

![The replies page: a question card with two decisions, then spoken replies from three projects](docs/hero.png)

- **Listen instead of read:** each reply is rewritten as a 30 to 90 second spoken summary, voiced on your Mac.
- **Answer from anywhere:** tap an option on a question card, type, or tap the mic and talk. Your answer is typed into the chat for you.
- **Phone access** over your own [Tailscale](https://tailscale.com) network. Nothing is put on the public internet.
- **A to-do list** above the feed that Claude can keep up to date from your chats.
- **Dive:** hold a reply's play button until it locks, then let go. The reply opens full screen as a 3D run you can put on a projector: the narration flies you down a neon track, its points dock beside you as they're spoken, and its open to-dos and questions become gates you choose between.

## Install

You need a Mac with [Claude Code](https://claude.com/claude-code). In a terminal:

```sh
claude plugin install replies --marketplace dillonkermani/replies
```

Then restart Claude Code and run `/replies-setup`. It checks your Mac, asks before installing
anything (ffmpeg, whisper.cpp, tmux), connects your phone, and ends with a spoken test reply.
After that, `/replies` opens the page on the chat you're in.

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

- **During the narration**, beats arrive down the lanes in time with the voice: press Space or tap
  as each one reaches you. Arrow keys, a swipe or the mouse change lane; a game controller works too.
- **After it**, each open to-do and each unanswered question becomes a set of gates. Steer into one
  and press Space, press 1 to 4, or tap an option. S skips.
- **At the end**, nothing has been sent yet. The summary offers to send your answers to the chat and
  tick the to-dos you marked done. P pauses, Esc leaves.

**On AirPlay or a Bluetooth speaker**, the visuals wait for the speaker's reported delay. If
they still run ahead or behind, `[` and `]` (or the − and + by SYNC) move them by 0.05 s, and the
setting is remembered. **CAST** (or C) tunes the picture for AirPlay mirroring and screen sharing:
no film grain or colour fringing, thicker lines, and a steady 60 fps that a video encoder keeps
sharp. It turns on by itself when the speaker reports more than 0.3 s of delay.

**TUNE** (or T) opens sliders for the look while it plays: both neon colours and saturation; sky
glow, grid, lasers and stars; brightness, glow, vignette, colour fringe and film grain; star speed,
beat pulse, camera sway, hit flashes and sparks; and caption size. Presets (Projector, Calm, Sunset,
Ice) are a starting point. Settings are saved on each device.

It is built to stay within WCAG 2.3.1's flashing limit. Hit flashes are small and come at most
twice a second, together with beat bumps. Speech no longer pulses the scene. Gates fade before they
sweep past the camera, the floor dims under the camera, and the glow is steadied from frame to frame
so it can't shimmer. Stored settings are clamped to the slider ranges, which set the limits.

The E2E checks this with a per-pixel flash tracker on the WebGL scene, the way PEAT analyses video,
with every slider at its brightest. The rule it applies is for a projector filling 40 degrees of
view: no 10-degree area flashes more than three times in any second. It measures 1 to 2 at those
settings and 0 at the defaults. The check covers general (luminance) flashes in the 3D scene. It
does not cover the HUD and captions drawn over it, the red-flash rule, or spatial patterns.
Reduced motion (your system setting) also turns off shake, flashes and camera roll. The dive lowers
its render resolution on its own to hold the frame rate.

## Privacy

- Speech is made on your Mac (a local [Kokoro](https://github.com/remsky/Kokoro-FastAPI) server if you run one, otherwise macOS's own voice). Reply text never goes to a cloud voice service.
- Speech-to-text runs on your Mac with whisper.cpp; the browser's speech recognition isn't used.
- The spoken summary is written by Claude through your own `claude` CLI, so reply text goes to Anthropic like the rest of your session.
- The page answers only on `localhost`, every request needs your install's secret key (the `#k=` part of your link), and the phone link works only through your own tailnet. Don't post your links.

## Settings

`claude plugin configure replies@replies`

| Option | Default | What it does |
|---|---|---|
| `model` | `claude-sonnet-5-5` | writes the spoken summary of each longer reply, on your Claude account |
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
