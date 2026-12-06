// A tap on Play of another song answers at once on a connection that stalls and then fails
// while the page counts as online. Delayed responses run through a routed request, not the
// offline switch, so the page never announces the network gone; the failed request is the
// scenario, so no FlowGuard judges it. Under the open Now Playing the bar is hidden, so the
// same sentence shows in Now Playing, with none of the stopped take's marks beside it.
import { expect, test } from './coverage-test';
import { words } from '../src/lib/words/en';
import { nameStartingWith, ONLY_IN_SHELL, workspace } from './helpers';
import { openNowPlayingFromBar } from './play-album';
import { readSeededLibrary } from './seed';

// The request an album start makes for a song's takes (`fetchSong`).
const SONG_TAKES_PATH = /^\/api\/songs\/[^/]+$/;
const TAKES_STALL_MS = 10_000;
const ANSWERS_AT_ONCE_MS = 1_500;

test.describe('a tap on Play on a stalling connection', () => {
	test(
		'shows loading at once, then one calm sentence on the bar with no toast, and Play starts the song once the takes answer',
		{ tag: ONLY_IN_SHELL.mobile },
		async ({ page }) => {
			const library = readSeededLibrary();
			const [firstTrack] = library.albumTracks;
			const bar = page.getByRole('contentinfo');
			const songRow = workspace(page).getByRole('button', {
				name: nameStartingWith(firstTrack.songTitle)
			});
			await page.goto(`/album/${library.albumId}`);
			await expect(songRow).toBeVisible();
			const stall = async (route: { abort: (reason: string) => Promise<void> }) => {
				await new Promise((resolve) => setTimeout(resolve, TAKES_STALL_MS));
				await route.abort('failed');
			};
			await page.route((url) => SONG_TAKES_PATH.test(url.pathname), stall);

			await songRow.click();

			await expect(songRow).toHaveAttribute('aria-busy', 'true', { timeout: ANSWERS_AT_ONCE_MS });
			await expect(bar.getByText(firstTrack.songTitle, { exact: true })).toBeVisible({
				timeout: ANSWERS_AT_ONCE_MS
			});
			await expect(bar.getByText(words['player.loading'], { exact: true })).toBeVisible({
				timeout: ANSWERS_AT_ONCE_MS
			});

			const sentence = bar.getByText(words['player.startBlocked'], { exact: true });
			await expect(sentence).toBeVisible({ timeout: TAKES_STALL_MS + 5_000 });
			await expect(sentence).toHaveCount(1);
			await expect(songRow).not.toHaveAttribute('aria-busy', 'true');
			await expect(bar.getByText(words['player.loading'], { exact: true })).toHaveCount(0);
			await expect(page.getByRole('alert')).toHaveCount(0);

			await page.unroute((url) => SONG_TAKES_PATH.test(url.pathname), stall);
			await bar.getByRole('button', { name: words['transport.play'], exact: true }).click();

			await expect(bar.getByText(firstTrack.songTitle, { exact: true })).toBeVisible();
			await expect(sentence).toHaveCount(0);
			await expect(page.getByRole('alert')).toHaveCount(0);
		}
	);
	test(
		'names the loading song in the open Now Playing, then shows the one calm sentence there, with no trace of the stopped take',
		{ tag: ONLY_IN_SHELL.mobile },
		async ({ page }) => {
			const library = readSeededLibrary();
			const [stoppedTrack, startingTrack] = library.albumTracks;
			const rowOf = (songTitle: string) =>
				workspace(page).getByRole('button', { name: nameStartingWith(songTitle) });
			const nowPlaying = page.getByRole('dialog');
			const title = nowPlaying.locator('#now-playing-title');
			await page.goto(`/album/${library.albumId}`);
			await rowOf(stoppedTrack.songTitle).click();
			await expect(
				page
					.getByRole('contentinfo')
					.getByRole('button', { name: words['transport.pause'], exact: true })
			).toBeVisible();
			// A reload leaves the take loaded and the album's other songs unfetched, so their
			// takes are still on their way when the next song starts.
			await page.reload();
			await openNowPlayingFromBar(page, 'mobile', stoppedTrack.songTitle);
			await expect(title).toHaveText(stoppedTrack.songTitle);
			const stall = async (route: { abort: (reason: string) => Promise<void> }) => {
				await new Promise((resolve) => setTimeout(resolve, TAKES_STALL_MS));
				await route.abort('failed');
			};
			await page.route((url) => SONG_TAKES_PATH.test(url.pathname), stall);

			// The full surface covers the page, so the tap that starts the next song
			// reaches its row without a pointer.
			await rowOf(startingTrack.songTitle).dispatchEvent('click');

			await expect(title).toHaveText(startingTrack.songTitle, { timeout: ANSWERS_AT_ONCE_MS });
			await expect(nowPlaying.getByText(words['player.loading'], { exact: true })).toBeVisible({
				timeout: ANSWERS_AT_ONCE_MS
			});
			await expect(nowPlaying.getByText(stoppedTrack.songTitle, { exact: true })).toHaveCount(0);

			await expect(title).toHaveText(words['player.startBlocked'], {
				timeout: TAKES_STALL_MS + 5_000
			});
			await expect(nowPlaying.getByText(words['player.loading'], { exact: true })).toHaveCount(0);
			await expect(nowPlaying.getByText(stoppedTrack.songTitle, { exact: true })).toHaveCount(0);
			await expect(page.getByRole('alert')).toHaveCount(0);

			await page.unroute((url) => SONG_TAKES_PATH.test(url.pathname), stall);
			await page.getByRole('button', { name: words['transport.play'], exact: true }).click();

			await expect(title).toHaveText(startingTrack.songTitle);
			await expect(page.getByRole('alert')).toHaveCount(0);
		}
	);
});
