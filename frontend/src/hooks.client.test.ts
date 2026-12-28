import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { handleError } from './hooks.client.ts';
import { words as germanWords } from '#lib/words/de.ts';
import { words as sourceWords } from '#lib/words/en.ts';

const event = { url: new URL('http://localhost/'), params: {}, route: { id: null } };

describe('handleError', () => {
	beforeEach(() => {
		vi.spyOn(console, 'error').mockImplementation(() => {});
	});

	afterEach(() => {
		vi.restoreAllMocks();
	});

	it.each([
		['a German page', 'de', germanWords],
		['an English page', 'en', sourceWords],
		['a page without a language', '', sourceWords],
		['a page in a language the app does not offer', 'tlh', sourceWords]
	])('%s reads an unexpected error in the catalog sentence', async (_case, tag, words) => {
		document.documentElement.lang = tag;
		const answer = await handleError({ kind: 'unknown', error: new Error('chunk'), event });
		expect(answer).toEqual({ message: words['routeError.failed'] });
	});

	it.each([
		['an app error', { kind: 'app', error: { status: 404, message: 'No such song' } }],
		['a framework error', { kind: 'framework', error: { status: 404, message: 'Not Found' } }]
	] as const)('%s keeps its own message', async (_case, caught) => {
		document.documentElement.lang = 'de';
		expect(await handleError({ ...caught, event })).toBeUndefined();
	});

	it('an unexpected error reaches the console', async () => {
		const error = new Error('chunk');
		await handleError({ kind: 'unknown', error, event });
		expect(console.error).toHaveBeenCalledWith(error);
	});
});
