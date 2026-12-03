import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { openCollection } from '#lib/stores/collection.ts';
import { albumList } from '#lib/stores/libraryData.ts';
import * as playerStore from '#lib/stores/player.ts';
import { playStartNotice, setPendingStart } from '#lib/stores/playStartState.ts';
import { queueContext } from '#lib/stores/queue.ts';
import { makeAlbum } from '#lib/test-utils/factories.ts';
import { loadPausedTakeOfAnotherAlbum } from '#lib/test-utils/queue-scenarios.ts';
import { words } from '#lib/words/en.ts';
import PlayerBar from './PlayerBar.svelte';

const TAPPED_SONG = { songTitle: 'Opening Move', artist: 'Artist', albumTitle: 'Nachtstrom' };

let component: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

function mountBar(): Promise<void> {
	component = mount(PlayerBar, { target });
	return tick();
}

function barPlayButton(): HTMLButtonElement {
	const button = target.querySelector<HTMLButtonElement>('.play-btn');
	if (!button) throw new Error('Expected a play control in the transport bar');
	return button;
}

beforeEach(() => {
	target = document.body.appendChild(document.createElement('div'));
	vi.stubGlobal('Audio', vi.fn());
	vi.stubGlobal(
		'matchMedia',
		vi.fn(() => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }))
	);
	queueContext.set({ type: 'library' });
	openCollection.set({ kind: 'album', id: 'a1' });
	albumList.set([makeAlbum({ id: 'a1', title: TAPPED_SONG.albumTitle })]);
});

afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	setPendingStart(null);
	playStartNotice.set('idle');
	audioPlayer.destroy();
	document.body.replaceChildren();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

describe('PlayerBar while a tapped start has no take yet', () => {
	it.each([
		{ loaded: 'no take', load: () => {} },
		{ loaded: 'a paused take', load: () => loadPausedTakeOfAnotherAlbum('Earlier Song') }
	])(
		'with $loaded loaded, the bar names the song loading with Loading and Pause',
		async ({ load }) => {
			load();
			setPendingStart({ albumId: 'a1', songId: 's1', song: TAPPED_SONG });
			playStartNotice.set('building');
			await mountBar();

			expect({
				title: target.querySelector('.track-title')?.textContent,
				detail: target.querySelector('.track-detail')?.textContent?.trim(),
				main: barPlayButton().getAttribute('aria-label'),
				spinner: barPlayButton().querySelector('.spinner') !== null
			}).toEqual({
				title: TAPPED_SONG.songTitle,
				detail: words['player.loading'],
				main: words['transport.pause'],
				spinner: true
			});
		}
	);

	it.each([
		{ loaded: 'no take', load: () => {} },
		{ loaded: 'a paused take', load: () => loadPausedTakeOfAnotherAlbum('Earlier Song') }
	])(
		'with $loaded loaded, a start the network blocked shows the one sentence and its Play runs the start again',
		async ({ load }) => {
			load();
			playStartNotice.set('blocked');
			const playIdleStart = vi.spyOn(playerStore, 'playIdleStart').mockResolvedValue();
			await mountBar();

			expect({
				sentences: [...target.querySelectorAll('.track-title, .track-detail')].map((line) =>
					line.textContent?.trim()
				),
				main: barPlayButton().getAttribute('aria-label')
			}).toEqual({ sentences: [words['player.startBlocked']], main: words['transport.play'] });
			expect(target.querySelector('.track-sentence')?.getAttribute('title')).toBe(
				words['player.startBlocked']
			);
			barPlayButton().click();
			expect(playIdleStart).toHaveBeenCalledOnce();
		}
	);
});
