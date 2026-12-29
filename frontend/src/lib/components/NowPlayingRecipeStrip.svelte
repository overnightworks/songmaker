<script lang="ts">
	import type { GenerationItem, SongItem } from '#lib/api/types.ts';
	import { buildTakeRecipe } from '#lib/utils/recipe-summary.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import Icon from './Icon.svelte';

	// The few settings a listener asks about, under the Scores of the full
	// desktop surface; the card holds the rest.
	const STRIP_ENTRY_IDS = ['model', 'inference_steps', 'seed', 'bpm', 'key_scale', 'reference'];

	let {
		generation,
		song,
		expanded,
		onallsettings
	}: {
		generation: GenerationItem;
		song: SongItem;
		expanded: boolean;
		onallsettings: () => void;
	} = $props();

	const entries = $derived(buildTakeRecipe(generation, song).flatMap((group) => group.entries));
	const cells = $derived(
		STRIP_ENTRY_IDS.flatMap((id) => entries.filter((entry) => entry.id === id))
	);
</script>

{#if entries.length > 0}
	<section class="recipe-strip" aria-label={pageText('takeRecipe.stripHeading')}>
		<div class="strip-head">
			<h4 class="heading">{pageText('takeRecipe.stripHeading')}</h4>
			<button
				type="button"
				class="all-settings"
				data-hitbox="text"
				aria-expanded={expanded}
				onclick={onallsettings}
			>
				{pageText('takeRecipe.allSettings')}
				<Icon name="chevron-right" size={14} />
			</button>
		</div>
		<dl class="cells">
			{#each cells as entry (entry.id)}
				<div class="cell">
					<dt>{entry.label}</dt>
					<dd>{entry.value}</dd>
				</div>
			{/each}
		</dl>
	</section>
{/if}

<style>
	.recipe-strip {
		flex-shrink: 0;
		display: flex;
		flex-direction: column;
		gap: 0.4rem;
		min-width: 0;
		padding-top: 0.7rem;
		border-top: 1px solid var(--border);
	}
	.strip-head {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.8rem;
	}
	.heading {
		margin: 0;
		font-family: var(--font-display);
		font-size: 11px;
		text-transform: uppercase;
		letter-spacing: 0.5px;
		color: var(--text-subtle);
	}
	.all-settings {
		display: inline-flex;
		align-items: center;
		gap: 0.2rem;
		border: none;
		background: none;
		padding: 0;
		font: inherit;
		font-size: var(--label-font-size);
		color: var(--accent);
		cursor: pointer;
	}
	.cells {
		display: flex;
		flex-wrap: wrap;
		gap: 0.4rem 1.4rem;
		margin: 0;
	}
	.cell {
		min-width: 0;
		font-size: 11px;
		color: var(--text-muted);
	}
	.cell dd {
		margin: 0;
		overflow-wrap: anywhere;
		font-family: var(--font-display);
		font-size: 15px;
		color: var(--text);
	}
</style>
