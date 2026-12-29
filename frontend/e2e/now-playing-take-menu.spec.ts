// Every take has one menu: Open version (Go to song for an imported take), Repaint, Cover, Use seed, Re-score, Add to… and Share, plus Delete in the editor; Now Playing carries it in its title row. Re-score is disabled while the take re-scores; the Scores carry no control and no Rating; the frame has no Go to song button, so nothing in the docked panel covers another control.
//
// Both shells walk the menu in Now Playing and in the editor; the desktop also walks the docked panel. The phone cases cover the pending word leading the score chips and the subtitle's album name beside the version and the take.

import { expect, test, type Locator, type Page } from './coverage-test';
import {
	FlowGuard,
	type FlowGuardOptions,
	MOBILE_VIEWPORT,
	ONLY_IN_SHELL,
	sameOriginHeaders,
	shellOf,
	workspace
} from './helpers';
import { showTab } from './foldedSong';
import { openNowPlayingFromBar, playOpenAlbum, scoreTheTakes } from './play-album';
import { archiveOwnedAlbum, seedSongPhoneSong, seedTakeStripSong } from './seed';
import { words } from '../src/lib/words/en';
import { takeMenuRows } from './take-menu-rows';

const TAKE_SEED = 4127730;
const SCORE_ROUTE = /\/api\/generations\/[^/]+\/score$/;

let guard: FlowGuard;
let albumId: string;
let songTitle: string;
let songId: string;

async function createAlbum(page: Page, title = `E2E Take menu ${Date.now()}`): Promise<string> {
	const album = await page.request.post('/api/albums', {
		headers: await sameOriginHeaders(page),
		data: { title, artist: '' }
	});
	expect(album.ok()).toBe(true);
	return ((await album.json()) as { id: string }).id;
}

test.beforeEach(async ({ page }) => {
	albumId = await createAlbum(page);
	// Long enough to wrap onto a second line on a phone and onto several in the dock.
	songTitle = `Wrapping take menu song ${Date.now()}`;
	songId = await seedSongPhoneSong(albumId, songTitle, 1, 2, TAKE_SEED);
});

test.afterEach(async ({ page }) => {
	await page.unrouteAll({ behavior: 'ignoreErrors' });
	await archiveOwnedAlbum(page.request, albumId);
	guard.assertClean();
});

async function openNowPlaying(
	page: Page,
	shell: 'desktop' | 'mobile',
	options?: FlowGuardOptions
): Promise<Locator> {
	guard = new FlowGuard(page, options);
	await page.goto(`/album/${albumId}`);
	await playOpenAlbum(page);
	await openNowPlayingFromBar(page, shell, songTitle);
	const sheetBackdrop = page.locator('.bottom-sheet-backdrop');
	// A song of several takes can open the phone's sheet over the title row.
	if (await sheetBackdrop.isVisible()) await sheetBackdrop.click();
	return page.locator('.now-playing');
}

function menuOf(page: Page): Locator {
	return page.getByRole('dialog', { name: words['takeMenu.label'], exact: true });
}

/** The words of an open menu's rows, hints (the seed, on or off) cut off. */
async function rowWords(menu: Locator): Promise<string[]> {
	const rows = await menu.getByRole('button').allTextContents();
	const known = [
		words['takeMenu.recipe'],
		words['takeMenu.openVersion'],
		words['takeMenu.goToSong'],
		words['takeMenu.repaint'],
		words['takeMenu.cover'],
		words['takeMenu.useSeed'],
		words['takeMenu.rescore'],
		words['takeMenu.addTo'],
		words['takeMenu.share'],
		words['takeMenu.delete']
	];
	return rows.map((row) => known.find((word) => row.trim().startsWith(word)) ?? row.trim());
}

const MENU_ROWS = takeMenuRows(true);

/** Whether a click at the element's centre reaches it, with nothing laid over it. */
async function isOnTop(element: Locator): Promise<boolean> {
	return element.evaluate((own) => {
		const box = own.getBoundingClientRect();
		const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2);
		return hit !== null && (own === hit || own.contains(hit));
	});
}

test("Now Playing's title row carries the take menu, with no pencil beside it", async ({
	page
}, testInfo) => {
	const surface = await openNowPlaying(page, shellOf(testInfo));
	const titleRow = surface.locator('.title-line');

	await titleRow.getByRole('button', { name: words['takeMenu.label'], exact: true }).click();

	expect(await rowWords(menuOf(page))).toEqual(MENU_ROWS);
	await page.keyboard.press('Escape');
	await expect(menuOf(page)).toHaveCount(0);
	await expect(titleRow.getByRole('button')).toHaveCount(1);
});

test('the editor take row carries the same rows with Delete last', async ({ page }) => {
	guard = new FlowGuard(page);
	await page.goto(`/album/${albumId}`);
	await workspace(page)
		.getByRole('button', { name: words['songRow.openInEditor']({ title: songTitle }) })
		.click();
	await showTab(page, words['songTabs.takes']);

	await workspace(page)
		.locator('.take-row')
		.first()
		.getByRole('button', { name: words['takeMenu.label'], exact: true })
		.click();

	expect(await rowWords(menuOf(page))).toEqual([...MENU_ROWS, words['takeMenu.delete']]);
});

/** Holds the take's re-score request out until the returned function answers it. */
async function holdRescore(page: Page): Promise<() => void> {
	let answer: () => void = () => undefined;
	const answered = new Promise<void>((resolve) => (answer = resolve));
	await page.route(SCORE_ROUTE, async (route) => {
		await answered;
		await route.fulfill({ status: 409, json: { detail: 'No scoring in this test' } });
	});
	return answer;
}

const RESCORE_REFUSED: FlowGuardOptions = {
	refusalsExpectedOn: [{ statuses: [409], path: '/api/generations/' }]
};

async function rescoreFromMenu(page: Page, surface: Locator): Promise<Locator> {
	const menuTrigger = surface
		.locator('.title-line')
		.getByRole('button', { name: words['takeMenu.label'], exact: true });
	await menuTrigger.click();
	const requested = page.waitForRequest(SCORE_ROUTE);
	await menuOf(page).getByRole('button', { name: words['takeMenu.rescore'] }).click();
	await requested;
	return menuTrigger;
}

test('Re-score is disabled while the take re-scores and the Scores show the pending word', async ({
	page
}, testInfo) => {
	// The request stays out until the end: the take is re-scoring from the moment it leaves.
	const answer = await holdRescore(page);
	await scoreTheTakes(page, songId);
	const surface = await openNowPlaying(page, shellOf(testInfo), RESCORE_REFUSED);
	const menuTrigger = await rescoreFromMenu(page, surface);

	await expect(
		surface.getByRole('region', { name: words['nowPlayingScores.heading'] })
	).toContainText(words['nowPlayingScores.rescoring']);
	await menuTrigger.click();
	await expect(
		menuOf(page).getByRole('button', { name: words['takeMenu.rescore'] })
	).toBeDisabled();
	answer();
});

for (const height of [844, 664]) {
	test(
		`a phone with six scores shows the pending word on screen while the take re-scores at 390x${height}`,
		{ tag: ONLY_IN_SHELL.mobile },
		async ({ page }) => {
			await page.setViewportSize({ width: MOBILE_VIEWPORT.width, height });
			const answer = await holdRescore(page);
			await scoreTheTakes(page, songId, { lyrical_coherence: 6.4, bpm_detected: 120 });
			const surface = await openNowPlaying(page, 'mobile', RESCORE_REFUSED);
			await rescoreFromMenu(page, surface);

			await expect(
				surface
					.getByRole('region', { name: words['nowPlayingScores.heading'] })
					.getByText(words['nowPlayingScores.rescoring'])
			).toBeInViewport({ ratio: 1 });
			answer();
		}
	);
}

test('the Scores carry no control and no Rating, and the frame has no Go to song', async ({
	page
}, testInfo) => {
	await scoreTheTakes(page, songId);
	const surface = await openNowPlaying(page, shellOf(testInfo));

	const scores = surface.getByRole('region', { name: words['nowPlayingScores.heading'] });
	await expect(scores).toBeVisible();
	await expect(scores.locator('button, a, input')).toHaveCount(0);
	await expect(scores).toContainText(words['nowPlayingScores.lyricsSung']);
	await expect(scores).not.toContainText(words['nowPlayingJudging.rating']);
	await expect(surface.getByRole('button', { name: words['takeMenu.goToSong'] })).toHaveCount(0);
});

test(
	'nothing in the docked panel covers another control or a score',
	{ tag: ONLY_IN_SHELL.desktop },
	async ({ page }) => {
		await scoreTheTakes(page, songId);
		await openNowPlaying(page, 'desktop');
		const docked = page.getByRole('complementary');
		const scores = docked.getByRole('region', { name: words['nowPlayingScores.heading'] });
		await expect(scores).toBeVisible();

		const controls = [
			...(await docked.getByRole('button').all()),
			...(await scores.locator('li').all())
		];
		expect(controls.length).toBeGreaterThan(0);
		for (const control of controls) {
			await control.scrollIntoViewIfNeeded();
			if (!(await control.isVisible())) continue;
			expect(await isOnTop(control), await control.innerText()).toBe(true);
		}
	}
);

test(
	'with long words and a long queue the dock keeps the Scores and the first Queue row at 1440x900, and only the words and the Queue scroll',
	{ tag: ONLY_IN_SHELL.desktop },
	async ({ page }) => {
		await page.setViewportSize({ width: 1440, height: 900 });
		// An album of its own, so the judged song is the one it starts with.
		await archiveOwnedAlbum(page.request, albumId);
		albumId = await createAlbum(page);
		// Wraps onto two lines in the dock's title.
		const judgedTitle = `Docked judged song whose title runs onto a second line ${Date.now()}`;
		const lyrics = Array.from({ length: 70 }, (_, index) => `Line ${index + 1} of the words`);
		const judgedSongId = await seedTakeStripSong(albumId, judgedTitle, 1, lyrics.join('\n'));
		const headers = await sameOriginHeaders(page);
		const judge = async (of: string, judgements: readonly (readonly [string, object])[]) => {
			const song = await page.request.get(`/api/songs/${of}`);
			const [take] = ((await song.json()) as { generations: { id: string }[] }).generations;
			for (const [path, data] of judgements) {
				const judged = await page.request.post(`/api/generations/${take.id}/${path}`, {
					headers,
					data
				});
				expect(judged.ok(), path).toBe(true);
			}
		};
		// More picked songs than the dock has room for, so the Queue must scroll.
		await Promise.all(
			Array.from({ length: 8 }, async (_, queued) => {
				const queuedTitle = `Take menu queued song ${queued + 1} ${Date.now()}`;
				await judge(await seedSongPhoneSong(albumId, queuedTitle, 1, 1), [['pick', {}]]);
			})
		);
		await judge(judgedSongId, [
			['pick', {}],
			['keep', {}],
			['rate', { rating: 72, notes: 'Chorus lands late, the bridge is the keeper' }]
		]);
		await scoreTheTakes(page, judgedSongId);
		guard = new FlowGuard(page);
		await page.goto(`/album/${albumId}`);
		await playOpenAlbum(page);
		const bar = page.getByRole('contentinfo');
		// The seeded takes last seconds: paused, the judged take stays the one playing.
		await bar.getByRole('button', { name: words['transport.pause'], exact: true }).click();
		await expect(bar).toContainText(judgedTitle);
		await openNowPlayingFromBar(page, 'desktop', judgedTitle);
		const docked = page.getByRole('complementary');
		await expect(docked).toContainText(lyrics[lyrics.length - 1]);

		const queued = docked
			.getByRole('region', { name: words['nowPlaying.queueTab'] })
			.getByRole('listitem');
		// The Queue fills after the surface opens: measure it only when it is full.
		await expect(queued).toHaveCount(9);
		const parts = [
			docked.getByRole('region', { name: words['nowPlayingScores.heading'] }),
			queued.first()
		];
		const dock = await docked.evaluate((own) => own.getBoundingClientRect().toJSON() as DOMRect);
		for (const part of parts) {
			await expect(part).toBeInViewport({ ratio: 1 });
			const box = await part.evaluate((own) => own.getBoundingClientRect().toJSON() as DOMRect);
			expect(box.top, String(part)).toBeGreaterThanOrEqual(dock.top);
			expect(box.bottom, String(part)).toBeLessThanOrEqual(dock.bottom);
			expect(await isOnTop(part), String(part)).toBe(true);
		}
		const hiddenHeight = (scrollBox: string) =>
			docked.locator(scrollBox).evaluate((box) => box.scrollHeight - box.clientHeight);
		expect(await hiddenHeight('.queue-scroll')).toBeGreaterThan(0);
		expect(await hiddenHeight('.np-body')).toBeLessThanOrEqual(0);
	}
);

test(
	'a phone with scores keeps the transport on the first screen at 390x664',
	{ tag: ONLY_IN_SHELL.mobile },
	async ({ page }) => {
		await page.setViewportSize({ width: MOBILE_VIEWPORT.width, height: 664 });
		// A next song gives the Queue row its Up next line.
		await seedSongPhoneSong(albumId, `Take menu second song ${Date.now()}`, 1, 1);
		await scoreTheTakes(page, songId);
		const surface = await openNowPlaying(page, 'mobile');

		await expect(
			surface.getByRole('region', { name: words['nowPlayingScores.heading'] })
		).toBeVisible();
		expect(
			await surface.locator('.phone-body').evaluate((body) => body.scrollHeight - body.clientHeight)
		).toBeLessThanOrEqual(0);
		await expect(surface.getByRole('button', { name: words['transport.pause'] })).toBeInViewport();
	}
);

test(
	'the phone subtitle reads a 16-character album name whole, then the version and the take, at 390',
	{ tag: ONLY_IN_SHELL.mobile },
	async ({ page }) => {
		await archiveOwnedAlbum(page.request, albumId);
		const albumTitle = `E2E ${String(Date.now()).slice(-12)}`;
		albumId = await createAlbum(page, albumTitle);
		songTitle = `Subtitle song ${Date.now()}`;
		songId = await seedSongPhoneSong(albumId, songTitle, 1, 2, TAKE_SEED);
		const surface = await openNowPlaying(page, 'mobile');

		const source = surface.locator('.subtitle .from-link');
		await expect(source).toContainText(albumTitle);
		const [sourceBox, takeBox] = await Promise.all(
			[source, surface.locator('.subtitle .take-label')].map((part) =>
				part.evaluate((own) => own.getBoundingClientRect().toJSON() as DOMRect)
			)
		);
		expect(sourceBox.right).toBeLessThanOrEqual(takeBox.left);
		expect(
			await source.evaluate((link) => link.scrollWidth - link.clientWidth)
		).toBeLessThanOrEqual(0);
	}
);
