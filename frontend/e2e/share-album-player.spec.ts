// A shared album opens as the player view with its songs (#1443, #1374
// slice 6), signed out, at the desktop and the phone width. The real seeded
// album (three three-second songs) carries the flows that need a real song
// to end; the mocked one (share-album-fixtures.ts) holds a state still and
// is long enough to scroll.

import { mkdirSync, readFileSync } from 'node:fs';
import { expect, test as base, type Locator, type Page } from './coverage-test';
import { LEGAL_SECTIONS } from '../src/lib/constants/legal';
import { words } from '../src/lib/words/en';
import {
	boundingBoxes,
	FlowGuard,
	nameStartingWith,
	observePlayingAudio,
	ONLY_IN_SHELL,
	type ExpectedRefusal
} from './helpers';
import {
	control,
	MOCK_ARTIST,
	openMockSharedAlbum,
	MOCK_ALBUM_TITLE,
	MOCK_UNPLAYABLE_TITLE,
	MOCK_URL,
	mockSharedAlbum,
	mockSongFile,
	mockSongFileNamedIn,
	mockSongFiles,
	mockSongLyrics,
	mockSongs,
	mockSongTitle
} from './share-album-fixtures';
import {
	lockScreenMoments,
	lockScreenNow,
	lockScreenPosition,
	pressOnTheLockScreen,
	watchTheLockScreen
} from './lock-screen';
import { readSeededLibrary, TAKE_FIXTURE } from './seed';

const SEEDED_SONG_TITLES = ['Opening Move', 'Second Wind', 'Closing Time'];
const SHORT_WINDOW_HEIGHT_PX = 600;
const LYRICS_BOX_MAX_PX = 300;
const LONG_LYRICS = Array.from({ length: 300 }, (_, line) => `Line ${line + 1}`).join('\n');
const PLAYER_SCROLL_ROOT = '.shared-page';

interface Visitor {
	page: Page;
	guard: FlowGuard;
	expectedRefusals: ExpectedRefusal[];
}

const test = base.extend<{ visitor: Visitor }>({
	visitor: async ({ browser }, use, testInfo) => {
		const { viewport, isMobile, hasTouch } = testInfo.project.use;
		const context = await browser.newContext({
			storageState: undefined,
			viewport,
			isMobile,
			hasTouch
		});
		const page = await context.newPage();
		const expectedRefusals: ExpectedRefusal[] = [];
		const guard = new FlowGuard(page, { refusalsExpectedOn: expectedRefusals });
		try {
			await use({ page, guard, expectedRefusals });
		} finally {
			try {
				guard.assertClean();
			} finally {
				await context.close();
			}
		}
	}
});

function songs(page: Page): Locator {
	return page.locator('.np-page-songs');
}

function songRow(page: Page, title: string): Locator {
	return songs(page).getByRole('button', { name: nameStartingWith(title) });
}

function playingRow(page: Page): Locator {
	return songs(page).locator('.queue-row[aria-current="true"]');
}

async function openMockAlbum(
	{ page, guard }: Visitor,
	albumSongs = mockSongs(3),
	artist = MOCK_ARTIST
): Promise<FlowGuard> {
	await openMockSharedAlbum(page, albumSongs, artist);
	return guard;
}

async function openSeededAlbum({ page }: Visitor): Promise<void> {
	const { albumShareUrl } = readSeededLibrary();
	await page.goto(albumShareUrl);
	await expect(page.getByRole('heading', { level: 1 })).toHaveText(readSeededLibrary().albumTitle);
}

async function seededSongFilePaths(page: Page): Promise<string[]> {
	const slug = new URL(readSeededLibrary().albumShareUrl).pathname.split('/').at(-1);
	const payload = await (await page.request.get(`/shared/${slug}`)).json();
	return payload.songs.map(
		(song: { audio_url: string }) => new URL(song.audio_url, page.url()).pathname
	);
}

async function expectNowPlayingLine(page: Page, title: string, position: number, total: number) {
	await expect(page.locator('.now-playing-line')).toHaveText(
		words['share.nowPlaying']({
			title,
			position: String(position),
			total: String(total)
		})
	);
}

async function expectLyricsOf(page: Page, title: string): Promise<void> {
	await expect(page.locator('.lyrics-heading')).toHaveText(
		words['nowPlaying.lyricsHeadingTitled']({ title })
	);
}

async function scrollPageTo(page: Page, edge: 'top' | 'bottom'): Promise<void> {
	await page
		.locator(PLAYER_SCROLL_ROOT)
		.evaluate((root, to) => root.scrollTo(0, to === 'top' ? 0 : root.scrollHeight), edge);
}

test.describe('before Play', () => {
	test(
		'1374_rule_11 landscape touch keeps cover left and Play in the first screen',
		{ tag: ONLY_IN_SHELL.mobile },
		async ({ visitor }, testInfo) => {
			const { page } = visitor;
			await page.setViewportSize({ width: 844, height: 390 });
			await openMockAlbum(visitor);
			const [cover, title, songsBox] = await boundingBoxes(
				page.locator('.cover-art'),
				page.getByRole('heading', { level: 1 }),
				songs(page)
			);
			await page.screenshot({ path: testInfo.outputPath('album-landscape-844-390.png') });
			expect(cover.x + cover.width).toBeLessThanOrEqual(title.x);
			await expect(control(page, words['transport.play'])).toBeInViewport({ ratio: 1 });
			expect(cover.x + cover.width).toBeLessThanOrEqual(songsBox.x);
		}
	);

	for (const height of [900, 600]) {
		test(
			`1374_rule_11 A1 A2 at ${height}: album keeps desktop columns and phone reading order`,
			{ tag: height === 600 ? ONLY_IN_SHELL.desktop : [] },
			async ({ visitor }, testInfo) => {
				if (testInfo.project.name === 'desktop')
					await visitor.page.setViewportSize({ width: 1440, height });
				await openMockAlbum(visitor);
				const { page } = visitor;
				const stackedTop = [
					page.getByRole('heading', { level: 1 }),
					page.locator('.cover-line').first(),
					page.locator('.now-playing-line'),
					control(page, words['transport.play']),
					page.getByRole('slider', { name: words['transport.seek'] }),
					page.locator('.lyrics-heading'),
					songs(page).getByRole('heading', { name: words['share.songs'] })
				];
				const boxes = await boundingBoxes(...stackedTop);
				const phone = (testInfo.project.use.viewport?.width ?? 0) <= 768;
				for (let index = 1; index < (phone ? boxes.length : 5); index++)
					expect(boxes[index].y).toBeGreaterThan(boxes[index - 1].y);

				const [cover, title] = await boundingBoxes(
					page.locator('.now-playing.page .cover-art'),
					stackedTop[0]
				);
				if (phone) expect(cover.y + cover.height).toBeLessThanOrEqual(title.y);
				else {
					expect(cover.y + cover.height).toBeLessThanOrEqual(title.y);
					expect(cover.x + cover.width).toBeLessThanOrEqual(boxes[5].x);
					expect(boxes[5].x + boxes[5].width).toBeLessThanOrEqual(boxes[6].x);
				}
				const [artwork] = await boundingBoxes(page.locator('.cover-art'));
				expect(artwork.width).toBeGreaterThan(100);
				expect(artwork.height).toBeCloseTo(artwork.width, 0);
				const [lyrics] = await boundingBoxes(page.locator('.np-page-lyrics'));
				if (!phone) expect(lyrics.y + lyrics.height).toBeLessThanOrEqual(height);
				await songRow(page, mockSongTitle(2)).click();
				await expectLyricsOf(page, mockSongTitle(2));
				await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(2)));
				await expect(page.getByRole('heading', { level: 1 })).toHaveText(MOCK_ALBUM_TITLE);
				const directory = process.env.SHARE_PLAYLIST_SCREENSHOTS;
				if (directory) {
					mkdirSync(directory, { recursive: true });
					await scrollPageTo(page, 'top');
					await page.screenshot({
						path: `${directory}/album-${page.viewportSize()?.width ?? 1440}-${page.viewportSize()?.height ?? 900}.png`
					});
				}
			}
		);
	}

	test('1374_rule_2 A3 A5: song 1 stands ready with its lyrics and the one h1 is the album title', async ({
		visitor
	}) => {
		await openMockAlbum(visitor);
		const { page } = visitor;

		await expectLyricsOf(page, mockSongTitle(1));
		await expect(page.locator('.np-page-lyrics')).toContainText(mockSongLyrics(1));
		await expect(page.getByRole('heading', { level: 1 })).toHaveCount(1);
		await expectNowPlayingLine(page, mockSongTitle(1), 1, 3);
	});

	test('1906_P1: the album page says KI-generiert, wholly in view', async ({ visitor }) => {
		await openMockAlbum(visitor);
		const { page } = visitor;

		const notice = page.getByText(words['aiNotice.generated'], { exact: true });
		await expect(notice).toHaveAttribute('lang', 'de');
		await expect(notice).toBeInViewport({ ratio: 1 });
	});

	test(
		'1906_P3: at 390 the notice wraps onto its own line below a long name, whole',
		{ tag: ONLY_IN_SHELL.mobile },
		async ({ visitor }) => {
			const longName = Array(12).fill('A very long artist and album name').join(' ');
			await openMockAlbum(visitor, mockSongs(3), longName);
			const { page } = visitor;
			const notice = page.getByText(words['aiNotice.generated'], { exact: true });
			const nameText = page.getByText(words['share.albumSubtitle']({ artist: longName }), {
				exact: true
			});
			const nameRows = await nameText.evaluate((text) => {
				const range = document.createRange();
				range.selectNodeContents(text);
				return Array.from(range.getClientRects(), (rect) => rect.bottom);
			});
			const noticeBox = (await boundingBoxes(notice))[0];
			expect(nameRows.length).toBeGreaterThan(1);
			expect(noticeBox.y).toBeGreaterThanOrEqual(Math.max(...nameRows) - 1);
			expect(await notice.evaluate((badge) => badge.scrollWidth <= badge.clientWidth)).toBe(true);
		}
	);

	test('1374_rule_2 A4: Previous song is disabled and Next song enabled', async ({ visitor }) => {
		await openMockAlbum(visitor);

		await expect(control(visitor.page, words['nowPlaying.previousSong'])).toBeDisabled();
		await expect(control(visitor.page, words['nowPlaying.nextSong'])).toBeEnabled();
	});
});

test('1374_rule_2 A6: song 1 without lyrics shows No lyrics before Play', async ({ visitor }) => {
	const tracks = mockSongs(2);
	tracks[0].lyrics = null;
	await openMockAlbum(visitor, tracks);
	await expect(visitor.page.locator('.lyrics-empty')).toHaveText(words['share.noLyrics']);
	await expectLyricsOf(visitor.page, mockSongTitle(1));
});

test('1374_rule_5 B5: an unplayable first song is neither listed nor staged', async ({
	visitor
}) => {
	await openMockAlbum(visitor, [
		{ title: MOCK_UNPLAYABLE_TITLE, lyrics: 'Hidden words', playable: false },
		...mockSongs(2)
	]);
	const { page } = visitor;
	await expect(page.getByText(MOCK_UNPLAYABLE_TITLE)).toHaveCount(0);
	await expect(page.getByText('Hidden words')).toHaveCount(0);
	await expect(songs(page).locator('.queue-title')).toHaveText([
		mockSongTitle(1),
		mockSongTitle(2)
	]);
	await expectNowPlayingLine(page, mockSongTitle(1), 1, 2);
	await expectLyricsOf(page, mockSongTitle(1));
	await control(page, words['transport.play']).click();
	await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(1)));
});

test('1374_rule_2 B6: no playable song shows the unplayable player page', async ({ visitor }) => {
	await openMockAlbum(visitor, [
		{ title: MOCK_UNPLAYABLE_TITLE, lyrics: 'Hidden words', playable: false }
	]);
	await expect(visitor.page.getByRole('status')).toHaveText(words['share.noAudio']);
	await expect(visitor.page.getByRole('button', { name: words['transport.play'] })).toBeDisabled();
	await expect(
		visitor.page.locator('.now-playing-line, .np-page-lyrics, .np-page-songs, .player-bar')
	).toHaveCount(0);
	await expect(visitor.page.getByText(MOCK_UNPLAYABLE_TITLE)).toHaveCount(0);
});

test('1374_rule_14 C3: seeking before the first Play readies song 1 paused', async ({
	visitor
}) => {
	await openMockAlbum(visitor);
	const { page } = visitor;
	const slider = page.getByRole('slider', { name: words['transport.seek'] });
	await slider.fill('45');
	await expect(slider).toHaveValue('45');
	await expect(control(page, words['transport.play'])).toBeVisible();
	await expect(control(page, words['transport.pause'])).toHaveCount(0);
	await expectNowPlayingLine(page, mockSongTitle(1), 1, 3);
	await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(1)));
});

test('1374_rule_2 endpoint controls: Next is disabled on the last song and Previous on the first', async ({
	visitor
}) => {
	await openMockAlbum(visitor, mockSongs(2));
	const { page } = visitor;
	await expect(control(page, words['nowPlaying.previousSong'])).toBeDisabled();
	await control(page, words['nowPlaying.nextSong']).click();
	await expect(control(page, words['nowPlaying.nextSong'])).toBeDisabled();
	await expect(control(page, words['nowPlaying.previousSong'])).toBeEnabled();
	await control(page, words['nowPlaying.previousSong']).click();
	await expect(control(page, words['nowPlaying.previousSong'])).toBeDisabled();
});

test.describe('songs', () => {
	test('1374_rule_5 B1: rows are numbered 1..N and carry their lengths', async ({ visitor }) => {
		await openMockAlbum(visitor, mockSongs(5));
		const rows = songs(visitor.page).locator('.queue-row');

		await expect(rows).toHaveCount(5);
		await expect(rows.locator('.queue-duration')).toHaveText(Array(5).fill('2:00'));
		await expect(rows.locator('.queue-position')).toHaveText(['1', '2', '3', '4', '5']);
	});

	test('1374_rule_5 B2 B3 B4: a tap on a row plays it, on the playing row pauses it, on row 1 restarts it', async ({
		visitor
	}) => {
		await openMockAlbum(visitor);
		const { page } = visitor;

		await songRow(page, mockSongTitle(2)).click();
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(2)));
		await expectLyricsOf(page, mockSongTitle(2));
		await expectNowPlayingLine(page, mockSongTitle(2), 2, 3);
		await expect(control(page, words['transport.pause'])).toBeVisible();

		await playingRow(page).click();
		await expect(control(page, words['transport.play'])).toBeVisible();

		await songRow(page, mockSongTitle(1)).click();
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(1)));
		await expect(control(page, words['transport.pause'])).toBeVisible();
		await expectNowPlayingLine(page, mockSongTitle(1), 1, 3);
	});

	test('1374_rule_5 B7: the playing row is marked violet', async ({ visitor }) => {
		await openMockAlbum(visitor);
		const { page } = visitor;
		const violet = await page.evaluate(() => {
			const probe = document.createElement('span');
			probe.style.color = 'var(--accent)';
			document.body.append(probe);
			const color = getComputedStyle(probe).color;
			probe.remove();
			return color;
		});

		await songRow(page, mockSongTitle(2)).click();

		await expect(playingRow(page)).toHaveCSS('border-left-color', violet);
	});
});

test.describe('controls', () => {
	test('1374_rule_2 C1: Next song and Previous song change the song and its lyrics', async ({
		visitor
	}) => {
		const { page } = visitor;
		await observePlayingAudio(page);
		await openMockAlbum(visitor);
		await control(page, words['transport.play']).click();

		const files = mockSongFiles(3);
		await visitor.guard.abandoningTakes(files, mockSongFile(2), async () => {
			await control(page, words['nowPlaying.nextSong']).click();
			await expectLyricsOf(page, mockSongTitle(2));
			await expectNowPlayingLine(page, mockSongTitle(2), 2, 3);
		});
		await visitor.guard.abandoningTakes(files, mockSongFile(1), async () => {
			await control(page, words['nowPlaying.previousSong']).click();
			await expectLyricsOf(page, mockSongTitle(1));
			await expectNowPlayingLine(page, mockSongTitle(1), 1, 3);
		});
	});

	test('1374_rule_2 C2: shuffle keeps the playing song and the mark follows it', async ({
		visitor
	}) => {
		await openMockAlbum(visitor, mockSongs(8));
		const { page } = visitor;
		await songRow(page, mockSongTitle(3)).click();

		await control(page, words['share.shuffle']).click();

		await expect(control(page, words['share.disableShuffle'])).toHaveAttribute(
			'aria-pressed',
			'true'
		);
		await expectLyricsOf(page, mockSongTitle(3));
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(3)));
	});
});

test.describe('the lock screen', () => {
	const SEEK_TARGET_SECONDS = 60;

	async function pauseThenPlayThenSeek(page: Page, title: string) {
		await pressOnTheLockScreen(page, 'pause');
		await expect.poll(() => lockScreenNow(page)).toEqual({ title, state: 'paused' });
		await expect(control(page, words['transport.play'])).toBeVisible();
		await pressOnTheLockScreen(page, 'play');
		await expect.poll(() => lockScreenNow(page)).toEqual({ title, state: 'playing' });
		await pressOnTheLockScreen(page, 'seekto', SEEK_TARGET_SECONDS);
		await expect
			.poll(async () => (await lockScreenPosition(page))?.position ?? 0)
			.toBeGreaterThanOrEqual(SEEK_TARGET_SECONDS);
	}

	test('REQ-SHARE-29: shows the playing song, its state and its position, and acts on play, pause, seek, Next and Previous, song by song', async ({
		visitor
	}) => {
		const { page } = visitor;
		await watchTheLockScreen(page);
		await observePlayingAudio(page);
		await openMockAlbum(visitor);

		await control(page, words['transport.play']).click();
		await expect
			.poll(() => lockScreenNow(page))
			.toEqual({ title: mockSongTitle(1), state: 'playing' });
		await expect
			.poll(async () => (await lockScreenPosition(page))?.duration ?? 0)
			.toBeGreaterThan(0);
		const firstPosition = (await lockScreenPosition(page))?.position ?? 0;
		await expect
			.poll(async () => (await lockScreenPosition(page))?.position ?? 0)
			.toBeGreaterThan(firstPosition);

		await pauseThenPlayThenSeek(page, mockSongTitle(1));

		const files = mockSongFiles(3);
		await visitor.guard.abandoningTakes(files, mockSongFile(2), async () => {
			await pressOnTheLockScreen(page, 'nexttrack');
			await expect.poll(async () => (await lockScreenNow(page))?.title).toBe(mockSongTitle(2));
			await expectNowPlayingLine(page, mockSongTitle(2), 2, 3);
		});
		await visitor.guard.abandoningTakes(files, mockSongFile(1), async () => {
			await pressOnTheLockScreen(page, 'previoustrack');
			await expect.poll(async () => (await lockScreenNow(page))?.title).toBe(mockSongTitle(1));
			await expectNowPlayingLine(page, mockSongTitle(1), 1, 3);
		});
	});

	test('REQ-SHARE-29: with shuffle on, Next and Previous land on the neighbouring rows of the shown list, and pause, play and seek act', async ({
		visitor
	}) => {
		const { page } = visitor;
		await watchTheLockScreen(page);
		await observePlayingAudio(page);
		await openMockAlbum(visitor, mockSongs(6));
		await songRow(page, mockSongTitle(3)).click();
		await control(page, words['share.shuffle']).click();
		await expect(control(page, words['share.disableShuffle'])).toHaveAttribute(
			'aria-pressed',
			'true'
		);
		const rows = songs(page).locator('.queue-row');
		const playingPlace = await rows.evaluateAll((all) =>
			all.findIndex((row) => row.getAttribute('aria-current') === 'true')
		);

		const files = mockSongFiles(6);
		const shownNext = rows.nth(playingPlace + 1);
		const nextFile = mockSongFileNamedIn((await shownNext.textContent()) ?? '', files.length);
		await visitor.guard.abandoningTakes(files, nextFile, async () => {
			await pressOnTheLockScreen(page, 'nexttrack');
			await expect(shownNext).toHaveAttribute('aria-current', 'true');
		});
		const onLockScreen = (await lockScreenNow(page))?.title ?? '';
		await expect(shownNext).toHaveAccessibleName(nameStartingWith(onLockScreen));

		await visitor.guard.abandoningTakes(files, mockSongFile(3), async () => {
			await pressOnTheLockScreen(page, 'previoustrack');
			await expect(rows.nth(playingPlace)).toHaveAttribute('aria-current', 'true');
		});
		const afterPrevious = (await lockScreenNow(page))?.title ?? '';
		await expect(rows.nth(playingPlace)).toHaveAccessibleName(nameStartingWith(afterPrevious));

		await pauseThenPlayThenSeek(page, afterPrevious);
	});

	test('REQ-SHARE-29: on the real album, Next and Previous from a paused lock screen name the songs beside the one it paused on', async ({
		visitor
	}) => {
		const { page } = visitor;
		await watchTheLockScreen(page);
		await observePlayingAudio(page);
		await openSeededAlbum(visitor);
		const lastPlace = SEEDED_SONG_TITLES.length - 1;

		await control(page, words['transport.play']).click();
		await expect.poll(async () => (await lockScreenNow(page))?.state).toBe('playing');
		await pressOnTheLockScreen(page, 'pause');
		await expect.poll(async () => (await lockScreenNow(page))?.state).toBe('paused');
		const place = SEEDED_SONG_TITLES.indexOf((await lockScreenNow(page))?.title ?? '');
		expect(place).toBeGreaterThanOrEqual(0);
		expect(place).toBeLessThan(lastPlace);
		const titlesShownSince = async (since: number) =>
			(await lockScreenMoments(page)).slice(since).map((moment) => moment.title);

		const files = await seededSongFilePaths(page);
		await visitor.guard.abandoningTakes(files, files[place], async () => {
			const beforeNext = (await lockScreenMoments(page)).length;
			await pressOnTheLockScreen(page, 'nexttrack');
			await expect
				.poll(() => titlesShownSince(beforeNext))
				.toContain(SEEDED_SONG_TITLES[place + 1]);
			const beforePrevious = (await lockScreenMoments(page)).length;
			await pressOnTheLockScreen(page, 'previoustrack');
			await expect
				.poll(() => titlesShownSince(beforePrevious))
				.toContain(SEEDED_SONG_TITLES[place]);
			await pressOnTheLockScreen(page, 'play');
			await expect.poll(async () => (await lockScreenNow(page))?.state).toBe('playing');
		});
	});
});

test.describe('one engine', () => {
	const NEAR_THE_END_SECONDS = 0.5;

	const seekSlider = (page: Page) =>
		page.locator('.now-playing.page').getByRole('slider', { name: words['transport.seek'] });

	// The deck downloads takes with fetch and the one element loads them itself, so only the path
	// tells a request for a song file or a stream from any other.
	const SHARE_AUDIO_PATH = /^\/shared\/.+\/(audio|stream)(\/|$)/;

	interface MediaEvents {
		elements: number;
		events: string[];
	}

	function audioRequestsOf(page: Page): URL[] {
		const requests: URL[] = [];
		page.on('request', (request) => {
			const url = new URL(request.url());
			if (SHARE_AUDIO_PATH.test(url.pathname)) requests.push(url);
		});
		return requests;
	}

	async function recordMediaEvents(page: Page): Promise<void> {
		// The player's elements are detached from the page, out of reach of a document listener,
		// so each element that plays reports its own events from its first play on.
		await page.addInitScript(() => {
			const record: MediaEvents = { elements: 0, events: [] };
			const seen = new Map<HTMLMediaElement, number>();
			(window as unknown as { mediaEvents: MediaEvents }).mediaEvents = record;
			const play = HTMLMediaElement.prototype.play;
			HTMLMediaElement.prototype.play = function () {
				if (!seen.has(this)) {
					const element = seen.size;
					seen.set(this, element);
					record.elements = seen.size;
					for (const type of ['playing', 'pause', 'ended', 'emptied'])
						this.addEventListener(type, () => record.events.push(`${type}:${element}`));
				}
				return play.call(this);
			};
		});
	}

	function mediaEvents(page: Page): Promise<MediaEvents> {
		return page.evaluate(() => (window as unknown as { mediaEvents: MediaEvents }).mediaEvents);
	}

	// A seek before the song has data is dropped, so a cell that seeks or counts what a song asked
	// for first waits until the slider has moved: the sound is then really playing.
	async function expectSoundPlaying(page: Page): Promise<void> {
		const slider = seekSlider(page);
		await expect.poll(async () => Number(await slider.inputValue())).toBeGreaterThan(0);
	}

	async function seekToTheEnd(page: Page): Promise<void> {
		const slider = seekSlider(page);
		await slider.fill((Number(await slider.getAttribute('max')) - NEAR_THE_END_SECONDS).toFixed(1));
	}

	test('REQ-SHARE-30: a shared album plays from one song into the next on one element that never pauses or ends, and asks for no stream', async ({
		visitor
	}) => {
		const { page } = visitor;
		const requests = audioRequestsOf(page);
		await recordMediaEvents(page);
		await openSeededAlbum(visitor);
		const songFilePaths = await seededSongFilePaths(page);

		await control(page, words['transport.play']).click();
		await expectNowPlayingLine(page, SEEDED_SONG_TITLES[1], 2, 3);
		await expect(control(page, words['transport.pause'])).toBeVisible();

		const { elements, events } = await mediaEvents(page);
		expect({
			elements,
			leftTheElement: events.filter((event) => !event.startsWith('playing:')),
			requestsOutsideTheSongFiles: requests.filter((url) => !songFilePaths.includes(url.pathname))
		}).toEqual({ elements: 1, leftTheElement: [], requestsOutsideTheSongFiles: [] });
		expect(requests.length).toBeGreaterThan(0);
	});

	test('REQ-SHARE-30: without MediaSource it plays the next song by itself and asks for no later song file while one plays', async ({
		visitor
	}) => {
		const { page } = visitor;
		await page.addInitScript(() => Reflect.deleteProperty(window, 'MediaSource'));
		const requests = audioRequestsOf(page);
		await openSeededAlbum(visitor);

		await control(page, words['transport.play']).click();
		await expect(control(page, words['transport.pause'])).toBeVisible();
		await expectNowPlayingLine(page, SEEDED_SONG_TITLES[0], 1, 3);
		await expectSoundPlaying(page);
		const whileTheFirstPlays = requests.length;

		await expectNowPlayingLine(page, SEEDED_SONG_TITLES[1], 2, 3);

		expect(new Set(requests.slice(0, whileTheFirstPlays).map((url) => url.pathname)).size).toBe(1);
	});

	test('REQ-SHARE-30: with shuffle on, the playing song plays on and the next song follows the shown order', async ({
		visitor
	}) => {
		const { page } = visitor;
		const requests = audioRequestsOf(page);
		await openMockAlbum(visitor, mockSongs(6));
		await songRow(page, mockSongTitle(3)).click();
		await expect(control(page, words['transport.pause'])).toBeVisible();
		await expectSoundPlaying(page);
		const slider = seekSlider(page);
		const playingFile = '/shared/mock-album/audio/3';
		const askedBefore = requests.filter((url) => url.pathname === playingFile).length;
		const heardAt = Number(await slider.inputValue());

		await control(page, words['share.shuffle']).click();
		await expect(control(page, words['share.disableShuffle'])).toHaveAttribute(
			'aria-pressed',
			'true'
		);

		await expect.poll(async () => Number(await slider.inputValue())).toBeGreaterThan(heardAt);
		expect(requests.filter((url) => url.pathname === playingFile)).toHaveLength(askedBefore);
		const rows = songs(page).locator('.queue-row');
		const playingPlace = await rows.evaluateAll((all) =>
			all.findIndex((row) => row.getAttribute('aria-current') === 'true')
		);
		await seekToTheEnd(page);
		await expect(rows.nth((playingPlace + 1) % 6)).toHaveAttribute('aria-current', 'true');
	});

	test('REQ-SHARE-30: when the second song file answers 429 once, the song is neither skipped nor named but plays', async ({
		visitor
	}) => {
		const { page, expectedRefusals } = visitor;
		expectedRefusals.push({ path: '/shared/mock-album/audio/2', statuses: [429] });
		let answered = false;
		await openMockAlbum(visitor);
		await page.route('**/shared/mock-album/audio/2', (route) => {
			if (answered) return route.fallback();
			answered = true;
			return route.fulfill({ status: 429, json: { detail: 'Try again later' } });
		});
		await control(page, words['transport.play']).click();
		await expect(control(page, words['transport.pause'])).toBeVisible();
		await expectSoundPlaying(page);

		await seekToTheEnd(page);

		await expectNowPlayingLine(page, mockSongTitle(2), 2, 3);
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(2)));
		await expect(control(page, words['transport.pause'])).toBeVisible();
		const slider = seekSlider(page);
		const heardAt = Number(await slider.inputValue());
		await expect.poll(async () => Number(await slider.inputValue())).toBeGreaterThan(heardAt);
		expect(answered).toBe(true);
	});

	test("REQ-SHARE-31: a shared album's song is the seeded take's own file", async ({ visitor }) => {
		const { page } = visitor;
		await openSeededAlbum(visitor);
		const [firstSongFilePath] = await seededSongFilePaths(page);

		const song = await page.request.get(firstSongFilePath);

		expect(song.ok()).toBe(true);
		expect(await song.body()).toEqual(readFileSync(TAKE_FIXTURE));
	});
});

test.describe('the end', () => {
	test('1374_rule_7 D1 D2: the last song ends on Play again with the slider full, and Play again starts song 1', async ({
		visitor
	}) => {
		await openSeededAlbum(visitor);
		const { page } = visitor;
		const lastSong = SEEDED_SONG_TITLES.at(-1) ?? '';

		await songRow(page, lastSong).click();
		const playAgain = control(page, words['nowPlaying.playAgain']);
		await expect(playAgain).toBeVisible();
		const slider = page.getByRole('slider', { name: words['transport.seek'] });
		await expect
			.poll(
				async () => Number(await slider.inputValue()) / Number(await slider.getAttribute('max'))
			)
			.toBeGreaterThan(0.95);

		await playAgain.click();
		await expectNowPlayingLine(page, SEEDED_SONG_TITLES[0], 1, SEEDED_SONG_TITLES.length);
		await expect(playAgain).toBeHidden();
	});
});

test.describe('a long album', () => {
	test('1374_rule_14 E1 E2 E4: the 24th song is reachable by scrolling and plays, and song 20 plays while another plays', async ({
		visitor
	}) => {
		await openMockAlbum(visitor, mockSongs(24));
		const { page } = visitor;

		const lastRow = songRow(page, mockSongTitle(24));
		await lastRow.scrollIntoViewIfNeeded();
		await expect(lastRow).toBeInViewport();
		await lastRow.click();
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(24)));
		await expectNowPlayingLine(page, mockSongTitle(24), 24, 24);

		await songRow(page, mockSongTitle(20)).click();
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(20)));
		await expect(control(page, words['transport.pause'])).toBeVisible();
	});

	test('1374_rule_14 E3: long lyrics stay in a bounded box and Songs stays reachable', async ({
		visitor
	}, testInfo) => {
		const albumSongs = mockSongs(3);
		albumSongs[0].lyrics = LONG_LYRICS;
		await openMockAlbum(visitor, albumSongs);
		const { page } = visitor;

		const [lyricsBox] = await boundingBoxes(page.locator('.np-page-lyrics'));
		expect(lyricsBox.height).toBeLessThanOrEqual(
			testInfo.project.name === 'mobile'
				? LYRICS_BOX_MAX_PX
				: (page.viewportSize()?.height ?? LYRICS_BOX_MAX_PX)
		);
		const lastRow = songRow(page, mockSongTitle(3));
		await lastRow.scrollIntoViewIfNeeded();
		await expect(lastRow).toBeInViewport();
	});

	for (const height of [900, 600]) {
		test(
			`1374_rule_11 E5 D3 scrolling at ${height} keeps desktop transport and phone return available`,
			{ tag: height === 600 ? ONLY_IN_SHELL.desktop : [] },
			async ({ visitor }, testInfo) => {
				if (testInfo.project.name === 'desktop')
					await visitor.page.setViewportSize({ width: 1440, height });
				const { page, guard } = visitor;
				await observePlayingAudio(page);
				await openMockAlbum(visitor, mockSongs(40));
				const bar = page.locator('footer.player-bar');
				await control(page, words['transport.play']).click();
				await guard.abandoningTakes(mockSongFiles(40), mockSongFile(2), async () => {
					await control(page, words['nowPlaying.nextSong']).click();
					await expectNowPlayingLine(page, mockSongTitle(2), 2, 40);
				});

				const [transportBox] = await boundingBoxes(control(page, words['transport.pause']));
				const history = await page.evaluate(() => window.history.length);
				await scrollPageTo(page, 'bottom');
				if (testInfo.project.name === 'desktop') {
					await expect
						.poll(() => page.locator(PLAYER_SCROLL_ROOT).evaluate((root) => root.scrollTop))
						.toBeGreaterThan(transportBox.y + transportBox.height);
					await expect(control(page, words['transport.pause'])).toBeInViewport({ ratio: 1 });
					await expect(bar).toBeHidden();
					return;
				}
				await expect(bar).toBeVisible();
				await page.screenshot({ path: testInfo.outputPath('album-scroll-bar.png') });
				const [barBox, footerBox] = await boundingBoxes(
					bar,
					page.getByRole('link', { name: words['legal.imprint'] })
				);
				expect(footerBox.y + footerBox.height).toBeLessThanOrEqual(barBox.y);

				await bar.getByRole('button', { name: words['share.backToPlayer'] }).first().click();
				await expect(control(page, words['transport.pause'])).toBeInViewport();
				await expect(bar).toBeHidden();
				expect(await page.evaluate(() => window.history.length)).toBe(history);
			}
		);
	}
});

test.describe('rights and neighbours', () => {
	test('1374_rule_2 F1: the signed-out album carries no edit, source, take or unplayable song', async ({
		visitor
	}) => {
		const albumSongs = [
			...mockSongs(2),
			{ title: MOCK_UNPLAYABLE_TITLE, lyrics: null, playable: false }
		];
		await openMockAlbum(visitor, albumSongs);
		const { page } = visitor;

		await expect(page.getByRole('button', { name: /edit|pencil/i })).toHaveCount(0);
		await expect(page.getByText(words['takeMenu.goToSong'])).toHaveCount(0);
		await expect(page.locator('.queue-take')).toHaveCount(0);
		await expect(page.getByText(/\bTake\b|\bv\d+\b/)).toHaveCount(0);
		await expect(page.getByText(MOCK_UNPLAYABLE_TITLE)).toHaveCount(0);
		await expect(songs(page).locator('.queue-row')).toHaveCount(2);
		const hrefs = await page
			.locator(`${PLAYER_SCROLL_ROOT} a`)
			.evaluateAll((links) => links.map((link) => link.getAttribute('href')));
		expect(hrefs).toEqual(['/', ...LEGAL_SECTIONS.map(({ href }) => href)]);
	});

	test('1374_rule_2 F2: an unshared address still shows its status line', async ({ browser }) => {
		const context = await browser.newContext({ storageState: undefined });
		const page = await context.newPage();
		const guard = new FlowGuard(page, {
			refusalsExpectedOn: [{ path: '/shared/no-such-share-1443', statuses: [404] }]
		});

		try {
			await page.goto(`${new URL(MOCK_URL).origin}/share/no-such-share-1443`);
			await expect(page.getByRole('heading', { level: 1 })).toHaveText(/not found/i);
		} finally {
			try {
				guard.assertClean();
			} finally {
				await context.close();
			}
		}
	});
});

test.describe('short windows', () => {
	test('1374_rule_5 G: Songs is reachable in a window 600 px high', async ({
		visitor
	}, testInfo) => {
		await visitor.page.setViewportSize({
			width: testInfo.project.use.viewport?.width ?? 0,
			height: SHORT_WINDOW_HEIGHT_PX
		});
		await openMockAlbum(visitor, mockSongs(6));
		const { page } = visitor;

		const lastRow = songRow(page, mockSongTitle(6));
		await lastRow.scrollIntoViewIfNeeded();
		await expect(lastRow).toBeInViewport();
		await lastRow.click();
		await expect(playingRow(page)).toHaveAccessibleName(nameStartingWith(mockSongTitle(6)));
	});
});

test('1374_rule_16 F6: a shared song scrolled past its transport has no bar or bar padding', async ({
	visitor
}) => {
	const { page } = visitor;
	await mockSharedAlbum(page, mockSongs(1));
	await page.route('**/shared/song/mock-song', (route) =>
		route.fulfill({
			json: {
				title: mockSongTitle(1),
				artist: 'Mock Artist',
				album_title: MOCK_ALBUM_TITLE,
				album_cover: null,
				audio_url: '/shared/mock-album/audio/1',
				audio_duration: 120,
				lyrics: LONG_LYRICS,
				whisper_cues: null
			}
		})
	);
	await page.goto(`${new URL(MOCK_URL).origin}/share/song/mock-song`);
	await control(page, words['transport.play']).click();
	await expect(control(page, words['transport.pause'])).toBeVisible();
	// The single-song player shrinks to fit; a very short window lets the legal footer
	// scroll its transport completely away without changing the page's content or CSS.
	await page.setViewportSize({ width: page.viewportSize()?.width ?? 1440, height: 80 });
	await scrollPageTo(page, 'bottom');
	await expect(page.locator('.now-playing.page .transport')).not.toBeInViewport();
	await expect(page.locator('footer.player-bar')).toHaveCount(0);
	await expect(page.locator('.shared-page')).not.toHaveClass(/bar-room/);
});
