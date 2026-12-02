import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { get } from 'svelte/store';
import { ApiError, NetworkError } from '#lib/api/fetch.ts';
import { fetchSong, fetchSongs } from '#lib/api/client.ts';
import type { SongItem } from '#lib/api/types.ts';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { makeSong } from '#lib/test-utils/factories.ts';
import {
	loadPausedTakeOfAnotherAlbum,
	queuedSongDefaults
} from '#lib/test-utils/queue-scenarios.ts';
import { songList } from './libraryData';
import {
	collectionTransport,
	playAlbum,
	playAlbumSong,
	playIdleStart,
	setShuffle,
	toggleOrStartCollection
} from './player';
import { pendingStart, playStartNotice, startingSongId, waitingStartOf } from './playStartState';
import { queueContext } from './queue';
import { toasts } from './toast';

vi.mock('$app/navigation', async () =>
	(await import('#lib/test-utils/app-navigation.ts')).fakeAppNavigation()
);

vi.mock('#lib/api/client.ts', () => ({
	fetchLibraryPoolQueue: vi.fn(),
	fetchPlaylist: vi.fn(),
	fetchSong: vi.fn(),
	fetchSongs: vi
		.fn()
		.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200, has_more: false }),
	fetchLastFailedGeneration: vi.fn().mockResolvedValue({ job: null })
}));

vi.mock('#lib/api/songs.ts', () => ({
	recordSongListen: vi.fn().mockResolvedValue(undefined)
}));

function takesUnreachable(): NetworkError {
	return new NetworkError('/api/songs/s1', new TypeError('Failed to fetch'));
}

beforeEach(() => {
	vi.mocked(fetchSong).mockReset();
	vi.spyOn(audioPlayer, 'load').mockImplementation((info) => {
		audioPlayer.current = info;
	});
	vi.spyOn(audioPlayer, 'preload').mockImplementation(() => {});
});

afterEach(() => {
	vi.clearAllMocks();
	vi.restoreAllMocks();
	audioPlayer.current = null;
	audioPlayer.status = 'idle';
	songList.set([]);
	queueContext.set({ type: 'library' });
	setShuffle(false);
});

describe('a tap on Play that has to fetch its takes first', () => {
	const TAPPED_TITLE = 'Tapped Song';
	const LOADED_TAKE_TITLE = 'Earlier Song';

	function seedUnreadTappedSong(): void {
		songList.set([makeSong({ ...queuedSongDefaults(), title: TAPPED_TITLE, generations: [] })]);
	}

	// A takes response that has not come yet; it settles when the test ends so
	// no later test joins a fetch that never answers.
	function slowTakesResponse(): PromiseWithResolvers<SongItem> {
		const takes = Promise.withResolvers<SongItem>();
		vi.mocked(fetchSong).mockReturnValueOnce(takes.promise);
		onTestFinished(async () => {
			takes.resolve(makeSong(queuedSongDefaults()));
			await takes.promise;
		});
		return takes;
	}

	beforeEach(() => {
		toasts.set([]);
		loadPausedTakeOfAnotherAlbum(LOADED_TAKE_TITLE);
		seedUnreadTappedSong();
	});

	afterEach(() => {
		const waiting = get(pendingStart);
		if (waiting) toggleOrStartCollection('album', waiting.albumId, null);
		playStartNotice.set('idle');
	});

	it('names the song loading on the control and the bar at once and silences the take before', async () => {
		const pause = vi.spyOn(audioPlayer, 'pause');
		const takes = slowTakesResponse();

		const start = playAlbumSong('a1', 's1');

		expect({
			notice: get(playStartNotice),
			named: waitingStartOf(get(playStartNotice), get(pendingStart))?.song.songTitle,
			songRow: get(startingSongId),
			header: get(collectionTransport)('album', 'a1'),
			paused: pause.mock.calls.length
		}).toEqual({
			notice: 'building',
			named: TAPPED_TITLE,
			songRow: 's1',
			header: { current: false, waiting: true, transport: 'loading' },
			paused: 1
		});

		takes.resolve(makeSong(queuedSongDefaults()));
		await start;

		expect(get(startingSongId)).toBeNull();
		expect(get(playStartNotice)).toBe('idle');
		expect(audioPlayer.current?.songId).toBe('s1');
	});

	it('withdraws the start when its pending control is pressed again', async () => {
		slowTakesResponse();
		void playAlbumSong('a1', 's1');

		toggleOrStartCollection('album', 'a1', null);

		expect({ notice: get(playStartNotice), pending: get(pendingStart) }).toEqual({
			notice: 'idle',
			pending: null
		});
	});

	it.each([
		{
			failure: 'times out',
			error: () => new NetworkError('/api/songs/s1', new Error('aborted'), 'timeout')
		},
		{ failure: 'is unreachable', error: () => takesUnreachable() }
	])(
		'ends in one bar sentence with no toast when the page is online and the start $failure, and Play retries it',
		async ({ error }) => {
			vi.mocked(fetchSong)
				.mockRejectedValueOnce(error())
				.mockResolvedValueOnce(makeSong(queuedSongDefaults()));

			await playAlbumSong('a1', 's1');

			expect({
				notice: get(playStartNotice),
				toasts: get(toasts),
				pending: get(pendingStart)
			}).toEqual({ notice: 'blocked', toasts: [], pending: null });

			await playIdleStart();

			expect(get(playStartNotice)).toBe('idle');
			expect(audioPlayer.current?.songId).toBe('s1');
		}
	);

	it('ends in the bar sentence with no toast when the page is online and the album tile cannot list its songs, and Play retries it', async () => {
		songList.set([]);
		vi.mocked(fetchSongs).mockRejectedValueOnce(takesUnreachable());
		vi.mocked(fetchSong).mockResolvedValueOnce(makeSong(queuedSongDefaults()));

		await playAlbum('a1');

		expect({
			notice: get(playStartNotice),
			toasts: get(toasts),
			pending: get(pendingStart)
		}).toEqual({ notice: 'blocked', toasts: [], pending: null });

		vi.mocked(fetchSongs).mockResolvedValueOnce({
			items: [makeSong({ ...queuedSongDefaults(), generations: [] })],
			total: 1,
			offset: 0,
			limit: 200,
			has_more: false
		});
		await playIdleStart();

		expect(audioPlayer.current?.songId).toBe('s1');
	});

	it('replaces the sentence of a blocked start when another start begins', async () => {
		vi.mocked(fetchSong).mockRejectedValueOnce(takesUnreachable());
		await playAlbumSong('a1', 's1');

		slowTakesResponse();
		void playAlbumSong('a1', 's1');

		expect(get(playStartNotice)).toBe('building');
	});

	it('leaves the first take playing and rejects nothing when gathering the rest of the album fails', async () => {
		const second = makeSong({
			...queuedSongDefaults(),
			id: 's2',
			track_number: 2,
			generations: [],
			generation_count: 1
		});
		songList.update((list) => [...list, second]);
		vi.mocked(fetchSong)
			.mockResolvedValueOnce(makeSong(queuedSongDefaults()))
			.mockRejectedValueOnce(new ApiError(500, 'Server error', '/api/songs/s2'));

		await expect(playAlbumSong('a1', 's1')).resolves.toBeUndefined();

		expect({ toasts: get(toasts), playing: audioPlayer.current?.songId }).toEqual({
			toasts: [],
			playing: 's1'
		});
	});
});
