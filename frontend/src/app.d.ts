// See https://svelte.dev/docs/kit/types#app.d.ts
// for information about these interfaces
import type { HistoryEntry } from '#lib/history/historyController.ts';
import type { LibraryHistoryState } from '#lib/stores/libraryContext.ts';
import type { Language } from '#lib/words/index.ts';

declare global {
	// Written into the bundle by vite.config.ts from the generated words modules.
	const __ROUTE_ERROR_FAILED__: Readonly<Record<Language, string>>;

	namespace App {
		// interface Error {}
		// interface Locals {}
		// interface PageData {}
		// The library a history entry shows, written by writeLibraryHistory,
		// and the id the history controller stamps the entry with.
		interface PageState {
			library?: LibraryHistoryState;
			entry?: HistoryEntry;
		}
		// interface Platform {}
	}
}

export {};
