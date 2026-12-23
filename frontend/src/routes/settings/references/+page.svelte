<script lang="ts">
	import { onDestroy, onMount, tick } from 'svelte';
	import { page } from '$app/state';
	import { ApiError, describeFailure } from '#lib/api/fetch.ts';
	import {
		acknowledgeCountdown,
		deleteReference,
		keepReference,
		listReferences,
		unkeepReference,
		uploadReference
	} from '#lib/api/references.ts';
	import type {
		ReferenceListResponse,
		ReferenceListRowResponse,
		ReferenceUsageResponse
	} from '#lib/api/types.ts';
	import ConfirmDeleteDialog from '#lib/components/ConfirmDeleteDialog.svelte';
	import EmptyState from '#lib/components/EmptyState.svelte';
	import Icon from '#lib/components/Icon.svelte';
	import LoadFailure from '#lib/components/LoadFailure.svelte';
	import ReferenceRow from '#lib/components/ReferenceRow.svelte';
	import { REFERENCE_AUDIO_ACCEPT } from '#lib/constants/reference.ts';
	import { createReferencePreview } from '#lib/services/referencePreview.svelte.ts';
	import { reloadWhileUnreachable } from '#lib/stores/connectivity.ts';
	import { formatDecimal, formatPercent } from '#lib/utils/format.ts';
	import { pageText } from '#lib/utils/page-words.ts';

	const SKELETON_ROWS = 3;
	const PROGRESS_SEPARATOR = ' · ';
	const METER_FROM_SHARE = 0.8;
	const CONFLICT_STATUS = 409;
	const BYTES_PER_MB = 1_000_000;

	let references = $state<ReferenceListRowResponse[] | null>(null);
	let usage = $state<ReferenceUsageResponse | null>(null);
	const referenceReloads = reloadWhileUnreachable(() => void load());
	const loadFailure = referenceReloads.loadFailure;

	const highlightedId = $derived(page.url.searchParams.get('reference'));
	let now = $state(new Date());
	let listElement = $state<HTMLUListElement | null>(null);
	let countdownAcknowledged = false;

	// The post starts the deletion clock, so it follows a render that shows a countdown, read from
	// the list on screen: a page already left posts nothing. A failed post changes nothing
	// visible: the clock has not started, which only moves the dates later, and the next page
	// load posts again.
	async function acknowledgeShownCountdown(epoch: string | null) {
		if (countdownAcknowledged || epoch === null) return;
		countdownAcknowledged = true;
		await tick();
		if (!listElement?.querySelector('.exp')) {
			countdownAcknowledged = false;
			return;
		}
		await acknowledgeCountdown(epoch).catch(() => undefined);
	}

	async function load() {
		let answer: ReferenceListResponse;
		try {
			answer = await listReferences();
		} catch (e) {
			referenceReloads.nameLoadFailure(e, pageText('referencesPage.loadFailed'));
			return;
		}
		now = new Date();
		references = answer.references;
		usage = answer.usage;
		referenceReloads.stop();
		void acknowledgeShownCountdown(answer.countdown_epoch);
	}

	const megabytes = (bytes: number) => Math.floor(bytes / BYTES_PER_MB);
	const filesGaps = (used: ReferenceUsageResponse) => ({ files: formatDecimal(used.files, 0) });
	const sizeGaps = (used: ReferenceUsageResponse) => ({
		used: formatDecimal(megabytes(used.bytes), 0),
		limit: formatDecimal(megabytes(used.byte_limit), 0)
	});

	const storageShare = $derived(
		usage ? Math.max(usage.files / usage.file_limit, usage.bytes / usage.byte_limit) : 0
	);
	const meterShown = $derived(storageShare >= METER_FROM_SHARE);

	function storageFullReason(used: ReferenceUsageResponse): string | null {
		if (used.files >= used.file_limit) {
			return pageText('referencesPage.storageFullFiles', used.file_limit, filesGaps(used));
		}
		if (used.bytes >= used.byte_limit)
			return pageText('referencesPage.storageFullSize', sizeGaps(used));
		return null;
	}

	// A refusal holds no words: they come from the usage current when read.
	type UploadFailure = { kind: 'refused' } | { kind: 'failed'; words: string };

	let fileInput = $state<HTMLInputElement | null>(null);
	let uploading = $state<{ name: string; percent: number } | null>(null);
	let uploadFailure = $state<UploadFailure | null>(null);

	function uploadReason(used: ReferenceUsageResponse): string | null {
		if (uploadFailure?.kind === 'failed') return uploadFailure.words;
		const full = storageFullReason(used);
		if (full !== null) return full;
		return uploadFailure === null ? null : pageText('referencesPage.doesNotFit', sizeGaps(used));
	}

	async function failureOf(error: unknown): Promise<UploadFailure> {
		if (error instanceof ApiError && error.status === CONFLICT_STATUS) {
			await load();
			return { kind: 'refused' };
		}
		return {
			kind: 'failed',
			words: describeFailure(error, pageText('referencesPage.uploadFailed'))
		};
	}

	async function upload(file: File) {
		uploadFailure = null;
		uploading = { name: file.name, percent: 0 };
		try {
			await uploadReference(file, (fraction) => {
				uploading = { name: file.name, percent: Math.round(fraction * 100) };
			});
		} catch (error) {
			uploadFailure = await failureOf(error);
			return;
		} finally {
			uploading = null;
		}
		await load();
	}

	function fileChosen(event: Event & { currentTarget: HTMLInputElement }) {
		const input = event.currentTarget;
		const file = input.files?.[0];
		input.value = '';
		if (file) void upload(file);
	}

	let rowFault = $state<{ id: string; words: string } | null>(null);
	let pendingDelete = $state<ReferenceListRowResponse | null>(null);
	const preview = createReferencePreview((referenceId) => {
		rowFault = { id: referenceId, words: pageText('referencesPage.playFault') };
	});

	function toggle(referenceId: string) {
		if (preview.activeId !== referenceId) rowFault = null;
		preview.toggle(referenceId);
	}

	let openUsesId = $state<string | null>(null);

	async function confirmDelete(reference: ReferenceListRowResponse) {
		pendingDelete = null;
		rowFault = null;
		try {
			await deleteReference(reference.id);
		} catch (error) {
			if (error instanceof ApiError && error.status === CONFLICT_STATUS) {
				await load();
				rowFault = { id: reference.id, words: pageText('referencesPage.inUseFault') };
			} else {
				rowFault = {
					id: reference.id,
					words: describeFailure(error, pageText('referencesPage.deleteFailed'))
				};
			}
			return;
		}
		preview.releaseIfLoaded(reference.id);
		references = references?.filter((candidate) => candidate.id !== reference.id) ?? null;
		await load();
	}

	async function toggleKeep(reference: ReferenceListRowResponse) {
		rowFault = null;
		try {
			await (reference.is_kept ? unkeepReference(reference.id) : keepReference(reference.id));
		} catch (error) {
			const failed = pageText(
				reference.is_kept ? 'referencesPage.unkeepFailed' : 'referencesPage.keepFailed'
			);
			rowFault = { id: reference.id, words: describeFailure(error, failed) };
			return;
		}
		await load();
	}

	// The scroll happens once per named row, not on each reload of the list, so a later
	// reload does not pull the page back from where the musician moved on.
	let scrolledToId: string | null = null;

	$effect(() => {
		if (highlightedId === null || references === null || scrolledToId === highlightedId) return;
		scrolledToId = highlightedId;
		void tick().then(() =>
			document.getElementById(`reference-${highlightedId}`)?.scrollIntoView({ block: 'center' })
		);
	});

	function retry() {
		referenceReloads.stop();
		void load();
	}

	onMount(() => void load());
	onDestroy(() => {
		referenceReloads.dispose();
	});
</script>

<svelte:head>
	<title>{pageText('referencesPage.documentTitle', { app: pageText('app.name') })}</title>
</svelte:head>

<div class="page">
	<header class="page-head">
		<h1>{pageText('settingsSections.references')}</h1>
	</header>

	{#if usage}
		{@const reason = uploadReason(usage)}
		<div class="upload-area">
			<button
				type="button"
				class="upload-button"
				class:busy={uploading !== null}
				class:failed={uploading === null && reason !== null}
				style:--progress={uploading ? `${uploading.percent}%` : undefined}
				disabled={uploading !== null}
				onclick={() => fileInput?.click()}
			>
				{#if uploading}
					<span class="upload-name">
						{pageText('referencesPage.uploadingName', { name: uploading.name })}
					</span><span class="upload-percent">
						{PROGRESS_SEPARATOR}{formatPercent(uploading.percent / 100)}
					</span>
				{:else}
					<Icon name={reason !== null ? 'triangle-alert' : 'arrow-up'} size={16} />{pageText(
						'referencesPage.upload'
					)}
				{/if}
			</button>
			<input
				bind:this={fileInput}
				type="file"
				accept={REFERENCE_AUDIO_ACCEPT}
				hidden
				onchange={fileChosen}
			/>
			{#if uploading === null && reason !== null}
				<p class="upload-reason" role="alert">{reason}</p>
			{/if}
		</div>
	{/if}

	{#if usage && meterShown}
		<div class="quota">
			<div class="quota-figures">
				<span>
					{pageText('referencesPage.filesFigure', usage.file_limit, filesGaps(usage))}
				</span><span>{pageText('referencesPage.sizeFigure', sizeGaps(usage))}</span>
			</div>
			<div class="quota-bar" aria-hidden="true">
				<i style:width={`${Math.min(storageShare, 1) * 100}%`}></i>
			</div>
		</div>
	{/if}

	{#if $loadFailure}
		<LoadFailure
			message={pageText('referencesPage.loadFailed')}
			retryLabel={pageText('referencesPage.retry')}
			onretry={retry}
		/>
	{/if}

	{#if references === null}
		{#if !$loadFailure}
			<div class="skeleton" role="status">
				{#each { length: SKELETON_ROWS } as _, index (index)}
					<div class="skeleton-row">
						<span class="skeleton-bar skeleton-name"></span>
						<span class="skeleton-bar skeleton-meta"></span>
					</div>
				{/each}
				<p class="skeleton-caption">{pageText('referencesPage.loading')}</p>
			</div>
		{/if}
	{:else if references.length === 0}
		{#if !$loadFailure}
			<EmptyState icon="audio-lines" text={pageText('referencesPage.empty')} />
		{/if}
	{:else}
		<ul class="reference-list" bind:this={listElement}>
			{#each references as reference (reference.id)}
				{@const playing = preview.activeId === reference.id}
				<ReferenceRow
					{reference}
					{now}
					{playing}
					highlighted={highlightedId === reference.id}
					fault={rowFault?.id === reference.id ? rowFault.words : null}
					usesOpen={openUsesId === reference.id}
					ontoggle={() => toggle(reference.id)}
					onusestoggle={() => (openUsesId = openUsesId === reference.id ? null : reference.id)}
					onshowuses={() => (openUsesId = reference.id)}
					onkeeptoggle={() => void toggleKeep(reference)}
					ondelete={() => (pendingDelete = reference)}
				/>
			{/each}
		</ul>
	{/if}
</div>

{#if pendingDelete}
	{@const doomed = pendingDelete}
	<ConfirmDeleteDialog
		title={pageText('referencesPage.deleteTitle')}
		items={[pageText('referencesPage.deleteItem', { filename: doomed.filename })]}
		onconfirm={() => void confirmDelete(doomed)}
		oncancel={() => (pendingDelete = null)}
	/>
{/if}

<style>
	.page {
		display: grid;
		grid-template-columns: minmax(0, 1fr) auto;
		align-items: start;
		column-gap: 1rem;
	}

	.page > :global(*) {
		grid-column: 1 / -1;
	}

	.page > .page-head {
		grid-column: 1;
		grid-row: 1;
	}

	.page > .upload-area {
		grid-column: 2;
		grid-row: 1;
	}

	.page-head {
		margin-bottom: 1.5rem;
	}

	.upload-area {
		display: flex;
		flex-direction: column;
		align-items: flex-end;
		gap: 6px;
		max-width: 22rem;
	}

	.upload-button {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		gap: 8px;
		min-width: 0;
		max-width: 100%;
		height: 36px;
		padding: 0 18px;
		border: 1px solid var(--accent);
		border-radius: var(--btn-radius-sm);
		background: var(--accent);
		color: var(--on-accent);
		font-family: var(--font-display);
		font-size: 15px;
		letter-spacing: var(--btn-letter-spacing);
		text-transform: uppercase;
		white-space: nowrap;
	}

	.upload-button.busy {
		background:
			linear-gradient(
					90deg,
					var(--on-accent) 0 var(--progress),
					color-mix(in srgb, var(--on-accent) 30%, transparent) var(--progress) 100%
				)
				bottom / 100% 4px no-repeat,
			var(--accent);
		gap: 0;
		font-family: var(--font-body);
		font-size: 15px;
		letter-spacing: 0;
		text-transform: none;
		cursor: progress;
	}

	.upload-button.failed {
		background: transparent;
		border-color: var(--fail);
		color: var(--fail);
	}

	.upload-name {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
	}

	.upload-percent {
		flex: none;
	}

	.upload-reason {
		display: flex;
		gap: 6px;
		margin: 0;
		font-size: 13px;
		line-height: 1.35;
		color: var(--fail);
	}

	.quota {
		display: flex;
		flex-direction: column;
		gap: 6px;
		margin-bottom: 12px;
		padding: 10px 12px;
		border: 1px solid color-mix(in srgb, var(--score-ok) 50%, transparent);
		border-radius: var(--card-radius);
		background: var(--score-ok-bg);
	}

	.quota-figures {
		color: color-mix(in srgb, var(--score-ok) 80%, var(--text));
		display: flex;
		justify-content: space-between;
		gap: 10px;
		font-size: 13px;
		font-variant-numeric: tabular-nums;
	}

	.quota-bar {
		height: 4px;
		border-radius: var(--btn-radius-sm);
		background: color-mix(in srgb, var(--score-ok) 22%, transparent);
	}

	.quota-bar i {
		display: block;
		height: 100%;
		border-radius: var(--btn-radius-sm);
		background: var(--score-ok);
	}

	.skeleton {
		display: flex;
		flex-direction: column;
		gap: 0.6rem;
		padding: 0.9rem 0.6rem;
		border: 1px solid var(--border);
		border-radius: var(--card-radius);
		background: var(--surface);
	}

	.skeleton-row {
		display: flex;
		flex-direction: column;
		gap: 6px;
	}

	.skeleton-bar {
		height: 12px;
		border-radius: var(--btn-radius-sm);
		background: linear-gradient(
			110deg,
			var(--surface-hover) 20%,
			var(--border) 45%,
			var(--surface-hover) 70%
		);
		background-size: 220% 100%;
		animation: references-skeleton-shimmer 1.2s linear infinite;
	}

	.skeleton-name {
		width: 60%;
	}

	.skeleton-meta {
		width: 25%;
	}

	.skeleton-caption {
		margin: 0.4rem 0 0;
		text-align: center;
		font-size: var(--label-font-size);
		font-style: italic;
		color: var(--text-subtle);
	}

	@keyframes references-skeleton-shimmer {
		to {
			background-position: -220% 0;
		}
	}

	@media (prefers-reduced-motion: reduce) {
		.skeleton-bar {
			animation: none;
		}
	}

	.reference-list {
		list-style: none;
		margin: 0;
		padding: 0;
		border: 1px solid var(--border);
		border-radius: var(--card-radius);
		background: var(--surface);
		overflow: hidden;
	}

	.reference-list > :global(li + li) {
		border-top: 1px solid var(--border);
	}

	@media (max-width: 640px) {
		.page {
			display: flex;
			flex-direction: column;
			align-items: stretch;
			min-height: 100%;
			margin-inline: calc(-1 * var(--settings-content-padding));
			padding-inline: var(--settings-content-padding);
		}

		.page > .upload-area {
			order: 1;
			position: sticky;
			bottom: calc(-1 * var(--settings-content-padding));
			z-index: 1;
			align-items: stretch;
			max-width: none;
			margin: auto calc(-1 * var(--settings-content-padding))
				calc(-1 * var(--settings-content-padding));
			padding: 8px 12px;
			background: var(--header-bg);
			border-top: 1px solid var(--border);
		}

		.upload-button {
			width: 100%;
			height: 44px;
		}
	}
</style>
