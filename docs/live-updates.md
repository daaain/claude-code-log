# Watching a session as it runs

Two commands keep generated output current while Claude Code is still
writing to a transcript.

## Markdown (or HTML) on disk

```bash
claude-code-log watch
```

With no arguments this watches the project for the current directory —
which is what you want when running it alongside a live session. It
converts once up front, then re-converts whenever a transcript changes.
Anything that reloads files picks the changes up: an editor, Obsidian, a
browser refresh — or, for HTML, the page itself once you press its
follow button ([below](#following-a-page-from-disk-without-the-server)).

For an Obsidian vault:

```bash
claude-code-log watch -f md -o ~/vault/claude
```

A tick regenerates only the session that changed, so a vault indexer sees
one file move, not the whole projection.

Obsidian auto-updates, but doesn't auto-scroll, so expect something like this:

<video controls style="display: block; width: 100%; height: auto; max-width: 100%;" src="https://github.com/user-attachments/assets/36dd429a-03b3-4bc0-9449-adf55fff3b30"></video>


## The served page, updating itself

```bash
claude-code-log serve --watch
```

Open a session page and it grows as messages arrive — roughly a second
behind the CLI, without a reload. Your scroll position, folded sections
and open disclosures all survive, and new messages fade in (in the
minimal theme, they arrive with a brief tint instead).

A **follow** button (⏬) joins the buttons down the right-hand edge once
the page is being served. Click it to keep the page pinned to the newest
message; while you are not following, it shows a count of how many have
arrived since you last looked.

It is the *session* pages that track a live session. Watch ticks leave
the combined pages alone, for the same reason `watch` defaults to
`--combined no`: regenerating them is what forces a tick to reload the
whole project rather than just the session that grew. The combined pages
written at startup stay on disk and keep serving — they simply stop
tracking the live session until you restart. Their "View All Sessions"
back-link keeps working throughout — it points at a page that exists and
is still served, just one that stopped growing.

Sub-agents update while they run, not only when they finish: a
synchronous agent's transcript grows in its own file while the session
waits for it, and each tick picks that up. With `--theme minimal` (see
[Themes](themes.md)) the branch layout follows along — lanes you interleaved or put in a column
stay that way across updates, a sub-agent that has not returned yet is
drawn as **running** (its lane carries on to the newest message with an
open end and a pulsing *running* label) and turns into an ordinary merge
when its result arrives, and a rewind adds its fork lane without moving
the main line. An agent waiting on something slow — a background process,
a watcher — keeps reading as running however long it takes; once it has
been silent for a minute its label says for how long (*running · quiet
42m*). "Running" needs a live page: a page opened from `file://` that
you are not following (or a session nothing has moved in for over a
week) shows such an agent as having ended without a result instead, and
so does one the session stopped with `TaskStop`.

In either theme, a message-type filter or a search you have set also
applies to messages as they arrive, without moving you to the newest
match.

To follow the **combined** page live as well, run `claude-code-log watch
--combined yes` (with the same `--theme`) beside `serve`: the server
serves whatever is on disk, and that watch keeps the combined page
current.

This is how following a session looks like:

<video controls style="display: block; width: 100%; height: auto; max-width: 100%;" src="https://github.com/user-attachments/assets/600696aa-dd2b-4979-8cc9-2f62acfc996f"></video>

## Following a page from disk, without the server

```bash
claude-code-log watch
```

Open a session page (`session-<id>.html`) straight from disk
(`file://`) and press the **follow** button (⏬). The page then re-reads its own file about once a
second and updates in place as `watch` rewrites it, just like a served
page: scroll position, folds and open disclosures survive, new messages
fade in and the page stays pinned to the newest one. Press it again to
stop.

Nothing is read until you press it, so a page you only browse costs
nothing extra. A page opened from disk cannot fetch files, not even
itself, so following loads the page into a hidden frame of itself and
takes the new messages from there. That frame hands them only to a page
that holds the page's own token, which is in the page and nowhere else,
so other local files cannot use it to read your transcripts. The token
comes from the key described in
[Who can read it](recent-sessions.md#who-can-read-it). For the same reason the combined page,
which holds every session, does not offer it from disk; under `serve`
it follows like any other page.

Some rewrites can't be followed in place, and the button says so in
its tooltip. A page that `watch` rewrote in the other theme, or under a
new install key, stops following and asks you to reload it. A page that
stops answering altogether (rewritten by a `watch` that couldn't read
the key, say) gets a dashed outline on the button: following keeps
trying every five seconds and picks up again once the page answers.

In Safari (WebKit) every check reads the whole page, because WebKit
cannot tell whether a local file changed without reading it. Once
following notices this, it checks every five seconds instead of every
second.

## What "real-time" can and cannot mean here

**It cannot show tokens arriving.** Claude Code writes a transcript entry
exactly once, when the message is complete — it never rewrites a line, so
there is no partial message on disk to display. The finest granularity
available anywhere in this tool is *one whole message*, appearing
promptly after it finishes. The fade-in is there to make that arrival
legible, not to imitate streaming.

Everything else follows from that. A message typically appears within a
second or so of completing: the watcher waits briefly for the burst of
entries in a turn to settle (a turn writes several), converts, and the
page notices on its next poll.

## Tuning

| Flag | Default | What it does |
|---|---|---|
| `--interval` | `0.5` | Seconds between polls of the transcripts written in the last ten minutes; the whole tree is walked on every poll for a project, every few seconds for a large archive |
| `--quiet-period` | `0.3` | Wait for changes to settle before converting |
| `--max-latency` | `2.0` | Convert anyway after this long, so a long unbroken stream still surfaces |
| `--all-projects` | off | Watch the whole archive instead of one project |
| `--index-interval` | `300` | Watching a whole archive: refresh the index and search pages at most this often while sessions change (a new or deleted session refreshes them at once; the recent page follows every change). `0` refreshes them on every change. Also on `serve` |
| `--combined` | `no` | `no` keeps ticks cheap: only the changed session is regenerated |
| `--theme` | `$CLAUDE_CODE_LOG_THEME`, else `default` | HTML theme: `classic` (current look), `minimal`, or `default` (the built-in default, currently `classic`). Also on `serve` |
| `--show-temp-projects` | off (`$CLAUDE_CODE_LOG_SHOW_TEMP_PROJECTS`) | List temp-dir sessions on the recent page instead of leaving them out, and, with `--all-projects`, temp-dir projects with the rest on the index instead of folding them. A one-project `watch` never rewrites the index, so there only the recent page changes. Also on `serve` |

Raise `--quiet-period` if conversions feel too frequent on a large
project; lower `--interval` if you want changes noticed sooner.

Over a whole archive (`--all-projects`, and `serve --watch`) walking every
directory takes a tenth of a second or so, so the watch does it only every
few seconds and in between checks just the sessions written in the last
ten minutes. A new session, or one you come back to after a while, can
take those few seconds longer to appear; after its first change it is
checked on every poll again.

Over a whole archive, each change converts only the project it belongs
to. The index and search pages, which gather every project, are rewritten
at most every five minutes while sessions change (`--index-interval`), and
at once when a session appears or is deleted; the recent sessions page
follows every change.

Only the conversion the watch runs when it starts, which may have a lot
to catch up on, spreads over several processes
(`CLAUDE_CODE_LOG_RENDER_JOBS`). Every later one renders in the watch's
own process: it has a session file or two to redo, and starting workers
for that would cost more CPU than it saves time. `serve --watch` does the
same, unless you pass `--jobs`, which then applies to every conversion.

A `serve --watch` or `watch --all-projects` tick and a plain
`claude-code-log` run over the same archive take turns rather than
racing for the cache: whichever starts second waits for the first to
finish (and says so after a couple of seconds), then runs — usually to
find the work already done. `CLAUDE_CODE_LOG_PASS_LOCK=<seconds>` bounds
that wait; `CLAUDE_CODE_LOG_PASS_LOCK=0` turns the lock off.

Switching `--theme` rewrites every page in the new theme on the first
tick — including a combined page that `--combined no` would otherwise
leave alone, so its session pages never link back into a page of the
other theme. Upgrading claude-code-log does the same: the first tick
rewrites a combined page an older version wrote. Later ticks are cheap
again. A served page that was already open when `serve` restarted in the
other theme isn't updated with the new theme's messages: its ⏬ button
gets a dashed outline and its tooltip asks you to reload the page.

## Cost

A tick re-converts only what changed. On a 319 MB, 217-file archive a
tick is about a second; on a small project it is hundredths of a second.
While nothing is changing, the browser's poll is a `HEAD` for the page's
own metadata — about a millisecond, and no body — and the watcher is a
`stat` of the project directory. The page is re-fetched in full only
once that metadata says it moved.
