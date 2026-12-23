import type { Message } from '#lib/words/index.ts';

/** A message as the server's JSON carries it, so its key may be one this page has no words for. */
export function messageFromWire(key: string): Message {
	return JSON.parse(JSON.stringify({ key, values: {} }));
}
