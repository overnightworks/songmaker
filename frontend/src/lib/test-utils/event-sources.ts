import type { JobStatus } from '#lib/api/fetch.ts';
import type { GenerationCreatedResourceEvent, JobItem } from '#lib/api/types.ts';
import { EVENT_SOURCE_CLOSED } from '#lib/constants/resource-sync.ts';

// The two server-sent event ports the app opens, faked once each: the job
// stream delivers whole jobs through `onmessage`, the resource stream delivers
// named events through listeners, and the resource fake, like a browser, dispatches
// nothing once closed.

export class FakeJobEventSource {
	static readonly sources: FakeJobEventSource[] = [];
	readonly withCredentials: boolean;
	closed = false;
	onopen: (() => void) | null = null;
	onmessage: ((event: MessageEvent) => void) | null = null;
	onerror: ((event: Event) => void) | null = null;

	constructor(
		readonly url = '',
		init?: { withCredentials?: boolean }
	) {
		this.withCredentials = init?.withCredentials ?? false;
		FakeJobEventSource.sources.push(this);
	}

	static latest(): FakeJobEventSource {
		const source = FakeJobEventSource.sources.at(-1);
		if (!source) throw new Error('No job event source was opened.');
		return source;
	}

	close(): void {
		this.closed = true;
	}

	open(): void {
		this.onopen?.();
	}

	emit(job: JobStatus | JobItem): void {
		this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(job) }));
	}

	fail(): void {
		this.onerror?.(new Event('error'));
	}
}

const EVENT_SOURCE_CONNECTING = 0;

let greetingOnOpen = false;

type Listener = (event: Event) => void;

export class FakeResourceEventSource {
	static readonly sources: FakeResourceEventSource[] = [];
	readonly withCredentials: boolean;
	resumeId: string | null = null;
	closed = false;
	readyState = EVENT_SOURCE_CONNECTING;
	onerror: Listener | null = null;
	private readonly listeners = new Map<string, Set<Listener>>();

	/** Forgets the opened sources; with `greetsOnOpen`, later sources greet like a server: a hello arrives on the next microtask. */
	static reset(greetsOnOpen = false): void {
		FakeResourceEventSource.sources.length = 0;
		greetingOnOpen = greetsOnOpen;
	}

	constructor(
		readonly url = '',
		init?: { withCredentials?: boolean }
	) {
		this.withCredentials = init?.withCredentials ?? false;
		FakeResourceEventSource.sources.push(this);
		if (greetingOnOpen) queueMicrotask(() => this.hello());
	}

	addEventListener(type: string, listener: Listener): void {
		this.listeners.set(type, (this.listeners.get(type) ?? new Set()).add(listener));
	}

	removeEventListener(type: string, listener: Listener): void {
		this.listeners.get(type)?.delete(listener);
	}

	close(): void {
		this.closed = true;
	}

	hello(highWaterMark = '0'): void {
		this.emit('hello', { high_water_mark: highWaterMark });
	}

	emit(type: string, data: unknown, lastEventId = ''): void {
		if (this.closed) return;
		const event = new MessageEvent(type, { data: JSON.stringify(data), lastEventId });
		for (const listener of this.listeners.get(type) ?? []) listener(event);
	}

	error(): void {
		if (!this.closed) this.onerror?.(new Event('error'));
	}

	failWithoutNativeRetry(): void {
		this.readyState = EVENT_SOURCE_CLOSED;
		this.error();
	}
}

export function generationCreatedEvent(
	sequence: string,
	generationId: string,
	resourceId = 's1'
): GenerationCreatedResourceEvent {
	return {
		kind: 'generation.created',
		sequence,
		resource_type: 'song',
		resource_id: resourceId,
		generation_id: generationId,
		created_at: '2026-01-01T00:00:00+00:00'
	};
}
