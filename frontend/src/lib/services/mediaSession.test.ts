import { describe, expect, it, vi } from 'vitest';

import {
	routeLockScreenActions,
	showOnLockScreen,
	type LockScreen,
	type LockScreenActions,
	type LockScreenTitle
} from './mediaSession';
import {
	installMediaSession,
	pressOnLockScreen,
	type LockScreenAction
} from './mediaSession-test-fixtures';

const NIGHT_DRIVE: LockScreenTitle = {
	songTitle: 'Night Drive',
	artist: 'The Makers',
	albumTitle: 'After Dark'
};

function shown(overrides: Partial<LockScreen> = {}): LockScreen {
	return { title: null, state: 'none', position: null, ...overrides };
}

function recordingActions(calls: string[]): LockScreenActions {
	return {
		play: () => calls.push('play'),
		pause: () => calls.push('pause'),
		next: () => calls.push('next'),
		prev: () => calls.push('prev'),
		seekTo: (seconds) => calls.push(`seek:${seconds}`)
	};
}

describe('routeLockScreenActions', () => {
	it.each([
		['play', 'play'],
		['pause', 'pause'],
		['stop', 'pause'],
		['nexttrack', 'next'],
		['previoustrack', 'prev']
	] as const)('routes the %s key to %s', (key, expected) => {
		const session = installMediaSession();
		const calls: string[] = [];
		routeLockScreenActions(recordingActions(calls));

		pressOnLockScreen(session, key);

		expect(calls).toEqual([expected]);
	});

	it('forwards seek positions but ignores seek keys without a position', () => {
		const session = installMediaSession();
		const calls: string[] = [];
		routeLockScreenActions(recordingActions(calls));

		pressOnLockScreen(session, 'seekto', { seekTime: 42 });
		pressOnLockScreen(session, 'seekto');

		expect(calls).toEqual(['seek:42']);
	});

	it.each(['play', 'stop', 'seekto'] as const)(
		'keeps the other keys when the browser rejects the %s key',
		(rejected: LockScreenAction) => {
			const session = installMediaSession(rejected);
			const calls: string[] = [];
			routeLockScreenActions(recordingActions(calls));

			pressOnLockScreen(session, 'pause');

			expect(calls).toEqual(['pause']);
		}
	);
});

describe('showOnLockScreen', () => {
	it('names the playing take and clears the name when nothing plays', () => {
		const session = installMediaSession();

		showOnLockScreen(shown({ title: NIGHT_DRIVE }));
		const named = { title: session.metadata?.title, album: session.metadata?.album };
		showOnLockScreen(shown());

		expect(named).toEqual({ title: 'Night Drive', album: 'After Dark' });
		expect(session.metadata).toBeNull();
	});

	it('writes a name only when it differs from the one shown', () => {
		const session = installMediaSession();

		showOnLockScreen(shown({ title: NIGHT_DRIVE }));
		showOnLockScreen(shown({ title: { ...NIGHT_DRIVE } }));
		showOnLockScreen(shown());
		showOnLockScreen(shown());
		showOnLockScreen(shown({ title: { ...NIGHT_DRIVE, artist: 'Someone Else' } }));

		expect(session.titleWrites).toEqual(['Night Drive', null, 'Night Drive']);
	});

	it.each(['none', 'paused', 'playing'] as const)('shows the %s play state', (state) => {
		const session = installMediaSession();
		session.playbackState = state === 'none' ? 'playing' : 'none';

		showOnLockScreen(shown({ state }));

		expect(session.playbackState).toBe(state);
	});

	it.each([
		[-2, 10, { duration: 10, playbackRate: 1, position: 0 }],
		[12, 10, { duration: 10, playbackRate: 1, position: 10 }],
		[4, 10, { duration: 10, playbackRate: 1, position: 4 }]
	])('limits a position of %s to the playable duration', (seconds, duration, expected) => {
		const session = installMediaSession();

		showOnLockScreen(shown({ position: { seconds, duration } }));

		expect(session.positionStates).toEqual([expected]);
	});

	it.each([
		[Number.NaN, 10],
		[1, Number.NaN],
		[1, 0],
		[1, -2]
	])('shows no position for %s of %s', (seconds, duration) => {
		const session = installMediaSession();

		showOnLockScreen(shown({ position: { seconds, duration } }));

		expect(session.positionStates).toEqual([]);
	});

	it('clears the position a take left on the lock screen', () => {
		const session = installMediaSession();
		showOnLockScreen(shown({ position: { seconds: 4, duration: 10 } }));

		showOnLockScreen(shown());

		expect(session.positionStates.at(-1)).toBeNull();
	});

	it('ignores a browser rejection of an otherwise valid position state', () => {
		const session = installMediaSession();
		session.setPositionState = vi.fn(() => {
			throw new Error('unsupported position state');
		});

		expect(() => showOnLockScreen(shown({ position: { seconds: 1, duration: 2 } }))).not.toThrow();
	});

	it('does nothing when the browser has no Media Session API', () => {
		const calls: string[] = [];

		expect(() => {
			routeLockScreenActions(recordingActions(calls));
			showOnLockScreen(shown({ title: NIGHT_DRIVE, state: 'playing' }));
		}).not.toThrow();
		expect(calls).toEqual([]);
	});
});
