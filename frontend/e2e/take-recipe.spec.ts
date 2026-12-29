// A take's Recipe is the first row of its menu: under the take row in the editor, below the strip on the full desktop Now Playing, in a bottom sheet on the phone and the docked panel.

import { expect, test, type Locator, type Page } from './coverage-test';
import {
	DESKTOP_VIEWPORT,
	FlowGuard,
	MOBILE_VIEWPORT,
	ONLY_IN_SHELL,
	sameOriginHeaders,
	shellOf,
	workspace,
	type Shell
} from './helpers';
import { showTab } from './foldedSong';
import { openNowPlayingFromBar, playOpenAlbum } from './play-album';
import {
	archiveOwnedAlbum,
	RECIPE_TAKE,
	runMarker,
	seedTakeRecipe,
	seedTakeStripSong
} from './seed';
import { words } from '../src/lib/words/en';
import { NOW_PLAYING_STACKED_MAX_PX } from '../src/lib/constants/now-playing';

const HEADING = words['takeRecipe.heading']({ version: '1', take: '1' });

let guard: FlowGuard;
let albumId: string;
let songTitle: string;
let referenceName: string;
let deleteTakeRecipe: (() => Promise<void>) | undefined;

test.beforeEach(async ({ page }) => {
	guard = new FlowGuard(page);
	deleteTakeRecipe = undefined;
	const marker = runMarker();
	const album = await page.request.post('/api/albums', {
		headers: await sameOriginHeaders(page),
		data: { title: `E2E Take recipe ${marker}`, artist: '' }
	});
	expect(album.ok()).toBe(true);
	albumId = ((await album.json()) as { id: string }).id;
	songTitle = `Recipe song ${marker}`;
	// Lyrics link the take to the song's version, so the card names both.
	const songId = await seedTakeStripSong(albumId, songTitle, 1, 'Embers in the window light');
	referenceName = `harbour-demo-${marker}.mp3`;
	deleteTakeRecipe = await seedTakeRecipe(page.request, songId, referenceName);
});

test.afterEach(async ({ page }) => {
	try {
		await archiveOwnedAlbum(page.request, albumId);
		guard.assertClean();
	} finally {
		// After the guard: the open page may still ask for the deleted take.
		await deleteTakeRecipe?.();
	}
});

function menuTriggerIn(surface: Locator): Locator {
	return surface.getByRole('button', { name: words['takeMenu.label'], exact: true });
}

async function chooseRecipe(page: Page, surface: Locator): Promise<void> {
	await menuTriggerIn(surface).click();
	await page
		.getByRole('dialog', { name: words['takeMenu.label'], exact: true })
		.getByRole('button', { name: words['takeMenu.recipe'], exact: true })
		.click();
}

function card(within: Locator): Locator {
	return within.getByRole('region', { name: HEADING, exact: true });
}

async function expectStoredSettings(recipe: Locator): Promise<void> {
	await expect(recipe).toContainText(RECIPE_TAKE.model);
	await expect(recipe).toContainText(String(RECIPE_TAKE.seed));
	await expect(recipe).toContainText(RECIPE_TAKE.params.lm_negative_prompt);
	await expect(recipe.getByRole('link', { name: referenceName })).toBeVisible();
}

/** Nothing sticks out sideways: the page and the card hold their long values. */
async function expectNoSidewaysScroll(page: Page, recipe: Locator): Promise<void> {
	for (const box of [page.locator('html'), recipe]) {
		expect(await box.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(0);
	}
}

async function boxOf(element: Locator) {
	const box = await element.boundingBox();
	if (!box) throw new Error('Expected an element with a box on screen');
	return box;
}

/** Scrolled to its end, the card still says which take it is and offers its ×. */
async function expectHeaderStaysInView(recipe: Locator): Promise<void> {
	const scrolled = await recipe.evaluate((el) => {
		el.scrollTop = el.scrollHeight;
		return el.scrollTop;
	});
	expect(scrolled).toBeGreaterThan(0);
	await expect(recipe.getByRole('heading', { name: HEADING })).toBeInViewport({ ratio: 1 });
	await expect(recipe.getByRole('button', { name: words['takeRecipe.close'] })).toBeInViewport({
		ratio: 1
	});
	// No row shows between the card's top border and the header.
	const borderTop = await recipe.evaluate((el) => el.clientTop);
	const headerTop = (await boxOf(recipe.locator('header'))).y;
	expect(headerTop).toBeCloseTo((await boxOf(recipe)).y + borderTop, 0);
}

async function openNowPlaying(page: Page, shell: Shell): Promise<Locator> {
	await page.goto(`/album/${albumId}`);
	await playOpenAlbum(page);
	await openNowPlayingFromBar(page, shell, songTitle);
	const surface = page.locator('.now-playing');
	await expect(menuTriggerIn(surface)).toBeAttached();
	return surface;
}

test('the editor unfolds the card under its take row and closes it from the card and the menu', async ({
	page
}, testInfo) => {
	await page.setViewportSize(shellOf(testInfo) === 'mobile' ? MOBILE_VIEWPORT : DESKTOP_VIEWPORT);
	await page.goto(`/album/${albumId}`);
	await workspace(page)
		.getByRole('button', { name: words['songRow.openInEditor']({ title: songTitle }) })
		.click();
	await showTab(page, words['songTabs.takes']);
	const row = workspace(page).locator('.take-row');

	await chooseRecipe(page, row);

	const recipe = card(workspace(page));
	await expectStoredSettings(recipe);
	await expectNoSidewaysScroll(page, recipe);
	const rowBox = await boxOf(row);
	expect((await boxOf(recipe)).y).toBeGreaterThanOrEqual(rowBox.y + rowBox.height);
	await recipe.getByRole('button', { name: words['takeRecipe.close'] }).click();
	await expect(recipe).toHaveCount(0);
	await expect(menuTriggerIn(row)).toBeFocused();

	await chooseRecipe(page, row);
	await chooseRecipe(page, row);
	await expect(recipe).toHaveCount(0);

	// The card is part of the page, not a layer: one Back leaves the editor.
	await chooseRecipe(page, row);
	await expect(recipe).toBeVisible();
	await page.goBack();
	await expect(page).toHaveURL(/\/album\/[^/]+$/);
});

test(
	'the docked panel opens the card in a sheet its own width, closed by Escape',
	{ tag: ONLY_IN_SHELL.desktop },
	async ({ page }) => {
		const surface = await openNowPlaying(page, 'desktop');
		await expect(surface).toHaveClass(/docked/);
		await expect(
			surface.getByRole('region', { name: words['takeRecipe.stripHeading'] })
		).toHaveCount(0);

		await chooseRecipe(page, surface);

		const sheet = surface.getByRole('dialog', { name: words['takeMenu.recipe'] });
		await expectStoredSettings(card(sheet));
		await expectNoSidewaysScroll(page, card(sheet));
		expect((await boxOf(sheet)).width).toBeLessThanOrEqual((await boxOf(surface)).width);
		await page.keyboard.press('Escape');
		await expect(sheet).toHaveCount(0);
		await expect(menuTriggerIn(surface)).toBeFocused();
	}
);

test(
	'the full surface shows the strip under the Scores and unfolds the card below it',
	{ tag: ONLY_IN_SHELL.desktop },
	async ({ page }) => {
		const surface = await openNowPlaying(page, 'desktop');
		await surface.getByRole('button', { name: words['nowPlaying.expand'], exact: true }).click();
		const strip = surface.getByRole('region', {
			name: words['takeRecipe.stripHeading'],
			exact: true
		});
		for (const value of [
			RECIPE_TAKE.model,
			String(RECIPE_TAKE.params.inference_steps),
			String(RECIPE_TAKE.seed),
			String(RECIPE_TAKE.params.bpm),
			RECIPE_TAKE.params.key_scale,
			referenceName
		]) {
			await expect(strip).toContainText(value);
		}

		await strip.getByRole('button', { name: words['takeRecipe.allSettings'] }).click();

		const recipe = card(surface);
		await expectStoredSettings(recipe);
		await expectNoSidewaysScroll(page, recipe);
		const stripBox = await boxOf(strip);
		expect((await boxOf(recipe)).y).toBeGreaterThanOrEqual(stripBox.y + stripBox.height);
		await expect(recipe).toBeInViewport();
		// Narrow and low enough that the card has to scroll below the strip.
		await page.setViewportSize({ width: NOW_PLAYING_STACKED_MAX_PX + 1, height: 600 });
		await expectHeaderStaysInView(recipe);

		await recipe.getByRole('button', { name: words['takeRecipe.close'] }).click();
		await expect(recipe).toHaveCount(0);
		await chooseRecipe(page, surface);
		await expect(recipe).toBeVisible();
	}
);

test(
	'the phone opens the card in a sheet that Back closes, with focus back on the menu button',
	{ tag: ONLY_IN_SHELL.mobile },
	async ({ page }) => {
		const surface = await openNowPlaying(page, 'mobile');
		await chooseRecipe(page, surface);

		const sheet = surface.getByRole('dialog', { name: words['takeMenu.recipe'] });
		await expectStoredSettings(card(sheet));
		await expectNoSidewaysScroll(page, card(sheet));
		await expect(page.locator('.bottom-sheet')).toHaveCount(1);
		expect((await boxOf(sheet)).width).toBe(MOBILE_VIEWPORT.width);
		// Low enough that the card has to scroll inside its sheet.
		await page.setViewportSize({ width: MOBILE_VIEWPORT.width, height: 480 });
		await expectHeaderStaysInView(card(sheet));
		await card(sheet).getByRole('button', { name: words['takeRecipe.close'] }).click();
		await expect(sheet).toHaveCount(0);

		await page.setViewportSize(MOBILE_VIEWPORT);
		await chooseRecipe(page, surface);
		await page.goBack();

		await expect(sheet).toHaveCount(0);
		await expect(surface).toBeVisible();
		await expect(menuTriggerIn(surface)).toBeFocused();
	}
);

/**
 * Turns the wheel over the column that holds `end` until all of it is on
 * screen. A wheel moves only what a person can scroll, never a clipped box.
 */
async function expectWheelReaches(page: Page, end: Locator, delta = 400): Promise<void> {
	const viewport = page.viewportSize();
	if (!viewport) throw new Error('Expected a viewport');
	const { x, width } = await boxOf(end);
	await page.mouse.move(x + width / 2, viewport.height - 100);
	await expect
		.poll(async () => {
			await page.mouse.wheel(0, delta);
			const box = await boxOf(end);
			return box.y >= 0 && box.y + box.height <= viewport.height;
		})
		.toBe(true);
}

for (const width of [1440, 1280]) {
	test(
		`a ${width}x600 window reaches the end of the open Recipe card, the Queue and the judging card`,
		{ tag: ONLY_IN_SHELL.desktop },
		async ({ page }) => {
			// Each seeded song is a command in the web container.
			test.slow();
			// Enough songs that the Queue is taller than the window.
			await Promise.all(
				Array.from({ length: 11 }, (_, index) =>
					seedTakeStripSong(albumId, `${songTitle} ${index + 2}`, 1)
				)
			);
			await page.setViewportSize({ width, height: 600 });
			await page.goto(`/album/${albumId}`);
			await playOpenAlbum(page);
			// The seeded takes last seconds: paused, the take with the recipe stays the one playing.
			await page
				.getByRole('contentinfo')
				.getByRole('button', { name: words['transport.pause'], exact: true })
				.click();
			await openNowPlayingFromBar(page, 'desktop', songTitle);
			const surface = page.locator('.now-playing');
			await surface.getByRole('button', { name: words['nowPlaying.expand'], exact: true }).click();
			await surface.getByRole('button', { name: words['takeRecipe.allSettings'] }).click();

			const recipe = card(surface);
			await expectWheelReaches(page, recipe);
			await recipe.evaluate((el) => (el.scrollTop = el.scrollHeight));
			await expect(recipe.getByRole('link', { name: referenceName })).toBeInViewport();
			const queue = surface.getByRole('region', { name: words['nowPlaying.queueTab'] });
			await expectWheelReaches(page, queue.getByRole('listitem').last());
			await expectWheelReaches(
				page,
				surface.getByRole('region', { name: words['nowPlayingJudging.label'], exact: true })
			);
			// Scrolled back up, the column gives up nothing above its first line.
			const cover = surface.locator('.cover-art');
			await expectWheelReaches(page, cover, -400);
			const { width: coverWidth, height: coverHeight } = await boxOf(cover);
			expect(coverHeight).toBeCloseTo(coverWidth, 0);
		}
	);
}
