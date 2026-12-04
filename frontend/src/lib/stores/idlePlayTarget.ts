import type { AlbumItem, PlaylistDetailItem, PlaylistItem } from '#lib/api/types.ts';
import type { OpenCollection } from '#lib/stores/collection.ts';
import { albumTitle } from '#lib/stores/queue.ts';
import { pageText } from '#lib/utils/page-words.ts';

type IdlePlayTarget =
	| { type: 'playlist'; label: string; playlistId: string }
	| { type: 'album'; label: string; albumId: string }
	| { type: 'library'; label: string };

// The idle target follows the single navigation collection (stores/collection.ts)
// rather than the album/song selection tuple it used to: a song open inside an
// album keeps that album as the idle target instead of falling back to the
// library pool, because the open collection stays the album the whole time a
// song within it is open (see navigation.ts's ensureCollectionMatchesSong).
export function idlePlayTarget(input: {
	collection: OpenCollection | null;
	playlist: PlaylistDetailItem | null;
	listedPlaylist: PlaylistItem | null;
	playlistLoading: boolean;
	albums: AlbumItem[];
}): IdlePlayTarget {
	if (input.collection?.kind === 'playlist') {
		const playlistId = input.collection.id;
		if (input.playlist?.id === playlistId) {
			return { type: 'playlist', label: input.playlist.title, playlistId };
		}
		// The listener opened this playlist: while its detail is still on the
		// way, Play means this playlist and waits for it -- never the library,
		// never the list they just left.
		if (input.playlistLoading) {
			return {
				type: 'playlist',
				label: input.listedPlaylist?.title ?? pageText('player.playlistLoading'),
				playlistId
			};
		}
		// A detail that failed to load has nothing to natively play -- fall
		// back to the named library target instead of a dead Play button.
		return { type: 'library', label: pageText('places.library') };
	}
	if (input.collection?.kind === 'album') {
		return {
			type: 'album',
			label: albumTitle(input.albums, input.collection.id),
			albumId: input.collection.id
		};
	}
	return { type: 'library', label: pageText('places.library') };
}
