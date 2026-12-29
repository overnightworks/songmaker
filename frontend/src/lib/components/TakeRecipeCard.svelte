<script lang="ts">
	import type { GenerationItem, SongItem } from '#lib/api/types.ts';
	import { takeVersion } from '#lib/constants/now-playing.ts';
	import { HITBOX_FREQUENT_PX } from '#lib/constants/hitbox.ts';
	import { appPageAddress, followAppPageLink } from '#lib/stores/navigation.ts';
	import { buildTakeRecipe } from '#lib/utils/recipe-summary.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import Icon from './Icon.svelte';

	// The one read-only account of a take's settings, wherever it opens: under an
	// editor take row, below Now Playing's strip or in its bottom sheet.
	let {
		generation,
		song,
		onclose
	}: {
		generation: GenerationItem;
		song: SongItem;
		onclose: () => void;
	} = $props();

	const heading = $derived.by((): string => {
		const openable = takeVersion(generation.version_id, generation.version_number);
		const take = String(generation.generation_number);
		return openable
			? pageText('takeRecipe.heading', { version: String(openable.versionNumber), take })
			: pageText('takeRecipe.importedHeading', { take });
	});
	const groups = $derived(buildTakeRecipe(generation, song));
</script>

<section class="recipe-card" aria-label={heading}>
	<header class="card-header">
		<h3 class="card-heading">{heading}</h3>
		<button
			type="button"
			class="card-close"
			style:min-width="{HITBOX_FREQUENT_PX}px"
			style:min-height="{HITBOX_FREQUENT_PX}px"
			onclick={onclose}
			aria-label={pageText('takeRecipe.close')}
		>
			<Icon name="x" size={16} />
		</button>
	</header>

	{#if groups.length === 0}
		<p class="recipe-empty">{pageText('takeRecipe.empty')}</p>
	{:else}
		<div class="recipe-groups">
			{#each groups as group (group.label)}
				<div class="recipe-group">
					<h4 class="recipe-group-label">{group.label}</h4>
					<dl class="recipe-list">
						{#each group.entries as entry (entry.id)}
							<div class="recipe-row">
								<dt>{entry.label}</dt>
								<dd>
									{#if entry.link}
										{@const link = entry.link}
										<!-- eslint-disable svelte/no-navigation-without-resolve -- appPageAddress resolves the route -->
										<a
											class="recipe-link"
											href={appPageAddress(link.route, link.query)}
											onclick={(event) => followAppPageLink(event, link.route, link.query)}
										>
											<span class="recipe-link-name">{entry.value}</span><Icon
												name="chevron-right"
												size={12}
												class="recipe-link-chevron"
											/>
										</a>
										<!-- eslint-enable svelte/no-navigation-without-resolve -->
									{:else}
										{entry.value}
									{/if}
								</dd>
							</div>
						{/each}
					</dl>
				</div>
			{/each}
		</div>
	{/if}
</section>

<style>
	.recipe-card {
		display: flex;
		flex-direction: column;
		gap: 0.6rem;
		min-width: 0;
		min-height: 0;
		overflow-y: auto;
		/* The top inset is the header's: rows would show through it while it sticks. */
		padding: 0 0.8rem 0.8rem;
		border: 1px solid var(--border);
		border-radius: var(--card-radius);
		background: var(--surface);
	}
	/* The sheet is the card's frame there. */
	:global(.bottom-sheet) .recipe-card {
		padding: 0;
		border: none;
		background: none;
	}
	.card-header {
		position: sticky;
		top: 0;
		padding-top: 0.4rem;
		background: var(--surface);
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.5rem;
	}
	:global(.bottom-sheet) .card-header {
		padding-top: 0;
		background: var(--header-bg);
	}
	.card-heading {
		margin: 0;
		min-width: 0;
		overflow-wrap: anywhere;
		font-family: var(--font-display);
		font-size: var(--label-font-size);
		letter-spacing: 0.08em;
		text-transform: uppercase;
		color: var(--text-muted);
	}
	.card-close {
		flex: none;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		border: none;
		background: none;
		color: var(--text-muted);
		cursor: pointer;
	}
	.card-close:hover {
		color: var(--text);
	}
	.recipe-empty {
		margin: 0;
		font-size: var(--label-font-size);
		color: var(--text-subtle);
	}
	.recipe-groups {
		display: grid;
		grid-template-columns: repeat(auto-fit, minmax(min(100%, 14rem), 1fr));
		align-items: start;
		gap: 0.8rem 1.6rem;
	}
	.recipe-group {
		min-width: 0;
	}
	.recipe-group-label {
		margin: 0 0 0.3rem;
		font-size: var(--label-font-size);
		text-transform: uppercase;
		letter-spacing: 0.4px;
		font-family: var(--font-display);
		color: var(--text-subtle);
	}
	.recipe-list {
		margin: 0;
		display: flex;
		flex-direction: column;
		gap: 0.2rem;
	}
	.recipe-row {
		display: flex;
		justify-content: space-between;
		gap: 0.6rem;
		font-size: var(--label-font-size);
		padding: 0.15rem 0;
		border-bottom: 1px solid var(--border);
	}
	.recipe-row:last-child {
		border-bottom: none;
	}
	.recipe-row dt {
		flex: none;
		max-width: 50%;
		color: var(--text-subtle);
	}
	.recipe-row dd {
		margin: 0;
		min-width: 0;
		overflow-wrap: anywhere;
		color: var(--text);
		font-family: var(--font-display);
		text-align: right;
	}
	.recipe-link {
		display: flex;
		align-items: center;
		justify-content: flex-end;
		gap: 2px;
		color: var(--accent);
		text-decoration: none;
	}
	.recipe-link :global(.recipe-link-chevron) {
		flex: none;
	}
</style>
