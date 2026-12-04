// The + New song row at the end of an album's track list and the card it opens.

import { makeAlbum as album, makeSong as song } from '#lib/test-utils/factories.ts';
import { tick } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { resetConnectivityForTests } from '#lib/stores/connectivity.ts';
import { words } from '#lib/words/en.ts';
import { accessibleName } from '#lib/test-utils/accessible-name.ts';
import { describeBackClosesOverlay } from '#lib/test-utils/library-history.ts';
import { createButton, createSettled, field, type } from '#lib/test-utils/new-place-card.ts';
import { createComponentMount, requireElement } from './shell/rail-test-fixtures';
import { albumList, resetLibraryDataForTests, songList } from '#lib/stores/libraryData.ts';
import { selectedAlbumId } from '#lib/stores/player.ts';
import { openCollection } from '#lib/stores/collection.ts';

const createSong = vi.fn();

vi.mock('#lib/api/client.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/api/client.ts')>();
	return { ...actual, createSong: (...args: unknown[]) => createSong(...args) };
});
vi.mock('#lib/api/songs.ts', () => ({
	fetchSongs: vi
		.fn()
		.mockResolvedValue({ items: [], total: 0, offset: 0, limit: 200, has_more: false })
}));
vi.mock('#lib/api/albums.ts', async (importOriginal) => ({
	...(await importOriginal<typeof import('#lib/api/albums.ts')>()),
	fetchAlbumCoverSuggestions: async () => ({ job: null, suggestions: [] })
}));
vi.mock('#lib/stores/toast.ts', () => ({
	addToast: vi.fn(),
	addUndoToast: vi.fn(),
	dismissToast: vi.fn()
}));
vi.mock('#lib/stores/navigation.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/stores/navigation.ts')>();
	return { ...actual, selectSong: vi.fn() };
});

import AlbumDetailView from './AlbumDetailView.svelte';
import { selectSong } from '#lib/stores/navigation.ts';

const { render: renderDetail, cleanup } = createComponentMount(AlbumDetailView);

beforeEach(() => {
	albumList.set([album({ id: 'a-local', title: 'Night Drive' })]);
	songList.set([
		song({ id: 's-local', album_id: 'a-local', album_title: 'Night Drive', generation_count: 1 })
	]);
	selectedAlbumId.set('a-local');
	vi.mocked(selectSong).mockReset();
	createSong.mockReset();
});

afterEach(async () => {
	await cleanup();
	selectedAlbumId.set(null);
	albumList.set([]);
	songList.set([]);
	openCollection.set(null);
	resetConnectivityForTests();
	resetLibraryDataForTests();
});

describe('AlbumDetailView new song', () => {
	const { 'newSong.rowLabel': NEW_SONG_ROW, 'newSong.close': NEW_SONG_CLOSE } = words;
	const NEW_SONG_CARD = words['newSong.cardLabel']({ album: 'Night Drive' });

	function newSongRow(target: HTMLElement): HTMLButtonElement | null {
		const buttons = Array.from(target.querySelectorAll('button'));
		return buttons.find((button) => accessibleName(button) === NEW_SONG_ROW) ?? null;
	}

	function newSongCard(target: HTMLElement): HTMLFormElement | null {
		return target.querySelector<HTMLFormElement>(`form[aria-label="${NEW_SONG_CARD}"]`);
	}

	async function openNewSongCard(target: HTMLElement): Promise<HTMLFormElement> {
		newSongRow(target)?.click();
		await tick();
		const card = newSongCard(target);
		if (!card) throw new Error('Expected the new song card to open');
		return card;
	}

	function listItems(target: HTMLElement): Element[] {
		return Array.from(requireElement(target, '.item-list').children);
	}

	it('ends a filled track list with a quiet + New song row', async () => {
		const target = await renderDetail();

		const items = listItems(target);
		expect(items).toHaveLength(2);
		expect(items[0].querySelector('.song-row-title')?.textContent?.trim()).toBe('Local Only');
		expect(items[1].contains(newSongRow(target))).toBe(true);
	});

	it('says No songs yet. above the + New song row in an empty album', async () => {
		songList.set([]);
		const target = await renderDetail();

		expect(listItems(target).map((item) => item.textContent?.trim())).toEqual([
			words['albumPage.noSongs'],
			NEW_SONG_ROW
		]);
	});

	it('turns the row into the New song in <album> card in its place', async () => {
		const target = await renderDetail();

		await openNewSongCard(target);

		expect(newSongRow(target)).toBeNull();
		expect(listItems(target).at(-1)?.getAttribute('aria-label')).toBe(NEW_SONG_CARD);
	});

	it('creates the song in this album and opens it, folding the card away', async () => {
		createSong.mockResolvedValue(song({ id: 's-tide', album_id: 'a-local', title: 'Tidewater' }));
		const target = await renderDetail();
		const card = await openNewSongCard(target);

		type(field(card, words['newSong.titleLabel']), 'Tidewater');
		createButton(card).click();
		await createSettled(createSong);

		expect(createSong).toHaveBeenCalledWith({ title: 'Tidewater', album_id: 'a-local' });
		await vi.waitFor(() => expect(selectSong).toHaveBeenCalledWith('s-tide'));
		expect(newSongCard(target)).toBeNull();
	});

	it('× folds the card back into the row, holding the focus, and creates nothing', async () => {
		const target = await renderDetail();
		const card = await openNewSongCard(target);
		type(field(card, words['newSong.titleLabel']), 'Tidewater');

		card.querySelector<HTMLButtonElement>(`[aria-label="${NEW_SONG_CLOSE}"]`)?.click();
		await tick();

		expect(newSongCard(target)).toBeNull();
		expect(document.activeElement).toBe(newSongRow(target));
		expect(createSong).not.toHaveBeenCalled();
	});

	describeBackClosesOverlay({
		name: 'the new song card',
		render: renderDetail,
		open: async (target) => {
			await openNewSongCard(target);
		},
		isShown: (target) => newSongCard(target) !== null,
		afterBack: () => {
			expect(accessibleName(document.activeElement ?? document.body)).toBe(NEW_SONG_ROW);
			expect(createSong).not.toHaveBeenCalled();
		},
		closeWays: [
			{
				way: '×',
				close: (target) =>
					target.querySelector<HTMLButtonElement>(`[aria-label="${NEW_SONG_CLOSE}"]`)?.click()
			}
		]
	});
});
