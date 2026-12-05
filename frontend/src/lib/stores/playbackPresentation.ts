import { derived, type Readable } from 'svelte/store';
import type { SongItem } from '#lib/api/types.ts';
import {
	audioPlayer,
	transportWaitingNotice,
	type TransportState
} from '#lib/services/audioPlayer.svelte.ts';
import type { LockScreenTitle } from '#lib/services/mediaSession.ts';
import type { PlaybackInfo } from '#lib/services/playbackTypes.ts';
import { albumList, songList } from '#lib/stores/libraryData.ts';
import {
	pendingStart,
	playStartNotice,
	shownTakeOf,
	transportOfTheStart,
	waitingStartOf,
	type PlayStartNotice
} from '#lib/stores/playStartState.ts';
import {
	canPlayNextSong,
	canPlayPrevSong,
	playIdleStart,
	retryLastPlayIntent
} from '#lib/stores/player.ts';
import { queueContext } from '#lib/stores/queue.ts';
import { pageText } from '#lib/utils/page-words.ts';

interface PlaybackPresentation {
	current: PlaybackInfo | null;
	shownTake: PlaybackInfo | null;
	waitingSong: LockScreenTitle | null;
	blockedNotice: string | null;
	startNotice: PlayStartNotice;
	transport: TransportState;
	currentTime: number;
	duration: number;
	errorMsg: string | null;
	playingSong: SongItem | null;
	playingAlbumId: string | null;
	coverUrl: string | null;
	detailCoverUrl: string | null;
	canPrev: boolean;
	canNext: boolean;
	togglePlay: () => void;
}

// Single view-model owner for playback surfaces (PlayerBar and NowPlaying):
// store inputs stay subscribed by the surface, and calling the returned reader
// inside $derived also tracks audioPlayer's reactive $state fields.
export const playbackPresentation: Readable<() => PlaybackPresentation> = derived(
	[playStartNotice, pendingStart, songList, albumList, queueContext],
	([$notice, $pending, $songs, $albums, $ctx], set) => {
		set(() => {
			const current = audioPlayer.current;
			const waitingSong = waitingStartOf($notice, $pending)?.song ?? null;
			const blockedNotice = $notice === 'blocked' ? pageText('player.startBlocked') : null;
			const shownTake = shownTakeOf(current, $notice, $pending);
			const transport = transportOfTheStart(current, $notice, audioPlayer.transport, $pending);
			const currentTime = shownTake ? audioPlayer.currentTime : 0;
			const duration = shownTake ? audioPlayer.duration : 0;
			const errorMsg = transportWaitingNotice(transport) ?? audioPlayer.error;
			const playingSong = shownTake
				? ($songs.find((item) => item.id === shownTake.songId) ?? null)
				: null;
			const playingAlbumId = playingSong?.album_id ?? null;
			const playingAlbum = playingAlbumId
				? ($albums.find((item) => item.id === playingAlbumId) ?? null)
				: null;
			const coverUrl = playingAlbum?.cover?.card ?? null;
			const detailCoverUrl = playingAlbum?.cover?.detail ?? null;

			return {
				current,
				shownTake,
				waitingSong,
				blockedNotice,
				startNotice: $notice,
				transport,
				currentTime,
				duration,
				errorMsg,
				playingSong,
				playingAlbumId,
				coverUrl,
				detailCoverUrl,
				canPrev: canPlayPrevSong(current, $songs, $ctx),
				canNext: canPlayNextSong(current, $songs, $ctx),
				togglePlay: () => {
					if (!shownTake) {
						void playIdleStart();
						return;
					}
					void retryLastPlayIntent().then((retried) => {
						if (!retried) audioPlayer.toggle();
					});
				}
			};
		});
	}
);

// Single current-song predicate for list and rail rows: tracks play-start
// suppression alongside audioPlayer.current without subscribing to currentTime.
export const isSongShown = derived(
	[playStartNotice, pendingStart],
	([$notice, $pending]) =>
		(songId: string): boolean =>
			shownTakeOf(audioPlayer.current, $notice, $pending)?.songId === songId
);
