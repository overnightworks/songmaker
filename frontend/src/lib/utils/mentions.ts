import type { SongItem, VersionItem } from '#lib/api/types.ts';

export type MentionItem =
	{ type: 'album' } | { type: 'version'; item: VersionItem } | { type: 'song'; item: SongItem };

/** Names a result by a key that stays the same while the list filters; keys are unique among results. */
export function mentionKey(result: MentionItem): string {
	return result.type === 'album' ? 'album' : `${result.type}:${result.item.id}`;
}

export function mentionWithKey(results: MentionItem[], key: string): MentionItem | undefined {
	return results.find((result) => mentionKey(result) === key);
}

const VERSION_MENTION_RE = /^v(?:ersion)?\s*(\d*)$/i;

export function mentionQueryAtCursor(
	text: string,
	cursor: number
): { query: string; atIndex: number } | null {
	const before = text.slice(0, cursor);
	const match = /@([^@\n]*)$/.exec(before);
	if (!match) return null;
	return { query: match[1], atIndex: before.lastIndexOf('@') };
}

export function replaceMentionToken(text: string, cursor: number, insertion: string): string {
	const found = mentionQueryAtCursor(text, cursor);
	if (!found) return text;
	return text.slice(0, found.atIndex) + insertion + text.slice(cursor);
}

export function filterMentionItems(args: {
	query: string;
	albumMentioned: boolean;
	currentAlbumId: string;
	currentSongId: string;
	versions: VersionItem[];
	allSongs: SongItem[];
	mentionedSongIds: string[];
	mentionedVersionIds: string[];
}): MentionItem[] {
	const results: MentionItem[] = [];
	const query = args.query;
	const lower = query.toLowerCase();

	if (!args.albumMentioned && args.currentAlbumId && 'album'.startsWith(lower)) {
		results.push({ type: 'album' });
	}

	if (VERSION_MENTION_RE.test(query)) {
		const prefix = VERSION_MENTION_RE.exec(query)?.[1] ?? '';
		const mentioned = new Set(args.mentionedVersionIds);
		results.push(
			...args.versions
				.filter(
					(version) =>
						!mentioned.has(version.id) && String(version.version_number).startsWith(prefix)
				)
				.slice(0, 8)
				.map((item) => ({ type: 'version' as const, item }))
		);
	}

	const mentionedSongs = new Set(args.mentionedSongIds);
	const songs = args.allSongs.filter(
		(song) => song.id !== args.currentSongId && !mentionedSongs.has(song.id)
	);
	if (query) {
		results.push(
			...songs
				.filter((song) => song.title.toLowerCase().includes(lower))
				.slice(0, 8)
				.map((item) => ({ type: 'song' as const, item }))
		);
	} else {
		results.push(...songs.slice(0, 5).map((item) => ({ type: 'song' as const, item })));
	}
	return results;
}
