import { flushSync } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
	reportResourceStreamReachable,
	resetConnectivityForTests
} from '#lib/stores/connectivity.ts';
import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
import { seatedOwner } from '#lib/services/audioPlayer-test-fixtures.ts';
import { installMediaSession } from '#lib/services/mediaSession-test-fixtures.ts';
import type { PlaybackInfo } from '#lib/services/playbackTypes.ts';
import { playableTracks, trackPlaybackInfo, type SharedCollectionView } from './sharedCollection';
import { words } from '#lib/words/en.ts';
import { SharePlayback } from './sharePlayback.svelte';
import {
	albumView,
	CUES,
	installFakeAudio,
	playlistView,
	songView,
	type FakeAudio
} from './sharePlayback-test-fixtures';

// A take of the listener's own library, playing in the signed-in app when
// they followed a share link.
function appTake(): PlaybackInfo {
	const view = albumView();
	const take = trackPlaybackInfo(view, tracksOf(view)[0]);
	return {
		...take,
		songId: 'private-song',
		songTitle: 'Private Draft',
		generation: { ...take.generation, id: 'private-take', audio_duration_sec: 240 }
	};
}

// A share view's tracks as the page hands them to playback: the playable ones.
function tracksOf(view: SharedCollectionView) {
	return playableTracks(view.tracks);
}

let fakeAudio: FakeAudio;

beforeEach(() => {
	fakeAudio = installFakeAudio();
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, status: 200 }));
	audioPlayer.destroy();
	audioPlayer.seat(seatedOwner());
});

afterEach(() => {
	resetConnectivityForTests();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
});

describe('start()', () => {
	it('exposes only playable tracks, dropping unpicked songs', () => {
		const playback = new SharePlayback();
		playback.start(albumView());

		expect(playback.queueRows.map((r) => r.key)).toEqual(['s1', 's2']);
		playback.stop();
	});

	it('shows each row its payload duration', () => {
		const playback = new SharePlayback();
		playback.start(albumView());

		expect(playback.queueRows.map((r) => r.durationSec)).toEqual([128, 96]);
		playback.stop();
	});

	it('seats an owner with onAuthLost: null since a share owner never receives an auth-recovery callback', () => {
		const playback = new SharePlayback();
		playback.start(albumView());

		expect(audioPlayer.seated.owner.onAuthLost).toBeNull();
		playback.stop();
	});

	it("drops the take the app was playing, and the app's own callbacks hear it go", async () => {
		const appHeard = vi.fn();
		audioPlayer.seat(seatedOwner({ onCurrentChange: appHeard }));
		audioPlayer.load({ ...appTake(), audioUrl: '/audio/private-take.mp3' }, { startAt: 75 });
		fakeAudio.fire('canplay');
		await vi.waitFor(() => expect(audioPlayer.status).toBe('playing'));

		const playback = new SharePlayback();
		playback.start(songView());

		expect({
			current: audioPlayer.current,
			time: audioPlayer.currentTime,
			duration: audioPlayer.duration,
			sounding: !fakeAudio.paused,
			appHeard: appHeard.mock.lastCall
		}).toEqual({ current: null, time: 0, duration: 0, sounding: false, appHeard: [null] });
		playback.stop();
	});
});

describe('a seek before the first Play', () => {
	it('readies the track there, paused, and Play starts it there', () => {
		const playback = new SharePlayback();
		playback.start(songView());

		playback.seek(60);
		const readied = {
			shown: audioPlayer.currentTime,
			sounding: fakeAudio.playMock.mock.calls.length
		};
		playback.play();
		fakeAudio.fire('loadedmetadata');
		fakeAudio.fire('canplay');

		expect({
			readied,
			startedAt: fakeAudio.currentTime,
			played: fakeAudio.playMock.mock.calls.length
		}).toEqual({
			readied: { shown: 60, sounding: 0 },
			startedAt: 60,
			played: 1
		});
		playback.stop();
	});
});

describe('toggle()', () => {
	it('loads the clicked track from its own address', () => {
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playback.toggle(tracksOf(view)[0]);

		expect(audioPlayer.current?.songId).toBe('s1');
		expect(fakeAudio.src).toBe('/shared/slug/audio/s1.mp3');
		expect(playback.currentTrack?.key).toBe('s1');
		playback.stop();
	});

	it('exposes the playing take cues so the shared Now Playing can follow the words', () => {
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		expect(playback.currentCues).toBeNull();
		playback.toggle(tracksOf(view)[0]);

		expect(playback.currentCues).toEqual(CUES);
		playback.stop();
	});

	it('pauses instead of reloading when toggling the currently playing track', () => {
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playback.toggle(tracksOf(view)[0]);
		fakeAudio.fire('canplay');
		fakeAudio.fire('play');
		fakeAudio.playMock.mockClear();

		playback.toggle(tracksOf(view)[0]);

		expect(fakeAudio.paused).toBe(true);
		expect(fakeAudio.playMock).not.toHaveBeenCalled();
		playback.stop();
	});

	it('jump(index) plays the track at that position in the current play order', () => {
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playback.jump(1);

		expect(playback.currentTrack?.key).toBe('s2');
		playback.stop();
	});

	it('next and prev stop at the ends instead of wrapping', () => {
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playback.toggle(tracksOf(view)[1]);
		fakeAudio.fire('canplay');
		const atLast = { canNext: playback.canNext, canPrev: playback.canPrev };
		playback.next();
		const afterNextAtLast = playback.currentTrack?.key;
		playback.prev();
		const afterPrev = playback.currentTrack?.key;
		const atFirst = { canNext: playback.canNext, canPrev: playback.canPrev };
		playback.prev();

		expect(atLast).toEqual({ canNext: false, canPrev: true });
		expect(afterNextAtLast).toBe('s2');
		expect(afterPrev).toBe('s1');
		expect(atFirst).toEqual({ canNext: true, canPrev: false });
		expect(playback.currentTrack?.key).toBe('s1');
		playback.stop();
	});
});

describe('the end of a share', () => {
	function playToTheEnd(view: SharedCollectionView, trackIndex = 0): SharePlayback {
		const playback = new SharePlayback();
		playback.start(view);
		playback.toggle(tracksOf(view)[trackIndex]);
		fakeAudio.fire('canplay');
		fakeAudio.fire('playing');
		fakeAudio.fire('ended');
		return playback;
	}

	it.each([
		{ share: 'a single song', view: songView, ended: true, next: 'single' },
		{ share: 'an album track with one after it', view: albumView, ended: false, next: 's2' }
	])('$share: ended is $ended once its track runs out', ({ view, ended, next }) => {
		const playback = playToTheEnd(view());

		expect(playback.ended).toBe(ended);
		expect(playback.currentTrack?.key).toBe(next);
		playback.stop();
	});

	it('an album ends at its last song, even shuffled', () => {
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);
		playback.setShuffle(true);
		const last = playback.queue.items.at(-1);
		playback.jump(playback.queue.items.length - 1);
		fakeAudio.fire('canplay');
		fakeAudio.fire('playing');
		fakeAudio.fire('ended');

		expect(playback.ended).toBe(true);
		expect(playback.currentTrack?.key).toBe(last?.key);
		expect(playback.canNext).toBe(false);
		playback.stop();
	});

	it('nothing is up next at the last song, since the album does not wrap', () => {
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);

		playback.toggle(tracksOf(view)[0]);
		const upNextAtFirst = playback.queue.upNext?.key;
		playback.toggle(tracksOf(view)[1]);

		expect(upNextAtFirst).toBe('s2');
		expect(playback.queue.upNext).toBeNull();
		playback.stop();
	});

	it('Play again on an ended album starts its first song', () => {
		const view = albumView();
		const playback = playToTheEnd(view, 1);

		playback.play();

		expect(playback.ended).toBe(false);
		expect(playback.currentTrack?.key).toBe('s1');
		expect(audioPlayer.current?.songId).toBe('s1');
		playback.stop();
	});

	it('plays an ended share again from the start of its first track', () => {
		const playback = playToTheEnd(songView());

		playback.play();

		expect(playback.ended).toBe(false);
		expect(audioPlayer.currentTime).toBe(0);
		expect(audioPlayer.transport).toBe('loading');
		playback.stop();
	});

	it('leaves the end on a seek, so Play resumes where the listener put it', () => {
		const playback = playToTheEnd(songView());
		const reload = vi.spyOn(fakeAudio, 'load');

		playback.seek(30);
		playback.play();

		expect(playback.ended).toBe(false);
		expect(fakeAudio.currentTime).toBe(30);
		expect(reload).not.toHaveBeenCalled();
		expect(fakeAudio.playMock).toHaveBeenCalled();
		playback.stop();
	});
});

describe('a failed take offline', () => {
	it('still names the failure, because a share shows no offline strip to say it', async () => {
		vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new TypeError('Failed to fetch')));
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);
		reportResourceStreamReachable(false);
		fakeAudio.fire('error');
		await new Promise((resolve) => setTimeout(resolve, 0));

		expect(audioPlayer.status).toBe('error');
		expect(audioPlayer.error).toBe(words['transport.playbackFailed']);
		playback.stop();
	});
});

describe('stop()', () => {
	it('seats the previous owner again and unloads playback', () => {
		const previousOnEnded = vi.fn();
		audioPlayer.seat(seatedOwner({ onEnded: previousOnEnded }));
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);

		playback.stop();

		expect(audioPlayer.current).toBeNull();
		fakeAudio.fire('ended');
		expect(previousOnEnded).toHaveBeenCalled();
	});
});

describe('the lock screen', () => {
	// What the lock screen shows once the effects that follow the seated owner ran.
	function lockScreenNow(session: ReturnType<typeof installMediaSession>) {
		flushSync();
		return {
			title: session.metadata?.title ?? null,
			state: session.playbackState,
			position: session.positionStates.at(-1)?.position ?? null
		};
	}

	function playFirstTrack(playback: SharePlayback, view: SharedCollectionView): void {
		playback.toggle(tracksOf(view)[0]);
		fakeAudio.fire('canplay');
		fakeAudio.fire('play');
	}

	it('defect:#1374 names the playing song, and goes blank when the share stops', () => {
		const session = installMediaSession();
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playback.toggle(tracksOf(view)[1]);
		const playing = lockScreenNow(session).title;
		playback.stop();

		expect({ playing, stopped: lockScreenNow(session).title }).toEqual({
			playing: 'Second',
			stopped: null
		});
	});

	it('gives the lock screen to the app once the share stopped', () => {
		const session = installMediaSession();
		audioPlayer.seat(
			seatedOwner({
				lockScreen: () => ({
					title: { songTitle: 'Private Draft', artist: 'Me', albumTitle: 'Mine' },
					state: 'paused',
					position: null
				})
			})
		);
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);
		const during = lockScreenNow(session).title;

		playback.stop();

		expect({ during, after: lockScreenNow(session).title }).toEqual({
			during: 'First',
			after: 'Private Draft'
		});
	});

	it('shows the play state and the position of the playing song', () => {
		const session = installMediaSession();
		const playback = new SharePlayback();
		const view = albumView();
		playback.start(view);

		playFirstTrack(playback, view);
		fakeAudio.currentTime = 30;
		fakeAudio.fire('timeupdate');
		const playing = lockScreenNow(session);
		audioPlayer.seated.owner.pause();
		const paused = lockScreenNow(session);

		expect({ playing, paused: paused.state }).toEqual({
			playing: { title: 'First', state: 'playing', position: 30 },
			paused: 'paused'
		});
		playback.stop();
	});

	it('shows no position before the first Play', () => {
		const session = installMediaSession();
		const playback = new SharePlayback();
		playback.start(albumView());

		expect(lockScreenNow(session)).toEqual({ title: null, state: 'none', position: null });
		playback.stop();
	});

	it.each([false, true])(
		'acts on play, pause, seek, next and previous with shuffle %s',
		(shuffle) => {
			const playback = new SharePlayback();
			const view = albumView();
			playback.start(view);
			playFirstTrack(playback, view);
			playback.setShuffle(shuffle);
			const owner = audioPlayer.seated.owner;

			owner.pause();
			const afterPause = audioPlayer.transport;
			owner.play();
			const afterPlay = fakeAudio.paused;
			owner.seekTo(40);
			const afterSeek = fakeAudio.currentTime;
			owner.next();
			const afterNext = playback.currentTrack?.key;
			owner.prev();
			const afterPrev = playback.currentTrack?.key;

			expect({ afterPause, afterPlay, afterSeek, afterNext, afterPrev }).toEqual({
				afterPause: 'paused',
				afterPlay: false,
				afterSeek: 40,
				afterNext: 's2',
				afterPrev: 's1'
			});
			playback.stop();
		}
	);
});

describe('a place of the order', () => {
	// What load received for each place of the order, in the order shown.
	function placesLoaded(playback: SharePlayback): PlaybackInfo[] {
		const load = vi.spyOn(audioPlayer, 'load');
		for (let place = 0; place < playback.queueRows.length; place += 1) playback.jump(place);
		return load.mock.calls.map(([info]) => info);
	}

	it('hands load, takeAfter and the lock screen the same object for a place', () => {
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);
		const load = vi.spyOn(audioPlayer, 'load');

		playback.toggle(tracksOf(view)[0]);
		const first = load.mock.calls[0][0];
		const next = audioPlayer.seated.owner.takeAfter?.(first) ?? null;
		const lockScreenTitle = audioPlayer.seated.owner.lockScreen().title;
		playback.next();

		expect(lockScreenTitle).toBe(first);
		expect(next?.songId).toBe('s2');
		expect(load.mock.calls[1][0]).toBe(next);
		expect(audioPlayer.current).toBe(next);
		playback.stop();
	});

	it('a playlist holding one take in two places gives each place its own object, and takeAfter of the first is the second', () => {
		const playback = new SharePlayback();
		playback.start(playlistView());

		const [placeOne, placeTwo, placeThree] = placesLoaded(playback);

		expect(placeThree).not.toBe(placeOne);
		expect(placeThree.audioUrl).toBe(placeOne.audioUrl);
		expect(audioPlayer.seated.owner.takeAfter?.(placeOne)).toBe(placeTwo);
		expect(audioPlayer.seated.owner.takeAfter?.(placeTwo)).toBe(placeThree);
		playback.stop();
	});

	it.each([false, true])(
		'takeAfter names the next place in the shown order and none after the last, shuffled: %s',
		(shuffle) => {
			const view = playlistView();
			const playback = new SharePlayback();
			playback.start(view);
			playback.play();
			playback.setShuffle(shuffle);
			const [one, two, three] = placesLoaded(playback);
			const takeAfter = audioPlayer.seated.owner.takeAfter;

			expect(takeAfter?.(one)).toBe(two);
			expect(takeAfter?.(two)).toBe(three);
			expect(takeAfter?.(three)).toBeNull();
			playback.stop();
		}
	);

	it('without the deck, readies no later song while one plays', () => {
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);

		playback.toggle(tracksOf(view)[0]);
		fakeAudio.fire('canplay');
		fakeAudio.fire('playing');

		expect(vi.mocked(Audio)).toHaveBeenCalledTimes(1);
		playback.stop();
	});

	it('on one element, a song whose file answers 429 at its start stays on that song with Retry', async () => {
		vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 429 }));
		const view = albumView();
		const playback = new SharePlayback();
		playback.start(view);
		playback.toggle(tracksOf(view)[0]);

		fakeAudio.fire('error');
		await vi.waitFor(() => expect(audioPlayer.status).toBe('error'));

		expect(playback.currentTrack?.key).toBe('s1');
		expect(audioPlayer.transport).toBe('failed');
		playback.stop();
	});
});
