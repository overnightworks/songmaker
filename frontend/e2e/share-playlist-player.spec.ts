import { expect, test as base, type Page } from './coverage-test';
import { createHash } from 'node:crypto';
import { mkdirSync } from 'node:fs';
import { LEGAL_SECTIONS } from '../src/lib/constants/legal';
import { words } from '../src/lib/words/en';
// 1354_65_A4: playlist transport proofs use the shared-player control owner.
import { control } from './share-album-fixtures';
import type { SharedPlaylistPayload } from '../src/lib/api/types';
import {
	FlowGuard,
	boundingBoxes,
	nameStartingWith,
	observePlayingAudio,
	ONLY_IN_SHELL,
	type ExpectedRefusal
} from './helpers';
import { loadedImages } from './loaded-images';
import {
	CROSSING_TIMEOUT_MS,
	deliverAudioInPieces,
	jumpNearTheEnd,
	PlaybackTimeline
} from './playback-timeline';
import {
	PLAYLIST_API,
	PLAYLIST_TITLE,
	PLAYLIST_URL,
	albumTitle,
	audioFiles,
	audioSeconds,
	coverOf,
	createRealPlaylist,
	mockPlaylist,
	playlistPayload,
	repeatedAudio,
	SEEDED_MEMBER_COPIES,
	songLyrics,
	songTitle,
	type RealPlaylist
} from './share-playlist-fixtures';

const test = base.extend<{
	guardedVisitor: { page: Page; guard: FlowGuard };
	visitor: Page;
	realPlaylist: RealPlaylist;
	expectedRefusals: ExpectedRefusal[];
}>({
	// eslint-disable-next-line no-empty-pattern -- Playwright requires destructuring even for a fixture with no dependencies
	expectedRefusals: async ({}, use) => {
		await use([]);
	},
	guardedVisitor: async ({ browser, expectedRefusals }, use, testInfo) => {
		const { viewport, isMobile, hasTouch } = testInfo.project.use;
		const context = await browser.newContext({
			storageState: undefined,
			viewport,
			isMobile,
			hasTouch,
			// Independent visitors must not share the public endpoints' rate window.
			extraHTTPHeaders: {
				'x-forwarded-for': `192.0.2.${createHash('sha256').update(testInfo.testId).digest()[0] || 1}`
			}
		});
		const page = await context.newPage();
		const guard = new FlowGuard(page, {
			refusalsExpectedOn: expectedRefusals
		});
		try {
			await use({ page, guard });
		} finally {
			try {
				guard.assertClean();
			} finally {
				await context.close();
			}
		}
	},
	visitor: async ({ guardedVisitor }, use) => {
		await use(guardedVisitor.page);
	},
	realPlaylist: async ({ page }, use) => {
		const playlist = await createRealPlaylist(page);
		try {
			await use(playlist);
		} finally {
			await playlist.cleanup();
		}
	}
});

const row = (page: Page, position: number) =>
	page.locator('.queue-row').filter({
		has: page.locator('.queue-title', { hasText: new RegExp(`^${songTitle(position)}$`) })
	});
const slider = (page: Page) =>
	page.locator('.now-playing.page').getByRole('slider', { name: words['transport.seek'] });
const bar = (page: Page) => page.locator('footer.player-bar');

async function openMock(page: Page, payload = playlistPayload(), firstTake?: Buffer) {
	await mockPlaylist(page, payload, firstTake);
	await page.goto(PLAYLIST_URL);
	await expect(page.getByRole('heading', { level: 1 })).toHaveText(PLAYLIST_TITLE);
	await page.evaluate(() => document.fonts.ready);
}

async function selected(page: Page, position: number, total = 3) {
	await expect(row(page, position)).toHaveAttribute('aria-current', 'true');
	await expect(row(page, position).locator('.queue-subtitle')).toHaveText(albumTitle(position));
	await expect(page.locator('.lyrics-heading')).toHaveText(
		words['nowPlaying.lyricsHeadingTitled']({ title: songTitle(position) })
	);
	await expect(page.locator('.np-page-lyrics')).toContainText(songLyrics(position));
	await expect(page.locator('.now-playing-line')).toHaveText(
		words['share.nowPlaying']({
			title: songTitle(position),
			position: String(position),
			total: String(total)
		})
	);
}

/** Next or Previous while the followed song may still be downloading, which the switch gives up. */
async function switchSong(
	page: Page,
	guard: FlowGuard,
	button: string,
	position: number,
	total = 3
) {
	const files = audioFiles(total);
	await guard.abandoningTakes(files, files[position - 1], async () => {
		await control(page, button).click();
		await selected(page, position, total);
	});
}

async function scroll(page: Page, edge: 'top' | 'bottom') {
	await page
		.locator('.shared-page')
		.evaluate(
			(element, edge) => element.scrollTo(0, edge === 'top' ? 0 : element.scrollHeight),
			edge
		);
}

function realCover(playlist: RealPlaylist, position: number): string {
	const cover = playlist.payload.entries[position - 1].album_cover;
	if (!cover) throw new Error(`Fixture song ${position} needs its member album cover`);
	return cover.card;
}

/** The shuffle draws from crypto.getRandomValues; zero draws make its order deterministic. */
async function pinRandomDrawsToZero(page: Page) {
	await page.evaluate(() => {
		crypto.getRandomValues = ((values: Uint32Array) =>
			values.fill(0)) as typeof crypto.getRandomValues;
	});
}

async function currentCover(page: Page, cover: string) {
	const viewport = page.viewportSize();
	if (!viewport) throw new Error('A viewport is required');
	await page.setViewportSize({ width: 390, height: 600 });
	await expect
		.poll(async () => {
			const [lyrics, songs] = await Promise.all([
				page.locator('.np-page-lyrics').boundingBox(),
				page.locator('.np-page-songs').boundingBox()
			]);
			return lyrics !== null && songs !== null && songs.y >= lyrics.y + lyrics.height;
		})
		.toBe(true);
	await scroll(page, 'bottom');
	await expect(bar(page)).toBeVisible();
	await expect(bar(page).locator('.track-cover img')).toHaveAttribute('src', cover);
	await loadedImages(bar(page).locator('.track-cover img'));
	await bar(page).getByRole('button', { name: words['share.backToPlayer'] }).first().click();
	await expect(bar(page)).toBeHidden();
	await page.setViewportSize(viewport);
}

async function screenshot(page: Page, name: string, width: number) {
	const directory = process.env.SHARE_PLAYLIST_SCREENSHOTS;
	if (!directory) return;
	mkdirSync(directory, { recursive: true });
	await page.screenshot({ path: `${directory}/playlist-${name}-${width}.png` });
}

async function startPlaying(page: Page, playlist: RealPlaylist, start: () => Promise<void>) {
	const firstSong = page.waitForResponse(
		(response) =>
			new URL(response.url()).pathname === playlist.payload.entries[0].audio_url && response.ok()
	);
	await start();
	const audio = await firstSong;
	expect(await audio.finished()).toBeNull();
	await expect.poll(async () => Number(await slider(page).inputValue())).toBeGreaterThan(0);
}

for (const height of [900, 600]) {
	test(
		`1374_rule_11 P1 at ${height}: playlist player stands ready before Play`,
		{ tag: height === 600 ? ONLY_IN_SHELL.desktop : [] },
		async ({ visitor: page }, info) => {
			if (info.project.name === 'desktop') await page.setViewportSize({ width: 1440, height });
			await openMock(page);
			await expect(page.getByRole('heading', { level: 1 })).toHaveCount(1);
			await expect(page.locator('.cover-line').first()).toHaveText(
				new RegExp(`^${words['share.playlistSubtitle'](3)}\\b`)
			);
			await expect(page.locator('.cover-art .playlist-cover-cell img')).toHaveCount(3);
			await loadedImages(page.locator('.cover-art .playlist-cover-cell img'));
			await expect(page.locator('.np-page-lyrics')).toContainText(songLyrics(1));
			for (const name of [
				words['share.shuffle'],
				words['nowPlaying.previousSong'],
				words['transport.play'],
				words['nowPlaying.nextSong']
			])
				await expect(control(page, name)).toBeVisible();
			await expect(slider(page)).toBeVisible();
			await expect(page.locator('.queue-title')).toHaveText([1, 2, 3].map(songTitle));
			await expect(page.getByRole('dialog')).toHaveCount(0);
			await expect(page.getByRole('button', { name: 'NOW PLAYING', exact: true })).toHaveCount(0);
			const boxes = await boundingBoxes(
				page.getByRole('heading', { level: 1 }),
				page.locator('.now-playing-line'),
				control(page, words['transport.play']),
				slider(page),
				page.locator('.lyrics-heading'),
				page.getByRole('heading', { name: words['share.songs'], exact: true })
			);
			const vertical = (page.viewportSize()?.width ?? 1440) <= 768 ? boxes : boxes.slice(0, 4);
			for (let i = 1; i < vertical.length; i++)
				expect(vertical[i].y).toBeGreaterThan(vertical[i - 1].y);
			if ((page.viewportSize()?.width ?? 1440) > 768) {
				expect(boxes[3].x + boxes[3].width).toBeLessThanOrEqual(boxes[4].x);
				expect(boxes[4].x + boxes[4].width).toBeLessThanOrEqual(boxes[5].x);
			}
			const [artwork] = await boundingBoxes(page.locator('.cover-art'));
			expect(artwork.width).toBeGreaterThan(100);
			expect(artwork.height).toBeCloseTo(artwork.width, 0);
			const [lyrics] = await boundingBoxes(page.locator('.np-page-lyrics'));
			if (info.project.name === 'desktop')
				expect(lyrics.y + lyrics.height).toBeLessThanOrEqual(height);
			await screenshot(
				page,
				`before-play-${page.viewportSize()?.height ?? 900}`,
				info.project.use.viewport?.width ?? 1440
			);
			await row(page, 2).click();
			await selected(page, 2);
			await expect(page.getByRole('heading', { level: 1 })).toHaveText(PLAYLIST_TITLE);
		}
	);
}

test('1374_rule_5 P2: numbered rows name their album beneath the title', async ({
	visitor: page
}) => {
	await openMock(page);
	await expect(page.locator('.queue-position')).toHaveText(['1', '2', '3']);
	await expect(page.locator('.queue-duration')).toHaveText(['2:00', '2:00', '2:00']);
	for (const position of [1, 2, 3]) {
		await expect(row(page, position)).toHaveAccessibleName(nameStartingWith(songTitle(position)));
		await expect(row(page, position).locator('.queue-subtitle')).toHaveText(albumTitle(position));
		const [title, subtitle] = await boundingBoxes(
			row(page, position).locator('.queue-title'),
			row(page, position).locator('.queue-subtitle')
		);
		expect(subtitle.y).toBeGreaterThan(title.y);
	}
});

test('P3: row play pause resume and return stay aligned', async ({ visitor: page }) => {
	await openMock(page);
	await row(page, 2).click();
	await selected(page, 2);
	await currentCover(page, coverOf(2).card);
	await row(page, 2).click();
	await expect(control(page, words['transport.play'])).toBeVisible();
	await row(page, 2).click();
	await expect(control(page, words['transport.pause'])).toBeVisible();
	await row(page, 1).click();
	await selected(page, 1);
	await currentCover(page, coverOf(1).card);
});

test('1374_rule_2 P4: previous and next follow songs and stop at endpoints', async ({
	guardedVisitor: { page, guard }
}) => {
	await observePlayingAudio(page);
	await openMock(page);
	await expect(control(page, words['nowPlaying.previousSong'])).toBeDisabled();
	await control(page, words['transport.play']).click();
	await switchSong(page, guard, words['nowPlaying.nextSong'], 2);
	await switchSong(page, guard, words['nowPlaying.nextSong'], 3);
	await expect(control(page, words['nowPlaying.nextSong'])).toBeDisabled();
	await switchSong(page, guard, words['nowPlaying.previousSong'], 2);
	await switchSong(page, guard, words['nowPlaying.previousSong'], 1);
	await expect(control(page, words['nowPlaying.previousSong'])).toBeDisabled();
});

test('1374_rule_14 P5: seek before Play stages a paused song and resumes there', async ({
	visitor: page
}) => {
	await openMock(page);
	await slider(page).fill('45');
	await expect(slider(page)).toHaveValue('45');
	await expect(control(page, words['transport.play'])).toBeVisible();
	await selected(page, 1);
	await control(page, words['transport.play']).click();
	await expect(control(page, words['transport.pause'])).toBeVisible();
	await expect.poll(async () => Number(await slider(page).inputValue())).toBeGreaterThan(45);
});

test('P6: shuffle keeps the song playing and disabling it restores the order', async ({
	visitor: page,
	realPlaylist
}) => {
	await page.goto(realPlaylist.url);
	await startPlaying(page, realPlaylist, () => control(page, words['transport.play']).click());
	await selected(page, 1);
	await currentCover(page, realCover(realPlaylist, 1));
	await pinRandomDrawsToZero(page);
	const playedAt = Number(await slider(page).inputValue());
	await control(page, words['share.shuffle']).click();
	await expect(control(page, words['share.disableShuffle'])).toHaveAttribute(
		'aria-pressed',
		'true'
	);
	await expect(page.locator('.queue-title')).not.toHaveText([1, 2, 3].map(songTitle));
	await selected(page, 1);
	for (const position of [1, 2, 3]) {
		await expect(row(page, position).locator('.queue-subtitle')).toHaveText(albumTitle(position));
	}
	await currentCover(page, realCover(realPlaylist, 1));
	await expect(control(page, words['transport.pause'])).toBeVisible();
	await expect.poll(async () => Number(await slider(page).inputValue())).toBeGreaterThan(playedAt);
	await control(page, words['share.disableShuffle']).click();
	await expect(page.locator('.queue-title')).toHaveText([1, 2, 3].map(songTitle));
	await selected(page, 1);
	await currentCover(page, realCover(realPlaylist, 1));
	await expect(control(page, words['transport.pause'])).toBeVisible();
	const resumedAt = Number(await slider(page).inputValue());
	await expect.poll(async () => Number(await slider(page).inputValue())).toBeGreaterThan(resumedAt);
});

// The play button shows a spinner (aria-busy) while a selected take loads and
// swaps to Pause once it plays, so the seek below acts on the take that plays.
async function seekToEndOfPlayingTake(page: Page) {
	await expect(control(page, words['transport.pause'])).toHaveAttribute('aria-busy', 'false');
	const maximum = Number(await slider(page).getAttribute('max'));
	await slider(page).fill((maximum - 0.4).toFixed(1));
}

async function finishAndReplay(page: Page, order = [1, 2, 3]) {
	await seekToEndOfPlayingTake(page);
	await expect(page.locator('.play-again')).toBeVisible({ timeout: 15000 });
	const step = Number(await slider(page).getAttribute('step'));
	await expect
		.poll(
			async () =>
				Number(await slider(page).getAttribute('max')) - Number(await slider(page).inputValue())
		)
		.toBeLessThan(step);
	const [line, played] = await boundingBoxes(
		page.locator('.now-playing.page .seek-line'),
		page.locator('.now-playing.page .seek-played')
	);
	expect(played.width).toBeCloseTo(line.width, 1);
	await expect(row(page, order[order.length - 1])).toHaveAttribute('aria-current', 'true');
	await page.locator('.play-again').click();
	await expect(row(page, order[0])).toHaveAttribute('aria-current', 'true');
	await expect(page.locator('.np-page-lyrics')).toContainText(songLyrics(order[0]));
	await expect(page.locator('.play-again')).toBeHidden();
	await expect(control(page, words['transport.pause'])).toBeVisible();
}

test('P7: replay starts the first entry with shuffle off and on', async ({ visitor: page }) => {
	await openMock(page);
	await row(page, 3).click();
	await expect(control(page, words['transport.pause'])).toBeVisible();
	await finishAndReplay(page);
	await row(page, 2).click();
	await selected(page, 2);
	await pinRandomDrawsToZero(page);
	await control(page, words['share.shuffle']).click();
	await expect(control(page, words['share.disableShuffle'])).toHaveAttribute(
		'aria-pressed',
		'true'
	);
	const titles = await page.locator('.queue-title').allTextContents();
	const order = titles.map((title) => {
		const position = [1, 2, 3].find((position) => songTitle(position) === title);
		if (position === undefined) throw new Error(`Unexpected queue title: ${title}`);
		return position;
	});
	expect(order[0]).toBe(2);
	for (const position of order.slice(1)) {
		await seekToEndOfPlayingTake(page);
		await expect(row(page, position)).toHaveAttribute('aria-current', 'true');
	}
	await finishAndReplay(page, order);
	await expect(page.locator('.queue-title')).toHaveText(titles);
});

test('REQ-SHARE-30 REQ-SHARE-31 P8: the real playlist crosses and jumps between member albums and serves each song its own file', async ({
	visitor: page,
	realPlaylist
}) => {
	const streamRequests: string[] = [];
	page.on('request', (request) => {
		if (new URL(request.url()).pathname.endsWith('/stream')) streamRequests.push(request.url());
	});
	await page.goto(realPlaylist.url);
	await startPlaying(page, realPlaylist, () => control(page, words['transport.play']).click());
	await selected(page, 1);
	await slider(page).fill((Number(await slider(page).getAttribute('max')) - 0.5).toFixed(1));
	await selected(page, 2);
	await currentCover(page, realCover(realPlaylist, 2));
	await row(page, 3).click();
	await selected(page, 3);
	await currentCover(page, realCover(realPlaylist, 3));
	await row(page, 1).click();
	await selected(page, 1);
	expect(streamRequests).toEqual([]);

	const firstSongAddress = realPlaylist.payload.entries[0].audio_url;
	if (!firstSongAddress) throw new Error('The real playlist names no file for its first song');
	const firstSong = await page.request.get(firstSongAddress);
	expect(firstSong.ok()).toBe(true);
	expect(await firstSong.body()).toEqual(repeatedAudio(SEEDED_MEMBER_COPIES));
});

test('REQ-SHARE-30: a playlist holding one take in its first and last place jumps between the two places and crosses through the place between', async ({
	visitor: page
}) => {
	const payload = playlistPayload();
	payload.entries[2].audio_url = payload.entries[0].audio_url;
	payload.entries[2].generation_id = payload.entries[0].generation_id;
	await openMock(page, payload);
	await control(page, words['transport.play']).click();
	await selected(page, 1);

	await row(page, 3).click();
	await selected(page, 3);
	await row(page, 1).click();
	await selected(page, 1);

	await slider(page).fill((Number(await slider(page).getAttribute('max')) - 0.5).toFixed(1));
	await selected(page, 2);
	await expect(control(page, words['transport.pause'])).toBeVisible();

	await seekToEndOfPlayingTake(page);
	await selected(page, 3);
});

test('P9: the real playlist ends without wrapping and replays song one', async ({
	visitor: page,
	realPlaylist
}) => {
	await page.goto(realPlaylist.url);
	await startPlaying(page, realPlaylist, () => control(page, words['transport.play']).click());
	await row(page, 3).click();
	await selected(page, 3);
	await finishAndReplay(page);
});

test('1374_rule_14 P10: unplayable entries are neither staged nor listed', async ({
	visitor: page
}) => {
	const payload = playlistPayload();
	payload.entries[0].audio_url = null;
	await openMock(page, payload);
	await expect(page.locator('.queue-title')).toHaveText([songTitle(2), songTitle(3)]);
	await expect(page.locator('.cover-line').first()).toHaveText(
		new RegExp(`^${words['share.playlistSubtitle'](2)}\\b`)
	);
	await expect(page.locator('.np-page-lyrics')).toContainText(songLyrics(2));
	payload.entries.forEach((entry) => {
		entry.audio_url = null;
	});
	await page.reload();
	await expect(page.getByRole('heading', { level: 1 })).toHaveText(PLAYLIST_TITLE);
	await expect(page.getByRole('status')).toHaveText(words['share.noAudio']);
	await expect(page.getByRole('button', { name: words['transport.play'] })).toBeDisabled();
	await expect(
		page.locator('.now-playing-line, .queue-row, .np-page-lyrics, .player-bar')
	).toHaveCount(0);
});

test('1354_rule_1: a jump far past the loaded part plays from there and crosses into the next song', async ({
	visitor: page
}) => {
	test.slow();
	// About ten minutes: more than the continuous deck holds ahead of the playhead.
	const longTake = repeatedAudio(200);
	const payload = playlistPayload();
	payload.entries[0].audio_duration = audioSeconds(longTake);
	const timeline = await PlaybackTimeline.watch(page);
	await deliverAudioInPieces(page);
	await openMock(page, payload, longTake);
	await control(page, words['transport.play']).click();

	await jumpNearTheEnd(page, timeline, slider(page));

	await expect(row(page, 2)).toHaveAttribute('aria-current', 'true', {
		timeout: CROSSING_TIMEOUT_MS
	});
	await selected(page, 2);
	expect(timeline.stops).toEqual([]);
	expect(timeline.waits).toEqual([]);
	expect(timeline.sourceSwaps).toBe(0);
	expect(timeline.elementsPlayed).toBe(1);
});

test('1374_rule_10 P11: missing words and failed covers recover on the next song', async ({
	visitor: page,
	expectedRefusals
}) => {
	expectedRefusals.push({ path: `${PLAYLIST_API}/album-covers/2`, statuses: [404] });
	const payload = playlistPayload();
	payload.entries[0].lyrics = null;
	payload.entries[0].album_cover = null;
	await mockPlaylist(page, payload);
	await page.route(`**${PLAYLIST_API}/album-covers/2?*`, (route) => route.fulfill({ status: 404 }));
	await page.goto(PLAYLIST_URL);
	await page.setViewportSize({ width: 390, height: 600 });
	await expect(page.locator('.lyrics-empty')).toHaveText(words['share.noLyrics']);
	await row(page, 1).click();
	await scroll(page, 'bottom');
	await expect(bar(page).locator('.track-cover')).toHaveText('J1');
	await row(page, 2).click();
	await selected(page, 2);
	await scroll(page, 'bottom');
	await expect(bar(page)).toBeVisible();
	await expect(bar(page).locator('.track-cover img')).toHaveCount(0);
	await expect(bar(page).locator('.track-cover')).toHaveText('J2');
	await row(page, 3).click();
	await selected(page, 3);
	await currentCover(page, coverOf(3).card);
});

test('1374_rule_16 P12: 24 rows remain reachable with bounded lyrics at full and short heights', async ({
	visitor: page
}) => {
	const payload = playlistPayload(24);
	payload.entries.forEach((entry) => {
		entry.whisper_cues = Array.from({ length: 300 }, (_, i) => ({
			text: `Long line ${i}`,
			start: i * 0.4,
			end: (i + 1) * 0.4
		}));
		entry.lyrics = entry.whisper_cues.map((cue) => cue.text).join('\n');
	});
	await openMock(page, payload);
	for (const height of [page.viewportSize()?.height ?? 900, 600]) {
		await page.setViewportSize({ width: page.viewportSize()?.width ?? 1440, height });
		for (const position of [24, 20]) {
			await row(page, position).scrollIntoViewIfNeeded();
			await expect(row(page, position)).toBeInViewport();
			await row(page, position).click();
			await expect(row(page, position)).toHaveAttribute('aria-current', 'true');
			await expect(control(page, words['transport.pause'])).toBeVisible();
			await expect(page.locator('.now-playing-line')).toContainText(`${position} of 24`);
			await expect(page.locator('.lyrics-line').first()).toBeVisible();
			// A Follow pressed during the smooth PageDown scroll is re-paused by its tail (#1374); wait for the scroll to end first.
			const readerScrolled = await page.locator('.lyrics').evaluateHandle((box) => ({
				ended: new Promise<void>((resolve) =>
					box.addEventListener('scrollend', () => resolve(), { once: true })
				)
			}));
			await page.locator('.lyrics').press('PageDown');
			await readerScrolled.evaluate(({ ended }) => ended);
			await readerScrolled.dispose();
			const follow = page.getByRole('button', {
				name: words['nowPlaying.lyricsFollow'],
				exact: true
			});
			await expect(follow).toBeInViewport({ ratio: 1 });
			await follow.click();
			await expect(follow).toBeHidden();
			const [lyrics] = await boundingBoxes(page.locator('.np-page-lyrics'));
			expect(lyrics.height).toBeLessThanOrEqual(height);
			if ((page.viewportSize()?.width ?? 1440) > 768) {
				await expect(control(page, words['transport.pause'])).toBeInViewport({ ratio: 1 });
				expect(lyrics.y).toBeGreaterThanOrEqual(0);
				expect(lyrics.y + lyrics.height).toBeLessThanOrEqual(height);
				await expect(bar(page)).toBeHidden();
			}
			expect(
				await page.locator('.shared-page').evaluate((root) => root.scrollWidth <= root.clientWidth)
			).toBe(true);
		}
	}
});

for (const height of [900, 600]) {
	test(
		`1374_rule_11 P13 scrolling at ${height} keeps desktop transport and phone return available`,
		{ tag: height === 600 ? ONLY_IN_SHELL.desktop : [] },
		async ({ guardedVisitor: { page, guard } }, info) => {
			if (info.project.name === 'desktop') await page.setViewportSize({ width: 1440, height });
			await observePlayingAudio(page);
			await openMock(page, playlistPayload(24));
			await control(page, words['transport.play']).click();
			await switchSong(page, guard, words['nowPlaying.nextSong'], 2, 24);
			const history = await page.evaluate(() => window.history.length);
			await scroll(page, 'bottom');
			if (info.project.name === 'desktop') {
				await expect(control(page, words['transport.pause'])).toBeInViewport({ ratio: 1 });
				await expect(bar(page)).toBeHidden();
				return;
			}
			await expect(bar(page)).toBeVisible();
			await expect(bar(page).locator('.track-cover img')).toHaveAttribute('src', coverOf(2).card);
			await loadedImages(bar(page).locator('.track-cover img'));
			await screenshot(page, 'scrolled-bar', info.project.use.viewport?.width ?? 1440);
			await bar(page).getByRole('button', { name: words['transport.pause'], exact: true }).click();
			await expect(
				bar(page).getByRole('button', { name: words['transport.play'], exact: true })
			).toBeVisible();
			await bar(page).getByRole('button', { name: words['transport.play'], exact: true }).click();
			await expect(
				bar(page).getByRole('button', { name: words['transport.pause'], exact: true })
			).toBeVisible();
			const [footer, transport] = await boundingBoxes(
				page.getByRole('link', { name: words['legal.imprint'] }),
				bar(page)
			);
			expect(footer.y + footer.height).toBeLessThanOrEqual(transport.y);
			await bar(page).getByRole('button', { name: words['share.backToPlayer'] }).first().click();
			await expect(control(page, words['transport.pause'])).toBeInViewport();
			await expect(bar(page)).toBeHidden();
			await expect(page.getByRole('dialog')).toHaveCount(0);
			expect(await page.evaluate(() => window.history.length)).toBe(history);
		}
	);
}

async function rights(page: Page, payload: SharedPlaylistPayload) {
	await expect(
		page.getByRole('button', { name: /edit|pencil|source|take|library|account/i })
	).toHaveCount(0);
	await expect(page.locator('.queue-take')).toHaveCount(0);
	await expect(
		page.getByText(new RegExp(`${words['takeMenu.goToSong']}|\\bTake\\b|\\bv\\d+\\b`))
	).toHaveCount(0);
	await expect(page.locator('.queue-title')).toHaveText(
		payload.entries.map((entry) => entry.song_title)
	);
	expect(
		await page
			.locator('.shared-page a')
			.evaluateAll((links) => links.map((link) => link.getAttribute('href')))
	).toEqual(['/', ...LEGAL_SECTIONS.map(({ href }) => href)]);
}

test('1374_rule_10 P14: uploaded cover mosaic revoke legal and signed-out rights', async ({
	visitor: page,
	realPlaylist,
	expectedRefusals
}) => {
	await realPlaylist.setUpload(true);
	await page.goto(realPlaylist.url);
	await expect(page.locator('.cover-art .playlist-cover-image')).toBeVisible();
	await loadedImages(page.locator('.cover-art .playlist-cover-image'));
	await rights(page, realPlaylist.payload);
	await startPlaying(page, realPlaylist, () => control(page, words['transport.play']).click());
	await rights(page, realPlaylist.payload);
	await realPlaylist.setUpload(false);
	await page.reload();
	await expect(page.locator('.cover-art .playlist-cover-image')).toHaveCount(0);
	await expect(page.locator('.cover-art .playlist-cover-cell img')).toHaveCount(3);
	await loadedImages(page.locator('.cover-art .playlist-cover-cell img'));
	await realPlaylist.revoke();
	expectedRefusals.push({ path: realPlaylist.api, statuses: [404] });
	await page.reload();
	await expect(
		page.getByRole('heading', { name: words['shareStatus.notFoundPlaylist'] })
	).toBeVisible();
	await expect(page.locator('.now-playing, .queue-row')).toHaveCount(0);
});
