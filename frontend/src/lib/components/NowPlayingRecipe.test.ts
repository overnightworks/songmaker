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
import { reactiveProps } from '#lib/test-utils/reactive-props.svelte.ts';
import { words } from '#lib/words/en.ts';
import { recipeTake, takeWithoutSettings } from '#lib/test-utils/recipe-takes.ts';
import NowPlaying from './NowPlaying.svelte';

const stored = {
	...recipeTake,
	generation_params: { inference_steps: 8, key_scale: 'A minor' }
} satisfies Partial<GenerationItem>;

let mounted: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;
let props: { info: PlaybackInfo };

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

async function renderNowPlayingRecipe({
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
	props = reactiveProps({ info: playback });
	mounted = mount(NowPlaying, { target, props });
	await tick();
	return generations;
}

async function play(playback: PlaybackInfo): Promise<void> {
	audioPlayer.current = playback;
	props.info = playback;
	await tick();
	await tick();
}

async function click(element: Element | null | undefined): Promise<void> {
	(element as HTMLElement | null | undefined)?.click();
	await tick();
	await tick();
}

const menuTrigger = () => target.querySelector('.title-line .menu-trigger');

// A person's click focuses the × first, so closing drops the focus with it.
async function closeFromCard(): Promise<void> {
	const close = card()?.querySelector<HTMLElement>(
		`button[aria-label="${words['takeRecipe.close']}"]`
	);
	close?.focus();
	await click(close);
}

async function chooseRecipe(): Promise<void> {
	await click(menuTrigger());
	await click(menuRow(target, words['takeMenu.recipe']));
}

const strip = () => target.querySelector('.recipe-strip');
const card = () => target.querySelector('.recipe-card');
const openSheets = () => target.querySelectorAll('.bottom-sheet');
const stripCells = () =>
	Array.from(strip()?.querySelectorAll('.cell') ?? []).map((cell) => [
		cell.querySelector('dt')?.textContent,
		cell.querySelector('dd')?.textContent
	]);
const allSettings = () => strip()?.querySelector('.all-settings');

describe('Now Playing recipe strip', () => {
	it('shows the values the take carries and no cell for those it does not', async () => {
		await renderNowPlayingRecipe();

		expect(strip()?.querySelector('h4')?.textContent).toBe(words['takeRecipe.stripHeading']);
		expect(stripCells()).toEqual([
			[words['takeRecipe.model'], 'turbo'],
			[words['paramField.inferenceSteps'], '8'],
			[words['takeRecipe.seed'], '4821'],
			[words['takeRecipe.key'], 'A minor']
		]);
	});

	it.each([
		{ case: 'a take with no stored settings', takes: [takeWithoutSettings] },
		{ case: 'the docked panel', surface: 'docked' as const },
		{ case: 'a stacked layout', stacked: true }
	])('is absent for $case', async ({ case: _case, ...arrangement }) => {
		await renderNowPlayingRecipe(arrangement);
		expect(strip()).toBeNull();
	});

	it('unfolds the card below itself from All settings, and folds it again', async () => {
		await renderNowPlayingRecipe();

		await click(allSettings());
		expect(card()).not.toBeNull();
		expect(openSheets()).toHaveLength(0);
		expect(allSettings()?.getAttribute('aria-expanded')).toBe('true');

		await click(allSettings());
		expect(card()).toBeNull();
	});
});

describe('Now Playing take menu Recipe', () => {
	it('unfolds the card on the full surface, and its × folds it', async () => {
		await renderNowPlayingRecipe();

		await chooseRecipe();
		expect(card()).not.toBeNull();
		expect(openSheets()).toHaveLength(0);

		await closeFromCard();
		expect(card()).toBeNull();
		expect(document.activeElement).toBe(menuTrigger());
	});

	it('returns focus to the menu button of the take now playing when the sheet closes', async () => {
		const generations = await renderNowPlayingRecipe({
			takes: [stored, { ...stored, id: 'gen-5', generation_number: 5 }],
			stacked: true
		});
		await chooseRecipe();
		await play(makeInfo({ generation: generations[1] }));

		await closeFromCard();

		expect(openSheets()).toHaveLength(0);
		expect(document.activeElement).toBe(menuTrigger());
	});

	it.each([
		{ case: 'the docked panel', surface: 'docked' as const },
		{ case: 'a stacked layout', stacked: true }
	])('opens the card in a bottom sheet on $case', async ({ case: _case, ...arrangement }) => {
		await renderNowPlayingRecipe(arrangement);

		await chooseRecipe();

		expect(openSheets()).toHaveLength(1);
		expect(openSheets()[0]?.querySelector('.recipe-card')).not.toBeNull();

		await click(card()?.querySelector(`button[aria-label="${words['takeRecipe.close']}"]`));
		expect(openSheets()).toHaveLength(0);
	});

	it('leaves Tab pressed beside the docked panel where it is, with the sheet open', async () => {
		await renderNowPlayingRecipe({ surface: 'docked' });
		const beside = document.createElement('input');
		document.body.append(beside);
		await chooseRecipe();
		beside.focus();

		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', cancelable: true }));

		expect(document.activeElement).toBe(beside);
	});

	it('wraps Tab from the last control of the docked sheet back to its first', async () => {
		await renderNowPlayingRecipe({
			takes: [{ ...stored, reference: { id: 'r1', filename: 'demo.wav' } }],
			surface: 'docked'
		});
		await chooseRecipe();
		const first = card()?.querySelector<HTMLElement>(
			`button[aria-label="${words['takeRecipe.close']}"]`
		);
		const last = card()?.querySelector<HTMLElement>('a[href]');
		last?.focus();

		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Tab', cancelable: true }));

		expect(document.activeElement).toBe(first);
	});

	it('never lays the recipe over the queue sheet', async () => {
		await renderNowPlayingRecipe({ stacked: true });
		await click(target.querySelector('.mobile-panel-trigger'));
		expect(openSheets()).toHaveLength(1);

		await chooseRecipe();

		expect(openSheets()).toHaveLength(1);
		expect(openSheets()[0]?.querySelector('.recipe-card')).not.toBeNull();
	});

	it.each([
		{ case: 'unfolded', stacked: false },
		{ case: 'in the sheet', stacked: true }
	])('follows the playing take while $case', async ({ stacked: isStacked }) => {
		const generations = await renderNowPlayingRecipe({
			takes: [stored, { ...stored, id: 'gen-5', generation_number: 5 }],
			stacked: isStacked
		});
		await chooseRecipe();

		await play(makeInfo({ generation: generations[1] }));

		expect(card()?.querySelector('h3')?.textContent?.trim()).toBe(
			words['takeRecipe.heading']({ version: '3', take: '5' })
		);
		expect(openSheets()).toHaveLength(isStacked ? 1 : 0);
	});

	it.each([
		{ case: 'unfolded card when the panel docks', from: 'full' as const, to: ['docked', 'full'] },
		{ case: 'open sheet when the panel expands', from: 'docked' as const, to: ['full'] }
	] as const)('closes the $case', async ({ from, to }) => {
		await renderNowPlayingRecipe({ surface: from });
		await chooseRecipe();

		for (const surface of to) {
			nowPlayingSurface.set(surface);
			await tick();
			await tick();
		}

		expect(card()).toBeNull();
		expect(openSheets()).toHaveLength(0);
	});

	it.each([
		{ case: 'unfolded', stacked: false },
		{ case: 'in the sheet', stacked: true }
	])('closes the card $case once no take is resolved', async ({ stacked: isStacked }) => {
		const [take] = await renderNowPlayingRecipe({ stacked: isStacked });
		await chooseRecipe();

		await play(makeInfo({ songId: 'not-loaded' }));
		await play(makeInfo({ generation: take }));

		expect(card()).toBeNull();
		expect(openSheets()).toHaveLength(0);
	});
});
