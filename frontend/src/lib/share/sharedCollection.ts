// Pure adapters from the four `/shared/*` payload shapes to one collection
// model the share surface renders. No stores, no fetch — see
// docs/architecture.md's share section for the surface this feeds.
//
// The payload shapes themselves are generated from the Pydantic share models
// (scripts/generate_types.py), so a new field on a share response reaches the
// share surface without a second, hand-maintained copy of the contract here.

import type { SharedCollectionKind } from '#lib/api/shared.ts';
import type {
	AlbumCoverUrls,
	GenerationItem,
	SharedAlbumPayload,
	SharedGenerationPayload,
	SharedPlaylistPayload,
	SharedSongPayload,
	WhisperCue
} from '#lib/api/types.ts';
import type { PlaybackInfo, TakeShown } from '#lib/services/playbackTypes.ts';

export type {
	SharedAlbumPayload,
	SharedGenerationPayload,
	SharedPlaylistPayload,
	SharedSongPayload
};

interface SharedTrack {
	key: string;
	title: string;
	subtitle: string | null;
	albumTitle: string | null;
	audioUrl: string | null;
	durationSec: number | null;
	lyrics: string | null;
	cues: WhisperCue[] | null;
	cover: AlbumCoverUrls | null;
}

export interface SharedCollectionView {
	kind: SharedCollectionKind;
	title: string;
	artist: string;
	albumTitle: string | null;
	year: string | null;
	cover: AlbumCoverUrls | null;
	playlistCovers?: AlbumCoverUrls[];
	tracks: SharedTrack[];
}

// The media half of every share payload — one take's duration, lyrics, and
// cues, named identically across all four responses.
type SharedTakeMedia = Pick<
	SharedSongPayload,
	'audio_url' | 'audio_duration' | 'lyrics' | 'whisper_cues'
>;

function sharedTrack(
	key: string,
	title: string,
	subtitle: string | null,
	media: SharedTakeMedia,
	cover: AlbumCoverUrls | null = null,
	albumTitle: string | null = null
): SharedTrack {
	return {
		key,
		title,
		subtitle,
		albumTitle,
		audioUrl: media.audio_url,
		durationSec: media.audio_duration,
		lyrics: media.lyrics,
		cues: media.whisper_cues,
		cover
	};
}

export function fromSharedAlbum(payload: SharedAlbumPayload): SharedCollectionView {
	return {
		kind: 'album',
		title: payload.title,
		artist: payload.artist,
		albumTitle: null,
		year: payload.year || null,
		cover: payload.cover ?? null,
		playlistCovers: [],
		tracks: payload.songs.map((song) => sharedTrack(song.id, song.title, null, song))
	};
}

export function fromSharedPlaylist(payload: SharedPlaylistPayload): SharedCollectionView {
	return {
		kind: 'playlist',
		title: payload.title,
		artist: '',
		albumTitle: null,
		year: null,
		cover: payload.cover ?? null,
		playlistCovers: payload.album_covers,
		tracks: payload.entries.map((entry) =>
			sharedTrack(
				entry.entry_id,
				entry.song_title,
				entry.artist,
				entry,
				entry.album_cover ?? null,
				entry.album_title
			)
		)
	};
}

const SINGLE_TRACK_KEY = 'single';

export function fromSharedSong(payload: SharedSongPayload): SharedCollectionView {
	return {
		kind: 'song',
		title: payload.title,
		artist: payload.artist,
		albumTitle: payload.album_title || null,
		year: null,
		cover: payload.album_cover ?? null,
		playlistCovers: [],
		tracks: [sharedTrack(SINGLE_TRACK_KEY, payload.title, null, payload)]
	};
}

export function fromSharedGeneration(payload: SharedGenerationPayload): SharedCollectionView {
	return {
		kind: 'take',
		title: payload.title,
		artist: payload.artist,
		albumTitle: payload.album_title || null,
		year: null,
		cover: payload.album_cover ?? null,
		playlistCovers: [],
		tracks: [sharedTrack(SINGLE_TRACK_KEY, payload.title, null, payload)]
	};
}

// Songs/entries without a pick carry `audio_url: null` (shared_views_api.py keeps
// sending them so the payload stays complete) — the share surface hides them
// entirely rather than showing a disabled row (locked-in: a listener sees a
// finished album).
export type PlayableTrack = SharedTrack & { audioUrl: string };

export function playableTracks(tracks: SharedTrack[]): PlayableTrack[] {
	return tracks.filter((track): track is PlayableTrack => track.audioUrl !== null);
}

const SHARE_GENERATION_NUMBER = 1;
const SHARE_MODEL_MODE = 'sft';

// What a share shows of one track: a synthetic take that needs only a stable
// identity (generation.id) and display fields, never a real generation row.
// The lyrics and cues are the shared take's own, so Now Playing follows the
// words on a share page exactly as it does in the app.
export function trackShown(collection: SharedCollectionView, track: SharedTrack): TakeShown {
	const albumTitle =
		collection.kind === 'album'
			? collection.title
			: (track.albumTitle ?? collection.albumTitle ?? '');
	const artist = collection.kind === 'playlist' ? (track.subtitle ?? '') : collection.artist;
	const generation: GenerationItem = {
		id: track.key,
		song_id: track.key,
		version_id: null,
		version_number: null,
		generation_number: SHARE_GENERATION_NUMBER,
		mp3_path: '',
		wav_path: null,
		seed: null,
		status: 'completed',
		audio_duration_sec: track.durationSec,
		is_archived: false,
		is_picked: false,
		is_kept: true,
		is_shared: true,
		model_mode: SHARE_MODEL_MODE,
		whisper_text: null,
		whisper_cues: track.cues,
		version_lyrics: track.lyrics,
		scores: null,
		generation_params: null,
		created_at: ''
	};
	return {
		generation,
		songId: track.key,
		songTitle: track.title,
		artist,
		albumTitle,
		lyrics: track.lyrics
	};
}

// What the player plays for one place of a share. generation.id is the place's
// key (a song id, or a playlist entry id), not the take's: the engine tells two
// places of one take apart by it, so a jump between them plays the one chosen.
export function trackPlaybackInfo(
	collection: SharedCollectionView,
	track: PlayableTrack
): PlaybackInfo {
	return { ...trackShown(collection, track), audioUrl: track.audioUrl };
}

// The stand-in for a collection with nothing to play: one take named like the
// collection, so the player page shows its cover and title and the unplayable
// state. An album's line under the title is the one its playable share shows
// (`albumSubtitle`), not its own title again.
export function unplayableCollectionInfo(
	collection: SharedCollectionView,
	albumSubtitle: string
): TakeShown {
	const info = trackShown(collection, {
		key: collection.kind,
		title: collection.title,
		subtitle: null,
		albumTitle: null,
		audioUrl: null,
		durationSec: null,
		lyrics: null,
		cues: null,
		cover: collection.cover
	});
	return collection.kind === 'album' ? { ...info, artist: '', albumTitle: albumSubtitle } : info;
}
