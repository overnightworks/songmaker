import type { HandleClientError } from '@sveltejs/kit/hooks';
import { offeredPageLanguage } from '#lib/utils/page-language.ts';
import { sourceLanguage } from '#lib/words/index.ts';

// SvelteKit's built-in page shows this message when the words themselves did not load, so the
// hook needs no chunk and never throws.
export const handleError: HandleClientError = ({ kind, error }) => {
	if (kind !== 'unknown') return;
	console.error(error);
	return { message: __ROUTE_ERROR_FAILED__[offeredPageLanguage() ?? sourceLanguage] };
};
