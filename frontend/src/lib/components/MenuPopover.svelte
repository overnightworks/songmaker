<script lang="ts">
	import { tick, untrack, type Snippet } from 'svelte';
	import { COMPACT_LAYOUT_MAX_PX } from '#lib/constants/media.ts';
	import { historyLayerState } from '#lib/stores/layers.ts';
	import {
		focusableElements,
		focusFirstIn,
		handleFocusTrapKeydown
	} from '#lib/utils/focus-trap.ts';

	interface Props {
		/** The history layer Back closes, unique per menu. */
		layer: string;
		/** Names both the trigger and the open menu. */
		label: string;
		closeLabel: string;
		/** Shows the trigger pressed while the menu is closed, e.g. while a choice it made is still open. */
		pressed?: boolean;
		/** Draws the trigger as a small face inside its full-size touch target, for a trigger that shares a row with other controls. */
		hitboxFace?: boolean;
		/** Runs whenever the menu has closed, so a host can return to its first rows. */
		onclose?: () => void;
		trigger: Snippet;
		children: Snippet;
	}

	let {
		layer,
		label,
		closeLabel,
		pressed = false,
		hitboxFace = false,
		onclose,
		trigger,
		children
	}: Props = $props();

	const VIEWPORT_MARGIN_PX = 8;
	const TRIGGER_GAP_PX = 8;

	const shown = historyLayerState(
		untrack(() => layer),
		false
	);
	let triggerButton: HTMLButtonElement | undefined = $state();
	let panel: HTMLDivElement | undefined = $state();
	let left = $state(0);
	let top = $state(0);
	let wasOpen = false;
	let focusTriggerOnClose = true;

	$effect(() => {
		const isOpen = $shown;
		if (wasOpen && !isOpen) {
			onclose?.();
			if (focusTriggerOnClose) focusTrigger();
		}
		focusTriggerOnClose = true;
		wasOpen = isOpen;
	});

	function withinViewport(start: number, size: number, viewport: number): number {
		const last = viewport - VIEWPORT_MARGIN_PX - size;
		return Math.max(VIEWPORT_MARGIN_PX, Math.min(start, last));
	}

	// A phone's popover stands at the screen edge nearest its trigger, the way
	// the frozen frames draw it; a wider window keeps it under the trigger's
	// own right edge.
	function horizontalStart(anchor: DOMRect, width: number): number {
		const viewport = window.innerWidth;
		const underTrigger = withinViewport(anchor.right - width, width, viewport);
		if (viewport > COMPACT_LAYOUT_MAX_PX) return underTrigger;
		const triggerCentre = anchor.left + anchor.width / 2;
		return triggerCentre < viewport / 2
			? VIEWPORT_MARGIN_PX
			: withinViewport(viewport - VIEWPORT_MARGIN_PX - width, width, viewport);
	}

	function placeBelowOrAboveTrigger(): void {
		if (!triggerButton || !panel) return;
		const anchor = triggerButton.getBoundingClientRect();
		const size = panel.getBoundingClientRect();
		const below = anchor.bottom + TRIGGER_GAP_PX;
		const above = anchor.top - TRIGGER_GAP_PX - size.height;
		const fitsBelow = below + size.height <= window.innerHeight - VIEWPORT_MARGIN_PX;
		const fitsAbove = above >= VIEWPORT_MARGIN_PX;
		left = horizontalStart(anchor, size.width);
		top = fitsBelow || !fitsAbove ? withinViewport(below, size.height, window.innerHeight) : above;
	}

	async function openMenu(): Promise<void> {
		$shown = true;
		await tick();
		placeBelowOrAboveTrigger();
		if (panel) focusFirstIn(panel);
	}

	export function focusTrigger(): void {
		queueMicrotask(() => triggerButton?.focus());
	}

	export function open(): void {
		if (!$shown) void openMenu();
	}

	export function close(restoreFocus = true): void {
		if (!$shown) return;
		focusTriggerOnClose = restoreFocus;
		$shown = false;
	}

	function toggle(): void {
		if ($shown) close();
		else void openMenu();
	}

	const BUTTON_LIKE_INPUT_TYPES = new Set([
		'button',
		'submit',
		'reset',
		'checkbox',
		'radio',
		'image',
		'file',
		'color',
		'range'
	]);

	function isTextEntry(target: EventTarget | null): boolean {
		if (!(target instanceof HTMLElement)) return false;
		if (target instanceof HTMLInputElement) return !BUTTON_LIKE_INPUT_TYPES.has(target.type);
		return (
			target instanceof HTMLTextAreaElement ||
			target instanceof HTMLSelectElement ||
			target.isContentEditable
		);
	}

	function moveFocusWithArrow(menu: HTMLElement, event: KeyboardEvent): void {
		const items = focusableElements(menu);
		if (items.length === 0) return;
		event.preventDefault();
		const step = event.key === 'ArrowDown' ? 1 : -1;
		const current = items.indexOf(document.activeElement as HTMLElement);
		const next = current === -1 ? (step === 1 ? 0 : items.length - 1) : current + step;
		items[(next + items.length) % items.length].focus();
	}

	function onWindowKeydown(event: KeyboardEvent): void {
		if (!$shown || !panel) return;
		const isArrow = event.key === 'ArrowDown' || event.key === 'ArrowUp';
		if (isArrow && !event.defaultPrevented && !isTextEntry(event.target)) {
			moveFocusWithArrow(panel, event);
			return;
		}
		handleFocusTrapKeydown(panel, event);
	}

	function onWindowResize(): void {
		if ($shown) placeBelowOrAboveTrigger();
	}
</script>

<svelte:window onkeydown={onWindowKeydown} onresize={onWindowResize} />

<button
	bind:this={triggerButton}
	class="menu-trigger"
	data-hitbox="frequent"
	data-hitbox-face={hitboxFace ? '' : undefined}
	aria-haspopup="dialog"
	aria-expanded={$shown}
	class:pressed
	aria-label={label}
	onclick={toggle}
>
	{@render trigger()}
</button>
{#if $shown}
	<div class="menu-backdrop-layer">
		<button class="menu-backdrop" tabindex="-1" onclick={() => close()} aria-label={closeLabel}
		></button>
	</div>
	<div
		bind:this={panel}
		class="menu-panel"
		role="dialog"
		aria-modal="true"
		aria-label={label}
		tabindex="-1"
		style:left="{left}px"
		style:top="{top}px"
	>
		{@render children()}
	</div>
{/if}

<style>
	.menu-trigger {
		display: inline-flex;
		align-items: center;
		justify-content: center;
		background: none;
		border: 1px solid var(--border);
		border-radius: var(--btn-radius-sm);
		color: var(--text-muted);
		padding: 0.4rem;
	}

	.menu-trigger:hover {
		border-color: var(--accent);
		color: var(--accent);
	}

	.menu-trigger[aria-expanded='true'],
	.menu-trigger.pressed {
		border-color: var(--accent);
		background: color-mix(in srgb, var(--accent) 12%, transparent);
		color: var(--accent);
	}

	.menu-trigger[data-hitbox-face] {
		padding: 0;
	}

	.menu-trigger[data-hitbox-face][aria-expanded='true'],
	.menu-trigger[data-hitbox-face].pressed {
		background: none;
	}

	.menu-trigger[data-hitbox-face][aria-expanded='true']::before,
	.menu-trigger[data-hitbox-face].pressed::before {
		border-color: var(--accent);
		background: color-mix(in srgb, var(--accent) 12%, transparent);
	}

	.menu-backdrop-layer {
		position: fixed;
		inset: 0;
		z-index: 300;
	}

	.menu-backdrop {
		position: absolute;
		inset: 0;
		width: 100%;
		border: 0;
		background: none;
		cursor: default;
	}

	.menu-panel {
		position: fixed;
		display: flex;
		flex-direction: column;
		gap: 2px;
		width: 238px;
		max-width: calc(100vw - 16px);
		max-height: calc(100dvh - 16px);
		overflow-y: auto;
		padding: 0.5rem;
		background: var(--header-bg);
		border: 1px solid var(--border);
		border-radius: var(--card-radius);
		z-index: 301;
	}

	.menu-panel :global(.menu-heading) {
		margin: 0 0 0.25rem;
		padding: 0.3rem 0.6rem 0.5rem;
		font-family: var(--font-display);
		font-size: 0.7rem;
		letter-spacing: 0.5px;
		text-transform: uppercase;
		color: var(--text-subtle);
		border-bottom: 1px solid var(--border);
		overflow-wrap: anywhere;
	}

	.menu-panel :global(.menu-item) {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		min-height: var(--hitbox-frequent);
		padding: 0.5rem 0.6rem;
		border-radius: var(--btn-radius-sm);
		font-size: 0.87rem;
		color: var(--text);
		background: none;
		border: none;
		text-align: left;
		cursor: pointer;
	}

	.menu-panel :global(.menu-item-hint) {
		margin-left: auto;
		font-size: 0.75rem;
		color: var(--text-subtle);
	}

	.menu-panel :global(.menu-item[aria-pressed='true']),
	.menu-panel :global(.menu-item[aria-pressed='true'] .menu-item-hint) {
		color: var(--accent);
	}

	.menu-panel :global(.menu-item:hover:not(:disabled)) {
		background: var(--surface-hover);
	}

	.menu-panel :global(.menu-item:disabled) {
		opacity: 0.5;
		cursor: default;
	}

	/* The row opens a list in this same popover. */
	.menu-panel :global(.menu-item.opens-list::after) {
		content: '›';
		margin-left: auto;
		color: var(--text-subtle);
	}

	/* The list and rows of a picker that replaces the menu's rows. */
	.menu-panel :global(.menu-picker-list) {
		display: flex;
		flex-direction: column;
		gap: 2px;
		margin: 0;
		padding: 0;
		list-style: none;
		max-height: 268px;
		overflow-y: auto;
	}

	.menu-panel :global(.menu-picker-row) {
		display: flex;
		align-items: center;
		gap: 10px;
		width: 100%;
		min-height: var(--hitbox-frequent);
		padding: 0 0.6rem;
		border: none;
		border-radius: var(--btn-radius-sm);
		background: none;
		font: inherit;
		font-size: var(--label-font-size);
		color: var(--text);
		text-align: left;
	}

	.menu-panel :global(button.menu-picker-row) {
		cursor: pointer;
	}

	.menu-panel :global(button.menu-picker-row:hover:not(:disabled)) {
		background: var(--surface-hover);
	}

	.menu-panel :global(.menu-item.destructive) {
		color: var(--fail);
	}
</style>
