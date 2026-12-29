import { makeGeneration as generation, makeSong as song } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { GenerationItem } from '#lib/api/types.ts';
import type { PlaybackInfo } from '#lib/services/playbackTypes.ts';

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
	nowPlayingPanel,
	nowPlayingSurface
} from '#lib/stores/player.ts';
import { menuRow } from '#lib/test-utils/collection-menu.ts';
import { words } from '#lib/words/en.ts';
import NowPlaying from './NowPlaying.svelte';

const stored = {
	version_number: 3,
	generation_number: 2,
	mp3_path: 'a.mp3',
	seed: 4821,
	model_mode: 'turbo',
	generation_params: { inference_steps: 8, key_scale: 'A minor' },
	created_at: ''
} satisfies Partial<GenerationItem>;

const nothingStored = {
	...stored,
	seed: null,
	model_mode: '',
	generation_params: null
} satisfies Partial<GenerationItem>;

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
	nowPlayingPanel.set('queue');
	songList.set([]);
	resetLibraryDataForTests();
	forgetSongGenerationLoadsForTests();
	vi.unstubAllGlobals();
});

async function render({
	takes = [stored],
	surface = 'full',
	stacked = false
}: {
	takes?: Partial<GenerationItem>[];
	surface?: 'full' | 'docked';
	stacked?: boolean;
} = {}) {
	const generations = takes.map((take) => generation(take));
	songList.set([song({ id: 's1', vocal_language: '', generations })]);
	const playback = makeInfo({ generation: generations[0] });
	audioPlayer.current = playback;
	nowPlayingDockable.set(true);
	nowPlayingSurface.set(surface);
	if (stacked) document.documentElement.dataset.pointer = 'coarse';
	target = document.createElement('div');
	document.body.append(target);
	mounted = mount(NowPlaying, { target, props: { info: playback } });
	await tick();
	return generations;
}

async function play(playback: PlaybackInfo): Promise<void> {
	audioPlayer.current = playback;
	await tick();
	await tick();
}

async function click(element: Element | null | undefined): Promise<void> {
	(element as HTMLElement | null | undefined)?.click();
	await tick();
	await tick();
}

async function chooseRecipe(): Promise<void> {
	await click(target.querySelector('.title-line .menu-trigger'));
	await click(menuRow(target, words['takeMenu.recipe']));
}

const strip = () => target.querySelector('.recipe-strip');
const card = () => target.querySelector('.recipe-card');
const sheet = () => target.querySelectorAll('.bottom-sheet');
const stripCells = () =>
	Array.from(strip()?.querySelectorAll('.cell') ?? []).map((cell) => [
		cell.querySelector('dt')?.textContent,
		cell.querySelector('dd')?.textContent
	]);
const allSettings = () => strip()?.querySelector('.all-settings');

describe('Now Playing recipe strip', () => {
	it('shows the values the take carries and no cell for those it does not', async () => {
		await render();

		expect(strip()?.querySelector('h4')?.textContent).toBe(words['takeRecipe.stripHeading']);
		expect(stripCells()).toEqual([
			[words['takeRecipe.model'], 'turbo'],
			[words['paramField.inferenceSteps'], '8'],
			[words['takeRecipe.seed'], '4821'],
			[words['takeRecipe.key'], 'A minor']
		]);
	});

	it.each([
		{ case: 'a take with no stored settings', takes: [nothingStored] },
		{ case: 'the docked panel', surface: 'docked' as const },
		{ case: 'a stacked layout', stacked: true }
	])('is absent for $case', async ({ case: _case, ...arrangement }) => {
		await render(arrangement);
		expect(strip()).toBeNull();
	});

	it('unfolds the card below itself from All settings, and folds it again', async () => {
		await render();

		await click(allSettings());
		expect(card()).not.toBeNull();
		expect(sheet()).toHaveLength(0);
		expect(allSettings()?.getAttribute('aria-expanded')).toBe('true');

		await click(allSettings());
		expect(card()).toBeNull();
	});
});

describe('Now Playing take menu Recipe', () => {
	it('unfolds the card on the full surface, and its × folds it', async () => {
		await render();

		await chooseRecipe();
		expect(card()).not.toBeNull();
		expect(sheet()).toHaveLength(0);

		await click(card()?.querySelector(`button[aria-label="${words['takeRecipe.close']}"]`));
		expect(card()).toBeNull();
	});

	it.each([
		{ case: 'the docked panel', surface: 'docked' as const },
		{ case: 'a stacked layout', stacked: true }
	])('opens the card in a bottom sheet on $case', async ({ case: _case, ...arrangement }) => {
		await render(arrangement);

		await chooseRecipe();

		expect(sheet()).toHaveLength(1);
		expect(sheet()[0]?.querySelector('.recipe-card')).not.toBeNull();

		await click(card()?.querySelector(`button[aria-label="${words['takeRecipe.close']}"]`));
		expect(sheet()).toHaveLength(0);
	});

	it('never lays the recipe over the queue sheet', async () => {
		await render({ stacked: true });
		await click(target.querySelector('.mobile-panel-trigger'));
		expect(sheet()).toHaveLength(1);

		await chooseRecipe();

		expect(sheet()).toHaveLength(1);
		expect(sheet()[0]?.querySelector('.recipe-card')).not.toBeNull();
	});

	it.each([
		{ case: 'unfolded', stacked: false },
		{ case: 'in the sheet', stacked: true }
	])('follows the playing take while $case', async ({ stacked: isStacked }) => {
		const generations = await render({
			takes: [stored, { ...stored, id: 'gen-5', generation_number: 5 }],
			stacked: isStacked
		});
		await chooseRecipe();

		await play(makeInfo({ generation: generations[1] }));

		expect(card()?.querySelector('h3')?.textContent?.trim()).toBe(
			words['takeRecipe.heading']({ version: '3', take: '5' })
		);
		expect(sheet()).toHaveLength(isStacked ? 1 : 0);
	});

	it.each([
		{ case: 'unfolded', stacked: false },
		{ case: 'in the sheet', stacked: true }
	])('closes the card $case once no take is resolved', async ({ stacked: isStacked }) => {
		await render({ stacked: isStacked });
		await chooseRecipe();

		await play(makeInfo({ songId: 'not-loaded' }));

		expect(card()).toBeNull();
		expect(sheet()).toHaveLength(0);
	});
});
