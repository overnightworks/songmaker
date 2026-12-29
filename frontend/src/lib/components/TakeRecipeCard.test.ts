import { makeGeneration as generation, makeSong as song } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { GenerationItem, SongItem } from '#lib/api/types.ts';

vi.mock('#lib/stores/navigation.ts', async (importOriginal) => ({
	appPageAddress: (await importOriginal<typeof import('#lib/stores/navigation.ts')>())
		.appPageAddress,
	followAppPageLink: vi.fn()
}));

import { words } from '#lib/words/en.ts';
import { followAppPageLink } from '#lib/stores/navigation.ts';
import TakeRecipeCard from './TakeRecipeCard.svelte';

const generationDefaults = {
	version_number: 3,
	generation_number: 2,
	mp3_path: 'a.mp3',
	seed: 48113,
	model_mode: 'sft',
	version_lyrics: 'la la',
	created_at: ''
} satisfies Partial<GenerationItem>;

const nothingStored = { ...generationDefaults, model_mode: '', seed: null };

let mounted: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	vi.clearAllMocks();
});

async function render(
	overrides: Partial<{ generation: GenerationItem; song: SongItem; onclose: () => void }> = {}
) {
	target = document.createElement('div');
	document.body.append(target);
	mounted = mount(TakeRecipeCard, {
		target,
		props: {
			generation: overrides.generation ?? generation(generationDefaults),
			song: overrides.song ?? song({ lyrics: 'la la', created_at: '' }),
			onclose: overrides.onclose ?? vi.fn()
		}
	});
	await tick();
}

function heading(): string {
	return target.querySelector('h3')?.textContent?.trim() ?? '';
}

function groupLabels(): Array<string | null> {
	return Array.from(target.querySelectorAll('.recipe-group-label')).map((el) => el.textContent);
}

function recipeRows(): Array<[string, string]> {
	return Array.from(target.querySelectorAll('.recipe-row')).map((row) => [
		row.querySelector('dt')?.textContent?.trim() ?? '',
		row.querySelector('dd')?.textContent?.trim() ?? ''
	]);
}

describe('TakeRecipeCard', () => {
	it.each([
		{
			case: 'its version and take number',
			version_id: 'ver-3',
			heading: words['takeRecipe.heading']({ version: '3', take: '2' })
		},
		{
			case: 'its take number alone when imported',
			version_id: null,
			heading: words['takeRecipe.importedHeading']({ take: '2' })
		}
	])('names the take by $case', async ({ version_id, heading: expected }) => {
		await render({ generation: generation({ ...generationDefaults, version_id }) });
		expect(heading()).toBe(expected);
	});

	it('closes from its ×', async () => {
		const onclose = vi.fn();
		await render({ onclose });
		target
			.querySelector<HTMLButtonElement>(`button[aria-label="${words['takeRecipe.close']}"]`)
			?.click();
		expect(onclose).toHaveBeenCalledOnce();
	});

	it('groups everything the take carries under its own labelled group', async () => {
		await render({
			generation: generation({
				...generationDefaults,
				model_mode: 'xl-sft',
				generation_params: {
					inference_steps: 50,
					guidance_scale: 7.5,
					bpm: 128,
					audio_duration: 195,
					key_scale: 'Am'
				}
			})
		});

		expect(groupLabels()).toEqual([
			words['takeRecipe.groupModel'],
			words['takeRecipe.groupReproducibility'],
			words['takeRecipe.groupVersion']
		]);
		expect(recipeRows()).toEqual([
			[words['takeRecipe.model'], 'xl-sft'],
			[words['paramField.inferenceSteps'], '50'],
			[words['paramField.guidanceScale'], '7.5'],
			[words['takeRecipe.seed'], '48113'],
			[words['takeRecipe.bpm'], '128'],
			[words['takeRecipe.duration'], '3:15'],
			[words['takeRecipe.key'], 'Am'],
			[words['takeRecipe.language'], 'en']
		]);
	});

	it('names a param the registry does not know under Other', async () => {
		await render({
			generation: generation({
				...nothingStored,
				generation_params: { repaint_wav_crossfade_sec: 0.25 }
			}),
			song: song({ vocal_language: '' })
		});
		expect(groupLabels()).toEqual([words['takeRecipe.groupOther']]);
		expect(recipeRows()).toEqual([['Repaint Wav Crossfade Sec', '0.25']]);
	});

	it('says that no settings are stored for a take that carries nothing to show', async () => {
		await render({
			generation: generation(nothingStored),
			song: song({ vocal_language: '' })
		});
		expect(target.querySelector('.recipe-empty')?.textContent).toBe(words['takeRecipe.empty']);
		expect(groupLabels()).toEqual([]);
	});

	it('shows the reference as a link to its row, and every other entry as text', async () => {
		await render({
			generation: generation({
				...generationDefaults,
				model_mode: 'xl-sft',
				reference: { id: 'r 1', filename: 'demo take.wav' }
			})
		});

		const link = target.querySelector<HTMLAnchorElement>('.recipe-row dd a');
		expect(link?.textContent).toContain('demo take.wav');
		expect(link?.getAttribute('href')).toBe('/settings/references?reference=r+1');
		expect(target.querySelectorAll('.recipe-row dd a')).toHaveLength(1);

		link?.click();
		expect(followAppPageLink).toHaveBeenCalledWith(expect.any(MouseEvent), '/settings/references', {
			reference: 'r 1'
		});
	});
});
