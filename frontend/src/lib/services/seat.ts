import type { LockScreen, LockScreenActions } from './mediaSession';
import type { PlaybackInfo } from './playbackTypes';

// One typed owner of the singleton audioPlayer at a time (the logged-in app
// via stores/player.ts, a share route via sharePlayback). seat() moves the
// whole owner atomically so a new owner never inherits — or silently drops —
// a stray handler from the previous one, and app-only side effects (the
// app's windowEnded store) never fire for a caller that never opted into
// them. The owner also says what the lock screen shows and acts on its keys.
export interface SeatedOwner extends LockScreenActions {
	onEnded: (() => void) | null;
	onPlaybackStarted: (() => void) | null;
	onAuthLost: (() => void | Promise<void>) | null;
	onCurrentChange: ((current: PlaybackInfo | null) => void) | null;
	// Only the owner's queue knows which take follows the playing one, for the
	// deck to append it and, after a take it could not fetch, to append in its place.
	takeAfter?: (take: PlaybackInfo) => PlaybackInfo | null;
	// The continuous deck skips a take it could not fetch while the next one
	// plays; only the owner can tell the listener which take that was.
	onTakeSkipped?: (take: PlaybackInfo) => void;
	// Only the owner knows whether its page shows the offline strip; a page
	// without one needs the player's own failure line.
	networkFailureIsAnnounced: () => boolean;
	// Another owner took the player: whatever this one still has under way —
	// a start waiting on the server, a retry waiting on the network — must
	// not land in it now. An owner that never starts anything late (a share
	// route) has nothing to drop.
	onPlayerTaken?: () => void;
	// Read reactively: the lock screen follows whatever it reads.
	lockScreen: () => LockScreen;
}

// One owner's unbroken hold on the player, from the seating that gave it the
// player to the next one. Work an owner started that waits on the server
// keeps the seat it began in and touches the player only while the seat is
// held: an owner that lost the player and got it back holds a new seat, so
// nothing it began before lands in the player now.
export interface Seat {
	readonly owner: SeatedOwner;
	// False for good once another owner is seated.
	readonly held: boolean;
	// Seats again the owner this seat replaced.
	leave(): void;
}

// With nobody seated, a key press does nothing and the lock screen is bare.
export const NO_OWNER: SeatedOwner = {
	onEnded: null,
	onPlaybackStarted: null,
	onAuthLost: null,
	onCurrentChange: null,
	networkFailureIsAnnounced: () => false,
	lockScreen: () => ({ title: null, state: 'none', position: null }),
	play: () => {},
	pause: () => {},
	next: () => {},
	prev: () => {},
	seekTo: () => {}
};

export interface SeatingPlayer {
	readonly seated: Seat;
	seat(owner: SeatedOwner): Seat;
}

export class OwnerSeat implements Seat {
	constructor(
		readonly owner: SeatedOwner,
		private readonly replaced: SeatedOwner,
		private readonly player: SeatingPlayer
	) {}

	get held(): boolean {
		return this.player.seated === this;
	}

	leave(): void {
		this.player.seat(this.replaced);
	}
}
