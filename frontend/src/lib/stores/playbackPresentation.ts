import { derived, type Readable } from 'svelte/store';
import type { GenerationItem, PlaylistEntryItem, SongItem } from '#lib/api/types.ts';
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
	startingSongId,
	transportOfTheStart,
	waitingStartOf,
	type PlayStartNotice
} from '#lib/stores/playStartState.ts';
import {
	canPlayNextSong,
	canPlayPrevSong,
	isPlaylistEntryCurrent,
	playIdleStart,
	retryLastPlayIntent
} from '#lib/stores/player.ts';
import { buildQueueViewModel, queueContext, type QueueViewModel } from '#lib/stores/queue.ts';
import { pageText } from '#lib/utils/page-words.ts';

// What a surface without a take says in the place of the take's title and
// detail: the song a start waits on, the network's one sentence, or the
// failure a start ended in.
interface StartLine {
	title: string;
	detail: string | null;
	sentence: boolean;
}

interface StartWords {
	songTitle: string;
	albumTitle: string;
	artist: string;
}

interface PlaybackPresentation {
	current: PlaybackInfo | null;
	shownTake: PlaybackInfo | null;
	waitingSong: LockScreenTitle | null;
	blockedNotice: string | null;
	loadingLabel: string | null;
	holdsStart: boolean;
	startLine: (idleLabel: string) => StartLine | null;
	// The words Now Playing shows in place of the take's while a start waits or
	// is blocked; null while the take speaks for itself.
	startWords: StartWords | null;
	// The queue marks the shown take's place; a waiting or blocked start marks none.
	// A reader, so only the surface that shows the queue builds its rows.
	queue: () => QueueViewModel;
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
			const loadingLabel =
				waitingSong && $notice === 'building' ? pageText('player.loading') : null;
			const shownTake = shownTakeOf(current, $notice, $pending);
			const startWords = startWordsOf(waitingSong, blockedNotice);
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
				loadingLabel,
				holdsStart: current !== null || $pending !== null,
				startLine: (idleLabel) =>
					startLineOf($notice, waitingSong, blockedNotice, loadingLabel, idleLabel),
				startWords,
				queue: () => {
					const queue = buildQueueViewModel($ctx, shownTake, $songs);
					return startWords ? { ...queue, currentIndex: -1 } : queue;
				},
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

function startWordsOf(
	waitingSong: LockScreenTitle | null,
	blockedNotice: string | null
): StartWords | null {
	if (waitingSong) {
		return {
			songTitle: waitingSong.songTitle,
			albumTitle: waitingSong.albumTitle,
			artist: waitingSong.artist
		};
	}
	return blockedNotice ? { songTitle: blockedNotice, albumTitle: '', artist: '' } : null;
}

function startLineOf(
	notice: PlayStartNotice,
	waitingSong: LockScreenTitle | null,
	blockedNotice: string | null,
	loadingLabel: string | null,
	idleLabel: string
): StartLine | null {
	if (waitingSong) {
		return {
			title: waitingSong.songTitle,
			detail: loadingLabel ?? waitingSong.albumTitle,
			sentence: false
		};
	}
	if (blockedNotice) return { title: blockedNotice, detail: null, sentence: true };
	if (notice === 'building' || notice === 'restoring') {
		return { title: pageText('player.loading'), detail: idleLabel, sentence: false };
	}
	if (notice === 'empty') {
		return { title: pageText('player.nothingToPlay'), detail: null, sentence: false };
	}
	if (notice === 'error') {
		return {
			title: pageText('player.startFailed', { source: idleLabel }),
			detail: pageText('player.pressPlayToRetry'),
			sentence: false
		};
	}
	return null;
}

// The take the transport holds and no pending or blocked start supersedes,
// read inside a template so audioPlayer.current is tracked beside the start
// state without subscribing to currentTime.
const shownPlayback: Readable<() => PlaybackInfo | null> = derived(
	[playStartNotice, pendingStart],
	([$notice, $pending]) =>
		(): PlaybackInfo | null =>
			shownTakeOf(audioPlayer.current, $notice, $pending)
);

export const isSongShown = derived(
	shownPlayback,
	(shown) =>
		(songId: string): boolean =>
			shown()?.songId === songId
);

export const isGenerationShown = derived(
	shownPlayback,
	(shown) =>
		(generation: GenerationItem): boolean =>
			shown()?.generation.id === generation.id
);

export const isPlaylistEntryShown = derived(
	[playStartNotice, pendingStart, queueContext],
	([, , $ctx]) =>
		(entry: PlaylistEntryItem): boolean =>
			isPlaylistEntryCurrent(entry, $ctx)
);

export const isSongStarting = derived(
	startingSongId,
	($starting) =>
		(songId: string): boolean =>
			$starting === songId
);
