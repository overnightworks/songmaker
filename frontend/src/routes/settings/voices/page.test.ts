import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NetworkError } from '#lib/api/fetch.ts';
import {
	reportResourceStreamReachable,
	resetConnectivityForTests
} from '#lib/stores/connectivity.ts';
import type { UserLoraItem } from '#lib/api/types.ts';
import { words } from '#lib/words/en.ts';
import { HITBOX_FREQUENT_PX } from '#lib/constants/hitbox.ts';
import { LORA_POLL_INTERVAL_MS } from '#lib/constants/lora.ts';
import {
	clearHitboxStyles,
	clearPointer,
	injectHitboxStyles,
	minHeightPx,
	setPointer
} from '#lib/test-utils/hitbox.ts';
import { clearComponentStyles, injectComponentStyles } from '#lib/test-utils/component-styles.ts';

const mocks = vi.hoisted(() => ({
	loadLoras: vi.fn(),
	createLora: vi.fn(),
	softDeleteLora: vi.fn(),
	refreshLora: vi.fn(),
	listOwnPlayableTakes: vi.fn(),
	addLoraSampleFromGeneration: vi.fn()
}));

vi.mock('#lib/stores/loras.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/stores/loras.ts')>();
	return {
		...actual,
		loadLoras: (...args: unknown[]) => mocks.loadLoras(...args),
		createLora: (...args: unknown[]) => mocks.createLora(...args),
		softDeleteLora: (...args: unknown[]) => mocks.softDeleteLora(...args),
		refreshLora: (...args: unknown[]) => mocks.refreshLora(...args)
	};
});

vi.mock('#lib/api/loras.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/api/loras.ts')>();
	return {
		...actual,
		listOwnPlayableTakes: (...args: unknown[]) => mocks.listOwnPlayableTakes(...args),
		addLoraSampleFromGeneration: (...args: unknown[]) => mocks.addLoraSampleFromGeneration(...args)
	};
});

vi.mock('#lib/stores/toast.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/stores/toast.ts')>();
	return { ...actual, addToast: vi.fn() };
});

import VoicesPage from './+page.svelte';
import voicesPageSource from './+page.svelte?raw';
import { loras, lorasLoading } from '#lib/stores/loras.ts';

let mounted: ReturnType<typeof mount> | undefined;

const VOICE: UserLoraItem = {
	id: 'l1',
	user_id: 'u1',
	name: 'My Tenor',
	slug: 'my-tenor',
	status: 'ready',
	model_mode: 'sft',
	created_at: '2026-09-05T00:00:00Z',
	deleted_at: null,
	samples: [],
	training_cancelled: false
};

beforeEach(() => {
	mocks.loadLoras.mockReset().mockResolvedValue([]);
	mocks.createLora.mockReset();
	mocks.softDeleteLora.mockReset();
	mocks.refreshLora.mockReset();
	mocks.listOwnPlayableTakes.mockReset();
	mocks.addLoraSampleFromGeneration.mockReset();
	loras.set([]);
	lorasLoading.set(false);
});

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	clearComponentStyles();
	clearHitboxStyles();
	clearPointer();
	resetConnectivityForTests();
	vi.restoreAllMocks();
	vi.useRealTimers();
});

const NO_VOICES_YET = words['voicesPage.empty'];

async function renderVoicesPage(): Promise<HTMLElement> {
	const target = document.createElement('div');
	document.body.append(target);
	mounted = mount(VoicesPage, { target });
	await tick();
	return target;
}

describe('voices page reads', () => {
	it('offline, claims no empty list, shows no failure of its own and lists the voices once back online', async () => {
		reportResourceStreamReachable(false);
		mocks.loadLoras.mockRejectedValue(
			new NetworkError('/api/loras', new TypeError('Failed to fetch'))
		);
		const target = await renderVoicesPage();
		await vi.waitFor(() => expect(mocks.loadLoras).toHaveBeenCalled());
		await tick();

		expect(target.textContent).not.toContain(NO_VOICES_YET);
		expect(target.querySelector('.error')).toBeNull();
		expect(target.textContent).not.toContain('Failed to fetch');

		mocks.loadLoras.mockImplementation(async () => {
			loras.set([VOICE]);
			return [VOICE];
		});
		reportResourceStreamReachable(true);

		await vi.waitFor(() => expect(target.textContent).toContain('My Tenor'));
	});

	it('names a read the server refused in its own words', async () => {
		mocks.loadLoras.mockRejectedValue(new ApiError(503, 'Voice storage is offline', '/api/loras'));
		const target = await renderVoicesPage();

		await vi.waitFor(() =>
			expect(target.querySelector('.error')?.textContent).toBe('Voice storage is offline')
		);
		expect(target.textContent).not.toContain(NO_VOICES_YET);
	});

	it('says there are no voices yet once the read answered with none', async () => {
		const target = await renderVoicesPage();

		await vi.waitFor(() => expect(target.textContent).toContain(NO_VOICES_YET));
	});

	it('reads the voices again while nothing trains', async () => {
		vi.useFakeTimers();
		await renderVoicesPage();
		await vi.advanceTimersByTimeAsync(0);
		expect(mocks.loadLoras).toHaveBeenCalledTimes(1);

		await vi.advanceTimersByTimeAsync(LORA_POLL_INTERVAL_MS);

		expect(mocks.loadLoras).toHaveBeenCalledTimes(2);
	});

	it('reads nothing while hidden and reads at once when it is shown', async () => {
		vi.useFakeTimers();
		const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true);
		await renderVoicesPage();
		await vi.advanceTimersByTimeAsync(2 * LORA_POLL_INTERVAL_MS);
		expect(mocks.loadLoras).not.toHaveBeenCalled();

		hidden.mockReturnValue(false);
		document.dispatchEvent(new Event('visibilitychange'));
		await vi.advanceTimersByTimeAsync(0);

		expect(mocks.loadLoras).toHaveBeenCalledTimes(1);
	});

	it('keeps the empty page still while it reads again', async () => {
		vi.useFakeTimers();
		mocks.loadLoras.mockImplementationOnce(async () => []);
		mocks.loadLoras.mockImplementation(() => {
			lorasLoading.set(true);
			return new Promise(() => {});
		});
		const target = await renderVoicesPage();
		await vi.advanceTimersByTimeAsync(LORA_POLL_INTERVAL_MS);

		expect(target.textContent).toContain(NO_VOICES_YET);
		expect(target.querySelector('.loading')).toBeNull();
	});

	it('lists the deleted voices as soon as they are asked for', async () => {
		const target = await renderVoicesPage();
		await vi.waitFor(() => expect(mocks.loadLoras).toHaveBeenCalledWith(false));

		target.querySelector<HTMLInputElement>('.toggle-deleted input')?.click();

		await vi.waitFor(() => expect(mocks.loadLoras).toHaveBeenLastCalledWith(true));
	});
});

describe('voices page', () => {
	it('gives the show-deleted toggle and the voice buttons the touch target on a coarse pointer', async () => {
		injectHitboxStyles();
		setPointer('coarse');
		loras.set([VOICE]);
		const target = await renderVoicesPage();
		target.querySelector<HTMLButtonElement>('.pill-action')?.click();
		await tick();

		const controls = target.querySelectorAll('.toggle-deleted, .pill-action, .danger, .primary');
		expect(controls).toHaveLength(4);
		for (const control of controls) {
			expect(minHeightPx(control, control.className)).toBe(HITBOX_FREQUENT_PX);
		}
	});

	it('shows the model mode on every ready voice', async () => {
		loras.set([
			{
				id: 'ready-sft',
				user_id: 'u1',
				name: 'My Tenor',
				slug: 'my-tenor',
				status: 'ready',
				model_mode: 'sft',
				created_at: '2026-09-05T00:00:00Z',
				deleted_at: null,
				samples: [],
				training_cancelled: false
			},
			{
				id: 'ready-turbo',
				user_id: 'u1',
				name: 'Dry Spoken Word',
				slug: 'dry-spoken-word',
				status: 'ready',
				model_mode: 'turbo',
				created_at: '2026-09-05T00:00:00Z',
				deleted_at: null,
				samples: [],
				training_cancelled: false
			},
			{
				id: 'draft',
				user_id: 'u1',
				name: 'New Voice',
				slug: 'new-voice',
				status: 'draft',
				model_mode: 'sft',
				created_at: '2026-09-05T00:00:00Z',
				deleted_at: null,
				samples: [],
				training_cancelled: false
			}
		]);
		const target = document.createElement('div');
		document.body.append(target);
		mounted = mount(VoicesPage, { target });
		await tick();

		expect(
			Array.from(target.querySelectorAll('.model-mode')).map((chip) => chip.textContent)
		).toEqual(['sft', 'turbo']);
	});

	it('explains what remains when deleting a used voice', async () => {
		const voice: UserLoraItem = {
			id: 'ready-sft',
			user_id: 'u1',
			name: 'My Tenor',
			slug: 'my-tenor',
			status: 'ready',
			model_mode: 'sft',
			created_at: '2026-09-05T00:00:00Z',
			deleted_at: null,
			samples: [],
			training_cancelled: false
		};
		loras.set([voice]);
		const target = document.createElement('div');
		document.body.append(target);
		mounted = mount(VoicesPage, { target });
		await tick();

		target.querySelector<HTMLButtonElement>('.danger')?.click();
		await tick();
		expect(target.querySelector('.dialog h3')?.textContent).toBe(words['voicesPage.deleteTitle']);
		expect(target.querySelector('.warning')?.textContent).toBe(
			words['voicesPage.deleteWarning']({ name: 'My Tenor' })
		);
		expect(target.querySelectorAll('.dialog li')).toHaveLength(0);

		target.querySelector<HTMLButtonElement>('.confirm-btn')?.click();
		await vi.waitFor(() => expect(mocks.softDeleteLora).toHaveBeenCalledWith(voice.id));
	});

	it('shows the copied take metadata after the voice refreshes', async () => {
		const voice: UserLoraItem = {
			id: 'l1',
			user_id: 'u1',
			name: 'My Tenor',
			slug: 'my-tenor',
			status: 'draft',
			model_mode: 'sft',
			created_at: '2026-09-05T00:00:00Z',
			deleted_at: null,
			samples: [],
			training_cancelled: false
		};
		const copiedSample = {
			id: 's1',
			user_lora_id: voice.id,
			audio_path: 'user_loras/u1/l1/samples/s1.mp3',
			caption: 'warm tenor',
			lyrics: 'A line from the take',
			position: 0,
			created_at: '2026-09-05T00:00:00Z',
			updated_at: '2026-09-05T00:00:00Z'
		};
		const refreshedVoice = { ...voice, samples: [copiedSample] };
		mocks.listOwnPlayableTakes.mockResolvedValueOnce([
			{
				generation_id: 'g1',
				song_title: 'Glass River',
				generation_number: 4,
				audio_url: '/audio/u1/g1.mp3',
				caption: copiedSample.caption,
				lyrics: copiedSample.lyrics
			}
		]);
		mocks.addLoraSampleFromGeneration.mockResolvedValueOnce(copiedSample);
		mocks.refreshLora.mockImplementationOnce(async () => {
			loras.set([refreshedVoice]);
			return refreshedVoice;
		});
		loras.set([voice]);
		const target = document.createElement('div');
		document.body.append(target);
		mounted = mount(VoicesPage, { target });
		await tick();

		target.querySelector<HTMLButtonElement>('.lora-row')?.click();
		await tick();
		target.querySelector<HTMLButtonElement>('.own-takes-toggle')?.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Glass River'));
		target.querySelector<HTMLButtonElement>('.use-take-btn')?.click();

		await vi.waitFor(() =>
			expect(target.querySelectorAll<HTMLTextAreaElement>('.sample-list textarea')).toHaveLength(2)
		);
		const fields = target.querySelectorAll<HTMLTextAreaElement>('.sample-list textarea');
		expect(fields[0]?.value).toBe(copiedSample.caption);
		expect(fields[1]?.value).toBe(copiedSample.lyrics);
	});

	it('shows the unchanged server 409 detail when creating a voice reaches its limit', async () => {
		const detail =
			'You have reached the limit of 10 voices. Delete a voice before creating another.';
		mocks.createLora.mockRejectedValueOnce(new ApiError(409, detail, '/api/loras'));
		const target = document.createElement('div');
		document.body.append(target);
		mounted = mount(VoicesPage, { target });
		await tick();

		target.querySelector<HTMLButtonElement>('.pill-action')?.click();
		await tick();
		const input = target.querySelector<HTMLInputElement>('.create-panel input');
		if (!input) throw new Error('Expected voice name input');
		input.value = 'My Tenor';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		await tick();
		target.querySelector<HTMLButtonElement>('.create-panel .primary')?.click();

		await vi.waitFor(() =>
			expect(target.querySelector('[role="alert"]')?.textContent).toBe(detail)
		);
		expect(mocks.createLora).toHaveBeenCalledWith('My Tenor');
	});

	it('shows the server-stored failure reason and retry after a voices-page reload', async () => {
		const failureReason =
			'The worker restarted before epoch 31 could finish. Your samples are unchanged.';
		const failedVoice: UserLoraItem = {
			id: 'l1',
			user_id: 'u1',
			name: 'My Tenor',
			slug: 'my-tenor',
			status: 'failed',
			model_mode: 'sft',
			training_model: 'sft',
			training_cancelled: false,
			error: failureReason,
			error_message: { key: 'voiceFailure.recorded', values: { cause: failureReason } },
			created_at: '2026-09-05T00:00:00Z',
			deleted_at: null,
			samples: [0, 1, 2].map((position) => ({
				id: `s${position + 1}`,
				user_lora_id: 'l1',
				audio_path: `user_loras/u1/l1/samples/s${position + 1}.wav`,
				caption: `sample ${position + 1}`,
				lyrics: `lyrics ${position + 1}`,
				position,
				created_at: '2026-09-05T00:00:00Z',
				updated_at: '2026-09-05T00:00:00Z'
			}))
		};
		mocks.loadLoras.mockImplementation(async () => {
			loras.set([failedVoice]);
			return [failedVoice];
		});

		const firstTarget = document.createElement('div');
		document.body.append(firstTarget);
		mounted = mount(VoicesPage, { target: firstTarget });
		await vi.waitFor(() => expect(firstTarget.querySelector('.lora-row')).not.toBeNull());
		firstTarget.querySelector<HTMLButtonElement>('.lora-row')?.click();
		await vi.waitFor(() => expect(firstTarget.textContent).toContain(failureReason));
		expect(firstTarget.querySelector<HTMLButtonElement>('.train-btn')?.textContent).toBe(
			words['voiceDetail.trainAgain']
		);
		expect(firstTarget.querySelector<HTMLButtonElement>('.train-btn')).not.toBeDisabled();

		await unmount(mounted);
		mounted = undefined;
		loras.set([]);

		const reloadedTarget = document.createElement('div');
		document.body.append(reloadedTarget);
		mounted = mount(VoicesPage, { target: reloadedTarget });
		await vi.waitFor(() => expect(reloadedTarget.querySelector('.lora-row')).not.toBeNull());
		reloadedTarget.querySelector<HTMLButtonElement>('.lora-row')?.click();
		await vi.waitFor(() => expect(reloadedTarget.textContent).toContain(failureReason));
		expect(reloadedTarget.querySelector<HTMLButtonElement>('.train-btn')?.textContent).toBe(
			words['voiceDetail.trainAgain']
		);
		expect(reloadedTarget.querySelector<HTMLButtonElement>('.train-btn')).not.toBeDisabled();
	});

	it('wraps the full voice-limit detail without truncation in a 375 px container', async () => {
		const detail =
			'Could not create voice\nYou have reached the limit of 10 voices. Delete a voice before creating another.';
		mocks.createLora.mockRejectedValueOnce(new ApiError(409, detail, '/api/loras'));
		const target = document.createElement('div');
		target.style.width = '375px';
		document.body.append(target);
		mounted = mount(VoicesPage, { target });
		await tick();

		target.querySelector<HTMLButtonElement>('.pill-action')?.click();
		await tick();
		const input = target.querySelector<HTMLInputElement>('.create-panel input');
		if (!input) throw new Error('Expected voice name input');
		input.value = 'My Tenor';
		input.dispatchEvent(new Event('input', { bubbles: true }));
		await tick();
		target.querySelector<HTMLButtonElement>('.create-panel .primary')?.click();

		await vi.waitFor(() =>
			expect(target.querySelector('[role="alert"]')?.textContent).toBe(detail)
		);
		const createError = target.querySelector<HTMLElement>('.create-error');
		if (!createError) throw new Error('Expected inline create error');
		injectComponentStyles(voicesPageSource, '+page.svelte', createError);
		const errorStyle = getComputedStyle(createError);
		expect(errorStyle.overflowWrap).toBe('anywhere');
		expect(errorStyle.whiteSpace).toBe('pre-line');
		expect(errorStyle.overflow).not.toBe('hidden');
		expect(errorStyle.textOverflow).not.toBe('ellipsis');
		expect(target.querySelector<HTMLButtonElement>('.create-panel .primary')?.textContent).toBe(
			words['voicesPage.create']
		);
	});

	it.each([
		{ status: 'draft' as const, word: words['voicesPage.statusDraft'] },
		{ status: 'queued' as const, word: words['voicesPage.statusQueued'] },
		{ status: 'preprocessing' as const, word: words['voicesPage.statusPreprocessing'] },
		{ status: 'training' as const, word: words['voicesPage.statusTraining'] },
		{ status: 'exporting' as const, word: words['voicesPage.statusExporting'] },
		{ status: 'ready' as const, word: words['voicesPage.statusReady'] },
		{ status: 'failed' as const, word: words['voicesPage.statusFailed'] }
	])('words a $status voice as "$word" in its badge', async ({ status, word }) => {
		loras.set([{ ...VOICE, status }]);
		const target = await renderVoicesPage();

		expect(target.querySelector('.status-badge')?.textContent).toBe(word);
	});

	it.each([
		{ status: 'queued' as const, word: words['voicesPage.statusCancelled'], tone: 'neutral' },
		{ status: 'training' as const, word: words['voicesPage.statusCancelled'], tone: 'neutral' },
		{ status: 'draft' as const, word: words['voicesPage.statusDraft'], tone: 'neutral' },
		{ status: 'ready' as const, word: words['voicesPage.statusReady'], tone: 'good' }
	])(
		'words a $status voice whose training was cancelled as "$word"',
		async ({ status, word, tone }) => {
			loras.set([{ ...VOICE, status, training_cancelled: true }]);
			const target = await renderVoicesPage();

			const badge = target.querySelector('.status-badge');
			expect(badge?.textContent).toBe(word);
			expect(badge?.classList).toContain(tone);
		}
	);

	it.each([1, 3])('counts %i samples in the plural of its row', async (count) => {
		const samples = Array.from({ length: count }, (_, position) => ({
			id: `s${position}`,
			user_lora_id: VOICE.id,
			audio_path: `user_loras/u1/l1/samples/s${position}.wav`,
			caption: 'caption',
			lyrics: 'lyrics',
			position,
			created_at: '2026-09-05T00:00:00Z',
			updated_at: '2026-09-05T00:00:00Z'
		}));
		loras.set([{ ...VOICE, samples }]);
		const target = await renderVoicesPage();

		expect(target.querySelector('.sample-count')?.textContent).toBe(
			words['voicesPage.sampleCount'](count)
		);
	});
});
