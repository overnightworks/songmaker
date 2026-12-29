// When the chunk with the page's words does not load, the root layout's load fails above every
// +error.svelte, so SvelteKit's built-in page is what the person reads, in their language.
// The default blocked service worker keeps the chunk from coming out of the precache.

import { expect, test } from './coverage-test';

import { words as germanWords } from '../src/lib/words/de';
import { words as sourceWords } from '../src/lib/words/en';

test.use({ locale: 'de' });

test('a German page whose words do not load says so in German', async ({ page }) => {
	let abortedChunks = 0;
	// Chunk names are hashed; the offline sentence is in the German words chunk only.
	await page.route('**/_app/immutable/**/*.js', async (route) => {
		const response = await route.fetch();
		if (!(await response.text()).includes(germanWords['routeError.offline'])) {
			await route.fulfill({ response });
			return;
		}
		abortedChunks += 1;
		await route.abort();
	});

	await page.goto('/');

	await expect(page.getByRole('heading', { name: germanWords['routeError.failed'] })).toBeVisible();
	await expect(page.getByText(sourceWords['routeError.failed'])).toHaveCount(0);
	expect(abortedChunks).toBeGreaterThan(0);
});
