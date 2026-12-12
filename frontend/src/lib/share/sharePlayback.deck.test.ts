import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import {
	attachedDeck,
	continuousDecks,
	holdTakes,
	seatedOwner,
	stubPlayerGlobals,
	type FakeAudio
} from '#lib/services/audioPlayer-test-fixtures.ts';
import type { PlaybackInfo } from '#lib/services/playbackTypes.ts';
import { pinRawDraw } from '#lib/test-utils/non-secret-random.ts';
import { SharePlayback } from './sharePlayback.svelte';
import { albumView, playlistView, tracksOf } from './sharePlayback-test-fixtures';

vi.mock('#lib/services/continuousDeck.ts', async () =>
	(await import('#lib/services/audioPlayer-test-fixtures.ts')).continuousDeckModule()
);

let fakeAudio: FakeAudio;

beforeEach(() => {
	({ fakeAudio } = stubPlayerGlobals());
	vi.stubGlobal('MediaSource', vi.fn());
	continuousDecks.supported = true;
	continuousDecks.attached = [];
	audioPlayer.destroy();
	audioPlayer.seat(seatedOwner());
});

afterEach(() => {
	continuousDecks.supported = false;
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

function takesHandedToTheDeck(): (string | undefined)[] {
	return attachedDeck().requests.map((request) => request.take.songTitle);
}

// The deck holds the playing take and the one after it, laid end to end.
function holdPlayingAndNext(playing: PlaybackInfo, next: PlaybackInfo): void {
	holdTakes([playing, 0, 10], [next, 10, 10]);
}

function crossInto(offset: number): void {
	fakeAudio.currentTime = offset;
	fakeAudio.fire('timeupdate');
}

describe('a share on the continuous deck', () => {
	it('hands the deck the song after the playing one, and the one after that on crossing into it', () => {
		const view = playlistView();
		const playback = new SharePlayback();
		playback.start(view);

		playback.jump(0);
		const handed = takesHandedToTheDeck();
		holdPlayingAndNext(attachedDeck().requests[0].take, attachedDeck().requests[1].take);
		crossInto(11);

		expect({
			handed,
			afterCrossing: takesHandedToTheDeck(),
			row: playback.currentTrack?.key
		}).toEqual({ handed: ['X', 'Y'], afterCrossing: ['X', 'Y', 'X'], row: 'e2' });
		playback.stop();
	});

	it('shuffle leaves the playing song playing, on its deck and its row', () => {
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);
		const playing = audioPlayer.current;
		const decksBefore = continuousDecks.attached.length;
		expect(decksBefore).toBe(1);

		playback.setShuffle(true);

		expect(audioPlayer.current).toBe(playing);
		expect(continuousDecks.attached).toHaveLength(decksBefore);
		expect(playback.currentTrack?.key).toBe('s1');
		playback.stop();
	});

	it('shuffle hands the deck the song that now follows the playing one', () => {
		// A raw draw of 0 swaps the last two places, so the next place always changes.
		pinRawDraw(0);
		const view = playlistView();
		const playback = new SharePlayback();
		playback.start(view);
		playback.jump(0);
		holdPlayingAndNext(attachedDeck().requests[0].take, attachedDeck().requests[1].take);

		playback.setShuffle(true);
		const playing = audioPlayer.current;
		const after = playing ? (audioPlayer.seated.owner.takeAfter?.(playing) ?? null) : null;

		expect({
			handed: takesHandedToTheDeck(),
			lastHandedIsTheOneAfter: after === attachedDeck().requests.at(-1)?.take
		}).toEqual({ handed: ['X', 'Y', 'X'], lastHandedIsTheOneAfter: true });
		playback.stop();
	});

	it('in a playlist holding one take twice, jumping from the first place to the second highlights the second and plays it from its start', () => {
		const view = playlistView();
		const playback = new SharePlayback();
		playback.start(view);
		playback.jump(0);
		const [placeOne, placeTwo] = attachedDeck().requests.map((request) => request.take);
		holdPlayingAndNext(placeOne, placeTwo);
		fakeAudio.fire('canplay');

		playback.jump(2);

		expect({
			row: playback.currentTrack?.key,
			startedAnew: continuousDecks.attached.length
		}).toEqual({ row: 'e3', startedAnew: 2 });
		expect(audioPlayer.current?.generation.id).toBe('e3');
		playback.stop();
	});
});
