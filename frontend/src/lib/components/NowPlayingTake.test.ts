import { makeGeneration as generation } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { GenerationItem } from '#lib/api/types.ts';

import { words } from '#lib/words/en.ts';
import NowPlayingTake from './NowPlayingTake.svelte';

const generationDefaults = {
	version_number: 3,
	generation_number: 3,
	mp3_path: 'a.mp3',
	seed: 48113,
	model_mode: 'sft',
	version_lyrics: 'la la',
	created_at: ''
} satisfies Partial<GenerationItem>;

let mounted: ReturnType<typeof mount> | undefined;
let target: HTMLDivElement;

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
});

async function render(overrides: Partial<{ generation: GenerationItem }> = {}) {
	target = document.createElement('div');
	document.body.append(target);
	mounted = mount(NowPlayingTake, {
		target,
		props: { generation: overrides.generation ?? generation(generationDefaults) }
	});
	await tick();
}

describe('NowPlayingTake', () => {
	it("names the take's version, number, duration and model in the heading", async () => {
		await render({
			generation: generation({
				...generationDefaults,
				model_mode: 'xl-sft',
				audio_duration_sec: 195
			})
		});
		expect(target.querySelector('.take-heading')?.textContent).toBe(
			`${words['nowPlaying.takeVersioned']({ version: '3', take: '3' })} · 3:15 · xl-sft`
		);
	});

	it('shows its own measured length, not the "auto" (0) duration it was requested with', async () => {
		await render({
			generation: generation({
				...generationDefaults,
				version_number: 4,
				generation_number: 4,
				model_mode: 'xl-turbo',
				generation_params: { audio_duration: 0 },
				audio_duration_sec: 188
			})
		});
		expect(target.querySelector('.take-heading')?.textContent).toBe(
			`${words['nowPlaying.takeVersioned']({ version: '4', take: '4' })} · 3:08 · xl-turbo`
		);
	});

	it('names no duration at all for a take whose length has not been measured', async () => {
		await render({
			generation: generation({ ...generationDefaults, version_number: 1, generation_number: 1 })
		});
		const heading = target.querySelector('.take-heading')?.textContent ?? '';
		expect(heading).toBe(`${words['nowPlaying.takeVersioned']({ version: '1', take: '1' })} · sft`);
		expect(heading).not.toContain('0:00');
	});
});

describe('NowPlayingTake imported heading', () => {
	it.each([
		{ origin: 'no version at all', version_number: null },
		{ origin: 'a version number but no version', version_number: 3 }
	])(
		'names an imported take with $origin "Imported take", with no model',
		async ({ version_number }) => {
			await render({
				generation: generation({
					...generationDefaults,
					version_id: null,
					version_number,
					model_mode: 'sft'
				})
			});

			expect(target.querySelector('.take-heading')?.textContent).toBe(
				words['nowPlayingTake.importedHeading']
			);
		}
	);
});
