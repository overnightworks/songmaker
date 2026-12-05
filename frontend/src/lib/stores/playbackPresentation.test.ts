import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { albumList, resetLibraryDataForTests, songList } from '#lib/stores/libraryData.ts';
import { isSongShown, playbackPresentation } from '#lib/stores/playbackPresentation.ts';
import * as playerStore from '#lib/stores/player.ts';
import { playStartNotice, setPendingStart } from '#lib/stores/playStartState.ts';
import { queueContext } from '#lib/stores/queue.ts';
import { makeAlbum, makeGeneration, makeSong } from '#lib/test-utils/factories.ts';
import {
	genDefaults,
	loadPausedTakeOfAnotherAlbum,
	makePlayback,
	queuedSongDefaults
} from '#lib/test-utils/queue-scenarios.ts';
import { words } from '#lib/words/en.ts';

const STARTING_SONG = { songTitle: 'Opening Move', artist: 'Artist', albumTitle: 'Nachtstrom' };

function readPresentation() {
	return get(playbackPresentation)();
}

beforeEach(() => {
	vi.stubGlobal('Audio', vi.fn());
	queueContext.set({ type: 'library' });
	playStartNotice.set('idle');
	setPendingStart(null);
	albumList.set([]);
	songList.set([]);
});

afterEach(() => {
	setPendingStart(null);
	playStartNotice.set('idle');
	audioPlayer.current = null;
	audioPlayer.currentTime = 0;
	audioPlayer.duration = 0;
	audioPlayer.status = 'idle';
	audioPlayer.destroy();
	resetLibraryDataForTests();
	queueContext.set({ type: 'library' });
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

describe('playbackPresentation', () => {
	it('derives shownTake, timeline, covers, and song resolution for an active take', () => {
		const album = makeAlbum({
			id: 'a9',
			title: 'Earlier Album',
			cover: { card: '/covers/a9-card.webp', detail: '/covers/a9-detail.webp' }
		});
		const song = makeSong({
			...queuedSongDefaults(),
			id: 's9',
			album_id: 'a9',
			title: 'Earlier Song'
		});
		albumList.set([album]);
		songList.set([song]);
		audioPlayer.current = makePlayback(
			makeGeneration({ ...genDefaults, id: 'g9', song_id: 's9' }),
			song
		);
		audioPlayer.status = 'playing';
		audioPlayer.currentTime = 42;
		audioPlayer.duration = 180;

		const vm = readPresentation();
		expect({
			shownSongId: vm.shownTake?.songId,
			waitingSong: vm.waitingSong,
			blockedNotice: vm.blockedNotice,
			transport: vm.transport,
			currentTime: vm.currentTime,
			duration: vm.duration,
			playingAlbumId: vm.playingAlbumId,
			coverUrl: vm.coverUrl,
			detailCoverUrl: vm.detailCoverUrl,
			isCurrentShown: get(isSongShown)('s9'),
			isOtherShown: get(isSongShown)('s1')
		}).toEqual({
			shownSongId: 's9',
			waitingSong: null,
			blockedNotice: null,
			transport: 'playing',
			currentTime: 42,
			duration: 180,
			playingAlbumId: 'a9',
			coverUrl: '/covers/a9-card.webp',
			detailCoverUrl: '/covers/a9-detail.webp',
			isCurrentShown: true,
			isOtherShown: false
		});
	});

	it.each([
		{
			caseName: 'album has no cover',
			albums: [makeAlbum({ id: 'a9', cover: null })],
			songs: [makeSong({ ...queuedSongDefaults(), id: 's9', album_id: 'a9' })],
			expected: { coverUrl: null, detailCoverUrl: null }
		},
		{
			caseName: 'album is absent from albumList',
			albums: [],
			songs: [makeSong({ ...queuedSongDefaults(), id: 's9', album_id: 'a9' })],
			expected: { coverUrl: null, detailCoverUrl: null }
		},
		{
			caseName: 'song is absent from songList',
			albums: [
				makeAlbum({ id: 'a9', cover: { card: '/covers/card.webp', detail: '/covers/detail.webp' } })
			],
			songs: [],
			expected: { coverUrl: null, detailCoverUrl: null }
		}
	])('resolves cover URLs when $caseName', ({ albums, songs, expected }) => {
		albumList.set(albums);
		songList.set(songs);
		loadPausedTakeOfAnotherAlbum('Earlier Song');

		const vm = readPresentation();
		expect({ coverUrl: vm.coverUrl, detailCoverUrl: vm.detailCoverUrl }).toEqual(expected);
	});

	it.each([
		{ notice: 'building', expectedTransport: 'loading', expectedError: null },
		{ notice: 'awaiting-network', expectedTransport: 'recovering', expectedError: null },
		{
			notice: 'gave-up-on-network',
			expectedTransport: 'waiting-for-network',
			expectedError: words['transport.waitingForNetwork']
		}
	] as const)(
		'suppresses the superseded take, cover, timeline, and song mark during $notice',
		({ notice, expectedTransport, expectedError }) => {
			albumList.set([
				makeAlbum({
					id: 'a9',
					cover: { card: '/covers/a9-card.webp', detail: '/covers/a9-detail.webp' }
				})
			]);
			songList.set([makeSong({ ...queuedSongDefaults(), id: 's9', album_id: 'a9' })]);
			loadPausedTakeOfAnotherAlbum('Earlier Song');
			audioPlayer.currentTime = 42;
			audioPlayer.duration = 180;
			setPendingStart({ albumId: 'a1', songId: 's1', song: STARTING_SONG });
			playStartNotice.set(notice);

			const vm = readPresentation();
			expect({
				shownTake: vm.shownTake,
				waitingSong: vm.waitingSong,
				blockedNotice: vm.blockedNotice,
				transport: vm.transport,
				currentTime: vm.currentTime,
				duration: vm.duration,
				errorMsg: vm.errorMsg,
				coverUrl: vm.coverUrl,
				detailCoverUrl: vm.detailCoverUrl,
				isOldSongShown: get(isSongShown)('s9')
			}).toEqual({
				shownTake: null,
				waitingSong: STARTING_SONG,
				blockedNotice: null,
				transport: expectedTransport,
				currentTime: 0,
				duration: 0,
				errorMsg: expectedError,
				coverUrl: null,
				detailCoverUrl: null,
				isOldSongShown: false
			});
		}
	);

	it('clears the superseded take, cover, timeline, transport, and song mark when start is blocked', () => {
		albumList.set([
			makeAlbum({
				id: 'a9',
				cover: { card: '/covers/a9-card.webp', detail: '/covers/a9-detail.webp' }
			})
		]);
		songList.set([makeSong({ ...queuedSongDefaults(), id: 's9', album_id: 'a9' })]);
		loadPausedTakeOfAnotherAlbum('Earlier Song');
		audioPlayer.status = 'playing';
		audioPlayer.currentTime = 42;
		audioPlayer.duration = 180;
		playStartNotice.set('blocked');

		const vm = readPresentation();
		expect({
			shownTake: vm.shownTake,
			waitingSong: vm.waitingSong,
			blockedNotice: vm.blockedNotice,
			transport: vm.transport,
			currentTime: vm.currentTime,
			duration: vm.duration,
			coverUrl: vm.coverUrl,
			detailCoverUrl: vm.detailCoverUrl,
			isOldSongShown: get(isSongShown)('s9')
		}).toEqual({
			shownTake: null,
			waitingSong: null,
			blockedNotice: words['player.startBlocked'],
			transport: 'idle',
			currentTime: 0,
			duration: 0,
			coverUrl: null,
			detailCoverUrl: null,
			isOldSongShown: false
		});
	});

	it('togglePlay routes blocked and waiting starts to playIdleStart instead of toggling the old take', () => {
		loadPausedTakeOfAnotherAlbum('Earlier Song');
		const playIdleStart = vi.spyOn(playerStore, 'playIdleStart').mockResolvedValue();
		const toggle = vi.spyOn(audioPlayer, 'toggle').mockImplementation(() => {});

		playStartNotice.set('blocked');
		readPresentation().togglePlay();

		setPendingStart({ albumId: 'a1', songId: 's1', song: STARTING_SONG });
		playStartNotice.set('building');
		readPresentation().togglePlay();

		expect(playIdleStart).toHaveBeenCalledTimes(2);
		expect(toggle).not.toHaveBeenCalled();
	});

	it.each([
		{ retried: true, expectToggle: false },
		{ retried: false, expectToggle: true }
	])(
		'togglePlay on an active take checks retryLastPlayIntent ($retried) before toggling audioPlayer',
		async ({ retried, expectToggle }) => {
			loadPausedTakeOfAnotherAlbum('Earlier Song');
			const retry = vi.spyOn(playerStore, 'retryLastPlayIntent').mockResolvedValue(retried);
			const toggle = vi.spyOn(audioPlayer, 'toggle').mockImplementation(() => {});

			readPresentation().togglePlay();
			await Promise.resolve();

			expect(retry).toHaveBeenCalledOnce();
			expect(toggle).toHaveBeenCalledTimes(expectToggle ? 1 : 0);
		}
	);
});
