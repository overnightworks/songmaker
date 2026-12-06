import { words } from '#lib/words/en.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it } from 'vitest';
import { kitWords } from '#lib/utils/kit-words.ts';
import Page from './+page.svelte';
import { SIGN_IN_START_PATH } from '#lib/constants/auth.ts';

let component: ReturnType<typeof mount> | undefined;

function renderPage(): HTMLElement {
	const target = document.createElement('div');
	document.body.append(target);
	component = mount(Page, { target });
	return target;
}

afterEach(async () => {
	if (component) await unmount(component);
	component = undefined;
	document.body.replaceChildren();
});

describe('signed-out page', () => {
	it('says the person is logged out and offers one way on, the sign-in start', async () => {
		const target = renderPage();
		await tick();

		expect(target.querySelector('h1')?.textContent).toBe(kitWords()['signIn.loggedOut']);
		const actions = Array.from(target.querySelectorAll('a, button')).filter(
			(action) => !action.closest('nav')
		);
		expect(actions.map((action) => action.textContent?.trim())).toEqual([
			kitWords()['signIn.logIn']
		]);
		expect(actions[0].getAttribute('href')).toBe(SIGN_IN_START_PATH);
	});

	it('leaves the router out of the sign-in start, which the server answers with a redirect', async () => {
		const target = renderPage();
		await tick();

		expect(
			target.querySelector(`a[href="${SIGN_IN_START_PATH}"]`)?.hasAttribute('data-sveltekit-reload')
		).toBe(true);
	});

	it('shows no failure', async () => {
		const target = renderPage();
		await tick();

		expect(target.querySelector('[role="alert"]')).toBeNull();
	});

	it('names the tab after the app, not the shared song the listener came from', async () => {
		document.title = 'Neon Tide — Mara Lind | Hallucinai';
		renderPage();
		await tick();

		expect(document.title).toBe(words['app.name']);
	});

	it('links every legal text the shared pages link', async () => {
		const target = renderPage();
		await tick();

		expect(Array.from(target.querySelectorAll('nav a')).map((a) => a.textContent)).toEqual([
			words['legal.imprint'],
			words['legal.privacy'],
			words['legal.terms']
		]);
	});
});
