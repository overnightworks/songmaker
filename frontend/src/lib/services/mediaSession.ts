import type { PlaybackInfo } from './playbackTypes';

// What the lock screen names: the take playing, or the song a waiting start
// will play once its takes can be read.
export type LockScreenTitle = Pick<PlaybackInfo, 'songTitle' | 'artist' | 'albumTitle'>;

export interface LockScreen {
	title: LockScreenTitle | null;
	state: MediaSessionPlaybackState;
	// Null while there is no take to scrub, as while a start waits for its
	// takes: the lock screen then shows no position rather than that of a take
	// no longer named there.
	position: { seconds: number; duration: number } | null;
}

export interface LockScreenActions {
	play(): void;
	pause(): void;
	next(): void;
	prev(): void;
	seekTo(seconds: number): void;
}

// The one module that reads or writes navigator.mediaSession; a browser
// without one, or a server render, shows nothing.
function lockScreenSession(): MediaSession | null {
	if (typeof navigator === 'undefined' || !('mediaSession' in navigator)) return null;
	return navigator.mediaSession;
}

// Writes only what differs from what the session shows, so a position tick
// never builds a new MediaMetadata.
export function showOnLockScreen(shown: LockScreen): void {
	const session = lockScreenSession();
	if (session === null) return;
	showTitle(session, shown.title);
	if (session.playbackState !== shown.state) session.playbackState = shown.state;
	showPosition(session, shown.position);
}

function showTitle(session: MediaSession, title: LockScreenTitle | null): void {
	const shownNow = session.metadata ?? null;
	if (title === null) {
		if (shownNow !== null) session.metadata = null;
		return;
	}
	if (typeof MediaMetadata === 'undefined') return;
	if (
		shownNow?.title === title.songTitle &&
		shownNow.artist === title.artist &&
		shownNow.album === title.albumTitle
	) {
		return;
	}
	session.metadata = new MediaMetadata({
		title: title.songTitle,
		artist: title.artist,
		album: title.albumTitle
	});
}

function showPosition(session: MediaSession, position: LockScreen['position']): void {
	try {
		if (position === null) {
			session.setPositionState();
			return;
		}
		const { seconds, duration } = position;
		if (!Number.isFinite(seconds) || !Number.isFinite(duration) || duration <= 0) return;
		session.setPositionState({
			duration,
			playbackRate: 1,
			position: Math.max(0, Math.min(seconds, duration))
		});
	} catch {
		// Browser does not support position state or rejected the values.
	}
}

// A stop key pauses: the player has no stop of its own.
export function routeLockScreenActions(actions: LockScreenActions): void {
	const session = lockScreenSession();
	if (session === null) return;
	const route = (action: MediaSessionAction, handler: MediaSessionActionHandler) => {
		try {
			session.setActionHandler(action, handler);
		} catch {
			// Browser does not support this action.
		}
	};
	route('play', () => actions.play());
	route('pause', () => actions.pause());
	route('stop', () => actions.pause());
	route('nexttrack', () => actions.next());
	route('previoustrack', () => actions.prev());
	route('seekto', (details) => {
		if (typeof details.seekTime === 'number') actions.seekTo(details.seekTime);
	});
}
