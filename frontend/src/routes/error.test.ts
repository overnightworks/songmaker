import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { browserReportsOnline } from '#lib/test-utils/network.ts';
import { resetConnectivityForTests } from '#lib/stores/connectivity.ts';

const { goto, page } = vi.hoisted(() => ({
	goto: vi.fn(),
	page: {} as { status: number; error: { message: string } | null; url: URL }
}));

vi.mock('$app/navigation', () => ({ goto }));
vi.mock('$app/state', () => ({ page }));

import { loadPageWords } from '#lib/utils/page-words.ts';
import { sourceLanguage } from '#lib/words/index.ts';
import { words } from '#lib/words/en.ts';
import { words as germanWords } from '#lib/words/de.ts';
import ErrorPage from './+error.svelte';

const OFFLINE_SENTENCE = words['routeError.offline'];
const ADDRESS = 'http://localhost/settings/references';

let mounted: ReturnType<typeof mount> | undefined;

function failNavigationWith(status: number, message: string): void {
	Object.assign(page, { status, error: { message }, url: new URL(ADDRESS) });
}

async function mountErrorPage(): Promise<HTMLElement> {
	const target = document.createElement('div');
	document.body.append(target);
	mounted = mount(ErrorPage, { target });
	await tick();
	return target;
}

function preloadChunk(href: string): void {
	const preload = document.createElement('link');
	preload.rel = 'modulepreload';
	preload.href = href;
	document.head.append(preload);
}

beforeEach(() => {
	goto.mockReset();
	goto.mockImplementation(async () => {
		page.status = 200;
	});
	vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response()));
});

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	document.body.replaceChildren();
	document.head.querySelectorAll('link[rel="modulepreload"]').forEach((link) => link.remove());
	resetConnectivityForTests();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
	await loadPageWords(sourceLanguage);
});

describe('route error page', () => {
	it('tells an offline failed load that the page opens by itself, without a status code', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');

		const target = await mountErrorPage();

		expect(target.textContent).toContain(OFFLINE_SENTENCE);
		expect(target.textContent).not.toContain('500');
		expect(target.textContent).not.toContain('Internal Error');
	});

	it('opens the same address once when the network returns', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		await mountErrorPage();

		browserReportsOnline(true);
		await tick();

		expect(goto).toHaveBeenCalledTimes(1);
		expect(goto).toHaveBeenCalledWith(ADDRESS, { replace: true, refreshAll: true });
	});

	it('keeps the offline state, not the status, while the retry is still loading', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		const target = await mountErrorPage();
		goto.mockReturnValue(new Promise(() => {}));

		browserReportsOnline(true);
		await tick();

		expect(target.textContent).not.toContain('500');
		expect(target.textContent).not.toContain('Internal Error');
	});

	it('fetches the preloaded chunks again between two openings when the retry ends on a failed load while online', async () => {
		preloadChunk('http://localhost/_app/immutable/nodes/19.js');
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		const target = await mountErrorPage();
		const order: string[] = [];
		goto.mockImplementation(async () => {
			order.push('goto');
			if (order.filter((step) => step === 'goto').length === 2) page.status = 200;
		});
		vi.mocked(fetch).mockImplementation(async (address) => {
			order.push(`fetch ${address}`);
			return new Response();
		});

		browserReportsOnline(true);
		await tick();
		await vi.waitFor(() => expect(order).toHaveLength(3));

		expect(order).toEqual(['goto', 'fetch http://localhost/_app/immutable/nodes/19.js', 'goto']);
		expect(target.textContent).not.toContain('500');
	});

	it('fetches nothing again when the retry opens the page', async () => {
		preloadChunk('http://localhost/_app/immutable/nodes/19.js');
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		await mountErrorPage();

		browserReportsOnline(true);
		await tick();
		await vi.waitFor(() => expect(goto).toHaveBeenCalledTimes(1));
		await new Promise((resolve) => setTimeout(resolve));

		expect(fetch).not.toHaveBeenCalled();
		expect(goto).toHaveBeenCalledTimes(1);
	});

	it('shows the plain status once the second opening also fails while the browser is online, and tries nothing more', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		const target = await mountErrorPage();
		goto.mockResolvedValue(undefined);

		browserReportsOnline(true);
		await tick();
		await vi.waitFor(() => expect(target.textContent).toContain('500'));
		await new Promise((resolve) => setTimeout(resolve));

		expect(target.textContent).not.toContain(OFFLINE_SENTENCE);
		expect(goto).toHaveBeenCalledTimes(2);
	});

	it('keeps the offline state while only an earlier, superseded retry has finished', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		const target = await mountErrorPage();
		const finishers: Array<() => void> = [];
		goto.mockImplementation(() => new Promise<void>((resolve) => finishers.push(resolve)));

		browserReportsOnline(true);
		await tick();
		browserReportsOnline(false);
		await tick();
		browserReportsOnline(true);
		await tick();
		finishers[0]();
		await new Promise((resolve) => setTimeout(resolve));
		await tick();

		expect(goto).toHaveBeenCalledTimes(2);
		expect(target.textContent).toContain(OFFLINE_SENTENCE);
		expect(target.textContent).not.toContain('500');
	});

	it('skips the second opening of a retry that a newer retry superseded while the chunks were fetched', async () => {
		preloadChunk('http://localhost/_app/immutable/nodes/19.js');
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		await mountErrorPage();
		let finishFetch: () => void = () => {};
		vi.mocked(fetch).mockImplementationOnce(
			() => new Promise<Response>((resolve) => (finishFetch = () => resolve(new Response())))
		);
		goto.mockImplementationOnce(async () => {});

		browserReportsOnline(true);
		await tick();
		await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
		browserReportsOnline(false);
		await tick();
		browserReportsOnline(true);
		await tick();
		await vi.waitFor(() => expect(goto).toHaveBeenCalledTimes(2));
		finishFetch();
		await new Promise((resolve) => setTimeout(resolve));

		expect(goto).toHaveBeenCalledTimes(2);
	});

	it('shows the status and message of a failure while online', async () => {
		failNavigationWith(500, 'Internal Error');

		const target = await mountErrorPage();

		expect(target.textContent).toContain('500');
		expect(target.textContent).toContain('Internal Error');
		expect(target.textContent).not.toContain(OFFLINE_SENTENCE);
	});

	it.each([
		[404, 'Not Found', germanWords['routeError.notFound']],
		[500, 'Internal Error', germanWords['routeError.failed']]
	])(
		'names a %i failure in the page language, not in the router message',
		async (status, routerMessage, germanSentence) => {
			await loadPageWords('de');
			failNavigationWith(status, routerMessage);

			const target = await mountErrorPage();

			expect(target.textContent).toContain(String(status));
			expect(target.textContent).toContain(germanSentence);
			expect(target.textContent).not.toContain(routerMessage);
		}
	);

	it('shows a 404 even while offline and never retries it', async () => {
		browserReportsOnline(false);
		failNavigationWith(404, 'Not Found');

		const target = await mountErrorPage();
		browserReportsOnline(true);
		await tick();

		expect(target.textContent).toContain('404');
		expect(target.textContent).toContain('Not Found');
		expect(goto).not.toHaveBeenCalled();
	});

	it('stops waiting for the network once it is closed', async () => {
		browserReportsOnline(false);
		failNavigationWith(500, 'Internal Error');
		await mountErrorPage();

		await unmount(mounted as ReturnType<typeof mount>);
		mounted = undefined;
		browserReportsOnline(true);
		await tick();

		expect(goto).not.toHaveBeenCalled();
	});
});
