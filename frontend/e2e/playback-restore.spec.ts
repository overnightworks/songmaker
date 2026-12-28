import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { expect, test, type Page } from './coverage-test';
import { words } from '../src/lib/words/en';
import { sameOriginHeaders, FlowGuard, shellOf, workspace, type Shell } from './helpers';
import { openNowPlayingFromBar, playOpenAlbum } from './play-album';
import {
	CROSSING_TIMEOUT_MS,
	deliverAudioInPieces,
	jumpNearTheEnd,
	PlaybackTimeline
} from './playback-timeline';
import { archiveOwnedAlbum, runMarker, seedSongPhoneSong, seedTake } from './seed';

/**
 * Measured in CI: 40 to 47 requests on either shell for opening the album and
 * the song, playing the take, the reload whose restore asks for the saved song
 * alone, and the tap that plays it on and gathers its album; 44 to 51 when the
 * restored take plays on into the next song. Each flow's album holds only its
 * own songs, since gathering costs a request per song. The songs, their takes
 * and the album cost nothing here.
 */
const PLAYBACK_RESTORE_FLOW_API_REQUEST_BUDGET = 56;

/**
 * Measured in CI: 65 to 72 requests on desktop and 54 to 57 on mobile for the
 * album flow that plays into its second song, then reloads twice and plays on.
 */
const PLAYBACK_RESTORE_TWICE_FLOW_API_REQUEST_BUDGET = 78;

const TAKE_FIXTURE = path.join(
	path.dirname(fileURLToPath(import.meta.url)),
	'fixtures',
	'take.mp3'
);

/** The fixture take's length (`e2e/fixtures/take.mp3`), as the server measures it. */
const TAKE_SECONDS = 3.056;

/**
 * How often a long take repeats the fixture's audio: four minutes, far more
 * than the continuous deck holds when a restore seeks, where the fixture take
 * arrives whole in its first piece.
 */
const LONG_TAKE_REPEATS = 80;

const LONG_TAKE_SECONDS = LONG_TAKE_REPEATS * TAKE_SECONDS;

/**
 * About ten minutes: more than the continuous deck holds ahead of the
 * playhead, so a jump near the end goes past what is loaded.
 */
const JUMP_TAKE_REPEATS = 200;

/** A skip the playing deck holds once it has filled its minute ahead. */
const SKIP_AHEAD_SECONDS = 50;

/**
 * The listener pauses the long take after three skips, at 150 s: past what the
 * deck held when the restore's seek ran, 33 to 98 s in measured runs, and
 * never more than its minute ahead of the start plus one piece.
 */
const SKIPS_BEFORE_THE_PAUSE = 3;

/** MPEG-2 Layer III bitrates in kbit/s by header index, and sample rates in Hz. */
const MPEG2_LAYER3_KBPS = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160];
const MPEG2_SAMPLE_RATES = [22050, 24000, 16000];

/** Mid-take in the fixture take. */
const MID_TAKE_SECONDS = 1.5;

/** Every take download, the continuous deck's included. */
const TAKE_AUDIO_ROUTE = '**/audio/**';

/** The rest of the fixture take plus the next take's start, with room for a slow runner. */
const TRACK_CHANGE_TIMEOUT_MS = 15_000;

interface DeckWindow {
	audioDecks: Set<HTMLMediaElement>;
	audioDeckStarts: Map<HTMLMediaElement, number>;
}

// The player's decks are detached Audio objects no locator reaches, so the
// page collects each one as it is given a source: a take's own URL on the two
// decks, a media source on the continuous deck, which never calls load().
// Headless Chromium does not advance them far enough to emit `playing`; the
// real play() call raises it, as the other playback flows do. Each deck's
// first play() call records where it was asked to start, which a read after
// the take has played on cannot give.
async function followTheAudioDecks(page: Page): Promise<void> {
	await page.addInitScript(() => {
		const decks = new Set<HTMLMediaElement>();
		(window as unknown as DeckWindow).audioDecks = decks;
		const starts = new Map<HTMLMediaElement, number>();
		(window as unknown as DeckWindow).audioDeckStarts = starts;
		const source = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'src');
		if (!source?.set) throw new Error('HTMLMediaElement has no src setter');
		const setSource = source.set;
		Object.defineProperty(HTMLMediaElement.prototype, 'src', {
			...source,
			set(this: HTMLMediaElement, url: string) {
				decks.add(this);
				setSource.call(this, url);
			}
		});
		const nativePlay = HTMLMediaElement.prototype.play;
		HTMLMediaElement.prototype.play = function () {
			if (!starts.has(this)) starts.set(this, this.currentTime);
			const result = nativePlay.call(this);
			queueMicrotask(() => this.dispatchEvent(new Event('playing')));
			return result;
		};
	});
}

async function seekThePlayingDeck(page: Page, seconds: number): Promise<void> {
	await page.evaluate((to) => {
		const decks = [...(window as unknown as DeckWindow).audioDecks];
		const playing = decks.find((deck) => !deck.paused);
		if (!playing) throw new Error('No deck is playing');
		playing.currentTime = to;
	}, seconds);
}

// After a reload only the restored take has a source: nothing preloads after
// it until its queue continues.
async function loadedDeckPositions(page: Page): Promise<number[]> {
	return page.evaluate(() =>
		[...(window as unknown as DeckWindow).audioDecks]
			.filter((deck) => deck.currentSrc !== '')
			.map((deck) => deck.currentTime)
	);
}

// Where each loaded deck stood when it was first told to play: the player
// seeks to the saved position before it plays.
async function loadedDeckStartPositions(page: Page): Promise<number[]> {
	return page.evaluate(() => {
		const { audioDecks, audioDeckStarts } = window as unknown as DeckWindow;
		return [...audioDecks]
			.filter((deck) => deck.currentSrc !== '')
			.flatMap((deck) => audioDeckStarts.get(deck) ?? []);
	});
}

// The record is the one per-user key the app keeps for what was playing.
async function savedQueueSource(page: Page): Promise<unknown> {
	return page.evaluate(() => {
		const key = Object.keys(localStorage).find((name) => name.startsWith('playbackResume:'));
		return key === undefined ? null : JSON.parse(localStorage.getItem(key) ?? 'null').source;
	});
}

function transportOf(page: Page) {
	const transport = page.getByRole('contentinfo');
	return {
		transport,
		play: transport.getByRole('button', { name: words['transport.play'], exact: true }),
		pause: transport.getByRole('button', { name: words['transport.pause'], exact: true })
	};
}

// Moves the playing deck's playhead on once it holds that far, as a listener
// skipping ahead within what has loaded does.
async function skipThePlayingDeckAhead(page: Page, seconds: number): Promise<void> {
	await expect
		.poll(() =>
			page.evaluate((by) => {
				const decks = [...(window as unknown as DeckWindow).audioDecks];
				const playing = decks.find((deck) => !deck.paused);
				if (!playing) throw new Error('No deck is playing');
				const target = playing.currentTime + by;
				const { buffered } = playing;
				if (buffered.length === 0 || buffered.end(buffered.length - 1) < target) return false;
				playing.currentTime = target;
				return true;
			}, seconds)
		)
		.toBe(true);
}

// The fixture's audio frames over and over, without its ID3 tag and the LAME
// Info frame that states the fixture's own length, so the server measures the
// long take as long as it plays.
function longTakeAudio(repeats: number): Buffer {
	const fixture = readFileSync(TAKE_FIXTURE);
	const tagBytes = 10 + syncsafeInteger(fixture.subarray(6, 10));
	const audioFrames = fixture.subarray(tagBytes + mpeg2Layer3FrameBytes(fixture, tagBytes));
	return Buffer.concat(Array<Buffer>(repeats).fill(audioFrames));
}

function syncsafeInteger(bytes: Buffer): number {
	return bytes.reduce((value, byte) => (value << 7) | (byte & 0x7f), 0);
}

function mpeg2Layer3FrameBytes(file: Buffer, at: number): number {
	if (file[at] !== 0xff || (file[at + 1] & 0xfe) !== 0xf2)
		throw new Error(`The fixture has no MPEG-2 Layer III frame at byte ${at}`);
	const flags = file[at + 2];
	const kbps = MPEG2_LAYER3_KBPS[flags >> 4];
	const sampleRate = MPEG2_SAMPLE_RATES[(flags >> 2) & 0b11];
	return Math.floor((72_000 * kbps) / sampleRate) + ((flags >> 1) & 1);
}

// Plays the song's one take from its album.
async function playTheSongsTake(
	page: Page,
	shell: Shell,
	albumId: string,
	songTitle: string
): Promise<void> {
	await page.goto(`/album/${albumId}`);
	await workspace(page)
		.getByRole('button', { name: words['songRow.openInEditor']({ title: songTitle }) })
		.click();
	if (shell === 'mobile') await page.getByRole('tab', { name: words['songTabs.takes'] }).click();
	const take = workspace(page).locator('.take-row');
	await expect(take).toHaveCount(1);
	await take.locator('.take-summary').click();
	await expect(transportOf(page).pause).toHaveAttribute('aria-busy', 'false');
}

// Plays the album from its header, so its songs follow one another.
async function playTheAlbum(page: Page, albumId: string): Promise<void> {
	await page.goto(`/album/${albumId}`);
	await playOpenAlbum(page);
	await expect(transportOf(page).pause).toHaveAttribute('aria-busy', 'false');
}

// Starts playback, pauses it mid-take and reloads, as a page Android killed
// and the listener reopened. A flow that must catch the reopened page before
// its take arrives arranges that before the reload.
async function pauseMidTakeAndReload(
	page: Page,
	start: () => Promise<void>,
	beforeTheReload: () => Promise<void> = async () => {}
): Promise<void> {
	const { play, pause } = transportOf(page);
	await start();
	await seekThePlayingDeck(page, MID_TAKE_SECONDS);
	await pause.click();
	await expect(play).toBeVisible();

	await beforeTheReload();
	await page.reload();
}

// Holds every take download back until the flow releases it, as a slow
// network holds the restored take's first bytes.
async function holdTakeAudioBack(page: Page): Promise<() => void> {
	let release: () => void = () => {};
	const released = new Promise<void>((resolve) => {
		release = resolve;
	});
	await page.route(TAKE_AUDIO_ROUTE, async (route) => {
		await released;
		await route.continue();
	});
	return release;
}

// Holds the reopened page's request for the saved song back until the flow
// releases it, as a slow network holds the restore before its take is known.
// Resolves once the held request has been sent, so the restore is under way.
async function holdTheSavedSongBack(
	page: Page
): Promise<{ sent: Promise<unknown>; release: () => void }> {
	const songId = await page.evaluate(() => {
		const key = Object.keys(localStorage).find((name) => name.startsWith('playbackResume:'));
		return key === undefined ? null : JSON.parse(localStorage.getItem(key) ?? 'null').songId;
	});
	if (typeof songId !== 'string') throw new Error('Expected a saved take to restore');
	let release: () => void = () => {};
	const released = new Promise<void>((resolve) => {
		release = resolve;
	});
	const savedSong = `**/api/songs/${songId}`;
	await page.route(savedSong, async (route) => {
		await released;
		await route.continue();
	});
	return { sent: page.waitForRequest(savedSong), release };
}

// The desktop transport shows the take's position on its seek slider; the
// phone's shows it only as the progress line across its top.
async function shownPosition(page: Page, shell: Shell, takeSeconds: number): Promise<number> {
	const { transport } = transportOf(page);
	if (shell === 'desktop') {
		return Number(
			await transport.getByRole('slider', { name: words['transport.seek'] }).inputValue()
		);
	}
	const fill = transport.locator('.mobile-progress-fill');
	const percent = parseFloat(await fill.evaluate((line) => (line as HTMLElement).style.width));
	return (percent / 100) * takeSeconds;
}

async function importSongWithTake(
	page: Page,
	albumId: string,
	title: string,
	audio: Buffer
): Promise<void> {
	const created = await page.request.post('/api/songs', {
		headers: await sameOriginHeaders(page),
		data: { title, album_id: albumId, lyrics: `${title} lyrics`, prompt: 'calm test tone' }
	});
	expect(created.ok(), `Song creation failed: ${await created.text()}`).toBe(true);
	const { id } = (await created.json()) as { id: string };
	await seedTake(page.request, id, audio);
}

/** A song of a flow's own album; its take is the fixture's unless its audio is given. */
interface AlbumSong {
	title: string;
	takeAudio?: Buffer;
}

// An album of its own holds just the flow's songs, in their order, so the
// next one follows each, and what the flow requests does not grow with the
// songs other flows seeded into a shared album.
async function withAlbumOfItsOwn(
	page: Page,
	marker: string,
	songs: readonly AlbumSong[],
	flow: (albumId: string) => Promise<void>
): Promise<void> {
	const created = await page.request.post('/api/albums', {
		headers: await sameOriginHeaders(page),
		data: { title: `E2E Playback Restore ${marker}`, artist: '' }
	});
	expect(created.ok()).toBe(true);
	const { id } = (await created.json()) as { id: string };
	try {
		for (const { title, takeAudio } of songs) {
			if (takeAudio) await importSongWithTake(page, id, title, takeAudio);
			else await seedSongPhoneSong(id, title, 1, 1);
		}
		await flow(id);
	} finally {
		await archiveOwnedAlbum(page.request, id);
	}
}

for (const outcome of ['success', 'throwing callback', 'failed song setup'] as const) {
	test(`1346-F11-playback: ${outcome} retains an archived proof album`, async ({
		page
	}, testInfo) => {
		const marker = `${shellOf(testInfo)} ${runMarker()} ${outcome}`;
		const title = `E2E Playback Restore ${marker}`;
		const failure = new Error('Playback proof callback failed');
		let flowReached = false;
		// An empty song title is rejected by the API before the take is imported.
		const songs =
			outcome === 'failed song setup' ? [{ title: '', takeAudio: Buffer.alloc(1) }] : [];
		const flow = withAlbumOfItsOwn(page, marker, songs, async () => {
			flowReached = true;
			if (outcome === 'throwing callback') throw failure;
		});
		if (outcome === 'failed song setup') {
			await expect(flow).rejects.toThrow('Song creation failed:');
		} else if (outcome === 'throwing callback') {
			await expect(flow).rejects.toBe(failure);
		} else await flow;
		expect(flowReached).toBe(outcome !== 'failed song setup');

		const archived = await page.request.get('/api/albums', {
			params: { archived: true, q: title }
		});
		expect(archived.ok()).toBe(true);
		const { items } = (await archived.json()) as { items: { id: string; title: string }[] };
		expect(items).toHaveLength(1);
		expect(items[0].title).toBe(title);
		const retained = await page.request.get(`/api/albums/${items[0].id}`);
		expect(retained.ok()).toBe(true);
		expect(await retained.json()).toMatchObject({ title, is_archived: true });
	});
}

test('reload mid-take shows the same take at the same position, paused', async ({
	page
}, testInfo) => {
	const guard = new FlowGuard(page);
	const shell = shellOf(testInfo);
	const marker = `${shell} ${runMarker()}`;
	const songTitle = `Playback Restore ${marker}`;
	await followTheAudioDecks(page);
	const { transport, play: transportPlay, pause: transportPause } = transportOf(page);

	await withAlbumOfItsOwn(page, marker, [{ title: songTitle }], async (albumId) => {
		await pauseMidTakeAndReload(page, () => playTheSongsTake(page, shell, albumId, songTitle));

		await expect(transport).toContainText(songTitle);
		await expect(transportPlay).toBeVisible();
		await expect
			.poll(() => loadedDeckPositions(page))
			.toEqual([expect.closeTo(MID_TAKE_SECONDS, 0)]);
		await expect
			.poll(() => shownPosition(page, shell, TAKE_SECONDS))
			.toBeCloseTo(MID_TAKE_SECONDS, 0);

		await transportPlay.click();
		await expect(transportPause).toBeVisible();
		await transportPause.click();
		await expect(transportPlay).toBeVisible();
		expect(await savedQueueSource(page)).toEqual({ type: 'song' });
	});

	console.log(`Playback restore flow /api requests (${shell}): ${guard.apiRequestCount}`);
	guard.assertClean();
	guard.assertWithinBudget(PLAYBACK_RESTORE_FLOW_API_REQUEST_BUDGET);
});

test.describe('a slow network holds the restored take back', () => {
	test('while the restored take still loads, Play reads Pause with its spinner, Pause withdraws, and Play again plays from the saved position (#1312)', async ({
		page
	}, testInfo) => {
		const guard = new FlowGuard(page);
		const shell = shellOf(testInfo);
		const marker = `${shell} ${runMarker()}`;
		const songTitle = `Restore Wait ${marker}`;
		await followTheAudioDecks(page);
		const { transport, play, pause } = transportOf(page);
		let releaseTheTake: () => void = () => {};

		await withAlbumOfItsOwn(page, marker, [{ title: songTitle }], async (albumId) => {
			await pauseMidTakeAndReload(
				page,
				() => playTheSongsTake(page, shell, albumId, songTitle),
				async () => {
					releaseTheTake = await holdTakeAudioBack(page);
				}
			);

			await expect(transport).toContainText(songTitle);
			await expect(play).toHaveAttribute('aria-busy', 'false');
			await play.click();
			await expect(pause).toHaveAttribute('aria-busy', 'true');
			await pause.click();
			await expect(play).toHaveAttribute('aria-busy', 'false');
			await play.click();
			await expect(pause).toHaveAttribute('aria-busy', 'true');
			releaseTheTake();

			await expect(pause).toHaveAttribute('aria-busy', 'false');
			expect(await loadedDeckStartPositions(page)).toEqual([expect.closeTo(MID_TAKE_SECONDS, 0)]);
			await pause.click();
		});

		console.log(`Playback restore wait flow /api requests (${shell}): ${guard.apiRequestCount}`);
		guard.assertClean();
		guard.assertWithinBudget(PLAYBACK_RESTORE_FLOW_API_REQUEST_BUDGET);
	});
});

test.describe('a slow network holds the restore back before its take is known', () => {
	test('a Play pressed then reads Pause with its spinner and plays from the saved position once the take is back (#1330)', async ({
		page
	}, testInfo) => {
		const guard = new FlowGuard(page);
		const shell = shellOf(testInfo);
		const marker = `${shell} ${runMarker()}`;
		const songTitle = `Early Play ${marker}`;
		await followTheAudioDecks(page);
		const { transport, play, pause } = transportOf(page);
		let savedSong = { sent: Promise.resolve() as Promise<unknown>, release: () => {} };

		await withAlbumOfItsOwn(page, marker, [{ title: songTitle }], async (albumId) => {
			await pauseMidTakeAndReload(
				page,
				() => playTheSongsTake(page, shell, albumId, songTitle),
				async () => {
					savedSong = await holdTheSavedSongBack(page);
				}
			);
			await savedSong.sent;

			await expect(transport).not.toContainText(songTitle);
			await play.click();
			await expect(pause).toHaveAttribute('aria-busy', 'true');
			savedSong.release();

			await expect(transport).toContainText(songTitle);
			await expect(pause).toHaveAttribute('aria-busy', 'false');
			expect(await loadedDeckStartPositions(page)).toEqual([expect.closeTo(MID_TAKE_SECONDS, 0)]);
			await pause.click();
		});

		console.log(`Playback early Play flow /api requests (${shell}): ${guard.apiRequestCount}`);
		guard.assertClean();
		guard.assertWithinBudget(PLAYBACK_RESTORE_FLOW_API_REQUEST_BUDGET);
	});
});

test('reload mid-album, one tap plays on, and the next song follows when the take ends', async ({
	page
}, testInfo) => {
	const guard = new FlowGuard(page);
	const shell = shellOf(testInfo);
	await followTheAudioDecks(page);
	const { transport, play, pause } = transportOf(page);

	const marker = `${shell} ${runMarker()}`;
	const [first, second] = [`Restore Queue ${marker} first`, `Restore Queue ${marker} second`];

	await withAlbumOfItsOwn(page, marker, [{ title: first }, { title: second }], async (albumId) => {
		await pauseMidTakeAndReload(page, () => playTheAlbum(page, albumId));

		await expect(transport).toContainText(first);
		await play.click();
		await expect(pause).toBeVisible();
		await expect(transport).toContainText(second, { timeout: TRACK_CHANGE_TIMEOUT_MS });
	});

	console.log(`Playback restore queue flow /api requests (${shell}): ${guard.apiRequestCount}`);
	guard.assertClean();
	guard.assertWithinBudget(PLAYBACK_RESTORE_FLOW_API_REQUEST_BUDGET);
});

test("reload after a pause in the album's second take shows it at its saved position, twice", async ({
	page
}, testInfo) => {
	const guard = new FlowGuard(page);
	const shell = shellOf(testInfo);
	await followTheAudioDecks(page);
	const { transport, play, pause } = transportOf(page);
	const shownInLongTake = () => shownPosition(page, shell, LONG_TAKE_SECONDS);

	const marker = `${shell} ${runMarker()}`;
	const first = `Restore Later Take ${marker} first`;
	const second = `Restore Later Take ${marker} second`;
	const songs = [{ title: first }, { title: second, takeAudio: longTakeAudio(LONG_TAKE_REPEATS) }];

	await withAlbumOfItsOwn(page, marker, songs, async (albumId) => {
		await playTheAlbum(page, albumId);
		await expect(transport).toContainText(second, {
			timeout: TRACK_CHANGE_TIMEOUT_MS
		});
		for (let skips = 1; skips <= SKIPS_BEFORE_THE_PAUSE; skips += 1) {
			await skipThePlayingDeckAhead(page, SKIP_AHEAD_SECONDS);
			await expect.poll(shownInLongTake).toBeGreaterThanOrEqual(skips * SKIP_AHEAD_SECONDS);
		}
		await pause.click();
		await expect(play).toBeVisible();
		const pausedAt = await shownInLongTake();

		for (const reload of ['first reload', 'second reload']) {
			await page.reload();
			await expect(transport, reload).toContainText(second);
			await expect(play, reload).toBeVisible();
			await expect
				.poll(() => loadedDeckPositions(page), { message: reload })
				.toEqual([expect.closeTo(pausedAt, 0)]);
			await expect.poll(shownInLongTake, { message: reload }).toBeCloseTo(pausedAt, 0);
		}

		await play.click();
		await expect(pause).toBeVisible();
		await expect.poll(shownInLongTake).toBeGreaterThan(pausedAt);
	});

	console.log(`Playback restore later take /api requests (${shell}): ${guard.apiRequestCount}`);
	guard.assertClean();
	guard.assertWithinBudget(PLAYBACK_RESTORE_TWICE_FLOW_API_REQUEST_BUDGET);
});

test('a jump far past the loaded part of an album take plays from there and crosses into the next take', async ({
	page
}, testInfo) => {
	// Two long takes are uploaded, and the jumped one plays out its last seconds.
	test.slow();
	const guard = new FlowGuard(page);
	const shell = shellOf(testInfo);
	const timeline = await PlaybackTimeline.watch(page);
	await deliverAudioInPieces(page);
	const { transport } = transportOf(page);

	const marker = `${shell} ${runMarker()}`;
	const first = `Jump Ahead ${marker} first`;
	const second = `Jump Ahead ${marker} second`;
	const songs = [
		{ title: first, takeAudio: longTakeAudio(JUMP_TAKE_REPEATS) },
		{ title: second, takeAudio: longTakeAudio(LONG_TAKE_REPEATS) }
	];

	await withAlbumOfItsOwn(page, marker, songs, async (albumId) => {
		await playTheAlbum(page, albumId);
		// The phone's bar has no seek line: it is on Now Playing.
		let surface = transport;
		if (shell === 'mobile') {
			await openNowPlayingFromBar(page, shell, first);
			surface = page.getByRole('dialog', { name: first });
		}

		const seekLine = surface.getByRole('slider', { name: words['transport.seek'] });
		await jumpNearTheEnd(page, timeline, seekLine);
		if (shell === 'mobile') await page.keyboard.press('Escape');

		await expect(transport).toContainText(second, { timeout: CROSSING_TIMEOUT_MS });
		expect(timeline.stops).toEqual([]);
		expect(timeline.waits).toEqual([]);
		expect(timeline.sourceSwaps).toBe(0);
		expect(timeline.elementsPlayed).toBe(1);
	});

	guard.assertClean();
});
