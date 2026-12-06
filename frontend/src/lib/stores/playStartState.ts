import { derived, readonly, writable } from 'svelte/store';
import type { PlaybackInfo, TransportState } from '#lib/services/audioPlayer.svelte.ts';
import type { LockScreenTitle } from '#lib/services/mediaSession.ts';

// 'awaiting-network': a start that could not read its takes offline waits
// for the network, with nothing playing yet. 'gave-up-on-network': it waited
// as long as a stalled take does and now waits calmly, as a given-up take
// does, until the network's return runs it again. 'restoring': Play was
// pressed while the take a reload restores is still on its way. 'blocked':
// the network stopped a start while the device counts as online; the bar says
// so once and its Play runs the start again.
export type PlayStartNotice =
	| 'idle'
	| 'building'
	| 'awaiting-network'
	| 'gave-up-on-network'
	| 'restoring'
	| 'blocked'
	| 'empty'
	| 'error';
export const playStartNotice = writable<PlayStartNotice>('idle');

// An album start whose takes are still on their way, held until a take of it
// plays: the bar, the song's row and the lock screen, the only surface with
// the screen off, name the song it will play. A start paused from the lock
// screen stays named there, paused, until its Play runs it again.
export interface PendingStart {
	albumId: string;
	songId: string | null;
	song: LockScreenTitle;
}
const pendingStartState = writable<PendingStart | null>(null);
export const pendingStart = readonly(pendingStartState);

export function setPendingStart(start: PendingStart | null): void {
	pendingStartState.set(start);
}

// The bar and the lock screen show a start that waits for the network as the
// transport's own wait, whatever take is loaded, and their presses stop it.
export function startAwaitsNetwork(notice: PlayStartNotice): boolean {
	return notice === 'awaiting-network' || notice === 'gave-up-on-network';
}

// The start the bar, the album header and the song's row show as waiting,
// naming its song and its album, as the lock screen does: while its takes load
// and while it waits for the network.
export function waitingStartOf(
	notice: PlayStartNotice,
	pending: PendingStart | null
): PendingStart | null {
	return startAwaitsNetwork(notice) || notice === 'building' ? pending : null;
}

// While a start waits or was blocked by the network, it supersedes any earlier
// take still loaded in the player, so no surface treats that take as current.
export function shownTakeOf(
	current: PlaybackInfo | null,
	notice: PlayStartNotice,
	pending: PendingStart | null
): PlaybackInfo | null {
	return waitingStartOf(notice, pending) !== null || notice === 'blocked' ? null : current;
}

// The song whose Play was tapped and is not playing yet, for its row.
export const startingSongId = derived(
	[playStartNotice, pendingStart],
	([$notice, $pending]) => waitingStartOf($notice, $pending)?.songId ?? null
);

// A start that waits for the network shows the transport a take waiting for
// it shows: recovering at first, then given up after the same deadline. A
// named start whose takes load, and a Play pressed before a restored take
// arrived, show it loading, as a press on the take itself would. A blocked
// start clears the superseded take's transport so Play retries it.
export function transportOfTheStart(
	current: PlaybackInfo | null,
	notice: PlayStartNotice,
	transport: TransportState,
	pending: PendingStart | null = null
): TransportState {
	if (notice === 'blocked') return 'idle';
	if (!current && notice === 'restoring') return 'loading';
	if (waitingStartOf(notice, pending) && !startAwaitsNetwork(notice)) return 'loading';
	if (!startAwaitsNetwork(notice)) return transport;
	return notice === 'gave-up-on-network' ? 'waiting-for-network' : 'recovering';
}
