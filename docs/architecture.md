# Songmaker Architecture

## Overview

```
                    ┌─────────────────────────────────────┐
                    │        SvelteKit Frontend            │
                    │  Song editor, player, co-writer chat,│
                    │  generation settings, filters        │
                    └──────────────┬──────────────────────┘
                                  │ REST API (JSON)
                                  ▼
                    ┌─────────────────────────────────────┐
                    │        FastAPI Backend               │
                    │  Auth middleware → API endpoints     │
                    │  Pydantic request/response models    │
                    └──┬─────────┬──────────┬─────────────┘
                       │         │          │
                       ▼         ▼          ▼
                 PostgreSQL    Redis    Agent gateway
                 (all data)   (queues,  (co-writer turn,
                              sessions,  cover picture)
                              rate limits)
```

## Service Layout

The platform runs these services; the test stack (`docker/docker-compose.test.yml`) runs the same ones under Docker Compose for CI and the probes.

```
┌──────────────────────────────────────────────────────────────────────┐
│ Platform (the test stack: Docker Compose)                            │
│                                                                      │
│  ┌──────────────────┐   ┌────────────┐   ┌─────────────────────┐    │
│  │  songmaker-web    │   │  postgres   │   │  redis              │    │
│  │  FastAPI + Svelte │──▶│  all data   │◀──│  sessions, queues,  │    │
│  │  port 8080        │   │  port 5432  │   │  rate limits,       │    │
│  │  + control plane  │   │             │   │  worker state (TTL) │    │
│  └────────┬─────────┘   └────────────┘   └──────────┬──────────┘    │
│           │                                          │               │
│           │  commit job rows; a wake says look now   │               │
│           ▼                                          ▼               │
│  ┌────────────────────┐            ┌──────────────────────────────┐  │
│  │  music-worker       │            │  scoring-worker              │  │
│  │  no GPU             │            │  CPU (or GPU)                │  │
│  │  scheduler dispatch │            │  Whisper + AudioBox          │  │
│  │  queue: music       │            │  queue: score                │  │
│  │  places: 2          │            │  places: 1                   │  │
│  └──────────┬──────────┘            └──────────────────────────────┘  │
│             │ HTTP /load_model, /generate, SSE                       │
│             ▼                                                        │
│  ┌──────────────────────┐  ┌──────────────────────┐                  │
│  │ songmaker-acestep-   │  │ songmaker-acestep-   │ ← test stack: N   │
│  │ worker-0             │  │ worker-1             │                   │
│  │  GPU + ACE-Step      │  │  (added later, no    │                   │
│  │  subprocess          │  │   code change)       │                   │
│  │  /load_model         │  └──────────────────────┘                   │
│  │  /generate → SSE     │                                             │
│  │  registers w/ web    │                                             │
│  └──────────────────────┘                                             │
└──────────────────────────────────────────────────────────────────────┘
```

Beside them the platform runs the daily evidence anchor as a CronJob with the music-worker image (`python -m songmaker_cli.anchor_evidence`, [Daily evidence anchor](#daily-evidence-anchor)); it is the only process that reaches the internet, to public OpenTimestamps calendars.

ACE-Step worker pool design: each `acestep-worker-N` (as in the test stack) is a peer
container with its own GPU; the live shape is the platform Deployment `acestep-worker`
(`apps/songmaker/acestep-worker.yaml` in the platform repository). Workers self-register with the web container at startup
(`POST /api/internal/workers/register`) and heartbeat ephemeral state to
Redis with a 15s TTL. The music-worker is now a thin orchestrator: its
claimed `generate` job calls the scheduler (`scheduler.py`), which picks an
online worker, adds the job id to the worker's admitted set atomically, dispatches via HTTP, and
consumes the worker's task SSE stream until `done`. A stream that stays silent
for 630 seconds retains `Worker stream went silent` as its logged diagnosis; transport
drops still use the scheduler's bounded reconnect policy. Failed model loading,
no running music worker or online ACE-Step worker at admission, unreachable workers, a mode still missing after one reload, stream silence, and
exhausted reconnects show musicians “Generating isn't available right now.”
Typed GPU-memory failures show “Too long for the GPU right now — try a shorter duration.”
while remaining takes continue.
The [failure contract](acestep.md#failure-cause-contract) defines classification
and persistence. The music-worker then
post-processes the worker's WAV (decode → splice → master → MP3 → DB
insert) and the job completes. See [acestep.md](acestep.md) for the
worker API surface.

Every application process (web, music-worker, scoring-worker, the ACE-Step worker and the daily evidence anchor) writes only [logline](https://github.com/overnightworks/logline)'s JSON lines to stdout (`ts`, `level`, `service`, `version`, `logger`, `event`, `trace_id`), under the service names `songmaker-web`, `songmaker-music-worker`, `songmaker-scoring-worker`, `songmaker-acestep-worker` and `songmaker-anchor-evidence`; `LOG_LEVEL` and `SERVICE_VERSION` are its only settings. The web app (through webauth's `front=`) and the ACE-Step worker add logline's `RequestLineMiddleware`, which writes one `request.ended` line per HTTP request with its route template, never the path, and the signed-in person's `sub`. Every claimed job runs in a trace of its own that ends with the job, and ends with one `queued_job.ended` line carrying `job_function`, `job_id`, `duration_ms` and `outcome`: `failed` or `cancelled` when the job's row ends so, not only when the function raises; when the status read fails, the line says `outcome=failed` with `reason=status_unreadable` at WARNING for a job that finished, so an alert on failed jobs can tell it apart. The anchor's run writes one `cron_job.ended` line too, opened before the database is reached, with `job_function=anchor_evidence` and the counts `stamped`, `upgraded`, `pending` and `calendar_errors`. A cron run is no queued job and carries no `job_id`: it ends with its own `cron_job.ended` line, carrying `job_function` (the cron's name), `duration_ms` and `outcome`, inside tandem's handling trace of its due key, so an alert on a failed cron reads that line (a failing cron also leaves tandem's `deadline_handling.ended` and `deadline_handler.failed`). The scorer child process configures logline too, so a crash or a scorer failure is one JSON line with its traceback under `exception`. logline drops a field named like its deny list (`user_id`, a `_seconds` suffix), so a line names a person by `sub` and a duration by `duration_ms`. `scheduler.worker_request_headers()` adds only the internal token to a call to the ACE-Step worker; logline's `configure` carries the trace on calls sent from the traced thread or task (its README, [Outgoing calls](https://github.com/overnightworks/logline/blob/v1.14.0/README.md#outgoing-calls)), including from work a thread pool runs, so boto3's managed upload (`put_file`) carries it too. Docker retains five 10 MB files per service so operational history remains bounded.

## Job Routing

```
User clicks "Generate"                    User clicks "Score"
        │                                         │
        ▼                                         ▼
  POST /songs/{id}/generate               POST /generations/{id}/score
        │                                         │
        ├── rate limit check                      ├── rate limit check
        ├── ownership check                       ├── ownership check
        ├── create Job record                     ├── create Job record
        │                                         │
        ▼                                         ▼
  jobs row + wake `queue/music`            jobs row + wake `queue/score`
  (PostgreSQL; the wake is a hint)         (PostgreSQL; the wake is a hint)
        │                                         │
        ▼                                         ▼
  Music Worker (orchestrator)              Scoring Worker
  ├── see [Generation Flow](#generation-flow) ├── spawn scorer subprocess
  │   for Lua admission, hold defer, config   ├── Whisper transcription
  │   build, worker HTTP, and persistence      ├── AudioBox aesthetics
  │                                              ├── BPM, dynamics, silence, spectral
  │                                              ├── save scores to DB
  │                                              └── Job status: completed
  ├── post_process_generation (to_thread):
  │   ├── fetch the take by task id over the worker HTTP, then read it
  │   ├── decode + splice (if repaint)
  │   ├── master → MP3 + ID3 tags
  │   └── INSERT generation + `generation.created` event (one DB transaction)
  └── Job status: completed

  Repaint: POST /generations/{id}/repaint
  Cover:   POST /generations/{id}/cover
  Upload:  POST /api/references (reference audio; answers the stored record, whose `id` a version save links as `reference_recording_id`)
  Art:     POST /api/albums/{id}/cover and POST /api/songs/{id}/cover (files on the audio volume)

  User clicks "Chat"
        │
        ▼
  POST /api/chat/turn
  (multi-turn: loads history from DB,
   compacts it to a rolling summary plus a token-bounded tail,
   runs agents/cowriter.md through the LiteLLM gateway,
   relays its events as SSE frames,
   stores user + assistant messages)
```

Newly generated audio (MP3, WAV) and generated album covers (the suggestion PNG and every published cover file after USE) carry the IPTC digital source type `trainedAlgorithmicMedia` as machine-readable metadata; an uploaded cover is not AI-generated and does not.

## Layers

### Frontend (`frontend/`)

SvelteKit single-page app. All state in Svelte stores.

**Ruled, not yet built (#1354).** The rules the operator
ruled on 15.10.2026 stand in `docs/navigation.md`. They
govern the phone shell, the library wall and its sort, and the `PlayerBar`
described below. Until #1354's slices land, this section describes what runs.

The app shell is one navigation, not modes. A left `Rail` (264px, inline on
wide layouts) holds: the brand (the rail's shortcut to Home, `openHome`)
pinned at the top; a scroll container in the middle holding the LIBRARY
group, built on the shared `RailGroup.svelte` (chevron, icon, label, count —
one row shape for every group); and, on the desktop only, pinned below that
scroll container, the SETTINGS group (also a `RailGroup.svelte`, via
`RailSettings.svelte`); the rail has no account row. On ≤768px or any coarse pointer, `PhoneTabs` provides Home,
Library and Playlists in desktop order. `+layout.svelte` derives their pathname
from `standingPathname(page.state)` and mounts them only for signed-in private
pages outside song routes, while the transport is visible. Settings and `/loras`
keep the tabs with none selected; album detail selects Library. The layout
owns `html[data-phone-tabs]` and removes it on unmount. Home uses `openHome`;
Library and Playlists reuse `openRailSearchTarget`, including its no-op for
an already visible destination. The phone app bar (`PhoneAppBar.svelte`,
frames I2–I4) carries no drawer trigger. Every page but Home, Library and Playlists carries
‹, named after the page below it in the tab's history. `routes/standingAddress.ts`
reads that standing page; `routes/pageBack.ts` owns the shared visibility and
naming decisions, including desktop's requirement for a page below. With nothing
below, the phone names the song's album, Settings for a Settings section,
Playlists for a playlist, and Library otherwise. `navigation.ts#stepBackFromPage`
chooses that domain fallback and delegates traversal to the history controller's
`stepBackOr` / `stepBackOrGoTo`. Cold Settings replacement is counted by the
controller; library walls restore their stores through the private
`openListOverPage`. Cold song Back uses `backToCollection`, whose promise awaits
the guarded replacement when it executes. Both song traversal and fallback reuse
the existing dirty-draft question; a parked action resolving does not mean the
person has agreed to leave. 🔍 on every page
opens the one search, `RailSearch`, in a sheet. The Library and the Playlists page carry the brand
and a 44px account circle at the right edge (the desktop: top right of the main area). Its menu
(`AccountMenu.svelte`, songmaker's trigger around the design kit's `AccountMenu` panel) holds the name (opens `/api/auth/me`'s `account_console_url` in a new tab),
Settings, the theme choice (Follow system, Light or Dark: the choice is the person's, kept on their account and copied into the browser so a page paints in it before the server answers; with no choice the page follows the device; a pick saves at once and returns to the previous choice if the save fails), Log out and a quiet row of legal links; the song carries its title,
share and song menu instead. Choosing
Settings in the account menu while `/settings` is already on screen only
closes the menu.
In the LIBRARY and PLAYLISTS groups the word is a link to the group's own list
page (`/library`, `/playlists`) and the caret beside it is the only fold control
(#1354 rule 40); there is no "All albums" row. On its own page a group is
the current page and opens (`1354_rule_40` in `docs/navigation.md`).
`RailLibraryGroup.svelte` is the LIBRARY group: it
loads every album route-independently (`ensureAllAlbumsLoaded`, #304) and
lists all of them, each expandable one level into its own tracks (a
takes/pick summary per row, an equalizer marking the one actually playing, a
violet `--accent` left bar marking the selected track). The row of the album
or playlist whose own page is on screen is the current page
(`aria-current="page"`): a violet `--accent` bar with a stronger tint and a bold
name, which tell it from the selected track and outrank hover, styled once in
`RailGroup.svelte` for both groups (#1371). The
wall and Home keep the last-open collection but mark no row. That row scrolls
into the rail's view (`revealOpenRailItem` in `rail-item-selector.ts`) each
time it becomes shown — a navigation, Back, a reload, its group opening, a
search clearing — once the group has finished opening, and not again while it
stays shown. The open album's row and its
selected track pre-expand automatically on entry without overriding a later
manual collapse. There is no Studio/Listen mode split and no third library
tab for
Shared. Home (`LibraryHome.svelte`, `/`) is its own page: the head "Home" and
Listen (`HomeListen.svelte`: up to three Library rows from the shared
`stores/libraryOrder.ts` Listen read), with no wall. Listen retains rows when
offline and offers Retry when its first read fails. The live collection stores
hide deleted or archived places; restoring an album reveals its retained row.
Write (`HomeWrite.svelte`) follows Listen, showing the server's three distinct
worked songs through `stores/libraryWrite.ts`. Its Library rows and pencils
open the editor, with album context, work kind and relative time. Mount reuses
a fresh document-memory answer; foreground and reconnect explicitly invalidate
and refresh it. Subscriptions belong to the mounted surface and are cleaned up.
Cached rows (including empty results) survive failed refreshes; a failed first
read offers Retry. Removal excludes stale in-flight answers until they settle;
Undo consumes recognition separately and requests an authoritative fresh read.
Confirmed logout/session loss replaces the document; Write has no persistent cache.
Both lists render through `HomeListSection.svelte`, which owns the heading and the
loading, failed (with Retry), empty and rows states; each list keeps its own reader.
Home's head line holds the one + New (`NewPlaceMenu.svelte`: the button, its
Album · Playlist popover and the inline card that unfolds under the head) at
both widths; the desktop Library and Playlists heads mount the same component,
the phone's list heads do not (#1354 rule 14, #1529).
`LibraryWall.svelte` (the main-area library browser, `/library`) shows one wall
of albums alone, without Listen
(`kind="library"`; the Playlists page mounts the same component as
`kind="playlists"` for a wall of playlists alone), with no filter chips
(#1102; `1354_rule_7` and `1354_rule_9` in `docs/navigation.md`). The head line reads the page
name and its count once loaded ("Library · 12"), then one switch, A–Z · Last
played, and on the desktop the + New menu; an empty wall says so in one line:
on the desktop, where the head carries + New, "No albums yet. + New makes one."
and "No playlists yet. + New makes one."; on the phone, which has no + New in the
head, the line points to Home's + New ("No albums yet. + New on Home makes one.",
"No playlists yet. + New on Home makes one."). The rail's groups stay with 0
items. A first visit opens in A–Z and the choice is
remembered on this device (`libraryWallOrder` in `stores/ui.ts`; a stored
order it does not know, such as an earlier Recent or Added, opens in A–Z).
A–Z compares titles ignoring case and accents and
reads numbers by value, so "Demo 2" precedes "Demo 10" (one
`Intl.Collator` per language in `utils/recency.ts`, comparing in the page's
language, which `utils/page-language.ts` reads from `<html lang>`); Last played is the rank
`/api/library/listen` gives each place, read in pages of 200 until a short
page, so every place the viewer listened in is ranked by that one listen fact
and there is no second rule (a place the viewer never listened in has no rank
and waits at the end in title order). One owner, `stores/libraryOrder.ts`,
holds these comparators and the Last played ranking; the wall and the rail's
albums and playlists (desktop rail and library walls) all ask it, so the switch
reorders both at once. It starts one Listen read per page load however many
readers ask. Under Last played a page holds its places back until that read
answers (the wall shows the loading word, the rail groups stay empty) and falls
back to A–Z if the read fails. The player calls `outdateLastPlayedRanking` once
a listen's POST has resolved, so the next showing of the wall reads again; a
restored take records no listen and outdates nothing. Each tile's second line
follows the order: the size under A–Z, the last listen under Last played (the
size for a place never listened in). Back or ‹ from an album's or a playlist's
page lands the wall at the scroll its entry kept, and on the phone the row of the place just left
lights up once (#1354 rule 12): `setLibrarySurface` remembers the place when the
wall replaces its page, `takePlaceReturnedFrom` hands it to the one showing of
the wall, and the first `LibraryRow` to show that place tints it for a moment (a
still tint under `prefers-reduced-motion`) and reports it lit, which spends the
light for that showing, so a remount of the row never repeats it. The light
also follows the rail's Library link, and Back from a song page lights that
song's album. The desktop tiles land the same way without the light. The wall
moves `scrollTop` only when it is not already at the anchor, so the anchor its
own scroll reports never cuts into a momentum scroll. The wall sorts the
complete set from the same route-independent loader the rail uses
(`ensureAllAlbumsLoaded` in `stores/libraryData.ts`). A browse reset, which
history navigation (Back and Forward, an address, returning to the
wall) and a live stream reconnect run, reads only the first album page; once
a surface asked for every album, that page refreshes the albums it holds and
the rest stay (`resetAlbumList`), so neither surface shrinks to one page and
no navigation reads every album again. Navigation therefore never removes an
album, and albums changed on another device past that first page show their
change only later: a stream snapshot that follows a gap (a resync, or a
bootstrap after a failed one) reads every album again and replaces the list
(`rereadAllAlbums`), so one deleted or archived elsewhere leaves then or on
the next page load.

An open album has an address of its own, `/album/<slug>` (issue #269; album
ids are already readable slugs), an open song one segment deeper,
`/album/<slug>/<song-slug>` (issue #275; songs carry their own album-unique,
DB-enforced slug — issues #272/#274), a selected take one segment deeper
still, `/album/<slug>/<song-slug>/take/<n>` (issue #281), where `<n>` is
`generation_number` — the number the surface already shows the person ("Take
3"), never the generation's uuid — and an open playlist an address of its
own, `/playlist/<slug>` (issue #286, #265's S5 and last new address of the
chain): a sibling of `/library`, not a segment under `/album/<slug>`, since a
playlist has no album to nest inside — its `slug` follows the album
precedent (a globally unique column, reserved via `unique_playlist_slug` in
`api_helpers.py` under its own advisory lock, `AdvisoryLock.PLAYLIST_SLUG`) rather
than a song's per-album one. The Playlists page has an address of its own as
well, `/playlists` (#1402): the wall of playlists alone, which the library
shows as its `playlists` surface beside the wall's `browse`; it names no
resource, so its route resolves nothing and states no verdict. Home and the
Library are two addresses as well (#1506, #1354 rule 31): `/` is Home, with
the library's `home` surface, and `/library` is the wall, with its `browse`
surface; neither names a resource, `/library/x` is `external`, and
`routes/addresses.ts` is the one owner of both paths. All seven of `/`,
`/library`, `/playlists`, `/album/<slug>`, `/album/<slug>/<song-slug>`,
`/album/<slug>/<song-slug>/take/<n>` and `/playlist/<slug>` sit inside the
`routes/(library)` route group, whose own
`+layout.svelte` mounts `components/LibraryWorkspace.svelte` — the bootstrap
gate and the surface switch — exactly once for as long as the browser stays
on any of the seven; the route files underneath are thin, each
resolving its own address and rendering only an overlay (loading / unknown /
unreachable) stacked over the standing workspace while it does. A crossing
between any two leaves the workspace and everything under it
(`SongDetailView` included) mounted, as it does the sync stream
(`routes/+layout.svelte`, next paragraph). The outer
`routes/+layout.svelte` still owns the live event stream and the history
listener, so swapping between any of the seven addresses neither rebuilds the
workspace nor re-runs its bootstrap, and it starts the stream only for a
signed-in browser on a library route — the reach the workspace page had when
it owned this; Settings, login and the share pages leave it off. The
workspace itself gates on `resourceSync.ready` rather than on a promise
resolved once per mount, so a mount that finds the stream already live
(returning to the library after leaving it) shows the library on its first
frame. Navigation follows the same flag (`followLibrarySync` in `stores/navigation.ts`, on the ready edge `onLibraryReady` in `stores/libraryRecovery.ts` owns): the landing handler attaches with the first ready of an activation, and every later ready (a Retry, a restart) restores the standing song's context. `libraryRecovery.ts` is also the one owner of what a Retry does while the library load failed (`libraryLoadFailed`): the rail's Retry and an address's Try again go through `retryLibraryOr`, which retries the sync only, and a failed address re-runs itself on the ready edge (`reloadWhenLibraryReturns`), so the rail, the workspace and the address come back together. `libraryHistoryUrl` in `stores/libraryContext.ts` maps library state to
one of the seven: an open song addresses `/album/<slug>/<song-slug>` once the
song's slug is known from `songList`, a selected take addresses one segment
deeper still, `/album/<slug>/<song-slug>/take/<n>`, once that take's
`generation_number` is known among the song's loaded generations — a take
selected before its number is known keeps writing the `?gen=…` appendage
until it is. A song opened by id alone (a search hit or a playlist row) is
in no list yet, so while it loads the address keeps the standing path; once it
has loaded, the entry takes the song's own address (`settleSongAddress` in
`navigation.ts`), unless the user has moved on meanwhile. An album that is the
visible surface but has no song open addresses
`/album/<slug>`, an open playlist addresses `/playlist/<slug>` once its slug
is known from `playlistList` (`openPlaylist` in `navigation.ts` awaits
`ensurePlaylistsLoaded` before pushing history precisely so this is already
true by then; a playlist opened before its slug is known falls back to
`/library` rather than a broken address), the Playlists page addresses `/playlists` whichever collection
stays the rail context behind it, Home addresses `/` and
the wall `/library`, and an album or playlist that is only the rail context
behind either stays on that address (only an album's own detail addresses
`/album/<slug>`). Home's route calls `openHomeAddress`, which replaces a foreign entry with `/`, dropping any query; the Library's route ignores one.
`isLibraryWorkspacePath` still counts all seven by pathname (every address
`libraryRouteShape` in `routes/addresses.ts` gives a library shape) rather
than by the route group, since `routes/+layout.svelte` sits outside
`(library)` and needs the same seven addresses for its own, separate reach
decision (starting the live event
stream) — the only remaining reader of it: #264's own guard,
`ensureLibraryWorkspaceRoute`, forced every collection/song open onto one of
these five paths before writing its history entry, which S7 proved
redundant and removed once `writeLibraryHistory`'s own crossing check
(`libraryRouteShape`, below) covered leaving *any* non-library route,
Settings included, not just crossing between two library addresses — see the note
on `LibraryRouteShape`'s `'external'` shape in `routes/addresses.ts` for
why that shape has to exist for the guard's removal to be safe, and
`navigation.test.ts`'s "opening a collection from off the library route"
suite for the per-entry-point proof. A cold tab opened on an album, song,
take or playlist address resolves it against the API first (`openAlbumAddress`
/ `openSongAddress` / `openTakeAddress` / `openPlaylistAddress`): an unknown
album slug, an unknown song slug within a known album, an unknown take number
within a known song, or an unknown playlist slug is stated as such — the song
case links back to the album, the take case links back to the song, never to
the Library or Home — instead of falling back to the wall, and a known
address is written into the library's own restore state, so it is restored by
`hydrateLibraryFromHistory` — the same path a reload and Back take — and stays
present even when it is not on the first browse page. Resolving a take number
needs every one of the song's generations loaded, not just whatever the
album/song listing carried along, so `openTakeAddress` runs
`ensureGenerationsLoaded` (`stores/player.ts`) before it looks for the number;
`openPlaylistAddress` has no such second lookup — playlists carry no
pagination, so resolving the slug against the one list call either finds it
or the address is unknown. A cold tab on `/`, `/library` or `/playlists` looks nothing up:
`openHomeAddress`, `openLibraryAddress` and `openPlaylistsAddress` (one private
`openSurfaceAddress` behind the three) only write the `home`, `browse` or
`playlists` surface into the restore state, unless the entry a reload came back
onto already shows it, and they leave the listing to the live stream's snapshot
(a cold tab loads it once, not once for the address and once more for the
snapshot). An entry a tab kept with `{browse}` at `/`
reads as Home: `libraryHistoryEntry` is the one
reader of every entry, the current one and the one a popstate lands on alike,
and the address the entry stands at decides what it says (`entryForAddress`),
so the entry keeps its collection and loses only the wall's scroll, in whichever
order the route and the live snapshot finish. A later Back or Forward through
it reads Home too; only `currentLibraryHistoryState()`'s held write, a `{browse}`
push to `/library` whose address has not moved yet, is read as written.
`manifest.webmanifest` keeps `"start_url": "/"` as the one static exception to
`routes/addresses.ts` owning both paths: JSON cannot carry a comment, the value
is Home by rule 31, and `server.py` and the service worker hold no route list
that could follow `HOME_ROUTE_PATH`.
The root static files of the build (favicon, `robots.txt`, manifest, icons, service worker) are one
table, `ROOT_STATIC_FILES` in `constants.py`, with their media types: `server.py` serves each from it,
and the rate-limit exemption reads the same paths. A missing file answers 404, never the SPA shell.
`writeLibraryHistory` in
`stores/libraryContext.ts` is the single owner of every library history
write, and every write goes through SvelteKit's router (issue #1165), so each
entry carries the router's own place in history and Back or Forward between
the library and any other page — Settings included — navigates instead of
only moving the address bar, provided the page was pushed onto a library
entry rather than written over a history layer's (`openAppPage` waits for
pending history steps to land; see "Back closes the open layer first"). A write that crosses between two route files is
a navigation: `goto`, carrying the library as its page state
(`App.PageState.library`). The library shows the new page the moment its
stores change, while `goto` writes its entry only once the route has loaded, a
task later, so a crossing pushed from a library page first installs its entry
by shallow routing and its `goto` then mounts the route by writing that entry
over again; otherwise a Back pressed in between skipped an entry (album, song,
Back showed the wall). A mount is no queued step: a newer navigation
supersedes it and a Back aborts it, so a song tapped while its album's route
still loads installs its own entry at once too, a crossing queued behind a
step back (Go to song leaving a history layer)
installs its entry the moment that step lands, and a write that keeps the
route meanwhile re-issues the mount for the entry now standing. Such an entry
shares the navigation index of the library entry under it, so Back and
Forward between the two are shallow and keep the mounted route. An address
its route states as unknown or unreachable, or one still loading, has written
no library entry, so a crossing from it stays one `goto` push with its own
navigation index, and Back onto it loads its route again and states the
address once more instead of showing the wall. The frequent
same-*shape* churn — filter, sort,
scroll, search cursor, another song of the open album (#275), another take of
the open song (#281), another open playlist (#286), a history layer over the
library — is shallow routing (`pushState`/`replaceState` from
`$app/navigation`): it loads no route. The router writes the entry once it has
resolved the route, within the task, because routes resolve on the client and
there is no reroute hook (a hook or server-side resolution would break that,
and with it #1263). Until
then the history controller answers where history stands from what it wrote,
and it issues its next write, navigation or step back only after the write
landed. `libraryRouteShape`
(home / library / playlists / album / album-song / album-song-take / playlist / external) is what
the crossing check compares — only the route-file depth decides a crossing,
never which resource the address names, and `/playlist/[slug]` is one route
file whichever playlist it names. The eighth shape, `external`, is everything
outside the seven library addresses, so leaving Settings, login or a share
page always crosses; it is what let issue #265's S7 delete
`ensureLibraryWorkspaceRoute` (#264's separate guard). Shallow routing keeps
the page's route and `page.url` where the last navigation left them, and an
entry it writes remembers that page: Back onto it from another page loads
that page's route, whose params can name a page the address bar does not
show (a second album opened over the first, then Settings, then Back). The
address resolvers (`openAlbumAddress` and its siblings) therefore apply an
entry history stands on as it stands when it already opens the address, and an
address route whose mounted URL history has left resolves nothing. Nothing
reads the library from `page.state` or `page.url`: `onPopstate` unwraps the
entry it lands on with `libraryHistoryEntry`, and every other reader asks
`currentLibraryHistoryState()`. A 10-song Next sweep writes one
`replaceState` per step and navigates never, so the layout and the address
pages do not re-render for it. SvelteKit's start writes its own entry over
the one a page loads onto, dropping the library a reload comes back to, and
shallow routing may not run before that start is over: `libraryContext.ts`
reads the entry's library once while the router loads it;
on the router's first navigation, which `afterNavigate` in
`routes/+layout.svelte` reports to the controller through
`stampNavigatedEntry`, the history controller keeps history from coming to
rest until that start has finished, and the same report calls the callback
`restoreLibraryHistoryOnRouterStart` returned, which puts the library the
entry carried back onto it unless a newer write gave the entry its own.
Crossing writes are asynchronous and therefore serialized, and
`currentLibraryHistoryState()` — not `history.state` — answers what the entry
will be (the held reload state included), so a caller that writes twice in a
row (open a song, then pin its take — itself a second crossing, queued behind
the first) is not read against a stale entry. A rename changes a song's or a playlist's slug
server-side (`unique_song_slug` / `unique_playlist_slug` in `api_helpers.py`);
the song view's own rename call writes the renamed song back into `songList`
like any other song edit, and a slug-only change on the currently open song is
what pulls its address along (`navigation.ts`, `syncSongAddressToRename`) —
this also covers a rename while a take of that song is addressed, since
`isSongRoutePath` reads true one segment deeper too — and `syncPlaylistAddressToRename`
mirrors this for the currently open playlist, subscribed to `selectedPlaylist`
(derived from `playlistList` + the open collection) rather than a song-list
upsert, since a playlist rename already writes its own row back into
`playlistList` via `updatePlaylistInList`. An ordinary edit (lyrics, prompt,
cover, entry reorder) does not re-touch either address.

The single source of navigation truth for "what collection is open" is the
leaf store `stores/collection.ts` (`openCollection: {kind: 'album'|'playlist',
id} | null`), which nothing but `openAlbum`/`openPlaylist`/history restore in
`stores/navigation.ts` and `loadPlaylistDetail` in `stores/playlists.ts`
write. `playlists.ts`'s `selectedPlaylistId` is derived from it, not
independently writable. Opening a song — whatever the entry point (rail row,
search hit, history restore) — always leaves the rail
context pointing at that song's album: a module-level subscription in
`navigation.ts` sets `openCollection` to the song's album whenever it doesn't
already match, so the album is never unreachable while a song is open (the
#93 defect this shell replaces). `selectedAlbumId` in `stores/player.ts` is a
separate, narrower concept — the open *song's* album, used by the editor and
queueing — never written from `openCollection`.

A collection interior (`AlbumDetailView` / `PlaylistDetailView`) shares one
header, `CollectionHeader.svelte`: cover, title, subtitle, a primary Play
action, and a single `…` menu (`CollectionMenu.svelte`). `CollectionHeader`
itself is a thin wrapper around `CollectionHeaderFrame.svelte` — the
presentational cover/Play markup with no store or auth coupling — so the
share surface (below) can reuse the identical frame with a plain title in
place of `EditableTitle`/`CollectionMenu`. There is no visible
Share icon — the menu's first line names the object ("Album · <title>" /
"Playlist · <title>"). The album menu then has exactly six rows, each a
bare verb with one icon: Edit details · Cover · Add to… · Share · Archive ·
Delete (red, last). Edit details opens `AlbumMetaEditor`
in place of the title, where title, subtitle and year change together;
Cover opens the album's cover editor (`AlbumCoverEditor`) in place of the
cover, which owns upload, suggestions and removal. One store,
`stores/coverActivity.ts`, owns the open album's cover state for both the
editor and the mark on the closed cover (a ring and the time while a
suggestion runs, "● n waiting" while unused ones wait until USE, Upload or ×
discards them). It reads the server's state when the album page opens, when the
page returns to the foreground, when the editor opens or closes, when a run ends
and after a discard, never
by polling, so a second tab or device sees the same run and its time. The
playlist menu has five rows: Rename · Cover · Add to… · Share · Delete (red,
last). Cover and Add to… swap the same popover's content, as the album's Add
to… does: Cover into Upload… and, once a cover is set, Remove cover; Add to…
into `AddToPicker`, which offers the other playlists and New playlist…. A
choice calls `POST /api/playlists/{id}/entries/playlist`, which checks both
playlists' ownership, appends the source's playable entries to the chosen one
in order and answers as the album's add does (`AddEntriesToPlaylistResponse`:
the count added and the songs skipped with a reason; an entry whose song is in the
trash or whose album the person cannot open is left out, neither added nor counted). Both adds share one
append in `db/queries/playlists.py`, which locks the takes through `lock_takes`.
The Share row is a 44 px menu row that
shows its state ("on"/"off", a link or share icon, `aria-pressed`); it and
the song and take menus' Share rows all call the one toggle, `createShareToggle` in
`stores/shareToggle.svelte.ts` (unshare, share and copy the link, toasts, the
busy guard), so none of it is reimplemented; a playlist's Rename forwards to
the same `EditableTitle` click affordance the title itself uses
(`EditableTitle` exposes an imperative `startEdit()` via `bind:this` for
exactly this). Under the title
the header reads how many songs the page lists; it carries no breadcrumb and
no shuffle, because shuffle is the player's (#1354 rule 24), and its Play
turns that shuffle off to play from the top. Every song box on both pages is
one component, `SongRow.svelte`, which imports no store: a tap anywhere on
the box plays it in place, and its `✎` opens the song in the editor
(`selectSong`), the one way from either page to the editor; a surface
without the editor passes no `✎`. An album row's `⋯` follows its `✎` and opens
the one `SongMenu` for that row's song (no Save version); Rename turns the row's
title into the one inline `EditableTitle` field. `stores/songActions.ts` owns
rename, share, add to a playlist and delete with undo for the editor and the
album rows alike, and the move flow (`stores/songMove.ts`) acts on the song it
is given, never on the open song. An album song plays through
`playAlbumSong`, which starts the album at that song with the whole album
queued around it — Next continues in album order, or in the player's
shuffle when it is on — and an album song with no take yet opens the editor
on the tap instead (#1354 rules 22–23). A playlist row is a take and plays
through `playPlaylistEntry`; it shows the take's duration and version and a
`★` when it is that song's picked generation
(`PlaylistEntryResponse.version_number`/`is_picked`/`audio_duration`, sourced
from the entry's generation and its version), and its `…` menu carries Move
up · Move down · Remove from playlist. `SongDetailView` shows a
`Breadcrumb`, `Library › <album title> › Track <n> of <m>` (falling back to
the song's own title when it is not part of a countable album track list);
each crumb before the current one is a button that jumps straight back to
that level (`openLibraryWall` / the open collection).

`PlayerBar` is transport-only: shuffle, prev/play/next, a 44px cover,
title/subtitle, the seek bar, and a "Now Playing" word-button with an
up-chevron. That button is a dialog trigger while Now Playing would open full
screen and a plain disclosure toggle while the docked panel is showing —
pressing it again puts the panel away (issue #140), which is why
`TransportBarFrame` takes `nowPlayingDocked` and drops `aria-haspopup` for it.
The bar itself steps aside under the full surface on every viewport: "one
player, never two" means the full-screen Now Playing carries the only
transport, so `PlayerBar` renders no `TransportBarFrame` while
`nowPlayingSurface` is `'full'`. `--player-height` is the single fact behind
that: it means "the room the transport bar takes right now", and `app.css`
owns every one of its values — the resting 88px, the 64px compact/coarse
overrides, and `html[data-transport-bar='hidden'] { --player-height: 0px }` for
while the app's bar is hidden. With phone tabs mounted, `--shell-bottom-offset`
is `--phone-tabs-room` (54px plus the safe-area bottom), and
`--transport-safe-area-bottom` becomes zero: the tabs own that inset once.
Without tabs, the transport owns the inset. The layout's hidden attribute
excludes public routes, even with retained signed-in/player state.
Tabs and transport step aside under the full surface, or while a field has
focus on the phone and the keyboard takes the bottom. That last rule ties with
`html[data-pointer='coarse']` on specificity and wins on source order; `+layout.svelte` owns only the attribute it keys on. Everything that reserves space for the bar — the shell
rows, `ToastContainer`, `LibraryQueueFeedback`, the editor's bottom padding,
the collection views and Now Playing's own sheet — follows from it instead of
carrying its own exception. A share page keeps its bar and never carries the
attribute, so `SharedFooter`'s `var(--player-height, 88px)` stays as it was;
a shared song or take has no bar at all, and its page sets
`--player-height: 0px` on itself. Because the bar unmounts, it cannot own the Web Audio graph: an `<audio>` element can be passed to `createMediaElementSource` exactly once, and closing the context that owns that source routes the element's output into a dead graph for the rest of the session — playback that still reports itself as playing but makes no sound. `audioPlayer.svelte.ts` therefore owns the context and the analyser for the elements' whole life (`getAnalyser`, `resumeAudioGraph`, closed only in `destroy()`, built lazily so a device that never draws a visualizer never routes its audio through Web Audio), and `TransportBarFrame` only borrows the `AnalyserNode`. The player holds two elements, an active deck and a standby deck, each with its own `MediaElementSource` into the one context: `preload(info)` loads the standby, and `load()` promotes it without waiting for `canplay` when it holds exactly the requested URL with future data, so the analyser carries whichever deck is playing. A take loaded without saying whether to play starts playing, a take preloaded before anything played is promoted like any other, and a take whose element cannot tell its length shows no length until it can. A play request refused after the take was unloaded leaves the player idle. The transport chrome and visualizer live in `TransportBarFrame.svelte`, a
presentational component driven by props plus the `audioPlayer` singleton
directly (never a store) — `PlayerBar` supplies the app's idle-state copy,
store-derived prev/next, and its own media-session position/playback-state
wiring; the share surface's `SharedCollection.svelte` drives the same frame
from its own `SharePlayback` owner instead, with no media-session wiring of
its own. `idlePlayTarget` (in `stores/player.ts`)
now takes the single `openCollection` instead of the old
`albumId`/`songId`/`playlist` tuple, so a song open inside an album keeps
that album as the idle Play target instead of falling back to the library
pool. A playlist opened while its detail is still loading stays the idle
target too: Play joins that load (`loadPlaylistDetail`) and starts the
playlist once it arrives — never the library, never the list just left. Per-track queue-skip feedback (`LibraryQueueFeedback`) and the take-pool picker
live inside the `NowPlaying` surface, not the bar; shuffle is transport and
sits in the desktop bar and in Now Playing (issue #141), labelled from the
single `shuffleLabel` derived so the two can never disagree about the scope
they would shuffle. At ≤640px viewport width or any coarse pointer, the bar
collapses to one 64px mini-player row (issue #1058): cover and title with a
source line ("from Nightdrive") form one button that opens Now Playing, then
Previous (44px) · play/pause (48px, exactly centred in the bar) · Next
(44px), and the empty right side is a second, pointer-only tap target for
the same action. When playback fails, that right side also says why
("Playback stalled. Press Retry."), because the line under the title has no
room left for it; the title button names it in its description. The phone bar has no shuffle, no Now Playing chevron and no
seek timeline — the timeline becomes the decorative `.mobile-progress` line
along the bar's top edge. The source line reads `playbackSource` in
`stores/queue.ts`, the one owner of "where is this music from": it follows
the player's queue context, never the page that is open, and a library queue
has no source, so the bar keeps the take line there. `NowPlaying` reads the
same derived store. In `NowPlaying` the keys P and K pick and keep the playing
take through `togglePick` and `toggleKeep` of `stores/takeActions.ts`, like the
judging card's two buttons, whenever no text field has focus; they never move to the next song. `PlayerBar` tracks this breakpoint in script via
`subscribeCompactLayout` (its own media string, not the shared 768px
`COMPACT_LAYOUT_MEDIA`) and applies one `.mobile-transport` class, rather
than duplicating the ruleset under both a `@media` block and a
`[data-pointer="coarse"]` selector. The Search sheet and
`CollectionMenu`'s dropdown share one focus trap, `lib/utils/focus-trap.ts`
(Escape closes, Tab/Shift+Tab wrap at the edges).

**The queue is its own owner, separate from navigation.** `queueContext` in
`stores/queue.ts` is what is playing; the open album or playlist is where the
listener is browsing, and neither reads the other. A playlist queue therefore
carries its own `PlaylistQueueSource` (`{ id, title }`), captured when the
queue is built the way the album arm carries `albumId`, so leaving a playlist
mid-track cannot rename — or unname — the queue Now Playing is showing.
`playPlaylistFrom(playlist, startIndex)` is the one public way a surface starts
a playlist — a wall tile calls it directly, a row through `playPlaylistEntry`
or `playPlaylistEntryAndShowNowPlaying`, which both resume an entry that is
already loaded and never pause it — and it owns
the `setShuffle(false)` reset that makes a picked entry honest: a row means
"play from here", which no leftover shuffle from a previous queue may reorder.
The idle transport Play keeps its own path, since it must keep the listener's
shuffle setting. Navigation reads playback only through `idlePlayTarget()`
("what would Play start"), never as a queue.

**The queue names its next take once.** `adjacentQueueTake(ctx, current)` in
`stores/queue.ts` is the one decider of which take follows the current one:
Next plays it, the transport's Next button (`canPlayNextSong`) and Now
Playing's Up next (`buildQueueViewModel`) show it, and every queue load and
album rebuild hands it to `audioPlayer.preload`, so the standby deck is
already loading the next take while the current one plays and a track change
needs no network round trip before the next note. A queue wraps around; the
library window's last take is followed by the window's end and a one-take
queue by nothing, so both preload nothing and Up next shows nothing. An album
queue plays each song's pick: picking another take of a song still ahead in
it puts that take in the song's place and re-aims the preload; songs already
played keep their take. A tap on an editor take row starts a song queue: `songTakeQueue`
builds it from the song's playable takes in the take list's order (latest
version first, Imported last), the tapped one in play, and `adjacentQueueTake`
wraps it, so Now Playing shows the song once more as one quiet "again" line
after the last row. `playbackSource` names the song, so the Queue head reads
"from ‹song›". A tap says play from here: it clears shuffle, as a playlist
entry does, and a take archived or deleted since is skipped when its turn
comes. The take row has no queue of the library pool or album of its own.

**What was playing survives a killed page (#1187 P2).** `stores/playbackResume.ts`
owns one record per user on this device, `localStorage["playbackResume:<userId>"]`:
the queue the take plays from (song, album, playlist, or library pool and shuffle),
the song and take ids, the position in seconds and when it was saved. It is
written on a take change, on pause, when the page hides, and about every 5 s
of playback in between; the last save is kept in memory, so that rhythm reads
no storage per tick. A take is only ever saved under the user it started
under, a pause saves the element's own clock, and a take that ended leaves the
queue's next take (`adjacentQueueTake`) at 0; at a library window's end the ended
take itself stays saved at 0, since its next window starts from it, and when
nothing follows the current record is retired without suppressing later saves
in this tab or other signed-in tabs.
A take still loading, or failed to load, keeps the position its record
already holds, and a take the app holds no queue for yet (a restored one, or
one still playing while a library queue builds) keeps the queue its record
names instead of the library settings of the moment. Share playback is never saved.
Explicit logout retires the record, suppresses this tab’s saves, and writes a fresh
opaque marker to `localStorage["playbackLogout:<userId>"]`, even without a current
record. Only a changed, non-null local-storage marker for the matching viewer
causes another tab to retire recovery and suppress saves, without rebroadcasting.
Record removal alone is not logout. The next authenticated lifecycle permits
saving again; ordinary session expiry preserves recovery. This does not preserve
inactive checkpoints or protect pending writes from missed events. After auth, the `(library)` layout calls
`restoreLastPlayback()` in `stores/player.ts`: with nothing loaded, it fetches
the saved song, finds the take, and rebuilds the queue the record names around
it with autoplay off at the saved position: `playLibraryFromGeneration`, after
the device's library pool and shuffle settings take on the ones the record
names, since those settings build and save every library queue (they keep
them even when that restore then fails; the record came from this device), or
`startPlaylistQueue` on the fetched playlist, the same starts a tap uses; a song
queue is rebuilt from the fetched song with no further request; an
album take loads as a one-take queue of the song's album and gathers the
album's other takes (`gatherAlbumQueueAround`, a request per song) only once
it starts playing, so a reload costs one song fetch. The queue context is set
before the take loads, so the first save after a restore keeps the album or
playlist source, the transport shows the take paused, one tap plays it, and
its end plays the next take of the same queue, waiting for the album to be
gathered when the take ends first. A position in the take's last second, or
past its end, restores at 0, so Play does not skip straight to the next take.
A record whose song, take or playlist id is no UUID is read as nothing saved,
so it sends no request. A song the
server no longer serves (deleted, or not this user's: 404), a take deleted or
archived since, a playlist gone or no longer holding the take, a library pool
that no longer serves it, or a server out of reach restores nothing and says
nothing: no toast, no notice, no Retry.
`e2e/playback-restore.spec.ts` drives the reload on both shells.

Shared album and playlist streams release the request session before building
count-windowed snapshots. Admission in `queue_streams.py` caps measured audio
at six hours; a longer queue receives 422 rather than a shortened stream. A
take whose duration cannot be read refuses the shared stream with 422.
`queue_stream_takes.py` finds each take in the bucket first, else on the claim: a bucket take's
duration is its row's (unreadable exactly when the row has none) and ffmpeg reads it from a
temporary copy; a claim take is probed by reading it.
The ffmpeg timeout is 336 seconds, derived from that cap, the measured-rate
policy and its reserve. `tests/songmaker_cli/test_queue_streams.py` proves admission before
ffmpeg and request-session release through the shared builders;
`tests/songmaker_cli/test_queue_streams_refusals.py` proves the unreadable-duration
refusal.

`library_pool.py` owns the library pool that `GET /api/library/pool-queue` answers: the pool's
rule, its order, the bounded scan for playable takes (`LIBRARY_POOL_SCAN_LIMIT`, one more playable
take than a stream holds), and the per-user limiter that fails closed. It never builds a stream
and imports nothing from `queue_streams.py`; `.importlinter` proves the import rule, and
`tests/songmaker_cli/test_library_pool.py` and `tests/songmaker_cli/test_library_pool_scan.py`
prove the pool, the scan-window refusal included.

Built snapshots live in the object store's bucket (`SONGMAKER_S3_BUCKET`, reached
through `object_store.py`, the one module that owns boto3) under `queue-streams/` as
`<id>.json` and `<id>.mp3`, so every web process serves a snapshot whichever process
built it, and nothing of a snapshot touches the claim. A build renders the takes in a
temporary directory and puts the mp3, then the manifest, in the bucket; the web refuses
to start without the bucket name. The audio route streams the object from the bucket
with `Cache-Control: no-store` and forwards the player's `Range` header, answering
`206` or `416` as the store does. Redis keeps only
`songmaker:queue-stream:content:<hash>` (eight hours), which names the snapshot to reuse,
and builds of one content hash are serialised across web processes by a tandem lock that
the building process renews while ffmpeg runs, so a dead builder frees it within
seconds, and whose waiters poll; neither the builder nor a waiter holds a database
connection. A build reuses the unexpired snapshot Redis names for its content hash. A
snapshot lives eight hours. The sweep (in the maintenance loop, whose failure shows in
`/health/details`) removes
the objects of expired or unreadable manifests, then every object under the prefix of no
live snapshot older than 24 hours, then evicts the oldest snapshots once their audio
exceeds 1 GiB; a build's own new snapshot is never evicted. A lost snapshot is rebuilt
by the next request for its queue.
A store that cannot be reached (a refused connection, a timeout, a DNS failure) is
`ObjectStoreUnavailableError` of `object_store.py`; one handler in `server.py` answers it on
every route with `503` and `objectStoreRefusal.unavailable`, and the web starts and serves
everything else meanwhile. Readiness ignores the store, because every pod shares it. The client's bounds are named
constants in `object_store.py`: a short connect and read timeout and two attempts in all, so
a stalled store costs a request that much and no more; botocore's own default is a minute
for each.

A take's audio is read from the same bucket first and from the audio directory (the claim)
when the bucket holds no object of it. `audio_paths.py` owns the key, `files/` plus
the row's stored relative path, refused unless the path is canonical, `stored_objects.py` the
deletion of an object (free of the web layer, so `reference_audio`, which the scoring worker
imports, uses it without pulling in fastapi or PIL), and `stored_files.py` the answer: the
ownership or presentation check of the route comes first, then the path rule, then the
bucket, then the claim. The ranged store response is the one queue streams use too. A store
that cannot be reached is answered `503`, never from the claim, so every audio route is a
plain `def` that runs in a worker thread and a stalled store holds only that thread.
`tests/songmaker_cli/test_queue_streams_cache.py` proves each rule against a real
Garage, as `tests/songmaker_cli/test_object_store.py` does the adapter.

A playlist's playable check asks the same two places (`take_is_present`). Deleting a take
(`delete_take_files`) runs after the commit that deletes its rows and removes its files from
the claim and from the bucket; a file it cannot remove stays as an orphan its log names, and
no row is brought back. The take and version delete routes and the admin retention run pass
the web's store; the music worker holds none and passes `store=None`, which removes the claim
files only.

Covers and cover suggestions follow the same rules (`stored_files.py`). A cover lives under
its row's `cover_key` (`cover_object_path` in `covers.py`: the owner's id, the key, then
`original.*`, `card.jpg` and `detail.jpg`); `cover_file_response` serves it from the bucket,
else from the claim, and `cover_file_exists` makes the same check for the shared views. A
suggestion is read from the bucket, else the claim, by the route that serves it and by the
promote. `remove_cover_files` deletes the owner's whole prefix and
`remove_cover_suggestion_files` the named suggestions, in both places after the commit of the
row's change. `store=None` removes the claim files only: the music worker's expiry cron holds
no store, and the cover runner's staging reconcile and publish rollback remove suggestion
files that only the claim holds.

A reference recording follows the same rules: its audio route serves `files/` plus the row's
stored path (`{user}/refs/{name}`) from the bucket, else from the claim, after the ownership
check and the owner-path check; the web route deletes the object
(`delete_stored_file_object`) and `remove_reference_file` the claim file, both after the row's
commit, and `reference.deleted` logs the outcome of each. A voice sample has no serving route.
Copying a take into a
sample (`copy_take_file`) reads the take from the bucket, else the claim, and still writes the
sample to the claim; the sample delete route and a failed sample save (`delete_voice_sample_file`)
remove the claim file and the object, the route after the row's commit. The announced-reference
cron removes the claim file only.

A voice's adapter is a claim directory or an object. `lora_adapters.py` owns the claim's swap of
`lora/` with `lora.previous` and its recovery, and `surviving_adapter`, where a reader tries the
row's `storage_path` as an object key, then as the claim directory. The crashed-training
reconciliation asks it: an object keeps the voice ready with the row unchanged, no object leaves
the decision to the claim as before, and a store that cannot answer leaves the voice for the next
tick.

Escape and Back close the same thing (#1182): the topmost open layer — a
menu, picker, sheet, dialog, full Now Playing, the album
cover editor, Edit details, the co-writer's Memory. `lib/stores/layers.ts`
owns the one stack every open overlay holds a place on while it shows
(`holdLayer`, `historyLayerState`, `dialogHistoryLayer`), and
`closeTopLayer()` is the stack's own close. Escape asks it from two places
only: `lib/utils/focus-trap.ts`, whose trap claims the key when it closed a
layer, and the global listener mounted once in `+layout.svelte`
(`lib/utils/escape-level-up.ts#handleGlobalEscape`). Only with nothing open
does Escape move one level up: from Now Playing that is not a layer (the
docked panel, or a full surface the window narrowed it into) out of it, from
a song to that song's collection interior, from a collection interior to the
library wall, and a no-op at the wall. A text field's Escape closes the layer
it sits in but never moves a level up. A component with an Escape of its own
that is not a layer — clearing the rail search, cancelling a title edit —
calls `event.preventDefault()`, and both askers yield to that. No component
keeps its own Escape handler for its overlay; `aria-modal` stays only for
screen readers. The stack depends on nothing app-only, so the logged-out
share page holds its Now Playing on it too.

Library context — the open collection, filter, search, sort, loaded page,
scroll, selected song/generation — lives on its history entry, as the
router's page state (`App.PageState.library`, `kind: 'songmaker'`), so browser-back and the rail's Library link restore the
same view; the Library link always pushes a fresh entry showing the wall
while leaving the open collection in the rail (GitLab-style: it persists
until another collection replaces it). Legacy history blobs from the old
Studio/Listen section shape fail validation and fall back to the library
root.

| Layer | What | Key files |
|-------|------|-----------|
| Routes | Pages: the `(library)` route group (main view, album address `album/[slug]`, song address `album/[slug]/[song]`, take address `album/[slug]/[song]/take/[n]` — issue #281, playlist address `playlist/[slug]` — issue #286, one shared `LibraryWorkspace` mount — issue #276), login, setup, settings, public share pages (`share/[slug]`, `share/playlist`/`song`/`gen`) | `src/routes/` |
| Components | Editor (`components/editor/`: `EditorHeader`, `SongMenu`, `RecipeLine`, `RecipeTabs`, `WriteColumn`, `ListenTabs`, `TakesList`, `TakeMenu`), `ConfirmDialog` (generic Save/Discard/Cancel-style confirm), PlayerBar/`TransportBarFrame`, `NowPlaying`/`NowPlayingFrame`/`NowPlayingQueue`/`NowPlayingTake`, LibraryWall, `CollectionHeader`/`CollectionHeaderFrame`/Menu, shell/Rail, CoWriterPanel, `components/share/` (`SharedCollection`, `SharedFooter`), etc. | `src/lib/components/` |
| Stores | Reactive state: player, collection, libraryContext, navigation, editor, recipe, filter, jobs, auth, settings, ui | `src/lib/stores/` |
| API client | Typed HTTP client, mirrors `songmaker_cli.api_models` | `src/lib/api/client.ts`, `types.ts` |
| Words | The interface's texts: `catalogs/en.po` as source, `words/en.ts` and the server's `songmaker_cli/words.py` written by design-catalogs, read through `utils/page-words.ts`. The server decides the language and writes it into `<html lang>` (`page_language.py`, below); the root layout's `load` reads it through `utils/page-language.ts` once and loads the app's words and the design kit's words (`utils/kit-words.ts`, passed as `words` to every kit component) before any route renders; the kit's words never enter the catalog | `src/lib/catalogs/`, `src/lib/words/`, `src/lib/utils/page-words.ts`, `src/lib/utils/kit-words.ts`, `src/routes/+layout.ts` |

The API client and `types.ts` are the frontend's contract with the backend.
`scripts/generate_types.py --check` derives the browser-facing models from the
registered FastAPI routes' response and body annotations, follows nested
Pydantic models, supplements them with the exported `api_models`, and verifies
their TypeScript interfaces. The backend-only `/api/internal/` worker
protocol is the sole excluded route role. A routed model lives in `api_models/`
unless a named exemption in `generate_types.py` holds its package. The three
settings default routes return a bare mode-keyed map: a typed response would
serialize every unset field as null, and the frontend spreads saved defaults
over the builtins, so one saved knob would null all the others. When a routed model changes,
regenerate `types.ts` and run the check. The co-writer stream frames
(`ChatTurnFinalFrame`, the two error frames and the three stream events) are
songmaker's own exported models; `lib/api` declares no wire shape of its own: ESLint refuses a
hand-written interface or object type literal there that has a snake_case key.
The co-writer's answer arrives in pieces, and the bubble shows the round being written: the first piece after a tool call starts the text anew (`lib/utils/cowriter-stream.ts`), so the words shown at the end are the stored answer.
`CoWriterPanel.svelte` renders the chat through the design kit's `HelperChat` (messages, thinking line, tool-call rows, composer) and keeps what the kit has no seat for: its header with the conversations menu, the AI notice, the memory editor, the mention candidates, their keys and the bar (the kit draws the list), the problem line with its retry, and the reading-place memory.

`lib/api/` is the transport: it reports what the server answered. A 429 goes to
the `rateLimited` reaction that `routes/+layout.svelte` installs through
`installRefusalReactions`, and `stores/rateLimitNotice.ts` decides whether the
person hears of it (the generic throttle toast, once on screen, except on the
sign-in, session-check and cover-suggestion paths that show their own;
creating an album still gets both notices until #915). The layout installs while
its component initialises, before the first request, so a request sent any
earlier means moving the installation earlier too. A 401 outside the public share reads (`/shared/*`, which authenticate
nobody) goes the same way, to the awaited `sessionLost` reaction, and
`stores/auth.ts` decides that the session ended (#925). A lost session on a
non-public page navigates the whole window to `/auth/start?next=…`; the signed-out
page `/login` starts nothing by itself and the public paths never redirect.

Outside its `*.test.ts` files, `lib/api` imports only itself, packages,
`#lib/constants/`, `#lib/routes/`, `#lib/utils/recency` and `#lib/utils/page-words`, with no `.` or `..` path segment after a leading `./`,
and no `import()` or `import.meta`; `eslint.config.js` enforces it (#925 G2).

Only `lib/api/fetch.ts` calls global `fetch` or sends an `XMLHttpRequest` (`apiUpload`). Only `lib/api` opens a server stream (`openJobEventStream` in `lib/api/jobs.ts`, `openResourceEventStream` in `lib/api/resourceEvents.ts`), and nothing outside `lib/api` sends a beacon; other modules reach the server through a `lib/api` function. The named exceptions are `lib/services/audioPlayer.svelte.ts` for media reads (it hands the deck its fetch function), and `service-worker.ts` for its cache. A stream failure carries no HTTP status, so it reaches neither `sessionLost` nor `rateLimited` by itself: the stores keep each stream's reconnection, `stores/resourceSync.ts` asks its auth probe what a failure means, and `stores/jobs.ts` learns of a lost session from its REST re-read once a job's retry budget is spent. Tests may stub the network boundary. `eslint.config.js` enforces this, including the `window.`, `globalThis.` and `self.` forms (#925 G3).

The service worker takes its install list from `$app/manifest` (`immutable` and
`assets`, made root-absolute), its cache version from `$app/env` and `self` from
`$app/service-worker`. `immutable` holds only the non-inlined files under
`_app/immutable`.

Only `lib/history/historyController.ts` writes or traverses history: no other
module touches the global `history` or imports `pushState` or `replaceState` from
`$app/navigation` (`goto(…, { replace })` stays allowed). Tests may drive
and fake it; `eslint.config.js` enforces this (#1006 H6d). Only
`lib/history/routerHistoryState.ts` reads SvelteKit's private history-entry
record (`sveltekit:metadata`: its page state and place), and tests build such entries only through
`lib/test-utils/router-history-layout.ts`; eslint refuses a `sveltekit:`
literal anywhere else.

Frequent studio actions (theme toggle, pick/keep, playlist reorder/remove, new album/playlist, the Add to… picker's New playlist add, the co-writer conversation row's delete ✕) share the `[data-hitbox='frequent']` primitive in `frontend/src/lib/styles/hitbox.ts`. The visible glyph or inset face stays compact; the control's hitbox is 24×24px on a fine pointer and 44×44px when any pointer is coarse (including hybrid mouse+touch devices). Labelled controls (album/playlist header Play, the editor's Generate, the compact Edit | Co-writer | Takes tabs, Now Playing's Queue | This take tabs, the library search field) take the sibling `[data-hitbox='text']` instead: it raises the height to the same touch target and leaves the width to the label and the layout, since forcing the square would clamp a width the layout owns and `data-hitbox-face` — a fixed 24/44px box — cuts straight through a word (#163). A face is only ever drawn on an icon-only control. PlayerBar and the share surface's transport/Now Playing frames are out of this primitive's scope.

A selected song stays on `SongDetailView`, which composes the `components/editor/` set (epic #98 slice 2). One header row (`EditorHeader`) is identical in every state: cover, editable title, and `SongMenu` (Save version, which an album row's menu omits / Rename / Move › / Add to… / Share / Delete, Delete last and red; the Share row shows "on"/"off" like the album menu's) on the left — rendered, like `CollectionMenu`, through the shared `MenuPopover`, a fixed panel under its trigger that is clamped 8px inside the viewport, so a long title never pushes it off screen, and whose Rename leaves focus in the title field; the single `Generate` action on the right — never a second toolbar row, never a duplicate model/count control next to Generate. `RecipeLine` is the first element of `WriteColumn` at both widths: one closed line „Recipe ›“ showing no value, with a dot while any field differs from its standard (the model default — Auto for BPM and Duration — so the dot stays after Save version; `utils/recipe-standard.ts` is the one owner of "differs" and of the resets). It opens into `RecipeTabs` — Song (BPM, Duration, Key, voice, reference), Generate (model, takes per Generate) and Engine (Preset, DiT and LM groups) — where a changed field carries a dot and a ↺, each tab has Reset all, and a preset choice replaces only the Engine fields, never Voice or Reference; model, takes-per-generate, the repaint/cover source and the seed are session state in `stores/recipe.ts`; a take's Use seed (a row of its menu, in the editor or in Now Playing, which hands the take over to its own song) sets `seedFromTake`, shown as the `SeedChip` inside `GenerateButton` (`Seed · take N ×`), sent by Generate, Repaint and Cover until × or a song switch, and named on the task card; a take's Repaint or Cover opens `TakeTaskCard` under that take's row (`TakesList` mounts it and unfolds the version holding the take) on those same source stores, and its button starts the job through `runSourceTask` in `stores/generateAction.ts`, without opening the Recipe (the recipe has no Repaint row and the header Generate is plain: it always makes new takes from the recipe, also while a card is open); the card scrolls itself into view when it opens; version-scoped edits (lyrics, prompt, BPM, duration, key, generation params) stay in `stores/editor.ts`. Below that, `subscribeCompactLayout` (the same single switch used everywhere else) decides the Edit/Takes layout: desktop shows `WriteColumn` and `ListenTabs` (the tablist `Takes n | Co-writer`, whose Takes pane is `TakesList`) as two simultaneous columns; compact shows the three tabs `Edit | Co-writer | Takes (n)`, rendered by `DetailTabs` in the order `stores/libraryContext.ts#DETAIL_TABS` gives. In `WriteColumn`'s Write mode the Style and Lyrics fields are `editor/GrowingTextarea.svelte`: a native textarea over an `aria-hidden` mirror of the same text in one grid cell, so the field is as tall as its text and never scrolls inside itself — the page (`.editor-body` on desktop, `main` on compact) is the one scroller — and `[Intro]`-style section labels show in the accent colour in the mirror while staying plain characters in the textarea (the textarea's text is transparent, its caret is not, and both share font, padding and wrapping so the caret lines up). `stores/libraryContext.ts` owns which tab a song shows: a song opened for the first time this session (a newly created one included) lands on Edit, and each song remembers the tab last shown for it in an in-memory map for the session (`rememberedSongTab` / `showSongTab`), so Takes → another song → back lands on Takes again; there is no localStorage, so after a reload only the open song's tab comes back, from its history entry (choosing a tab rewrites the open entry in place, without changing the address), and every other song lands on Edit. History entries written under the older `write` name (and the pre-#100 `generations`/`chat`) restore as Edit, Takes or Co-writer. How many columns that desktop layout can actually stand up is a separate question, and the editor asks itself rather than the viewport (#185): everything under the header sits in `.editor-body`, a size container named `editor` (`container: editor / size`, because the Co-writer column is as tall as the body and sizes its transcript in `cqh`), and the write/listen pair goes two-up only above `@container editor (min-width: 680px)` — two 20rem columns plus their 1.2rem gap (659.2px), rounded up to a round 680. So docking Now Playing, which takes 400px out of `main`, costs the editor a column instead of pushing a take row's actions outside it, and no editor stylesheet asks the viewport anything but whether the shell is compact (`max-width: 768px`). The container deliberately starts below the header, which carries two `position: fixed` boxes — the song menu's `MenuPopover` layer (its transparent full-viewport backdrop and its panel) and the compact Generate bar — and keeps them outside it. As measured in Chromium a size container is not the containing block of its fixed descendants: the take menu's fixed panel inside `.editor-body` sits at viewport coordinates. The header instead keeps its room intrinsically, giving `.detail-identity` a flex basis so the views and Generate wrap onto their own line rather than squeezing the title box and breadcrumb to a sliver. On desktop the Co-writer is the second tab of the right column (`ListenTabs`, Takes first), so the left column stays the same growing document with the co-writer open or closed; the Co-writer pane is bounded to the viewport so its message list scrolls inside it and the composer stays on screen. The chosen tab is `detailTab`, the same store the phone's tabs use, so it follows a resize, is remembered per song and survives a reload, and it writes no history entry of its own. On compact the co-writer is the middle tab instead (#1016) — `SongPhoneView` renders `CoWriterPanel` in the tab panel under the song's one `PhoneAppBar` and the tabs, with Send as that tab's only primary and no Generate bar. The panel mounts the first time the tab opens and then stays mounted, only hidden, while Edit or Takes is shown, so its unsent draft, scroll position and a running turn survive a tab switch and no second reader on the running turn is ever opened; switching tabs rewrites the open history entry like every tab choice and adds no browser-history step. A hidden pane cannot scroll, so the chat takes its place again when the tab is shown: it follows the newest message — a reply that arrived meanwhile is in view — unless the musician had scrolled up to read, and then it stays where they left it (#1063). Pressing Send keeps focus in the composer, so on the phone the mini-player does not come back and move Send from under the tap. On both layouts `CoWriterPanel` heads the chat with one conversation line — the co-writer and since when the conversation runs ("Co-writer · conversation since Tue") — and its ⋯ menu holds New conversation, Memory (which opens the memory editor above the chat), and the conversation list to switch or delete (#1063, #1065); there is no second "Co-writer" title under the tab and no Memory row. Deleting a conversation from that list first asks "Delete conversation? This can't be undone." in the shared `ConfirmDeleteDialog.svelte`; Cancel and Escape keep it, only Delete deletes, every answer hands focus back to ⋯, and the row's ✕ takes the frequent hitbox, so it is 44px on a phone (#1072). While a memory proposal waits, ⋯ and its Memory item carry a dot and say "memory proposal waiting" in their names; Memory then opens with the waiting proposal above the memory fields, so it is in view without scrolling. Choosing a menu item returns focus to ⋯, the memory editor takes focus when it opens, keeps it after the last proposal is answered, closes on Escape without leaving the song, and hands focus back to ⋯ on close (#1069). A conversation without a message is named "new conversation" on the line and "New conversation" in the menu list, never a day. A turn that cannot run ends with the error frame's named problem (`ChatTurnProblemFrame.problem`) in `AgentProblemLine`, under the retained message: sign in again (a Sign in link back to the page, no retry), busy (Try again disabled while the service's wait counts down, shown at most five minutes), not enabled ("not available for you", no button) and unavailable (Try again). The line never contradicts the chat: it reads "new conversation" while the conversation is empty and "conversation since today" as soon as its first message is in the chat, before the conversation list has caught up; the menu names each conversation with the same English day form plus the time it started, so two conversations begun the same day read apart ("Conversation since Tue 10:00", "Archived · Sep 17 10:00"), with its message count ("4 msgs") beside the name, all from one formatter in `utils/cowriter-ui.ts`. The menu keeps one order however the server sorts its answer — the active conversation first, then the rest by when they started, newest first — so a re-read list never reshuffles the rows; its message counts are re-read after every answered turn, and the delete confirm names the conversation as its row does, "name · count" ("Archived · Sep 17 10:00 · 2 msgs"). The composer's one primary is a worded Send beside "Ask for a rewrite…". `TakesList` groups takes by version (newest first), shows a draft banner when the draft differs from the latest saved version, and a generating row while a `generate` job runs, labelled with the version actually generating (`song.version_count`, not the draft's next-version number); each take's ⋯ (`TakeMenu`) is the same shared `MenuPopover` dialog named "More" as the album and song menus — a fixed panel clamped 8px inside the viewport, so it is cut by no list and lands in the same place on every open — headed "Take · vN · k" over Repaint · Cover · Add to… · Share (one tap shares or unshares and the menu stays open) · Delete (last, red, behind its confirmation), each row 44px with an icon. An archived take offers Restore (`POST /api/generations/{id}/unarchive`) in place of Add to playlist and shows Share only while the take is shared, so it can still be unshared. The takes fold per version (`utils/takeGroups.ts` groups them, and the song's queue takes its order from it; `stores/takeFolds.ts` holds which are open): the latest saved version stands open under a head "v6 current · 3 takes" (with an "Open v6 ›" link when it holds a take, and the empty text when it holds none), and each earlier version is one row below "Earlier versions" — its number, take count with the archived ones named ("5 takes · 2 archived") and the album pick — that unfolds in place through a button with `aria-expanded`, with "Open v5 ›" beside it; imported takes fold as "Imported · n takes" with no link, starting unfolded only while no version holds a take. An archived take shows only where its version is rendered, as a compact row (name, duration, "archived", ⋯; in select mode the tick before the name). Folds belong to the song they were made on: they survive an unmounted list (the phone's Edit tab, the co-writer) and reset when another song comes on screen. A plain click or Enter on a provenance link unfolds the source's version, pushes one entry of the song at the take's anchor through `navigation.ts` (`jumpToTake`), and scrolls there, so the song stays open and Back returns to where the person clicked from; a modified click stays the browser's. While the list is mounted, the selection is a subset of the rendered takes (the current version's and those of unfolded versions): folding clears the ticks inside a version, Select all unkept covers rendered takes only, and Delete sends only rendered takes, checked at confirm time. Whether a take has a version is decided once, by `constants/now-playing.ts#takeVersion`, which the group key, the Versions list's take counts and Now Playing all ask. The version chip next to Lyrics (`editor/VersionsSheet.svelte`: `v7 ▾`, or `v7 · draft` once the draft differs or came from an older version, together with "Loaded from vN" until Save or Generate, even when that version's text matches the latest — `stores/editor.ts#isDirty`) opens the Versions list — a bottom sheet on the phone, a popover under the chip on the desktop, and a history layer Back closes (#1245) — newest first, each row with its take count, ★ when the album pick is among its takes, its date and first sung line ("No lyrics" when it has none). The editor body's size container would be the containing block of the layer's fixed boxes — the backdrop would dim only the editor and the popover would scroll and clip with it — so `VersionsSheet` moves the layer into `document.body` (`standInDocumentBody`). A row tap, the header's Open link, the take row's Open version and Now Playing's Open version row all go through the one `SongDetailView#onVersionClick`: over a draft holding changes no saved version has (`stores/editor.ts#draftHasUnversionedChanges`) it first asks "Replace your unsaved draft?" — a draft loaded from an older version and left untouched loses nothing and is replaced without asking — then `stores/editor.ts#loadVersionAsDraft` sets only the draft and keeps the latest version as `saved`, so Save or Generate makes the next version and the loaded one is never touched; nothing reaches the server, the "vN loaded · Undo" toast holds only until the next action, and on the compact shell the song switches to Edit. Opening the chip only sets that Undo aside (`setAsideVersionLoadUndo`): its toast leaves the screen and its countdown stands still (`stores/toast.ts#addUndoToast`, `UndoAction.setAside`). Closing the list without a load — a peek — or a load of the version the draft already holds, which changes nothing (no confirm, no new load, the list closes), offers the same Undo again (`offerSetAsideVersionLoadUndoAgain`) with the time its toast had left, still restoring the replaced draft exactly (#1296). Loading another version from the list retires it like any next action, and once the toast has timed out (`VersionLoadUndo.expire`) a later load that changes nothing raises no toast. Delete lives on the Versions row only (rule 10 of #1245, #1284): its trash hands the row, its take count and whether the pick is among them to `stores/editor.ts#versionDeleteRequest`, and `SongDetailView` asks — like the replace confirm, outside the editor's size container — "Delete v3 and its 4 takes?", adding "The album pick is one of them." when the pick goes too ("It is the album pick." for a single take), and one or two lines for what leaves the editor, decided by `stores/editor.ts#versionDeleteEditorLoss`: "Your unsaved draft goes too." when no remaining version holds the draft (and, as a second line, "Its lyrics leave the editor, which will be empty." when it was the last version), "The draft loaded from v1 goes too." when an untouched load's own version is deleted, "The draft loaded from v1 leaves the editor; v3 replaces it." when the next latest takes an untouched load's place, "Its lyrics leave the editor; v2 replaces them." when the latest is deleted while the editor shows it unchanged, and "Its lyrics leave the editor, which will be empty." alone when that latest was the last version; then it deletes the version with its takes through `handleDeleteVersion` — version numbers are never reused — and the list stays open on what is left; the take-group header carries no delete. A tap on a take row plays it and opens no Now Playing: `stores/player.ts#playTake` queues the song's playable takes behind the tapped one, a tap on the playing row pauses it, and the playing row shows the equalizer (see the click rule for rows below). Generate is enabled from the draft (unsaved lyrics/prompt), not the last-saved song, so a freshly written song can generate before its first save; `handleSave` and `handleDeleteVersion` in `stores/editor.ts` fail loud (reject instead of swallowing) so a caller — Generate, the song menu's "Save version", or the unsaved-draft guard below — never proceeds past a failed save. Switching or leaving a song with a draft no saved version holds (a rail row, previous/next, the breadcrumb, Escape, or the Library link — all routed through `stores/navigation.ts`) is guarded: the navigation is parked in `pendingDirtyNavigation` until `SongDetailView` resolves a Save / Discard / Cancel confirm (`ConfirmDialog.svelte`, a generic two-or-three-action dialog). `guardDirtyNavigation` in `stores/navigation.ts` is the sole gatekeeper for this — every entry point that changes `selectedSongId` (`selectSong`, `selectNeighborSong`, `backToCollection`, `openLibraryWall`, `revealPlayingSong`, and `openTakeVersion`) routes through it rather than re-implementing the check inline. It asks the replace confirm's own predicate, `stores/editor.ts#draftHasUnversionedChanges`, so an untouched load of an older version leaves without a question (#1296). Browser and phone Back/Forward ask the same question when they leave the song; one that lands on another entry of the song on screen, such as Back from a provenance jump, asks nothing and keeps the draft (#1143): `popstate` fires after the address has already moved, so a dirty draft writes the song's entry back on top of the one landed on and parks the step back onto that entry through the same guard — Cancel stays on the song with its draft, Discard leaves without saving, Save saves and then leaves, a failed save keeps the song (and so the dialog's owner) open with a toast, and Back never saves or discards by itself. The router may load the landing page's address route meanwhile (after a reload every Back or Forward is a router navigation of its own), so `applyLibraryHistory` holds every library restore until the song's entry is back (`holdLibraryRestoresUntil`) and drops an apply started meanwhile. Opening a song from the album interior (the track list, no song open yet) always pushes, since the visible surface changes from the list to the song editor. Once a song is open, selecting another song already inside the open collection (list clicks, previous/next) replaces the current song history entry. Previous/next keeps the active Edit/Takes tab — stepping through songs is scanning, not reopening — while a list click opens the song on its remembered tab, or Edit for a song not opened yet this session; selecting a song outside the open collection (a search hit, a deep link) pushes, since the rail context changes with it. Back from the second track of an opened album therefore lands on the album, not the wall. The song bar’s ‹ traverses to the prior page; on cold entry it returns to the open collection through `backToCollection` (or the wall if no collection is open). Go to song, the first row of an imported take's menu in Now Playing, opens the song on its remembered tab, pins the rail context to its album, and selects the playing generation. A take row is a body (play glyph, `vN · take k`, duration, score pill, expiry badge) and an action cluster (★ ♥ …; an archived take shows its name, duration, "archived" badge and ⋯ only), and only the body carries the row's own text: the row wraps the cluster onto its own line as soon as the body would be squeezed below its floor, so a tap anywhere on the row's text plays the take instead of toggling Pick or Keep — which is what a 320px row did while the 44px targets sat across its centre. The pill is the take's headline score: the listener's rating when they gave one, otherwise the highest-ranked automatic score the take actually carries, so a take that only some scorers have reached still shows what is known instead of nothing. `utils/scores.ts` owns that ranking as one table (`SCORE_METRICS`: rating, lyrics sung, dynamics, quality, enjoyment, coherence — never BPM, which names a tempo rather than a judgement) together with each metric's label and how it is written out, and both take surfaces read it: the row shows the first metric a take carries, `NowPlayingTake`'s Scores grid lists every one of them under the same names and in the same order (plus BPM, which colours itself from its deviation rather than from a threshold). The panel writes each score on the scorer's own scale ("87%", "8.15"); the pill, which shows a single unlabelled number, puts every metric on the same 0–100 scale (a 0–10 score ×10, rounded) — an 8.15 beside an 87 would read as the worse take — while `scoreColor` keeps judging the raw value against its own threshold. Settings and Admin use that same compact media: a one-control section/tab selector and stacked action rows, so every control stays reachable at 320px without sideways scroll. A document unload (reload, tab close, a history leave out of the app) with unversioned changes in the draft asks through the browser's own prompt (`followUnsavedDraftAtUnload`, #1006 H6f), which phone browsers do not always show.

**One click rule for rows (issues #140, #1010).** A row click does what the
row stands for; neither an album nor a playlist row carries a ▶ of its own. A
song row opens the editor — in the album interior (the album is the workbench)
as in the rail. A take row in the rail's open playlist, where it has no page of its
own to show the result, plays the entry *and* shows Now Playing on This take,
because judging a take is what such a row is for:
`playPlaylistEntryAndShowNowPlaying` in `stores/player.ts`. A row on the playlist
page plays in place instead: `playPlaylistEntry` plays from that entry, with the
rest of the playlist queued behind it, and leaves the listener on the page, whose
playing row and mini-player show the result. A row body never stops the music
there: the take a row stands for is left running and a paused one resumes where it
stands. An editor take row has no ▶ and opens no Now Playing: `playTake` plays
the tapped take and queues the song's others, a tap on the playing row pauses
it, the playing row shows the equalizer, and Ctrl or Cmd with the click ticks
the take for selection instead.
The docked panel is what makes the rule affordable on desktop — the take is
judged beside the playlist rather than over it; below the dock threshold Now
Playing takes the screen as before. Share pages stay play-only: a public listener has no editor and no
judging panel. Now Playing reaches the editor only through the rows of its one take menu
(Open version (Go to song for an imported take), Repaint, Cover, Use seed).

Now Playing (`NowPlaying.svelte`) has two surfaces and one instance, mounted by `routes/+layout.svelte`: **docked**, a `NOW_PLAYING_DOCKED_WIDTH_PX` (400px) flex column of the desktop `.shell-row` beside the rail and the workspace, and **full**, the modal surface covering the viewport. `stores/player.ts` owns which one shows — `nowPlayingSurface: 'closed' | 'docked' | 'full'`, with `nowPlayingOpen` derived from it — and `openNowPlaying` / `closeNowPlaying` stay the only entry points; `expandNowPlaying` / `dockNowPlaying` switch between the two desktop surfaces and remember the choice in `stores/playbackSettings.ts` (`nowPlayingDesktopSurface`, defaulting to docked), so the next open lands where the listener last was. Whether a docked panel fits is one fact, `nowPlayingDockable`, which the layout reports by reading `NOW_PLAYING_STACKED_MEDIA` as "cannot dock" — below the stacking breakpoint `NOW_PLAYING_STACKED_MAX_PX` (1099), or any coarse pointer, and there is no panel. Docking briefly needed a threshold of its own (1440) because the editor read the viewport: giving the panel 400px pushed a take row's Pick/Keep/… actions outside `main`, which is `overflow: hidden`, so they became unreachable rather than scrollable (browser gate, 2026-08-23). Since #185 the editor answers to its own width instead, so the cost of docking is a column it folds, and one width decides both — wide enough for Now Playing's three columns is wide enough to stand them beside the workspace. Losing the room turns a docked panel into the full surface rather than closing it. Now Playing opens from `PlayerBar`'s Now Playing button or by clicking a take row — `TakesList` or the rail's playlist rows — which opens it straight on the This-take judging panel instead of the Queue panel. The button opens on This take while one take is queued and on Queue for several, chosen once by the button when it opens (`PlayerBar.svelte`) — the panel request is the same `nowPlayingPanel` store, read once by `NowPlaying` on mount since the layout remounts it fresh on every open. `NowPlaying` wraps `NowPlayingFrame.svelte` — the surface shell, cover/transport/shuffle column, and lyrics column, driven by props plus `audioPlayer` directly — and supplies its own two-tab (Queue / This take) right panel via a snippet; the share surface supplies a queue-only right panel to the same frame instead.

The frame's `surface` prop is what separates the two. Full is `role="dialog"`, `aria-modal`, focus-trapped, and carries the transport (progress, shuffle, prev/next, play). Its seek line and the desktop bar's are one owner, `SeekSlider.svelte`: a tap anywhere on its band jumps there (a native range on iOS moves only by its knob), a drag shows the time it will land on above the pointer and seeks only on release, and the range input inside it stays the keyboard's and the screen reader's way in, an arrow moving the song 5 s and a page key 30 s from where it plays (#1382). Docked is `role="complementary"` with no `aria-modal`, no focus trap and **no transport at all** — the transport bar stays visible beside it and keeps carrying seek, shuffle, prev/next and play, so there is never a second player. Escape follows from that: the full surface is modal and answers the key itself through `escapeNowPlaying` (back to the docked panel wherever one fits, otherwise closed), while the docked panel deliberately reaches the global level-up in `utils/escape-level-up.ts`, which gained a `'now-playing'` level above song/collection/wall. The take column of every app surface carries the judging card (`NowPlayingJudging.svelte`, passed to the frame as its `judging` snippet; a share page passes none): Pick and Keep as labelled buttons, a Rating row with the slider and its value, and the note (below the transport, above the progress bar on the phone), saved through `stores/takeActions.ts` without a Save button. Closing hands focus back to the transport bar's Now Playing button; because the full surface hides that bar, `registerNowPlayingTrigger` delivers the pending focus when the bar remounts rather than focusing a detached element. The frame refocuses itself on every surface change, since expanding or collapsing rebuilds the controls the listener was on. The frame itself knows nothing about whether a bar is showing: its full surface simply reserves `var(--player-height)` at the bottom, which is zero in the app and 88px on a share page. Three columns at ≥1100px — cover/transport, the lyrics column, the right panel — stack into one column with the right panel as a bottom sheet below that width or on coarse pointers; the sheet seeds its open state once per mount, so a take-row click still lands on the This-take sheet instead of a closed trigger labelled "Queue". The Queue panel (`NowPlayingQueue.svelte`, whose one optional `takePool` prop pairs the selected pool with its handler, so a queue can neither offer a picker that chooses nothing nor hide a pool it is built from; it is given by the library queue alone, and the panel is told what is playing by `contextLabel` rather than being handed the queue context to interpret — which is what keeps the share surface from importing the app's player store) renders `stores/queue.ts#buildQueueViewModel`, a pure projection of the active queue context (library/album takes or a playlist's entries) into ordered rows labelled `vN · take k` with current/up-next; the pool trio `Picks → + Keeps → All takes` (`stores/playbackSettings.ts`) shows only for the library context. Clicking a row calls `jumpToQueueIndex`. Now Playing writes through the judging card, the P and K keys and the one take menu in its title row: pick/keep/rate/re-score, and sharing and adding a take to a playlist, route through `stores/takeActions.ts`, the single mutation owner for a take's judged state, shared with the editor's `TakesList`/`TakeMenu` — pick/keep via `contexts/generation-actions.ts#takeActionsFor` in the editor, everything by direct call in Now Playing, which has no such context, and a second path to the same mutation is exactly what #132 removed. `rescore` (issue #132) posts `POST /api/generations/{id}/score` and hands the job to `stores/jobs.ts#trackJob`; the job's own completion refreshes the song, which is what puts the recomputed scores and `whisper_cues` on the take. Because the server does not deduplicate scoring jobs, the take is marked as re-scoring from the moment the request leaves rather than from the moment a job comes back, and `rescoringTakeIds` unions those in-flight requests with the tracked `score` jobs — every surface reads it for the pending state and to refuse a second run. The entry is one row of the one take menu (`editor/TakeMenu.svelte`, after Use seed and before Add to…) on the editor row and in Now Playing's title row, disabled while `rescoringTakeIds` holds the take; a take scored before word timestamps has segment-only cues, so re-scoring is what buys per-line timing even when cues already exist. The scores (`NowPlayingScores.svelte`: a footer of the lyrics column on the full desktop, a chips row on the phone and in the docked panel) carry no control, list no Rating (the judging card shows it) and show the pending word while the take re-scores. Repaint and Cover are rows of the same menu; they set the source and mode in `stores/recipe.ts`, and Use seed (`stores/recipe.ts#useSeed`) sets the seed Generate, Repaint and Cover send; from Now Playing the row then closes the surface and navigates to the song. A Repaint or Cover result names its source take, linking to it while the source exists; the task card names the mode and the recipe holds no Repaint or Cover state. Now Playing hands the take over through `pendingTakeUse` (`use: 'repaint' | 'cover' | 'seed'`); `SongDetailView` applies it through `stores/recipe.ts#applyTakeUse` only once its `song_id` matches the song actually open, opens the take's task card for a source (on the phone, the Takes tab), and drops it if the dirty-draft guard's confirm is cancelled instead of applying it to the song the user stayed on. The menu's Open version row in Now Playing hands its version over the same way, through `stores/editor.ts#pendingVersionLoad`: `NowPlaying` closes the surface and calls `stores/navigation.ts#openTakeVersion`, which parks `{ songId, versionId }` and reveals the playing song while the take plays on — unless that song is already open with a draft no saved version holds, whose own page asks instead — and `SongDetailView` takes the parked load once that song is open and its versions have arrived, through `onVersionClick`, so the replace confirm and the Edit tab follow as for a row tap; cancelling the dirty-draft guard drops it too. An imported take's first row reads Go to song instead and opens the playing song on its remembered tab, and Now Playing's lyrics column says "Imported take — no lyrics were saved with it." where lyrics would stand. Archived takes cannot be sources; cover-source authorization remains in the existing panel and API flow. It resolves the playing generation against `songList` component-locally (`$derived` + `$effect` calling `ensureGenerationsLoaded`) and stays absent until resolved. Deviations are marked from the lyrics alignment's own pairs, not from a second diff.

**Back closes the open layer first (#1002, #1114).** The history controller (`history/historyController.ts`), installed once by the root layout, gives every layer on the stack (`stores/layers.ts`, above) one history entry on top of the page it covers — a library page, Settings or a share page alike — at the same address, so Back closes the topmost overlay and leaves that page exactly as it was — no workspace re-apply, no dirty-draft save — and only the next Back moves the page. An overlay holds its layer through `holdLayer(id, close)`; the `leave` it gets back steps back off the entry when the overlay closes any other way (×, Done, Escape, the backdrop), so no stale entry is left behind, and it runs synchronously inside `close`, so a navigation right after a layer closes writes behind that step. The store-owned full Now Playing layer is followed by `followShellLayers`, which the app layout runs on every page. It holds an entry whenever the listener opened or expanded it (`nowPlayingFullChosen` in `stores/player.ts`); a narrowing window can force a docked panel full without writing history. Back docks on desktop and closes on phone. An app-page link goes through `openAppPage`, which waits for pending layer steps before pushing the page. Before that push, the library page it leaves keeps how it was left -- the wall's scroll, the pages it had loaded, its search -- in its entry (`keepLibraryPageAsLeft` in `stores/libraryContext.ts`, as the library's own pushes do), so Back shows it as it was left (#1289). A layer whose entry a navigation has replaced is not stepped back off. Back and Forward between a page outside the library (Settings, admin, a share) and a library entry are not layered: they are router navigations, since every library entry is written through the router (#1165). Leaving the library only detaches its landing handler (`attachLandingHandler`, which `followLibrarySync` holds through `initNavigation`): the controller keeps closing the layers a landing leaves, and the library hears a Back it missed meanwhile once it attaches again. Signing out first asks the server for the session: only an unreachable server -- a network error or a 502, 503 or 504 (`classifyAuthFailure` in `stores/auth.ts`) -- leaves the person signed in, and the account menu and the no-access page say so (`signOutFailed`); any other answer, a 401 for a session already gone or a 500, 429 or 403 alike, lets the sign-out go ahead. Then `logout` unloads the player and forgets the account's playback resume, then leaves by posting a form to the logout address (`leaveByPostingForm` in `history/historyController.ts`), which loads a fresh document, so nothing the signed-in page held survives in memory; the POST is pushed over the standing entry, a layer's included, since a form POST cannot replace an entry (#1340, ruling A of 14.10.2026). A session lost in the app reloads the address history stands on as a fresh document (`reloadAfresh`, from `handleSessionLost` in `stores/auth.ts`, which the transport reaches through the refusal reactions the root layout installs): that load asks the server for the session as every load does, and the server's `/api/auth/me` 401 sends it to sign-in with the expiry notice, carrying the address back (#1215). The sign-in start loads afresh too (`loadAfresh`). The loads wait until history has come to rest, then (`reloadAfresh` and `loadAfresh` only) replace an open layer's entry -- nothing steps back on the way (#1230) -- or keep the page entry, so Back loads that page afresh and asks for the session again; a page the back-forward cache shows again after leaving is reloaded. A page leaves once: a second refusal arriving while the leave is under way loads nothing more (`leavesForFreshDocument`). Only `historyController.ts` writes history (shallow routing), traverses it (`history.back`) and orders whole-document loads (`location.assign`, `location.replace`, `location.reload` and the form POST, through `history/documentLoads.ts`); other modules move history only through router navigations, which it stamps.

**Menus, lists and sheets a component owns join the same stack (#1119).** The song menu, the collection menu, the take menu, the playlist entry menu, the co-writer's conversations menu and @-mention list, the voice picker list and the phone's Now Playing sheet keep what they show in `historyLayerState(id, closed)` from `stores/layers.ts` instead of local state: a writable store whose every write registers or leaves the layer synchronously, so a menu item that navigates or opens a dialog has its step back queued ahead of whatever it does next, and Escape or Back closes the menu by writing `closed`. The owner unmounting while the menu is open drops the store's last subscriber, which leaves the layer too. Layers stack — the sheet sits on top of Now Playing, so Back closes the sheet and the next Back closes Now Playing — and after a reload the stack steps off every stale layer entry it lands on, not just the top one. `NowPlayingFrame` owns the sheet's layer itself (`historyLayerState('now-playing-sheet', false)`): `stores/layers.ts` depends on nothing app-only, so the share pages that also render the frame hold the sheet on the same stack, where Escape and Back close it before Back leaves the page.

**Dialogs join through `dialogHistoryLayer` and Back cancels them (#1125).** `ConfirmDialog`, `ConfirmDeleteDialog` and `ShareDialog` are shown by their callers (`{#if}`, or `ShareDialog`'s non-empty song list), so each holds one layer from its own overlay element through `lib/utils/dialog-history-layer.ts`, the one owner of that lifecycle on top of `holdLayer`, with its cancel or close as the layer's `close`: Back cancels — it never confirms, saves, discards, shares or adds; on the unsaved-draft dialog it means Keep editing. Escape, like Back, closes the dialog through the layer's `close` (`closeTopLayer`), so it cancels or closes and never answers. Each of the dialog's own answers (Cancel, the backdrop, confirm, Discard) is wrapped by its `answer`, which leaves the layer synchronously before it acts, so a navigation the answer starts writes behind that step, and one Back afterwards leaves the page. A menu item that opens a dialog has already left the menu's entry, so the dialog layers onto the page below. `AddToPicker` is no dialog: the take, song and album ⋯ host it inside their own `MenuPopover`, where the Add to… row swaps the menu's rows for it, so Back and Escape close the popover's layer and choosing a playlist closes the popover before it adds. A move into an album with a public page asks first through one such `ConfirmDialog`, rendered by `SongMenu` from `songMoveConfirm` outside the popover the move closes.

**Closing a layer never loses typed text (#1184).** While Edit details saves, or the cover editor saves a used suggestion, an upload or a removal, the save runs inside `holdOpenWhile(id, save)` from `stores/layers.ts` (the upload and removal in `AlbumDetailView`, which owns them, the editor's × disabled meanwhile): a layer on top of its own that Escape cannot close and that Back, having already stepped off its entry, holds again with a fresh one, so the editor stays until the save closes it or, refused, leaves it open with the typed text and the reason. A create card (`NewPlaceCard`, under New album, New playlist and New song) keeps its title field as a session draft per card kind, and per album for a song: closed by Back, Escape or ×, it opens again on that text; CREATE or clearing the field drops it.

The lyrics column (`NowPlayingLyrics.svelte`) follows playback once the playing take carries `whisper_cues` (#45, contract confirmed on #52, word timestamps added on #142). `utils/lyrics-align.ts#alignLyricsToCues` runs one global word alignment (#1030): the lyric words and the heard words are two streams in the same order, and a three-state Needleman–Wunsch (Gotoh) pairs them so the whole song scores best, instead of letting each line grab the best-looking run on its own — the greedy per-line matcher it replaced lit 85 % of the lines on the operator's 20 measured takes, because near-identical chorus variants vetoed each other and one miss stranded every line behind it; the global alignment lights 98.6 % on the same stored cues, none out of order. A pair scores `2 · similarity − 1` (character ratio of the two normalised words); a lyric word left unsung costs `SKIP_LYRIC_WORD` (0.6); passing over heard words costs `OPEN_HEARD_GAP` (0.3) once per stretch plus `EXTEND_HEARD_GAP` (0.02) per word, so an adlib, a hallucinated caption or a garbled stretch is one interruption however long it is; heard words before the first and after the last lyric word are free; and every run of pairs that does not continue the one before costs `BREAK_PAIR_RUN` (0.1), which keeps a line's words together instead of splitting them across two near-identical lines. Of two equally good renditions a line takes the earlier one. A lyric word is anchored when its pair reads at least `ANCHOR_MIN_SIMILARITY` (0.6) alike; a line lights from its first to its last anchored word once at least half its words are anchored, and a line of at most `VERBATIM_MAX_TOKENS` (2) words only where the take sings it word for word (a character ratio cannot tell "yeah" from a sung "year"). Anything less leaves the line dark. Whisper's hyphen-led word pieces ("A", "-M", "-I", "-F") are joined back into the one word the lyrics carry. A segment without word timestamps (a take scored before #142) contributes its text's words, each carrying the whole segment span, so the lines it covers light together rather than on invented per-line timing (#45) — only a re-score (#132) buys real per-line timing. Text is normalised by `utils/lyrics-normalize.ts` (which since #1030 also spells digits out as German number words and umlauts as ae/oe/ue, so typed "glueht" meets Whisper's "glüht" and "17" meets "siebzehn"), lines are split on `/\r?\n/`, and blank plus `[section]`-marker lines never align. Similarity is `utils/sequence-matcher.ts`'s `SequenceMatcher`, a faithful TypeScript port of Python's `difflib.SequenceMatcher` (including the ≥200-char autojunk popular-element filter). `scripts/lyric_alignment_golden.py` is the reference: it holds both the Python-computed ratios and a Python reference implementation of the alignment, and `lyrics-align.fixtures.json` pins the TypeScript side to its intervals fixture by fixture, including the cases that must stay dark; `fixtures/lyrics-align-takes.json` (the measured takes' lyrics and cues) pins the coverage. Alignment no longer runs on the main thread: `services/lyricsAlignment.svelte.ts` owns one worker and hands it one take at a time (`utils/lyrics-align.worker.ts` is transport only, the pure `alignLyricsToCues` is unchanged), the column shows static text until the answer for the take now playing arrives, later takes supersede earlier ones, and a worker that cannot load falls back to aligning on the main thread — the same on the share surface, whose `$state`-held cues are snapshotted before they cross the boundary. `activeLyricLineIndices` returns every line covering the position `NowPlayingFrame` hands the column (`sungAt`: the player's time while it holds a take, none before it holds one or once the caller's playback `ended`, so the opening line never lights at 0:00 before Play or after the end) and none in a gap, and the lyrics box scrolls itself — never the surface around it — to keep the first of them above its faded strip (instant under `prefers-reduced-motion`, smooth otherwise, decided once by `utils/motion.ts#preferredScrollBehavior`). Following pauses once the reader scrolls the lyrics by hand — a wheel, a finger or a scrolling key on the box, which the box's own scrolls never fire, or a scroll landing anywhere the box's own scroll to the sung line did not pass, which is how a dragged scrollbar shows (it fires none of the others) — and a "↓ Follow" button resumes it; a new take is followed from its start again, and lyrics without timing stay plain text with no Follow (#1382). Lyrics longer than the column scroll inside it; the box fades its bottom edge while more text follows and drops the fade once the last line is reached, so the docked panel's cut through a line reads as "scroll for the rest" rather than as broken text. `alignLyricsToCues` returns, per display line, its interval, the marks and the line as sung: a lyric word the alignment leaves unpaired, or pairs with a heard word that reads differently, is marked, and the sung line is the heard words from the line's first to its last paired word. Marks cover dark lines too, because lighting answers "where are we" (a gap, not a guess) while marks answer "what was sung". The frame shows marks on app surfaces only. Word comparison goes through `utils/lyrics-normalize.ts`. Normalization casefolds — not merely lowercases — so a German "Straße" and a Whisper transcript's "strasse" register as the same token (issue #133); JS has no native `casefold()`, so the module hand-covers the small set of Unicode full-case-folding entries (German eszett, Greek final sigma) that diverge from `toLowerCase()` for text this product's lyrics can plausibly contain. Cues and transcript come from the take resolved against `songList` (`playingGeneration`, not `info`, per the #45 amendment), so a thin library-pool item stays on static lyrics until `ensureGenerationsLoaded` fills in its real `whisper_cues`; a take with `whisper_text` but no cues at all (scored before #44 landed) shows a "Lyrics aren't synced for this take." note alongside the static text — the column states what is true and nothing more, since it renders for a public listener too; the Re-score row of the owner-only take menu gives the take its cues. `SharedCollection.svelte` passes the playing take's cues to the same `NowPlayingFrame` prop (`SharePlayback.currentCues`, read off the share payload rather than off a stream manifest, so lyrics follow in both classic and stream mode), so a public listener gets the same following lyrics as the app — there is no share-only lyrics path. Because a share stream's manifest redacts `lyrics` (`queue_streams.py#public_queue_stream_manifest`), the frame takes the text from a `lyricsText` prop, symmetric to `lyricsCues`, whenever `info` cannot carry it. A take scored before word timestamps still falls back to static text exactly as in the app; the share surface just never offers re-score, which is an owner action — the share column carries no action at all.

The public share pages (`/share/[slug]`, `/share/playlist/[slug]`,
`/share/song/[slug]`, `/share/gen/[slug]`) render on the same collection
surface as the logged-in app instead of a hand-rolled listening UI: each
`+page.svelte` asks `lib/api/shared.ts` for its `/shared/*` payload
(`sharedCollectionFailure` reads a 404 as a link no longer shared and anything
else, a read unanswered after 30 s included, as an error with Retry), adapts it
with
`lib/share/sharedCollection.ts` (`fromSharedAlbum`/`fromSharedPlaylist`/
`fromSharedSong`/`fromSharedGeneration` → one `SharedCollectionView`; a song
or take share becomes a one-track collection; `playableTracks()` drops rows
whose `audio_url` is `null` — a listener sees a finished album, not disabled
"--" rows), and renders `lib/components/share/SharedCollection.svelte`. The
four `/shared/*` payload shapes are not described twice:
`scripts/generate_types.py` emits `SharedAlbumPayload`,
`SharedAlbumSongPayload`, `SharedSongPayload`, `SharedGenerationPayload`,
`SharedPlaylistPayload` and `SharedPlaylistEntryPayload` into
`lib/api/types.ts` from the Pydantic share models, and
`sharedCollection.ts` re-exports those types instead of keeping its own
copies — a new field on a share response reaches the surface through one
contract. Each payload carries its take's `generation_id`,
`audio_duration`, lyrics and `whisper_cues` (the same fields Now Playing
reads from a generation payload, assembled by
`api_models/songs.py#share_pick_media`) plus the fields below and nothing
else: no transcript, no scores, no seed, no sibling takes, no owner — pinned
by exact-key-set tests in `tests/songmaker_cli/test_sharing_api.py`. Album: `title`, `artist`,
`subtitle`, `year`, `cover` and `songs` (each `id`, `title`, `track_number`,
`audio_url`). Song: `title`, `artist`, `album_title`, `audio_url`, `cover`,
`album_cover`. Take: `title`, `artist`, `album_title`, `generation_number`
(the tab title "Take N"), `audio_url`, `album_cover`. Playlist: `title`,
`cover`, `album_covers` (the mosaic) and `entries` (each `entry_id`,
`song_title`, `artist`, `album_title` (the entry’s own album title, empty when
there is no album), `generation_number`, `audio_url` and `album_cover`,
the entry's own album cover, present only when the file exists and served only
for albums that are members of the shared playlist). Every `audio_url` names the
take, `{audio route}/{generation_id}.mp3`, never its stored path, which starts
with the creator's account id (#1426, rule 8 of #1374): the share audio routes
read the id, require that the share presents that take, and only then open the
stored file, so an old stored-path URL answers 404 (`shared_access.py#shared_audio_url_for_take`,
`sharing_api.py#_presented_audio_response`). A `SharedTrack` therefore knows its own
duration, lyrics and cues without a stream manifest.

A shared song or take opens as the player (#1391): `SharedCollection.svelte`
renders `NowPlayingFrame` with `surface="page"` — no header or close, no
dialog role, no right panel (and, for a song or take, no bar, song list,
shuffle or skip) — the
cover beside (wide) or above (stacked) the title, Play, the slider and the
following lyrics. `SharePlayback` owns what Play means there (`play()`: start
the first track, pause or resume, or start again once `ended`) and the end
itself (`ended`: the last track ran out with nothing after it, where
`audioPlayer` resets to 0:00), so the frame shows "↻ Play again" in a row of
Play's height with the slider kept at the end and no line lit. A seek before
the first Play readies the first track paused at that point
(`audioPlayer.loadUrl(..., { autoplay: false, startAt })`, as the app's own
player holds a restored take), so Play starts where the listener put it.
Stacked, the frame fills the height the page shows and the lyrics take what
the player leaves, so following keeps the sung line on a phone screen; the
footer follows below. A shared album is the same page surface with its
songs (#1443): the frame gains a `collectionHead` (the album title as the h1,
"Artist · Album", and "Now playing · song · n of N"), shuffle and Previous /
Next, a lyrics label naming the song, and the `NowPlayingQueue` ("Songs", only
the playable songs), in a page that scrolls on `.shared-page`.
On desktop, songs and takes use two columns (cover | title, player and lyrics);
the lyrics fill the space below the player inside the viewport. Albums and
playlists use three columns (cover, title and player | lyrics | songs). The
left column stays sticky inside the page scroll root, the lyrics are bounded
to the viewport and scroll internally, and the songs flow with the page.
On phones the order remains cover, heading and player, lyrics, then songs.
A tap on a row plays it; a tap on the playing row pauses or resumes it. Once the
player's transport leaves `.shared-page`'s view (one `IntersectionObserver` in
`SharedCollection.svelte`, re-attached after every song change), the
`TransportBarFrame` shows without its Now Playing pill, and a tap on it
scrolls back up to the player without adding a history entry. Shared playlists
use this same page surface (#1455), with the playlist mosaic (or its uploaded
cover), a playable-song count, and each song’s album name beneath its queue
title. The bar follows the current song’s album cover. On desktop the sticky
transport remains in view, so the same observer keeps the bar hidden (#1462).
Every share page ends in `SharedFooter.svelte`: "Powered by" and
the design kit's `LegalLinks` with `newTab`, rendering the Legal notice · Privacy ·
Terms of use links: `lib/constants/legal.ts` owns their label keys and addresses, and `lib/utils/legal-links.ts` builds the labelled links (the account menu
and the sign-in pages hand the same list to the design kit's `AccountMenu` and `SignInPage`).
They point to the central legal pages with songmaker's section anchor;
`legal/` holds the app's own section of the central legal pages, and the share page opens them in a new
tab so playback keeps running. Playback is owned by `lib/share/sharePlayback.svelte.ts`
(`SharePlayback`), never `stores/player.ts` — a `share-import-boundary.test.ts`
grep gate enforces that nothing under `lib/share/`, `lib/components/share/`,
or the four share routes runtime-imports `stores/player`, `navigation`,
`editor`, `takeActions`, or `auth`. `SharePlayback` drives the shared
`audioPlayer` singleton directly: stream mode reuses `audioPlayer.loadStream()`
against a manifest the page fetches (`fetchSharedStream`, given 120 s to build before
playback falls back to classic; song/take shares have no stream endpoint and stay
classic), classic per-track playback uses
`audioPlayer.loadUrl(info, url)` — the URL-owning sibling of `load()` that lets
classic share recovery/probing work against a `/shared/.../audio/...` URL instead
of the app's `/audio/{mp3_path}` convention. `SharePlayback.start()` first calls
`audioPlayer.unload()` while the app's callbacks are still installed, so a
take the signed-in app was playing is gone — and the app's media session
hears it go — before the share page shows anything (`SharedCollection` calls
it untracked, so the player state those callbacks read never restarts the
share and unloads what Play just started); it then installs its own
`AudioPlayerCallbacks` via `audioPlayer.swapCallbacks()` (`onAuthLost: null`,
`onCurrentChange` resyncing its own queue position and naming the playing
song on the lock screen — title, artist and album only, no action handlers —
while it holds the player; never the app's `windowEnded` store) and `stop()`
clears that title, then calls `audioPlayer.restoreCallbacks()` and
`audioPlayer.unload()`, so a logged-in
tab that navigates into a share route and back never carries share state (or
loses the app's callbacks) into the app. Both calls hand the player over
through one place, which opens a new tenure (`audioPlayer.tenure`) and tells
the owner it leaves (`onPlayerTaken`). The tenure decides whether work still
waiting on the server may touch the player: the app's play starts and its
restore of the last playback, and the share's track waiting on its stream,
each keep the tenure they began in and load nothing once
`audioPlayer.changedHandsSince(tenure)` — even after the player came back, so
a request the app sent before a share link answers into neither the share
nor the app the listener returned to. On `onPlayerTaken` the app aborts the
requests and network waits still out, drops the Play pressed during a
restore, and clears the lock screen's title and playing state; and
`stores/player.ts` loads or readies a take (`loadQueueTake`,
`preloadNextTake`) only while its own callbacks hold the player
(`playsTheAppsTakes`), so the lock screen's Next, which runs the app's on a
share page too, never puts a private take under a share page (#1391).
A share has an end (#1374 rule 7): `SharePlayback` marks each stream
manifest it receives `windowed`, so the engine stops after the last track and
signals `window-end` instead of wrapping, classic mode's `canNext`/`canPrev`
follow the play order's ends, and either way the last track running out sets
`ended` — Play becomes '↻ Play again' and starts the first track.
Shuffle on share is share-local
(never touches `queueShuffleEnabled`) and, per product decision, switches
playback to per-track `loadUrl` over a shuffled permutation while enabled,
returning to stream mode when disabled. Rows and the queue show a duration
in both modes — from the stream manifest while one is in play, otherwise
from the payload's `audio_duration` — and Now Playing follows the lyrics in
both, because `SharedCollection` hands the frame the playing track's own
lyrics and cues (`lyricsText`/`lyricsCues`) rather than relying on `info`,
whose `lyrics` a public stream manifest redacts (as it redacts `seed` and the stored `mp3_path`, which
starts with the creator's account id: a stream track carries `seed: null` and
`mp3_path: ""` to a stranger and the real values only to the signed-in owner). A take scored without
`whisper_cues` renders static lyrics, the same fallback the app uses.

### Backend (`src/songmaker_cli/`)

| Layer | Responsibility | Key files |
|-------|---------------|-----------|
| HTTP | FastAPI app, CORS, security headers, body size limit, gzip compression (JSON/text/JS by Content-Type, never binary media or a `Content-Range` response, proper `Accept-Encoding` q-value negotiation), SPA fallback | `server.py`, `middleware/gzip.py` |
| Auth | Sign-in through Keycloak (webauth's start, callback, logout and back-channel routes, composed by `WebAuth.build` and `auth.install` in `server.create_app`), session dependencies bound to the database | `auth_dependencies.py`, `auth_api.py`, `auth_stores.py` |
| API | REST endpoints split by domain: albums, songs, generations, playlists, library search, LoRAs, live co-writer chat, settings, admin | `api.py` (aggregator), `album_api.py`, `song_api.py`, `generation_api.py`, `take_judging_api.py`, `playlist_api.py`, `reference_api.py`, `library_api.py`, `lora_api.py`, `conversation_api.py`, `memory_api.py`, `settings_api.py`, `admin_api.py` |
| Helpers | Shared access checks, rate limiting, slug generation | `api_helpers.py` |
| Models | Pydantic request/response with `from_orm()` | `api_models/` |
| Jobs | Background generation + scoring runners | `jobs/` (package: `_runtime.py`, `generation.py`, `scoring.py`, `model_lifecycle.py`) |
| Worker | Job queues in PostgreSQL rows (music + scoring), one process per worker kind, scheduler dispatch | `music_worker.py`, `scoring_worker.py`, `worker_base.py`, `scheduler.py` |
| ACE-Step worker pool | Peer containers serving ACE-Step over HTTP/SSE | `src/songmaker_acestep_worker/` (top-level package, separate from `songmaker_cli`) |
| Generation post-process | Decode worker WAV → splice → master → MP3 → evidence record → take row | `generate.py`, `jobs/generation.py:post_process_generation`, `jobs/take_persistence.py`, `take_evidence.py` |
| Config | ACE-Step config building (merges defaults + user + song params) | `config.py` |
| DB | SQLAlchemy ORM models, query functions, engine init | `db/` |
| Scoring | Fault-isolated pipeline: text accuracy, dynamics, BPM, silence, spectral, aesthetics | `scoring/` |
| Co-writer | The turn through the gateway: its agent file, the `GatewayBackend` composed at startup and the hand tools it serves (`agent/`) | `agents/cowriter.md`, `agent/backend.py`, `agent/tools.py` |
| MCP front | The marked routes served as tools on `/mcp` to a person's own agent or to an agent with its own account (kind `agent`, admitted as `user`), and the `agent` settings section | `agent/mcp.py`, `agent/settings.py` |
| Conversation | Conversation-scoped co-writer turns and history; the turn context (current song, mentions, take, notes) | `conversation_api.py`, `cowriter/turn_context.py` |
| Memory | The co-writer's durable user, song and album notes | `memory_api.py` |
| Tool bodies | The co-writer's tool declarations and their execution, which the hand tools call | `mcp_server/`, `cowriter/tools.py` |
| CLI | Starts the server | `main.py` |

### The co-writer turn

`POST /api/chat/turn` (`conversation_api.py`) prepares the turn: the context
envelope (`cowriter/turn_context.py`), the memory, the rolling summary plus a
token-bounded tail, the chat job and the stored user message. The envelope
loads the current song, the mentioned songs, album and take only when the
caller owns them, an admin included; another person's content answers 404 and
starts no job. The turn then runs as a task of its own through
`agent/backend.py`:

1. It takes the backend that `run_server` composed from `Settings.agent` (a
   `GatewayBackend`, held as the library's `HeldAgentBackend` on
   `app.state.agent_backend`); an unset `agent` ends the turn
   unavailable before any request leaves, and so does an agent file the client
   refuses. The lifespan closes the held backend once at shutdown, after the
   running turns and the background loops have ended.
2. It builds the turn's person: the principal is the normalised issuer and the
   user's id, the role is the account's role, and the groups come from a fresh
   refresh grant (`current_groups` through `DatabaseSessionTransaction`). The
   client checks the role against the agent file's `appRoles` and the groups
   against `REALM_AI_GROUP` before it reads the key file.
3. It runs `agents/cowriter.md` (the thirteen tools of
   `cowriter_tool_declarations()`, the agent file's body as the system prompt,
   its `model`, `maxDurationSeconds` and `maxToolCalls`) through
   `GatewayBackend.run`. The gateway's request names the person only by the
   client's fingerprint of issuer and id.
4. Each tool call reaches a hand tool of `agent/tools.py`, which takes the user
   only from the turn's principal and runs `execute_cowriter_tool` in a thread.
5. It yields `assistant_text`, `tool_call` and `tool_result` frames in
   songmaker's own models, the answer of the final event that
   `_complete_chat_turn` stores, or one typed problem that ends the turn with an
   error frame: `unavailable`, `busy`, `budget_spent`, `not_enabled` or `sign_in_again`. A
   finished turn without words ends unavailable, and the turn never falls back
   to a local provider.

Trust, tokens and the network: [Security](security.md#co-writer-turn-through-the-gateway).

### The Models page

No agent has a route to choose any more: each agent file names its model
(`agents/cowriter.md` for the turn, `agents/cover.md` for the cover picture),
and both run through the gateway. Settings › Admin › **Models** shows the
Co-Writer and the Cover: one table, one row per task, with Task, Provider,
Route, Model and Status. Both rows are read-only `ModelsServiceRow`s: "Set by
the agent file" in the Provider and Model cells, Gateway as the route, and no
status, because the page checks no agent ahead of its run; the Co-Writer row
keeps the history tail under Advanced. The page reads no provider status. The
rows saved for the Cover's provider, route and model, for the Co-Writer
and for the judge stay in the table unread.

How much room the five columns have is answered by the card the table sits in
rather than by the viewport — the same reasoning as the editor's own container
query (#185), since the rail and a docked panel take hundreds of pixels the
viewport still counts — so the column geometry is published once as tokens on
that card (`--models-columns`) and read by the header row and the rows. Below
768px each row becomes one card per task with the same labelled lines;
`frontend/e2e/admin-models.spec.ts` drives the surface at both widths.

### The cover picture

A Suggest click asks `agent/backend.py::cover_admission` before it makes a job:
no gateway configured or an unreachable issuer answers 503, outside the API group or a session whose
grant is refused answers 403, each with `{"detail": {"problem": …}}`, one of
the turn's five problems (`AgentProblem`). The web process's one-at-a-time
runner (`cover_runner.py`) then loads the asking user and the session the job
references, and `run_cover_picture` draws one picture through the picture
agent file on the same `GatewayBackend` the turn uses, checking the group again
at its start. The picture runs in its own task, so an explicit Cancel closes
its request without stopping the runner. A Cancel may reach any web process, not
the one that draws: once it commits, `POST /api/jobs/{id}/cancel` wakes every
web process with the job id on tandem's `WakeChannel`, and the runner that draws
the picture, following the channel since before the picture reads the job, reads the job from
PostgreSQL and cancels the picture when it is `cancelled`. Only the id travels and
a wake is published once; a missed signal leaves the picture to end alone, and its
publication refuses the cancelled job. A cancel of a co-writer turn travels the
same way: the web process running the turn, which `POST /api/chat/turn` started, hears the
chat job's id, reads the job and cancels the turn's task, which closes the gateway request
before any further tool edit. A tool edit locks the turn's chat job before it commits and is refused once the job is no longer active, so none lands after the cancel. `covers.decode_cover_image` checks the
bytes, and the runner writes the decoded picture as PNG. A run that cannot draw
ends FAILED with the problem as `error_type`, a closed `coverProblem.*` message as `error_message`, and,
when busy, the wait the gateway named as `retry_after_seconds`; the editor words the problem
itself and counts a busy wait down from the job's end.

Trust, tokens and the network: [Security](security.md#cover-picture-through-the-gateway).

### Engine packages (`src/`)

| Package | Purpose |
|---------|---------|
| `songmaker_acestep_engine` | HTTP client for the ACE-Step server (generate, poll, model info) |
| `songmaker_audio_engine` | Mastering chain (multiband compression, stereo widening, LUFS normalization, MP3 encoding), WAV I/O |

### The auth library (`webauth`, external)

The auth layer left this repository with #879. It ships as the distribution
`overnightworks-webauth` from
[overnightworks/webauth](https://github.com/overnightworks/webauth) and is
pinned in the `server` extra to a git tag (`pyproject.toml` names the tag); `uv.lock`
records its commit, so every image installs the same source; the web, music-worker
and scoring images carry `git`. The import package is `webauth`. Its own tests live in its repository.

Inside the library, `config.py` owns the `WebAuthConfig` the host installs,
`cookies.py`/`proxies.py` own the cookie crypto and the client-identity
decision, `ports.py` names the stores, rate backend and audit sink the host
supplies, `policies.py` the four request policies it supplies, `oidc.py` and
`oidc_login.py` the OpenID Connect relying party and the transaction-free parts
of signing in and out, `sign_in_routes.py` the start, callback, logout and back-channel routes with
the `SignInPaths` that name them, `rate_limit.py` the sliding-window counter, `middleware/` the
rate-limit, CSRF, body-size and security-header middlewares, and
`dependencies.py` the `current_user` and `admin_user` dependencies. `web_auth.py` is the composition call: `WebAuth.build` before the routes and `auth.install` after the last one. The sign-in transaction and the pages a refusal shows stay in the application.

The auth layer never reads songmaker's settings or its `AppContext`. The
session secret, trusted proxies, rate backend, session lifetime (idle and
absolute), cookie and header names and the Origin allowlist arrive as one frozen
`WebAuthConfig`, built by
`songmaker_cli/app_context.py::build_web_auth_config(ctx, settings)` and
installed on the application by `auth.install` at the end of `server.create_app`. Middleware and endpoints
read it through `webauth.config.web_auth_config(request)`; an application that
never installed one fails loudly at its first auth-protected request. Redis
remains the rate-limit backend; a request is admitted by its DB session, which is
loaded on every authenticated request, or by a verified token on a person path
(`/api/` and `/audio/`) when `TOKEN_CLIENTS` names the token's client, or by a person's own agent's resource token at `/mcp` and on the marked routes while MCP is on. `session_cleanup_loop` periodically deletes expired DB
sessions without Redis.

Sign-in is songmaker's composition of that library: `server.build_web_auth` calls `WebAuth.build`
with `oidc_client.py`'s client configuration and `AdmissionConfig`, `auth_stores.py`'s two
transactions and `auth_api.sign_in_pages()`. `oidc_client.build_oidc_client_config(settings, realm)`
describes the Keycloak realm named by `OIDC_ISSUER` (endpoints derived from the
issuer, client id from `REALM_CLIENT_ID`, client secret read from the file `OIDC_CLIENT_SECRET_FILE`,
redirect addresses from `PUBLIC_BASE_URL`) and
`build_admission_config` binds its issuer to the login and admin groups from `REALM_LOGIN_GROUP` and
`REALM_ADMIN_GROUP`. `settings.RealmSettings` owns these names. The five group names
(`REALM_LOGIN_GROUP`, `REALM_ADMIN_GROUP`, `REALM_MCP_GROUP`, `REALM_AGENT_GROUP`, `REALM_AI_GROUP`)
are webauth `GroupPath` values; the client ids and the MCP scope are plain strings.
`REALM_AGENT_GROUP` is parsed and validated even while MCP is off, and required only while it is on;
`REALM_AI_GROUP` is required only once the AI gateway is configured, when `compose_agent_backend`
builds the agents library's `AgentConfig` from the gateway and that group. songmaker's agent section
holds the gateway only and forbids unknown keys, so a leftover `AGENT__API_GROUP` stops the web at
startup (`docs/security.md` owns the detail). The realm names are built once in `server.create_app`,
so the workers, which never create the web app, start without the realm's settings. The call builds
the relying party itself and keeps the handle on `app.state.web_auth`.
`GET /auth/start` starts the login; `GET /auth/callback`
writes the account and the session in one `DatabaseSignInTransaction` entry (a fresh database
session under `DatabaseWriteLock`, committed on a clean exit, rolled back when the block raises)
and the library issues the cookies after it; `POST /logout` and the back-channel route
enter the same transaction, and the callback logs `sign_in.refused` or `sign_in.completed`. A refusal at the callback is answered with the SPA shell and 403 (the
path is the marker the SPA reads), except a non-member, who is redirected to `/no-access`.

`songmaker_cli/page_language.py` owns the language of every page the server answers.
`request_language` narrows webauth's `request_language`, which resolves the account's tag of the
session the request's cookie names (read only, never renewing) and the browser's `Accept-Language`
over the `WebAuthSettings.languages` songmaker passes, to one of the catalogs' languages or the
source language; when the session store cannot be reached the header alone decides, webauth reports the outage and the page still answers 200 (see [Session store outage](security.md#session-store-outage)). The sign-in start sends it
as `ui_locales`, the sign-out page carries it as `<html lang>` with the catalog's `logoutPage.logOut`
label, and `PageShell` writes it into the built page. `PageShell` reads `frontend/build/index.html`
once at `create_app`, which refuses to start unless the file holds exactly one `%page-language%`, the value of `app.html`'s `<html lang>`;
both shell answers (`spa_fallback`, a refusal at the callback) replace it with the resolved language.
The shell answers `Cache-Control: no-cache` and `Vary: Accept-Language, Cookie`; the refused sign-in's
final header is `no-store`, because the sign-in policy replaces the response's own header on the
callback path (`docs/security.md`, Security Headers).
A build is absent only in a checkout that never built the frontend, and then the refusal answers
the JSON `{"detail": "Login failed"}`.

Songmaker's own data — accounts, sessions, audit entries — reaches the library
through the `webauth.ports` protocols, implemented in
`songmaker_cli/auth_stores.py` over `db/queries/auth.py`:
`DatabaseSubjectUserStore` (an account is keyed by the Keycloak subject;
`create_for_subject`, exact `get`, `set_role`), `DatabaseSessionRecordStore`
(`create(user_id, now=, expires_at=, refresh_token=, id_token=, account_language=)`, `touch(expires_at=)` and
`replace_refresh_token`, which each return whether exactly one existing row was
updated; a missing row is refused, never recreated; `load` takes no row lock)
and `DatabaseAuditSink`, which maps the library's account events (creation, role
change) to audit rows without a person. No store commits: the endpoint owns its
business transaction. `current_user` (`auth_dependencies.get_current_user`) opens its own short
`DatabaseSessionTransaction` entry that commits session renewal before the endpoint runs. Stream
callers call it directly before they open the session their stream reads from.
`DatabaseWriteLock` commits preceding auth work before acquiring advisory lock 9;
endpoints must have no business changes before entry. Any further hold in the same
transaction, nested or sequential, shares that lock; after a commit or rollback the
next hold locks again. Exiting does not commit or release the database lock: the
endpoint commits on success, and the request's DB dependency rolls back on failure.

The same seam carries the four request policies in `webauth.policies`. The
library owns what a rate limit, a CSRF check, a body cap, and a response header
are; which of songmaker's paths each applies to is a product decision built in
`songmaker_cli/request_policies.py` — the budget classes and their paths, the
origin-exempt routes, the upload routes that may exceed the
JSON body cap, and the CSP line with its inline-script hashes and cacheability
rules. `server.build_web_auth` hands them to `WebAuth.build` with `SIGN_IN_PATHS`, and the
library derives the sign-in routes' rules itself, ahead of songmaker's: `no-store`, the
sign-in budget on start, callback and logout, and the back-channel path's
exemption from the rate limit and the origin check with its 32 KiB body cap.
No middleware reads songmaker's settings.
The pure-ASGI request order, outside to inside, is RequestLine → ClientAddress →
ResourceStreamDeadline → SelectiveGZip → CORS → SecurityHeaders → PathRefusal → BodySize →
IpRateLimit → [BearerGate →] CsrfOrigin → HttpMetrics → Router. The composition call
places it: `front=` the request line and, immediately inside it, the client-address writer with
`TRUSTED_PROXIES`; `outside=` ResourceStreamDeadline, SelectiveGZip and CORS; the library everything from
SecurityHeaders to CsrfOrigin, with the bearer layer from `auth.install(app, bearer=...)`; `inside=`
HttpMetrics. The call adds no session gate: songmaker passes none, and every route asks
for `current_user`. The request line sits
outside the security layers, so a refused request leaves its line too. The client-address writer decides the
client address once, ahead of CORS and every library refusal, so the line's `ip` names the forwarded
client of a preflight CORS answers itself, as it does that of every other request; webauth fills the line's `sub`
(the gates and `current_user`, the stream endpoints' direct call included). The bracketed bearer layer exists only while `TOKEN_CLIENTS` names a client or MCP is on. No layer reads the Host:
`ALLOWED_HOSTS` is the Origin allowlist only, so a foreign Host is decided like a listed one. Library refusals carry security
headers; CORS preflights remain outside the library stack.

A setting `create_app` hands webauth (the composition call, the protected resource, the install) and webauth refuses stops `create_app` with one sentence, `<SETTING> is refused: <rule>`, that names songmaker's own setting and webauth's rule, never the value (`app_context.naming_refused_webauth_setting`, whose map is the one owner of which setting supplies which webauth field). A field with no songmaker setting reads `webauth refused <field>: <rule>`.

The gateway turn's tools are hand tools (`agent/tools.py`), one per `COWRITER_TOOLS` entry; each acts only for the turn's principal. No co-writer turn or cover runs on a Claude CLI, so no song content reaches one. Trust and the named gaps: [Co-writer turn through the gateway](security.md#co-writer-turn-through-the-gateway).

A person's own agent, or an agent that signs in with its own client and holds its own account (kind `agent`, webauth's agent group), reaches songmaker over MCP: `server.create_app` registers every route, `agent/mcp.py` reads the `agent_tool` marks from `app.openapi()` and turns them into tools (every other route carries `not_an_agent_tool` with the reason of its `Exclusion`, and an undecided route stops the build), while MCP is on, `/mcp` is added next, and `auth.install` after the last route places the middleware with webauth's `ProtectedResource` in the bearer gate and serves the resource metadata route. Each tool call is an in-process request through the whole stack, so a marked route is checked exactly as for a browser. The reach includes the person's own conversations and notes, starting a new conversation, ending a share and moving an album or a song to the trash; it excludes final and bulk deletion, sharing (except an agent account's share of its own song), publishing, admin and what sends outward. Trust and recipients: [MCP endpoint for a person's own agent](security.md#mcp-endpoint-for-a-persons-own-agent).

The in-tree packages beside the application — `songmaker_acestep_engine`, `songmaker_acestep_worker`, `songmaker_audio_engine` — never import `songmaker_cli`; the dependency runs one way. `webauth` is an installed distribution rather than a directory under `src/`, and its own boundaries are contracted in its repository; because `include_external_packages` is on, `.importlinter` still resolves it in songmaker's real import graph. Quality's `import-contract` rule breaks the build on a violation, reading that graph rather than grepping the package directories.

Persistence sits beneath the HTTP contract: `db/` never imports `api_models/`, directly or through another in-tree module. The value objects both use — generation knobs (`generation_params.py`) and Whisper time marks (`whisper_cues.py`) — live beside them in `songmaker_cli/`; `api_models` re-exports them because `scripts/generate_types.py` reads its `__all__`. `.importlinter` enforces the direction (#925 G1).

Inside `songmaker_cli` the `application-layers` contract lists every module (`exhaustive = true`): a layer imports only layers below it, and the routes never import each other. `scoring/` stays free of persistence and the HTTP framework (`scoring-is-self-contained`). Which role each layer plays, from the importing side down:

```mermaid
flowchart TB
    entry["Entry: main"]
    workers["Workers and server: server, music_worker, scoring_worker"]
    routes["Routes: the *_api modules, api, worker_base"]
    runtime["Runners, lifecycle, jobs"]
    ai["Gateway turn, co-writer and tool bodies"]
    services["Services: auth, config, cleanup, scheduler, library_pool, queue_streams, ..."]
    contract["HTTP contract: api_models"]
    typed["Scoring and health types: scoring, health_types"]
    persistence["Persistence: db"]
    below["Below persistence: parser, worker_liveness"]
    base["Settings and constants"]
    leaves["Leaves: import no songmaker_cli module"]
    entry --> workers --> routes --> runtime --> ai --> services --> contract --> typed --> persistence --> below --> base --> leaves
```

The diagram answers which role may import which; it derives from the `application-layers` contract in `.importlinter`, which owns the module list. A third lists the modules that import the agents library at all, because the contract tool sees the installed package as one node; which submodule each imports is reviewed: only `agent/backend.py` and `agent/mcp.py` import its run and MCP machinery, only `agent/settings.py` its `config`, and the route and tool modules only its `tools`, except `conversation_api.py`, which also imports its `turn`. A new module breaks the contract until it takes a row.

The pure core, the code that runs without a server or a session, imports neither `webauth`, `agents` nor `agent_runtime_client`; the `pure-core-without-sign-in-and-agents` contract lists it: the packages `songmaker_audio_engine`, `songmaker_acestep_engine` and `songmaker_cli.scoring` and the framework-free leaf modules of `songmaker_cli`. Every other part of the app uses the sign-in library directly, and a new leaf module joins the core by joining that list.

## Data Model

```
User (id = Keycloak subject, username, role: admin|user)
  ├── Album (title, artist, share_slug?, is_shared — owned via created_by)
  │     ├── AlbumCoverSuggestion (job, private PNG path, created_at)
  │     └── Song (title, slug — unique per album, track_number, share_slug?, is_shared)
  │           ├── Version (lyrics, prompt, BPM, key, duration, generation_params, reference_recording_id? → ReferenceRecording, ON DELETE RESTRICT)
  │           ├── Generation (MP3, seed, status, whisper_text, whisper_cues?, model_mode, created_by?, share_slug?, is_shared, reference_recording_id? → ReferenceRecording, ON DELETE RESTRICT)
  │           │     ├── TakeEvidence (SHA-256 of the raw WAV, master WAV and MP3; the recipe document and its SHA-256; ON DELETE CASCADE)
  │           │     │     └── TakeEvidenceAnchor (the UTC day whose root holds the record as a leaf; ON DELETE CASCADE)
  │           │     ├── Score (scorer, value JSON)
  │           │     └── Rating (0-100, notes)
  │           └── ChatMessage (role, content — per-song conversation history)
  ├── CowriterUserMemory (durable co-writer notes; survives new conversations)
  ├── UserSongWork (song, edited_at?, edit_kind?, played_at?, album_played_at? — this person's own latest edit and its kind, latest listen, and latest listen outside a playlist, on any song they can open, owner or not)
  ├── ReferenceRecording (storage_path — unique, `{user}/refs/{uuid}.{ext}`; original_filename, size_bytes, duration_sec?, is_kept — the owner keeps the reference: keep clears the stamp and unkeep of a kept row starts a fresh full countdown, stamping at once unless a link holds the row, both under the row lock, unused_since? — when it last became unused: set at upload and when a take delete, an in-place version edit, a version delete, a song cleanup, an album cleanup, the trash expiry's hard delete of an album or song or retention's final take deletion leaves it without a link (never overwritten, kept rows skipped), cleared under the row lock when a version or take links it; the daily unused-stamp reconciliation stamps unstamped, unkept, unlinked rows late and clears the stamps of kept or linked rows, each half under the rows' locks in its own transaction; one row per uploaded reference file, counted by the upload quota; a version links it by key, so the database refuses to delete a linked row; the list hands out `deletes_at` for each stamped row — the next daily run (`DAILY_CLEANUP_HOUR_UTC`) at or after the later of `unused_since` and the publication instant (`now` until published) plus `final_deletion_days`, none for a kept or linked row — and `countdown_epoch` when any row carries a date; the daily run deletes exactly the stamped, unkept, unlinked rows whose listed date has passed, under that same formula, each in its own transaction under its row lock (the row, then its file) and holding neither the owner lock nor the purge lock, so it adds no edge to the lock order. The publication instant lives in one global `rate_limit_settings` row (`reference_countdown_visible_since`, seeded by its migration with a fresh uuid4 `id` as the epoch, `value_text` empty): `POST /api/references/countdown-shown` with that epoch writes the server's instant into it once, answers 204 for the current epoch whether or not it wrote, and 409 for any other; nothing is published until a page posts the epoch, and a reader that finds the row missing, duplicated or malformed fails the list)
  ├── ResourceEventCursor (per-user monotonic high-water mark)
  ├── ResourceEvent (30-day durable invalidation history; historical IDs, no resource FK)
  ├── Job (type, status, progress, phase?, generation_started_at?, take_index?, take_count?, completed_takes? — the takes a partial Generate finished, written with `take_count`, error_message? — the failure, stored as a `Message` token like the wait below and answered beside `error`, the agent's English sentence built from the token and the takes (`api_models/jobs.py`), error_type?, queue_reason_message? — the wait a queued job shows, stored as a `Message` token (a catalog key and its gap values; `db/message_column.py` checks it against the catalog on write only, so a row with a retired key still loads) and answered beside `queue_reason`, the same wait as the agent's English sentence, payload? — the arguments of the job's type as a typed record (`job_payloads.py`), never carried by an answer, run_after? — until when a queued job waits, read by `claim_next_queued_job`, which claims a queued row only once it has passed, never carried by an answer, queue_position, album?, version? → Version, ON DELETE SET NULL — the version a take job renders; a queued or running job blocks its deletion and makes a save that changes it create a new version; the job answer carries it as `version_id`, session? → UserSession, ON DELETE SET NULL — the session that asked for a cover job, cleared at every terminal state, never carried by an answer, frame or log; one future reader: the cover job at its start, owner_id? — the web or worker process that runs the job, never carried by an answer)
  └── AuditLog (action, resource_type, resource_id, detail)

Also: UserSession, Playlist (slug — globally unique, share_slug?, is_shared), PlaylistEntry,
      GenerationPreset, AvailableModel, RateLimitSetting,
      Conversation / ConversationSummary / ChatMessage (global co-writer thread),
      CowriterSongMemory, CowriterAlbumMemory,
      EvidenceAnchor (day PK, root SHA-256, ordered leaf SHA-256s) / EvidenceAnchorProof (an OpenTimestamps proof of the root, appended per upgrade)
```

`UserSongWork` is keyed by (user, song) and upserted by `record_song_edit()` and `record_song_played()` in `db/queries/activity.py` when that person creates a song (`POST /api/songs`, the co-writer's `create_song`), saves an edit that changes something, or starts a listen. `create_song()` in `db/queries/songs.py` records the creation for its `created_by`, and `update_song()` and `rename_song()` there decide whether an edit changed the content or the title and record it for their `edited_by`; the song update and rename endpoints and the co-writer's MCP song-edit tools `update_song_lyrics`, `update_song_prompt`, `update_song_style` and `rename_song` pass the caller, so a save that changes nothing (`PUT /api/songs/{id}` with `{}`, the same lyrics or title again) records nothing. An edit also records its kind (`SongWorkKind` in `constants.py`): `created`, `renamed`, `lyrics` when the lyrics changed, else `style` (prompt, BPM, key, duration, language or generation params), so a save that changes the lyrics and the style is `lyrics`. A listen without a `playlist_id` also stamps `album_played_at`; a library-wide shuffle names no playlist, so it counts. It starts empty: past edits and listens are not backfilled, and a `played_at` from before `album_played_at` existed cannot tell an album listen from a playlist listen, so nothing reads it. `/api/library/listen` and `/api/library/write` read these rows (owner: `db/queries/activity.py`), always the viewer's own. Nothing writes `Song.last_played_at` any more; the column waits for its drop.

The view `backup_required_files(path)`, created by its migration, lists every file the app breaks without as a path relative to the audio root, one per row, so a restored database can be checked against the files it needs. It lists a take's MP3, reference recordings, LoRA samples, cover suggestions, the three variants of each cover and a ready LoRA's `lokr_weights.safetensors`, and leaves out what the app rebuilds or treats as optional (a take's WAV and sidecars).

A take's `created_by` names the user who made it (the job's user), set by `create_generation()` in `db/queries/generations.py`, which every creation path goes through. It is a fact of the row, so a take already saved keeps its maker even when the rest of its batch is cancelled or fails; it is never derived from job time windows. Takes saved before the column existed keep `created_by = NULL`, since their maker is not honestly recoverable, and deleting a user clears the field rather than the take.

A take's evidence record (`TakeEvidence`, `db/take_evidence_model.py`) is one append-only row per take, inserted in the take's own commit by `persist_generation_row()` in `jobs/take_persistence.py` and read back only through `db/queries/take_evidence.py`, which has no update. `post_process_generation` hashes the raw WAV, the master WAV and the MP3 after `write_output` and outside the locked save (`take_evidence.record_take_evidence`); a file that cannot be hashed fails the take and removes its files. The recipe is the context the generator was given (seed, model mode, the lyrics and prompt of the sent config, the stored generation params, the source take and the reference), kept as a canonical sorted-key UTF-8 JSON document beside its digest. `GET /api/generations/{id}/evidence` (owner only, an agent tool) compares the record with the files read through `stored_files` (bucket first, then the claim): `intact`, `changed` naming the raw, master, mp3, recipe or record part (the recipe changes when its stored document no longer matches its digest, the record when its digests no longer reach its day's root), or `unrecorded` for a take made before records existed. An unreachable store answers 503. The answer's `anchor` carries the take's place in the day's public timestamp (below): `unanchored`, `pending` or `complete`, and for an anchored record its day, its anchored document and its own detached OpenTimestamps proof; a record changed after its anchor answers `changed` and still carries its anchor, without a document or proof once the record no longer reaches its day's root. A take's deletion removes its rows through the foreign key.

A day's records are anchored once a day by `python -m songmaker_cli.anchor_evidence` (see Daily evidence anchor in Worker Architecture): `EvidenceAnchor` holds the UTC day, the ordered leaf digests and their Merkle root, `EvidenceAnchorProof` the OpenTimestamps proofs of that root (the newest row of a day is current), and `TakeEvidenceAnchor` the link from a record to the day that holds it. A leaf is the SHA-256 of the record's anchored document (`take_evidence.anchored_record_document`: the record's id, take id, the three file digests and the recipe digest; the random id is the nonce). The three tables are insert-only: `db/queries/take_evidence.py` offers add and read, and the only removal is a link going with its record; the migration's `downgrade()` refuses while a day is stamped.

The evidence route reads a record's anchor with `record_anchor()`: the day holding the record and that day's newest proof. `timestamp_proofs.record_proof()` rebuilds the day's Merkle tree from its stored leaves with the library, reaches the record's leaf through its path and merges the day's proof at the root, which gives a standard detached `.ots` proof of the record's anchored document that `ots verify` reads outside songmaker (`proof_base64`, with `record_document`). The state is `pending` while the day's proof holds no Bitcoin attestation and `complete` once it does, with `calendar_claimed_bitcoin_block_height`, the lowest height the proof claims. Songmaker checks no Bitcoin block header; `ots verify` with a Bitcoin node does.

A take's persist locks its job, then its reference recording (`FOR NO KEY UPDATE`), then its song (`FOR NO KEY UPDATE`, a trashed song included) before it numbers and inserts the take, so two takes of one song get consecutive numbers and a save of that song during the render cannot deadlock the persist. Admission locks the song `FOR UPDATE` before it inserts the job; a save of an existing song locks it `FOR UPDATE` before it writes the version, a save that sets a reference locks that reference (`FOR NO KEY UPDATE`) first, in the persist's order, and a carried reference takes only its foreign key's key-share lock; a reference delete takes the reference `FOR UPDATE`, so it waits for a link or wins before it. Purge runs serialize on their own lock; a purge of expired albums and songs locks the songs it listed `FOR UPDATE` at once in id order, a trashed song included, before it deletes anything, then their takes in id order; it leaves a song with a queued or running job for a later run. Every take deletion (those purges, the single and bulk delete, retention's final delete and a version delete with its takes) goes through one owner that locks the takes in id order. Every path that locks several takes (those deletions, a pick and an album's or a playlist's add to a playlist) locks them in id order through `lock_takes`, so none waits on another in a cycle.

PostgreSQL with connection pooling. SQLAlchemy ORM. Alembic migrations. Redis is a required dependency — the server will refuse to start if Redis is unreachable.

### Resource event ledger

Every successfully persisted generation from the generation job
writes one `generation.created` row in the same transaction. A per-user cursor is
incremented with `UPDATE … RETURNING`, so PostgreSQL serializes concurrent writers
without a process-local lock. The event stores immutable song and generation IDs;
they deliberately are not foreign keys, so retained history survives later resource
deletion. User deletion cascades both cursor and events.

The web-server lifecycle owns a named hourly cleanup task. Events older than 30 days
are deleted while the cursor high-water mark remains intact, allowing the replay
transport to detect retention gaps. Redis is not an authority or publisher for this
ledger.

### Web background loops

On SIGTERM `run_server`'s `_DrainingServer` first sets the shutting-down state of
`ctx.background_loops` and then runs uvicorn's own shutdown, whose
`timeout_graceful_shutdown` is `WEB_DRAIN_SECONDS` (default 20, below the platform's
30 s grace with the teardown after it). The job and resource-event streams end at once and
reconnect from the store; the co-writer reply stays open. `server.lifespan` then gives the
running co-writer turns what is left of the bound, counted from the signal, and cancels the
rest: such a turn is stored as failed with `chatFailure.serverRestarted`, not
`chatFailure.clientCancelled`.

After stopping its background loops, `server.lifespan` awaits
`ctx.slot_releases.drain()` so pending stream-slot releases finish before
the event loop closes, then closes the Redis clients and the held agent backend.

`GET /api/resource-events/stream` is the authenticated read side. Its auth check and
handshake use one function-local DB session that closes before the response begins;
polls use separate short sessions. A fresh stream sends `hello` with `id: H`. A
reconnect reasserts its existing cursor with `hello` and `id: L`, replays only
`L < sequence <= H`, then becomes
live. The cursor `L` arrives as the browser's `Last-Event-ID` header on a native
retry, or as the `last_event_id` query parameter when the client opens a fresh
`EventSource` itself after a drop; the header wins when both are sent. A cursor
that is not a non-negative decimal, or lies beyond the BIGINT sequence range, is
answered with 400. Missing retained history, an internal sequence hole, or `L > H`
produces one `resync` at `H`. Heartbeats are SSE comments. Every connection ends
after at most 60 seconds so each reconnect rechecks the session. Sequence and
high-water JSON fields are decimal strings, matching SSE IDs without JavaScript
precision loss.

The library page is the sole frontend owner of that stream. Each mount — including
return from settings — opens a native `EventSource`, waits for `hello`, and runs
history restore inside a new snapshot epoch. Events after the epoch watermark are
buffered until the snapshot merges, then the owner is `live`. Targeted
`generation.created` invalidations update the selected song, loaded browse songs,
and loaded search hits through explicit adapters; events for songs that are still
in flight stay queued until those songs enter the loaded set. Browse and album
list writes keep already-loaded takes when a later summary would otherwise wipe
them. History restore
awaits every expanded album before the snapshot is ready so those tracks are in
the loaded set for the buffer flush. Window `focus` and `online` and document
`visibilitychange` to visible revalidate the selected song and any failed refresh,
not the whole browse page — a 200-song library would otherwise exceed the 120/min
IP limiter. The same three events reopen a dropped resource or job stream at once
instead of waiting out its backoff (`watchReconnectOpportunities` in
`sseReconnect.ts`), at most once per stream per `SSE_IMMEDIATE_REOPEN_MIN_GAP_MS`
(2 s, `ImmediateReopenGap`) — inside the gap a waiting stream keeps its
backoff, so switching apps back and forth cannot open dozens of streams; the gap
spaces only that reopen, so the event's debounced revalidation still runs, and so
does the restart of a first sync that failed with a visible error, which has no
backoff to wait on — and that backoff never waits longer than 10 seconds, so a take
finished while the phone was away arrives within seconds of its return. Missed
takes for other loaded songs arrive through EventSource replay. Song fetches run
with bounded concurrency. A 404 drops the song from the loaded set instead of
retrying forever; an open song found gone closes with the "Song not found" toast
and an entry that names its collection. A history restore never closes the
selected song: the load of that song decides a 404. A resync reloads the open
song once.
The open song editor reloads only when the selected song id changes or the user
explicitly applies a fresh song, including after deleting the version on screen.
A live refresh error stays visible across the 60-second reconnect; a later
successful fetch clears Retry. Only a refresh that failed for the network, with
a 5xx or with a 429 rate limit is fetched again on its own (on the next `hello`,
on focus and on the backoff below). A song answered with a `Retry-After` is never
fetched sooner than that deadline on any path — focus, `hello`, a job's refresh,
the backoff, and the musician's Retry too: the one place that fetches
(`drainPending`) drops it from the queue until the deadline passes, it stays failed
with its error shown, and the backoff fetches it once the deadline has passed. One
the server refused with any other 4xx is shown once and waits for the
musician's Retry, since another try would only repeat the refusal. A refresh that got no
answer at all is not an error of this owner: it sets no visible error and no Retry,
and the library shows no failure of its own. Whether the page can reach the server
has one owner, `stores/connectivity.ts`: it combines `navigator.onLine`, the
`online`/`offline` events and the resource stream's health, which the resource
sync owner reports (a `hello` means reachable; a stream failure carries no
status, so the auth probe decides, and only a probe the server never answered —
a network error or the edge's 502/503/504, `classifyAuthFailure` in
`stores/auth.ts` — means not reachable, while a 429 or a 500 comes from a server
that is there. While unreachable the owner probes once per
`RESOURCE_SYNC_RETURN_PROBE_INTERVAL_MS` (1 s); the first answer clears the strip
and reopens the stream at once through the same reopen gap). Surfaces read its
`offline` store and never decide on their own: the one `OfflineStrip` — a calm
neutral "You're offline — retrying" with no button — rests on the top edge of the
private transport bar, steps aside with it for the phone keyboard and full Now
Playing, and goes by itself once back online; the root layout marks
`html[data-offline]` so `app.css` adds the strip's height to `--player-height`
and the page (the phone's Generate bar included) stays above it; and Generate is
disabled with no reason text of its own. A failure becomes text in one place,
`describeFailure` in `api/fetch.ts`: the page's words for the key a refusal
names (`messageText`; a key the page does not know is logged and shows the
fallback, never the server's sentence), the server's own reason when it names no
key, otherwise the caller's named fallback — never a browser error's text. A
server `Refusal` (`refusals.py`, installed by `install_refusal_handler` on the
live and the test app) answers `{detail, message: {key, values}}`: `detail` is the
catalog's English sentence for agents and API clients, `message` the key and gap
values the page words itself; any other error keeps `{detail}`. While the strip shows,
a list the network swallowed (the rail's albums and playlists, rail search, Now
Playing's take details) shows nothing of its own, keeps what it listed and loads
again through the owner's `whenBackOnline`. Without the strip (a timeout, a
refused connection) the rail's albums, rail search and the take details load
again through `reloadWhileUnreachable` (`stores/connectivity.ts`) on a bounded
backoff, and only then name the failure (the rail and search with a Retry).
That owner also says what a failed load shows (`nameLoadFailure`, kept as its
`loadFailure` store: nothing while a reload is coming, the named fallback once
the backoff is spent and hidden again while the strip shows, the server's
reason otherwise) and schedules the reload a failure calls for
(`afterLoadFailure`); the reload itself belongs to the load's owner, so the
album list's bounded reload lives in `stores/libraryData.ts`, which the rail and
the wall only read. The Admin, My Voices and cleanup pages read through it, and
a list that never loaded claims no empty state; the admin panels' polling
(`stores/adminPolling.ts`) resumes once back online. An address page with
nothing loaded (playlist, album, song, take) keeps its one line
with Try again under the strip and opens by itself once back online. The audio
player words a lost network as its generic "Playback failed". Such a self-healing failed refresh retries on the streams'
backoff capped below 10 seconds, so a network that returns without an `online`
event still brings the take in; the next `online`, focus or visible event retries
at once, and the same events restart a bootstrap that failed. A bootstrap whose
stream never opened, or whose probe got no clean answer, also restarts itself on
that backoff, so the strip's "retrying" holds even when none of those events fires.
A first stream the browser closed for good — a non-200 answer, such as the
edge's 5xx while the server restarts, ends its native retries — counts as such a
failed bootstrap at once rather than waiting for errors that will never come.
The owner remembers the id of the last event it saw and reopens a dropped stream
with that `last_event_id` query cursor, so an event sent while the phone's screen
was off or the connection was down is replayed rather than lost. A completed or
partial job — a generate job included — also asks this owner to refresh its song
when its job stream reports the end, so the new take is in the list right after the
job tab shows its success toast even if the `generation.created` event fell into a
reconnect gap; both triggers are idempotent. A refresh asked for while the stream
has not bootstrapped yet waits for that bootstrap, even across another dropped
attempt. Other tabs update through the event.
The Generate button and the Takes status slot follow the take list rather than the
job stream: `generateAction` stops presenting a generate job as running once as
many takes as it was asked for, created since it started, are in the song's list,
even while its own stream still waits to report the end. Bootstrap failures retry a
bounded number of times, then surface one accessible Retry status rather than
hanging on `Loading...`. Unmount, logout, and 401/403 on `EventSource.onerror`
close the stream.

## API Endpoints

| Method | Path | Auth | Purpose |
|--------|------|------|---------|
| GET | `/api/albums?offset=0&limit=50` | user | List the caller's albums (an admin: every album they can open). Filters: `q` title contains, `sort=newest\|oldest\|title`, `owned=true` only the caller's own albums even for an admin (the song move picker's list). `has_more` is explicit. |
| GET | `/api/songs?offset=0&limit=50` | user | List the caller's songs (`album_id`, `q`, `sort`). `has_more` is explicit. |
| GET | `/api/library/search` | user | Keyset search of the caller's album and song titles (an admin: every album they can open). `q` required; `sort` is `newest` (default; creation time descending), `oldest` (creation time ascending) or `title` (lowercased title ascending, by code point: `Äpfel` sorts after `Zebra`). On an equal key an album comes before a song, then the id decides: ascending for `title` and `oldest`, descending for `newest`. The cursor carries the last hit's sort key (the lowercased title for `title`, the creation time otherwise), so walking every page of any sort yields each matching album and song exactly once, in that order. `next_cursor` is null iff `has_more` is false. Invalid or mismatched cursors are 422. |
| GET | `/api/library/listen` | user | Home's Listen: up to `limit` of the albums and playlists the caller listened in, after the first `offset` (default three from the start, at most 200 per read, `offset` at most 100000; out of range answers 422; the Library wall's Last played order reads every place in pages of 200), most recent listen first, ties album before playlist, then id. Only the caller's own listens count, so nobody else's listening, and no edit, take or creation, ever moves it. An album is dated by the caller's newest `UserSongWork.album_played_at` (a listen outside a playlist) on one of its live songs and names that song; legacy `played_at` rows are ignored. Albums are live, unarchived and ones `owner_filter` lets the caller open (an admin listens in other people's albums too). A playlist is the caller's own, dated by its `last_played_at`, and names its last-played song while one of its live entries holds it, else no song, so it resumes from its start; an entry is live while its take is not archived and its song is live on a live, unarchived album `owner_filter` lets the caller open, and only live entries are numbered. Each item carries `type`, `id`, `title`, `cover`/`album_covers` as `PlaylistResponse` has them, `song_id`, `song_title`, `song_number` (the song's 1-based place in the album's live songs in track order, or its first place among the playlist's live entries), `entry_id` (the ID of that same first live playlist occurrence; null for albums or absent live playlist targets) and `played_at` in UTC. Owner: `db/queries/activity.py#list_place_listens`, three statements independent of the number of places. |
| GET | `/api/library/write` | user | Home's Write: the three songs the caller worked on last, most recent work first, ties by song id. A song's work is the newest of the caller's own saved edit (`UserSongWork.edited_at` with its `edit_kind`; an edit saved before kinds existed reads as `edited`), the caller's own take that is not archived (`created_by`; a take without a recorded maker counts for no one), and the caller's own co-writer message about it (`role` `user`; replies never count). Listening never counts, and nobody else's work does. Songs are live, on live, unarchived albums `owner_filter` lets the caller open. Each item carries `song_id`, `song_title`, `album_id`, `album_title`, `cover` (the song's), `album_cover`, `work` (`SongWorkKind`: `created`, `lyrics`, `style`, `renamed`, `take`, `cowriter`, `edited`) and `worked_at` in UTC. Owner: `db/queries/activity.py#list_worked_songs`, one statement. |
| GET | `/api/library/pool-queue` | user | Ordered playable Mix/Picks/Keeps/All takes (`pool`, `shuffle`, `start_generation_id`) without ffmpeg concat. Uses a per-user rate limit (429; 503 if Redis is down). Empty pool 422; a scan window of only unplayable takes with more beyond it 422 saying so; foreign start 404. |
| GET | `/api/resource-events/stream` | user | User-exact `generation.created` SSE with fresh baseline, bounded replay after a `Last-Event-ID` header or `last_event_id` query cursor (the header wins when both are sent), gap resync, comment heartbeats, and 60-second reauthentication boundary. |
| POST | `/api/albums` | user | Create album |
| GET/POST/PUT/DELETE | `/api/albums/{id}/cover` | user | Read, upload/replace, select a private suggestion, or remove the album cover (JPEG/PNG; ownership 404) |
| POST/GET/DELETE | `/api/albums/{id}/cover-suggestions` | user | POST needs a browser session (a bearer gets 403) and asks the gateway's API group first: 503 `{"detail": {"problem": "unavailable"}}` without a gateway or with the issuer down, 403 with `not_enabled` or `sign_in_again`, and no job; it then creates one `cover` job after the active-job check. Songmaker sets no daily limit on cover suggestions: the gateway's budgets bound cover pictures. Publication and completion commit together, and album deletion retains the job with a null album reference. Each job makes one image and adds it to the album's pending suggestions, which stay until DELETE (the UI discards after ×, USE or Upload) or album deletion. The web container's one-at-a-time runner claims queued cover jobs; it owns startup recovery, reports interrupted running jobs as `server_restart`, and removes only their own suggestion. The music worker neither registers nor recovers covers. GET inspects the latest job state and private suggestions; DELETE deletes only the album's suggestions it names by `suggestion_id` or by the run that made them (`job_id`), refuses naming nothing with 422, and removes their files after the database commit. |
| GET | `/api/albums/{id}/cover-suggestions/{suggestion_id}` | user | Stream one private suggestion after the same album ownership check; no share route exists. |
| GET/POST/DELETE | `/api/songs/{id}/cover` | user | Read, upload/replace, or remove the song's own cover (JPEG/PNG; ownership 404). JSON `cover` is the song file or null — never the parent album's URLs. |
| DELETE | `/api/albums/{id}` | user | Delete album (cascade: songs, generations, files) |
| GET/PUT | `/api/songs/{id}` | user | Get/update song. A PUT rewrites the latest version in place until a queued or running job references it, or it has a take and the lyrics, prompt, BPM, key or length change; then it makes the next version. A save that changes no version content makes none. |
| PUT | `/api/songs/{id}/album` | user | Move the caller's own song to another of their own albums, as its last track |
| DELETE | `/api/versions/{id}?delete_generations=false` | user | Delete one version of a song: a missing version, or one the caller cannot open, answers 404; the owner, or an admin (every song they can open), may delete. `delete_generations=true` also deletes its takes. While a queued or running take job references the version, answers 409 "This version has a take rendering; wait for it to finish or cancel it." and changes nothing. |
| POST | `/api/songs` | user | Create song in album |
| POST | `/api/songs/{id}/generate` | user | Submit generation job (→ music queue). Like repaint and cover, missing music/online ACE-Step workers return 503 {detail, message, error_type, job_id}: "Generating isn't available right now.", its token, generation_unavailable, and the stored FAILED job ID. |
| POST | `/api/songs/{id}/listen` | user | Record that a playable song was started; this moves the caller's own Listen without changing any edit time, and leaves the song itself alone. Every accepted listen stamps the caller's own `UserSongWork.played_at`, and one without a `playlist_id` also its `album_played_at`. An optional body `{ "playlist_id": … }` names the caller's playlist it was played from, which then also records `last_played_at` and `last_played_song_id` on that playlist without changing its edit time. Checks run in order: song ownership 404, unplayable song 422, playlist unknown or not the caller's (admins included) 404, playlist without a take of the song 422. A rejected request records nothing. |
| GET | `/api/songs/{id}/active-generation` | user | The song's newest queued/running generate job, or `null` if none. Ownership 404. Hydrates the song on entry so the frontend can reopen the job's SSE stream after a reload. |
| GET | `/api/songs/{id}/last-failed-generation` | user | The song's last generate/repaint/cover job when FAILED or typed OOM PARTIAL with a completion timestamp; `null` once a newer attempt (any status) or a non-archived take created strictly after completion supersedes it. Historical timestamp-less PARTIAL rows are not backfilled. Ownership 404. Hydrates the take-list failure banner on page load/reopen; live SSE always wins over it. |
| GET | `/api/generations/{id}/evidence` | owner | Check the take's raw WAV, master WAV, MP3 and recipe against the record written with it: `intact`, `changed` with the changed parts, or `unrecorded`, with the take's `anchor` (`unanchored`, `pending`, `complete`, its day, record document and OpenTimestamps proof). 404 for another person's take, an admin's included; 503 while the store is unreachable. |
| POST | `/api/generations/{id}/score` | user | Submit scoring job (→ scoring queue) |
| POST | `/api/generations/{id}/rate` | user | Rate a generation |
| POST | `/api/generations/{id}/pick` | user | Pick best generation. 409 "Restore this take first." on an archived take; `keep` and the take share and playlist add routes answer the same. |
| GET | `/api/jobs/{id}` | user | Poll job status (includes queue_position; a running generate job also its `phase`, take counters and `remaining_time_estimate`) |
| POST | `/api/jobs/{id}/cancel` | user | Cancel a queued or running job (409 if not active). Terminal; later progress/finalize cannot overwrite. Does not stop in-flight GPU inference. A cover picture stops on whichever web process draws it ("The cover picture"), and a co-writer turn on whichever web process runs it. |
| POST | `/api/chat/turn` | user | Co-writer turn — SSE stream of assistant text, tool calls, and a final event with persisted messages. The user message is persisted when the turn starts; the turn then runs as a task of its own, so a client that disconnects only stops listening, and the reply and any song edits persist when the turn completes. A turn that ends without a reply keeps the message it was started with (never withdrawn), and a turn that resends that unanswered message's exact text answers it instead of repeating it. Songmaker counts no turns against a limit of its own; the gateway's per-person and per-app budgets bound them. One turn runs per user at a time: a turn sent while another still runs is refused with 409, checked under the rate-limit lock, and the panel that is refused follows the running turn. `GET /api/conversations/{id}` reports `turn_running` from the user's active chat job; a chat job whose web process is gone fails within one tick of a clean stop, or within the lease TTL plus a tick of a crash ("Stale-job recovery"), since no turn survives its process, and the stale-job reaper ends one whose heartbeat stops; the panel follows a turn only while it is true and shows a trailing user message of a turn that no longer runs as unanswered, with Try again. A panel whose stream drops without the server's own error frame (network loss, timeout, an early end) re-reads the conversation and follows or shows that turn; it names a failure only when the message never reached the server — decided by the persisted message ids, not by text alone, so a repeated "ok" is never mistaken for the answered one before it. The turn runs through the gateway ("The co-writer turn" above); a refused or failed run emits exactly one error frame with a `problem` (`unavailable` 503, `busy` 429 with `retry_after_seconds`, `not_enabled` 403, `sign_in_again` 401) and never a local provider. |
| GET | `/api/settings/cowriter` | user | The history-tail budget alone. |
| PUT | `/api/settings/cowriter` | admin | Persist the history-tail budget; a value out of range, or any other field, is rejected with 422. |
| GET | `/api/settings/generation-builtins` | user | The built-in generation parameters of every model, keyed by model. |
| GET | `/api/settings/generation-defaults` | user | The saved default generation parameters, keyed by model; a model with none saved is absent. While none is saved for any model, a legacy defaults file in the data directory is moved into the database once and answered. |
| PUT | `/api/settings/generation-defaults` | admin | Save the default generation parameters per model: each model in the body replaces its saved parameters and models left out stay as they are. A body that is not an object keyed by model, or that names a model the app does not offer, answers 422 and saves nothing. |
| GET | `/api/settings/models/all` | admin | Every model, inactive ones included; a member is refused with 403. |
| PUT | `/api/settings/models/{id}?active=<bool>` | admin | Switch the model on or off and audit `active=<bool>`; answers the model's `id` and `is_active`. A switched-off model leaves `GET /api/settings/models` and a preset naming it answers 400. An unknown id answers 404 "Model not found" and audits nothing; a member is refused with 403. |
| PUT | `/api/settings/rate-limits` | admin | Save the global rate-limit settings. An unknown key answers 400 "Unknown setting keys: [...]", a negative value 400 "Value for <key> must be non-negative"; either saves none of the request's keys. |
| GET/PUT | `/api/settings/theme` | user | The person's `light`, `dark` or `system` (follow the device) choice, new people start at `system`; any other value is rejected with 422. |
| POST | `/api/settings/presets` | user | Create the caller's generation preset. A name the caller already uses for the same model answers 409 "A preset with that name already exists" and creates nothing; the check is per person, so another person may reuse the name. A `model_mode` the app does not offer answers 422 and creates nothing. |
| PUT | `/api/settings/presets/{id}` | user | Update the caller's own preset (name, params, default; never the model). An id that is not the caller's own, another person's or a shared preset, answers 404 "Preset not found", admins included. An update without a name, or with the preset's own name, skips the name check; a rename onto another of the caller's presets for the same model answers 409 with the create words and changes nothing. |
| DELETE | `/api/settings/presets/{id}` | user | Delete the caller's own preset; an unknown, another person's or shared id answers 404 "Preset not found" and deletes nothing. |
| POST | `/api/settings/presets/{id}/set-default` | user | Make the caller's own preset the default for its model and clear the previous one; another person's or a shared id answers 404 "Preset not found". |
| PUT | `/api/settings/default-config` | user | The caller's default for new songs: `null`, a built-in (`sft`, `turbo`), one of the caller's presets or a shared preset answers 200; anything else, another person's preset included, answers 400 "Invalid config: must be null, 'sft', 'turbo', or a preset ID". |
| GET | `/api/memory` | user | Durable co-writer memory (`?song_id=` adds song + album scopes) |
| PUT | `/api/memory/user` | user | Replace user-scope co-writer memory |
| PUT | `/api/memory/songs/{id}` | user | Replace song-scope co-writer memory |
| PUT | `/api/memory/albums/{id}` | user | Replace album-scope co-writer notes |
| GET | `/api/release` | user | The release tag and commit the running image was built for, the `release` object `/health/details` also reports; Settings › About shows it |
| * | `/api/admin/*` | admin | ACE-Step control |
| GET | `/api/auth/me` | user | The signed-in account |
| GET | `/auth/start` | public | Start the Keycloak sign-in (303); `next` is a path of this app |
| GET | `/auth/callback` | public | Finish the sign-in: 303 to `next` or `/`, to `/no-access` for a non-member, else 403 with the SPA shell |
| POST | `/logout` | public | End the session and answer the page that ends the Keycloak session |
| GET | `/health` | public | The readiness status, `ok` or `degraded`, and nothing else; 503 while the process cannot serve (see `/health/details` below) |
| GET | `/health/details` | monitoring token | Per-worker status, DB, Redis, ACE-Step, queue depths, background loops, running release and commit |
| GET | `/metrics` | monitoring token | Job stats, HTTP counters, VRAM usage (Prometheus) |
| POST/DELETE | `/api/albums/{id}/share` | user | Enable/revoke album sharing |
| POST/DELETE | `/api/songs/{id}/share` | user | Enable/revoke song sharing. An archived Pick is not kept by it. |
| POST/DELETE | `/api/generations/{id}/share` | user | Enable/revoke generation sharing. POST answers 409 "Restore this take first." on an archived take. |
| POST/DELETE | `/api/playlists/{id}/share` | user | Enable/revoke playlist sharing |
| GET | `/api/references` | user | `{references, usage, countdown_epoch}`: the caller's own reference recordings (an admin gets only their own), newest first with the id ordering rows of one instant, and `usage` with `files` and `bytes` as admission counts them (`owner_reference_usage`) beside `file_limit` and `byte_limit` from the settings; Settings › References shows both, with its Upload button and the meter from 80 % of either limit. `duration_sec` is `null` when unmeasured. Each row carries `used_by_versions` and `used_by_takes`, the counts of saved versions and takes (archived, or of a trashed song or album) that link it, and `in_use`, true exactly when either is above 0; the upload answers 0, 0 and `false`. `is_kept` is true while the owner keeps the reference; the upload answers `false`. Each row also carries `deletes_at`, the date the daily run takes the reference (formula under `ReferenceRecording`), `null` for a kept row and for one the same read counts as in use; `countdown_epoch` is the publication epoch when any row carries a date, `null` otherwise. Both keys are always present; the upload answer has neither and is unchanged. |
| GET | `/api/references/{id}/uses` | user | Where the caller's own reference is linked: `{versions, takes}`, newest first, exactly the links the list counts. Each carries `song_id`, `song_title`, `song_slug`, `album_id` and `is_trashed` (the song or its album is in the trash); a version adds `version_number`, a take adds `generation_number`, `version_number` (`null` without one), `is_archived` and `audio_duration_sec`. A foreign or unknown id answers the global 404 (an admin has no bypass). |
| GET | `/api/references/{id}/audio` | user | The caller's own reference recording as audio, with Range (206, 416). Only the owner reads it: a foreign or unknown id, a missing file and a rejected path all answer the global 404, and an admin has no bypass. Media rate class. |
| POST | `/api/references/{id}/keep`, `/api/references/{id}/unkeep` | user | Keep or unkeep the caller's own reference recording under its row lock; 200 `{"status":"ok"}`. Keep sets `is_kept` and clears the stamp, so no automatic deletion takes it. Unkeep of a kept row clears `is_kept` and starts a fresh full countdown: it stamps the row now when no version or take links it. A repeat changes nothing, and unkeep of an unkept row leaves its stamp as it is. A foreign or unknown id answers the global 404 (an admin has no bypass). No audit record. |
| POST | `/api/references/countdown-shown` | user | `{epoch}`: publish the reference countdown once with the server's instant; 204 when the epoch is the current row's, 409 otherwise (nothing written) |
| DELETE | `/api/references/{id}` | user | Delete the caller's own unused reference recording: row first (with an audit record), then its file at once; 204. A foreign or unknown id answers the global 404 (an admin has no bypass); a reference a saved version or a take links answers 409 `{"detail":"Reference audio is in use."}`; a stored path that is not `<user>/refs/<one name>` answers 500 and keeps the row. A file whose unlink fails still answers 204; the daily reconciliation removes it. |
| GET | `/shared/{slug}` | public | Read-only album JSON (no auth, rate-limited). `cover` is present only while shared and the file exists. |
| GET | `/shared/song/{slug}` | public | Read-only song JSON (no auth, rate-limited). `cover` is present only while shared and the song file exists; `album_cover` is the parent album art, gated by this song share. |
| GET | `/shared/gen/{slug}` | public | Read-only generation JSON (no auth, rate-limited). `album_cover` is the parent album art, gated by this generation share. A take whose song (or album) was deleted answers 404 here and on its audio and album-cover routes, like an unshared one (`db/queries/generations.py#get_presented_generation`). |
| GET | `/shared/playlist/{slug}` | public | Read-only playlist JSON (no auth, rate-limited) |
| GET | `/shared/{slug}/cover` | public | Stream the shared album cover after the same share-slug gate as album JSON |
| GET | `/shared/song/{slug}/cover` | public | Stream the shared song's own cover after the song share-slug gate. 404 when the song has no file of its own, even if the album has one. |
| GET | `/shared/song/{slug}/album-cover` | public | Stream the parent album cover after the same song share-slug gate as song JSON. |
| GET | `/shared/gen/{slug}/album-cover` | public | Stream the parent album cover after the same generation share-slug gate as generation JSON. |
| GET | `/shared/{slug}/audio/{file}` | public | Stream shared album audio by take id (`{generation_id}.mp3`) once the share presents that take |
| GET | `/shared/song/{slug}/audio/{file}` | public | Stream shared song audio by take id (`{generation_id}.mp3`) once the share presents that take |
| GET | `/shared/gen/{slug}/audio/{file}` | public | Stream the shared take's audio by its id (`{generation_id}.mp3`) |
| GET | `/shared/playlist/{slug}/audio/{file}` | public | Stream shared playlist audio by take id (`{generation_id}.mp3`) once the playlist presents that take |
| GET | `/audio/{owner_id}/{file}` | user | Serve audio files (MP3/WAV, ownership-checked by user ID) |

## Generation Flow

```
POST /api/songs/{id}/generate  (optional: {"model": "sft"} for model validation)
  → rate limit check (per-user, advisory lock)
  → ownership check
  → model validation (if specified — reject 409 if active model doesn't match)
  → create Job record (with its payload) + audit log entry (a generation nothing can run
    commits already failed and answers 503)
  → commit, then publish a wake on `queue/music`
  → music worker: claim the next due queued row (queued → running), then run_generation_job()
    → pick then atomically Lua-admit one online acestep-worker for the full take series
      → LoRA hold: put the Job back in the queue (`run_after` one poll ahead); the next claim after that time runs it
    → build config (model defaults + admin defaults + preset + song params)
      → POST /load_model if the target mode is not loaded
      → POST /generate and consume /tasks/{id}/stream SSE until done
    → fetch the take over the authenticated worker HTTP (`GET /tasks/{id}/result`, size-limited by `GENERATION_RESULT_MAX_BYTES`, one attempt) into music's own temp file, then `DELETE` the worker's copy
    → persist Generation + per-user `generation.created` event atomically
    → decode → splice if repaint → master (multiband compress, LUFS normalize) → MP3
    → create Generation record in DB
  → Job status: completed

Cancel (POST /api/jobs/{id}/cancel) sets status=cancelled and completed_at.
`update_job_status` is a no-op once the job is already terminal, so progress
callbacks and finalize cannot revive a cancelled job. The generation runner
stops before setup, before each variant, after the worker returns, and before
persist. A cancelled job's row is no longer queued, so a handler's claim fails and it runs nothing.
In-flight ACE-Step GPU work is not interrupted (issue #30 Phase 2).
```

The job stream emits on every change of status, progress, `phase`, take counters, `queue_reason_message`, `queue_position`, `error_message`, `completed_takes` or `error_type` — a phase-only or reason-only change included, never a change of `remaining_time_estimate` alone; it does not decide or mutate GPU admission.

## Scoring Flow

A scoring run calls no provider: the scorer child runs every requested scorer
and the worker stores what came back; no scoring run makes a coherence verdict.

```
POST /api/generations/{id}/score
  → ownership check
  → scoring signal check (503 before any row exists: a committed row is claimable at once)
  → rate limit check (per-user, advisory lock)
  → create Job record (with its payload) + audit log entry, committed
  → publish a wake on `queue/score` (no job travels in it)
  → scoring worker: claim the due queued row (`claim_next_queued_job`), then
    run_scoring_job(device=SCORING_DEVICE) from the row's payload
    → ScorerProcess.score() dispatches to a long-lived subprocess:
      Subprocess calls run_scoring_pipeline() with parallel execution:
        GPU scorers (audiobox) run sequentially
        CPU scorers (text_accuracy via faster-whisper, emotional_dynamics,
          bpm_accuracy, silence_detection, spectral_quality) run concurrently
        Each scorer fault-isolated: one failure does not block others
      Parent kills subprocess on timeout (SIGKILL), freeing GPU memory
    → merge scores + whisper_text + whisper_cues into DB
  → Job status: completed, failed or cancelled
```

**Every scorer reports its own outcome.** `SongScores.runs` carries one
`ScorerRun` per requested scorer — `ok`, `failed`, `timed_out`, or `skipped`
(with the reason, e.g. a scorer module that could not be imported). Persisting replaces exactly the `output_keys` of the scorers that
came back `ok`, so a scorer that timed out or failed leaves the value it stored
in an earlier run untouched; a whole run of failures changes nothing. The job
log line names every scorer's outcome.

**The scorer child holds no credential.** It loads third-party model weights and
is spawned with `SECRET_ENV_KEYS` scrubbed, and no scorer calls an external
service, so `PipelineConfig` carries no secret (issue #176; see
docs/security.md). `TextAccuracyScore.transcript` is the single owner of the
transcribed text; `Generation.whisper_text` stores it. The stored keys
`lyrical_coherence` and `lyrical_summary` are no
scorer's output: a scoring run leaves them as they are, and only the
co-writer's `save_coherence_verdict` tool writes them.

**Timeouts are per scorer.** `SCORER_TIMEOUT_SECONDS` (120) is the default
budget; `TEXT_ACCURACY_TIMEOUT_SECONDS` (300) gives Whisper its own, because a
cold model load counts against it. Each budget is a ceiling, not a target: a
scorer that blows it is abandoned, not waited for, so the run keeps moving with
that scorer's stored value. Abandoned is not stopped, though — that scorer's
thread still holds the child's models and GPU memory, so a run in which a
scorer timed out recycles the scorer subprocess once its values
are persisted (`ScorerProcess.recycle()`), and the next request pays a model
reload for a clean child. The recycle is prompt GPU reclaim, not the guarantee: `ScorerProcess` marks
such a child tainted under its request lock and never hands it to another
request, so a job cancelled before it could recycle changes nothing. The outer
subprocess watchdog covers the child's single concurrent phase — its slowest
scorer budget plus headroom — and never drops below
`SCORING_PIPELINE_TIMEOUT_SECONDS`. If it fired first the subprocess would be
SIGKILLed and even the values the run did produce would be lost.
`WORKER_JOB_TIMEOUT` must stay above the whole job: the child watchdog plus its margin.

`whisper_cues` is a JSON list of `{start, end, text}` from faster-whisper segments (start/end in seconds), each optionally carrying `words`, the same shape one level finer, from `word_timestamps=True` (#142). `null` means never scored or a legacy row; a list (including `[]`) means text_accuracy ran and stored whatever usable cues it produced. A cue without `words` was scored before word timestamps existed and gets them only through a re-score (#132) — the key is omitted rather than stored as `null`, so those rows keep their original shape. `whisper_text` is the same cue texts joined with newlines. Missing timings are not invented.

## Worker Architecture

```
                         ┌─ jobs rows (generate, lora_training, model jobs) + wake queue/music → Music Worker(s)
  API ─→ route by type ──┤
                         └─ jobs rows (type score) + wake queue/score → Scoring Worker(s)

  Chat runs inline in the API process (no job queue), as a task of its own:
  a client that disconnects stops listening, not the turn.
```

**Music worker** (`music_worker.py`):
- Thin orchestrator — no GPU, no ACE-Step process. Dispatches generation jobs
  to acestep-worker peer containers via the scheduler (`scheduler.py`).
- Handles `generate`, `load_model_on_worker`, `download_model_on_worker`, and
  `lora_training` jobs, claimed from their rows ("Queued job lifecycle" below)
- `MUSIC_MAX_JOBS` places, 2 by default (concurrent SSE consumers; the actual generation runs on the
  acestep-worker); each job runs within `WORKER_JOB_TIMEOUT`, a LoRA training within
  `LORA_TRAINING_JOB_TIMEOUT`
- Started as `python -m songmaker_cli.music_worker`, which runs `MusicWorker().run()`. The
  claiming loop and the crons are the tasks of one `asyncio.TaskGroup`, so a stop signal ends both
  (a running job drains within `WORKER_DRAIN_TIMEOUT`, which platform's grace period for
  music-worker and scoring-worker must stay above, together with the stop work, so a change moves
  both), and one that raises ends the worker process loudly while the lease is released.
- Crons: audits orphaned audio files and applies file-expiry cleanup every even minute; once a
  day (`DAILY_CLEANUP_HOUR_UTC`) it deletes audit-log entries older than
  `AUDIT_LOG_RETENTION_DAYS`, applies generation retention and removes
  reference-audio files that no row names, reconciles the reference
  `unused_since` stamps and then deletes the references whose announced date
  has passed, and removes the voices deleted more than `FINAL_DELETION_DAYS` ago with their
  rows and their directory (the directory first, the rows once it is gone, so a directory that
  stays keeps its rows for the next run). They are keys of one tandem `Deadlines` of kind
  `worker-crons` (`cron_schedule.py`), and tandem's `serve_due` is the claiming loop: it claims each due key
  once across all workers, extends the claim while the body runs and calls `done` after it. Redis
  TIME is the only clock: a run ends with `recur`, which arms the key for the next tick
  (`next_tick`) computed from it. Each round arms every cron absent from Redis due now, so a
  missed tick runs once after a restart and a Redis that lost its data costs one more run of
  the idempotent bodies, never a skipped day; a due key of no known cron is cancelled with a
  warning. A body that raises is recurred like one that returns and waits for its next tick. A
  stop gives a running body `CRON_STOP_WAIT_SECONDS` (two thirds of `CRON_CLAIM_FOR_SECONDS`,
  the part of its claim a stop leaves) before it is cut, so no other worker starts a body that
  still runs here; a body cut is not recurred and runs again on another worker when its claim
  runs out. A due time runs up to `CRON_EVERY_SECONDS` late. A web process fails a stopped worker's running jobs through the
  owner lease; see "Owner liveness". Whether a music worker lives is read from the lease family
  `music-worker` and its readiness from its own owner lease; see "Owner liveness".
- Fetches each take from the worker over HTTP (no shared output volume; a failed fetch is one failed take), post-processes it → mastered MP3 → DB row in `asyncio.to_thread`

**Scoring worker** (`scoring_worker.py`):
- Owns scorer subprocess (Whisper, AudioBox, audio scorers); calls no provider,
  so the worker holds no provider credential; the subprocess is spawned with
  `SECRET_ENV_KEYS` scrubbed
- Handles `score` jobs, claimed from their rows ("Queued job lifecycle" below); each runs within
  `WORKER_JOB_TIMEOUT`, and one still running then ends `failed` with `error_type = "timeout"` and the
  stored message `jobFailure.tookTooLong`; the scorer thread of that job cannot be cancelled and
  writes nothing late, because its row has ended
- Loads Whisper and AudioBox from files pinned by hash in its image
  (`SCORING_WHISPER_MODEL_DIR`, `SCORING_AUDIOBOX_CHECKPOINT`), never from the
  Hugging Face Hub ([security](security.md))
- Device configurable via `SCORING_DEVICE` env var (`cpu` or `cuda`)
- One place by default, configurable via `SCORING_MAX_JOBS`
- Started as `python -m songmaker_cli.scoring_worker`, which runs `ScoringWorker().run()`. Its
  scorer subprocess manager exists before the claiming loop starts and is shut down after the loop
  has drained, before the lease ends. Its lease in the `scoring-worker` family says it lives
  ("Worker liveness and readiness" below)

**Shared infrastructure** (`worker_base.py`):
- DB singleton with thread-safe initialization
- Path helpers (`audio_dir()`, `data_dir()`)
- Timeout constants, terminal status set
- Common startup and shutdown for every named worker job type, and the
  worker's owner id and lease. MusicWorker executes the model jobs `generate`, `lora_training`,
  `load_model_on_worker`, and `download_model_on_worker`; the ACE-Step worker
  performs their HTTP model-serving portion. The scoring worker owns `score`.
- A worker writes its owner id on every job it runs and holds an owner lease
  (tandem's `Leases`, family `owner`) on a Redis client of its own, made by
  `create_async_redis`: started at startup after the database has opened, renewed
  every `OWNER_LEASE_REFRESH_SECONDS`, ended at shutdown before the DB pool is
  disposed. A worker fails no job at start or stop; a web
  process fails the `RUNNING` jobs of an owner whose lease is gone (stale-job
  recovery below). Queued work remains in its rows for a replacement worker to claim after a
  deploy. A worker's own client retries a refused or lost connection, and the loops' next poll
  rides out a Redis outage; a stop signal ends the worker within seconds during it.
- Each process follows the wake channel on a client of its own with no `socket_timeout` and with
  TCP keepalive (`create_async_redis(..., follows_wakes=True)`), and publishes on its bounded
  client: a worker follows on `wake_redis` (`WorkerBase`), a web process on `AppContext.wake_redis`,
  closed at shutdown, through `AppContext.following_wake_channel`; `AppContext.wake_channel`
  publishes on `async_redis`. Below redis-py 8.2 a quiet subscription ends at its client's
  `socket_timeout` and tandem subscribes again (WAKE-30), which would make a running cover's cancel
  listener re-read the job every 2 s; songmaker's lock holds redis-py below 8.2, so the second client stays
  until tandem's floor and the lock reach 8.2.
- `WorkerBase.run()` is the entry of every worker process: it installs the stop-signal handlers
  (SIGINT and SIGTERM) first, so a stop that arrives while `start()` waits for the database or opens
  the lease ends the worker through `stop()` within seconds, holding no lease; then it starts (readiness
  file, database, lease), serves every task of `servings()` in one `TaskGroup`, and ends the lease and
  the pool after the servings have ended. The wait for the database runs in a thread and a stop
  request ends its pauses.
- A job row carries its arguments: `jobs.payload` (binary JSON) holds the typed record of its job
  type (`job_payloads.py`, read and written through `JobPayloadColumn`), stored by `create_job` in
  the transaction that creates the row, and `jobs.run_after` holds the time a
  queued job waits until: now for a new job, one poll ahead for a put-back job; a claim clears it.
  `claim_next_queued_job` reads both, so the row is the only copy of a music or score job's
  arguments. A requeue that sends fewer arguments (the takes a generate job has left) stores
  them on the row in the same write. Cover and chat jobs run from their
  own row and have no payload. A claim moves the row from
  queued to running by one conditional UPDATE that names the worker as owner
  (`claim_next_queued_job`, the statement `claim_next_cover_job` shares), so a job reaches one
  worker. A GPU-hold requeue writes the row back to queued, without an owner and with `run_after`;
  no message is sent, and the next claim after that time runs it.
- Orphaned file audit (`audit_orphaned_files()`) — logs disk files with no DB record

**Queued job lifecycle** (`job_queue.py`, `scoring_worker.py`, `music_worker.py`). The row is the queue entry; no
Redis key holds a score or music job, so a flush of Redis or a web process that dies after its commit
loses none. The music queue (`queue/music`: `generate`, `lora_training`, `load_model_on_worker`,
`download_model_on_worker`) follows the same steps as the score queue below; it differs in four things:
the web process reads the capacity a generation needs (music worker alive, an online ACE-Step
worker) before it creates the row, and a generation nothing can run commits already failed, so no
worker claims it before the refusal; one loop claims the four types, oldest `run_after` first; each job runs within
`WORKER_JOB_TIMEOUT`, a LoRA training within `LORA_TRAINING_JOB_TIMEOUT`; and LoRA training yields to a
generation that is queued or claimed and has not started a take, so a generation claimed but not yet
admitted never waits behind a whole training run.

1. The web process first checks that the scoring signal is `alive`, the restart grace included
   (the music worker, for an auto-score, and the score backfill ask whether the roster has a live
   holder right now). A committed row is claimable at once, so a refusal never follows it. It then commits the
   `queued` row with its `ScorePayload` and `run_after = now`, then publishes a wake on the app's wake channel
   (tandem `WakeChannel`, address `queue/score`, built by `job_queue.app_wake_channel`). A wake that
   cannot be sent is logged and costs nothing but the poll's delay.
2. The scoring worker's `serve_queue` loop claims one due row at a time while it has a free
   place (`SCORING_MAX_JOBS`): `claim_next_queued_job` selects the queued row of the type whose
   `run_after` has passed, oldest first, with `FOR UPDATE SKIP LOCKED`, and moves it to
   `running` in the same statement, writing the worker's owner id and lease generation
   (`owner_columns`). Two workers never take one row; a cancelled row keeps its `run_after`
   but is not queued, and a queued row of any type without a `run_after` (written before rows
   carried arguments) is claimed, and a row without a payload fails as `setup_error`.
3. The loop looks for due rows when a wake for `queue/score` arrives, when the subscription
   confirms (the first time and after every reconnect: `on_resync` only sets an event the loop
   task reads), when a job ends, and every `QUEUE_POLL_INTERVAL_SECONDS` as the backstop; a lost wake delays a job
   by at most that interval. A Redis that is down at start leaves the loop polling alone.
4. It runs the job from the claimed row's payload and writes its one `queued_job.ended` line. A
   claimed row whose payload is not a score payload fails as unexpected. A stop signal ends
   the claiming at once and waits `WORKER_DRAIN_TIMEOUT` for the running job; one still
   running keeps its row, which the owner lease hands to the reaper.

Recovery judges a score row by its owner stamp like every other row: a `running` row whose
owner lease is gone fails with the restart verdict. A `running` score row with no owner id (a
worker that did not stamp owners) has no owner verdict and is never claimed again; only its
heartbeat bound (`SCORE_JOB_HEARTBEAT_STALE_THRESHOLD_SECONDS`) fails it. The queue depth in
`/health/details` and `/metrics` counts the queued rows of each queue.

**Stale-job recovery** (web process — #446, #456): The lifecycle loop is the
one periodic owner for every job type: `chat`, `generate`, `score`,
`lora_training`, `load_model_on_worker`, and `download_model_on_worker`. It
reads ephemeral worker signals and passes their `alive`, `dead`, or `unknown`
value into the single generic `recover_stale_jobs_by_age_and_type()` DB rule;
the query layer never reads Redis. A queued job with a known-dead execution
worker fails as `No worker alive for this job type` after its signal's grace.
The queued-age guard fails a job as `Queued too long` only when the signal is
unknown. Running jobs still use `heartbeat_at`. A worker restart is
decided by the owner lease ("Owner liveness"), not by this rule. An
active job type without a policy-table row is a loop failure and is exposed by
`/health/details`; it is never silently skipped.
The request path supplies the same Redis-derived liveness map before it
reclaims a submitting user's stale jobs, so admission and lifecycle recovery
apply the same queued-job rule.

**Owner liveness** (web and worker processes). Every web process has an owner id
(`AppContext.owner_id`, a uuid) and every worker process one of its own
(`WorkerBase.owner_id`). A process writes its id on the jobs it runs: a chat job when
the turn starts, a cover job when it claims it, a worker job (generation, LoRA
training, scoring, model load and download) when it first marks it running
(`jobs.owner_id` and `jobs.owner_generation`, nullable, written together by
`db.queries.jobs.owner_columns` from the process's `JobOwner`: its id and the generation of its
lease; a job that waits in a queue has none and gets no owner verdict, and a row written before
generations were stored has an owner without a generation and is judged by its owner alone). Its lease is a holder of tandem's `Leases` in the family `owner`,
built by `worker_liveness.owner_leases` for every process from the same spans: a lease lasts
`OWNER_LEASE_TTL_SECONDS` (15 s) and is renewed every `OWNER_LEASE_REFRESH_SECONDS` (5 s) by
`worker_liveness.keep_owner_lease` (`Leases.kept`), in a web process from the end of start-up to
the end of `lifespan`, in a worker from after its database has opened to its `stop()`. A
web process holds one bounded asyncio client (`AppContext.async_redis`), which serves the leases,
the wake publishing, the tick locks, the stream slots and every Redis read of the web (the GPU
workers' heartbeats, queue depths and failure markers, the score backfill's attempt counters), so
each of those reads ends in `REDIS_SOCKET_TIMEOUT_SECONDS` and retries a lost connection; the
sync client serves everything else. The `owner_gone_reaper` loop of every web process runs
`lifecycle.fail_jobs_of_dead_owners` every `OWNER_GONE_CHECK_INTERVAL_SECONDS`
(5 s) and once at start: it reads the owner stamps of active jobs (`active_job_owner_stamps`: owner and generation) first,
then their leases through `Leases.state` (`worker_liveness.owner_lease_liveness`)
(`alive`, `gone` or `unknown`); a stamp whose generation is not the live lease's reads `gone`,
for that lease lapsed. It fails the active jobs of every `gone` stamp, whether of a web
process or a worker, with the one
restart verdict `JOB_ERROR_SERVER_RESTARTED` (`error_type` `server_restart`), then
removes the suggestion and staging directory of the covers it ended and fails the voice of each
training job it failed (`reconcile_crashed_loras()`). The `owner_lapses` loop
(`Leases.serve_lapses`) runs the same pass as soon as a lease has ended or expired, on the one
web process that claims the lapse; tandem rides out a refusal of Redis like an outage, so a refusal
ends no loop and shows as tandem's `lapse_round.ended` warning, never in `owner_lapses`. No lock orders the processes: the failing update is
conditional on the row it read. Only a web
process reads leases, so a worker's jobs end while a web process runs. A start of
either kind leaves a live sibling's jobs alone; a clean stop ends the stopped
process's jobs within one tick after its lifespan or its worker shutdown ends, a
crash within the lease span plus a tick. A worker that is cancelled at its shutdown
ends its running generation and LoRA jobs itself. A killed generation never releases its admission on the ACE-Step worker, so the
owner pass and the stale-job reaper, after each has committed, remove the admitted job ids whose job is
terminal from every registered worker's set (`reconcile_admitted_generations`). A Redis that cannot be read
skips that removal until the next pass or tick. After a clean restart the
panel shows "Try again" at once; after a crash within 20 s.

`unknown` never fails a job. A Redis that cannot be read fails the pass, which the
`owner_gone_reaper` loop health shows in `/health/details`, and fails nothing. A
Redis that lost its data reads an absent lease `unknown` until the lease span has passed
since the first command after the loss (tandem's epoch), by when the pods have renewed
their leases; an owner id the reading lacks is `unknown`. The job pass judges this process's own jobs
like any other's, so a job of a generation its lease lost fails although the process lives on; after an
empty restart, a live owner's stamped jobs of the lost generation fail on the first pass after its
renewal, while rows without a generation follow their owner. A renewal that fails is retried every interval and logged by tandem; the
`owner_gone_reaper` tick reads this process's own lease, and the `owner_lease`
loop health shows in `/health/details` when the roster of live leases lacks it (`owner_lapses` shows the failure of the lapse
pass only, not a refusal of Redis). A pod that lost its lease while alive (a Redis outage longer than the
lease span) may see a sibling fail its jobs; every later write of that job then refuses, as
for any terminal job. When its lease starts anew, `keep_owner_lease` sees the changed
generation of tandem's `Hold`, logs it as a start and, in a web process, removes what every
cover whose stored status has ended left behind (`lifecycle.reconcile_ended_covers`). A job a process wrote under the new
generation names a stamp the pass that read the old one does not know, so it keeps running, and
the stored job status still fences every write to a job that was failed. A process keeps running its old-generation jobs after a renewal, and each job lands its result only while its row is active: a voice training takes the lock of its row (`lock_active_job`) before it validates the trainer's output, moves the adapter, saves the model mode and marks the voice ready, and writes every other change of its voice under the same lock: its failure, whether the trainer erred, the drain cancelled it or it waited too long for generations, the ready mark of a previous adapter restored after a failed replacement, and each progress tier, the preprocessing mark that opens them included; a training whose row has ended lands none of these, and a result that finds its row ended removes only its own temporary output. A cover's staging directory is named by its job id alone, so it
is removed also when the album was deleted. A crashed LoRA training leaves its voice in
training until the next stale-job reaper tick reconciles it.

**Worker liveness and readiness.** The owner family holds the bare ids of web processes
too, so its roster cannot say that a worker lives. A worker therefore also renews its
owner id in a second family of its kind, `music-worker` or `scoring-worker` (the table
`worker_liveness.WORKER_KINDS`, keyed by `WorkerLivenessSignal`: each kind's lease family and
last-alive key, read through `worker_liveness.worker_kind_leases(redis, kind)`; a worker class
names its kind in `lease_kind`, and a signal without a row fails its start). The kind family has
the spans of the owner family and is renewed by `worker_liveness.keep_kind_lease` right after the
owner lease. A web process reads the roster of that family:
`worker_liveness.kind_has_a_live_holder(kind, leases)` says whether a kind holds a live lease, a
failed read saying no (the health page; the auto-score and the score backfill), and the signal of the
liveness map reads it too, which also admits a request (a live holder is `alive` and is recorded as
the last observation; an empty roster Redis may have lost with a restart is `unknown`; an empty
roster that is complete falls to the last observation and the restart grace below; a roster that
cannot be read is `unknown`). A generation and a score request are admitted only while the
signal of their worker is `alive`, so a restart inside the grace refuses nothing: a score request
during a scoring-worker restart queues its row, which runs when the worker is back. Past the grace
the request is refused with `generationRefusal.workerNotRunning`, and the reaper fails a waiting
score job. The async callers (`create_job_with_rate_limit` and the generation routes through
`AppContext.kind_leases`, the stale-job reaper loop and the start-up pass) read the rosters
first (`read_kind_rosters`) and pass them in. The `owner_lapses` loop serves the lapses of every kind's family beside the
owner family's, so the holders and lapses of ended or expired leases leave Redis. The readiness
probe `scripts/worker_readiness.py`, the same for both worker images, is ready only when this
container start's own owner lease is live: `WorkerBase.start()` writes its owner id and PID 1's
start ticks (field 22 of `/proc/1/stat`) to `WORKER_READINESS_FILE` as the first step of its
start, and the probe requires the
ticks to equal the current ones and `owner_leases(...).state({owner_id})` to read `alive`. A file
left by an earlier start of the container carries other ticks, so the lease of a stopped worker,
which lives on for its lifespan, never makes a restarting container ready.

The liveness owner maps each type to the signal that can execute it. It writes
the last observed `alive` state for each signal to Redis with a seven-day TTL.
When the ephemeral signal disappears, a missing signal within the 300-second
restart grace after the last observation is `alive`; only a longer absence can
be `dead`. The grace covers an ordinary container restart: ACE-Step's
30-second healthcheck start period plus image start and reserve. It does not
cover the Music/Scoring workers' full 600-second start period on the test stack: a
worker still starting more than 300 seconds after its last observation (a long
migration or a late store) shows as `dead` in `/health` until its first
heartbeat, while its container still reads as starting. An empty ACE-Step registry is
`unknown` only when it has never been observed; with a newer observation, it is
`alive`.

- `generate`, `load_model_on_worker`, and `download_model_on_worker` use the
  MusicWorker and registered ACE-Step worker together: MusicWorker executes the
  job and ACE-Step performs its HTTP model-serving portion. They are `alive`
  only when both signals are alive. A dead MusicWorker signal makes the
  combined signal `dead`; a missing or unknown MusicWorker signal leaves it
  `unknown`, so it uses the #446 age guard. ACE-Step's 15-second heartbeat TTL
  makes its current state disappear; it is not the restart grace. `dead` is
  only declared after the observing web process itself has run longer than the
  grace, measured from the observer process start time.
- `lora_training` uses the music worker signal (the `music-worker` roster, "Worker
  liveness and readiness"), and `score` uses the scoring worker signal (the `scoring-worker` roster). A live ACE-Step signal does not prove the
  MusicWorker is live; that case remains `unknown` and uses the appropriate
  age/full-queue guard.
- `chat` runs in the web process rather than a worker queue, so it has no
  worker liveness signal and queued chat can only use the age guard.
  A client that disconnects does not end its chat turn; the turn runs to
  completion. A turn whose web process dies is failed by the owner pass below.

- `STALE_JOB_THRESHOLDS` in `job_timing.py` is the single policy table:

  | Type | signal | restart grace | unknown queued age | alive queued bound | running heartbeat |
  | --- | --- | ---: | ---: | ---: | ---: |
  | `chat` | none | none | 900 s | n/a | 180 s |
  | `lora_training` | music | 300 s | 1100 s | max queue depth × 300 s | 300 s |
  | `score` | scoring | 300 s | 1100 s | max queue depth × 600 s | 600 s |
  | `generate` | music + ACE-Step | 300 s | 1100 s | max queue depth × 760 s | 760 s |
  | `load_model_on_worker` | music + ACE-Step | 300 s | 1100 s | max queue depth × 1300 s | 1300 s |
  | `download_model_on_worker` | music + ACE-Step | 300 s | 1100 s | max queue depth × 180 s | 180 s |

  A `dead` signal fails queued work immediately after the grace already
  applied by the reader. An `unknown` signal uses the #446 queued-age guard.
  An `alive` signal ignores that age guard and only fails after a complete
  queue could have consumed one running-heartbeat window per allowed queue
  position. At the default depth 100, generate's bound is 76,000 seconds
  (about 21 hours). Running jobs still use `heartbeat_at`.

  Generation uses three ordered clocks: ACE-Step's 600-second poll window,
  the scheduler's 630-second SSE read timeout (poll window plus 30-second
  margin), and the worker's 1000-second `WORKER_JOB_TIMEOUT` per job as the final safeguard. Before
  the first SSE event, a cold worker can spend 600 seconds loading a model,
  30 seconds accepting generation, and 10 seconds connecting the stream. The
  760-second generate reaper threshold is therefore the longer of that
  640-second first-event window and the read timeout, plus one 120-second
  reaper tick; it is not a second timeout mechanism. `TaskStore.subscribe()`
  immediately sends its current event when the stream connects, and the
  scheduler heartbeats on every received event, so that initial event refreshes
  the heartbeat and the first-event and read windows do not concatenate.

  LoRA training uses its own `LORA_TRAINING_JOB_TIMEOUT` (3600 seconds by
  default), while the MusicWorker's global `WORKER_JOB_TIMEOUT` remains the
  generation limit. Its five-second worker progress poll is ordered below the
  300-second LoRA reaper threshold, which is ordered below the LoRA job timeout.
  Every TaskStore progress event follows the shared SSE path and refreshes the
  job heartbeat; the reaper therefore only terminalizes a training job after
  progress has stopped for its threshold, not because its total age exceeds a
  generation run.

  The 630-second scheduler SSE read timeout applies to generation, download,
  and LoRA task streams through their shared `DispatchOptions()`. On a cold
  generate path, the 640-second window before the initial event plus a later
  630-second silent-read window exceeds the 1000-second job timeout, so the timeout
  remains the final mechanism: the worker cancels the local Music-Worker job
  and closes its subscription. It does not remotely cancel the ACE-Step task,
  which can continue running after that local job ends.

  A generate job's percent comes from ACE-Step's own `progress` value, never
  from its free-text `progress_text` (which carries whatever the server logged
  last — checkpoint-loading bars, LM chunk counters — and made the percent
  jump and fall back). `songmaker_acestep_engine/progress.py` reads the value against
  the fork's fixed marks (0.01 the task runs, 0.1 writing starts, 0.51
  rendering starts, 0.99 rendering ends) as an `AceStepPhase` plus the
  fraction within it. Below 0.01 ACE-Step has not started the task, so that
  value reads `loading_model`; a worker-started child has already loaded its
  models (`ACESTEP_NO_INIT=0`), so that state is short. The worker's
  `TaskStore` carries both on every generate event (a generate task is born in
  the same not-started phase, `NOT_STARTED`); the scheduler hands them on as `(phase, fraction)`
  and announces `loading_model` before a real `/load_model`. A generate
  progress event without a known phase is logged and dropped — the take keeps
  running and the job keeps its last value. In the Music-Worker,
  `GenerationProgressTracker` (`jobs/generation.py`) is the single writer of a
  running generate job's progress, because `update_job_status` resets progress
  whenever a write omits it. It maps the phase to `GenerationPhase` and
  combines `(take + phase start + phase share × fraction) / take count`, with
  shares writing 0.55, rendering 0.15 and saving the take 0.30 (calibrated on
  a traced warm take; loading a model has none). Each take starts in the
  not-started phase, so the previous take's `saving_take` never shows beside
  the new take. Within a take the phase only moves forward: a report of an
  earlier phase (ACE-Step's progress dropping below its running mark after
  writing began) is ignored. The value only rises, a phase
  change is written at once while writes within a phase are throttled to one
  per two seconds, and saving the take sits at its phase start, so the job
  stays below 1.0 until `finalize_generation_job` writes 1.0 after the take
  row exists. The tracker also retains the selected take failure, asking
  `jobs/generation_failure.py` for precedence and the visible running pair.
  Every RUNNING write carries that pair, so later progress cannot erase an OOM.
  Finalization uses the same selected failure; the
  [failure contract](acestep.md#gpu-memory-failures-in-worker-tasks) owns the policy.

  Every tracker write also carries the phase into `jobs.phase`
  (a `JobStatusUpdate` whose phase is `UNSET` keeps the stored value,
  and the column keeps its last value after the job ends; a new RUNNING entry
  clears it, so a requeue never shows the previous run's phase; a return to
  QUEUED clears `take_index` and `take_count`, so a queued job never shows
  the previous run's take counter). `JobResponse` exposes `phase` only while
  the job is RUNNING; the frontend's `generateAction` store is the one place
  that turns it into the Generate button's and the Takes slot's label
  (Loading model… with a subtle stripe and elapsed time after three seconds, but no percent or remaining-time estimate; Writing, Rendering, Saving take
  with percent and remaining time; a running job without a phase keeps "Generating..."). The remaining-time estimate
  is `elapsed × (1 − progress) / progress`, with elapsed counted from
  `jobs.generation_started_at`: `update_job_status` sets it on the first write
  carrying a generating phase (writing, rendering, saving the take — never
  `loading_model`) after each RUNNING entry and clears it whenever the job
  enters or leaves RUNNING. A cold start therefore gets the same estimate as a
  warm one, a requeue excludes its queue and load time, and until the anchor
  exists the estimate reads `calculating`. Cover claims and non-generate jobs
  never set it.

  `download_model_on_worker()` refreshes its job heartbeat through both
  `_on_progress` and `_on_heartbeat` for every consumed SSE event. The worker
  emits download progress from its 2-second poll. `DOWNLOAD_MAX_ATTEMPTS`
  bounds retries after failed streams; it is not a total-runtime bound. A load
  request has no progress stream, so its 1300-second heartbeat bound covers
  the 960-second HTTP request timeout with margin.

- `stale_job_reaper_loop()` ticks every `JOB_REAPER_INTERVAL_SECONDS` (2
  minutes), behind the same tandem lock as `score_backfill_loop` (`Locks`, family `tick`,
  one name per loop, lasting 60 s) so only one web replica reaps a given tick. A tick takes
  its lock and never releases it: the span is the throttle. After a Redis restart `acquire`
  returns None for one span and every process skips its ticks without a failure; the loop
  health reads ok. The loops run only in the web process, so the keys of the previous
  release (`songmaker:job_reaper_lock`, `songmaker:score_backfill_lock`) are not staged: with
  one web process and `Recreate` no process of either release runs a tick beside the other.
- The ACE-Step GPU hold and the model-download single-flight are tandem locks too
  ([docs/acestep.md](acestep.md), "Locks in Redis"). A queue-stream build is serialised
  across processes by a tandem lock keyed by its content hash (see "Built snapshots").
- A queued job reports `No worker alive for this job type — please retry.`
  when its known-dead execution worker exceeded its grace, or `Queued too long — please retry.`
  when it exceeded the age guard. A running one reports `Took too long to finish — please retry.`
  The request path applies that same rule only to the submitting user's jobs just before
  active-job limits, so a job that crosses a threshold between lifecycle ticks cannot cause a
  spurious 429.
- The reaper terminalizes each stale candidate with a conditional update on its read status and
  heartbeat, so a concurrent heartbeat or terminal completion wins instead of being overwritten.
- `reconcile_crashed_loras()` runs once at web startup, after the web
  reaper and after the owner pass; MusicWorker calls the same job-owned reconciliation after it
  terminalizes a `lora_training` job. The path locks one active LoRA candidate
  with `skip_locked`, commits its FAILED status (its reason `voiceFailure.crashed`) and one audit
  entry in that transaction, then removes its working files. Every voice failure stores its reason
  as a `Message` token in `user_loras.error_message` (a `jobFailure.*`, `voiceFailure.*` or
  `jobRefusal.queueUnavailable` key; `MessageColumn`, with a shape CHECK, SQL NULL when cleared);
  the voice answer carries it as `error_message` and beside it `error`, the same reason as the
  agent's English sentence, which the voice page words from the token. Only a LoRA whose training job
  is missing or terminal is a candidate; a still-RUNNING job's LoRA waits for
  the lifecycle reaper to terminalize it (heartbeat threshold plus one tick).
  A second process finds no
  unlocked candidate to clean up.
- `reconcile_reaped_cover_jobs()` runs at web startup after the cover recovery
  and after every reaper tick. For a cover job that is FAILED or CANCELLED it
  deletes the job's pending suggestion rows and commits, then removes their
  files and the job's staging directory. A COMPLETED job's suggestion stays
  pending.

### Daily evidence anchor

`python -m songmaker_cli.anchor_evidence` runs once a day as a platform CronJob with the music-worker image. It is no worker: no lease, no queue, one process that ends. One run:

1. Upgrades every pending day: a day is pending while its newest proof holds no Bitcoin attestation. Each whitelisted pending calendar is asked for the commitment; a 404 means not yet, an unreachable or unreadable calendar is skipped for that day, and a proof row is appended only when attestations were gained.
2. Stamps, oldest first, every past UTC day without an anchor whose leaves are not empty. A day's leaves are the evidence records created before its end that no stamped day holds yet, ordered by `(created_at, id)`, so a record committed after its day was stamped is a leaf of the next stamped day and each record is anchored exactly once. `timestamp_proofs.py`, the only module that imports `opentimestamps`, builds the Merkle root with the library, submits it to the library's public aggregators and accepts the day when at least `MINIMUM_CALENDARS` calendars answer with a pending attestation whose URI is on the library's calendar whitelist. Every request carries `CALENDAR_TIMEOUT_SECONDS`, and a timeout counts as unreachable. Calendar calls run with no transaction open; each day's anchor, links and first proof are one transaction.
3. Writes one `cron_job.ended` line and exits 1 only after stamping has run, and only when a calendar error left a day without a Bitcoin attestation or a due day got fewer than two answers; the next run retries both.

Songmaker itself does not check a Bitcoin block (`ots verify` does, outside).

## VRAM Management

```
ACE-Step models:  ~6-12 GB VRAM each plus ~10 GB for the LM (varies by mode), live in acestep-worker containers
faster-whisper:   ~3 GB VRAM on GPU, runs on CPU when SCORING_DEVICE=cpu
AudioBox:         ~1 GB VRAM on GPU, runs on CPU when SCORING_DEVICE=cpu
```

ACE-Step VRAM is owned by the `acestep-worker` (the platform Deployment live; `acestep-worker-N`, one per GPU, in the test stack). Each worker
holds an LRU cache of loaded models bounded by `VRAM_BUDGET_GB` and reports
its current usage via heartbeat. The music-worker has no GPU access at all.

| Deployment | acestep-worker | Scoring worker | Notes |
|-----------|---------------|----------------|-------|
| Single GPU, 24 GB | GPU 0 (1 container) | CPU | LRU cache holds 1-2 models |
| Single GPU, 48 GB+ | GPU 0 (1 container) | GPU 0 | Larger LRU cache + scoring on same GPU |
| Two GPUs | GPU 0 + GPU 1 (2 containers) | GPU 0 or CPU | Scheduler picks least-busy |

## Key Design Decisions

| Decision | Choice | Why |
|----------|--------|-----|
| Single code path | CLI → API → DB | No duplication between CLI and web |
| Pydantic from_orm() | Response models serialize ORM objects | No manual dict layer to maintain |
| Worker split | Separate job queues (music, scoring), one worker process each | Independent scaling, device config per worker |
| Scoring subprocess | Long-lived child process, killed on timeout | Real cleanup via SIGKILL, GPU memory freed immediately |
| Scoring isolation | try/except per scorer | One crash doesn't block others |
| Session auth | Keycloak sign-in, then signed cookies + DB sessions | Revocable, HttpOnly; DB idle expiry and absolute age checked on every authenticated request; Keycloak is consulted at sign-in and sign-out only. See [Authentication](security.md#authentication) |
| Redis required | Fail-fast at startup, fail-closed rate limiting | Server won't start without Redis; if Redis drops mid-operation, IP rate limiting returns 503 |
| Album ownership | `created_by` on Album | Songs inherit access; sharing via secret UUID slug |
| PostgreSQL | Connection pooling, concurrent writes | Required alongside Redis |
| ACE-Step as subprocess | Separate server, managed lifecycle | Clean VRAM release, independent restarts |
| Typed API contract | `api_models/` ↔ `types.ts` | Backend and frontend stay in sync |

## Monitoring

The platform's Prometheus scrapes `/metrics` with the monitoring token as its bearer credential and runs songmaker's alerts; the platform owns both the scrape and the rules. This repository ships no Prometheus, Alertmanager or Grafana.

Exported metrics: `songmaker_http_requests_total`, `songmaker_http_request_duration_milliseconds_total`, `songmaker_active_sessions`, `songmaker_jobs_total`, `songmaker_job_duration_seconds`, `songmaker_last_job_failure_timestamp_seconds` (0 while nothing has ever failed), `songmaker_queue_depth{queue="music"|"scoring"}`, `songmaker_acestep_workers_total{status=...}`, `songmaker_acestep_worker_loaded_models`, `songmaker_acestep_worker_queue_depth`, `songmaker_acestep_worker_vram_used_gigabytes`, `songmaker_acestep_worker_vram_total_gigabytes` (the last two come from each acestep-worker's own heartbeat — `songmaker-web` itself has no GPU access and cannot produce a VRAM number of its own), `songmaker_background_loop_consecutive_failures{loop=...}`, and `songmaker_background_loop_alive{loop=...}`.

The request line and the HTTP duration metrics are recorded when the full exchange ends, including the lifetime of an SSE stream; an error or cancellation before response start is logged and counted as 500. The metrics count only the requests the security stack admits; the request line covers every request.

`GET /health` answers only `status` (below) to anyone. `GET /health/details`, behind the monitoring token (the one that guards `/metrics`), reports:
- `music_worker`: running/stopped
- `scoring_worker`: running/stopped
- `music_queue_depth`, `scoring_queue_depth`: jobs waiting per queue
- `background_loops`: each registered loop's `ok`, `failing`, or `dead` state, consecutive-failure count, and latest error
- `db`, `redis`, `acestep`: component health. An ACE-Step worker only counts as online (`songmaker_cli.acestep_state.worker_is_online`, the one function every caller — the health routes, `/metrics`, the scheduler's worker picker, the generate/repaint/cover preflight, the admin worker pool and model registry — goes through) if its heartbeat both exists in Redis *and* reports `gpu_healthy: true` — a worker whose GPU has gone away (NVML present but unreachable: a driver/GPU mismatch, a vanished device) keeps heartbeating just fine, so heartbeat presence alone is not enough (issue #367). A heartbeat missing the `gpu_healthy` key entirely counts as **not** online — fail-closed; a lenient default would only ever hide an old or broken worker build forever. A rollout has no ordering guarantee between `songmaker-web` and the acestep-worker: which one starts first is not assured, and the platform owns the rollout (the test stack, `docker compose --project-directory . -f docker/docker-compose.test.yml up -d --wait`, shares no `depends_on` between them either). The worker publishes its first heartbeat immediately on start, so the mixed-version window is normally seconds; the worst case is however long the new worker container takes to start, not a fixed bound. That worst case is acceptable to simply wait out: every caller above honestly reports "no worker online" for as long as the window lasts, rather than guessing. A staged or ordered rollout that shortens the window is a separate concern, owned by the platform.
- `acestep_reason`: `lm_init_failed` while a registered worker carries the `songmaker:acestep:lm-failure:{id}` key (its language model cannot start and its restart is retrying the load), otherwise `null`. A fixed code read from the key's existence only; the worker id, the mode and the vendor's error text never appear in the body.
- `release`: `{tag, commit}` of the running image, the full 40-character commit. The root `Dockerfile` takes the build arguments `SERVICE_VERSION` (set by quality's `image.yml` from the release version, never by this repository) and `SONGMAKER_COMMIT` in its backend stage and writes them into the image as `ENV`; `Settings` is their only reader and forms the tag as `v` plus the version and `ReleaseInfo` (`api_models/release.py`) their one shape. Compose passes both to `songmaker-web`, and the CI e2e stack passes the commit. A value that is unset or blank resolves to the named constants `UNRELEASED_TAG` and `UNKNOWN_COMMIT` (`settings.py`); the build is never refused and no tag is invented.
- `status`: "ok" or "degraded" (degraded if both workers down, DB down, Redis down, or `acestep` is unhealthy). Readiness means "this process can serve" (platform's rule that a surge pod turns Ready when it can serve, not when it holds a scarce resource): `GET /health` answers 503 exactly while the database or Redis does not answer, and 200 otherwise, so the platform's readiness probe takes a pod out of rotation for an outage only it has. Redis is part of it because the rate limiter, the sessions' signals and the leases all need it, so a pod without Redis serves nothing; a Redis outage therefore reports every pod not Ready until it answers again, and the pods turn Ready again on their own, with no restart (the platform runs no liveness probe on `songmaker-web`, so the outage never restarts a pod). The object store is shared by every pod, so its outage never fails readiness either. A lease, a lock, a music or scoring worker or an ACE-Step worker is contended for across pods and never decides readiness: a second pod turns Ready while the first holds every one. A degraded `status` for such a cause stays a 200: a 503 there would fail `songmaker-web`'s own Docker healthcheck over a *different* container's GPU going away, and a deploy's wait for healthy containers would then refuse every deploy for the exact duration of the outage a fix is meant to end. A shutting-down process needs no answer of its own: uvicorn closes the listener on SIGTERM, so a closed connection is its not-Ready answer. `GET /health/details` always answers 200, because its body is what names an outage. `songmaker_acestep_workers_total{status="online"} == 0` and `songmaker_background_loop_alive == 0 or songmaker_background_loop_consecutive_failures >= 3` carry the platform's alerts instead.

### Alerting

`songmaker_last_job_failure_timestamp_seconds` counts every FAILED job except a co-writer turn (`chat`) or cover suggestion that ended with a named agent problem (`AgentProblem` as `error_type`): the person reads that reason on the surface, nothing in songmaker is broken, and the gateway's owner, platform, watches and mails about the gateway itself.

The platform's Prometheus is the only alert source. Its rules cover the conditions `/metrics` exposes: no online ACE-Step worker (`NoOnlineAceStepWorker`), a job failure (`SongmakerJobFailure`), an unhealthy background loop (`SongmakerBackgroundLoopUnhealthy`) and the scrape target down (the generic `TargetDown` rule). The rules and their delivery live with the platform, not in this repository. The daily evidence anchor is a CronJob: a failed Job is the alert, and its `cron_job.ended` line says `outcome=failed` with the reason.

## Backup & Restore

The platform owns songmaker's backup: its schedule, retention and restore (platform `docs/runbooks/restore-a-database.md`, which names songmaker's audio files).

DB and audio must be backed up and restored together — one without the other leaves orphaned records or unreachable files.

Album covers live as files on that same audio volume (`covers/{album_id}/` for original plus card and detail derivatives). Song covers live beside them at `song-covers/{song_id}/` — not under `covers/songs/`, because an album slug can be `songs`. They are not stored as Base64 in PostgreSQL; the album or song row only stores `cover_key`. Authenticated song JSON advertises `cover` only from that song's key; display inheritance of album art is a UI concern. Backup/restore of the audio volume therefore includes covers with no extra volume.

## Connection budget

A songmaker process holds at most `DATABASE_POOL_SIZE` + `DATABASE_MAX_OVERFLOW` + 1 PostgreSQL connections: the pooled engine that `connect_db` opens in `db/engine.py`, plus one connection of headroom for the init-time engines that run before it. `init_db` opens those one at a time and disposes each before the next: the probe engine of `wait_for_database` and the engine that reads the stored revision. All of them close before `connect_db` opens the pooled engine, so a process never holds more than its pool plus that one. The acestep-worker opens no database. The platform sets both pool values per Deployment and owns the sum: it checks every process's maximum, with one process per pod, against PostgreSQL's `max_connections`.

## Deploy

The platform deploys songmaker through Flux from a release tag `vYYYY.MM.DD.N`; a merge to `main` alone deploys nothing. After agreeing the deployment with platform's head, songmaker's head dispatches the Release workflow (`.github/workflows/release.yml`) with a version: it gates main's head through quality, pushes the web, music worker, scoring worker and acestep worker images privately to GHCR with a signed provenance, and then sets the tag and the release; a pushed `v*` tag can never be moved or deleted.

Migrations have one owner: the migrate init container, which runs `alembic upgrade head` before any app process starts (the test stack's `songmaker-migrate` service, platform's init container in the deployment). The advisory lock `env.py` takes serialises concurrent upgrades, so two surge pods never migrate at once; it has no `lock_timeout`, so a hung migration blocks every other upgrade. Every app process (web, music and scoring worker and the evidence anchor) runs `init_db` at start, which waits for the database and compares its stored Alembic revision with the script head; it raises `DatabaseNotAtHeadError`, naming both revisions, when they differ or the database is unversioned, never migrates and never stamps, and the orchestrator restarts the process until the head matches. A migration that fails leaves the old processes serving and the new ones restarting; the data is safe, because a failed migration rolls back fully, and recovery is a fixed release. Migrations stay expand-then-contract, so the old processes run against the migrated schema.
