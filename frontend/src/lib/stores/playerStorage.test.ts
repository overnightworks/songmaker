import { beforeEach, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import { setShuffle } from './player';

beforeEach(() => {
	localStorage.clear();
});

it('REQ-LISTENING-03: restores the Shuffle state of the last visit, on or off', async () => {
	for (const enabled of [true, false]) {
		setShuffle(enabled);
		vi.resetModules();
		const { shuffleEnabled } = await import('./player');

		expect(get(shuffleEnabled), `Shuffle ${enabled}`).toBe(enabled);
	}
});

it('imports with the defaults when browser storage throws', async () => {
	vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
		throw new DOMException('blocked', 'SecurityError');
	});
	vi.resetModules();
	const { shuffleEnabled } = await import('./player');
	vi.restoreAllMocks();

	expect(get(shuffleEnabled)).toBe(false);
});
