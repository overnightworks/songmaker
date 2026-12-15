import { derived, get, writable, type Readable } from 'svelte/store';
import { describeFailure, NetworkError } from '#lib/api/fetch.ts';
import { fetchAlbums, fetchSongs } from '#lib/api/client.ts';
import type { LibraryListOptions } from '#lib/api/library.ts';
import type { AlbumItem, GenerationItem, SongItem } from '#lib/api/types.ts';
import { LIBRARY_ALBUM_PAGE_SIZE, LIBRARY_SONG_PAGE_SIZE } from '#lib/constants/library.ts';
import { pageText } from '#lib/utils/page-words.ts';
import { compareTitles } from '#lib/utils/recency.ts';
import { reloadWhileUnreachable } from './connectivity';
import { forgetWritten, restoreWritten } from './libraryWrite';

// The library's in-memory cache of every browsed album and song. Every
// surface that lists, filters, or mutates library data reads and writes
// through these two stores and the helpers below, so a take picked in one
// view is picked everywhere else without a refetch.
export const albumList = writable<AlbumItem[]>([]);
export const songList = writable<SongItem[]>([]);

function retainRicherSong(current: SongItem | undefined, incoming: SongItem): SongItem {
	if (!current) return incoming;
	const generations =
		current.generations.length >= incoming.generations.length
			? current.generations
			: incoming.generations;
	return {
		...incoming,
		generations,
		generation_count: Math.max(
			current.generation_count,
			incoming.generation_count,
			generations.length
		)
	};
}

export function overlaySongList(existing: SongItem[], incoming: SongItem[]): SongItem[] {
	const current = new Map(existing.map((song) => [song.id, song]));
	return incoming.map((song) => retainRicherSong(current.get(song.id), song));
}

export function replaceSongInList(song: SongItem): void {
	songList.update((list) => list.map((s) => (s.id === song.id ? song : s)));
}

// Replace the song if the list already holds it, otherwise append it. A song opened
// directly (playlist, search, shared URL) is not in the list yet — only opening its
// album fills the list — so replaceSongInList alone would silently drop it.
export function upsertSongInList(song: SongItem): void {
	songList.update((list) =>
		list.some((s) => s.id === song.id)
			? list.map((s) => (s.id === song.id ? song : s))
			: [...list, song]
	);
}

const albumSongLoads = new Map<string, Promise<void>>();
let albumSongsGeneration = 0;

export function cancelAlbumSongLoads(): void {
	albumSongsGeneration += 1;
	albumSongLoads.clear();
}

// 'unreachable' is a load the network swallowed: the offline strip or the
// bounded backoff says so, and the album's songs load again by themselves;
// 'failed' is a refusal, named by albumSongsLoadFailure with its Retry.
export type AlbumSongsLoadStatus = 'idle' | 'loading' | 'unreachable' | 'failed';

export const albumSongsLoad = writable<Readonly<Record<string, AlbumSongsLoadStatus>>>({});

const albumSongsReloads = new Map<string, ReturnType<typeof reloadWhileUnreachable>>();

function albumSongsReloadsFor(albumId: string): ReturnType<typeof reloadWhileUnreachable> {
	let reloads = albumSongsReloads.get(albumId);
	if (reloads === undefined) {
		reloads = reloadWhileUnreachable(() => void loadSongsForAlbum(albumId));
		albumSongsReloads.set(albumId, reloads);
	}
	return reloads;
}

/**
 * The failure a surface names about an album's songs, or null while there is
 * none to name (#1118): the reload owner's answer, quiet again while a load
 * is under way.
 */
export function albumSongsLoadFailure(albumId: string): Readable<string | null> {
	return derived([albumSongsLoad, albumSongsReloadsFor(albumId).loadFailure], ([load, failure]) =>
		load[albumId] === 'loading' ? null : failure
	);
}

function setAlbumSongsLoad(albumId: string, status: AlbumSongsLoadStatus): void {
	albumSongsLoad.update((state) => ({ ...state, [albumId]: status }));
}

// A caller that joins a load under way gets the same settled load as the
// caller that started it: a refusal is named on `albumSongsLoad`, never thrown
// at whoever asked second -- a Back whose apply joined the load the song it
// left had started would otherwise fail the library's whole snapshot (#1267).
export function loadSongsForAlbum(albumId: string): Promise<void> {
	const inflight = albumSongLoads.get(albumId);
	if (inflight !== undefined) return inflight;
	const load = settleAlbumSongsLoad(albumId);
	albumSongLoads.set(albumId, load);
	return load;
}

async function settleAlbumSongsLoad(albumId: string): Promise<void> {
	const generation = albumSongsGeneration;
	setAlbumSongsLoad(albumId, 'loading');
	try {
		await mergeSongsOfAlbum(albumId, generation);
		if (generation !== albumSongsGeneration) return;
		albumSongsReloads.get(albumId)?.stop();
		setAlbumSongsLoad(albumId, 'idle');
	} catch (err) {
		if (generation !== albumSongsGeneration) return;
		albumSongsReloadsFor(albumId).nameLoadFailure(err, pageText('albumPage.songsLoadFailed'));
		setAlbumSongsLoad(albumId, err instanceof NetworkError ? 'unreachable' : 'failed');
	} finally {
		if (generation === albumSongsGeneration) albumSongLoads.delete(albumId);
	}
}

async function mergeSongsOfAlbum(albumId: string, generation: number): Promise<void> {
	let offset = 0;
	const collected: SongItem[] = [];
	for (;;) {
		const page = await fetchSongs(albumId, offset, LIBRARY_SONG_PAGE_SIZE);
		if (generation !== albumSongsGeneration) return;
		collected.push(...page.items);
		offset += page.items.length;
		if (!page.has_more || page.items.length === 0) break;
	}
	if (generation !== albumSongsGeneration) return;
	songList.update((list) => mergeAlbumSongs(list, collected));
}

export function albumSongsErrorMessage(err: unknown): string {
	return describeFailure(err, pageText('albumPage.songsLoadFailed'));
}

function mergeAlbumSongs(list: SongItem[], incoming: SongItem[]): SongItem[] {
	let next = list;
	for (const song of incoming) {
		const merged = retainRicherSong(
			next.find((item) => item.id === song.id),
			song
		);
		next = next.some((item) => item.id === merged.id)
			? next.map((item) => (item.id === merged.id ? merged : item))
			: [...next, merged];
	}
	return next;
}

export function updateSongInList(songId: string, updater: (s: SongItem) => SongItem): void {
	songList.update((list) => list.map((s) => (s.id === songId ? updater(s) : s)));
}

export function addSongToList(song: SongItem): void {
	songList.update((list) => [...list, song]);
}

export function removeSongFromList(songId: string): void {
	forgetWritten('song', songId);
	songList.update((list) => list.filter((s) => s.id !== songId));
}

export function removeSongsForAlbum(albumId: string): void {
	forgetWritten('album', albumId);
	songList.update((list) => list.filter((s) => s.album_id !== albumId));
}

export function updateAlbumInList(albumId: string, updater: (a: AlbumItem) => AlbumItem): void {
	albumList.update((list) => list.map((a) => (a.id === albumId ? updater(a) : a)));
}

/** The one writer of an album's song count after a song moves in or out, is deleted or is restored. */
export function adjustAlbumSongCount(albumId: string, change: number): void {
	updateAlbumInList(albumId, (album) => ({
		...album,
		song_count: Math.max(0, album.song_count + change)
	}));
}

export function removeAlbumFromList(albumId: string): void {
	albumList.update((list) => list.filter((a) => a.id !== albumId));
}

export function addAlbumToList(album: AlbumItem): void {
	void restoreWritten('album', [album.id]);
	albumList.update((list) => {
		if (list.some((a) => a.id === album.id)) return list;
		return [...list, album].sort((a, b) => compareTitles(a.title, b.title));
	});
}

// 'unreachable' is a load the network swallowed, 'error' one the server
// refused; either keeps the albums already listed. Whether it runs again by
// itself and what it says are allAlbumsReloads' answer, so the state holds
// no words of its own.
interface AllAlbumsLoadState {
	status: 'idle' | 'loading' | 'ready' | 'error' | 'unreachable';
	error: null;
}

// Tracks a route-independent full load of every album, for surfaces (the
// rail, the library wall) that need the complete list regardless of which
// library page is open. loadLibraryBrowse() keeps paginating and resetting
// albumList for the active browse view -- this loader never .set()s a single
// page, or the two would repeatedly kick each other's results out of the
// store: ensureAllAlbumsLoaded merges into the list, and only the gap re-read
// (rereadAllAlbums) replaces it, with the complete fetched set.
export const allAlbumsLoad = writable<AllAlbumsLoadState>({ status: 'idle', error: null });

let allAlbumsInflight: Promise<boolean> | null = null;
// A gap re-read the network swallowed still owes its replace until a load
// succeeds: whichever load runs first once back online -- the wall's own
// catch-up merge or the reload -- reads every album and replaces the list,
// so one deleted on another device cannot survive a merge.
let replaceOwed = false;
const allAlbumsReloads = reloadWhileUnreachable(() => {
	void loadAllAlbums({ replace: false });
});

/**
 * The failure a surface names about the full album load, or null while there
 * is none to name (#1107): the reload owner's answer, quiet again while a
 * load is under way.
 */
export const allAlbumsLoadFailure: Readable<string | null> = derived(
	[allAlbumsLoad, allAlbumsReloads.loadFailure],
	([load, failure]) => (load.status === 'loading' ? null : failure)
);

export async function ensureAllAlbumsLoaded(): Promise<boolean> {
	if (get(allAlbumsLoad).status === 'ready') return true;
	return loadAllAlbums({ replace: false });
}

// A browse reset never removes an album, so after a stream gap one deleted or
// archived on another device would stay. Once a surface asked for every
// album, the snapshot that follows a gap reads them all again and the fresh
// set replaces the list; a read already under way began before the gap, so
// it finishes first.
export async function rereadAllAlbums(): Promise<boolean> {
	if (get(allAlbumsLoad).status === 'idle') return true;
	if (allAlbumsInflight !== null) await allAlbumsInflight;
	return loadAllAlbums({ replace: true });
}

// A browse reset reads only the first album page (history navigation and a
// stream reconnect run one). Once a surface asked for every album, that page
// refreshes the albums it holds and the rest stay, so neither the rail nor
// the wall shrinks to one page and no navigation reads every album again.
export function resetAlbumList(firstPage: AlbumItem[]): void {
	if (get(allAlbumsLoad).status === 'idle') {
		albumList.set(firstPage);
		return;
	}
	albumList.update((current) => refreshAlbums(current, firstPage));
}

function refreshAlbums(current: AlbumItem[], fresh: AlbumItem[]): AlbumItem[] {
	const freshById = new Map(fresh.map((album) => [album.id, album]));
	const currentIds = new Set(current.map((album) => album.id));
	return [
		...fresh.filter((album) => !currentIds.has(album.id)),
		...current.map((album) => freshById.get(album.id) ?? album)
	];
}

// The one place that pages the album list to its end, for the rail's full
// load and for the pickers that need every album of a kind.
export async function fetchEveryAlbum(options?: LibraryListOptions): Promise<AlbumItem[]> {
	const collected: AlbumItem[] = [];
	for (;;) {
		const page = await fetchAlbums(collected.length, LIBRARY_ALBUM_PAGE_SIZE, options);
		collected.push(...page.items);
		if (!page.has_more || page.items.length === 0) return collected;
	}
}

function loadAllAlbums({ replace }: { replace: boolean }): Promise<boolean> {
	if (allAlbumsInflight !== null) return allAlbumsInflight;
	replaceOwed ||= replace;
	const combine = replaceOwed ? replaceWithFetched : mergeFetchedAlbums;
	allAlbumsLoad.set({ status: 'loading', error: null });
	allAlbumsInflight = (async () => {
		try {
			const collected = await fetchEveryAlbum();
			albumList.update((current) => combine(current, collected));
			replaceOwed = false;
			allAlbumsReloads.stop();
			allAlbumsLoad.set({ status: 'ready', error: null });
			return true;
		} catch (err) {
			allAlbumsReloads.nameLoadFailure(err, pageText('rail.libraryLoadError'), {
				withholdServerDetail: true
			});
			allAlbumsLoad.set({
				status: err instanceof NetworkError ? 'unreachable' : 'error',
				error: null
			});
			return false;
		} finally {
			allAlbumsInflight = null;
		}
	})();
	return allAlbumsInflight;
}

// Existing entries win on a conflicting id, matching loadLibraryBrowse's
// load-more merge -- an album added or refreshed elsewhere while this fetch
// was in flight (e.g. by the grid) must survive, not get overwritten by a
// page fetched before that update happened.
function mergeFetchedAlbums(current: AlbumItem[], fetched: AlbumItem[]): AlbumItem[] {
	const currentIds = new Set(current.map((album) => album.id));
	const newOnes = fetched.filter((album) => !currentIds.has(album.id));
	return [...current, ...newOnes];
}

function replaceWithFetched(_current: AlbumItem[], fetched: AlbumItem[]): AlbumItem[] {
	return fetched;
}

export function addSongsToList(songs: SongItem[]): void {
	void restoreWritten(
		'song',
		songs.map((song) => song.id)
	);
	if (songs.length === 0) return;
	songList.update((list) => {
		const existingIds = new Set(list.map((s) => s.id));
		const newOnes = songs.filter((s) => !existingIds.has(s.id));
		return [...list, ...newOnes];
	});
}

export function updateGenerationInList(
	genId: string,
	updater: (g: GenerationItem) => GenerationItem
): void {
	songList.update((songs) =>
		songs.map((song) => ({
			...song,
			generations: song.generations.map((g) => (g.id === genId ? updater(g) : g))
		}))
	);
}

export function removeGenerationFromSong(songId: string, genId: string): void {
	updateSongInList(songId, (s) => {
		const removedWasPicked = s.generations.some((g) => g.id === genId && g.is_picked);
		return {
			...s,
			generations: s.generations.filter((g) => g.id !== genId),
			generation_count: s.generation_count - 1,
			has_pick: s.has_pick && !removedWasPicked
		};
	});
}

export function resetLibraryDataForTests(): void {
	cancelAlbumSongLoads();
	allAlbumsReloads.stop();
	for (const reloads of albumSongsReloads.values()) reloads.stop();
	albumSongsReloads.clear();
	albumSongsLoad.set({});
	allAlbumsInflight = null;
	replaceOwed = false;
	allAlbumsLoad.set({ status: 'idle', error: null });
}
