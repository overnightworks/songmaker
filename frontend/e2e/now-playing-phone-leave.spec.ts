import { expect, test, type APIRequestContext, type Locator, type Page } from './coverage-test';
import { words } from '../src/lib/words/en';
import {
	FlowGuard,
	nameStartingWith,
	ONLY_IN_SHELL,
	playlistEntryRows,
	standsOnLayerEntry,
	workspace
} from './helpers';
import { readSeededLibrary, seedPlaylist } from './seed';
import { openNowPlayingFromBar, queueRow, queueSheet } from './play-album';

// Phone Back/× restores the origin without duplicate history. A reload or × also
// leaves in one step from under the open Queue sheet; the header's × stays above
// its backdrop. Playlists play in place, so open through the mini-player.
const SEEDED_TAKE_NUMBER = 1;

interface NowPlayingOrigin {
	playing: string;
	origin: Locator;
	cameFrom: Locator;
}

const NOW_PLAYING_ORIGINS: {
	name: string;
	openFromRow: (page: Page, request: APIRequestContext) => Promise<NowPlayingOrigin>;
}[] = [
	{
		name: 'a playlist opened from the Playlists page',
		openFromRow: async (page, request) => {
			const playlist = await seedPlaylist(request, readSeededLibrary());
			const [playing] = playlist.songTitles;
			await page.goto('/playlists');
			await workspace(page)
				.locator('.library-wall .tile-grid')
				.locator('.wall-tile-body')
				.filter({ hasText: playlist.title })
				.click();
			const origin = workspace(page).getByRole('heading', { name: playlist.title });
			await expect(origin).toBeVisible();
			const playedCard = playlistEntryRows(page).first();
			const playedCardBox = await playedCard.boundingBox();
			if (!playedCardBox) throw new Error('Expected a visible playlist row');
			await playedCard.tap({ position: { x: 4, y: playedCardBox.height - 4 } });
			await expect(page.getByRole('contentinfo').getByText(playing)).toBeVisible();
			await expect(origin).toBeVisible();
			await expect(page.locator('.now-playing')).toHaveCount(0);
			await openNowPlayingFromBar(page, 'mobile', playing);
			return {
				playing,
				origin,
				cameFrom: workspace(page).getByRole('heading', { name: words['places.playlists'] })
			};
		}
	},
	{
		name: 'a song opened from its album',
		openFromRow: async (page) => {
			const library = readSeededLibrary();
			const playing = library.pickedSongTitle;
			await page.goto(`/album/${library.albumId}`);
			await workspace(page)
				.getByRole('button', { name: words['songRow.openInEditor']({ title: playing }) })
				.click();
			const origin = page.getByRole('heading', { name: playing });
			await expect(origin).toBeVisible();
			await page.getByRole('tab', { name: words['songTabs.takes'] }).click();
			await page
				.getByRole('tabpanel')
				.getByRole('button', {
					name: nameStartingWith(words['takeRow.takeLabel']({ number: String(SEEDED_TAKE_NUMBER) }))
				})
				.click();
			await openNowPlayingFromBar(page, 'mobile', playing);
			return {
				playing,
				origin,
				cameFrom: workspace(page).getByRole('heading', { name: library.albumTitle })
			};
		}
	}
];

async function openQueueSheet(page: Page, { playing }: NowPlayingOrigin): Promise<void> {
	await queueRow(page.getByRole('dialog', { name: playing })).tap();
	await expect(queueSheet(page)).toBeVisible();
}

const NOW_PLAYING_LEAVES: {
	name: string;
	leave: (page: Page, opened: NowPlayingOrigin) => Promise<void>;
}[] = [
	{
		name: 'Back',
		leave: async (page) => {
			await page.goBack();
		}
	},
	{
		// A reload -- or a phone restoring a tab it discarded -- drops the open
		// Now Playing, and the sheet over it, but not their history entries;
		// once its library has loaded the app steps back off each of them onto
		// an entry no layer marks, and Back is meant from then on.
		name: 'a reload under the open Queue sheet',
		leave: async (page, opened) => {
			await openQueueSheet(page, opened);
			await expect.poll(() => standsOnLayerEntry(page)).toBe(true);
			await page.reload();
			await expect.poll(() => standsOnLayerEntry(page)).toBe(false);
		}
	},
	{
		name: '× above the open Queue sheet',
		leave: async (page, opened) => {
			await openQueueSheet(page, opened);
			await page
				.getByRole('dialog', { name: opened.playing })
				.getByRole('button', { name: words['nowPlaying.close'], exact: true })
				.tap();
		}
	}
];

test.describe('leaving Now Playing at phone width', { tag: ONLY_IN_SHELL.mobile }, () => {
	for (const { name: originName, openFromRow } of NOW_PLAYING_ORIGINS) {
		for (const { name: leaveName, leave } of NOW_PLAYING_LEAVES) {
			test(`${leaveName} from Now Playing shows ${originName} again`, async ({ page, request }) => {
				const guard = new FlowGuard(page);
				const opened = await openFromRow(page, request);
				const { origin, cameFrom } = opened;
				const nowPlaying = page.getByRole('dialog', { name: opened.playing });
				await expect(nowPlaying).toBeVisible();
				const originAddress = page.url();

				await leave(page, opened);

				await expect(nowPlaying).toBeHidden();
				await expect(origin).toBeVisible();
				expect(page.url()).toBe(originAddress);

				await page.goBack();
				await expect(cameFrom).toBeVisible();
				guard.assertClean();
			});
		}
	}
});
