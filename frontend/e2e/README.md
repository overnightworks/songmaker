# End-to-end flows

Playwright drives the real stack — `docker/docker-compose.test.yml` (Postgres, Redis,
migrations, web, music worker) — through the click paths an operator walks by hand. Unit
tests keep missing those; `.github/workflows/e2e.yml` runs these as the `E2E` job of `ci.yml`, on every PR and every push to main.

CI cuts each Playwright project into shards by file (`--shard=<n>/<SHARD_TOTAL>`); the specs
are not re-sorted: a shard keeps the order of its files. What a shard job and the `Browser suite`
job do, and what coverage they merge, is in [docs/testing.md](../../docs/testing.md).

## What runs

| File                              | Covers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `offline.spec.ts`                 | Phone: offline strip/Generate placement, running-generation and full-batch arrival recovery, and queued-label recovery without navigation. Both shells: server-return, take-play and album-start recovery.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `lock-screen.spec.ts`             | Both shells: the signed-in app's lock screen shows the playing song's title, play state and position, and its Next and Previous name the songs beside the one a lock-screen pause left. The shared album's lock screen (`REQ-SHARE-29`) is read in `share-album-player.spec.ts`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `play-answers.spec.ts`            | Phone: a tap on a song while its takes stall and then fail with the page online shows the song loading on its row and the bar at once, then one calm sentence on the bar with no toast, and Play starts the song once the takes answer; with Now Playing open, the same start names the loading song there, none of the stopped take's title shows, and the one sentence replaces it.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `offline-boot.spec.ts`            | `1160-F42-boot` (#1654): natural service-worker installation followed by offline reloads at root and a deep album address shows the app’s offline strip in the kit’s faces (Oswald, Open Sans loadable from the shell cache) and colours (token set), light or dark by the device with no browser copy and by the copy this spec seeds otherwise (that a copy survives an online boot is `theme-per-person.spec.ts`); online `/health` navigation still returns the server’s JSON; a browser holding a cache from an older build loses it when the new service worker activates, keeps only the current app shell and still boots offline (#1860). Both desktop and mobile.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `words-load-failure.spec.ts`      | A German session whose words chunk does not load: SvelteKit's built-in page reads the catalog's error sentence in German, not `Internal Error`. Both shells                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `library.spec.ts`                 | Wall → album → play the pick → judge a take → add it to a playlist → reorder and prune the playlist → play and judge a playlist row → shuffle → open the public album link logged out. A second test walks the rail itself (issue #326): a playlist track click, an album row as one target (on-demand load and navigation, the one-open-album rule as real CSS visibility, not an attribute), the LIBRARY group's own title, and the Settings/user-row pin promise proven by actually scrolling                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `album-address.spec.ts`           | An album address pasted into a tab that knows nothing else → open a track under its own song address → Back → Forward, with the shell standing throughout (issue #269); a song address pasted into a tab that knows nothing else, on its own (issue #275); a take address pasted into a tab that knows nothing else, on its own (issue #281)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `playlist-address.spec.ts`        | A playlist address pasted into a tab that knows nothing else, on its own, and an unknown playlist slug states the address names nothing rather than redirecting away (issue #286) — the last new address of #265's chain, a sibling of `/` rather than nested under `/album/<slug>`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `listen-tabs.spec.ts`             | The desktop song page's right column tablist Takes · Co-writer (#1927): Takes first, the co-writer draft survives a visit to Takes, a tab switch adds no history entry and a reload keeps the tab, and the composer stays on screen with the Recipe open and at 1440x600 (#1935). Desktop only: the phone's tabs are `song-phone.spec.ts`'s.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `admin-models.spec.ts`            | The admin Models tab (issues #820, #846, #2055): one read-only row per task, set by its agent file through the gateway, a collapsed Advanced, and every column still on screen at 1920, 1440, 1280 and 1024px, where the card the table sits in is hundreds of pixels narrower than the viewport. Then a co-writer turn that ends with its named reason instead of switching provider quietly, and, at 375px, one card per task with labelled lines and no sideways scroll. Replaces `admin-routes.spec.ts`, whose per-provider route cards Fassung 2 removed                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `settings-after-keycloak.spec.ts` | Settings after Keycloak (#1784): the account circle's menu on both shells (name linking to the issuer's account console in a new tab, Settings, theme choice, Log out, legal links; no rail account row), Settings for a member and an admin without Account, Legal or Cleanup, Cleanup as the Admin page's last tab with its confirmation (Cancel runs nothing, Delete runs once) and its empty state (retention endpoints answered with test data), and the old `/settings/account` and `/settings/cleanup` behaving like an unknown address.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `theme-per-person.spec.ts`        | The theme choice per person (#2107): dark chosen in one browser shows in a second browser of the same account at its next load and not before; a person who has not chosen follows a light or a dark device; the browser's copy paints while the theme request is held; a fresh browser switches once; the menu toggle from the device choice on a dark device sends `light`; an offline reload paints the copy a real online boot wrote; a share page viewed without an account paints from the copy and requests no theme; a legacy `theme` key paints nothing, is removed and is not taken over. Both desktop and mobile.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `auth-flows.spec.ts`              | Signing in through Keycloak as far as it runs without Keycloak (#1765): the sign-in start answers 303 to the issuer's authorization endpoint with a Lax pending-login cookie and `no-store`; the signed-out page says so, redirects by itself never and starts the sign-in only when Log in is pressed; a protected address asks the server to sign in and to come back to it (`/auth/start?next=`); an API call without a session is a 401; share pages never ask to sign in; no access offers Log out (a top-level POST, the server's no-store page and the cleared cookie, then the issuer) and no other way on; a refused return (no pending login, an issuer error) is the 403 shell with Login failed and Try again; a logout from another origin is refused, a same-origin one answers the logout page, and with JavaScript off that page shows one button named like the account menu entry. The CI stack runs no identity provider, so whatever leaves the app's origin ends on a stub (`stubIdentityProvider`). A real login is a named gap of #1620, proven live. Both shells                                                                                                                                                                                                                                                                                                            |
| `song-phone.spec.ts`              | The song page at phone width (issue #995, #914's L12): the Takes tab lists each take with its own play control at least the frequent-hitbox size, playing one names it in the mini-player by its real seeded version and take number; a running generation shows its percent, take counter and an ETA in both the Generate button and the Takes status slot; failing that same job live, over its own open SSE stream, surfaces the worker's literal sentence under the Generate button, expandable by its chevron; since #1143 Back with an unsaved draft asks first (Cancel keeps the draft and the song's address, Discard leaves without saving), and one desktop row: Discard on the rail's Settings link lands on the page. Mobile project otherwise — see the file's own header for why                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `take-arrives.spec.ts`            | A finished generation's take reaches the phone's Takes list without navigation (issue #1020): with the Takes tab open on a song whose generate job is running, the job ends with its take but without the `generation.created` resource event (standing in for the event a dropped phone stream never received), and the take is in the list alongside the completion toast. Mobile only, seeded against the database like `song-phone.spec.ts`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `take-selection.spec.ts`          | A take selection belongs to one song (#1824): at 1440 px, two takes ticked with Ctrl/⌘-click on song A leave no toolbar and no "n selected" on song B. Delete N asks first (#1844, S11): the dialog names the count, Cancel keeps the ticks, Delete removes exactly the ticked takes and the others survive, read back through the API.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `take-task-card.spec.ts`          | A take's Repaint or Cover opens one task card under that take (#1912, S4 of #1804): its button sends the repaint range or the cover request, the Recipe stays closed, the page has no sideways overflow and the card no scrollbar of its own, the cross removes it, the Recipe holds no Repaint row, Off or Source bar with a card open, and the header Generate stays plain and sends no repaint.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `reference-picker.spec.ts`        | The recipe's Reference track row is a picker: a reference uploaded from it is chosen, saved with the version and named after a reload.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `seed-chip.spec.ts`               | A take's Use seed puts the chip at Generate (#1928): Generate and the card's Repaint send the seed and the chip stays, × goes back to random, a song switch clears it, and Now Playing's Use seed lands on the take's own song.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `take-folds.spec.ts`              | The takes fold per version (#1843, S3): the latest version stands open and an earlier one unfolds in place and folds again by keyboard; folding clears the ticks inside the version and ends select mode when none is left; Select all unkept covers rendered takes only; Delete sends only rendered ticked takes, and a Save that folds the version under an open bulk or single dialog changes or cancels the delete, and a take another client deleted never stays ticked after a Save — the delete outcomes of cells 26, 28-31, 33 and 35 read back through the API; folds and ticks survive Back/Forward, the phone's Edit tab and an opened and closed Now Playing, and reset on another song; Imported starts open while no version holds a take, folds away its ticks, and on the phone stays folded through the Edit tab and opens again after another song.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `take-provenance.spec.ts`         | The provenance link of a take made from another take (#1843, rule 10): a plain click or Enter unfolds the folded version holding the source, writes one entry of the song at the take's anchor and scrolls to it, so the song stays open; the same link again writes nothing more; a Ctrl or middle click leaves the tab as it was; with an unsaved draft, Back and Forward between the song's entries ask nothing, while the Back that leaves the song asks as ever, and on the phone Back closes Now Playing and the tab switch rewrites the entry. `foldedSong.ts` seeds the song it shares with `take-folds.spec.ts`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `phone-tabs.spec.ts`              | #1354 row 61: three places, current selection, settings/private pages, full-player visibility and repeated tab navigation. `song-phone.spec.ts` records transient tab attachments on dirty Back and proves none on cold song entry; `shell-bottom-geometry.spec.ts` checks inset ownership.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `library-wall-history.spec.ts`    | Both shells: Settings → Back restores the wall at halfway and actual bottom, with unchanged bounds and the final album fully visible at bottom.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `back-closes-overlay.spec.ts`     | Back closes the open overlay before it moves the library (issue #1114): one table, one row per overlay and way of leaving it — a Settings page found in the phone Search sheet closes it and Back then Forward return to Settings (Back from Settings onto a library entry is #1006 S5), and on the desktop Back docks the full Now Playing and keeps the playlist; the next Back reaches the wall; since #1119 also Back closes the take menu and the phone app bar's song menu (and the desktop song menu) and keeps the song, Back over Now Playing closes the This take sheet before Now Playing, and a playlist entry menu item that opens the song leaves one Back to the playlist; since #1125 Back cancels the delete confirmation on the phone and the desktop and the take stays (Cancel there leaves one Back to the playlist), Back on the unsaved-draft dialog keeps editing with the draft, Back closes the song menu's Add to… picker and adds nothing, and Back closes an album's share warning on the phone and keeps the album; since #1331 Back closes overlays outside the library too: the phone account menu on Voices (and after a reload over it one Back leaves the page), the voice delete confirmation keeps the voice, the share page's Now Playing closes on Back and its × leaves no entry, and an album tapped in phone Search over Voices leaves one Back to Voices |
| `add-to-menu.spec.ts`             | Add to… turns the open ⋯ popover into the playlist picker at both widths: an album's New playlist… field creates a playlist on Enter that holds the album's songs, and a take's Add to… puts that take on an existing playlist.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `song-versions.spec.ts`           | The version chip next to Lyrics opens the song's versions as a sheet on the phone and a popover on the desktop (issue #1262, #1245 rules 1-6 and 9): tapping v1 loads it as the draft with its Loaded from v1 line, and Generate saves the loaded text as v3 while v1 and v2 stay as they were, a take-less v2 included; a dirty draft is asked about first, where Cancel keeps it, Undo after Replace brings it back, and Back closes the sheet; the Undo toast goes with the next action, so typing ends it and the opened sheet stands free of it. Open v1 on its take group loads v1 the same way, and Open v1 in Now Playing lands on Edit with v1 loaded while the take plays on; the seeded library's imported take groups as Imported with no Open link, and Now Playing says why it has no lyrics (issue #1273, rules 7-8). Takes are seeded against the database like `song-phone.spec.ts`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `leave-prompt.spec.ts`            | The browser's leave prompt (#1869, H6f of #1006): with unversioned typing in the song draft, a reload, closing the tab, a document navigation and Back out of the first app entry raise the `beforeunload` dialog (Stay keeps the text, Leave drops it); a saved, retyped-to-saved or untouched draft reloads silently, and an in-app leave shows the app's Unsaved changes dialog and no browser prompt. Both shells. Phone browsers are not driven: Chromium with touch emulation only.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `now-playing-opening.spec.ts`     | Now Playing's opening tab (#1831): one queued take opens on This take, an album played from its page on Queue, and the tab holds while the queue grows; the album menu's six rows, and the P and K keys picking and keeping the playing take.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `sung-marks.spec.ts`              | Now Playing's lyrics underline the words a take sang differently or not at all (REQ-PLAYER-03): the song's cues are rewritten in the browser, a tap (phone) or hover (desktop) on a mark shows one Sung line with what was sung, another mark moves it, and no Sung-vs-lyrics printout stands.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `now-playing-judging.spec.ts`     | Now Playing's judging card (REQ-PLAYER-04): Pick, Keep, the rating slider and the note stand in the take column with no Save button, also in the docked panel; releasing the slider and pausing or leaving the note save the rating and the note without a toast.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `now-playing-phone-leave.spec.ts` | Leaving Now Playing at phone width (#1002, #1052, #1119): from a playlist opened on the Playlists page and from a song opened from its album, Back, a reload and × right after open each show the origin again without duplicate history, and one more Back reaches where the origin was opened from. Mobile only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `growing-text.spec.ts`            | Style and lyrics show their whole text with no scrollbar of their own while the page scrolls, and `[Intro]`-style labels stand out as plain editable text; a tagged style with a long word and a lyric ending in a newline keep the painted text aligned with the field (issue #1819, #1804 rules S1 and S2) at 1440 and 390.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `language-render.spec.ts`         | The render pass of every further language (design's languages standard): each surface (home, Library, Playlists, an album, a song, a take, Now Playing, the opened playlist, the settings index and sections, the error page, the shared album, song, take and playlist, sign-in, the failed sign-in page and no access) opens with the browser asking for that language, at design's standard sizes (the phone project runs the phone size, the desktop project the desktop size), and runs design's `assertRenderPass` over the page, which finds a wrong `<html lang>`, a catalog key, `[object Object]` or function source, overflowing content and a sideways-scrolling page. A region that sticks out by design is listed in the spec with its reason. CI's `Render pass` job requires its tests in both projects.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |

A test that belongs to one shell carries that shell's tag, `ONLY_IN_SHELL`
in `helpers.ts`, and the other shell's project leaves it out, instead of the
test skipping itself by shell (`docs/testing.md`, the two projects).

`album-address.spec.ts` and `playlist-address.spec.ts` run on **desktop
only**: what they pin is the router's behaviour across an address that
changes the route, which is the same code on both shells, and a local run
shares one rate-limit window between both projects. They are here rather than in the unit suite
because jsdom has no router — only a real browser shows whether moving
between `/`, `/album/<slug>`, `/album/<slug>/<song-slug>`,
`/album/<slug>/<song-slug>/take/<n>` and `/playlist/<slug>` keeps the
workspace standing or tears it down. `album-address.spec.ts`'s evidence that
nothing was torn down is that the page opened the live event stream exactly
once; `playlist-address.spec.ts` is a standalone cold open with nothing to
cross from, the same shape as the standalone cold song and take opens below.

`song-phone.spec.ts` runs on **mobile only** (apart from its one desktop unsaved-draft row, #1143), everything it proves —
the compact Edit/Takes tabs, the phone Generate button's progress and
failure states, the Takes status slot — is compact-shell UI with no desktop
counterpart to exercise. CI's e2e stack runs no ACE-Step worker, so its song
(already at a version past v1, to prove the player names the real seeded
version rather than an assumed v1) and both job states are seeded directly
against the database (`scripts/seed_e2e_job_states.py`), the same reasoning
as the rail's filler albums below; a job seeded as failed while its
own SSE stream is still open reaches the page live, the way a real worker
crash would report it, without a reload.

Two Chromium projects walk that flow: **`desktop`** at 1440×900 and
**`mobile`** at 390×844 with touch input. The spec is written once for the
steps both shells share, and spells out the mobile expectation wherever the
compact shell differs:

| Compact shell | What the mobile project pins                                                                                                                                     |
| ------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Rail          | Desktop rail collapse persists; phone tabs replace the rail and ignore its collapse preference                                                                   |
| Song editor   | Opens on **Edit**; the **Takes** tab lists every take with its own play control, a running generation's progress and a failed one's cause (`song-phone.spec.ts`) |
| Now Playing   | Stacks, so the judging panel is a sheet — and Escape closes sheet, then overlay                                                                                  |
| Transport     | One 64px row, with a play control at least the frequent-hitbox size                                                                                              |
| Album header  | Still a readable title over its song count when the shell narrows to 320                                                                                         |

`fullyParallel: false` with one worker: in CI each shard of a project has its own job,
stack and IP rate-limit window; a local run drives both shells one after the
other in one stack behind one window, so their cost stays additive instead of a
burst.

## How a run is set up

`global-setup.ts` signs the e2e admin account in **once** with a seeded
session, seeds a library through the public API (`seed.ts`) and saves the
session as the storage state every test reuses. Seeding is the only place that
talks to the API directly; everything a flow asserts, it clicks.

**Sessions are seeded, not typed.** `support/seed_sessions.py` runs inside the
web container (`docker compose exec -T -e SEED_SESSIONS_REQUEST=... songmaker-web
/app/.venv/bin/python -`, the script on stdin) and goes through the app's own
user and session stores: it finds or creates an account and opens a database
session, then prints the signed session cookie the library issues after a Keycloak
login; the row holds an ID token unless the request says otherwise. The stack has no admin bootstrap, so this helper
is also where the e2e admin account (`E2E_ADMIN_USERNAME`) comes from.
`seedAccount` / `seedAdminAccount` in `seed.ts` return those cookies for
`context.addCookies` and `signedInApi`; the throwaway stack drops the accounts
with the run. The helper sits outside `scripts/`, which the image copies, so it
never ships. No flow types a password: there is none.

The seed builds one base album with three songs, a real take per song seeded from
`fixtures/take.mp3` straight into the database (`seedTake` in `seed.ts`, which runs
`scripts/seed_e2e_song_takes.py --song-id` inside the web container), one pick, a playlist
holding two of those takes, and a public link for the album — plus a second,
songs-only album for the rail's one-open-album proof, and enough filler albums
(`RAIL_FILLER_ALBUM_COUNT` in `seed.ts`) to overflow the rail's own scroll
region for the Settings pin promise. The filler albums are seeded directly
against the database (`scripts/seed_e2e_filler_albums.py`, run inside the web
container), not through `POST /api/albums` — they never reach the server over
HTTP at all, so unlike the rest of this seed, they cost nothing against
either a flow's `FlowGuard` budget or the server's own IP rate limit. Issue
#344 is why this distinction matters: 30 individual `POST /api/albums` calls
for data that exercises no API semantics were most of what pushed a CI run
over that limit, and the limiter counts every request it receives regardless
of which Playwright context sent it — a flow's own `/api` budget below is
not the same measurement as the server's (see "Guard rails").

`fixtures/take.mp3` is a 3-second 440 Hz tone, mono, 32 kbps (~12 KB), and
Chromium plays it: `canPlayType('audio/mpeg')` answers `probably`. Regenerate
with:

```bash
ffmpeg -y -f lavfi -i "sine=frequency=440:sample_rate=22050:duration=3" \
  -ac 1 -c:a libmp3lame -b:a 32k e2e/fixtures/take.mp3
```

**The service worker is blocked.** `playwright.config.ts` sets `serviceWorkers: 'block'` for both
shells, so a spec's `page.route` stub is the only thing that answers its request. A spec that proves
worker behaviour (the offline shell, the precache, a controlled page) opts back in with
`test.use({ serviceWorkers: 'allow' })` and says in one comment line why any stub it also sets still
holds.

## Guard rails

`FlowGuard` (see `helpers.ts`) fails a flow on any 429 or 5xx response, on any
browser console error, and on any uncaught page exception. It also counts what
the flow costs the API and holds it under a named budget.

**The budget is a ceiling, not a knob.** Each flow has its own, measured on a
green run and carrying headroom. The library flow's and the rail flow's own
numbers live in `LIBRARY_FLOW_API_REQUEST_BUDGET` and
`RAIL_FLOW_API_REQUEST_BUDGET` (`helpers.ts`) — that comment is the one place
the measured count is written down; this file and `docs/testing.md` point
there rather than restate it, which is exactly how the library flow's number
drifted into three different values before a test audit caught it (issue
#326). `album-address.spec.ts` carries one shared budget for its flows,
`ALBUM_ADDRESS_FLOW_API_REQUEST_BUDGET`, and `playlist-address.spec.ts` carries
one, `PLAYLIST_ADDRESS_FLOW_API_REQUEST_BUDGET`; the comment on each constant is
where the measured counts are written down. Every cold open (song, take,
or playlist) races the live stream's own
bootstrap the same way — whichever of the two restores the library state
finishes second re-applies the same state (documented on `openAlbumAddress`
in `stores/libraryContext.ts`) — so a green run can measure a request or two
either side of the measured counts; the budget's headroom is sized for exactly
that, not for a real regression. A flow that suddenly needs several more
round trips is a regression — find the extra requests instead of raising the
number. The measured count is printed on every run.

`admin-models.spec.ts` carries its own file-wide ceiling,
`MODELS_FLOW_API_REQUEST_BUDGET` (local to the spec): 8 for the table at four
desktop widths, 32 for the co-writer turn and 6 for the phone cards, against
a shared 60. Its desktop
tests run on **desktop only** and its card test on **mobile only** — the table and the cards are two different surfaces, so each
is driven where it exists rather than skipped in the other shell.

`song-phone.spec.ts` carries `SONG_PHONE_FLOW_API_REQUEST_BUDGET`
(`helpers.ts`, unlike the other file-local budgets above, since the flow
seeds nothing through the run's API context at all) -- see that constant's
own doc comment for the measured count, the flow it covers and its ceiling,
rather than restating the numbers here (the same convention
`LIBRARY_FLOW_API_REQUEST_BUDGET`'s own comment names, and the reason those
numbers drifted apart before). Seeding the song and both job states never
touches this budget: like the rail's filler albums, all three run directly against the
database rather than through the page (`seedSongPhoneSong`,
`seedRunningGenerationJob`, `failGenerationJob` in `seed.ts`); the failed job
state itself arrives live over the running job's still-open SSE stream, with
no cold open of its own.

Two things that flow needs and no other one does are worth naming here. Its
tests start logged out, which takes an explicitly empty
`storageState: { cookies: [], origins: [] }` -- `undefined` reads as "not
overridden" in `test.use` and silently leaves the project's signed-in admin
state in place, which looks exactly like a passing flow until you notice the
wall it is standing on. And a refusal it drives is reported twice: once as the
response, and once as a console error Chromium writes for every failed fetch,
so `FlowGuard` takes a `refusalsExpectedOn` list of paths, each with the
statuses that are the sentence under proof there: a 401, 403 or 429 on the
session and admin reads, and in the admin flows a 404 on a stale session
revoke or on a Disable of an account deleted meanwhile, a 409 on a taken
username, and in the song move flow a 404 or 422 on `/api/songs/` in the two
cells that drive a refused move. A path ending in `/` covers the ids
beneath it. Everywhere else, and for any 5xx, the guard is unchanged, and every
flow, including each extra tab it opens, still asserts it clean.

A local run drives a whole project through one stack, and a CI stack serves one shard of
it, so a CI stack's counts are a share of the project's. Summed together over a whole project,
the per-flow `FlowGuard` totals above (436 `/api` requests on
**desktop** and 178 on **mobile**, read off one green run -- CI run
34058495442, 2026-09-07, with `auth-flows.spec.ts`; of that, 86 and 80 are its
own -- rather than carried forward, which is how the
library flow's own number drifted into three values before issue #326) are
**not** what the server's own IP rate
limit sees, and issue #344 is the reason that distinction is written down
explicitly rather than assumed: a `FlowGuard` only counts `/api/*` requests
the page itself made, so it misses HTML document navigations (the rate-limit
policy puts every unrecognized path, including a plain page load, in the same
API class — fail closed, not fail open), the CI
workflow's own `/health` and `/health/details` smoke test before Playwright even starts,
anything seeded through Playwright's `request` API context (global setup's
library, each attempt's playlist), and a retry re-running a whole flow inside
the same window. What the rate limiter actually counts is measured from
`docker compose logs songmaker-web`'s request lines (one `request.ended` line per
request, carrying its route template, client address and time), grouped by client
address and filtered to the API class by the same rate-limit policy the server uses
(`scripts/e2e_rate_window.py`). A build asset's line names the asset mount `/_app`, never
the file, and is not counted, as the policy exempts those files. A request no route
answered (a page document, an unknown address) has no template and is not counted, so the
printed peak can sit below what the limiter counted. The E2E workflow's "Busiest API and
sign-in rate-limit windows" step prints that busiest 60-second API window after every
Playwright run (in CI once per shard job, locally once for both projects), counting setup,
cleanup, retries and browser traffic, so the figure cannot go stale. The CI stack's
`IP_RATE_LIMIT: "8000"` override
(`docker/docker-compose.test.yml`) is kept at least three times above that
peak, with room for one CI retry landing inside the same window (#1555). The
same step prints the busiest sign-in window, measured over its own 600-second
window, and `SIGN_IN_RATE_LIMIT` in `docker/docker-compose.test.yml` is kept at
least three times above the summed sign-in peak of both projects. The
request line sits outside the limiter, so a request it refused with 429 is logged, but
the refusal answers before routing: its line has no route, so the peak does not count
it. Re-running the suite
repeatedly against the same stack inside that window is cumulative, not reset
per run — see "Running it locally" below. If this suite gains more specs,
check the printed peak against the override rather than trusting the
`FlowGuard` sum — that gap between the two is exactly what let #344
through.

Opening a track from an open album address is still a route-file crossing
(issue #269): a song addresses `/album/<slug>/<song-slug>`, and each of the four library addresses is still a
different `+page.svelte`. #265's S3 (issue #275) measured what that crossing
cost the library flow — 28 requests instead of a pre-address 25, because each
address mounted its own `LibraryWorkspace` and a crossing tore the previous
one down — without removing the cause; #276 did. `/`, `/album/[slug]`,
`/album/[slug]/[song]` and, since #281, `/album/[slug]/[song]/take/[n]` now
sit inside one `(library)` route group whose own `+layout.svelte` mounts
`LibraryWorkspace` once, so a crossing swaps only the thin leaf page under it
instead of tearing the workspace down and rebuilding it. That folded two
requests off the library flow and off the album-address flow's
cold-open-plus-crossing case, not all of what the address added, since a
route-file crossing is still a real SvelteKit navigation with its own cost, just
no longer a workspace rebuild on top of it. The standalone cold song and cold
take opens gained nothing: neither crosses a route to begin with, so there was
never a rebuild to fold away for either.
What #275 bought stands unchanged: the address itself (a song is linkable and
survives a cold open on its own, 404s honestly on an unknown slug, and
follows a rename) and the crossing-detection fix that keeps the router in
step one segment deeper (`libraryRouteShape` in `stores/libraryContext.ts`).

Chasing the cold-take-open flow against a real stack is what found a real
defect in that race, not just its request count: `hydrateLibraryFromHistory`
(`stores/libraryContext.ts`) used to read `restoreLibraryBrowse`'s own return
value as the live stream's bootstrap success signal, but a `false` from a
restore that lost the race to a newer one is not a failure — only a
genuinely failed one is. Treating it as one closed the live stream and showed
"Library sync failed" on a cold take open every time: a take's extra hop
(loading the rest of the song's generations to find the requested number
before it can address anything at all) reliably loses that race, where a
song's faster resolution usually wins it — which is why this surfaced on the
take address and not, so far, on the album or song ones, even though the same
latent bug sat in their shared code path too. Fixed by reading
`libraryBrowse`'s own final status instead, the same way the branch beside it
already did.

Selectors are roles and accessible names, imported from the domain modules under `src/lib/constants/`
— never `data-testid`. A flow that cannot find an element by its accessible
name has found an accessibility defect. One narrow structural exception is
asserting `.settings-sidebar` is gone: the old second column has no accessible
name to assert its absence. `library.spec.ts` narrows its `railAlbumRow` by
album title because the rail has one navigation landmark for the whole album
tree, not one landmark per row.

A row collapsed by the `grid-template-rows: 0fr` + `overflow: hidden` trick
(`.rail-group-panel`, `.album-songs`, ...) is not provable with
`toBeVisible()`/`toBeHidden()`: a descendant clipped by that zero-height
ancestor still reports its own natural bounding box, so Playwright considers
it visible regardless of the ancestor's collapse (found while building the
rail's own e2e coverage, issue #326 — see `expectRailRowExpanded` /
`expectRailRowCollapsed` in `library.spec.ts`). `toBeInViewport()` uses the
browser's own IntersectionObserver, which does resolve clipping through
ancestors, and is the one assertion that actually distinguishes collapsed
from expanded for this pattern.

## Running it locally

Never point the flows at the stack on port 8080; that is the operator's. Boot
the CI stack on its own project and a free loopback port, so another lane's
stack at the same time does not collide, drive it through `probe-run`, then
throw it away:

```bash
cd <repo root>
export COMPOSE_PROJECT_NAME="songmaker-e2e-$$" WEB_PORT="$(scripts/free_loopback_port.sh)"
# Throwaway secret files; the stack has no default. Among them are the users file and
# passwords of the stack's Redis, which refuses anonymous clients; the live one is open.
secrets_env="$(scripts/write_throwaway_secrets.sh "$(mktemp -d)")"
mapfile -t secret_variables <<<"$secrets_env" && export "${secret_variables[@]}"
export E2E_ADMIN_USERNAME=e2e-ci-admin
# The web app boots without reaching Keycloak; these name an issuer that never answers.
export OIDC_ISSUER=https://keycloak.invalid/realms/e2e
export PUBLIC_BASE_URL="http://localhost:$WEB_PORT"   # share links (#339) need this or the web app refuses to start
# Two steps: this stack has no restart policy, so the apps start once the stores are healthy.
docker compose --project-directory . -f docker/docker-compose.test.yml up -d --wait postgres redis
docker compose --project-directory . -f docker/docker-compose.test.yml \
  up -d --build --wait songmaker-music-worker songmaker-web

cd frontend
E2E_BASE_URL="http://localhost:$WEB_PORT" probe-run pnpm test:e2e            # both shells
E2E_BASE_URL="http://localhost:$WEB_PORT" probe-run pnpm test:e2e --project=mobile

cd .. && docker compose --project-directory . -f docker/docker-compose.test.yml down -v --remove-orphans --rmi local
rm -rf "$SONGMAKER_SECRETS_DIR"
```

Re-running against the same stack repeatedly will trip the app's IP rate limit
— `IP_RATE_LIMIT: "8000"` per 60-second window under this CI recipe (see the
budget note above; the production default is 120) — and the flow will report
429s — that is the guard working, not a flaky test. Wait out the window or
reset the stack; a fresh run right after a previous one still counts against
the same window, so back-to-back reruns add up rather than starting over.

A failing attempt writes its screenshot and `error-context.md` (the page
snapshot at the failure) to its own folder under `test-results/`. Locally that
is all: no trace is recorded unless you pass `--trace on`. CI runs with
`retries: 1` and records a trace on the retry only, as `trace.zip` in the
retry's own `…-retry1` folder; the failed first attempt's folder keeps its
screenshot and `error-context.md` whether the retry passes or not. CI uploads
the HTML report (`playwright-report/`) with `test-results/`, and the compose
logs, when a shard's job fails or any of its tests was retried; a run where every test passes
first time records no trace and uploads neither.
