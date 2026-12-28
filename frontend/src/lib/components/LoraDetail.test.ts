import { mount, tick, unmount } from 'svelte';
import type { Message } from '#lib/words/index.ts';
import { messageFromWire } from '#lib/test-utils/wire-message.ts';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '#lib/api/fetch.ts';
import type { UserLoraItem, UserLoraSampleItem } from '#lib/api/types.ts';
import { LORA_AUDIO_EXTENSIONS, LORA_MIN_SAMPLES_FOR_TRAINING } from '#lib/constants/lora.ts';
import { formatList } from '#lib/utils/format.ts';
import { words } from '#lib/words/en.ts';
import { clearComponentStyles, injectComponentStyles } from '#lib/test-utils/component-styles.ts';
import { reactiveProps } from '#lib/test-utils/reactive-props.svelte.ts';

function refused(status: number, path: string, refusal: Message) {
	return new ApiError(status, 'Sentence of the server', path, null, '', null, null, refusal);
}

const jobStore = vi.hoisted(() => {
	let value: { job: Record<string, unknown> }[] = [];
	const subscribers = new Set<(jobs: typeof value) => void>();
	return {
		activeJobs: {
			subscribe(run: (jobs: typeof value) => void) {
				run(value);
				subscribers.add(run);
				return () => subscribers.delete(run);
			},
			set(next: typeof value) {
				value = next;
				for (const run of subscribers) run(value);
			},
			update(fn: (jobs: typeof value) => typeof value) {
				this.set(fn(value));
			}
		}
	};
});

const addLoraSample = vi.fn();
const patchLoraSample = vi.fn();
const deleteLoraSample = vi.fn();
const listOwnPlayableTakes = vi.fn();
const addLoraSampleFromGeneration = vi.fn();
const refreshLora = vi.fn();
const trainLora = vi.fn();
const addToast = vi.fn();
const fetchJob = vi.fn();
const cancelJob = vi.fn();
const trackJob = vi.fn();
const removeJob = vi.fn();

vi.mock('#lib/api/client.ts', () => ({
	ApiError,
	addLoraSample: (...args: unknown[]) => addLoraSample(...args),
	patchLoraSample: (...args: unknown[]) => patchLoraSample(...args),
	deleteLoraSample: (...args: unknown[]) => deleteLoraSample(...args)
}));

vi.mock('#lib/api/loras.ts', async (importOriginal) => ({
	...(await importOriginal<typeof import('#lib/api/loras.ts')>()),
	listOwnPlayableTakes: (...args: unknown[]) => listOwnPlayableTakes(...args),
	addLoraSampleFromGeneration: (...args: unknown[]) => addLoraSampleFromGeneration(...args)
}));

vi.mock('#lib/stores/loras.ts', async (importOriginal) => ({
	...(await importOriginal<typeof import('#lib/stores/loras.ts')>()),
	voiceModels: (await import('svelte/store')).writable([
		{ id: 'sft', is_active: true },
		{ id: 'xl-turbo', is_active: false }
	]),
	refreshLora: (...args: unknown[]) => refreshLora(...args),
	trainLora: (...args: unknown[]) => trainLora(...args)
}));

vi.mock('#lib/api/jobs.ts', () => ({
	fetchJob: (...args: unknown[]) => fetchJob(...args),
	cancelJob: (...args: unknown[]) => cancelJob(...args)
}));

vi.mock('#lib/stores/jobs.ts', async () => ({
	activeJobs: jobStore.activeJobs,
	isActiveJobStatus: (
		await vi.importActual<typeof import('#lib/stores/jobs.ts')>('#lib/stores/jobs.ts')
	).isActiveJobStatus,
	trackJob: (...args: unknown[]) => trackJob(...args),
	removeJob: (...args: unknown[]) => removeJob(...args)
}));

vi.mock('#lib/stores/toast.ts', () => ({ addToast: (...args: unknown[]) => addToast(...args) }));

import LoraDetail from './LoraDetail.svelte';
import loraDetailSource from './LoraDetail.svelte?raw';

let mounted: ReturnType<typeof mount> | undefined;

function lora(overrides: Partial<UserLoraItem> = {}): UserLoraItem {
	return {
		id: 'l1',
		user_id: 'u1',
		name: 'My Tenor',
		slug: 'my-tenor',
		status: 'draft',
		model_mode: 'sft',
		created_at: '2026-09-05T00:00:00Z',
		deleted_at: null,
		samples: [],
		training_cancelled: false,
		...overrides
	};
}

function sample(id: string, caption: string, lyrics: string, position: number): UserLoraSampleItem {
	return {
		id,
		user_lora_id: 'l1',
		caption,
		lyrics,
		position,
		created_at: '2026-09-05T00:00:00Z',
		updated_at: '2026-09-05T00:00:00Z'
	};
}

function job(overrides: Record<string, unknown> = {}) {
	return {
		id: 'training-job',
		type: 'lora_training',
		status: 'queued',
		progress: 0,
		current_epoch: null,
		train_epochs: null,
		remaining_time_estimate: null,
		queue_reason: null,
		queue_reason_message: null,
		queue_position: null,
		error: null,
		error_type: null,
		started_at: null,
		completed_at: null,
		...overrides
	};
}

async function renderProps(props: { lora: UserLoraItem }): Promise<HTMLElement> {
	const target = document.createElement('div');
	document.body.append(target);
	mounted = mount(LoraDetail, { target, props });
	await tick();
	return target;
}

function render(loraItem = lora()): Promise<HTMLElement> {
	return renderProps({ lora: loraItem });
}

beforeEach(() => {
	addLoraSample.mockReset();
	patchLoraSample.mockReset();
	deleteLoraSample.mockReset();
	listOwnPlayableTakes.mockReset();
	addLoraSampleFromGeneration.mockReset();
	refreshLora.mockReset().mockResolvedValue(lora());
	trainLora.mockReset();
	addToast.mockReset();
	fetchJob.mockReset();
	cancelJob.mockReset();
	trackJob.mockReset();
	removeJob.mockReset();
	jobStore.activeJobs.set([]);
	removeJob.mockImplementation((jobId: string) =>
		jobStore.activeJobs.update((jobs) => jobs.filter((entry) => entry.job.id !== jobId))
	);
});

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	clearComponentStyles();
});

describe('LoraDetail', () => {
	it('copies a selected own take and refreshes its owner', async () => {
		listOwnPlayableTakes.mockResolvedValueOnce([
			{
				generation_id: 'g1',
				song_title: 'Glass River',
				generation_number: 4,
				audio_url: '/audio/u1/g1.mp3',
				caption: 'warm tenor',
				lyrics: 'A line from the take'
			}
		]);
		addLoraSampleFromGeneration.mockResolvedValueOnce({ id: 's1' });
		refreshLora.mockResolvedValueOnce({
			...lora(),
			samples: [sample('s1', 'warm tenor', 'A line from the take', 0)]
		});
		const target = await render();

		target.querySelector<HTMLButtonElement>('.own-takes-toggle')?.click();
		await vi.waitFor(() => expect(target.textContent).toContain('Glass River'));
		target.querySelector<HTMLButtonElement>('.use-take-btn')?.click();

		await vi.waitFor(() => expect(addLoraSampleFromGeneration).toHaveBeenCalledWith('l1', 'g1'));
		await vi.waitFor(() => expect(refreshLora).toHaveBeenCalledWith('l1'));
		expect(addLoraSample).not.toHaveBeenCalled();
	});

	it('shows the words of the refusal key when copying a take is rejected', async () => {
		listOwnPlayableTakes.mockResolvedValueOnce([
			{
				generation_id: 'g1',
				song_title: 'Glass River',
				generation_number: 4,
				audio_url: '/audio/u1/g1.mp3',
				caption: 'warm tenor',
				lyrics: 'A line from the take'
			}
		]);
		const sentence = words['voiceRefusal.sampleLimit']({ maximum: '20' });
		addLoraSampleFromGeneration.mockRejectedValueOnce(
			refused(409, '/api/loras/l1', {
				key: 'voiceRefusal.sampleLimit',
				values: { maximum: '20' }
			})
		);
		const target = await render();

		target.querySelector<HTMLButtonElement>('.own-takes-toggle')?.click();
		await vi.waitFor(() => expect(target.querySelector('.use-take-btn')).not.toBeNull());
		target.querySelector<HTMLButtonElement>('.use-take-btn')?.click();

		await vi.waitFor(() =>
			expect(target.querySelector('[role="alert"]')?.textContent).toBe(sentence)
		);
		expect(addToast).toHaveBeenCalledWith(sentence, 'error');
	});

	it('saves only the edited field of a sample whose other field is still empty', async () => {
		patchLoraSample.mockResolvedValue({ id: 's1' });
		refreshLora.mockResolvedValue(lora());
		const target = await render(lora({ samples: [sample('s1', '', '', 0)] }));
		const caption = target.querySelector<HTMLTextAreaElement>('#caption-s1');
		const lyrics = target.querySelector<HTMLTextAreaElement>('#lyrics-s1');
		if (!caption || !lyrics) throw new Error('Expected sample fields');

		caption.value = 'warm tenor';
		caption.dispatchEvent(new Event('blur'));
		await vi.waitFor(() => expect(patchLoraSample).toHaveBeenCalledTimes(1));
		lyrics.value = 'A line';
		lyrics.dispatchEvent(new Event('blur'));
		await vi.waitFor(() => expect(patchLoraSample).toHaveBeenCalledTimes(2));

		expect(patchLoraSample).toHaveBeenNthCalledWith(1, 'l1', 's1', { caption: 'warm tenor' });
		expect(patchLoraSample).toHaveBeenNthCalledWith(2, 'l1', 's1', { lyrics: 'A line' });
	});

	it.each([
		['caption', '#caption-s1'],
		['lyrics', '#lyrics-s1']
	])('puts the saved %s back when its field is cleared and left', async (fieldName, selector) => {
		const target = await render(lora({ samples: [sample('s1', 'warm tenor', 'A line', 0)] }));
		const field = target.querySelector<HTMLTextAreaElement>(selector);
		if (!field) throw new Error('Expected sample field');

		field.value = '  ';
		field.dispatchEvent(new Event('blur'));

		expect(field.value).toBe(fieldName === 'caption' ? 'warm tenor' : 'A line');
		expect(patchLoraSample).not.toHaveBeenCalled();
	});

	it('uploads an audio file with the entered caption and lyrics', async () => {
		addLoraSample.mockResolvedValueOnce({ id: 's1' });
		refreshLora.mockResolvedValueOnce(lora());
		const target = await render();
		const file = new File(['audio'], 'sample.wav', { type: 'audio/wav' });
		const input = target.querySelector<HTMLInputElement>('input[type="file"]');
		if (!input) throw new Error('Expected sample file input');
		Object.defineProperty(input, 'files', { value: [file] });
		input.dispatchEvent(new Event('change', { bubbles: true }));
		await tick();
		const fields = target.querySelectorAll<HTMLTextAreaElement>('.drop-zone textarea');
		const caption = fields[0];
		const lyrics = fields[1];
		if (!caption || !lyrics) throw new Error('Expected sample metadata fields');
		caption.value = 'warm tenor';
		caption.dispatchEvent(new Event('input', { bubbles: true }));
		lyrics.value = 'A line';
		lyrics.dispatchEvent(new Event('input', { bubbles: true }));
		await tick();

		const button = target.querySelector<HTMLButtonElement>('.add-sample-btn');
		expect(button).not.toBeDisabled();
		button?.click();
		await vi.waitFor(() =>
			expect(addLoraSample).toHaveBeenCalledWith('l1', file, 'warm tenor', 'A line')
		);
	});

	it('renders worker waiting data received from the training job stream', async () => {
		const queuedJob = job({
			queue_reason: 'Waiting for queued generations on this GPU.',
			queue_reason_message: { key: 'jobWait.queuedGenerations', values: {} },
			queue_position: 2
		});
		fetchJob.mockResolvedValueOnce(queuedJob);
		const target = await render(lora({ status: 'queued', training_job_id: queuedJob.id }));

		jobStore.activeJobs.set([{ job: queuedJob }]);
		await tick();

		expect(target.textContent).toContain(words['voiceDetail.waiting']);
		expect(target.textContent).toContain(words['jobWait.queuedGenerations']);
		expect(target.textContent).toContain(words['voiceDetail.queuePosition']({ position: '2' }));
		await vi.waitFor(() =>
			expect(trackJob).toHaveBeenCalledWith(queuedJob, { voiceName: 'My Tenor' })
		);
	});

	it('words a queue wait the page has no key for as the default wait and reports the key', async () => {
		const report = vi.spyOn(console, 'error').mockImplementation(() => {});
		const queuedJob = job({
			queue_reason_message: messageFromWire('jobWait.retired'),
			queue_position: null
		});
		fetchJob.mockResolvedValueOnce(queuedJob);
		const target = await render(lora({ status: 'queued', training_job_id: queuedJob.id }));

		jobStore.activeJobs.set([{ job: queuedJob }]);
		await tick();

		expect(target.textContent).toContain(words['voiceDetail.waitingDefault']);
		expect(report).toHaveBeenCalledWith(expect.stringContaining('jobWait.retired'));
		report.mockRestore();
	});

	it('renders epoch progress and the remaining estimate received from the training job stream', async () => {
		const runningJob = job({
			status: 'running',
			current_epoch: 31,
			train_epochs: 50,
			remaining_time_estimate: 522
		});
		fetchJob.mockResolvedValueOnce(runningJob);
		const target = await render(lora({ status: 'training', training_job_id: runningJob.id }));

		jobStore.activeJobs.set([{ job: runningJob }]);
		await tick();

		expect(target.textContent).toContain(
			words['voiceDetail.epoch']({ current: '31', total: '50' })
		);
		expect(target.textContent).toContain(words['voiceDetail.remainingMinutes']({ minutes: '9' }));
		expect(target.querySelector<HTMLElement>('.progress-track span')?.style.width).toBe('62%');
	});

	it('does not render sixty minutes after rounding a remaining training estimate', async () => {
		const runningJob = job({
			status: 'running',
			current_epoch: 31,
			train_epochs: 50,
			remaining_time_estimate: 7199
		});
		fetchJob.mockResolvedValueOnce(runningJob);
		const target = await render(lora({ status: 'training', training_job_id: runningJob.id }));

		jobStore.activeJobs.set([{ job: runningJob }]);
		await tick();

		expect(target.textContent).toContain(
			words['voiceDetail.remainingHours']({ hours: '2', minutes: '0' })
		);
		expect(target.textContent).not.toContain('60m');
	});

	it('names the calculating remaining-time state from the training job stream', async () => {
		const runningJob = job({
			status: 'running',
			current_epoch: 0,
			train_epochs: 50,
			remaining_time_estimate: 'calculating'
		});
		fetchJob.mockResolvedValueOnce(runningJob);
		const target = await render(lora({ status: 'training', training_job_id: runningJob.id }));

		jobStore.activeJobs.set([{ job: runningJob }]);
		await tick();

		expect(target.textContent).toContain(words['voiceDetail.remainingCalculating']);
	});

	const threeSamples = [0, 1, 2].map((position) =>
		sample(`s${position}`, 'caption', 'lyrics', position)
	);
	const cancelledVoice = (overrides: Partial<UserLoraItem> = {}) =>
		lora({
			training_cancelled: true,
			training_job_id: 'training-job',
			training_model: 'sft',
			samples: threeSamples,
			...overrides
		});

	it.each(['queued', 'preprocessing', 'training', 'exporting'] as const)(
		'says a cancelled %s training is cancelled and when the voice can be trained again',
		async (status) => {
			jobStore.activeJobs.set([{ job: job({ status: 'running' }) }]);
			const target = await render(cancelledVoice({ status, storage_path: 'old/model' }));

			const section = target.querySelector('.training-progress');
			expect(section?.textContent).toContain(words['voiceDetail.trainingCancelled']);
			expect(section?.textContent).toContain(words['voiceDetail.cancelWait']);
			expect(target.querySelector('.cancel-training-btn')).toBeNull();
			expect(target.querySelector('.progress-track')).toBeNull();
			expect(target.querySelector('.banner')).toBeNull();
			const train = target.querySelector<HTMLButtonElement>('.train-btn');
			expect(train?.textContent?.trim()).toBe(words['voiceDetail.trainVoice']);
			expect(train).toBeDisabled();
			expect(fetchJob).not.toHaveBeenCalled();
		}
	);

	it.each([
		{ status: 'draft' as const, button: words['voiceDetail.trainVoice'] },
		{ status: 'ready' as const, button: words['voiceDetail.trainAgain'] },
		{ status: 'failed' as const, button: words['voiceDetail.trainAgain'] }
	])(
		'keeps the neutral cancelled line on a stopped $status voice and offers to train it',
		async ({ status, button }) => {
			const target = await render(
				cancelledVoice({
					status,
					error_message: { key: 'voiceFailure.crashed', values: {} }
				})
			);

			const section = target.querySelector('.training-progress');
			expect(section?.textContent).toContain(words['voiceDetail.trainingCancelled']);
			expect(section?.textContent).not.toContain(words['voiceDetail.cancelWait']);
			expect(target.querySelector('.banner')).toBeNull();
			const train = target.querySelector<HTMLButtonElement>('.train-btn');
			expect(train?.textContent?.trim()).toBe(button);
			expect(train).not.toBeDisabled();
		}
	);

	it('reads the voice again as soon as its training is cancelled', async () => {
		const runningJob = job({ status: 'running', current_epoch: 31, train_epochs: 50 });
		const training = lora({ status: 'training', training_job_id: runningJob.id });
		const props = reactiveProps({ lora: training });
		fetchJob.mockResolvedValueOnce(runningJob);
		cancelJob.mockResolvedValueOnce(job({ status: 'cancelled' }));
		refreshLora.mockImplementationOnce(async () => {
			props.lora = cancelledVoice({ status: 'training' });
			return props.lora;
		});
		const target = await renderProps(props);
		jobStore.activeJobs.set([{ job: runningJob }]);
		await tick();

		target.querySelector<HTMLButtonElement>('.cancel-training-btn')?.click();

		await vi.waitFor(() => expect(removeJob).toHaveBeenCalledWith(runningJob.id));
		expect(refreshLora).toHaveBeenCalledWith('l1');
		expect(target.querySelector('.training-progress')?.textContent).toContain(
			words['voiceDetail.cancelWait']
		);
	});

	it('reads the voice again when the server refuses the cancel', async () => {
		const runningJob = job({ status: 'running' });
		fetchJob.mockResolvedValueOnce(runningJob);
		cancelJob.mockRejectedValueOnce(
			refused(409, '/api/jobs/training-job/cancel', { key: 'jobRefusal.notFound', values: {} })
		);
		const target = await render(lora({ status: 'training', training_job_id: runningJob.id }));
		jobStore.activeJobs.set([{ job: runningJob }]);
		await tick();

		target.querySelector<HTMLButtonElement>('.cancel-training-btn')?.click();

		await vi.waitFor(() => expect(refreshLora).toHaveBeenCalledWith('l1'));
		expect(removeJob).not.toHaveBeenCalled();
	});

	it('reads the voice again when the server refuses to start a training', async () => {
		trainLora.mockRejectedValueOnce(
			refused(409, '/api/loras/l1/train', { key: 'voiceRefusal.alreadyTraining', values: {} })
		);
		const target = await render(lora({ training_model: 'sft', samples: threeSamples }));

		target.querySelector<HTMLButtonElement>('.train-btn')?.click();

		await vi.waitFor(() => expect(refreshLora).toHaveBeenCalledWith('l1'));
		expect(target.querySelector('.training-error')?.textContent).toBe(
			words['voiceRefusal.alreadyTraining']
		);
	});

	async function pressTrain(target: HTMLElement): Promise<HTMLButtonElement> {
		const train = target.querySelector<HTMLButtonElement>('.train-btn');
		if (!train) throw new Error('Expected the train button');
		train.focus();
		train.click();
		await tick();
		return train;
	}

	async function confirmRetrain(): Promise<void> {
		const confirm = Array.from(
			document.querySelectorAll<HTMLButtonElement>('[role="dialog"] button')
		).find((button) => button.textContent?.trim() === words['voiceDetail.trainAgain']);
		if (!confirm) throw new Error('Expected the retrain question');
		confirm.focus();
		confirm.click();
		await tick();
	}

	it.each([
		{ training: 'a retraining', status: 'ready' as const, answer: confirmRetrain },
		{ training: 'a first training', status: 'draft' as const, answer: async () => {} }
	])(
		'moves the focus to the training section after $training starts',
		async ({ status, answer }) => {
			const voice = lora({ status, training_model: 'sft', samples: threeSamples });
			const props = reactiveProps({ lora: voice });
			const queued = lora({ ...voice, status: 'queued', training_job_id: 'training-job' });
			trainLora.mockImplementationOnce(async () => {
				props.lora = queued;
				return queued;
			});
			fetchJob.mockResolvedValueOnce(job());
			trackJob.mockImplementationOnce((started) => jobStore.activeJobs.set([{ job: started }]));
			const target = await renderProps(props);

			await pressTrain(target);
			await answer();

			await vi.waitFor(() => {
				const section = target.querySelector('.training-progress');
				expect(section).not.toBeNull();
				expect(document.activeElement).toBe(section);
			});
			const heading = document.activeElement?.getAttribute('aria-labelledby') ?? '';
			expect(document.getElementById(heading)?.textContent?.trim()).toBe(
				words['voiceDetail.training']
			);
		}
	);

	it('gives the focus back to the train button when the server refuses a retraining', async () => {
		trainLora.mockImplementationOnce(async () => {
			await tick();
			// A browser drops the focus of a control that turns disabled; jsdom keeps it there.
			const elsewhere = document.body.appendChild(document.createElement('input'));
			elsewhere.focus();
			elsewhere.remove();
			throw refused(409, '/api/loras/l1/train', {
				key: 'voiceRefusal.alreadyTraining',
				values: {}
			});
		});
		const target = await render(
			lora({ status: 'ready', training_model: 'sft', samples: threeSamples })
		);

		const train = await pressTrain(target);
		await confirmRetrain();

		await vi.waitFor(() => {
			expect(target.querySelector('.training-error')).not.toBeNull();
			expect(document.activeElement).toBe(train);
		});
	});

	it.each([
		{
			reread: 'the voice is already training elsewhere',
			refusal: { key: 'voiceRefusal.alreadyTraining', values: {} } as Message,
			now: { status: 'queued' as const, training_job_id: 'training-job' },
			target: '.training-progress',
			personMovesOn: false
		},
		{
			reread: 'a sample was removed elsewhere',
			refusal: {
				key: 'voiceRefusal.tooFewSamples',
				values: { minimum: '3', have: '2' }
			} as Message,
			now: { samples: threeSamples.slice(1) },
			target: '.training-error',
			personMovesOn: false
		},
		{
			reread: 'the voice is already training elsewhere, on the control the person moved to',
			refusal: { key: 'voiceRefusal.alreadyTraining', values: {} } as Message,
			now: { status: 'queued' as const, training_job_id: 'training-job' },
			target: '.training-progress',
			personMovesOn: true
		}
	])(
		'keeps the focus off the page when a start is refused because $reread',
		async ({ refusal, now, target: expected, personMovesOn }) => {
			const elsewhere = document.body.appendChild(document.createElement('input'));
			const voice = lora({ training_model: 'sft', samples: threeSamples });
			const props = reactiveProps({ lora: voice });
			trainLora.mockRejectedValueOnce(refused(409, '/api/loras/l1/train', refusal));
			refreshLora.mockImplementationOnce(async () => {
				await tick();
				if (personMovesOn) elsewhere.focus();
				props.lora = lora({ ...voice, ...now });
				return props.lora;
			});
			fetchJob.mockResolvedValueOnce(job());
			trackJob.mockImplementationOnce((started) => jobStore.activeJobs.set([{ job: started }]));
			const target = await renderProps(props);

			const train = await pressTrain(target);

			await vi.waitFor(() => expect(target.querySelector(expected)).not.toBeNull());
			// The focus moves, or stays, in the microtasks after the re-read.
			await new Promise((resolve) => setTimeout(resolve));
			expect(document.activeElement).toBe(
				personMovesOn ? elsewhere : target.querySelector(expected)
			);
			expect(train.disabled).toBe(true);
		}
	);

	it('words a failed voice reason from its message and keeps the heading', async () => {
		const target = await render(
			lora({
				status: 'failed',
				error_message: {
					key: 'voiceFailure.modeMismatch',
					values: { workerMode: "'sft'", requestedMode: "'turbo'" }
				}
			})
		);

		const banner = target.querySelector('.banner.error');
		expect(banner?.textContent).toContain(words['voiceDetail.trainingFailed']);
		expect(banner?.textContent).toContain(
			words['voiceFailure.modeMismatch']({ workerMode: "'sft'", requestedMode: "'turbo'" })
		);
	});

	it('shows why the retraining failed on a voice that stays ready with its old model', async () => {
		const target = await render(
			lora({
				status: 'ready',
				error_message: { key: 'voiceFailure.gpuOutOfMemory', values: { model: 'XL-TURBO' } }
			})
		);

		const banner = target.querySelector('.banner.error');
		expect(banner?.textContent).toContain(words['voiceDetail.trainingFailed']);
		expect(banner?.textContent).toContain(
			words['voiceFailure.gpuOutOfMemory']({ model: 'XL-TURBO' })
		);
	});

	it('shows only the heading of a failed voice whose message key the page lacks and reports the key', async () => {
		const report = vi.spyOn(console, 'error').mockImplementation(() => {});
		const target = await render(
			lora({ status: 'failed', error_message: messageFromWire('voiceFailure.retired') })
		);

		const banner = target.querySelector('.banner.error');
		expect(banner?.textContent?.trim()).toBe(words['voiceDetail.trainingFailed']);
		expect(report).toHaveBeenCalledWith(expect.stringContaining('voiceFailure.retired'));
		report.mockRestore();
	});

	it('waits for a model choice before a new voice can be trained', async () => {
		trainLora.mockResolvedValueOnce(lora({ status: 'queued' }));
		const target = await render(
			lora({
				samples: [
					sample('s1', 'one', 'one', 0),
					sample('s2', 'two', 'two', 1),
					sample('s3', 'three', 'three', 2)
				]
			})
		);
		const train = target.querySelector<HTMLButtonElement>('.train-btn');
		const model = target.querySelector<HTMLSelectElement>('select');
		if (!train || !model) throw new Error('Expected the model select and the train button');
		expect(train.disabled).toBe(true);

		model.value = 'xl-turbo';
		model.dispatchEvent(new Event('change', { bubbles: true }));
		await tick();
		train.click();

		await vi.waitFor(() => expect(trainLora).toHaveBeenCalledWith('l1', 'xl-turbo'));
	});

	it('drops an unsent model pick once a training runs and keeps the model tried last', async () => {
		const failed = lora({ status: 'failed', training_model: 'sft' });
		const props = reactiveProps({ lora: failed });
		const target = await renderProps(props);
		const model = target.querySelector<HTMLSelectElement>('select');
		if (!model) throw new Error('Expected the model select');
		model.value = 'xl-turbo';
		model.dispatchEvent(new Event('change', { bubbles: true }));
		await tick();

		props.lora = lora({ status: 'training', training_model: 'sft' });
		await tick();
		props.lora = failed;
		await tick();

		expect(model.value).toBe('sft');
	});

	it('wraps the complete queue-limit sentence without truncation in a 375 px container', async () => {
		const sentence = words['voiceRefusal.trainingQueueFull']({ waiting: '2' });
		trainLora.mockRejectedValueOnce(
			refused(409, '/api/loras/l1/train', {
				key: 'voiceRefusal.trainingQueueFull',
				values: { waiting: '2' }
			})
		);
		const target = await render(
			lora({
				status: 'failed',
				training_model: 'sft',
				error_message: {
					key: 'voiceFailure.recorded',
					values: { cause: 'The worker restarted before epoch 31 could finish.' }
				},
				samples: [
					sample('s1', 'one', 'one', 0),
					sample('s2', 'two', 'two', 1),
					sample('s3', 'three', 'three', 2)
				]
			})
		);

		target.querySelector<HTMLButtonElement>('.train-btn')?.click();

		await vi.waitFor(() =>
			expect(target.querySelector('.training-error')?.textContent).toBe(sentence)
		);
		target.style.width = '375px';
		const trainingError = target.querySelector<HTMLElement>('.training-error');
		if (!trainingError) throw new Error('Expected inline training error');
		injectComponentStyles(loraDetailSource, 'LoraDetail.svelte', trainingError);
		const errorStyle = getComputedStyle(trainingError);
		expect(errorStyle.overflowWrap).toBe('anywhere');
		expect(errorStyle.whiteSpace).toBe('pre-line');
		expect(errorStyle.overflow).not.toBe('hidden');
		expect(errorStyle.textOverflow).not.toBe('ellipsis');
		expect(target.querySelector('.banner.error')?.textContent).toContain(
			'The worker restarted before epoch 31 could finish.'
		);
		expect(target.querySelector<HTMLButtonElement>('.train-btn')?.textContent).toBe(
			words['voiceDetail.trainAgain']
		);
	});

	it.each([
		{
			status: 'queued' as const,
			banner: words['voiceDetail.lockedQueued'],
			button: words['voiceDetail.trainButtonQueued']
		},
		{
			status: 'preprocessing' as const,
			banner: words['voiceDetail.lockedPreprocessing'],
			button: words['voiceDetail.trainButtonPreprocessing']
		},
		{
			status: 'training' as const,
			banner: words['voiceDetail.lockedTraining'],
			button: words['voiceDetail.trainButtonTraining']
		},
		{
			status: 'exporting' as const,
			banner: words['voiceDetail.lockedExporting'],
			button: words['voiceDetail.trainButtonExporting']
		}
	])(
		'words a $status voice in its lock banner and train button',
		async ({ status, banner, button }) => {
			const target = await render(lora({ status }));

			expect(target.querySelector('.banner')?.textContent).toBe(banner);
			expect(target.querySelector('.train-btn')?.textContent?.trim()).toBe(button);
		}
	);

	it.each([
		{
			count: 0,
			problem: words['voiceDetail.needSamples'](LORA_MIN_SAMPLES_FOR_TRAINING, { have: '0' })
		},
		{
			count: 2,
			problem: words['voiceDetail.needSamples'](LORA_MIN_SAMPLES_FOR_TRAINING, { have: '2' })
		}
	])('asks for the missing samples when a voice has $count', async ({ count, problem }) => {
		const samples = Array.from({ length: count }, (_, i) =>
			sample(`s${i}`, 'caption', 'lyrics', i)
		);
		const target = await render(lora({ samples }));

		expect(target.querySelector('.problems')?.textContent).toContain(problem);
	});

	it.each([
		{
			entry: 'picked',
			arrive: (target: HTMLElement, file: File) => {
				const input = target.querySelector<HTMLInputElement>('input[type="file"]');
				if (!input) throw new Error('Expected sample file input');
				Object.defineProperty(input, 'files', { value: [file] });
				input.dispatchEvent(new Event('change', { bubbles: true }));
			}
		},
		{
			entry: 'dropped',
			arrive: (target: HTMLElement, file: File) => {
				const zone = target.querySelector<HTMLElement>('.drop-zone');
				if (!zone) throw new Error('Expected sample drop zone');
				const drop = new Event('drop', { bubbles: true, cancelable: true });
				Object.defineProperty(drop, 'dataTransfer', { value: { files: [file] } });
				zone.dispatchEvent(drop);
			}
		}
	])('names the accepted formats when a $entry file is not audio', async ({ arrive }) => {
		const target = await render();
		arrive(target, new File(['x'], 'notes.txt'));

		expect(addToast).toHaveBeenCalledWith(
			words['voiceDetail.unsupportedFormat']({ formats: formatList(LORA_AUDIO_EXTENSIONS) }),
			'error'
		);
	});
});
