// Signing in through Keycloak, as far as it runs without Keycloak (#1765): the
// CI stack has no identity provider, so these flows drive everything up to the
// redirect and everything after the return that the server answers by itself.
// What happens at the issuer -- the real login, the callback that opens a
// session -- is a named gap of #1620, proven live, not here.
//
// Each sentence is about the browser and the server together: which request
// the page makes, what the server answers, which page the address bar ends
// on. Whatever leaves the app's origin ends on a stub (`stubIdentityProvider`).
// Both shells drive every flow.

import { expect, test, type Locator, type Page } from './coverage-test';
import { words } from '../src/lib/words/en';
import { LOGOUT_ADDRESS, SIGN_IN_START_PATH } from '../src/lib/constants/auth';

import {
	FlowGuard,
	leftTheApp,
	nameStartingWith,
	nextSignInStart,
	openAddressThatSendsToSignIn,
	shellOf,
	stubIdentityProvider,
	waitForServiceWorkerControl
} from './helpers';
import { kitWords, LOG_OUT_NAME } from './account-menu-words';
import { BASE_URL, runMarker, seedAccount, signedInApi, type SeededAccount } from './seed';

// Explicitly empty: `test.use` reads `undefined` as "not overridden" and keeps the signed-in admin.
test.use({ storageState: { cookies: [], origins: [] } });

const SESSION_PROBE_PATH = '/auth/session';
const SESSION_ENDPOINT_PATH = '/api/auth/me';
const SESSION_REFUSED = [{ path: SESSION_ENDPOINT_PATH, statuses: [401] }];
const FAILED_SIGN_IN_REFUSED = [{ path: '/auth/callback', statuses: [403] }];
const AUTHORIZATION_ENDPOINT_SUFFIX = '/protocol/openid-connect/auth';
const LOGOUT_ENDPOINT_SUFFIX = '/protocol/openid-connect/logout';

test.beforeEach(async ({ context }) => {
	await stubIdentityProvider(context);
});

test('the sign-in start sends the browser to the issuer with a pending login that only a return can finish', async ({
	request
}) => {
	const response = await request.get(`${SIGN_IN_START_PATH}?next=%2Flibrary`, { maxRedirects: 0 });

	expect(response.status()).toBe(303);
	const location = new URL(response.headers()['location']);
	expect(location.origin).not.toBe(new URL(BASE_URL).origin);
	expect(location.pathname.endsWith(AUTHORIZATION_ENDPOINT_SUFFIX)).toBe(true);
	expect(location.searchParams.get('response_type')).toBe('code');
	expect(location.searchParams.get('code_challenge_method')).toBe('S256');
	expect(location.searchParams.get('scope')?.split(' ')).toContain('openid');
	expect(location.searchParams.get('redirect_uri')).toMatch(/\/auth\/callback$/);
	expect(location.searchParams.get('state')).toBeTruthy();
	expect(response.headers()['cache-control']).toContain('no-store');
	const pendingLogin = response
		.headersArray()
		.filter(({ name }) => name.toLowerCase() === 'set-cookie')
		.find(({ value }) => /oidc_pending/.test(value));
	expect(pendingLogin?.value, 'the start leaves a pending-login cookie').toMatch(/samesite=lax/i);
});

test('the signed-out page says so and starts the sign-in only when Log in is pressed', async ({
	page
}) => {
	const guard = new FlowGuard(page);
	const started: string[] = [];
	page.on('request', (request) => {
		if (new URL(request.url()).pathname === SIGN_IN_START_PATH) started.push(request.url());
	});

	await page.goto('/login');

	await expect(page.getByRole('heading', { name: kitWords['signIn.loggedOut'] })).toBeVisible();
	const logIn = page.getByRole('link', { name: kitWords['signIn.logIn'], exact: true });
	await expect(logIn).toHaveAttribute('href', SIGN_IN_START_PATH);
	await page.waitForLoadState('networkidle');
	expect(started, 'the page redirects by itself').toEqual([]);
	expect(new URL(page.url()).pathname).toBe('/login');

	const [start] = await Promise.all([nextSignInStart(page), logIn.click()]);

	expect(start.status).toBe(303);
	expect(start.location.pathname.endsWith(AUTHORIZATION_ENDPOINT_SUFFIX)).toBe(true);
	await expect.poll(() => leftTheApp(page)).toBe(true);
	await expect.poll(() => guard.forgivenIssuerNavigations).toEqual([start.location.href]);
	guard.assertClean();
});

test('a protected address asks the server to sign in and to come back to it', async ({ page }) => {
	const guard = new FlowGuard(page);
	const documentAnswers: number[] = [];
	page.on('response', (response) => {
		if (new URL(response.url()).pathname === '/library') documentAnswers.push(response.status());
	});

	const [start] = await Promise.all([
		nextSignInStart(page),
		openAddressThatSendsToSignIn(page, '/library')
	]);

	expect(documentAnswers).toEqual([302]);
	expect(start.status).toBe(303);
	expect(start.requested.search).toBe('?next=%2Flibrary');
	expect(start.location.pathname.endsWith(AUTHORIZATION_ENDPOINT_SUFFIX)).toBe(true);
	await expect.poll(() => leftTheApp(page)).toBe(true);
	await expect.poll(() => guard.forgivenIssuerNavigations).toEqual([start.location.href]);
	guard.assertClean();
});

test.describe('with the service worker installed', () => {
	// The worker answers navigations from its cache when the network fails; the server's redirect is no failure.
	test.use({ serviceWorkers: 'allow' });

	test('a protected address still reaches the sign-in start with its own address', async ({
		page,
		context
	}) => {
		const guard = new FlowGuard(page);
		await page.goto('/login');
		await waitForServiceWorkerControl(page);

		// The worker fetches for the page and passes the redirects on to the browser, which follows
		// them out of the page's sight; the context reports every request, no answer.
		const signInStarts: string[] = [];
		const sessionRequests: string[] = [];
		context.on('request', (request) => {
			const { pathname, search } = new URL(request.url());
			if (pathname === SIGN_IN_START_PATH) signInStarts.push(search);
			if (pathname === SESSION_ENDPOINT_PATH) sessionRequests.push(request.url());
		});

		await openAddressThatSendsToSignIn(page, '/library');

		expect(signInStarts).toEqual(['?next=%2Flibrary']);
		expect(leftTheApp(page)).toBe(true);
		expect(new URL(page.url()).pathname.endsWith(AUTHORIZATION_ENDPOINT_SUFFIX)).toBe(true);
		expect(sessionRequests, 'no cached shell booted to ask who is signed in').toEqual([]);
		guard.assertClean();
	});
});

test('the session probe answers 204 for a live session and 401, never a redirect, without one', async ({
	request
}, info) => {
	const signedOut = await request.get(SESSION_PROBE_PATH, {
		headers: { accept: 'text/html' },
		maxRedirects: 0
	});
	expect(signedOut.status()).toBe(401);

	const account = await seedAccount(`e2e-probe-${info.project.name}-${runMarker()}`);
	const server = await signedInApi(account);
	try {
		const live = await server.get(SESSION_PROBE_PATH, { maxRedirects: 0 });
		expect(live.status()).toBe(204);
		expect(await live.body()).toHaveLength(0);

		expect((await server.post(LOGOUT_ADDRESS, { headers: { origin: BASE_URL } })).status()).toBe(
			200
		);

		expect((await server.get(SESSION_PROBE_PATH, { maxRedirects: 0 })).status()).toBe(401);
	} finally {
		await server.dispose();
	}
});

test('an API request without a session is refused with 401 and nothing redirects it', async ({
	request
}) => {
	const response = await request.get(SESSION_ENDPOINT_PATH, { maxRedirects: 0 });

	expect(response.status()).toBe(401);
});

for (const address of ['/share/song/no-such-share']) {
	test(`${address} opens without a session and never asks to sign in`, async ({ page }) => {
		const started: string[] = [];
		page.on('request', (request) => {
			if (new URL(request.url()).pathname === SIGN_IN_START_PATH) started.push(request.url());
		});

		await page.goto(address);
		await page.waitForLoadState('networkidle');

		expect(started).toEqual([]);
		expect(new URL(page.url()).pathname).toBe(address);
	});
}

test('no access offers Log out and nothing else to press', async ({ page }) => {
	const guard = new FlowGuard(page);

	await page.goto('/no-access');

	await expect(page.getByRole('heading', { name: kitWords['signIn.noAccess'] })).toBeVisible();
	await expect(page.getByRole('button', { name: kitWords['signIn.logOut'] })).toBeVisible();
	const card = page.getByRole('main');
	await expect(card.getByRole('link')).toHaveCount(0);
	await expect(card.getByRole('button')).toHaveCount(1);
	guard.assertClean();
});

// Cell 20 (K3, E2).
test('Log out on no access posts to the server and the answer sends the browser on to the issuer', async ({
	page
}) => {
	// The sign-out first reads the session; this browser has none, and a 401 passes that check.
	const guard = new FlowGuard(page, { refusalsExpectedOn: SESSION_REFUSED });
	await page.goto('/no-access');

	const [answer, issuerLogout] = await Promise.all([
		page.waitForResponse((response) => new URL(response.url()).pathname === LOGOUT_ADDRESS),
		page.waitForRequest((request) => {
			const address = new URL(request.url());
			return (
				address.origin !== new URL(BASE_URL).origin &&
				address.pathname.endsWith(LOGOUT_ENDPOINT_SUFFIX)
			);
		}),
		page.getByRole('button', { name: kitWords['signIn.logOut'] }).click()
	]);

	expect(answer.request().method()).toBe('POST');
	expect(answer.status()).toBe(200);
	expect(answer.headers()['cache-control']).toContain('no-store');
	expect(answer.headers()['content-type']).toContain('text/html');
	expect(
		(await answer.headersArray())
			.filter(({ name }) => name.toLowerCase() === 'set-cookie')
			.some(({ value }) => value.includes('session_id=')),
		'the session cookie is cleared'
	).toBe(true);
	expect(issuerLogout.method()).toBe('POST');
	expect(issuerLogout.url(), 'the address carries no field').not.toContain('?');
	await expect.poll(() => page.url()).toBe(issuerLogout.url());
	guard.assertClean();
});

// Cell 14.
test('a logout from another origin is refused, a same-origin one answers the logout page', async ({
	request
}) => {
	const foreign = await request.post(LOGOUT_ADDRESS, {
		headers: { origin: 'https://evil.example' }
	});
	const own = await request.post(LOGOUT_ADDRESS, { headers: { origin: BASE_URL } });

	expect(foreign.status()).toBe(403);
	expect(own.status()).toBe(200);
	expect(own.headers()['content-type']).toContain('text/html');
});

// Cell 26
test('with JavaScript off the logout page shows one button named like the account menu entry', async ({
	browser,
	request
}) => {
	const page = await (await browser.newContext({ javaScriptEnabled: false })).newPage();
	const logoutPage = await request.post(LOGOUT_ADDRESS, { headers: { origin: BASE_URL } });

	await page.setContent(await logoutPage.text());

	await expect(page.getByRole('button')).toHaveCount(1);
	await expect(page.getByRole('button', { name: LOG_OUT_NAME })).toBeVisible();
	await page.context().close();
});

for (const [refusal, query] of [
	['a return with no pending login', '?code=abc&state=forged'],
	['an issuer error', '?error=access_denied&state=forged']
] as const) {
	test(`${refusal} shows Login failed with the server's 403, and Try again starts a new sign-in`, async ({
		page
	}) => {
		const guard = new FlowGuard(page, { refusalsExpectedOn: FAILED_SIGN_IN_REFUSED });

		const response = await page.goto(`/auth/callback${query}`);

		expect(response?.status()).toBe(403);
		expect(response?.headers()['cache-control']).toContain('no-store');
		await expect(page.getByRole('heading', { name: kitWords['signIn.loginFailed'] })).toBeVisible();
		await expect(page.getByRole('alert')).toBeVisible();
		const [start] = await Promise.all([
			nextSignInStart(page),
			page.getByRole('link', { name: kitWords['signIn.tryAgain'], exact: true }).click()
		]);
		expect(start.status).toBe(303);
		await expect.poll(() => leftTheApp(page)).toBe(true);
		await expect.poll(() => guard.forgivenIssuerNavigations).toEqual([start.location.href]);
		guard.assertClean();
	});
}

function settingsSections(page: Page): Locator {
	return page.getByRole('navigation', { name: words['settingsPage.nav'] });
}

async function signInAs(page: Page, account: SeededAccount): Promise<void> {
	await page.context().clearCookies();
	await page.context().addCookies(account.cookies);
}

test('an open page whose session ended on the server leaves for the sign-in start with its own address', async ({
	page
}, info) => {
	const shell = shellOf(info);
	const account = await seedAccount(`e2e-ended-${info.project.name}-${runMarker()}`);
	const guard = new FlowGuard(page, { refusalsExpectedOn: [{ path: '/api/', statuses: [401] }] });
	await signInAs(page, account);
	// Finish this empty account's initial requests before revoking the session they use.
	const initialPaths = [SESSION_ENDPOINT_PATH];
	if (shell === 'desktop') {
		initialPaths.push(
			'/api/albums',
			'/api/playlists',
			'/api/settings/generation-builtins',
			'/api/settings/presets',
			'/api/settings/models',
			'/api/settings/default-config',
			'/api/settings/generation-defaults'
		);
	}
	const initialResponses = initialPaths.map((path) =>
		page.waitForResponse((response) => {
			const url = new URL(response.url());
			return (
				url.origin === new URL(BASE_URL).origin &&
				url.pathname === path &&
				response.request().method() === 'GET'
			);
		})
	);
	await page.goto('/settings');
	const voices = settingsSections(page).getByRole('link', {
		name: nameStartingWith(words['settingsSections.voices'])
	});
	await expect(voices).toBeVisible();
	// The desktop Settings index forwards to its first section; the rail's link is the same one after it.
	if (shell === 'desktop') await expect(page).toHaveURL(/\/settings\/generation$/);
	for (const response of await Promise.all(initialResponses)) {
		expect(response.status(), response.url()).toBe(200);
		expect(await response.finished(), response.url()).toBeNull();
	}

	const server = await signedInApi(account);
	try {
		expect((await server.post(LOGOUT_ADDRESS, { headers: { origin: BASE_URL } })).status()).toBe(
			200
		);
	} finally {
		await server.dispose();
	}
	// The page still holds its cookies and its code; only the server forgot the session.
	const [start] = await Promise.all([nextSignInStart(page), voices.click()]);

	expect(start.status).toBe(303);
	expect(start.requested.search).toBe(`?next=${encodeURIComponent('/settings/voices')}`);
	await expect.poll(() => leftTheApp(page)).toBe(true);
	await expect.poll(() => guard.forgivenIssuerNavigations).toEqual([start.location.href]);
	guard.assertClean();
});
