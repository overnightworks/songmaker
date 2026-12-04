import { createRawSnippet, mount, tick, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { describeBackClosesOverlay } from '#lib/test-utils/library-history.ts';
import MenuPopover from './MenuPopover.svelte';

const PANEL_WIDTH = 220;
const PANEL_HEIGHT = 300;
const TRIGGER_SIZE = 34;

let mounted: ReturnType<typeof mount> | undefined;

afterEach(async () => {
	if (mounted) await unmount(mounted);
	mounted = undefined;
	vi.restoreAllMocks();
	document.body.replaceChildren();
});

interface Viewport {
	width: number;
	height: number;
}

interface Placement {
	left: number;
	top: number;
}

function setViewport({ width, height }: Viewport): void {
	Object.defineProperty(window, 'innerWidth', { configurable: true, value: width });
	Object.defineProperty(window, 'innerHeight', { configurable: true, value: height });
}

function layOut(trigger: Placement, panelHeight = PANEL_HEIGHT): void {
	vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (
		this: HTMLElement
	) {
		if (this.classList.contains('menu-trigger'))
			return new DOMRect(trigger.left, trigger.top, TRIGGER_SIZE, TRIGGER_SIZE);
		if (this.classList.contains('menu-panel')) return new DOMRect(0, 0, PANEL_WIDTH, panelHeight);
		return new DOMRect();
	});
}

const ONE_ITEM = '<button>Rename</button>';
const TWO_ITEMS = '<div><button>Rename</button><button>Delete</button></div>';

const THREE_ITEMS =
	'<div><button>Rename</button><button>Share</button><button>Delete</button></div>';

async function renderClosed(items = ONE_ITEM, hitboxFace = false): Promise<HTMLElement> {
	const target = document.createElement('div');
	document.body.append(target);
	mounted = mount(MenuPopover, {
		target,
		props: {
			layer: 'test-menu',
			label: 'More',
			closeLabel: 'Close menu',
			hitboxFace,
			trigger: createRawSnippet(() => ({ render: () => '<span>⋯</span>' })),
			children: createRawSnippet(() => ({ render: () => items }))
		}
	});
	await tick();
	return target;
}

function triggerOf(target: ParentNode): HTMLButtonElement {
	const trigger = target.querySelector<HTMLButtonElement>('.menu-trigger');
	if (!trigger) throw new Error('Expected the popover trigger');
	return trigger;
}

async function openIn(target: HTMLElement): Promise<HTMLElement> {
	triggerOf(target).click();
	await tick();
	await tick();
	const panel = target.querySelector<HTMLElement>('.menu-panel');
	if (!panel) throw new Error('Expected the popover panel to open');
	return panel;
}

async function openPopover(items = ONE_ITEM): Promise<HTMLElement> {
	return openIn(await renderClosed(items));
}

function pressOnWindow(key: string, shiftKey = false): void {
	window.dispatchEvent(new KeyboardEvent('keydown', { key, shiftKey, bubbles: true }));
}

async function focusReturned(): Promise<void> {
	await Promise.resolve();
	await tick();
}

function placementOf(panel: HTMLElement): Placement {
	return { left: parseFloat(panel.style.left), top: parseFloat(panel.style.top) };
}

describe('MenuPopover placement', () => {
	it.each([
		{
			case: 'under a trigger at the left edge of a phone, pulled 8 px inside instead of past the edge',
			viewport: { width: 390, height: 844 },
			trigger: { left: 16, top: 120 },
			expected: { left: 8, top: 162 }
		},
		{
			case: 'right-aligned to a trigger with room on the left',
			viewport: { width: 1280, height: 800 },
			trigger: { left: 900, top: 120 },
			expected: { left: 900 + TRIGGER_SIZE - PANEL_WIDTH, top: 162 }
		},
		{
			case: 'pulled 8 px inside the right edge when the trigger sits past it',
			viewport: { width: 390, height: 844 },
			trigger: { left: 380, top: 120 },
			expected: { left: 390 - 8 - PANEL_WIDTH, top: 162 }
		},
		{
			case: 'at the right screen edge, 8 px inside, under a trigger at the right of a phone',
			viewport: { width: 390, height: 844 },
			trigger: { left: 390 - 12 - TRIGGER_SIZE, top: 120 },
			expected: { left: 390 - 8 - PANEL_WIDTH, top: 162 }
		},
		{
			case: 'above the trigger when there is no room below',
			viewport: { width: 1280, height: 800 },
			trigger: { left: 900, top: 700 },
			expected: { left: 900 + TRIGGER_SIZE - PANEL_WIDTH, top: 700 - 8 - PANEL_HEIGHT }
		},
		{
			case: 'pulled 8 px inside the bottom edge when neither below nor above fits',
			viewport: { width: 390, height: 400 },
			trigger: { left: 16, top: 200 },
			expected: { left: 8, top: 400 - 8 - PANEL_HEIGHT }
		}
	])('opens $case', async ({ viewport, trigger, expected }) => {
		setViewport(viewport);
		layOut(trigger);

		const panel = await openPopover();

		expect(placementOf(panel)).toEqual(expected);
	});

	it('keeps a panel taller than the viewport 8 px inside the top edge', async () => {
		setViewport({ width: 390, height: 200 });
		layOut({ left: 16, top: 80 }, 500);

		const panel = await openPopover();

		expect(placementOf(panel).top).toBe(8);
	});

	it('places itself again when the viewport changes while open', async () => {
		setViewport({ width: 1280, height: 800 });
		layOut({ left: 900, top: 120 });
		const panel = await openPopover();

		setViewport({ width: 390, height: 844 });
		layOut({ left: 16, top: 120 });
		window.dispatchEvent(new Event('resize'));
		await tick();

		expect(placementOf(panel)).toEqual({ left: 8, top: 162 });
	});
});

describe('MenuPopover reopening', () => {
	it.each([
		{
			case: 'under a trigger high in a laptop window',
			viewport: { width: 1280, height: 800 },
			trigger: { left: 900, top: 120 }
		},
		{
			case: 'above a trigger at the bottom edge of a laptop window',
			viewport: { width: 1280, height: 800 },
			trigger: { left: 900, top: 760 }
		},
		{
			case: 'against the right edge of a phone',
			viewport: { width: 390, height: 844 },
			trigger: { left: 390 - 12 - TRIGGER_SIZE, top: 800 }
		}
	])('915_C3: opens $case in the same place every time', async ({ viewport, trigger }) => {
		setViewport(viewport);
		layOut(trigger);
		const target = await renderClosed();
		const firstOpen = placementOf(await openIn(target));

		triggerOf(target).click();
		await tick();
		expect(target.querySelector('.menu-panel')).toBeNull();
		const secondOpen = placementOf(await openIn(target));

		expect(secondOpen).toEqual(firstOpen);
	});
});

describe('MenuPopover trigger face', () => {
	it.each([true, false])(
		'915_C3: keeps the touch target and draws a small face only when asked (hitboxFace: %s)',
		async (hitboxFace) => {
			const target = await renderClosed(ONE_ITEM, hitboxFace);

			expect(triggerOf(target).getAttribute('data-hitbox')).toBe('frequent');
			expect(triggerOf(target).hasAttribute('data-hitbox-face')).toBe(hitboxFace);
		}
	);
});

describe('MenuPopover keyboard', () => {
	it('shows pressed while open and moves focus to its first item', async () => {
		const panel = await openPopover(TWO_ITEMS);

		expect(triggerOf(document).getAttribute('aria-expanded')).toBe('true');
		expect(document.activeElement?.textContent).toBe('Rename');
		expect(panel.contains(document.activeElement)).toBe(true);
	});

	it.each([
		{ case: 'Tab on the last item wraps to the first', from: 'Delete', shift: false, to: 'Rename' },
		{
			case: 'Shift+Tab on the first item wraps to the last',
			from: 'Rename',
			shift: true,
			to: 'Delete'
		}
	])('keeps focus inside: $case', async ({ from, shift, to }) => {
		const panel = await openPopover(TWO_ITEMS);
		[...panel.querySelectorAll('button')].find((item) => item.textContent === from)?.focus();

		pressOnWindow('Tab', shift);

		expect(document.activeElement?.textContent).toBe(to);
	});

	const ITEMS_WITH_DISABLED =
		'<div><button>Rename</button><button disabled>Share</button><button>Delete</button></div>';

	it.each([
		{
			case: 'ArrowDown moves to the next item',
			items: THREE_ITEMS,
			key: 'ArrowDown',
			from: 'Rename',
			to: 'Share'
		},
		{
			case: 'ArrowUp moves to the previous item',
			items: THREE_ITEMS,
			key: 'ArrowUp',
			from: 'Share',
			to: 'Rename'
		},
		{
			case: 'ArrowDown on the last item wraps to the first',
			items: THREE_ITEMS,
			key: 'ArrowDown',
			from: 'Delete',
			to: 'Rename'
		},
		{
			case: 'ArrowUp on the first item wraps to the last',
			items: THREE_ITEMS,
			key: 'ArrowUp',
			from: 'Rename',
			to: 'Delete'
		},
		{
			case: 'ArrowDown skips a disabled item',
			items: ITEMS_WITH_DISABLED,
			key: 'ArrowDown',
			from: 'Rename',
			to: 'Delete'
		},
		{
			case: 'ArrowUp skips a disabled item',
			items: ITEMS_WITH_DISABLED,
			key: 'ArrowUp',
			from: 'Delete',
			to: 'Rename'
		},
		{
			case: 'ArrowDown from the panel itself goes to the first item',
			items: THREE_ITEMS,
			key: 'ArrowDown',
			from: null,
			to: 'Rename'
		},
		{
			case: 'ArrowUp from the panel itself goes to the last item',
			items: THREE_ITEMS,
			key: 'ArrowUp',
			from: null,
			to: 'Delete'
		}
	])('arrow keys move focus between items: $case', async ({ items, key, from, to }) => {
		const panel = await openPopover(items);
		if (from === null) panel.focus();
		else [...panel.querySelectorAll('button')].find((item) => item.textContent === from)?.focus();

		pressOnWindow(key);

		expect(document.activeElement?.textContent).toBe(to);
	});

	it('arrow keys leave a panel without items alone', async () => {
		await openPopover('<p>Nothing to choose</p>');
		const event = new KeyboardEvent('keydown', {
			key: 'ArrowDown',
			bubbles: true,
			cancelable: true
		});

		window.dispatchEvent(event);

		expect(event.defaultPrevented).toBe(false);
	});

	it.each([
		{ case: 'a text input', control: '<input type="text" />', keepsKey: true },
		{ case: 'a textarea', control: '<textarea></textarea>', keepsKey: true },
		{
			case: 'a select',
			control: '<select><option>One</option><option>Two</option></select>',
			keepsKey: true
		},
		{ case: 'a radio', control: '<input type="radio" name="g" />', keepsKey: true },
		{ case: 'a range', control: '<input type="range" />', keepsKey: true },
		{ case: 'a checkbox', control: '<input type="checkbox" />', keepsKey: false },
		{ case: 'a button input', control: '<input type="button" value="Go" />', keepsKey: false },
		{ case: 'a submit input', control: '<input type="submit" value="Go" />', keepsKey: false },
		{ case: 'a reset input', control: '<input type="reset" value="Go" />', keepsKey: false }
	])(
		'ArrowDown on $case keeps its key only when the control moves its own value',
		async ({ control, keepsKey }) => {
			const panel = await openPopover(`<div><button>Rename</button>${control}</div>`);
			const field = panel.querySelector<HTMLElement>('input, textarea, select');
			field?.focus();
			const event = new KeyboardEvent('keydown', {
				key: 'ArrowDown',
				bubbles: true,
				cancelable: true
			});

			field?.dispatchEvent(event);

			expect(event.defaultPrevented).toBe(!keepsKey);
			expect(document.activeElement === field).toBe(keepsKey);
		}
	);

	it('Escape closes it and hands focus back to its trigger', async () => {
		const target = await renderClosed();
		await openIn(target);

		pressOnWindow('Escape');
		await focusReturned();

		expect(target.querySelector('.menu-panel')).toBeNull();
		expect(triggerOf(target).getAttribute('aria-expanded')).toBe('false');
		expect(document.activeElement).toBe(triggerOf(target));
	});
});

describeBackClosesOverlay({
	name: 'the menu popover',
	render: () => renderClosed(),
	open: async (target) => {
		await openIn(target);
	},
	isShown: (target) => target.querySelector('.menu-panel') !== null,
	afterBack: () => expect(document.activeElement).toBe(triggerOf(document.body)),
	closeWays: [
		{ way: 'its trigger', close: (target) => triggerOf(target).click() },
		{
			way: 'a tap outside it',
			close: (target) => target.querySelector<HTMLButtonElement>('.menu-backdrop')?.click()
		},
		{ way: 'Escape', close: () => pressOnWindow('Escape') }
	]
});
