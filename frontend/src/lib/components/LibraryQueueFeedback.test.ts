import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';
import type { LibraryPoolSkipItem } from '#lib/api/types.ts';
import { formatList } from '#lib/utils/format.ts';
import { words } from '#lib/words/en.ts';
import LibraryQueueFeedback from './LibraryQueueFeedback.svelte';

const mounted: Array<ReturnType<typeof mount>> = [];

function render(props: {
	skipped?: LibraryPoolSkipItem[];
	skippedComplete?: boolean;
	windowEnded?: boolean;
}) {
	const target = document.createElement('div');
	document.body.appendChild(target);
	mounted.push(mount(LibraryQueueFeedback, { target, props }));
	return target;
}

afterEach(async () => {
	for (const component of mounted.splice(0)) await unmount(component);
	document.body.replaceChildren();
});

describe('LibraryQueueFeedback', () => {
	it('REQ-LISTENING-07: starts closed and groups skips with the terminal notice', async () => {
		const target = render({
			skippedComplete: false,
			windowEnded: true,
			skipped: [
				{ song_id: 's1', generation_id: 'g1', reason: 'missing_file' },
				{ song_id: 's2', generation_id: 'g2', reason: 'missing_file' },
				{ song_id: 's3', generation_id: 'g3', reason: 'unreadable_file' }
			]
		});
		await tick();

		const details = target.querySelector('details') as HTMLDetailsElement;
		expect(details.open).toBe(false);
		expect(details.querySelector('summary')?.textContent).toContain('3+');

		const summary = details.querySelector('summary') as HTMLElement;
		expect(summary.getAttribute('aria-label')).toBe(
			formatList([
				words['nowPlaying.libraryQueueSkipped'](3),
				words['nowPlaying.libraryQueueCheckIncomplete'],
				words['nowPlaying.libraryQueueEnded']
			])
		);
		summary.focus();
		expect(document.activeElement).toBe(summary);
		summary.click();
		expect(details.open).toBe(true);
		expect(details.textContent).toContain(
			words['nowPlaying.libraryQueueMissingFile']({ count: 2 })
		);
		expect(details.textContent).toContain(words['nowPlaying.libraryQueueUnreadable']({ count: 1 }));
		expect(details.textContent).toContain(words['nowPlaying.libraryQueueMoreNotChecked']);
		expect(details.textContent).toContain(words['nowPlaying.libraryQueueMoreNotLoaded']);
	});

	it('names one skipped take in the singular', async () => {
		const target = render({
			skipped: [{ song_id: 's1', generation_id: 'g1', reason: 'missing_path' }]
		});
		await tick();

		expect(target.querySelector('summary')?.getAttribute('aria-label')).toBe(
			words['nowPlaying.libraryQueueSkipped'](1)
		);
	});
});
