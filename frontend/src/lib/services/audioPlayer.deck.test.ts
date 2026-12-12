import { makeGeneration as makeGen } from '#lib/test-utils/factories.ts';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { audioPlayer, type PlaybackInfo } from './audioPlayer.svelte';
import { TakeNotAppended } from './continuousDeck';
import {
	attachedDeck,
	seatedOwner,
	continuousDecks,
	holdTakes,
	makeInfo,
	stubPlayerGlobals,
	takeInfo,
	type FakeAudio
} from './audioPlayer-test-fixtures';

vi.mock('./continuousDeck', async () =>
	(await import('./audioPlayer-test-fixtures')).continuousDeckModule()
);

let fakeAudio: FakeAudio;
let createdAudios: FakeAudio[];

beforeEach(() => {
	({ fakeAudio, createdAudios } = stubPlayerGlobals());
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

const first = makeInfo({
	generation: makeGen({ id: 'g1', mp3_path: 'a1/first.mp3', audio_duration_sec: 10 })
});
const second = makeInfo({
	generation: makeGen({ id: 'g2', mp3_path: 'a1/second.mp3', audio_duration_sec: 20 })
});
const third = takeInfo('g3', 'a1/third.mp3');

function playFirstWithSecondAppended(): void {
	audioPlayer.load(first);
	audioPlayer.preload(second);
	holdTakes([first, 0, 10], [second, 10, 20]);
	fakeAudio.fire('canplay');
	fakeAudio.fire('play');
	fakeAudio.fire('playing');
}

function refuse(take: PlaybackInfo, requestIndex: number): Promise<void> {
	attachedDeck().requests[requestIndex].fail(
		new TakeNotAppended(take, 'refused', 'the server answered 404')
	);
	return Promise.resolve();
}

describe('the continuous deck', () => {
	it.each([
		{ ask: 'nothing', opts: {}, pausedBefore: true, playsAfter: true },
		{ ask: 'to stay paused', opts: { autoplay: false }, pausedBefore: false, playsAfter: false }
	])(
		'REQ-PLAYER-20: moves to a take the deck holds and, asked $ask, plays: $playsAfter',
		(scenario) => {
			playFirstWithSecondAppended();
			if (scenario.pausedBefore) audioPlayer.pause();
			fakeAudio.paused = scenario.pausedBefore;

			audioPlayer.load(second, scenario.opts);

			expect(audioPlayer.current).toBe(second);
			expect(fakeAudio.paused).toBe(!scenario.playsAfter);
		}
	);

	it('REQ-PLAYER-21: follows the audio clock while the deck holds no take at the playhead', () => {
		playFirstWithSecondAppended();
		holdTakes();

		fakeAudio.currentTime = 3;
		fakeAudio.fire('timeupdate');

		expect(audioPlayer.currentTime).toBe(3);
	});

	it('REQ-PLAYER-21: starts a fresh deck for a load while the deck holds no take at the playhead', () => {
		audioPlayer.load(first);
		const left = attachedDeck();

		audioPlayer.load(second);

		expect(continuousDecks.attached).toHaveLength(2);
		expect(left.closed).toBe(true);
		expect(audioPlayer.current).toBe(second);
	});

	async function ignoresFailureOfLeftDeck(error: Error): Promise<void> {
		const onTakeSkipped = vi.fn();
		audioPlayer.seat(seatedOwner({ onTakeSkipped }));
		audioPlayer.load(first);
		audioPlayer.preload(second);
		const left = attachedDeck();
		audioPlayer.load(third, { restart: true });

		left.requests[1].fail(error);
		await Promise.resolve();

		expect(onTakeSkipped).not.toHaveBeenCalled();
		expect(continuousDecks.attached).toHaveLength(2);
		expect(fakeAudio.src).toBe('');
		expect(audioPlayer.current).toBe(third);
	}

	it('REQ-PLAYER-22: ignores a refused take reported by a deck the player has left', () =>
		ignoresFailureOfLeftDeck(new TakeNotAppended(second, 'refused', 'answered 404')));

	it('REQ-PLAYER-22: ignores a broken deck reported by a deck the player has left', () =>
		ignoresFailureOfLeftDeck(new Error('source buffer broke')));

	it('REQ-PLAYER-23: appends the take after a refused one in its place when the refused one was handed last', async () => {
		const onTakeSkipped = vi.fn();
		audioPlayer.seat(
			seatedOwner({ onTakeSkipped, takeAfter: (take) => (take === second ? third : null) })
		);
		audioPlayer.load(first);
		audioPlayer.preload(second);

		await refuse(second, 1);

		expect(onTakeSkipped).toHaveBeenCalledWith(second);
		expect(attachedDeck().requests.map((request) => request.take)).toEqual([first, second, third]);
	});

	it('appends nothing in place of a refused take that nothing follows', async () => {
		const onTakeSkipped = vi.fn();
		audioPlayer.seat(seatedOwner({ onTakeSkipped, takeAfter: () => null }));
		audioPlayer.load(first);
		audioPlayer.preload(second);

		await refuse(second, 1);

		expect(onTakeSkipped).toHaveBeenCalledWith(second);
		expect(attachedDeck().requests.map((request) => request.take)).toEqual([first, second]);
	});

	it('appends nothing in place of a refused take once another take was handed behind it', async () => {
		const onTakeSkipped = vi.fn();
		const takeAfter = vi.fn(() => third);
		audioPlayer.seat(seatedOwner({ onTakeSkipped, takeAfter }));
		audioPlayer.load(first);
		audioPlayer.preload(second);
		audioPlayer.preload(third);

		await refuse(second, 1);

		expect(onTakeSkipped).toHaveBeenCalledWith(second);
		expect(attachedDeck().requests.map((request) => request.take)).toEqual([first, second, third]);
	});

	it('gives up the take held ahead once no take is to follow the playing one, and only once', () => {
		playFirstWithSecondAppended();

		audioPlayer.withdrawPreload();
		audioPlayer.withdrawPreload();

		expect(attachedDeck().drops).toBe(1);
	});

	it('takes the standby take back when the queue plays on two decks', () => {
		continuousDecks.supported = false;
		audioPlayer.load(first);
		audioPlayer.preload(second);
		const standby = createdAudios.at(-1);

		audioPlayer.withdrawPreload();

		expect(standby?.src).toBe('');
	});

	it('loads a take from the address it carries', () => {
		const shared = makeInfo({
			generation: makeGen({ id: 'g-shared', mp3_path: '' }),
			audioUrl: '/shared/song/abc/audio/g-shared'
		});

		audioPlayer.load(shared);

		expect(attachedDeck().requests[0].url).toBe('/shared/song/abc/audio/g-shared');
	});

	describe("following the seated owner's queue", () => {
		it('followTheQueueOnTheDeck appends the take the seated owner plays after the playing one', () => {
			audioPlayer.seat(seatedOwner({ takeAfter: (take) => (take === first ? second : null) }));
			audioPlayer.load(first);

			audioPlayer.followTheQueueOnTheDeck();

			expect(attachedDeck().requests.map((request) => request.take)).toEqual([first, second]);
		});

		it('followTheQueueOnTheDeck drops what stood ahead when the owner names none after the playing one', () => {
			audioPlayer.seat(seatedOwner({ takeAfter: () => null }));
			playFirstWithSecondAppended();

			audioPlayer.followTheQueueOnTheDeck();

			expect(attachedDeck().drops).toBe(1);
		});

		it('followTheQueueOnTheDeck appends a take once however often it is asked', () => {
			audioPlayer.seat(seatedOwner({ takeAfter: (take) => (take === first ? second : null) }));
			audioPlayer.load(first);

			audioPlayer.followTheQueueOnTheDeck();
			audioPlayer.followTheQueueOnTheDeck();

			expect(attachedDeck().requests.map((request) => request.take)).toEqual([first, second]);
		});

		it('without the deck, followTheQueueOnTheDeck readies no second element', () => {
			continuousDecks.supported = false;
			audioPlayer.seat(seatedOwner({ takeAfter: () => second }));
			audioPlayer.load(first);
			const elementsBefore = createdAudios.length;

			audioPlayer.followTheQueueOnTheDeck();

			expect(createdAudios).toHaveLength(elementsBefore);
			expect(continuousDecks.attached).toHaveLength(0);
		});
	});

	it('a jump to a later place, whose place carries its own id, of the take playing in an earlier one plays that later place', () => {
		const sharedAddress = '/shared/playlist/abc/audio/entry';
		const placeOne = makeInfo({
			generation: makeGen({ id: 'entry-1', mp3_path: '', audio_duration_sec: 10 }),
			audioUrl: sharedAddress
		});
		const placeThree = makeInfo({
			generation: makeGen({ id: 'entry-3', mp3_path: '', audio_duration_sec: 10 }),
			audioUrl: sharedAddress
		});
		audioPlayer.load(placeOne);
		audioPlayer.preload(second);
		holdTakes([placeOne, 0, 10], [second, 10, 20]);
		fakeAudio.fire('canplay');
		const left = attachedDeck();

		audioPlayer.load(placeThree);

		expect(audioPlayer.current).toBe(placeThree);
		expect(left.closed).toBe(true);
		expect(continuousDecks.attached).toHaveLength(2);
	});
});
