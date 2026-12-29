# Songmaker architecture detail

The frontend. The overview is in [ARCHITECTURE.md](ARCHITECTURE.md).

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
(`libraryRouteShape`, below) covered leaving _any_ non-library route,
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
route meanwhile re-issues the mount for the entry now standing. The router
gets such a mount together with the write, so the older one is superseded
before it can write over the new entry. Such an entry
shares the navigation index of the library entry under it, so Back and
Forward between the two are shallow and keep the mounted route. An address
its route states as unknown or unreachable, or one still loading, has written
no library entry, so a crossing from it stays one `goto` push with its own
navigation index, and Back onto it loads its route again and states the
address once more instead of showing the wall. The frequent
same-_shape_ churn — filter, sort,
scroll, search cursor, another song of the open album (#275), another take of
the open song (#281), another open playlist (#286), a history layer over the
library — is shallow routing (`pushState`/`replaceState` from
`$app/navigation`): it loads no route. The router writes the entry once it has
resolved the route, within the task, because routes resolve on the client and
there is no reroute hook (a hook or server-side resolution would break that,
and with it #1263). Until
then the history controller answers where history stands from what it wrote,
and it issues its next write, navigation or step back only after the write
landed; a route mount moves nothing and goes with the write, which the router
lands first because a write and a `goto` both resolve their route before they
act. `libraryRouteShape`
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
separate, narrower concept — the open _song's_ album, used by the editor and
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
`--player-height: 0px` on itself. Because the bar unmounts, it cannot own the Web Audio graph: an `<audio>` element can be passed to `createMediaElementSource` exactly once, and closing the context that owns that source routes the element's output into a dead graph for the rest of the session — playback that still reports itself as playing but makes no sound. `audioPlayer.svelte.ts` therefore owns the context and the analyser for the elements' whole life (`getAnalyser`, `resumeAudioGraph`, closed only in `destroy()`, built lazily so a device that never draws a visualizer never routes its audio through Web Audio), and `TransportBarFrame` only borrows the `AnalyserNode`. The player holds two elements, an active deck and a standby deck, each with its own `MediaElementSource` into the one context: `preload(info)` loads the standby, and `load()` promotes it without waiting for `canplay` when it holds exactly the requested URL with future data, so the analyser carries whichever deck is playing. The engine plays every owner's takes on the continuous deck where the browser supports it, keeping two elements for the app and one element for a share elsewhere. A take loaded without saying whether to play starts playing, a take preloaded before anything played is promoted like any other, and a take whose element cannot tell its length shows no length until it can. A play request refused after the take was unloaded leaves the player idle. The transport chrome and visualizer live in `TransportBarFrame.svelte`, a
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

`library_pool.py` owns the library pool that `GET /api/library/pool-queue` answers: the pool's
rule, its order, the bounded scan for playable takes (`LIBRARY_POOL_SCAN_LIMIT`, one more playable
take than the pool holds), and the per-user limiter that fails closed. It decides a take's playability itself: a
bucket take is playable exactly when its row has a measured length, a claim take when its file
opens and reads one. It imports nothing from `queue_streams.py`.
`tests/songmaker_cli/test_library_pool.py` and `tests/songmaker_cli/test_library_pool_scan.py` prove
the pool, the scan-window refusal included.

Earlier builds left snapshots in the object store's bucket (`SONGMAKER_S3_BUCKET`, without which the
web refuses to start; reached through `object_store.py`, the one module that owns boto3) under
`queue-streams/` as `<id>.json` and `<id>.mp3`; no route reads or writes the prefix. The sweep (in the
maintenance loop, whose failure shows in `/health/details`) removes the objects of expired or
unreadable records, then every object under the prefix of no live snapshot older than 24 hours,
then evicts the oldest snapshots once their audio exceeds 1 GiB. A record is read for its
`expires_at` alone. After each pass the sweep lists the prefix again and logs
`queue_stream_cleanup.swept` with the number `objects_left`;
`tests/songmaker_cli/test_queue_streams_cache.py` proves the sweep's rules and that line against
a real Garage.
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
bucket, then the claim. A store
that cannot be reached is answered `503`, never from the claim, so every audio route is a
plain `def` that runs in a worker thread and a stalled store holds only that thread.
`tests/songmaker_cli/test_stored_files.py` proves each rule against a real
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

A training exchanges no file with its GPU worker on the shared volume. The music worker uploads the
voice's recordings into the worker's pool of inputs and names them in the submit, sending once more
what the pool no longer holds. After `done` it fetches the adapter, outside the job's row
lock, into a `training_tmp` it makes new, and adopts it under that lock. `worker_transfer.py` owns
these transfers and a take's fetch; [acestep.md](acestep.md) has the worker's side.

A voice's adapter is a claim directory or an object. `lora_adapters.py` owns the claim's swap of
`lora/` with `lora.previous` and its recovery, and `surviving_adapter`, where a reader tries the
row's `storage_path` as an object key, then as the claim directory. The crashed-training
reconciliation asks it: a finished training's recovered adapter makes the voice ready with it, a
surviving adapter the row already names keeps the voice ready with its old adapter and model under
the training's failure message, a voice without a `storage_path` whose training its person
cancelled becomes a draft again, any other voice fails, and a store that cannot answer leaves the
voice for the next tick. A failed training's own job applies the same rule
(`previous_adapter_survived`), and one that failed after its new adapter was in place makes the
voice ready with that adapter under its model's name.

A cancelled or otherwise ended training frees its voice as soon as the training has stopped. The
training job ends the voice on every way out once its row has ended, and the cancel route ends it
for a job no worker runs, a queued or deferred one (`end_voice_of_ended_training`). That step asks
no store, because the music worker has none, and leaves a voice whose completed-mode record names
the job to the reconciliation, which alone recovers that adapter. The work directories are the
voice's and not the job's, so they go only under the voice's row lock while it still names the ended
job and does not train (`remove_training_dirs_of_ended_voice`): a late removal never takes a newer
training's files.
A training cut at its time limit ends the same way, its row ended first, and its voice says that it
took too long. The reconciliation still ends what no job does: the training of a music worker that
was killed, or that shut down while it still trained, once the owner reaper has ended the row; a job
without a payload or cut before its body ran; and a voice whose end could not be written. Its tick
may free a voice whose training is still stopping; the next training then waits for the card.

The voices page follows its voices by reading the list on an interval while it is visible, whether or
not one trains, and at once when it is shown again or back online (`createPollingStore`); no resource
event carries a voice. A list answer that began before the tab changed a voice is dropped
(`stores/loras.ts`). A voice says whether its last training was cancelled (`training_cancelled`, from
that job's status), and the card derives what it shows from the voice alone: a cancelled voice that is
still active is stopping, one that is not keeps the cancelled line until the next training.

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

| Layer      | What                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               | Key files                                                                                                                   |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| Routes     | Pages: the `(library)` route group (main view, album address `album/[slug]`, song address `album/[slug]/[song]`, take address `album/[slug]/[song]/take/[n]` — issue #281, playlist address `playlist/[slug]` — issue #286, one shared `LibraryWorkspace` mount — issue #276), login, setup, settings, public share pages (`share/[slug]`, `share/playlist`/`song`/`gen`)                                                                                                                                                                                                                                                                                                                                                                                          | `src/routes/`                                                                                                               |
| Components | Editor (`components/editor/`: `EditorHeader`, `SongMenu`, `RecipeLine`, `RecipeTabs`, `WriteColumn`, `ListenTabs`, `TakesList`, `TakeMenu`), `TakeRecipeCard`, `BottomSheet`, `ConfirmDialog` (generic Save/Discard/Cancel-style confirm), PlayerBar/`TransportBarFrame`, `NowPlaying`/`NowPlayingFrame`/`NowPlayingQueue`/`NowPlayingTake`/`NowPlayingRecipeStrip`, LibraryWall, `CollectionHeader`/`CollectionHeaderFrame`/Menu, shell/Rail, CoWriterPanel, `components/share/` (`SharedCollection`, `SharedFooter`), etc.                                                                                                                                                                                                                                       | `src/lib/components/`                                                                                                       |
| Stores     | Reactive state: player, collection, libraryContext, navigation, editor, recipe, filter, jobs, auth, settings, ui                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   | `src/lib/stores/`                                                                                                           |
| API client | Typed HTTP client, mirrors `songmaker_cli.api_models`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              | `src/lib/api/client.ts`, `types.ts`                                                                                         |
| Words      | The interface's texts: `catalogs/en.po` as source, `words/en.ts` and the server's `songmaker_cli/words.py` written by design-catalogs, read through `utils/page-words.ts`. The server decides the language and writes it into `<html lang>` (`page_language.py`); the root layout's `load` reads it through `utils/page-language.ts` once and loads the app's words and the design kit's words (`utils/kit-words.ts`, passed as `words` to every kit component) before any route renders; the kit's words never enter the catalog. When that load fails, a person reads SvelteKit's built-in error page with the catalog's `routeError.failed` in the page's language, which `hooks.client.ts` takes from a constant `vite.config.ts` writes into the entry bundle | `src/lib/catalogs/`, `src/lib/words/`, `src/lib/utils/page-words.ts`, `src/lib/utils/kit-words.ts`, `src/routes/+layout.ts` |

The API client and `types.ts` are the frontend's contract with the backend.
`scripts/generate_types.py --check` derives the browser-facing models from the
registered FastAPI routes' response and body annotations, follows nested
Pydantic models, supplements them with the exported `api_models`, and verifies
their TypeScript interfaces; a server message alone gets none, and `types.ts`
names the `Message` design-catalogs generates from the catalog instead. The
backend-only `/api/internal/` worker protocol is the sole excluded route role. A routed model lives in `api_models/`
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
page `/login` starts nothing by itself and the public paths never redirect. The session gate
answers a signed-out page load with that redirect before the shell is served, so the SPA's own
reaction serves a move from a public page into a gated one and a shell booted from the service
worker's cache.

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
own to show the result, plays the entry _and_ shows Now Playing on This take,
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
(Open version (Go to song for an imported take), Repaint, Cover, Use seed); the
menu's other rows are Recipe, first, then Re-score, Add to… (Restore on an
archived take) and Share, plus Delete in the editor.

**A take's recipe** is one read-only card, `TakeRecipeCard.svelte`, over the one
decider `utils/recipe-summary.ts#buildTakeRecipe`, whose entries carry a stable
id so a surface showing a few of them picks by id. The menu's Recipe row opens
it wherever the menu stands: under the editor's take row (the row toggles it,
each row keeping its own, and it is part of the page rather than a layer); on
the full desktop Now Playing below the Recipe strip
(`NowPlayingRecipeStrip.svelte`, under the Scores: model, inference steps, seed,
BPM, key, reference and All settings, absent for a take with nothing stored),
where the words give up the height; and on the docked panel and every stacked
layout in a bottom sheet. In Now Playing the card follows the playing take and
closes while no take is resolved, or when the layout changes under it; an
editor card shows its own row's take.

Now Playing (`NowPlaying.svelte`) has two surfaces and one instance, mounted by `routes/+layout.svelte`: **docked**, a `NOW_PLAYING_DOCKED_WIDTH_PX` (400px) flex column of the desktop `.shell-row` beside the rail and the workspace, and **full**, the modal surface covering the viewport. `stores/player.ts` owns which one shows — `nowPlayingSurface: 'closed' | 'docked' | 'full'`, with `nowPlayingOpen` derived from it — and `openNowPlaying` / `closeNowPlaying` stay the only entry points; `expandNowPlaying` / `dockNowPlaying` switch between the two desktop surfaces and remember the choice in `stores/playbackSettings.ts` (`nowPlayingDesktopSurface`, defaulting to docked), so the next open lands where the listener last was. Whether a docked panel fits is one fact, `nowPlayingDockable`, which the layout reports by reading `NOW_PLAYING_STACKED_MEDIA` as "cannot dock" — below the stacking breakpoint `NOW_PLAYING_STACKED_MAX_PX` (1099), or any coarse pointer, and there is no panel. Docking briefly needed a threshold of its own (1440) because the editor read the viewport: giving the panel 400px pushed a take row's Pick/Keep/… actions outside `main`, which is `overflow: hidden`, so they became unreachable rather than scrollable (browser gate, 2026-08-23). Since #185 the editor answers to its own width instead, so the cost of docking is a column it folds, and one width decides both — wide enough for Now Playing's three columns is wide enough to stand them beside the workspace. Losing the room turns a docked panel into the full surface rather than closing it. Now Playing opens from `PlayerBar`'s Now Playing button or by clicking a take row — `TakesList` or the rail's playlist rows — which opens it straight on the This-take judging panel instead of the Queue panel. The button opens on This take while one take is queued and on Queue for several, chosen once by the button when it opens (`PlayerBar.svelte`) — the panel request is the same `nowPlayingPanel` store, read once by `NowPlaying` on mount since the layout remounts it fresh on every open. `NowPlaying` wraps `NowPlayingFrame.svelte` — the surface shell, cover/transport/shuffle column, and lyrics column, driven by props plus `audioPlayer` directly — and supplies its own two-tab (Queue / This take) right panel via a snippet; the share surface supplies a queue-only right panel to the same frame instead.

The frame's `surface` prop is what separates the two. Full is `role="dialog"`, `aria-modal`, focus-trapped, and carries the transport (progress, shuffle, prev/next, play). Its seek line and the desktop bar's are one owner, `SeekSlider.svelte`: a tap anywhere on its band jumps there (a native range on iOS moves only by its knob), a drag shows the time it will land on above the pointer and seeks only on release, and the range input inside it stays the keyboard's and the screen reader's way in, an arrow moving the song 5 s and a page key 30 s from where it plays (#1382). Docked is `role="complementary"` with no `aria-modal`, no focus trap of its own (an open recipe sheet traps Tab while focus is inside it, and takes Escape) and **no transport at all** — the transport bar stays visible beside it and keeps carrying seek, shuffle, prev/next and play, so there is never a second player. Escape follows from that: the full surface is modal and answers the key itself through `escapeNowPlaying` (back to the docked panel wherever one fits, otherwise closed), while the docked panel deliberately reaches the global level-up in `utils/escape-level-up.ts`, which gained a `'now-playing'` level above song/collection/wall. The take column of every app surface carries the judging card (`NowPlayingJudging.svelte`, passed to the frame as its `judging` snippet; a share page passes none): Pick and Keep as labelled buttons, a Rating row with the slider and its value, and the note (below the transport, above the progress bar on the phone), saved through `stores/takeActions.ts` without a Save button. Closing hands focus back to the transport bar's Now Playing button; because the full surface hides that bar, `registerNowPlayingTrigger` delivers the pending focus when the bar remounts rather than focusing a detached element. The frame refocuses itself on every surface change, since expanding or collapsing rebuilds the controls the listener was on. The frame itself knows nothing about whether a bar is showing: its full surface simply reserves `var(--player-height)` at the bottom, which is zero in the app and 88px on a share page. Three columns at ≥1100px — cover/transport, the lyrics column, the right panel — stack into one column with the right panel as a bottom sheet below that width or on coarse pointers; the sheet seeds its open state once per mount, so a take-row click still lands on the This-take sheet instead of a closed trigger labelled "Queue". The Queue panel (`NowPlayingQueue.svelte`, whose one optional `takePool` prop pairs the selected pool with its handler, so a queue can neither offer a picker that chooses nothing nor hide a pool it is built from; it is given by the library queue alone, and the panel is told what is playing by `contextLabel` rather than being handed the queue context to interpret — which is what keeps the share surface from importing the app's player store) renders `stores/queue.ts#buildQueueViewModel`, a pure projection of the active queue context (library/album takes or a playlist's entries) into ordered rows labelled `vN · take k` with current/up-next; the pool trio `Picks → + Keeps → All takes` (`stores/playbackSettings.ts`) shows only for the library context. Clicking a row calls `jumpToQueueIndex`. Now Playing writes through the judging card, the P and K keys and the one take menu in its title row: pick/keep/rate/re-score, and sharing and adding a take to a playlist, route through `stores/takeActions.ts`, the single mutation owner for a take's judged state, shared with the editor's `TakesList`/`TakeMenu` — pick/keep via `contexts/generation-actions.ts#takeActionsFor` in the editor, everything by direct call in Now Playing, which has no such context, and a second path to the same mutation is exactly what #132 removed. `rescore` (issue #132) posts `POST /api/generations/{id}/score` and hands the job to `stores/jobs.ts#trackJob`; the job's own completion refreshes the song, which is what puts the recomputed scores and `whisper_cues` on the take. Because the server does not deduplicate scoring jobs, the take is marked as re-scoring from the moment the request leaves rather than from the moment a job comes back, and `rescoringTakeIds` unions those in-flight requests with the tracked `score` jobs — every surface reads it for the pending state and to refuse a second run. The entry is one row of the one take menu (`editor/TakeMenu.svelte`, after Use seed and before Add to…) on the editor row and in Now Playing's title row, disabled while `rescoringTakeIds` holds the take; a take scored before word timestamps has segment-only cues, so re-scoring is what buys per-line timing even when cues already exist. The scores (`NowPlayingScores.svelte`: a footer of the lyrics column on the full desktop, a chips row on the phone and in the docked panel) carry no control, list no Rating (the judging card shows it) and show the pending word while the take re-scores. Repaint and Cover are rows of the same menu; they set the source and mode in `stores/recipe.ts`, and Use seed (`stores/recipe.ts#useSeed`) sets the seed Generate, Repaint and Cover send; from Now Playing the row then closes the surface and navigates to the song. A Repaint or Cover result names its source take, linking to it while the source exists; the task card names the mode and the recipe holds no Repaint or Cover state. Now Playing hands the take over through `pendingTakeUse` (`use: 'repaint' | 'cover' | 'seed'`); `SongDetailView` applies it through `stores/recipe.ts#applyTakeUse` only once its `song_id` matches the song actually open, opens the take's task card for a source (on the phone, the Takes tab), and drops it if the dirty-draft guard's confirm is cancelled instead of applying it to the song the user stayed on. The menu's Open version row in Now Playing hands its version over the same way, through `stores/editor.ts#pendingVersionLoad`: `NowPlaying` closes the surface and calls `stores/navigation.ts#openTakeVersion`, which parks `{ songId, versionId }` and reveals the playing song while the take plays on — unless that song is already open with a draft no saved version holds, whose own page asks instead — and `SongDetailView` takes the parked load once that song is open and its versions have arrived, through `onVersionClick`, so the replace confirm and the Edit tab follow as for a row tap; cancelling the dirty-draft guard drops it too. An imported take's first row reads Go to song instead and opens the playing song on its remembered tab, and Now Playing's lyrics column says "Imported take — no lyrics were saved with it." where lyrics would stand. Archived takes cannot be sources; cover-source authorization remains in the existing panel and API flow. It resolves the playing generation against `songList` component-locally (`$derived` + `$effect` calling `ensureGenerationsLoaded`) and stays absent until resolved. Deviations are marked from the lyrics alignment's own pairs, not from a second diff.

**Back closes the open layer first (#1002, #1114).** The history controller (`history/historyController.ts`), installed once by the root layout, gives every layer on the stack (`stores/layers.ts`, above) one history entry on top of the page it covers — a library page, Settings or a share page alike — at the same address, so Back closes the topmost overlay and leaves that page exactly as it was — no workspace re-apply, no dirty-draft save — and only the next Back moves the page. An overlay holds its layer through `holdLayer(id, close)`; the `leave` it gets back steps back off the entry when the overlay closes any other way (×, Done, Escape, the backdrop), so no stale entry is left behind, and it runs synchronously inside `close`, so a navigation right after a layer closes writes behind that step. The store-owned full Now Playing layer is followed by `followShellLayers`, which the app layout runs on every page. It holds an entry whenever the listener opened or expanded it (`nowPlayingFullChosen` in `stores/player.ts`); a narrowing window can force a docked panel full without writing history. Back docks on desktop and closes on phone. An app-page link goes through `openAppPage`, which waits for pending layer steps before pushing the page. Before that push, the library page it leaves keeps how it was left -- the wall's scroll, the pages it had loaded, its search -- in its entry (`keepLibraryPageAsLeft` in `stores/libraryContext.ts`, as the library's own pushes do), so Back shows it as it was left (#1289). A layer whose entry a navigation has replaced is not stepped back off. Back and Forward between a page outside the library (Settings, admin, a share) and a library entry are not layered: they are router navigations, since every library entry is written through the router (#1165). Leaving the library only detaches its landing handler (`attachLandingHandler`, which `followLibrarySync` holds through `initNavigation`): the controller keeps closing the layers a landing leaves, and the library hears a Back it missed meanwhile once it attaches again. Signing out first asks the server for the session: only an unreachable server -- a network error or a 502, 503 or 504 (`classifyAuthFailure` in `stores/auth.ts`) -- leaves the person signed in, and the account menu and the no-access page say so (`signOutFailed`); any other answer, a 401 for a session already gone or a 500, 429 or 403 alike, lets the sign-out go ahead. Then `logout` unloads the player and forgets the account's playback resume, then leaves by posting a form to the logout address (`leaveByPostingForm` in `history/historyController.ts`), which loads a fresh document, so nothing the signed-in page held survives in memory. A session lost in the app reloads the address history stands on as a fresh document (`reloadAfresh`, from `handleSessionLost` in `stores/auth.ts`, which the transport reaches through the refusal reactions the root layout installs): the session gate answers that document request with a 302 to sign-in that carries the address back, before any shell is served (#1215). The sign-in start loads afresh too (`loadAfresh`). The loads wait until history has come to rest, then (`reloadAfresh` and `loadAfresh` only) replace an open layer's entry -- nothing steps back on the way (#1230) -- or keep the page entry, so Back loads that page afresh and asks for the session again; a page the back-forward cache shows again after leaving is reloaded. A page leaves once: a second refusal arriving while the leave is under way loads nothing more (`leavesForFreshDocument`). Only `historyController.ts` writes history (shallow routing), traverses it (`history.back`) and orders whole-document loads (`location.assign`, `location.replace`, `location.reload` and the form POST, through `history/documentLoads.ts`); other modules move history only through router navigations, which it stamps.

**Menus, lists and sheets a component owns join the same stack (#1119).** The song menu, the collection menu, the take menu, the playlist entry menu, the co-writer's conversations menu and @-mention list, the voice picker list and Now Playing's bottom sheet keep what they show in `historyLayerState(id, closed)` from `stores/layers.ts` instead of local state: a writable store whose every write registers or leaves the layer synchronously, so a menu item that navigates or opens a dialog has its step back queued ahead of whatever it does next, and Escape or Back closes the menu by writing `closed`. The owner unmounting while the menu is open drops the store's last subscriber, which leaves the layer too. Layers stack — the sheet sits on top of Now Playing, so Back closes the sheet and the next Back closes Now Playing — and after a reload the stack steps off every stale layer entry it lands on, not just the top one. `NowPlayingFrame` owns the sheet's layer itself (`historyLayerState('now-playing-sheet', null)`, holding which of its two sheets, the right panel or the take's recipe, is open, so two never lie over each other; both are `BottomSheet.svelte`): `stores/layers.ts` depends on nothing app-only, so the share pages that also render the frame hold the sheet on the same stack, where Escape and Back close it before Back leaves the page.

**Dialogs join through `dialogHistoryLayer` and Back cancels them (#1125).** `ConfirmDialog`, `ConfirmDeleteDialog` and `ShareDialog` are shown by their callers (`{#if}`, or `ShareDialog`'s non-empty song list), so each holds one layer from its own overlay element through `lib/utils/dialog-history-layer.ts`, the one owner of that lifecycle on top of `holdLayer`, with its cancel or close as the layer's `close`: Back cancels — it never confirms, saves, discards, shares or adds; on the unsaved-draft dialog it means Keep editing. Escape, like Back, closes the dialog through the layer's `close` (`closeTopLayer`), so it cancels or closes and never answers. Each of the dialog's own answers (Cancel, the backdrop, confirm, Discard) is wrapped by its `answer`, which leaves the layer synchronously before it acts, so a navigation the answer starts writes behind that step, and one Back afterwards leaves the page. A menu item that opens a dialog has already left the menu's entry, so the dialog layers onto the page below. `AddToPicker` is no dialog: the take, song and album ⋯ host it inside their own `MenuPopover`, where the Add to… row swaps the menu's rows for it, so Back and Escape close the popover's layer and choosing a playlist closes the popover before it adds. A move into an album with a public page asks first through one such `ConfirmDialog`, rendered by `SongMenu` from `songMoveConfirm` outside the popover the move closes.

**Closing a layer never loses typed text (#1184).** While Edit details saves, or the cover editor saves a used suggestion, an upload or a removal, the save runs inside `holdOpenWhile(id, save)` from `stores/layers.ts` (the upload and removal in `AlbumDetailView`, which owns them, the editor's × disabled meanwhile): a layer on top of its own that Escape cannot close and that Back, having already stepped off its entry, holds again with a fresh one, so the editor stays until the save closes it or, refused, leaves it open with the typed text and the reason. A create card (`NewPlaceCard`, under New album, New playlist and New song) keeps its title field as a session draft per card kind, and per album for a song: closed by Back, Escape or ×, it opens again on that text; CREATE or clearing the field drops it.

The lyrics column (`NowPlayingLyrics.svelte`) follows playback once the playing take carries `whisper_cues` (#45, contract confirmed on #52, word timestamps added on #142). `utils/lyrics-align.ts#alignLyricsToCues` runs one global word alignment (#1030): the lyric words and the heard words are two streams in the same order, and a three-state Needleman–Wunsch (Gotoh) pairs them so the whole song scores best, instead of letting each line grab the best-looking run on its own — the greedy per-line matcher it replaced lit 85 % of the lines on the operator's 20 measured takes, because near-identical chorus variants vetoed each other and one miss stranded every line behind it; the global alignment lights 98.6 % on the same stored cues, none out of order. A pair scores `2 · similarity − 1` (character ratio of the two normalised words); a lyric word left unsung costs `SKIP_LYRIC_WORD` (0.6); passing over heard words costs `OPEN_HEARD_GAP` (0.3) once per stretch plus `EXTEND_HEARD_GAP` (0.02) per word, so an adlib, a hallucinated caption or a garbled stretch is one interruption however long it is; heard words before the first and after the last lyric word are free; and every run of pairs that does not continue the one before costs `BREAK_PAIR_RUN` (0.1), which keeps a line's words together instead of splitting them across two near-identical lines. Of two equally good renditions a line takes the earlier one. A lyric word is anchored when its pair reads at least `ANCHOR_MIN_SIMILARITY` (0.6) alike; a line lights from its first to its last anchored word once at least half its words are anchored, and a line of at most `VERBATIM_MAX_TOKENS` (2) words only where the take sings it word for word (a character ratio cannot tell "yeah" from a sung "year"). Anything less leaves the line dark. Whisper's hyphen-led word pieces ("A", "-M", "-I", "-F") are joined back into the one word the lyrics carry. A segment without word timestamps (a take scored before #142) contributes its text's words, each carrying the whole segment span, so the lines it covers light together rather than on invented per-line timing (#45) — only a re-score (#132) buys real per-line timing. Text is normalised by `utils/lyrics-normalize.ts` (which since #1030 also spells digits out as German number words and umlauts as ae/oe/ue, so typed "glueht" meets Whisper's "glüht" and "17" meets "siebzehn"), lines are split on `/\r?\n/`, and blank plus `[section]`-marker lines never align. Similarity is `utils/sequence-matcher.ts`'s `SequenceMatcher`, a faithful TypeScript port of Python's `difflib.SequenceMatcher` (including the ≥200-char autojunk popular-element filter). `scripts/lyric_alignment_golden.py` is the reference: it holds both the Python-computed ratios and a Python reference implementation of the alignment, and `lyrics-align.fixtures.json` pins the TypeScript side to its intervals fixture by fixture, including the cases that must stay dark; `fixtures/lyrics-align-takes.json` (the measured takes' lyrics and cues) pins the coverage. Alignment no longer runs on the main thread: `services/lyricsAlignment.svelte.ts` owns one worker and hands it one take at a time (`utils/lyrics-align.worker.ts` is transport only, the pure `alignLyricsToCues` is unchanged), the column shows static text until the answer for the take now playing arrives, later takes supersede earlier ones, and a worker that cannot load falls back to aligning on the main thread — the same on the share surface, whose `$state`-held cues are snapshotted before they cross the boundary. `activeLyricLineIndices` returns every line covering the position `NowPlayingFrame` hands the column (`sungAt`: the player's time while it holds a take, none before it holds one or once the caller's playback `ended`, so the opening line never lights at 0:00 before Play or after the end) and none in a gap, and the lyrics box scrolls itself — never the surface around it — to keep the first of them above its faded strip (instant under `prefers-reduced-motion`, smooth otherwise, decided once by `utils/motion.ts#preferredScrollBehavior`). Following pauses once the reader scrolls the lyrics by hand — a wheel, a finger or a scrolling key on the box, which the box's own scrolls never fire, or a scroll landing anywhere the box's own scroll to the sung line did not pass, which is how a dragged scrollbar shows (it fires none of the others) — and a "↓ Follow" button resumes it; a new take is followed from its start again, and lyrics without timing stay plain text with no Follow (#1382). Lyrics longer than the column scroll inside it; the box fades its bottom edge while more text follows and drops the fade once the last line is reached, so the docked panel's cut through a line reads as "scroll for the rest" rather than as broken text. `alignLyricsToCues` returns, per display line, its interval, the marks and the line as sung: a lyric word the alignment leaves unpaired, or pairs with a heard word that reads differently, is marked, and the sung line is the heard words from the line's first to its last paired word. Marks cover dark lines too, because lighting answers "where are we" (a gap, not a guess) while marks answer "what was sung". The frame shows marks on app surfaces only. Word comparison goes through `utils/lyrics-normalize.ts`. Normalization casefolds — not merely lowercases — so a German "Straße" and a Whisper transcript's "strasse" register as the same token (issue #133); JS has no native `casefold()`, so the module hand-covers the small set of Unicode full-case-folding entries (German eszett, Greek final sigma) that diverge from `toLowerCase()` for text this product's lyrics can plausibly contain. Cues and transcript come from the take resolved against `songList` (`playingGeneration`, not `info`, per the #45 amendment), so a thin library-pool item stays on static lyrics until `ensureGenerationsLoaded` fills in its real `whisper_cues`; a take with `whisper_text` but no cues at all (scored before #44 landed) shows a "Lyrics aren't synced for this take." note alongside the static text — the column states what is true and nothing more, since it renders for a public listener too; the Re-score row of the owner-only take menu gives the take its cues. `SharedCollection.svelte` passes the staged track's cues to the same `NowPlayingFrame` prop (read off the share payload), so a public listener gets the same following lyrics as the app — there is no share-only lyrics path; the frame reads the text from `info`, as in the app. A take scored before word timestamps still falls back to static text exactly as in the app; the share surface just never offers re-score, which is an owner action — the share column carries no action at all.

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
duration, lyrics and cues from the payload alone.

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
(`audioPlayer.load(..., { autoplay: false, startAt })`, as the app's own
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
`audioPlayer` singleton directly and plays every share the way the app plays its
own takes: `audioPlayer.load(info)` per song, with the share's play order supplied
to the engine as the seated owner's `takeAfter`. Where the browser can append MP3
into one source the song after the playing one is appended behind it on the
continuous deck (`audioPlayer.followTheQueueOnTheDeck()`, which the share calls on
every change of the playing song and after a shuffle), so a crossing is the
playhead moving on; elsewhere one element plays each song in turn and a share
never readies a standby. On the continuous deck the deck alone decides where a
jump within a take lands: it waits at a place still on its way, and hands a
place already freed back to the player, which opens a fresh deck. Each place
of the order is one `PlaybackInfo` object,
built once per share and keyed by the song or playlist-entry id, and that one
object goes to `load`, to `takeAfter`, to the lock screen and to the order's own
lookups, so a playlist holding one take twice has two places the engine tells apart
by their ids. The app's takes keep their generation id, so a playlist or album queue
names each take's place in `PlaybackInfo.placeId`: the deck tells a take it was not
handed apart by that place where both name one, and the playlist queue finds its
position by it. A take carries its own address (`PlaybackInfo.audioUrl`): the app's
`/audio/{mp3_path}` through `api/audio.ts#takeAudioUrl`, a share's
`/shared/.../audio/...`, which serves the take's stored original file. A song the
server answers 429 or 503 is not refused: the deck's `refusalOf` counts both as
answers for now and asks again, while any other refusal of a take still ahead is
skipped. `SharePlayback.start()` first calls
`audioPlayer.unload()` while the app's owner is still seated, so a
take the signed-in app was playing is gone — and the app hears it go — before
the share page shows anything (`SharedCollection` calls it untracked, so the
player state the app's owner reads never restarts the share and unloads what
Play just started); it then seats its own `SeatedOwner` via
`audioPlayer.seat()` (`onAuthLost: null`, `onCurrentChange` resyncing its own
queue position; never the app's `windowEnded` store) and `stop()` calls the
seat's `leave()` and `audioPlayer.unload()`, so a logged-in tab that navigates
into a share route and back never carries share state (or loses the app's
owner) into the app.

One owner sits at the player at a time (`services/seat.ts` holds the owner's
contract, the seat and the bare owner nobody is seated as), and the seat it holds
ends for good when another owner is seated: `seat()` hands the player over through one place
and tells the owner it leaves (`onPlayerTaken`), and `leave()` seats again the
owner the seat replaced. A seat decides whether work still waiting on the
server may touch the player: the app's play starts and its restore of the last
playback each keep the seat they
began in and load nothing once it is no longer `held` — even after the player
came back, so a request the app sent before a share link answers into neither
the share nor the app the listener returned to. On `onPlayerTaken` the app
aborts the requests and network waits still out and drops the Play pressed
during a restore; and `stores/player.ts` loads or readies a take
(`loadQueueTake`, `preloadNextTake`) only while its own owner is seated
(`playsTheAppsTakes`), so what resumes or restores never puts a private take
under a share page.

The seated owner is also the lock screen's one source. `services/mediaSession.ts`
is the only module that reads or writes `navigator.mediaSession`, and the
engine (`audioPlayer.svelte.ts`) is its only caller: it routes the six keys
(play, pause, stop, seek, Next, Previous) to whoever is seated when they are
pressed, and follows the seated owner's `lockScreen()` (title, play state,
position) with no component mounted, so the app's lock screen no longer
depends on the bar being on the page. The app owner shows the song a waiting
start will play, else the take loaded; a share owner shows the playing track
and acts on its keys, with shuffle on or off.
A share has an end (#1374 rule 7): `canNext`/`canPrev` follow the play order's
ends, and the last song running out sets `ended` — Play becomes '↻ Play again'
and starts the first song. Shuffle on a share is share-local (never touches
`queueShuffleEnabled`): it reorders the same places, keeps the playing song
playing and hands the deck the song that now follows it. Rows and the queue show
the payload's `audio_duration`, and Now Playing follows the lyrics because the
playing song's `PlaybackInfo` carries the share payload's own lyrics and cues. A
take scored without `whisper_cues` renders static lyrics, the same fallback the
app uses.
