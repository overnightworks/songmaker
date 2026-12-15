import {
	makeAlbum as album,
	makeSong as song,
	makeSongSummary as searchSong
} from '#lib/test-utils/factories.ts';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

import { deferred } from '#lib/test-utils/deferred.ts';
import type { AlbumItem, SongItem } from '#lib/api/types.ts';
import { ApiError, NetworkError } from '#lib/api/fetch.ts';
import {
	albumList,
	allAlbumsLoad,
	ensureAllAlbumsLoaded,
	songList
} from '#lib/stores/libraryData.ts';
import { selectedSongId } from '#lib/stores/player.ts';

const searchLibrary = vi.fn();
const fetchAlbums = vi.fn();
const fetchSongs = vi.fn();

vi.mock('#lib/api/library.ts', () => ({
	searchLibrary: (...args: unknown[]) => searchLibrary(...args),
	fetchLibraryWrite: async () => ({ items: [] })
}));
vi.mock('#lib/api/albums.ts', () => ({
	fetchAlbums: (...args: unknown[]) => fetchAlbums(...args)
}));
vi.mock('#lib/api/songs.ts', () => ({
	fetchSongs: (...args: unknown[]) => fetchSongs(...args)
}));

import {
	applySyncedSong,
	forgetSyncedSong,
	librarySearch,
	searchQuery,
	libraryBrowse,
	listLoadedSongIds,
	watchLoadedSongIds,
	loadLibraryBrowse,
	resetLibrarySearchForTests,
	restoreLibraryBrowse,
	restoreLibrarySearch
} from './librarySearch';

beforeEach(() => {
	vi.useFakeTimers();
	searchLibrary.mockReset();
	fetchAlbums.mockReset();
	fetchSongs.mockReset();
	resetLibrarySearchForTests();
	searchQuery.set('');
	selectedSongId.set(null);
	albumList.set([album({ id: 'a-local', title: 'Local Album' })]);
	songList.set([song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 })]);
});

afterEach(() => {
	vi.useRealTimers();
	selectedSongId.set(null);
	resetLibrarySearchForTests();
	allAlbumsLoad.set({ status: 'idle', error: null });
});

describe('restoreLibrarySearch', () => {
	it('restoreLibrarySearch replays pages until the saved count is loaded', async () => {
		searchLibrary
			.mockResolvedValueOnce({
				items: [{ type: 'album', album: album() }],
				next_cursor: 'cursor-1',
				has_more: true
			})
			.mockResolvedValueOnce({
				items: [{ type: 'album', album: album({ id: 'a2', title: 'Catalog 2' }) }],
				next_cursor: null,
				has_more: false
			});
		await restoreLibrarySearch('Catalog', 'newest', 2);
		expect(searchLibrary).toHaveBeenCalledTimes(2);
		expect(get(librarySearch).items).toHaveLength(2);
	});
});

describe('a failed search or browse', () => {
	const failures = [
		{
			failure: 'a network failure',
			err: new NetworkError('/api/library/search', new TypeError('Failed to fetch'))
		},
		{
			failure: 'a server answer without a reason',
			err: new ApiError(500, '', '/api/library/search')
		},
		{
			failure: 'a server reason',
			err: new ApiError(422, 'Query too long', '/api/library/search')
		}
	];

	it.each(failures)('ends in the error status on $failure of a search', async ({ err }) => {
		searchLibrary.mockRejectedValueOnce(err);
		await restoreLibrarySearch('Catalog', 'newest', 1);
		expect(get(librarySearch)).toMatchObject({ status: 'error' });
	});

	it.each(failures)('ends in the error status on $failure of a browse', async ({ err }) => {
		fetchAlbums.mockRejectedValueOnce(err);
		fetchSongs.mockResolvedValueOnce({ items: [], total: 0, offset: 0, has_more: false });
		expect(await loadLibraryBrowse({ reset: true })).toBe(false);
		expect(get(libraryBrowse)).toMatchObject({ status: 'error' });
	});
});

describe('restoreLibraryBrowse', () => {
	it('replays pages until the saved offsets are loaded', async () => {
		fetchAlbums
			.mockResolvedValueOnce({
				items: [album()],
				total: 2,
				offset: 0,
				limit: 50,
				has_more: true
			})
			.mockResolvedValueOnce({
				items: [album({ id: 'a2', title: 'Second' })],
				total: 2,
				offset: 1,
				limit: 50,
				has_more: false
			});
		fetchSongs
			.mockResolvedValueOnce({
				items: [song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 })],
				total: 1,
				offset: 0,
				limit: 200,
				has_more: false
			})
			.mockResolvedValueOnce({
				items: [],
				total: 1,
				offset: 1,
				limit: 200,
				has_more: false
			});
		await restoreLibraryBrowse('newest', 2, 1);
		expect(fetchAlbums).toHaveBeenCalledTimes(2);
		expect(get(libraryBrowse).albumOffset).toBe(2);
		expect(get(albumList).map((item) => item.id)).toEqual(['a1', 'a2']);
	});

	it('stops paging a resource once it is exhausted even if the other target remains', async () => {
		fetchAlbums.mockResolvedValue({
			items: [album()],
			total: 1,
			offset: 0,
			limit: 50,
			has_more: false
		});
		fetchSongs
			.mockResolvedValueOnce({
				items: [song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 })],
				total: 1,
				offset: 0,
				limit: 200,
				has_more: false
			})
			.mockResolvedValueOnce({
				items: [],
				total: 1,
				offset: 1,
				limit: 200,
				has_more: false
			});
		await restoreLibraryBrowse('newest', 50, 1);
		expect(fetchAlbums).toHaveBeenCalledTimes(1);
		expect(fetchSongs).toHaveBeenCalledTimes(1);
	});
});

describe('loadLibraryBrowse', () => {
	it('does not let a superseded browse response replace the later page', async () => {
		let resolveFirstAlbums:
			((value: { items: AlbumItem[]; has_more: boolean }) => void) | undefined;
		let resolveFirstSongs: ((value: { items: SongItem[]; has_more: boolean }) => void) | undefined;
		fetchAlbums
			.mockImplementationOnce(
				() =>
					new Promise((resolve) => {
						resolveFirstAlbums = resolve;
					})
			)
			.mockResolvedValueOnce({
				items: [album({ id: 'new-album' })],
				has_more: false
			});
		fetchSongs
			.mockImplementationOnce(
				() =>
					new Promise((resolve) => {
						resolveFirstSongs = resolve;
					})
			)
			.mockResolvedValueOnce({
				items: [
					song({
						album_id: 'a-local',
						album_title: 'Local Album',
						generation_count: 0,
						id: 'new-song'
					})
				],
				has_more: false
			});

		const first = loadLibraryBrowse({ reset: true });
		await loadLibraryBrowse({ reset: true });
		resolveFirstAlbums?.({
			items: [album({ id: 'old-album' })],
			has_more: false
		});
		resolveFirstSongs?.({
			items: [
				song({
					album_id: 'a-local',
					album_title: 'Local Album',
					generation_count: 0,
					id: 'old-song'
				})
			],
			has_more: false
		});

		expect(await first).toBe(false);
		expect(get(albumList).map((item) => item.id)).toEqual(['new-album']);
		expect(get(songList).map((item) => item.id)).toEqual(['new-song']);
	});

	it('keeps browse offsets independent of songs appended from search', async () => {
		fetchAlbums.mockResolvedValue({
			items: [album({ id: 'a-page' })],
			total: 2,
			offset: 0,
			limit: 50,
			has_more: true
		});
		fetchSongs.mockResolvedValue({
			items: [
				song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0, id: 's-page' })
			],
			total: 2,
			offset: 0,
			limit: 200,
			has_more: true
		});
		await loadLibraryBrowse({ reset: true });
		expect(get(libraryBrowse).songOffset).toBe(1);

		songList.update((songs) => [
			...songs,
			song({
				album_id: 'a-local',
				album_title: 'Local Album',
				generation_count: 0,
				id: 's-search-only'
			})
		]);
		fetchAlbums.mockResolvedValue({
			items: [],
			total: 2,
			offset: 1,
			limit: 50,
			has_more: false
		});
		fetchSongs.mockResolvedValue({
			items: [
				song({
					album_id: 'a-local',
					album_title: 'Local Album',
					generation_count: 0,
					id: 's-page-2'
				})
			],
			total: 2,
			offset: 1,
			limit: 200,
			has_more: false
		});
		await loadLibraryBrowse({ reset: false });
		expect(fetchSongs).toHaveBeenLastCalledWith(undefined, 1, expect.any(Number), {
			sort: 'newest'
		});
		expect(get(libraryBrowse).songOffset).toBe(2);
	});

	it('keeps every album after a reset once a surface asked for the complete set, refreshing only the first page', async () => {
		const pages: Record<number, { items: AlbumItem[]; hasMore: boolean }> = {
			0: { items: [album({ id: 'a-1', title: 'First' })], hasMore: true },
			1: { items: [album({ id: 'a-2', title: 'Second' })], hasMore: false }
		};
		fetchAlbums.mockImplementation((offset: number) =>
			Promise.resolve({
				items: pages[offset].items,
				total: 2,
				offset,
				limit: 50,
				has_more: pages[offset].hasMore
			})
		);
		fetchSongs.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200, has_more: false });
		albumList.set([]);
		await ensureAllAlbumsLoaded();
		pages[0] = {
			items: [
				album({ id: 'a-new', title: 'Made elsewhere' }),
				album({ id: 'a-1', title: 'Renamed' })
			],
			hasMore: true
		};

		await loadLibraryBrowse({ reset: true });
		await ensureAllAlbumsLoaded();

		expect(get(albumList).map((item) => [item.id, item.title])).toEqual([
			['a-new', 'Made elsewhere'],
			['a-1', 'Renamed'],
			['a-2', 'Second']
		]);
		expect(fetchAlbums).toHaveBeenCalledTimes(3);
	});

	it('keeps loaded generations when browse resets over a summary page', async () => {
		songList.set([
			song({
				album_id: 'a-local',
				album_title: 'Local Album',
				id: 's-page',
				generation_count: 1,
				generations: [
					{
						id: 'g1',
						song_id: 's-page',
						version_id: 'v1',
						version_number: 1,
						generation_number: 1,
						mp3_path: 'g1.mp3',
						wav_path: null,
						seed: 1,
						status: 'completed',
						is_archived: false,
						is_picked: false,
						is_kept: false,
						is_shared: false,
						share_slug: null,
						model_mode: 'sft',
						whisper_text: null,
						whisper_cues: null,
						version_lyrics: null,
						scores: null,
						generation_params: null,
						audio_duration_sec: null,
						created_at: '2026-01-01T00:00:00+00:00'
					}
				]
			})
		]);
		fetchAlbums.mockResolvedValue({
			items: [album()],
			total: 1,
			offset: 0,
			limit: 50,
			has_more: false
		});
		fetchSongs.mockResolvedValue({
			items: [
				song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0, id: 's-page' })
			],
			total: 1,
			offset: 0,
			limit: 200,
			has_more: false
		});
		await loadLibraryBrowse({ reset: true });
		expect(get(songList)[0].generations.map((item) => item.id)).toEqual(['g1']);
		expect(get(songList)[0].generation_count).toBe(1);
	});
});

describe('the album count after a synced delete or restore', () => {
	const albumCount = () => get(albumList).find((item) => item.id === 'a-local')?.song_count;

	beforeEach(() => {
		albumList.set([album({ id: 'a-local', title: 'Local Album', song_count: 3 })]);
	});

	it('drops by one when a listed song is deleted elsewhere', () => {
		forgetSyncedSong('s1');
		expect(albumCount()).toBe(2);
	});

	it('does not count a repeated delete event twice', () => {
		forgetSyncedSong('s1');
		forgetSyncedSong('s1');
		expect(albumCount()).toBe(2);
	});

	it('does not count a song that was never listed', () => {
		forgetSyncedSong('unlisted');
		expect(albumCount()).toBe(3);
	});

	it('returns by one when the deleted song is restored elsewhere, once', () => {
		const restored = song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 });
		forgetSyncedSong('s1');
		applySyncedSong(restored);
		applySyncedSong(restored);
		expect(albumCount()).toBe(3);
		expect(get(songList).map((item) => item.id)).toEqual(['s1']);
	});

	it('does not count an update of a song that was never deleted here', () => {
		applySyncedSong(song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 }));
		expect(albumCount()).toBe(3);
	});
});

describe('applySyncedSong', () => {
	it('updates selected and listed browse songs and loaded search hits', () => {
		const listed = song({
			album_id: 'a-local',
			album_title: 'Local Album',
			generation_count: 0,
			title: 'Listed'
		});
		const searchHit = searchSong({
			slug: 'local-only',
			album_id: 'a-local',
			album_title: 'Local Album',
			bpm: 120,
			audio_duration: 180,
			key_scale: 'Am',
			generation_params: null,
			generation_count: 0,
			share_slug: null,
			best_scores: null,
			best_rating: null,
			cover: null,
			id: 's-search',
			title: 'Search'
		});
		songList.set([listed]);
		selectedSongId.set('s1');
		librarySearch.set({
			q: 'Search',
			status: 'ready',
			items: [{ type: 'song', song: searchHit, album_id: 'a-local', album_title: 'Local Album' }],
			hasMore: false,
			nextCursor: null
		});
		applySyncedSong(
			song({
				album_id: 'a-local',
				album_title: 'Local Album',
				title: 'Listed Updated',
				generation_count: 2
			})
		);
		applySyncedSong(
			song({
				album_id: 'a-local',
				album_title: 'Local Album',
				id: 's-search',
				title: 'Search Updated',
				generation_count: 1
			})
		);
		expect(get(songList)[0].title).toBe('Listed Updated');
		expect(get(librarySearch).items[0]).toMatchObject({
			type: 'song',
			song: expect.objectContaining({ title: 'Search Updated' })
		});
		const firstHit = get(librarySearch).items[0];
		expect(firstHit?.type).toBe('song');
		if (firstHit?.type === 'song') {
			expect(firstHit.song).not.toHaveProperty('generations');
		}
		expect(listLoadedSongIds().sort()).toEqual(['s-search', 's1']);
	});

	it('1354_rule_20 forgetSyncedSong removes browse and search', () => {
		songList.set([
			song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 }),
			song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0, id: 's2' })
		]);
		librarySearch.set({
			q: 'Tide',
			status: 'ready',
			items: [
				{
					type: 'song',
					song: searchSong({
						slug: 'local-only',
						title: 'Local Only',
						album_id: 'a-local',
						album_title: 'Local Album',
						bpm: 120,
						audio_duration: 180,
						key_scale: 'Am',
						generation_params: null,
						generation_count: 0,
						share_slug: null,
						best_scores: null,
						best_rating: null,
						cover: null
					}),
					album_id: 'a1',
					album_title: 'Nachtstrom'
				}
			],
			hasMore: false,
			nextCursor: null
		});
		forgetSyncedSong('s1');
		expect(get(songList).map((item) => item.id)).toEqual(['s2']);
		expect(get(librarySearch).items).toEqual([]);
	});

	it('does not insert an unlisted unselected song into browse', () => {
		songList.set([song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0 })]);
		selectedSongId.set(null);
		applySyncedSong(
			song({
				album_id: 'a-local',
				album_title: 'Local Album',
				generation_count: 0,
				id: 's-other',
				title: 'Other'
			})
		);
		expect(get(songList).map((item) => item.id)).toEqual(['s1']);
	});

	it('watchLoadedSongIds notifies until unsubscribed', () => {
		const seen: number[] = [];
		const stop = watchLoadedSongIds(() => seen.push(1));
		expect(seen.length).toBeGreaterThanOrEqual(1);
		const afterSubscribe = seen.length;
		songList.set([
			song({ album_id: 'a-local', album_title: 'Local Album', generation_count: 0, id: 's-watch' })
		]);
		expect(seen.length).toBeGreaterThan(afterSubscribe);
		stop();
		const afterStop = seen.length;
		songList.set([]);
		selectedSongId.set('s-watch');
		expect(seen).toHaveLength(afterStop);
	});
});

const albumHit = (id: string) => ({ type: 'album' as const, album: album({ id }) });
const songHit = (id: string) => ({
	type: 'song' as const,
	song: searchSong({ id }),
	album_id: 'a1',
	album_title: 'Anfield'
});
const searchPage = (
	items: ReturnType<typeof albumHit | typeof songHit>[],
	nextCursor?: string
) => ({
	items,
	next_cursor: nextCursor ?? null,
	has_more: nextCursor !== undefined
});
const browsePage = <T>(items: T[], hasMore: boolean) => ({
	items,
	total: items.length,
	offset: 0,
	limit: 50,
	has_more: hasMore
});

describe('a search or browse that a newer one replaced', () => {
	const outcomes = [
		{ outcome: 'a reply', settle: 'resolve' },
		{ outcome: 'a failure', settle: 'reject' }
	] as const;

	it.each(outcomes)('drops $outcome of a superseded search', async ({ settle }) => {
		const first = deferred<ReturnType<typeof searchPage>>();
		searchLibrary
			.mockImplementationOnce(() => first.promise)
			.mockResolvedValueOnce(searchPage([songHit('s-new')]));

		const superseded = restoreLibrarySearch('Old', 'newest', 1);
		await restoreLibrarySearch('New', 'newest', 1);
		if (settle === 'resolve') first.resolve(searchPage([songHit('s-old')]));
		else first.reject(new Error('stale failure'));
		await superseded;

		expect(get(librarySearch)).toMatchObject({ q: 'New', status: 'ready' });
		expect(get(librarySearch).items.map((hit) => hit.type === 'song' && hit.song.id)).toEqual([
			's-new'
		]);
	});

	it('drops the failure of a superseded browse', async () => {
		const firstAlbums = deferred<ReturnType<typeof browsePage>>();
		fetchAlbums
			.mockImplementationOnce(() => firstAlbums.promise)
			.mockResolvedValueOnce(browsePage([album({ id: 'new-album' })], false));
		fetchSongs.mockResolvedValue(browsePage([], false));

		const superseded = loadLibraryBrowse({ reset: true });
		await loadLibraryBrowse({ reset: true });
		firstAlbums.reject(new Error('stale failure'));

		expect(await superseded).toBe(false);
		expect(get(libraryBrowse)).toMatchObject({ status: 'ready' });
		expect(get(albumList).map((item) => item.id)).toEqual(['new-album']);
	});
});

describe('restoring a browse scrolled far down', () => {
	it('keeps paging songs after the albums are done', async () => {
		fetchAlbums.mockResolvedValue(browsePage([album({ id: 'a-1' })], false));
		fetchSongs
			.mockResolvedValueOnce(browsePage([song({ id: 's-1' })], true))
			.mockResolvedValueOnce(browsePage([song({ id: 's-2' })], false));

		expect(await restoreLibraryBrowse('newest', 1, 2)).toBe(true);

		expect(get(libraryBrowse)).toMatchObject({ status: 'ready', songOffset: 2 });
		expect(get(songList).map((item) => item.id)).toEqual(['s-1', 's-2']);
	});

	it('stops at the first later page that fails', async () => {
		fetchAlbums
			.mockResolvedValueOnce(browsePage([album({ id: 'a-1' })], true))
			.mockRejectedValueOnce(new Error('page two failed'));
		fetchSongs.mockResolvedValue(browsePage([], false));

		expect(await restoreLibraryBrowse('newest', 5, 0)).toBe(false);

		expect(fetchAlbums).toHaveBeenCalledTimes(2);
		expect(get(libraryBrowse)).toMatchObject({ status: 'error' });
	});
});

describe('the loaded song ids', () => {
	it('name song hits and the browsed songs, never an album, when no song is selected', () => {
		songList.set([song({ id: 's-browsed' })]);
		librarySearch.set({
			q: 'Anfield',
			status: 'ready',
			items: [albumHit('a-hit'), songHit('s-hit')],
			hasMore: false,
			nextCursor: null
		});

		expect(listLoadedSongIds().sort()).toEqual(['s-browsed', 's-hit']);
	});
});

describe('a later page that repeats what is already shown', () => {
	it('adds only the search hits not shown yet, album hits included', async () => {
		searchLibrary
			.mockResolvedValueOnce(searchPage([albumHit('a-1'), songHit('s-1')], 'cursor-1'))
			.mockResolvedValueOnce(searchPage([albumHit('a-1'), songHit('s-1'), songHit('s-2')]));

		await restoreLibrarySearch('Anfield', 'newest', 3);

		expect(
			get(librarySearch).items.map((hit) => (hit.type === 'album' ? hit.album.id : hit.song.id))
		).toEqual(['a-1', 's-1', 's-2']);
	});

	it('adds only the browse items not shown yet', async () => {
		fetchAlbums
			.mockResolvedValueOnce(browsePage([album({ id: 'a-1' })], true))
			.mockResolvedValueOnce(browsePage([album({ id: 'a-1' }), album({ id: 'a-2' })], false));
		fetchSongs
			.mockResolvedValueOnce(browsePage([song({ id: 's-1' })], true))
			.mockResolvedValueOnce(browsePage([song({ id: 's-1' }), song({ id: 's-2' })], false));
		await loadLibraryBrowse({ reset: true });

		await loadLibraryBrowse({ reset: false });

		expect(get(albumList).map((item) => item.id)).toEqual(['a-1', 'a-2']);
		expect(get(songList).map((item) => item.id)).toEqual(['s-1', 's-2']);
	});
});
