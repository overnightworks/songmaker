import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Message } from '#lib/words/index.ts';
import { FakeJobEventSource } from '#lib/test-utils/event-sources.ts';
import { get } from 'svelte/store';

vi.mock('#lib/stores/resourceSync.ts', () => ({
	requestSongRefresh: () => Promise.resolve()
}));
vi.mock('#lib/api/client.ts', () => ({
	fetchActiveGeneration: vi.fn(),
	fetchJob: vi.fn(),
	fetchLastFailedGeneration: vi.fn()
}));

import {
	activeJobs,
	generationFailures,
	hydrateGenerationFailure,
	resetGenerationFailuresForTests,
	trackJob
} from './jobs';
import { toasts } from './toast';
import { resetConnectivityForTests } from './connectivity';
import { words } from '#lib/words/en.ts';
import { fetchLastFailedGeneration, type JobStatus } from '#lib/api/client.ts';

function jobStatus(overrides: Partial<JobStatus>): JobStatus {
	const defaults: JobStatus = {
		id: 'j1',
		type: 'generate',
		status: 'running',
		progress: 0,
		take_index: null,
		take_count: null,
		error_message: null,
		error_type: null,
		started_at: null,
		completed_at: null
	};
	return { ...defaults, ...overrides };
}

async function endJob(overrides: Partial<JobStatus>): Promise<string[]> {
	toasts.set([]);
	trackJob(jobStatus({ type: overrides.type }), { albumId: 'album-1', voiceName: 'My Tenor' });
	FakeJobEventSource.latest().emit(jobStatus(overrides));
	await vi.advanceTimersByTimeAsync(0);
	return get(toasts).map((toast) => toast.message);
}

beforeEach(() => {
	activeJobs.set([]);
	vi.stubGlobal('EventSource', FakeJobEventSource);
	vi.useFakeTimers();
});

afterEach(() => {
	resetConnectivityForTests();
	vi.useRealTimers();
	vi.unstubAllGlobals();
});

const ENDS = [
	['completed', 'completed'],
	['partial', 'partially completed'],
	['cancelled', 'cancelled'],
	['failed', 'failed']
] as const;

describe('the sentence a tracked job shows when it ends', () => {
	it.each(
		(['generate', 'score', 'load_model_on_worker', 'download_model_on_worker'] as const).flatMap(
			(type) => ENDS.map(([status, words]) => ({ type, status, sentence: `${type} ${words}` }))
		)
	)(
		'$type $status shows "$sentence" without a stored error',
		async ({ type, status, sentence }) => {
			expect(await endJob({ type, status })).toEqual([sentence]);
		}
	);

	it.each(['partial', 'failed'] as const)(
		'a stored failure message replaces the sentence of a %s job',
		async (status) => {
			const failure: Message = {
				key: 'jobFailure.workerReported',
				values: { cause: 'worker said no' }
			};
			expect(await endJob({ type: 'score', status, error_message: failure })).toEqual([
				'The worker reported: worker said no'
			]);
		}
	);

	it.each([
		['failed', 'jobEnd.generateFailed'],
		['partial', 'jobEnd.generatePartial']
	] as const)(
		'a stored failure with an empty cause shows the sentence of a %s job',
		async (status, key) => {
			const empty: Message = { key: 'jobFailure.recorded', values: { cause: '' } };
			expect(await endJob({ type: 'generate', status, error_message: empty })).toEqual([
				words[key]
			]);
		}
	);

	it('a server restart is worded from its stored message', async () => {
		const restarted: Message = { key: 'jobFailure.serverRestarted', values: {} };
		expect(
			await endJob({ status: 'failed', error_message: restarted, error_type: 'server_restart' })
		).toEqual(['Server restarted while job was in progress']);
	});

	it('a partial generate job names the takes that completed before its cause', async () => {
		const failure: Message = { key: 'jobFailure.generationFailed', values: {} };
		expect(
			await endJob({
				type: 'generate',
				status: 'partial',
				take_count: 4,
				completed_takes: 3,
				error_message: failure
			})
		).toEqual(['3/4 completed, 1 failed: Generating failed — try again.']);
	});

	it('a reloaded partial generate names the takes that completed before its cause', async () => {
		resetGenerationFailuresForTests();
		vi.mocked(fetchLastFailedGeneration).mockResolvedValue({
			job: jobStatus({
				status: 'partial',
				take_count: 2,
				completed_takes: 1,
				error_message: { key: 'jobFailure.generationFailed', values: {} }
			})
		});
		await hydrateGenerationFailure('s1');
		expect(get(generationFailures).s1).toEqual({
			message: '1/2 completed, 1 failed: Generating failed — try again.',
			unavailable: false
		});
	});

	it.each([
		['completed', 'My Tenor: training completed'],
		['partial', 'My Tenor: training partially completed'],
		['failed', 'My Tenor: training failed']
	] as const)('a %s voice training names the voice', async (status, sentence) => {
		expect(await endJob({ type: 'lora_training', status })).toEqual([sentence]);
	});

	it.each(['partial', 'failed'] as const)(
		'a %s voice training names the voice before its stored cause',
		async (status) => {
			const failure: Message = {
				key: 'jobFailure.workerReported',
				values: { cause: 'worker said no' }
			};
			expect(await endJob({ type: 'lora_training', status, error_message: failure })).toEqual([
				'My Tenor: The worker reported: worker said no'
			]);
		}
	);

	it('a cancelled voice training raises no toast, the voice page says so in place', async () => {
		expect(await endJob({ type: 'lora_training', status: 'cancelled' })).toEqual([]);
	});

	it('a chat job raises no toast', async () => {
		expect(await endJob({ type: 'chat', status: 'completed' })).toEqual([]);
	});
});
