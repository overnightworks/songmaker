// The render pass of every further language (design's languages standard): each surface
// opens once per language a browser asks for, at each of design's standard sizes, and design's
// check finds nothing wrong with the page. Behaviour stays with the other specs, which run in the
// source language.

import { assertRenderPass, standardSizes } from 'overnightworks-design/testing';
import { expect, test, type Page } from './coverage-test';
import { words, type Key } from '../src/lib/words/en';
import { languages, loadWords, sourceLanguage, type Language } from '../src/lib/words/index';
import { escapeForRegExp, ONLY_IN_SHELL, workspace, type Shell } from './helpers';
import { openNowPlayingFromBar, playOpenAlbum } from './play-album';
import { readSeededLibrary, seedPlaylist, type SeededLibrary } from './seed';

/** The widest size that counts as a phone, as the Now Playing surface and the phone project count it. */
const PHONE_MAX_WIDTH = 768;

/** What a page shows while it loads, in the language's own words: the pass reads a page once it has loaded. */
async function stillLoading(language: Language): Promise<RegExp> {
	const loadingTexts = Object.entries(await loadWords(language))
		.filter(
			([key, text]) => /loading/i.test(key) && typeof text === 'string' && /(…|\.\.\.)$/.test(text)
		)
		.map(([, text]) => escapeForRegExp(text as string));
	return new RegExp(`^(${loadingTexts.join('|')})$`);
}

/** Regions allowed to overflow, each the child that sticks out of its container and the reason it may. */
const allowedOverflows = [
	{
		selector: 'button.editable-title-display',
		reason:
			"the title's edit chip has padding and a border that hang 4 px past the title on both sides"
	},
	{
		selector: 'nav.rail .row-title',
		reason:
			'the rail truncates a long title with an ellipsis, and the check counts the cut text against the rail once the collapse tab is allowed'
	},
	{
		selector: 'button.rail-collapse',
		reason: "the collapse tab hangs over the rail's right edge, on the page beside the rail"
	},
	{
		selector: 'input.rail-resize',
		reason: 'the range input is an 8 px grab strip whose slider thumb is wider than the strip'
	}
];

interface Surface {
	name: string;
	/** Opens the surface; the seeded library is read in the test, since listing the tests runs before any seed. */
	open: (page: Page, library: SeededLibrary, language: Language) => Promise<void>;
	/** Opened without a session: the page a person meets before signing in. */
	signedOut?: boolean;
	/** Keys of the framework's own English text the page must show in the language's words instead: the pass finds no English text by itself. */
	says?: Key[];
}

function address(path: (library: SeededLibrary) => string): Surface['open'] {
	return async (page, library) => void (await page.goto(path(library)));
}

async function openSong(page: Page, library: SeededLibrary, language: Language): Promise<void> {
	const text = await loadWords(language);
	await page.goto(`/album/${library.albumId}`);
	await workspace(page)
		.getByRole('button', { name: text['songRow.openInEditor']({ title: library.pickedSongTitle }) })
		.click();
	await expect(page).toHaveURL(new RegExp(`/album/${library.albumId}/[^/]+$`));
}

const surfaces: Surface[] = [
	...['/', '/library', '/playlists'].map((path) => ({ name: path, open: address(() => path) })),
	{ name: 'the album page', open: address((library) => `/album/${library.albumId}`) },
	{ name: 'the song page', open: openSong },
	...[
		'/settings/generation',
		'/settings/voices',
		'/settings/references',
		'/settings/users',
		'/settings/about'
	].map((path) => ({ name: path, open: address(() => path) })),
	{ name: '/settings', open: address(() => '/settings') },
	{
		name: 'the take page',
		open: async (page, library, language) => {
			await openSong(page, library, language);
			await page.goto(`${new URL(page.url()).pathname}/take/1`);
		}
	},
	{
		name: 'Now Playing',
		open: async (page, library, language) => {
			const text = await loadWords(language);
			await page.goto(`/album/${library.albumId}`);
			await playOpenAlbum(page, text);
			const bar = page.getByRole('contentinfo');
			await expect(
				bar.getByRole('button', { name: text['transport.pause'], exact: true })
			).toBeVisible();
			const isPhone = (page.viewportSize()?.width ?? 0) <= PHONE_MAX_WIDTH;
			await openNowPlayingFromBar(
				page,
				isPhone ? 'mobile' : 'desktop',
				library.albumTracks[0].songTitle,
				text
			);
			// The phone keeps the right panel shut behind a trigger named for the queue tab.
			await expect(
				isPhone
					? page.getByRole('dialog').getByRole('button', {
							name: new RegExp(`${escapeForRegExp(text['nowPlaying.queueTab'])}$`)
						})
					: page.getByRole('tab', { name: text['nowPlaying.takeTab'] })
			).toBeVisible();
		}
	},
	{
		name: 'the opened playlist',
		open: async (page, library) => {
			const playlist = await seedPlaylist(page.request, library);
			await page.goto(`/playlist/${playlist.slug}`);
		}
	},
	{
		name: 'an unknown address',
		open: address(() => '/no-such-page'),
		says: ['routeError.notFound']
	},
	{ name: 'the shared album', open: address((library) => library.albumShareUrl), signedOut: true },
	{ name: 'the shared song', open: address((library) => library.songShareUrl), signedOut: true },
	{ name: 'the shared take', open: address((library) => library.takeShareUrl), signedOut: true },
	{
		name: 'the shared playlist',
		open: address((library) => library.playlistShareUrl),
		signedOut: true
	},
	{ name: '/login', open: address(() => '/login'), signedOut: true },
	{ name: '/no-access', open: address(() => '/no-access'), signedOut: true },
	{
		name: 'the failed sign-in page',
		open: address(() => '/auth/callback?error=access_denied&state=forged'),
		signedOut: true
	}
];

for (const language of languages.filter((offered) => offered !== sourceLanguage)) {
	test.describe(`the interface in ${language}`, () => {
		test.use({ locale: language });

		for (const size of standardSizes) {
			// The phone's size runs in the phone project and the desktop's in the desktop project.
			const shell: Shell = size.width <= PHONE_MAX_WIDTH ? 'mobile' : 'desktop';

			test.describe(`at ${size.width} px`, () => {
				test.beforeEach(async ({ page }) => page.setViewportSize(size));

				for (const surface of surfaces) {
					test.describe(surface.name, () => {
						if (surface.signedOut) test.use({ storageState: { cookies: [], origins: [] } });

						test(
							`renders whole in ${language}`,
							{ tag: ONLY_IN_SHELL[shell] },
							async ({ page }) => {
								await surface.open(page, readSeededLibrary(), language);

								await expect(page.getByText(await stillLoading(language))).toHaveCount(0);
								const text = await loadWords(language);
								for (const key of surface.says ?? []) {
									await expect(page.getByText(text[key] as string, { exact: true })).toBeVisible();
								}
								await expect(() =>
									assertRenderPass(page, {
										language,
										keys: Object.keys(words),
										allowOverflow: allowedOverflows.map(({ selector }) => selector)
									})
								).toPass();
							}
						);
					});
				}
			});
		}
	});
}
