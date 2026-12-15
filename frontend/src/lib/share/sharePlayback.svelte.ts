// The share route's playback owner: drives the shared audioPlayer singleton
// for one mounted share collection. Never imports stores/player, navigation,
// editor, takeActions, or auth — see share-import-boundary.test.ts, which
// enforces that boundary for every file under lib/share and
// lib/components/share.

import {
	audioPlayer,
	lockScreenStateOf,
	type PlaybackInfo,
	type Seat,
	type SeatedOwner
} from '#lib/services/audioPlayer.svelte.ts';
import {
	playableTracks,
	trackPlaybackInfo,
	type PlayableTrack,
	type SharedCollectionView
} from './sharedCollection';
import type { LockScreen } from '#lib/services/mediaSession.ts';
import { shuffled } from '#lib/utils/shuffle.ts';
import type { QueueRowItem, QueueViewModel } from '#lib/stores/queue.ts';

// Where a place starts and whether it sounds at once: Play starts it from
// the top, a seek before the first Play readies it, paused, where it landed.
interface PlaceStart {
	autoplay: boolean;
	startAt?: number;
}

const FROM_THE_TOP: PlaceStart = { autoplay: true };

// One place in the share's order and the one object that stands for it for
// the player, the deck, the lock screen and this order's own lookups.
interface Place {
	track: PlayableTrack;
	info: PlaybackInfo;
}

function shuffledAfterAnchor(places: Place[], anchor: Place | null): Place[] {
	if (!anchor) return shuffled(places);
	const rest = places.filter((place) => place !== anchor);
	return shuffled([anchor, ...rest], { keepFirst: true });
}

export class SharePlayback {
	shuffle = $state(false);
	// The share played to its end: its last track ran out with nothing after
	// it, never wrapping to the first. The player itself goes back to 0:00
	// there; the page keeps the end in view and Play starts the share again
	// from its first track.
	ended = $state(false);

	private basePlaces: Place[] = [];
	// Raw, so a place's object stays the very one the player was handed.
	private playOrder = $state.raw<Place[]>([]);
	private activeIndex = $state(-1);
	// The seat start() was given: stop() hands the player back through it.
	private seat: Seat | null = null;

	private readonly currentPlace = $derived(this.playOrder[this.activeIndex] ?? null);
	readonly currentTrack = $derived(this.currentPlace?.track ?? null);

	// The playing take's own cues, taken from the share payload.
	readonly currentCues = $derived(this.currentTrack?.cues ?? null);

	readonly canNext = $derived(this.activeIndex < this.playOrder.length - 1);

	readonly canPrev = $derived(this.activeIndex > 0);

	readonly queueRows = $derived.by((): QueueRowItem[] =>
		this.playOrder.map(({ track }) => ({
			key: track.key,
			songId: track.key,
			songTitle: track.title,
			generationId: track.key,
			durationSec: track.durationSec,
			versionNumber: null,
			generationNumber: 1
		}))
	);

	readonly queue = $derived.by((): QueueViewModel => {
		const items = this.queueRows;
		const currentIndex = this.activeIndex;
		const upNext = currentIndex >= 0 ? (items[currentIndex + 1] ?? null) : null;
		return { items, currentIndex, upNext };
	});

	// A share shows only what was shared: whatever the signed-in app was
	// playing is dropped before the share takes the player over, while the
	// app's own owner still hears that take go.
	start(collection: SharedCollectionView): void {
		audioPlayer.unload();
		this.basePlaces = playableTracks(collection.tracks).map((track) => ({
			track,
			info: trackPlaybackInfo(collection, track)
		}));
		this.playOrder = [...this.basePlaces];
		this.activeIndex = -1;
		this.shuffle = false;
		this.ended = false;
		this.seat = audioPlayer.seat(this.owner());
	}

	stop(): void {
		this.seat?.leave();
		audioPlayer.unload();
	}

	// What the lock screen shows and acts on while this share holds the
	// player: the playing track's title, state and position, and its keys.
	private owner(): SeatedOwner {
		return {
			onEnded: () => {
				if (!this.canNext) this.ended = true;
				else this.next();
			},
			onPlaybackStarted: () => {
				this.ended = false;
			},
			onAuthLost: null,
			onCurrentChange: (current) => {
				this.locateActiveIndex(current);
				audioPlayer.followTheQueueOnTheDeck();
			},
			takeAfter: (take) => this.takeAfter(take),
			networkFailureIsAnnounced: () => false,
			lockScreen: () => this.lockScreen(),
			play: () => audioPlayer.play(),
			pause: () => audioPlayer.pause(),
			next: () => this.next(),
			prev: () => this.prev(),
			seekTo: (seconds) => this.seek(seconds)
		};
	}

	private lockScreen(): LockScreen {
		const place = this.currentPlace;
		return {
			title: place?.info ?? null,
			state: lockScreenStateOf(audioPlayer.transport, place !== null),
			position: place ? { seconds: audioPlayer.currentTime, duration: audioPlayer.duration } : null
		};
	}

	// The share's one Play: it starts the first track, pauses or resumes the
	// one playing, and once the share played to its end starts it again from
	// its first track.
	play(): void {
		if (this.currentTrack && !this.ended) {
			audioPlayer.toggle();
			return;
		}
		const first = this.playOrder[0];
		if (first) this.playPlace(first);
	}

	// A seek leaves the end: the listener chose where the song stands. Before
	// the first Play there is nothing to move yet, so the first track is
	// readied there, paused, and Play starts where the listener put it.
	seek(seconds: number): void {
		this.ended = false;
		if (this.currentTrack) {
			audioPlayer.seek(seconds);
			return;
		}
		const first = this.playOrder[0];
		if (first) this.playPlace(first, { autoplay: false, startAt: seconds });
	}

	toggle(track: PlayableTrack): void {
		if (this.currentTrack?.key === track.key) {
			audioPlayer.toggle();
			return;
		}
		const place = this.playOrder.find((candidate) => candidate.track.key === track.key);
		if (place) this.playPlace(place);
	}

	jump(orderIndex: number): void {
		const place = this.playOrder[orderIndex];
		if (place) this.playPlace(place);
	}

	next(): void {
		this.advance(1);
	}

	prev(): void {
		this.advance(-1);
	}

	// Locked-in: shuffle is a share-local permutation of the places; the playing
	// song plays on and the deck is handed the song that now follows it. Never
	// touches the app's queueShuffleEnabled localStorage key.
	setShuffle(next: boolean): void {
		this.shuffle = next;
		const anchor = this.currentPlace;
		this.playOrder = next ? shuffledAfterAnchor(this.basePlaces, anchor) : [...this.basePlaces];
		this.activeIndex = anchor ? this.playOrder.indexOf(anchor) : -1;
		audioPlayer.followTheQueueOnTheDeck();
	}

	// The track loads in the same task as the press, which a browser needs to
	// let it sound.
	private playPlace(place: Place, start: PlaceStart = FROM_THE_TOP): void {
		this.ended = false;
		audioPlayer.load(place.info, {
			autoplay: start.autoplay,
			restart: true,
			startAt: start.startAt
		});
	}

	private advance(direction: 1 | -1): void {
		const target = this.playOrder[this.activeIndex + direction];
		if (target) this.playPlace(target);
	}

	// The deck asks for the place after the one it plays, in the order shown.
	private takeAfter(take: PlaybackInfo): PlaybackInfo | null {
		const index = this.playOrder.findIndex((place) => place.info === take);
		return index < 0 ? null : (this.playOrder[index + 1]?.info ?? null);
	}

	private locateActiveIndex(current: PlaybackInfo | null): void {
		this.activeIndex = this.playOrder.findIndex((place) => place.info === current);
	}
}
