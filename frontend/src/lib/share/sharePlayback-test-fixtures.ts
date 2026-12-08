import { vi } from 'vitest';
import type {
	SharedAlbumSongPayload,
	SharedPlaylistEntryPayload,
	WhisperCue
} from '#lib/api/types.ts';
import {
	fromSharedAlbum,
	fromSharedPlaylist,
	fromSharedSong,
	playableTracks,
	type SharedCollectionView
} from './sharedCollection';

export class FakeAudio {
	src = '';
	currentTime = 0;
	duration = 100;
	paused = true;
	ended = false;
	error: MediaError | null = null;
	crossOrigin: string | null = null;
	buffered = { length: 0, end: () => 0 };
	preload = '';
	private readonly listeners = new Map<string, Set<EventListener>>();
	playMock = vi.fn(() => {
		this.paused = false;
		queueMicrotask(() => this.fire('play'));
		return Promise.resolve();
	});

	addEventListener(name: string, listener: EventListener): void {
		const set = this.listeners.get(name) ?? new Set();
		set.add(listener);
		this.listeners.set(name, set);
	}
	removeEventListener(name: string, listener: EventListener): void {
		this.listeners.get(name)?.delete(listener);
	}
	removeAttribute(): void {
		// The fake element holds no attributes to clear.
	}
	pause(): void {
		this.paused = true;
		this.fire('pause');
	}
	play(): Promise<void> {
		return this.playMock();
	}
	load(): void {
		this.fire('loadstart');
	}
	fire(name: string, init?: Partial<Event>): void {
		const event = { type: name, ...init } as Event;
		const ls = this.listeners.get(name);
		if (!ls) return;
		for (const l of ls) l(event);
	}
}

// Installs the fake as the player's audio element and returns it.
export function installFakeAudio(): FakeAudio {
	const audio = new FakeAudio();
	vi.stubGlobal(
		'Audio',
		vi.fn(function () {
			return audio;
		})
	);
	return audio;
}

export const CUES: WhisperCue[] = [{ start: 0, end: 3, text: 'verse one' }];

export function albumSong(
	id: string,
	title: string,
	trackNumber: number,
	audioUrl: string | null,
	audioDuration: number | null
): SharedAlbumSongPayload {
	return {
		id,
		title,
		track_number: trackNumber,
		audio_url: audioUrl,
		generation_id: audioUrl ? `gen-${id}` : null,
		audio_duration: audioDuration,
		lyrics: audioUrl ? 'verse one' : null,
		whisper_cues: audioUrl ? CUES : null
	};
}

export function albumView(slug = 'slug'): SharedCollectionView {
	return fromSharedAlbum({
		title: 'Album',
		artist: 'Artist',
		subtitle: '',
		year: '',
		songs: [
			albumSong('s1', 'First', 1, `/shared/${slug}/audio/s1.mp3`, 128),
			albumSong('s2', 'Second', 2, `/shared/${slug}/audio/s2.mp3`, 96),
			albumSong('s3', 'Third (unpicked)', 3, null, null)
		]
	});
}

// A share view's tracks as the page hands them to playback: the playable ones.
export function tracksOf(view: SharedCollectionView) {
	return playableTracks(view.tracks);
}

export function songView(): SharedCollectionView {
	return fromSharedSong({
		title: 'Solo',
		artist: 'Artist',
		album_title: 'Album',
		audio_url: '/shared/song/solo/audio/solo.mp3',
		generation_id: 'g-solo',
		audio_duration: 120,
		lyrics: null,
		whisper_cues: null,
		cover: null,
		album_cover: null
	});
}

function playlistEntry(
	entryId: string,
	title: string,
	audioUrl: string,
	audioDuration: number
): SharedPlaylistEntryPayload {
	return {
		entry_id: entryId,
		song_title: title,
		album_title: 'Album',
		artist: 'Artist',
		generation_number: 1,
		audio_url: audioUrl,
		generation_id: `gen-${entryId}`,
		audio_duration: audioDuration,
		lyrics: null,
		whisper_cues: null
	};
}

// A playlist holding the take at x.mp3 twice, around another: [X, Y, X].
export function playlistView(): SharedCollectionView {
	return fromSharedPlaylist({
		title: 'Mix',
		album_covers: [],
		entries: [
			playlistEntry('e1', 'X', '/shared/playlist/mix/audio/x.mp3', 10),
			playlistEntry('e2', 'Y', '/shared/playlist/mix/audio/y.mp3', 20),
			playlistEntry('e3', 'X', '/shared/playlist/mix/audio/x.mp3', 10)
		]
	});
}
