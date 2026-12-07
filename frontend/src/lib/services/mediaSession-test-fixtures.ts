import { onTestFinished, vi } from 'vitest';

export type LockScreenAction = 'play' | 'pause' | 'stop' | 'nexttrack' | 'previoustrack' | 'seekto';

export interface FakeMediaSession {
	handlers: Map<LockScreenAction, MediaSessionActionHandler | null>;
	metadata: MediaMetadata | null;
	// Every title written to the session in order; null is a clear.
	titleWrites: (string | null)[];
	playbackState: MediaSessionPlaybackState;
	// Every play state written to the session in order.
	stateWrites: MediaSessionPlaybackState[];
	// Every position state published; null clears it.
	positionStates: (MediaPositionState | null)[];
	setPositionState: (state?: MediaPositionState) => void;
	setActionHandler: (action: MediaSessionAction, handler: MediaSessionActionHandler | null) => void;
}

class FakeMediaMetadata {
	readonly title: string;
	readonly artist: string;
	readonly album: string;

	constructor(init: MediaMetadataInit) {
		this.title = init.title ?? '';
		this.artist = init.artist ?? '';
		this.album = init.album ?? '';
	}
}

// A lock screen the browser would show, installed for one test; the browser
// refuses the action named in `rejectedAction`.
export function installMediaSession(rejectedAction?: LockScreenAction): FakeMediaSession {
	const session: FakeMediaSession = {
		handlers: new Map(),
		metadata: null,
		titleWrites: [],
		playbackState: 'none',
		stateWrites: [],
		positionStates: [],
		setPositionState(state) {
			this.positionStates.push(state ?? null);
		},
		setActionHandler(action, handler) {
			if (action === rejectedAction) throw new Error('unsupported action');
			this.handlers.set(action as LockScreenAction, handler);
		}
	};
	let metadata: MediaMetadata | null = null;
	Object.defineProperty(session, 'metadata', {
		get: () => metadata,
		set: (written: MediaMetadata | null) => {
			metadata = written;
			session.titleWrites.push(written?.title ?? null);
		}
	});
	let playbackState: MediaSessionPlaybackState = 'none';
	Object.defineProperty(session, 'playbackState', {
		get: () => playbackState,
		set: (written: MediaSessionPlaybackState) => {
			playbackState = written;
			session.stateWrites.push(written);
		}
	});
	Object.defineProperty(navigator, 'mediaSession', { value: session, configurable: true });
	vi.stubGlobal('MediaMetadata', FakeMediaMetadata);
	onTestFinished(() => {
		Reflect.deleteProperty(navigator, 'mediaSession');
	});
	return session;
}

export function pressOnLockScreen(
	session: FakeMediaSession,
	action: LockScreenAction,
	details: Partial<MediaSessionActionDetails> = {}
): void {
	session.handlers.get(action)?.({ action, ...details } as MediaSessionActionDetails);
}
