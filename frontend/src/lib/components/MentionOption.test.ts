import { makeVersion } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';
import { mentionKey, type MentionItem } from '#lib/utils/mentions.ts';
import MentionOption from './MentionOption.svelte';

let mounted: ReturnType<typeof mount> | undefined;

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
});

describe('MentionOption', () => {
	it.each<[string, MentionItem, string]>([
		['the album row @album', { type: 'album' }, '@album'],
		[
			'a version row @v with its number',
			{ type: 'version', item: makeVersion({ version_number: 3 }) },
			'@v3'
		]
	])('titles %s', async (_name, result, title) => {
		const target = document.createElement('div');
		document.body.append(target);
		mounted = mount(MentionOption, {
			target,
			props: { results: [result], key: mentionKey(result), albumTitle: 'Night Drive' }
		});
		await tick();

		expect(target.querySelector('.mention-title')?.textContent).toBe(title);
	});
});
