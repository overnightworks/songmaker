import { makeSong as song } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
	composerOf,
	pressKeyInCowriter,
	typeIntoCowriter
} from '#lib/test-utils/cowriter-composer.ts';
import { describeBackClosesOverlay } from '#lib/test-utils/library-history.ts';

const fetchConversations = vi.hoisted(() => vi.fn());
const fetchConversationMessages = vi.hoisted(() => vi.fn());

vi.mock('#lib/api/client.ts', async (importOriginal) => {
	const actual = await importOriginal<typeof import('#lib/api/client.ts')>();
	return {
		...actual,
		fetchConversations: (...args: Parameters<typeof fetchConversations>) =>
			fetchConversations(...args),
		fetchConversationMessages: (...args: Parameters<typeof fetchConversationMessages>) =>
			fetchConversationMessages(...args),
		fetchMemory: vi.fn().mockResolvedValue(null)
	};
});

import CoWriterPanel from './CoWriterPanel.svelte';

const mounted: Array<ReturnType<typeof mount>> = [];

beforeEach(() => {
	fetchConversations.mockReset().mockResolvedValue([]);
	fetchConversationMessages.mockReset().mockResolvedValue({ messages: [] });
});

afterEach(async () => {
	for (const component of mounted.splice(0)) await unmount(component);
	document.body.replaceChildren();
});

async function renderWithSongs(titles: string[]) {
	const target = document.createElement('div');
	document.body.append(target);
	mounted.push(
		mount(CoWriterPanel, {
			target,
			props: {
				currentSongId: 's1',
				currentAlbumId: 'a1',
				currentAlbumTitle: 'Album',
				allSongs: titles.map((title, index) =>
					song({ id: `s${index + 2}`, slug: `song-${index}`, title })
				)
			}
		})
	);
	await tick();
	await Promise.resolve();
	await tick();
	return target;
}

describeBackClosesOverlay({
	name: 'the @-mention list',
	render: () => renderWithSongs(['Open Song']),
	open: (target) => typeIntoCowriter(target, '@Op'),
	isShown: (target) => target.querySelector('[role="listbox"]:not([hidden])') !== null,
	closeWays: [
		{ way: 'Escape', close: (target) => pressKeyInCowriter(target, 'Escape') },
		{
			way: 'choosing a song',
			close: (target) => target.querySelector<HTMLElement>('[role="option"]')?.click()
		},
		{
			way: 'the field losing focus',
			close: (target) => composerOf(target)?.dispatchEvent(new FocusEvent('blur'))
		},
		{ way: 'typing past the mention', close: (target) => typeIntoCowriter(target, 'plain words') }
	]
});

describe('the @-mention list keys', () => {
	it.each([
		{ behaviour: 'ArrowDown moves to the next option', keys: ['ArrowDown'], selected: 'Op Second' },
		{
			behaviour: 'ArrowDown wraps from the last to the first',
			keys: ['ArrowDown', 'ArrowDown', 'ArrowDown'],
			selected: 'Op First'
		},
		{
			behaviour: 'ArrowUp wraps from the first to the last',
			keys: ['ArrowUp'],
			selected: 'Op Third'
		},
		{
			behaviour: 'ArrowUp moves to the previous option',
			keys: ['ArrowUp', 'ArrowUp'],
			selected: 'Op Second'
		}
	])('$behaviour', async ({ keys, selected }) => {
		const target = await renderWithSongs(['Op First', 'Op Second', 'Op Third']);
		typeIntoCowriter(target, '@Op');
		await tick();
		for (const key of keys) await pressKeyInCowriter(target, key);

		expect(target.querySelector('[role="option"][aria-selected="true"]')?.textContent).toContain(
			selected
		);
	});

	it.each([{ key: 'Enter' }, { key: 'Tab' }])('$key picks the active option', async ({ key }) => {
		const target = await renderWithSongs(['Op First', 'Op Second']);
		typeIntoCowriter(target, '@Op');
		await tick();
		await pressKeyInCowriter(target, 'ArrowDown');
		await pressKeyInCowriter(target, key);

		expect(composerOf(target)?.value).toBe('@Op Second ');
	});
});
