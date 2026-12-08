<script lang="ts">
	import { goto } from '$app/navigation';
	import { page } from '$app/state';
	import { refetchAsset } from '#lib/api/fetch.ts';
	import Icon from '#lib/components/Icon.svelte';
	import { pageText } from '#lib/utils/page-words.ts';
	import { offline, whenBackOnline } from '#lib/stores/connectivity.ts';

	const LOAD_FAILED_STATUS = 500;
	const NOT_FOUND_STATUS = 404;

	// The router's own message is English; the page names the failure in its language.
	const failureWords = $derived(
		pageText(page.status === NOT_FOUND_STATUS ? 'routeError.notFound' : 'routeError.failed')
	);

	// A page chunk that fails to load is a 500 to the router; offline it is the lost network.
	const waitsForNetwork = $derived(page.status === LOAD_FAILED_STATUS && $offline);

	// The router keeps the failed status until the retry's chunk has loaded.
	let retrying = $state(false);
	let retryAttempts = 0;

	// WebKit keeps the failed fetch of a preloaded chunk as that address's answer, so the
	// router's import of the route keeps failing after the network is back until the chunk
	// has been fetched again.
	async function fetchPreloadedChunksAgain(): Promise<void> {
		const preloads = document.querySelectorAll<HTMLLinkElement>('link[rel="modulepreload"]');
		await Promise.allSettled([...preloads].map((preload) => refetchAsset(preload.href)));
	}

	function reopenAddress(): Promise<void> {
		// eslint-disable-next-line svelte/no-navigation-without-resolve -- re-runs the failed navigation to the address kit already resolved
		return goto(page.url.href, { replace: true, refreshAll: true });
	}

	// The retry comes first; only when it ends on a failed load while the browser is online are the
	// chunks fetched again and the address opened once more, never a third time.
	async function retryOnce(thisAttempt: number): Promise<void> {
		await reopenAddress();
		if (thisAttempt !== retryAttempts || page.status !== LOAD_FAILED_STATUS) return;
		await fetchPreloadedChunksAgain();
		if (thisAttempt === retryAttempts) await reopenAddress();
	}

	$effect(() => {
		if (!waitsForNetwork) return;
		return whenBackOnline(() => {
			const thisAttempt = ++retryAttempts;
			retrying = true;
			void retryOnce(thisAttempt).finally(() => {
				// A newer retry supersedes this one: kit resolves the superseded goto early.
				if (thisAttempt === retryAttempts) retrying = false;
			});
		});
	});
</script>

<section class="route-error" role="alert">
	{#if waitsForNetwork || retrying}
		<Icon name="cloud-off" size={32} class="route-error-glyph" />
		<p class="route-error-words">{pageText('routeError.offline')}</p>
	{:else}
		<h1 class="route-error-status">{page.status}</h1>
		<p class="route-error-words">{failureWords}</p>
	{/if}
</section>

<style>
	.route-error {
		display: flex;
		flex-direction: column;
		align-items: center;
		gap: 10px;
		padding: 48px 16px;
		text-align: center;
		color: var(--text);
	}

	.route-error :global(.route-error-glyph) {
		color: var(--text-muted);
	}

	.route-error-status {
		margin: 0;
		font-family: var(--font-display);
		font-weight: 400;
		letter-spacing: 1px;
	}

	.route-error-words {
		margin: 0;
		max-width: 32ch;
		color: var(--text-light);
	}
</style>
