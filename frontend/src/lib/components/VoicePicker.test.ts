import { makeSong } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';

const listLoras = vi.fn();

vi.mock('#lib/api/songs.ts', async (importOriginal) => ({
	...(await importOriginal<typeof import('#lib/api/songs.ts')>()),
	fetchVersions: vi.fn().mockResolvedValue([])
}));

vi.mock('$app/navigation', async () =>
	(await import('#lib/test-utils/app-navigation.ts')).fakeAppNavigation()
);
vi.mock('#lib/api/loras.ts', () => ({
	listLoras: (...args: unknown[]) => listLoras(...args)
}));

import { goto } from '$app/navigation';
import type { UserLoraItem } from '#lib/api/types.ts';
import {
	discardDraft,
	loadSongData,
	editGenParams,
	setDraftGenParams,
	setDraftLyrics
} from '#lib/stores/editor.ts';
import { loras } from '#lib/stores/loras.ts';
import { pendingDirtyNavigation } from '#lib/stores/navigation.ts';
import { recipeModel } from '#lib/stores/recipe.ts';
import { listenForGlobalEscape } from '#lib/test-utils/global-escape.ts';
import { describeBackClosesOverlay } from '#lib/test-utils/library-history.ts';
import { words } from '#lib/words/en.ts';
import VoicePicker from './VoicePicker.svelte';

let mounted: ReturnType<typeof mount> | undefined;

beforeEach(() => {
	discardDraft();
	loadSongData(makeSong());
	listLoras.mockReset().mockResolvedValue({ loras: [], models: [] });
	loras.set([]);
	recipeModel.set('sft');
});

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	discardDraft();
	pendingDirtyNavigation.set(null);
	vi.mocked(goto).mockClear();
});

async function render(): Promise<HTMLElement> {
	const target = document.createElement('div');
	document.body.append(target);
	mounted = mount(VoicePicker, { target });
	await tick();
	await Promise.resolve();
	await tick();
	return target;
}

function lora(overrides: Partial<UserLoraItem> = {}): UserLoraItem {
	return {
		id: 'lora-sft',
		user_id: 'user-1',
		name: 'My Tenor',
		slug: 'my-tenor',
		status: 'ready',
		model_mode: 'sft',
		created_at: '2026-09-05T00:00:00Z',
		deleted_at: null,
		samples: [],
		training_cancelled: false,
		...overrides
	};
}

async function openOptions(target: HTMLElement): Promise<HTMLButtonElement[]> {
	target.querySelector<HTMLButtonElement>('.picker')?.click();
	await tick();
	return Array.from(target.querySelectorAll<HTMLButtonElement>('.option'));
}

describe('VoicePicker', () => {
	it('links "Create a voice" to the Settings Voices route', async () => {
		const target = await render();
		const hint = target.querySelector<HTMLAnchorElement>('.hint');
		expect(hint?.getAttribute('href')).toBe('/settings/voices');
	});

	it('holds "Create a voice" for the unsaved-changes dialog while the song has a dirty draft (issue #1143)', async () => {
		setDraftLyrics('unsaved edit');
		const target = await render();

		target.querySelector<HTMLAnchorElement>('.hint')?.click();

		expect(get(pendingDirtyNavigation)).not.toBeNull();
		expect(vi.mocked(goto)).not.toHaveBeenCalled();
	});

	it('selects ready voices only when their mode exactly matches the sft model', async () => {
		loras.set([lora(), lora({ id: 'lora-turbo', name: 'Spoken Word', model_mode: 'turbo' })]);
		const target = await render();
		const [none, sft, turbo] = await openOptions(target);

		expect(none.disabled).toBe(false);
		expect(sft.disabled).toBe(false);
		expect(turbo.disabled).toBe(true);
		expect(turbo.textContent).toContain(words['voicePicker.stateNotForModel']);

		sft.click();
		expect(get(editGenParams)?.user_lora_id).toBe('lora-sft');
	});

	it('selects turbo voices only for the turbo model', async () => {
		recipeModel.set('turbo');
		loras.set([lora(), lora({ id: 'lora-turbo', name: 'Spoken Word', model_mode: 'turbo' })]);
		const target = await render();
		const [, sft, turbo] = await openOptions(target);

		expect(sft.disabled).toBe(true);
		expect(turbo.disabled).toBe(false);
	});

	it.each(['xl-sft', 'xl-turbo', 'xl-base'])('%s has no selectable voice', async (modelMode) => {
		recipeModel.set(modelMode);
		loras.set([lora(), lora({ id: 'lora-turbo', name: 'Spoken Word', model_mode: 'turbo' })]);
		const target = await render();
		const [, ...voices] = await openOptions(target);

		for (const voice of voices) expect(voice.disabled).toBe(true);
	});

	it.each([
		{ status: 'draft' as const, state: words['voicePicker.stateDraft'] },
		{ status: 'failed' as const, state: words['voicePicker.stateFailed'] },
		{ status: 'queued' as const, state: words['voicePicker.stateTraining'] },
		{ status: 'preprocessing' as const, state: words['voicePicker.stateTraining'] },
		{ status: 'training' as const, state: words['voicePicker.stateTraining'] },
		{ status: 'exporting' as const, state: words['voicePicker.stateTraining'] }
	])('names a $status voice by its state and keeps it disabled', async ({ status, state }) => {
		setDraftGenParams({ user_lora_id: 'lora-sft' });
		loras.set([lora({ status })]);
		const target = await render();
		const [, voice] = await openOptions(target);

		expect(voice.disabled).toBe(true);
		expect(voice.querySelector('.unavailable-label')?.textContent).toBe(
			words['voicePicker.optionUnavailable']({ state })
		);
		expect(picker(target)?.textContent).toContain(
			words['voicePicker.chosenUnavailable']({ name: 'My Tenor', state })
		);
	});

	it('keeps a referenced deleted voice visible but disabled', async () => {
		setDraftGenParams({ user_lora_id: 'deleted-lora' });
		loras.set([
			lora({ id: 'deleted-lora', name: 'Folk Alto', deleted_at: '2026-09-05T00:00:00Z' }),
			lora({
				id: 'other-deleted-lora',
				name: 'Retired Baritone',
				deleted_at: '2026-09-05T00:00:00Z'
			})
		]);
		const target = await render();
		const [none, deleted] = await openOptions(target);

		expect(none).toBeDefined();
		expect(deleted.disabled).toBe(true);
		expect(deleted.textContent).toContain(words['voicePicker.stateDeleted']);
		expect(target.querySelector('.picker')?.textContent).toContain(
			words['voicePicker.chosenUnavailable']({
				name: 'Folk Alto',
				state: words['voicePicker.stateDeleted']
			})
		);
		expect(target.textContent).not.toContain('Retired Baritone');
	});

	it('uses the picture labels and mode chips without a target-model chip', async () => {
		loras.set([lora()]);
		const target = await render();
		const options = await openOptions(target);

		expect(target.querySelector('.desktop-label')?.textContent).toBe(words['voicePicker.label']);
		expect(target.querySelector('.mobile-label')?.textContent).toBe(
			words['voicePicker.mobileLabel']({ mode: 'sft' })
		);
		expect(options[1].querySelector('.mode-chip')?.textContent).toBe('sft');
		expect(target.querySelector('.picker .mode-chip')).toBeNull();
	});

	it('hands focus back to the picker when Escape closes the list from a voice', async () => {
		const stopListening = listenForGlobalEscape();
		try {
			const target = await render();
			const [none] = await openOptions(target);
			none.focus();

			none.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
			await tick();

			expect(target.querySelector('.options')).toBeNull();
			expect(document.activeElement).toBe(picker(target));
		} finally {
			stopListening();
		}
	});
});

function picker(target: HTMLElement): HTMLButtonElement | null {
	return target.querySelector<HTMLButtonElement>('.picker');
}

describeBackClosesOverlay({
	name: 'the voice picker list',
	render,
	open: (target) => picker(target)?.click(),
	isShown: (target) => target.querySelector('.options') !== null,
	closeWays: [
		{ way: 'tapping the picker again', close: (target) => picker(target)?.click() },
		{
			way: 'Escape',
			close: (target) =>
				picker(target)?.dispatchEvent(
					new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })
				)
		},
		{
			way: 'choosing a voice',
			close: (target) => target.querySelector<HTMLButtonElement>('.option')?.click()
		}
	]
});
