import {
	makeGeneration as generation,
	makePlaylistDetail as playlistDetail,
	makePlaylistEntry as playlistEntry,
	makeSong as song
} from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { get } from 'svelte/store';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('$app/navigation', async () =>
	(await import('#lib/test-utils/app-navigation.ts')).fakeAppNavigation()
);

import { makeInfo, stubPlayerGlobals } from '#lib/services/audioPlayer-test-fixtures.ts';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { resetLibraryDataForTests, songList } from '#lib/stores/libraryData.ts';
import {
	closeNowPlaying,
	forgetSongGenerationLoadsForTests,
	nowPlayingDockable,
	nowPlayingSurface,
	openNowPlaying,
	playPlaylistEntryAndShowNowPlaying
} from '#lib/stores/player.ts';
import { queueContext } from '#lib/stores/queue.ts';
import { setDesktopNowPlayingSurface } from '#lib/stores/playbackSettings.ts';
import { words } from '#lib/words/en.ts';
import NowPlaying from './NowPlaying.svelte';

const layouts = ['full', 'docked', 'stacked'] as const;
type Layout = (typeof layouts)[number];

let mounted: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

beforeEach(() => stubPlayerGlobals());

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	document.documentElement.dataset.pointer = '';
	audioPlayer.current = null;
	audioPlayer.destroy();
	closeNowPlaying();
	nowPlayingDockable.set(false);
	setDesktopNowPlayingSurface('docked');
	queueContext.set({ type: 'library' });
	songList.set([]);
	resetLibraryDataForTests();
	forgetSongGenerationLoadsForTests();
	vi.unstubAllGlobals();
});

function arrangeLayout(layout: Layout): void {
	if (layout === 'stacked') document.documentElement.dataset.pointer = 'coarse';
	nowPlayingDockable.set(layout === 'docked');
}

async function mountNowPlaying(info = makeInfo()): Promise<void> {
	audioPlayer.current = info;
	target = document.createElement('div');
	document.body.append(target);
	mounted = mount(NowPlaying, { target, props: { info } });
	await tick();
	await tick();
}

async function openSurface(layout: Layout, { takeResolved = true } = {}): Promise<void> {
	arrangeLayout(layout);
	const take = generation();
	songList.set(takeResolved ? [song({ id: 's1', generations: [take] })] : []);
	openNowPlaying();
	if (layout === 'full') nowPlayingSurface.set('full');
	await mountNowPlaying(makeInfo({ generation: take }));
}

const queueRow = () => target.querySelector<HTMLButtonElement>('.mobile-panel-trigger');
const queueSheet = () => target.querySelector('.bottom-sheet');
const queues = () => target.querySelectorAll('.np-queue');

async function openSheetFromRow(): Promise<void> {
	queueRow()?.click();
	await tick();
}

describe('the Queue of Now Playing', () => {
	it.each(layouts)('stands without tabs on the %s surface', async (layout) => {
		await openSurface(layout);
		if (layout === 'stacked') await openSheetFromRow();

		expect(target.querySelector('[role="tablist"], [role="tab"], [role="tabpanel"]')).toBeNull();
		expect(queues()).toHaveLength(1);
	});

	it.each(layouts)('shows on the %s surface while the take is unresolved', async (layout) => {
		await openSurface(layout, { takeResolved: false });
		if (layout === 'stacked') await openSheetFromRow();

		expect(queues()).toHaveLength(1);
	});

	it('leaves the stacked sheet shut until the Queue row is tapped', async () => {
		await openSurface('stacked');

		expect(queueSheet()).toBeNull();
		expect(queues()).toHaveLength(0);
		expect(queueRow()?.textContent).toContain(words['nowPlaying.queueTab']);
	});

	it('leaves the stacked sheet shut when a rail playlist row opened Now Playing', async () => {
		arrangeLayout('stacked');
		const entries = [playlistEntry({ id: 'pe1', generation_id: 'g1' })];
		await playPlaylistEntryAndShowNowPlaying(playlistDetail({ entries, entry_count: 1 }), 0);
		expect(get(nowPlayingSurface)).toBe('full');

		await mountNowPlaying();

		expect(queueSheet()).toBeNull();
	});

	it('names the stacked sheet Queue, and its backdrop closes it', async () => {
		await openSurface('stacked');
		await openSheetFromRow();

		expect(queueSheet()?.getAttribute('aria-label')).toBe(words['nowPlaying.queueTab']);
		const closeQueue = words['nowPlaying.closeSheet']({ sheet: words['nowPlaying.queueTab'] });
		target.querySelector<HTMLButtonElement>(`button[aria-label="${closeQueue}"]`)?.click();
		await tick();

		expect(queueSheet()).toBeNull();
	});
});
