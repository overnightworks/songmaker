import type { Key, Words } from '#lib/words/en.ts';
import {
	loadWords,
	messageText as wordsMessageText,
	type Language,
	type Message,
	type MessageKey
} from '#lib/words/index.ts';

export type { Message };

/** What a key is read with: nothing for plain text, its gap names for a key with gaps, its count (then its gap names) for a plural family. */
type Values<K extends Key> = Words[K] extends (...values: infer V) => string ? V : [];

class PageWordsNotLoadedError extends Error {
	override name = 'PageWordsNotLoadedError';
	constructor() {
		super('The page words are read before they are loaded; the root layout load loads them.');
	}
}

let loadedWords: Words | undefined;

/** Loads the page's words once at start, from the root layout's `load`, so the readers stay synchronous. */
export async function loadPageWords(language: Language): Promise<void> {
	loadedWords = await loadWords(language);
}

/** The keys `pageText` reads: every key but the marked ones, the same set a server message can name. */
export type TextKey = MessageKey;

/** The keys whose sentence has a marked part: the generated entry is the sentence as parts, a function of its gaps when it has any. */
type MarkedKey = Exclude<Key, TextKey>;

type Parts<K extends MarkedKey> = Words[K] extends (...values: never[]) => infer P ? P : Words[K];
type PartsGaps<K extends MarkedKey> = Words[K] extends (...values: infer V) => unknown ? V : [];

function requireWords(): Words {
	if (loadedWords === undefined) throw new PageWordsNotLoadedError();
	return loadedWords;
}

function loadedEntry<K extends Key>(key: K): Words[K] {
	return requireWords()[key];
}

/** The page's one reader of its interface words: the text of a catalog key in the page's language; a marked sentence is read with `pageParts`. */
export function pageText<K extends TextKey>(key: K, ...values: Values<K>): string {
	const entry: Words[Key] = loadedEntry(key);
	return typeof entry === 'string' ? entry : (entry as (...values: unknown[]) => string)(...values);
}

/** The page's reader of a sentence with a marked part: its parts in the page's language, which the kit's `Marked` renders. */
export function pageParts<K extends MarkedKey>(key: K, ...gaps: PartsGaps<K>): Parts<K> {
	const entry = loadedEntry(key);
	return typeof entry === 'function'
		? (entry as (...gaps: unknown[]) => Parts<K>)(...gaps)
		: (entry as Parts<K>);
}

/**
 * The text of the catalog key a server message names, filled with the message's values, or null for an absent message and for a
 * key the page has no entry for or whose entry does not yield a sentence (a marked sentence returns parts); the latter is reported
 * with its key. The caller shows its own fallback.
 */
export function messageText(message: Message | null | undefined): string | null {
	if (!message) return null;
	const sentence = wordsMessageText(requireWords(), message);
	if (sentence === undefined) {
		console.error(`The page has no words for the message key ${message.key}`);
		return null;
	}
	return sentence;
}
