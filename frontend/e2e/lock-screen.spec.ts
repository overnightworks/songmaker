// The lock screen of the signed-in app (#3764): the playing song's title, its
// play state and its position, and a Next and Previous that name the songs
// beside it. A locked phone shows only what the page hands the media session,
// so the flow reads that, never the page. The seeded takes last three seconds,
// so it reads every moment the lock screen showed: a song that ends by itself
// cannot hide a press.

import { expect, test } from './coverage-test';
import { FlowGuard } from './helpers';
import { playOpenAlbum } from './play-album';
import { readSeededLibrary } from './seed';
import {
	lockScreenMoments,
	lockScreenNow,
	lockScreenPosition,
	pressOnTheLockScreen,
	watchTheLockScreen
} from './lock-screen';

test('the lock screen shows the playing song, its state and its position, and Next and Previous name the songs beside it', async ({
	page
}) => {
	const guard = new FlowGuard(page);
	const library = readSeededLibrary();
	const titles = library.albumTracks.map((track) => track.songTitle);
	await watchTheLockScreen(page);
	await page.goto(`/album/${library.albumId}`);

	await playOpenAlbum(page);
	await expect.poll(async () => (await lockScreenNow(page))?.state).toBe('playing');
	await expect.poll(async () => (await lockScreenPosition(page))?.duration ?? 0).toBeGreaterThan(0);
	await pressOnTheLockScreen(page, 'pause');
	await expect.poll(async () => (await lockScreenNow(page))?.state).toBe('paused');

	const pausedOn = (await lockScreenNow(page))?.title ?? '';
	const place = titles.indexOf(pausedOn);
	expect(place).toBeGreaterThanOrEqual(0);
	expect(place).toBeLessThan(titles.length - 1);
	const titlesShownSince = async (since: number) =>
		(await lockScreenMoments(page)).slice(since).map((moment) => moment.title);

	const beforeNext = (await lockScreenMoments(page)).length;
	await pressOnTheLockScreen(page, 'nexttrack');
	await expect.poll(() => titlesShownSince(beforeNext)).toContain(titles[place + 1]);

	const beforePrevious = (await lockScreenMoments(page)).length;
	await pressOnTheLockScreen(page, 'previoustrack');
	await expect.poll(() => titlesShownSince(beforePrevious)).toContain(titles[place]);
	guard.assertClean();
});
