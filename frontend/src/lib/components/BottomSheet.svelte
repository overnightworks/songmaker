<script lang="ts">
	import type { Snippet } from 'svelte';
	import { holdDialogFocus } from '#lib/utils/focus-trap.ts';

	// The one sheet that slides up over Now Playing. Its owner holds the history
	// layer and traps the focus in `element`, since it knows which sheet is open.
	let {
		label,
		closeLabel,
		onclose,
		element = $bindable(),
		children
	}: {
		// The dialog's accessible name, and the backdrop's.
		label: string;
		closeLabel: string;
		onclose: () => void;
		element?: HTMLDivElement;
		children: Snippet;
	} = $props();
</script>

<button
	type="button"
	class="bottom-sheet-backdrop"
	tabindex="-1"
	aria-label={closeLabel}
	onclick={onclose}
></button>
<div
	bind:this={element}
	class="bottom-sheet"
	role="dialog"
	aria-modal="true"
	aria-label={label}
	tabindex="-1"
	{@attach holdDialogFocus}
>
	{@render children()}
</div>

<style>
	.bottom-sheet-backdrop {
		position: fixed;
		z-index: 1;
		inset: 0 0 var(--player-height);
		width: 100%;
		border: 0;
		background: color-mix(in srgb, #000 42%, transparent);
		cursor: default;
	}
	.bottom-sheet {
		position: fixed;
		z-index: 3;
		left: 0;
		right: 0;
		bottom: var(--player-height);
		max-height: min(70vh, 32rem);
		padding: 0.9rem 1rem calc(0.9rem + env(safe-area-inset-bottom, 0px));
		background: var(--header-bg);
		border-top: 1px solid var(--border);
		display: flex;
		flex-direction: column;
		gap: 0.7rem;
		min-height: 0;
	}
	/* The docked column is its own small screen: the sheet stays inside it. */
	:global(.now-playing.docked) .bottom-sheet-backdrop,
	:global(.now-playing.docked) .bottom-sheet {
		position: absolute;
		bottom: 0;
	}
</style>
