import type { GenerationItem } from '#lib/api/types.ts';

/** A versioned take with a model and a seed: what the recipe surfaces' tests read back. */
export const recipeTake = {
	version_number: 3,
	generation_number: 2,
	mp3_path: 'a.mp3',
	seed: 4821,
	model_mode: 'turbo',
	created_at: ''
} satisfies Partial<GenerationItem>;

export const takeWithoutSettings = {
	...recipeTake,
	seed: null,
	model_mode: '',
	generation_params: null
} satisfies Partial<GenerationItem>;
