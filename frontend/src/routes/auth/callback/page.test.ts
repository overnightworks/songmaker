import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';
import { kitWords } from '#lib/utils/kit-words.ts';
import Page from './+page.svelte';
import { SIGN_IN_START_PATH } from '#lib/constants/auth.ts';

let component: ReturnType<typeof mount> | undefined;

afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	document.body.replaceChildren();
});

describe('failed sign-in page', () => {
	it('tells the failure and offers one way on, a new sign-in start', async () => {
		const target = document.createElement('div');
		document.body.append(target);
		component = mount(Page, { target });
		await tick();

		expect(target.querySelector('h1')?.textContent).toBe(kitWords()['signIn.loginFailed']);
		expect(target.querySelector('[role="alert"]')?.textContent?.trim()).toBe(
			kitWords()['signIn.loginFailedBanner']
		);
		const retry = Array.from(target.querySelectorAll('a')).find(
			(link) => link.textContent?.trim() === kitWords()['signIn.tryAgain']
		);
		expect(retry?.getAttribute('href')).toBe(SIGN_IN_START_PATH);
		expect(retry?.hasAttribute('data-sveltekit-reload')).toBe(true);
	});
});
