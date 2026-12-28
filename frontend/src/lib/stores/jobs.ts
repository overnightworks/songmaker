import { writable, get } from 'svelte/store';
import {
	GENERATE_TAKE_ARRIVAL_WAIT_MS,
	JOB_STREAM_MAX_CONNECTION_ERRORS,
	JOB_TYPE_CHAT,
	JOB_TYPE_COVER,
	JOB_TYPE_GENERATE,
	JOB_TYPE_LORA_TRAINING
} from '#lib/constants/jobs.ts';
import {
	fetchActiveGeneration,
	fetchJob,
	fetchLastFailedGeneration,
	type JobStatus
} from '#lib/api/client.ts';
import { ApiError, isNotFound } from '#lib/api/fetch.ts';
import { openJobEventStream } from '#lib/api/jobs.ts';
import { GENERATION_UNAVAILABLE_ERROR_TYPE } from '#lib/api/types.ts';
import { offline } from '#lib/stores/connectivity.ts';
import { requestSongRefresh } from '#lib/stores/resourceSync.ts';
import {
	ImmediateReopenGap,
	nextReconnectDelayMs,
	watchReconnectOpportunities
} from '#lib/stores/sseReconnect.ts';
import { addToast } from '#lib/stores/toast.ts';
import { messageText, pageText, type TextKey } from '#lib/utils/page-words.ts';

// Each job's update changes only that job, and cancelling one job's reconnect
// leaves the other jobs' timers running.

// A cover's end is shown in place and a chat is never tracked, so neither has a toast. A voice
// training is announced under its voice's name instead of by its type.
type TrackedJobType = Exclude<
	JobStatus['type'],
	typeof JOB_TYPE_COVER | typeof JOB_TYPE_CHAT | typeof JOB_TYPE_LORA_TRAINING
>;
type JobEnd = 'completed' | 'partial' | 'failed';
type JobEndTexts = Record<TrackedJobType, Record<JobEnd | 'cancelled', TextKey>>;

const JOB_END_TEXT = {
	generate: {
		completed: 'jobEnd.generateCompleted',
		partial: 'jobEnd.generatePartial',
		cancelled: 'jobEnd.generateCancelled',
		failed: 'jobEnd.generateFailed'
	},
	score: {
		completed: 'jobEnd.scoreCompleted',
		partial: 'jobEnd.scorePartial',
		cancelled: 'jobEnd.scoreCancelled',
		failed: 'jobEnd.scoreFailed'
	},
	load_model_on_worker: {
		completed: 'jobEnd.modelLoadCompleted',
		partial: 'jobEnd.modelLoadPartial',
		cancelled: 'jobEnd.modelLoadCancelled',
		failed: 'jobEnd.modelLoadFailed'
	},
	download_model_on_worker: {
		completed: 'jobEnd.modelDownloadCompleted',
		partial: 'jobEnd.modelDownloadPartial',
		cancelled: 'jobEnd.modelDownloadCancelled',
		failed: 'jobEnd.modelDownloadFailed'
	}
} as const satisfies JobEndTexts;

function jobEndText(type: TrackedJobType, end: JobEnd): string {
	return pageText(JOB_END_TEXT[type][end]);
}

function jobCancelledText(type: TrackedJobType): string {
	return pageText(JOB_END_TEXT[type].cancelled);
}

export interface ActiveJob {
	job: JobStatus;
	songId?: string;
	albumId?: string;
	genId?: string;
	workerId?: string;
	mode?: string;
	/** The voice a training job trains. */
	voiceName?: string;
	/** A generate job that ended with takes, held until they are in its song's list. */
	awaitingTakes?: boolean;
	/**
	 * The job's stream failed and has not spoken since, so `job` is only what
	 * it last said -- online as much as offline.
	 */
	streamStale?: boolean;
}

type JobContext = Pick<
	ActiveJob,
	'songId' | 'albumId' | 'genId' | 'workerId' | 'mode' | 'voiceName'
>;

export const activeJobs = writable<ActiveJob[]>([]);

/**
 * The cause of the last failed generation, per song.
 *
 * A failed job leaves `activeJobs` right away, so without this its
 * error would only ever flash by in a toast. The song's take list keeps
 * showing the cause until the next generation starts or the user
 * dismisses it.
 */
interface GenerationFailure {
	message: string;
	unavailable: boolean;
}

export const generationFailures = writable<Record<string, GenerationFailure>>({});

// Bumped whenever a song's failure is resolved live (dismissed, or a fresh
// generate starts). hydrateGenerationFailure captures the epoch before its
// fetch and discards a late-arriving result once it no longer matches --
// a live update always wins over the page-load hydration fetch below.
const hydrationEpoch = new Map<string, number>();

export function dismissGenerationFailure(songId: string): void {
	hydrationEpoch.set(songId, (hydrationEpoch.get(songId) ?? 0) + 1);
	generationFailures.update((failures) =>
		Object.fromEntries(Object.entries(failures).filter(([id]) => id !== songId))
	);
}

// Wipes the per-song failure causes and which songs have had a live
// resolution, so each test starts clean. A session needs no reset: it ends
// with a fresh page load, so the next session never sees
// another user's failure.
export function resetGenerationFailuresForTests(): void {
	generationFailures.set({});
	hydrationEpoch.clear();
}

type PartialFields = Pick<JobStatus, 'error_message' | 'completed_takes' | 'take_count'>;
type FailureFields = Pick<JobStatus, 'error_message' | 'error_type'> &
	Partial<PartialFields & Pick<JobStatus, 'status'>>;

function failureMessage(job: FailureFields, type: TrackedJobType): string {
	return messageText(job.error_message) || jobEndText(type, 'failed');
}

/** A partial end names the takes that completed before its cause; one that finished no count says only its cause. */
function partialMessage(job: PartialFields, type: TrackedJobType): string {
	const cause = messageText(job.error_message);
	if (job.completed_takes == null || job.take_count == null) {
		return cause || jobEndText(type, 'partial');
	}
	return pageText('jobFailure.partialTakes', {
		completed: String(job.completed_takes),
		count: job.take_count,
		failed: String(job.take_count - job.completed_takes),
		cause: cause || jobEndText(type, 'partial')
	});
}

function generationFailure(job: FailureFields): GenerationFailure {
	return {
		message:
			job.status === 'partial'
				? partialMessage(job, JOB_TYPE_GENERATE)
				: failureMessage(job, JOB_TYPE_GENERATE),
		unavailable: job.error_type === GENERATION_UNAVAILABLE_ERROR_TYPE
	};
}

const SERVICE_UNAVAILABLE_STATUS = 503;

/**
 * A press the server refused as unavailable: it stored a FAILED job with the
 * line and answered 503 carrying that job's id. Shows the same lasting line a
 * reload shows, live -- the press already closed hydration for this song when
 * it dismissed the previous failure. Returns whether the error was such a
 * refusal; any other error is left to the caller.
 */
export function showGenerationUnavailableRefusal(songId: string, error: unknown): boolean {
	if (
		!(error instanceof ApiError) ||
		error.status !== SERVICE_UNAVAILABLE_STATUS ||
		error.errorType !== GENERATION_UNAVAILABLE_ERROR_TYPE ||
		error.jobId === null
	) {
		return false;
	}
	const failure = generationFailure({
		error_message: error.refusal,
		error_type: error.errorType
	});
	generationFailures.update((failures) => ({ ...failures, [songId]: failure }));
	return true;
}

/**
 * Recovers a song's failure banner after a reload or a later visit, when
 * the live SSE stream that would have reported it (see `streamJob` below)
 * is long gone. Queries the last failed generate job for the song; the
 * backend already suppresses it once a newer job or a newer non-archived
 * take exists.
 *
 * Once a song has had any live resolution this session (a dismiss, or a
 * fresh generate starting -- both bump its epoch), hydration for it is
 * skipped for the rest of the session: the live path is now the source of
 * truth and a dismiss must stick without a stale re-fetch reviving it. A
 * reload starts a fresh session (this module's state resets), so the fetch
 * runs again then. Never overwrites a failure a live update already set
 * (`songId in failures` check), and discards its result entirely once the
 * song's epoch has moved on from a live resolution while the fetch was in
 * flight.
 */
export async function hydrateGenerationFailure(songId: string): Promise<void> {
	if (songId in get(generationFailures)) return;
	if ((hydrationEpoch.get(songId) ?? 0) > 0) return;
	const result = await fetchLastFailedGeneration(songId).catch(() => null);
	if (!result?.job || (hydrationEpoch.get(songId) ?? 0) > 0) return;
	const failure = generationFailure(result.job);
	generationFailures.update((failures) =>
		songId in failures ? failures : { ...failures, [songId]: failure }
	);
}

/**
 * Where a job stream stands in its reconnection: `attempt` paces the backoff,
 * `spentFailures` counts what the give-up budget has used, and
 * `spendsOnFailure` says whether this connection's failure may use it.
 */
interface StreamRetry {
	attempt: number;
	spentFailures: number;
	spendsOnFailure: boolean;
}

const FRESH_STREAM: StreamRetry = { attempt: 1, spentFailures: 0, spendsOnFailure: true };

interface PendingReconnect {
	timer: ReturnType<typeof setTimeout>;
	attempt: number;
	spentFailures: number;
	reopenGap: ImmediateReopenGap;
}

const eventSources = new Map<string, EventSource>();
const pendingReconnects = new Map<string, PendingReconnect>();
const takeArrivalWaits = new Map<string, () => void>();
let stopWatchingReconnectOpportunities: (() => void) | null = null;

export function isActiveJobStatus(status: JobStatus['status']): boolean {
	return status === 'queued' || status === 'running';
}

function isTerminalJobStatus(status: JobStatus['status']): boolean {
	return (
		status === 'completed' || status === 'partial' || status === 'failed' || status === 'cancelled'
	);
}

function endedWithTakes(job: JobStatus): boolean {
	return job.status === 'completed' || job.status === 'partial';
}

function voiceNameOf(jobId: string, voiceName: string | undefined): string {
	if (voiceName === undefined) {
		throw new Error(`The voice training ${jobId} is tracked without its voice's name`);
	}
	return voiceName;
}

/** A cancelled voice training says nothing: the voice page shows it. */
function announceVoiceTraining(job: JobStatus, voiceName: string | undefined): void {
	if (job.status === 'cancelled') return;
	const name = voiceNameOf(job.id, voiceName);
	if (job.status === 'completed') {
		addToast(pageText('jobEnd.voiceTrainingCompleted', { name }), 'success');
		return;
	}
	const tone = job.status === 'partial' ? 'info' : 'error';
	const cause = messageText(job.error_message);
	if (cause) {
		addToast(pageText('jobEnd.voiceTrainingFailedCause', { name, cause }), tone);
		return;
	}
	const key =
		job.status === 'partial' ? 'jobEnd.voiceTrainingPartial' : 'jobEnd.voiceTrainingFailed';
	addToast(pageText(key, { name }), tone);
}

// A cover job's end is shown in place -- by the cover editor, or by the closed
// cover's mark, which coverActivity rereads when the run leaves activeJobs --
// so a toast would only announce the same outcome a second time.
function notifyTerminalJob(job: JobStatus, tracked: JobContext | undefined): void {
	if (job.type === JOB_TYPE_COVER || job.type === JOB_TYPE_CHAT) return;
	if (job.type === JOB_TYPE_LORA_TRAINING) {
		announceVoiceTraining(job, tracked?.voiceName);
		return;
	}
	const songId = tracked?.songId;
	if (job.status === 'completed') {
		addToast(jobEndText(job.type, 'completed'), 'success');
		return;
	}
	if (job.status === 'partial') {
		addToast(partialMessage(job, job.type), 'info');
		return;
	}
	if (job.status === 'cancelled') {
		addToast(jobCancelledText(job.type), 'info');
		return;
	}
	const message = failureMessage(job, job.type);
	if (songId && job.type === JOB_TYPE_GENERATE) {
		generationFailures.update((failures) => ({ ...failures, [songId]: generationFailure(job) }));
	}
	addToast(message, 'error');
}

/**
 * A generate job that made takes stays tracked, with its end status, until a
 * song refresh its end asked for has run while the page could reach the
 * server: the job's card is what the musician sees until the take replaces
 * it, so letting the job go at once -- or when a refresh failed offline --
 * would leave a moment with neither. The generate owner hides the
 * card as soon as the take is in the list; the wait, counted only while
 * online, bounds how long a refresh that never runs can keep it. The job says
 * it ended only when it goes, so a card still waiting for its take is the one
 * signal until then.
 */
function keepUntilSongRefreshed(
	jobId: string,
	job: JobStatus,
	songId: string,
	songRefresh: Promise<void>
): void {
	activeJobs.update((jobs) =>
		jobs.map((active) => (active.job.id === jobId ? { ...active, awaitingTakes: true } : active))
	);
	const letGo = (): void => {
		removeJob(jobId);
		notifyTerminalJob(job, { songId });
	};
	let bound: ReturnType<typeof setTimeout> | undefined;
	const stopWatchingConnectivity = offline.subscribe((isOffline) => {
		clearTimeout(bound);
		bound = isOffline ? undefined : setTimeout(letGo, GENERATE_TAKE_ARRIVAL_WAIT_MS);
	});
	const stopWaiting = (): void => {
		clearTimeout(bound);
		stopWatchingConnectivity();
	};
	takeArrivalWaits.set(jobId, stopWaiting);
	const stillWaiting = (): boolean => takeArrivalWaits.get(jobId) === stopWaiting;
	void refreshedWhileOnline(songId, songRefresh, stillWaiting).then(() => {
		if (stillWaiting()) letGo();
	});
}

async function refreshedWhileOnline(
	songId: string,
	songRefresh: Promise<void>,
	stillWaiting: () => boolean
): Promise<void> {
	await songRefresh;
	while (get(offline)) {
		await backOnline();
		if (!stillWaiting()) return;
		await requestSongRefresh(songId); // NOSONAR(S9382) each refresh happens only after the connection came back from the previous wait
	}
}

function backOnline(): Promise<void> {
	return new Promise((resolve) => {
		const stop = offline.subscribe((isOffline) => {
			if (isOffline) return;
			queueMicrotask(() => stop());
			resolve();
		});
	});
}

// A job that made takes refreshes its song too, not only the
// `generation.created` resource event: that event can fall into a gap while
// the resource stream reconnects (a phone's screen going off), and the take
// would then stay missing until the next navigation. Both triggers are
// idempotent: the resource-sync owner refetches the song and skips a take it
// already has.
function completeTrackedJob(jobId: string, job: JobStatus): void {
	closeStream(jobId);
	const tracked = get(activeJobs).find((active) => active.job.id === jobId);
	const songId = tracked?.songId;
	if (songId && endedWithTakes(job)) {
		const songRefresh = requestSongRefresh(songId);
		if (job.type === JOB_TYPE_GENERATE) {
			keepUntilSongRefreshed(jobId, job, songId, songRefresh);
			return;
		}
	}
	notifyTerminalJob(job, tracked);
	activeJobs.update((jobs) => jobs.filter((active) => active.job.id !== jobId));
}

export function trackJob(job: JobStatus, context: JobContext): void {
	const existing = get(activeJobs).some((active) => active.job.id === job.id);
	if (existing) {
		activeJobs.update((jobs) =>
			jobs.map((active) => (active.job.id === job.id ? { ...active, ...context, job } : active))
		);
		return;
	}
	activeJobs.update((jobs) => [...jobs, { job, ...context }]);
	if (context.songId && job.type === JOB_TYPE_GENERATE) dismissGenerationFailure(context.songId);
	streamJob(job.id);
}

export async function hydrateActiveGeneration(songId: string): Promise<void> {
	const job = await fetchActiveGeneration(songId);
	if (job) trackJob(job, { songId });
}

export function removeJob(jobId: string): void {
	stopTracking(jobId);
	activeJobs.update((jobs) => jobs.filter((j) => j.job.id !== jobId));
}

function stopTracking(jobId: string): void {
	cancelPendingReconnect(jobId);
	takeArrivalWaits.get(jobId)?.();
	takeArrivalWaits.delete(jobId);
	closeStream(jobId);
}

function closeStream(jobId: string): void {
	eventSources.get(jobId)?.close();
	eventSources.delete(jobId);
}

function isTracked(jobId: string): boolean {
	return get(activeJobs).some((active) => active.job.id === jobId);
}

/**
 * Opens the job's SSE connection and owns its reconnection: a dropped
 * connection closes itself here rather than leaning on the browser's flat
 * native EventSource retry (that flat retry across several concurrently
 * failing job streams floods the connection with ERR_QUIC errors)
 * and reopens after `nextReconnectDelayMs`, or at once when the
 * page gets a fresh chance to reach the server (`watchReconnectOpportunities`).
 *
 * The give-up budget counts only failures of timed retries while the page can
 * reach the server: a failure while `offline` says the connection is lost
 * never spends it, however many outages a take runs through, and a
 * reopen the page asked for (visible again, focus, back online) never spends
 * it either, so returning to the app during an outage cannot drop a running
 * job sooner. A connection that opens gives the budget back; a
 * message also puts the backoff back to its short first delay. When the
 * budget does run out online, the job is read again over REST
 * (`rereadAfterSpentBudget`) rather than dropped. `reopenGap` travels with the
 * job across every reopen, so the page's chances reopen it at most once per
 * gap however often the musician switches apps.
 *
 * The card reads stale only when a connection fails before it has said
 * anything: the server ends every healthy stream on a timer, and the reopen
 * that follows is not an outage.
 */
function streamJob(
	jobId: string,
	retry: StreamRetry = FRESH_STREAM,
	reopenGap = new ImmediateReopenGap()
): void {
	let current = retry;
	let spoke = false;

	const source = openJobEventStream(jobId);
	eventSources.set(jobId, source);

	source.onopen = () => {
		current = { ...current, spentFailures: 0, spendsOnFailure: true };
	};

	source.onmessage = (event: MessageEvent) => {
		current = FRESH_STREAM;
		spoke = true;
		const updated: JobStatus = JSON.parse(event.data);

		activeJobs.update((jobs) =>
			jobs.map((active) => (active.job.id === jobId ? withFreshStatus(active, updated) : active))
		);

		if (isTerminalJobStatus(updated.status)) {
			completeTrackedJob(jobId, updated);
		}
	};

	source.onerror = () => {
		closeStream(jobId);
		if (!spoke) markStreamStale(jobId);
		const spendsBudget = current.spendsOnFailure && !get(offline);
		const spentFailures = current.spentFailures + (spendsBudget ? 1 : 0);
		if (spentFailures >= JOB_STREAM_MAX_CONNECTION_ERRORS) {
			void rereadAfterSpentBudget(jobId, current.attempt, reopenGap);
			return;
		}
		scheduleReconnect(jobId, current.attempt, spentFailures, reopenGap);
	};
}

function withFreshStatus(active: ActiveJob, job: JobStatus): ActiveJob {
	const { streamStale: _wasStale, ...tracked } = active;
	return { ...tracked, job };
}

// A re-read end is final; a job the re-read finds still running stays stale
// until its reopened stream speaks, so the card does not flip live between
// two refused reopens.
function afterReread(active: ActiveJob, job: JobStatus): ActiveJob {
	return isTerminalJobStatus(job.status) ? withFreshStatus(active, job) : { ...active, job };
}

function markStreamStale(jobId: string): void {
	activeJobs.update((jobs) =>
		jobs.map((active) =>
			active.job.id === jobId && !active.streamStale ? { ...active, streamStale: true } : active
		)
	);
}

/**
 * The job stream failed its whole budget while the page was online, so the
 * job's own record answers instead: an ended job finishes as if its stream had
 * said so, a running one keeps its card and its stream starts a fresh budget,
 * and a re-read that fails for any other reason than a 404 (a lost network, a
 * 5xx, a 429) keeps following it. A job the server no longer knows goes
 * without a word of its own; its song refresh shows what is really there.
 */
async function rereadAfterSpentBudget(
	jobId: string,
	attempt: number,
	reopenGap: ImmediateReopenGap
): Promise<void> {
	let job: JobStatus;
	try {
		job = await fetchJob(jobId);
	} catch (err) {
		if (!isTracked(jobId)) return;
		if (isNotFound(err)) letUnknownJobGo(jobId);
		else scheduleReconnect(jobId, attempt, 0, reopenGap);
		return;
	}
	if (!isTracked(jobId)) return;
	activeJobs.update((jobs) =>
		jobs.map((active) => (active.job.id === jobId ? afterReread(active, job) : active))
	);
	if (isTerminalJobStatus(job.status)) completeTrackedJob(jobId, job);
	else scheduleReconnect(jobId, attempt, 0, reopenGap);
}

function letUnknownJobGo(jobId: string): void {
	const songId = get(activeJobs).find((active) => active.job.id === jobId)?.songId;
	removeJob(jobId);
	if (songId) void requestSongRefresh(songId);
}

function scheduleReconnect(
	jobId: string,
	attempt: number,
	spentFailures: number,
	reopenGap: ImmediateReopenGap
): void {
	const pending: PendingReconnect = {
		timer: setTimeout(() => retryAfterBackoff(jobId, pending), nextReconnectDelayMs(attempt)),
		attempt,
		spentFailures,
		reopenGap
	};
	pendingReconnects.set(jobId, pending);
	stopWatchingReconnectOpportunities ??= watchReconnectOpportunities(reconnectAllWaitingJobs);
}

function retryAfterBackoff(jobId: string, pending: PendingReconnect): void {
	cancelPendingReconnect(jobId);
	const retry = {
		attempt: pending.attempt + 1,
		spentFailures: pending.spentFailures,
		spendsOnFailure: true
	};
	streamJob(jobId, retry, pending.reopenGap);
}

function reconnectNow(jobId: string): void {
	const pending = pendingReconnects.get(jobId);
	pending?.reopenGap.run(() => {
		cancelPendingReconnect(jobId);
		const retry = {
			attempt: pending.attempt,
			spentFailures: pending.spentFailures,
			spendsOnFailure: false
		};
		streamJob(jobId, retry, pending.reopenGap);
	});
}

function reconnectAllWaitingJobs(): void {
	for (const jobId of pendingReconnects.keys()) reconnectNow(jobId);
}

function cancelPendingReconnect(jobId: string): void {
	const pending = pendingReconnects.get(jobId);
	if (pending === undefined) return;
	clearTimeout(pending.timer);
	pendingReconnects.delete(jobId);
	if (pendingReconnects.size > 0) return;
	stopWatchingReconnectOpportunities?.();
	stopWatchingReconnectOpportunities = null;
}
