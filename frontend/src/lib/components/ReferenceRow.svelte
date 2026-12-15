<script lang="ts">
	import type { ReferenceListRowResponse } from '#lib/api/types.ts';
	import Icon from '#lib/components/Icon.svelte';
	import ReferenceExpiry from '#lib/components/ReferenceExpiry.svelte';
	import ReferenceMenu from '#lib/components/ReferenceMenu.svelte';
	import ReferenceUses from '#lib/components/ReferenceUses.svelte';
	import { formatList, formatTime, localDayAndMonth } from '#lib/utils/format.ts';
	import { pageText } from '#lib/utils/page-words.ts';

	const NO_LENGTH = '—';
	const META_SEPARATOR = ' · ';
	const WORD_GAP = ' ';

	let {
		reference,
		now,
		playing,
		highlighted,
		fault,
		usesOpen,
		ontoggle,
		onusestoggle,
		onshowuses,
		onkeeptoggle,
		ondelete
	}: {
		reference: ReferenceListRowResponse;
		now: Date;
		playing: boolean;
		highlighted: boolean;
		fault: string | null;
		usesOpen: boolean;
		ontoggle: () => void;
		onusestoggle: () => void;
		onshowuses: () => void;
		onkeeptoggle: () => void;
		ondelete: () => void;
	} = $props();

	const playId = $derived(`reference-play-${reference.id}`);

	function lengthLabel(durationSec: number | null): string {
		return durationSec === null ? NO_LENGTH : formatTime(durationSec);
	}

	function metaLabel(): string {
		const uploaded = localDayAndMonth(new Date(reference.created_at), now);
		return `${lengthLabel(reference.duration_sec)}${META_SEPARATOR}${uploaded}`;
	}

	function usedLabel(): string {
		const uses = [
			...(reference.used_by_takes > 0
				? [pageText('referenceRow.takes', reference.used_by_takes)]
				: []),
			...(reference.used_by_versions > 0
				? [pageText('referenceRow.versions', reference.used_by_versions)]
				: [])
		];
		return pageText('referenceRow.usedIn', { uses: formatList(uses) });
	}
</script>

<li id={`reference-${reference.id}`} class="reference-row" class:playing class:highlighted>
	<label class="reference-hit" for={playId} aria-hidden="true"></label>
	<button
		type="button"
		id={playId}
		class="reference-play"
		aria-label={pageText(playing ? 'referenceRow.pause' : 'referenceRow.play', {
			filename: reference.filename
		})}
		onclick={ontoggle}
	>
		<Icon name={playing ? 'pause' : 'play'} size={16} />
	</button>
	<span class="reference-text">
		<label class="reference-name" for={playId} title={reference.filename}>
			{reference.filename}
		</label>
		<span class="reference-meta">
			<label class="reference-length" for={playId}>
				{metaLabel()}
			</label>{#if reference.deletes_at !== null}<label class="reference-expiry" for={playId}>
					{WORD_GAP}<ReferenceExpiry deletesAt={reference.deletes_at} {now} />
				</label>{/if}{#if reference.in_use}<button
					type="button"
					class="reference-used"
					aria-expanded={usesOpen}
					aria-controls={usesOpen ? `uses-${reference.id}` : undefined}
					onclick={onusestoggle}
				>
					{usedLabel()}
				</button>
			{/if}
		</span>
		{#if fault !== null}
			<label class="reference-meta reference-fault" for={playId} role="alert">{fault}</label>
		{/if}
	</span>
	<button
		type="button"
		class="reference-keep"
		class:kept={reference.is_kept}
		data-hitbox="frequent"
		aria-pressed={reference.is_kept}
		aria-label={pageText(reference.is_kept ? 'referenceRow.unkeep' : 'referenceRow.keep', {
			filename: reference.filename
		})}
		onclick={onkeeptoggle}
	>
		<Icon name={reference.is_kept ? 'heart-filled' : 'heart'} size={16} />
	</button>
	<span class="reference-menu">
		<ReferenceMenu
			filename={reference.filename}
			inUse={reference.in_use}
			usesCount={reference.used_by_takes + reference.used_by_versions}
			{onshowuses}
			{ondelete}
		/>
	</span>
	{#if usesOpen}
		<div class="reference-uses">
			<ReferenceUses id={`uses-${reference.id}`} referenceId={reference.id} />
		</div>
	{/if}
</li>

<style>
	.reference-row {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 12px;
		min-width: 0;
		min-height: 56px;
		padding: 6px 14px;
		position: relative;
		cursor: pointer;
	}

	/* The label spans the row, so a pointer anywhere on it presses the play button. */
	.reference-hit {
		position: absolute;
		inset: 0;
	}

	.reference-uses {
		position: relative;
		flex: 1 0 100%;
		margin: 0 -14px -6px;
		cursor: default;
	}

	.reference-row.playing,
	.reference-row.highlighted {
		background: var(--accent-wash);
	}

	.reference-row.highlighted {
		position: relative;
	}

	.reference-row.highlighted::before {
		content: '';
		position: absolute;
		inset-block: 0;
		inset-inline-start: 0;
		width: 0.2rem;
		background: var(--accent);
	}

	.reference-play {
		display: flex;
		align-items: center;
		justify-content: center;
		flex: none;
		position: relative;
		width: 32px;
		height: 32px;
		padding: 0;
		background: none;
		border: 1px solid var(--border);
		border-radius: 50%;
		color: var(--text);
		cursor: pointer;
	}

	.reference-row.playing .reference-play {
		border-color: var(--accent);
		color: var(--accent);
	}

	.reference-text {
		display: flex;
		flex-direction: column;
		gap: 2px;
		flex: 1;
		min-width: 0;
	}

	.reference-keep {
		display: flex;
		align-items: center;
		justify-content: center;
		flex: none;
		position: relative;
		padding: 0;
		background: none;
		border: none;
		color: var(--text-muted);
		cursor: pointer;
	}

	.reference-keep:hover,
	.reference-keep.kept {
		color: var(--accent);
	}

	.reference-menu {
		position: relative;
		display: flex;
		flex: none;
	}

	/* The labels sit above the overlay so their tooltips and text selection work; a click on them presses the play button. */
	.reference-name,
	.reference-length,
	.reference-expiry,
	.reference-fault {
		position: relative;
		cursor: pointer;
	}

	.reference-name {
		font-size: 15px;
		color: var(--text);
		white-space: nowrap;
		overflow: hidden;
		text-overflow: ellipsis;
	}

	/* The used fact carries its own leading dot in the margin before it, which the meta box clips when the fact wraps to a line of its own. */
	.reference-meta {
		display: flex;
		flex-wrap: wrap;
		overflow-x: clip;
		/* The padding keeps the focus ring of a button at the left edge inside the clip. */
		padding-inline-start: 4px;
		margin-inline-start: -4px;
		font-size: 12px;
		color: var(--text-muted);
		font-variant-numeric: tabular-nums;
	}

	.reference-length {
		margin-inline-end: 0.3em;
	}

	.reference-meta > :has(+ .reference-used) {
		margin-inline-end: 0.9em;
	}

	.reference-used::before {
		content: '·' / '';
		position: absolute;
		inset-inline-end: 100%;
		width: 0.9em;
		text-align: center;
		color: var(--text-muted);
		text-decoration: none;
	}

	.reference-used {
		position: relative;
		padding: 0;
		background: none;
		border: none;
		font: inherit;
		color: var(--accent);
		text-decoration: underline;
		text-underline-offset: 2px;
		cursor: pointer;
	}

	/* The text stays 12px in the meta line; the pointer target grows around it. */
	.reference-used::after {
		content: '';
		position: absolute;
		inset: calc((100% - var(--hitbox-frequent)) / 2) 0;
	}

	.reference-fault {
		display: block;
		color: var(--fail);
	}

	@media (max-width: 640px) {
		.reference-row {
			min-height: 64px;
		}

		.reference-play {
			width: 40px;
			height: 40px;
		}
	}
</style>
