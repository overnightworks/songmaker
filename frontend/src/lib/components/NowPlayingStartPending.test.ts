import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { nowPlayingSurface } from '#lib/stores/player.ts';
import { playStartNotice, setPendingStart } from '#lib/stores/playStartState.ts';
import { loadPausedTakeOfAnotherAlbum } from '#lib/test-utils/queue-scenarios.ts';
import { words } from '#lib/words/en.ts';
import NowPlaying from './NowPlaying.svelte';

const LOADED_TITLE = 'Earlier Song';
const STARTING_SONG = { songTitle: 'Opening Move', artist: 'Artist', albumTitle: 'Nachtstrom' };

vi.mock('$app/navigation', async () =>
	(await import('#lib/test-utils/app-navigation.ts')).fakeAppNavigation()
);

let component: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

function shownTitle(): string | undefined {
	return target.querySelector('#now-playing-title')?.textContent?.trim();
}

beforeEach(() => {
	target = document.body.appendChild(document.createElement('div'));
	vi.stubGlobal('Audio', vi.fn());
	loadPausedTakeOfAnotherAlbum(LOADED_TITLE);
	nowPlayingSurface.set('full');
	const info = audioPlayer.current;
	if (!info) throw new Error('Expected a loaded take');
	component = mount(NowPlaying, { target, props: { info } });
});

afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	setPendingStart(null);
	playStartNotice.set('idle');
	nowPlayingSurface.set('closed');
	audioPlayer.destroy();
	document.body.replaceChildren();
	vi.unstubAllGlobals();
});

describe('NowPlaying while a tapped start has no take yet', () => {
	it('names the song loading with Loading in place of the take it silenced, until the start ends', async () => {
		playStartNotice.set('building');
		setPendingStart({ albumId: 'a1', songId: 's1', song: STARTING_SONG });
		await tick();

		expect({
			title: shownTitle(),
			loading: target.textContent?.includes(words['player.loading']),
			busy: target.querySelector('.play-btn')?.getAttribute('aria-busy')
		}).toEqual({ title: STARTING_SONG.songTitle, loading: true, busy: 'true' });

		playStartNotice.set('idle');
		setPendingStart(null);
		await tick();

		expect(shownTitle()).toBe(LOADED_TITLE);
	});
});
