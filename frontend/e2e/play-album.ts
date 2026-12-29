import type { Locator, Page } from '@playwright/test';
import { words } from '../src/lib/words/en';
import { nameStartingWith, workspace, type Shell } from './helpers';

/** Starts the open album from its header's play button. */
export async function playOpenAlbum(page: Page, text: typeof words = words): Promise<void> {
	await workspace(page)
		.getByRole('button', { name: text['collectionHeader.playAlbum'], exact: true })
		.click();
}

/** The bar's own Now Playing button: the phone's title target, the desktop's labelled button. */
export async function openNowPlayingFromBar(
	page: Page,
	shell: Shell,
	songTitle: string,
	text: typeof words = words
): Promise<void> {
	await page
		.getByRole('contentinfo')
		.getByRole('button', {
			name:
				shell === 'mobile'
					? text['player.openNowPlaying']({ title: songTitle })
					: text['transport.nowPlaying'],
			exact: true
		})
		.click();
}

/** The phone's Queue row at the bottom of Now Playing, shut until it is tapped. */
export function queueRow(nowPlaying: Locator, text: typeof words = words): Locator {
	return nowPlaying.getByRole('button', {
		name: new RegExp(`${text['nowPlaying.queueTab']}$`),
		expanded: false
	});
}

/** The sheet the Queue row opens. */
export function queueSheet(page: Page): Locator {
	return page.getByRole('dialog', { name: words['nowPlaying.queueTab'], exact: true });
}

/**
 * Now Playing leaves for the playing song through its take menu: Open
 * version, or Go to song for an imported take.
 */
export async function leaveNowPlayingForSong(page: Page): Promise<void> {
	await page
		.locator('.now-playing')
		.getByRole('button', { name: words['takeMenu.label'], exact: true })
		.click();
	const leave = nameStartingWith(words['takeMenu.openVersion'], words['takeMenu.goToSong']);
	await page
		.getByRole('dialog', { name: words['takeMenu.label'], exact: true })
		.getByRole('button', { name: leave })
		.click();
}

/** Every take of the song carries scores, a Rating among them, beside its own, as the song loads. */
export async function scoreTheTakes(
	page: Page,
	songId: string,
	extraScores: object = {}
): Promise<void> {
	await page.route(new RegExp(`/api/songs/${songId}$`), async (route) => {
		const response = await route.fetch();
		const song = (await response.json()) as { generations: { scores?: object }[] };
		const scores = {
			user_rating: 72,
			text_accuracy: 86,
			dynamics: 55,
			audiobox_quality: 7.4,
			audiobox_enjoyment: 6.8,
			...extraScores
		};
		song.generations = song.generations.map((take) => ({
			...take,
			scores: { ...take.scores, ...scores }
		}));
		await route.fulfill({ response, json: song });
	});
}
