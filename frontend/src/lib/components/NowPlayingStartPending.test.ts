import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { openCollection } from '#lib/stores/collection.ts';
import { albumList, resetLibraryDataForTests, songList } from '#lib/stores/libraryData.ts';
import * as playerStore from '#lib/stores/player.ts';
import { nowPlayingSurface } from '#lib/stores/player.ts';
import { playStartNotice, setPendingStart } from '#lib/stores/playStartState.ts';
import { queueContext } from '#lib/stores/queue.ts';
import { makeAlbum, makeGeneration, makeSong } from '#lib/test-utils/factories.ts';
import {
	loadPausedTakeOfAnotherAlbum,
	queuedSongDefaults,
	genDefaults,
	makePlayback,
	STARTING_SONG
} from '#lib/test-utils/queue-scenarios.ts';
import { playButton } from '#lib/test-utils/transport-face.ts';
import { words } from '#lib/words/en.ts';
import NowPlaying from './NowPlaying.svelte';
import PlayerBar from './PlayerBar.svelte';

const LOADED_TITLE = 'Earlier Song';

vi.mock('$app/navigation', async () =>
	(await import('#lib/test-utils/app-navigation.ts')).fakeAppNavigation()
);

let component: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

interface SurfaceDriver {
	name: string;
	mount: () => Promise<void>;
	title: () => string | undefined;
	coverSrc: () => string | null;
	expectedCover: string;
	provesBuilding: boolean;
}

const SURFACES: SurfaceDriver[] = [
	{
		name: 'NowPlaying',
		mount: async () => {
			nowPlayingSurface.set('full');
			const info = audioPlayer.current;
			if (!info) throw new Error('Expected a loaded take');
			component = mount(NowPlaying, { target, props: { info } });
			await tick();
		},
		title: () => target.querySelector('#now-playing-title')?.textContent?.trim(),
		coverSrc: () => target.querySelector('.cover-art img')?.getAttribute('src') ?? null,
		expectedCover: '/covers/earlier-detail.webp',
		provesBuilding: true
	},
	{
		name: 'PlayerBar',
		mount: async () => {
			nowPlayingSurface.set('closed');
			component = mount(PlayerBar, { target });
			await tick();
		},
		title: () => target.querySelector('.track-title')?.textContent?.trim(),
		coverSrc: () => target.querySelector('.track-cover img')?.getAttribute('src') ?? null,
		expectedCover: '/covers/earlier-card.webp',
		provesBuilding: false
	}
];

beforeEach(() => {
	target = document.body.appendChild(document.createElement('div'));
	vi.stubGlobal('Audio', vi.fn());
	vi.stubGlobal(
		'matchMedia',
		vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
	);
	vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
	queueContext.set({ type: 'library' });
	openCollection.set({ kind: 'album', id: 'a1' });
	albumList.set([
		makeAlbum({
			id: 'a9',
			title: 'Earlier Album',
			cover: { card: '/covers/earlier-card.webp', detail: '/covers/earlier-detail.webp' }
		}),
		makeAlbum({ id: 'a1', title: STARTING_SONG.albumTitle })
	]);
	songList.set([
		makeSong({ ...queuedSongDefaults(), id: 's9', album_id: 'a9', title: LOADED_TITLE })
	]);
	loadPausedTakeOfAnotherAlbum(LOADED_TITLE);
	audioPlayer.currentTime = 42;
	audioPlayer.duration = 180;
});

afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	setPendingStart(null);
	playStartNotice.set('idle');
	nowPlayingSurface.set('closed');
	audioPlayer.current = null;
	audioPlayer.currentTime = 0;
	audioPlayer.duration = 0;
	audioPlayer.destroy();
	resetLibraryDataForTests();
	document.body.replaceChildren();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

describe('NowPlaying and PlayerBar share playback presentation', () => {
	it.each(
		SURFACES.flatMap((surface) => [
			...(surface.provesBuilding
				? [
						{
							surface,
							surfaceName: surface.name,
							notice: 'building' as const,
							busy: 'true',
							expectLoadingWord: true
						}
					]
				: []),
			{
				surface,
				surfaceName: surface.name,
				notice: 'awaiting-network' as const,
				busy: 'true',
				expectLoadingWord: false
			},
			{
				surface,
				surfaceName: surface.name,
				notice: 'gave-up-on-network' as const,
				busy: 'false',
				expectLoadingWord: false
			}
		])
	)(
		'$surfaceName names waitingSong, hides old cover, and matches transport during $notice',
		async ({ surface, notice, busy, expectLoadingWord }) => {
			await surface.mount();
			playStartNotice.set(notice);
			setPendingStart({ albumId: 'a1', songId: 's1', song: STARTING_SONG });
			await tick();

			expect({
				title: surface.title(),
				cover: surface.coverSrc(),
				busy: playButton(target).getAttribute('aria-busy'),
				label: playButton(target).getAttribute('aria-label'),
				loadingWord: target.textContent?.includes(words['player.loading'])
			}).toEqual({
				title: STARTING_SONG.songTitle,
				cover: null,
				busy,
				label: words['transport.pause'],
				loadingWord: expectLoadingWord
			});

			playStartNotice.set('idle');
			setPendingStart(null);
			await tick();

			expect({ title: surface.title(), cover: surface.coverSrc() }).toEqual({
				title: LOADED_TITLE,
				cover: surface.expectedCover
			});
		}
	);

	it('NowPlaying zeroes timeline and disables seek slider during pending and blocked starts', async () => {
		const loaded = audioPlayer.current;
		const otherSong = makeSong({ ...queuedSongDefaults(), id: 's8', title: 'Later Song' });
		queueContext.set({
			type: 'library',
			takes: [
				...(loaded ? [loaded] : []),
				makePlayback(makeGeneration({ ...genDefaults, id: 'g8', song_id: 's8' }), otherSong)
			]
		});
		await SURFACES[0].mount();
		const times = () =>
			[...target.querySelectorAll('.progress-times .time')].map((el) => el.textContent?.trim());
		const seekDisabled = () => target.querySelector<HTMLInputElement>('.seek-input')?.disabled;
		const queueMarks = () => target.querySelectorAll('.queue-row[aria-current="true"]').length;

		expect({ times: times(), seekDisabled: seekDisabled(), queueMarks: queueMarks() }).toEqual({
			times: ['0:42', '3:00'],
			seekDisabled: false,
			queueMarks: 1
		});

		playStartNotice.set('building');
		setPendingStart({ albumId: 'a1', songId: 's1', song: STARTING_SONG });
		await tick();
		expect({ times: times(), seekDisabled: seekDisabled(), queueMarks: queueMarks() }).toEqual({
			times: ['0:00', '0:00'],
			seekDisabled: true,
			queueMarks: 0
		});

		setPendingStart(null);
		playStartNotice.set('blocked');
		await tick();
		expect({ times: times(), seekDisabled: seekDisabled(), queueMarks: queueMarks() }).toEqual({
			times: ['0:00', '0:00'],
			seekDisabled: true,
			queueMarks: 0
		});
	});

	it.each(SURFACES.map((surface) => ({ surface, surfaceName: surface.name })))(
		'$surfaceName clears old take on blocked start, shows startBlocked, and retries via playIdleStart',
		async ({ surface }) => {
			const playIdleStart = vi.spyOn(playerStore, 'playIdleStart').mockResolvedValue();
			const toggle = vi.spyOn(audioPlayer, 'toggle').mockImplementation(() => {});
			await surface.mount();

			playStartNotice.set('blocked');
			await tick();

			expect({
				title: surface.title(),
				cover: surface.coverSrc(),
				label: playButton(target).getAttribute('aria-label'),
				disabled: playButton(target).disabled
			}).toEqual({
				title: words['player.startBlocked'],
				cover: null,
				label: words['transport.play'],
				disabled: false
			});

			playButton(target).click();
			await tick();

			expect(playIdleStart).toHaveBeenCalledOnce();
			expect(toggle).not.toHaveBeenCalled();
		}
	);

	it.each(SURFACES.map((surface) => ({ surface, surfaceName: surface.name })))(
		'$surfaceName tries retryLastPlayIntent before audioPlayer.toggle on an active take',
		async ({ surface }) => {
			const retry = vi.spyOn(playerStore, 'retryLastPlayIntent').mockResolvedValue(true);
			const toggle = vi.spyOn(audioPlayer, 'toggle').mockImplementation(() => {});
			await surface.mount();

			playButton(target).click();
			await Promise.resolve();
			await tick();

			expect(retry).toHaveBeenCalledOnce();
			expect(toggle).not.toHaveBeenCalled();

			retry.mockResolvedValue(false);
			playButton(target).click();
			await Promise.resolve();
			await tick();

			expect(toggle).toHaveBeenCalledOnce();
		}
	);
});
