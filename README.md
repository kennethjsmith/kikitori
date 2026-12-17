# Kikitori

**聞き取り** (*kikitori*): listening comprehension.

Japanese karaoke subtitles for anime episodes, for learning Japanese. It turns an episode from your own
library into a study track: every word timed to the audio, with readings, meanings and grammar notes.
Plays in the browser (or a small Mac app); your Jellyfin server is left unchanged.

- Each word lights up as it's said, in the speaker's color
- Furigana over kanji; romaji line optional
- Pause and hover any word: reading, romaji, dictionary meaning, dictionary form, grammar note, ▶ hear it again
- English underneath: always / only when paused / off (for weaning off)
- Line-by-line mode, replay line, slow down

Bring your own episodes: nothing here includes or downloads video, audio or subtitles.

## What you need
- A Mac with Apple Silicon (speech recognition runs locally with MLX Whisper)
- [uv](https://docs.astral.sh/uv/), `ffmpeg` (`brew install ffmpeg`), and the GitHub CLI `gh` for the dictionary download
- [Jellyfin](https://jellyfin.org) with your shows, for the library view (the command line works without it)
- Optional: [LM Studio](https://lmstudio.ai) with a local Qwen model, to fix mishearings (step 4 below)

## Setup

```sh
uv sync
tools/get-dictionary.sh          # JMdict (not in git)
```

Settings live outside the repo in `~/.config/kikitori/`:
- `jellyfin.json`: written by the app's Settings page (Jellyfin's Dashboard → API Keys → paste the key)
- `config.json` (optional): `{"video_cache": "/path/for/mp4s"}`, where browser-playable copies go
  (default `~/Movies/Kikitori`)

## App

`app/build.sh` builds **Kikitori.app** (a native window around the local server, with its own icon),
installs it to `~/Applications`, and adds it to the Dock. The app starts the server if needed; the server
keeps running after the app quits so queued episodes keep processing.

The library comes from Jellyfin. Shows and movies with Japanese audio are listed; **Make study track**
queues an episode (`kikitori/jobs.py`, progress in the Queue page, log in `logs/queue.log`). Watch progress
is kept in `data/progress.json`; finishing an episode marks it played in Jellyfin.

The server listens only on this Mac (port 8097) and answers only its own pages, so other websites can't
send it requests. Other accounts on the same Mac can reach the port too, so every request must also carry
a secret made fresh each time the server starts, saved in `~/.config/kikitori/token-8097`, which only your
account can read (the folder is 0700, the file 0600). The app sends it when it loads the page and the
server answers with a cookie for everything after; scripts send it in an `X-Kikitori-Token` header. Only
`/api/ping` answers without it. The server holds the port on both 127.0.0.1 and ::1 (`localhost` can mean
either), and nothing sends the secret until the server on the port has answered a random challenge with an
HMAC of it, so another account's program can't stand in for Kikitori, even one that took the port while
Kikitori's server wasn't running. Scripts can check first: `uv run python -m kikitori.session check`
(exit 0 means it's yours). In a browser the cookie also goes to other `localhost` ports you open, as
cookies ignore ports, so on a shared Mac the app is the safer way to watch. The saved API key is only ever sent to the Jellyfin address it was saved
with: to change the address in Settings, paste the key again.

### Watching from another Mac

The app on a second Mac (a laptop) can open the server on your main Mac, where the episodes, the queue and Jellyfin
are, instead of running its own. You need SSH from the laptop to the main Mac (for example Tailscale SSH) and an
HTTPS address on the main Mac that hands requests to its `localhost:8097`, such as a Tailscale Service:

```sh
# on the main Mac
tailscale serve --service=svc:kikitori --https=443 http://127.0.0.1:8097
# then in ~/.config/kikitori/config.json add  "remote_hosts": ["kikitori.<your-tailnet>.ts.net"]  and restart the server

# on the laptop: build the app with KIKITORI_APP_DIR=<folder> app/build.sh, copy it over, then
defaults write com.ken.studyplayer server https://kikitori.<your-tailnet>.ts.net
defaults write com.ken.studyplayer sshHost <the main Mac's SSH name>
# remoteProject: where the repo is on the main Mac, relative to its home (default Documents/workspace/kikitori)
```

The server answers that name only when it's in `remote_hosts`, and still needs the secret: the laptop's app reads it
from the main Mac over SSH each time the server starts, and keeps it only in memory. If the server isn't running, the
app starts it over SSH (`bin/kikitori-server`). `Kikitori --check` says whether the server answers, without a window.

### On a phone

Phones can't fetch the secret over SSH, so they're signed in by Tailscale instead. List the Tailscale logins to let in,
and point the Service at the server's private socket rather than the port:

```sh
# on the main Mac, in ~/.config/kikitori/config.json (next to remote_hosts), then restart the server
"tailnet_logins": ["you@example.com"]
# the server now also listens on ~/.config/kikitori/tailnet-8097.sock
sudo tailscale serve --service=svc:kikitori --https=443 --yes unix:$HOME/.config/kikitori/tailnet-8097.sock
```

Then open `https://kikitori.<your-tailnet>.ts.net` on the phone (with Tailscale on) and add it to the Home Screen
(Safari: Share → Add to Home Screen; Chrome: ⋮ → Add to Home screen): it opens full screen with its own icon.

Only Tailscale (root) and your own account can open the socket (its folder is yours alone, 0700), and only requests
Tailscale hands over for a listed login get in; Serve sets `Tailscale-User-Login` itself and drops one a device sends.
Like a cookie, the login comes with every request from the phone, so other websites are kept out: changes need the
page's own Origin, and other sites can only link to it. The secret still works through the socket, so the app on a
laptop carries on as before.

On a phone: tap a word for its dictionary entry (the video pauses; tap the word again or the picture to go on), tap
the picture to show or hide the controls, drag along the bar to seek. Held upright, the picture sits at the top with
the subtitles under it, sized to the screen. `tools/make_web_icons.py` makes the Home Screen icons from `web/icon.png`.

## Command line

```sh
bin/kikitori [episode-id]    # start the server (if needed) and open it in your browser, signed in
bin/kikitori-add "/path/to/Show Name - S01E03 - Episode Title.mkv"
```

Episode files are expected to be named like `Show - S01E03 - Title.mkv` (or `Show - S01E03.mkv`), movies
like `Title (2004).mkv`.

Keys: Space play/pause · ←/→ previous/next line · S replay line · P line by line · K furigana ·
R romaji · E English mode · H hover pauses · [ ] speed · F fullscreen · ? help.

## Pipeline (`kikitori/pipeline.py`)

Each stage is cached in `work/<episode-id>/`; `--redo audio,whisper,correct,speakers` forces one.

1. **Audio**: the Japanese track → `demucs` separates voices from music/effects (`vocals.wav`, 16 kHz).
2. **Transcribe**: Whisper large-v3 (MLX) on the vocals, prompted with character names from `data/names.json`.
3. **Japanese subtitles as reference** (`kikitori/reference.py`, when the file has a Japanese text track
   or a `.ja.srt` sidecar): each stretch of speech is compared with the overlapping subtitle lines by
   `-log P(text | audio)` for both versions. Subtitle text wins unless it clearly doesn't match the sounds
   (condensed/paraphrased lines); same-sound kanji differences always go to the subtitle; lines speech
   recognition missed are added; （名前） speaker tags become voice samples. Signs (fully quoted lines) are
   skipped. Report: `work/<id>/reference.json` (`fixed`, `rejected`, `added`). On one test episode: 719 lines
   from subtitles, 230 of them with words that differ from what was heard, 6 kept as heard, 69 added.
   The popup says where a line's text came from.
4. **Correct** (only lines without a subtitle match): local Qwen (LM Studio) suggests fixes for mishearings using the English CC as context.
   Every suggestion is checked against the audio (`verify_corrections`): `-log P(text | audio)` from the
   MMS acoustic model on the same clip. Kept: same-sound kanji fixes (身→実), known-name fixes that sound
   close, and anything that fits the audio at least as well. LLM paraphrases score far worse and are dropped.
   Log of every suggestion: `work/<id>/corrections.json`. Skipped if LM Studio isn't running.
5. **Words**: MeCab/UniDic (fugashi) splits lines; conjugations are kept together (食べています = one word
   from 食べる). Readings → furigana, romaji (cutlet), JMdict meanings, hand-written grammar notes
   for particles/endings (`data/grammar.json`).
6. **Songs** (`kikitori/songs.py`): openings and endings are the same recording every episode, often with no
   subtitles, so their lyrics would otherwise be speech recognition on singing, different in every episode.
   Each song is found by its audio (a log-mel fingerprint; new songs are long stretches two episodes of a show
   share, minus subtitled dialogue such as recaps), transcribed from the vocals of each episode it plays in,
   lined up by time so a line any episode heard stays, worded by local Qwen, translated once, and put into
   every episode (subtitled dialogue over a song always stays). Stored in `data/songs/<show>/` (yours, not
   in git): fix a line's `text`/`english` there, set `"locked": true`, then `python -m kikitori.songs apply "<show>"`.
   For episodes processed earlier: `python -m kikitori.songs scan "<show>"`.
7. **Timing**: torchaudio MMS forced alignment of each line's romanized reading against the vocals
   (more accurate than Whisper's word times; falls back to Whisper's when the match is poor).
8. **Speakers**: the English CC names speakers only sometimes (`[LUFFY]`). Those lines become voice
   samples (ECAPA embeddings) in `data/voices/<show>.json` (yours, not in git), which grows with every
   episode; other lines are matched by voice and colored only when confident. Colors: `data/characters.json`.
9. **Video**: remuxed (no re-encode) to MP4 with the Japanese audio in `<video_cache>/<show>/` so the
   browser can play it.

Output: `library/<episode-id>.json`, served by `kikitori/server.py`.

Per-show data you can extend: `data/names.json` (English → Japanese character names, used as hints for
transcription) and `data/characters.json` (speaker colors). Both have a couple of shows as examples.

## Checking quality

```sh
uv run python tools/check_timing.py <episode-id> --n 50          # do highlights match the audio?
uv run python tools/shoot.py <episode-id> /tmp/shots 52.5 97.8 [--hover 3]   # screenshots via Chrome
```

`check_timing` transcribes the vocal track up to each sampled word's highlight start and end. The word
should be audible by the end, and not before the start. On a test episode: 100% not early, 88% fully
audible by the end (misses are mostly transcription slips).

Tests for the server's secret and settings handling: `uv run python -m unittest discover -s tests -t .`

## Contributing
Ideas and fixes are welcome: open an issue first for anything big. Run the app and check a processed episode
with `tools/check_timing.py` before and after a pipeline change, since timing is the easiest thing to break.

## License and credits
Code: MIT, see [LICENSE](LICENSE).
Dictionary: [JMdict](https://www.edrdg.org/jmdict/j_jmdict.html) by the Electronic Dictionary Research and
Development Group, CC BY-SA 4.0, via [jmdict-simplified](https://github.com/scriptin/jmdict-simplified);
downloaded by `tools/get-dictionary.sh`, not included here.
