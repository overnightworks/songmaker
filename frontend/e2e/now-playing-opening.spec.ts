// Now Playing shows the Queue alone, without tabs and with its phone sheet
// shut, for one queued take as for several; the album menu holds six rows, and
// P and K pick and keep the playing take. Both shells walk the flow.

import { expect, test, type Page, type TestInfo } from './coverage-test';
import { FlowGuard, shellOf, workspace } from './helpers';
import { openNowPlayingFromBar, queueRow } from './play-album';
import { readSeededLibrary, seedPlaylist } from './seed';
import { words } from '../src/lib/words/en';

let guard: FlowGuard;

test.beforeEach(({ page }) => {
	guard = new FlowGuard(page);
});

test.afterEach(() => {
	guard.assertClean();
});

async function playCollection(page: Page, kind: 'album' | 'playlist'): Promise<void> {
	const play = workspace(page).getByRole('button', {
		name: words[kind === 'album' ? 'collectionHeader.playAlbum' : 'collectionHeader.playPlaylist'],
		exact: true
	});
	await play.click();
	await expect(
		page
			.getByRole('contentinfo')
			.getByRole('button', { name: words['transport.pause'], exact: true })
	).toBeVisible();
}

/** The column stands on the desktop; the phone's sheet stays shut behind its row. */
async function expectQueueAlone(page: Page, testInfo: TestInfo): Promise<void> {
	const nowPlaying = page.locator('.now-playing');
	const queue = page.getByRole('region', { name: words['nowPlaying.queueTab'] });
	await expect(nowPlaying).toBeVisible();
	await expect(nowPlaying.getByRole('tab')).toHaveCount(0);
	if (shellOf(testInfo) === 'mobile') {
		await expect(queueRow(nowPlaying)).toBeVisible();
		await expect(queue).toHaveCount(0);
		return;
	}
	await expect(queue).toBeVisible();
}

const QUEUES = [
	{ takes: 'one take', tracks: 1 },
	{ takes: 'several takes', tracks: undefined }
];

for (const { takes, tracks } of QUEUES) {
	test(`${takes} queued opens Now Playing on the Queue alone`, async ({
		page,
		request
	}, testInfo) => {
		const playlist = await seedPlaylist(request, readSeededLibrary(), tracks);
		await page.goto(`/playlist/${playlist.slug}`);

		await playCollection(page, 'playlist');
		await openNowPlayingFromBar(page, shellOf(testInfo), playlist.songTitles[0]);

		await expectQueueAlone(page, testInfo);
	});
}

test('the album menu lists six rows and none picks album takes', async ({ page }) => {
	const library = readSeededLibrary();
	await page.goto(`/album/${library.albumId}`);

	await workspace(page)
		.getByRole('button', { name: words['collectionMenu.label'], exact: true })
		.click();
	const rows = page
		.getByRole('dialog', { name: words['collectionMenu.label'] })
		.locator('.menu-item');

	await expect(rows).toHaveCount(6);
	await expect(rows).toContainText([
		words['collectionMenu.editDetails'],
		words['collectionMenu.cover'],
		words['collectionMenu.addTo'],
		words['collectionMenu.albumShare'],
		words['collectionMenu.archive'],
		words['collectionMenu.albumDelete']
	]);
});

test.describe('the P and K keys judge the playing take', () => {
	const judgements = [
		{ key: 'p', label: 'nowPlayingJudging.pick' },
		{ key: 'k', label: 'nowPlayingJudging.keep' }
	] as const;

	for (const { key, label } of judgements) {
		test(`${key} flips the playing take's ${label} and flips it back`, async ({
			page
		}, testInfo) => {
			const library = readSeededLibrary();
			await page.goto(`/album/${library.albumId}`);
			await playCollection(page, 'album');
			await openNowPlayingFromBar(page, shellOf(testInfo), library.albumTracks[0].songTitle);
			const badge = page.getByRole('button', { name: words[label], exact: true });
			const before = await badge.getAttribute('aria-pressed');
			const flipped = before === 'true' ? 'false' : 'true';

			await page.keyboard.press(key);
			await expect(badge).toHaveAttribute('aria-pressed', flipped);

			await page.keyboard.press(key);
			await expect(badge).toHaveAttribute('aria-pressed', before ?? 'false');
		});
	}
});
