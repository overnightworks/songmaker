import { makeGeneration as gen, makePlaylist } from '#lib/test-utils/factories.ts';
import { mount, tick, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { HITBOX_COMPACT_PX, HITBOX_FREQUENT_PX } from '#lib/constants/hitbox.ts';
import { menuRow, menuRowLabels } from '#lib/test-utils/collection-menu.ts';
import { describeBackClosesOverlay, plannedHistoryIndex } from '#lib/test-utils/library-history.ts';
import { HITBOX_STYLE as hitboxCss } from '#lib/styles/hitbox.ts';
import { activeJobs } from '#lib/stores/jobs.ts';
import { playlistList, playlistLoad, resetPlaylistsForTests } from '#lib/stores/playlists.ts';
import TakeMenu from './TakeMenu.svelte';
import { words } from '#lib/words/en.ts';

function px(value: string): number {
	const resolved = value.startsWith('var(')
		? getComputedStyle(document.documentElement)
				.getPropertyValue(value.slice('var('.length, -1).trim())
				.trim()
		: value;
	return Number.parseFloat(resolved);
}

const mounted: Array<ReturnType<typeof mount>> = [];

beforeEach(() => {
	const sheet = document.createElement('style');
	sheet.dataset.hitboxStyles = 'true';
	sheet.textContent = hitboxCss;
	document.head.append(sheet);
});

afterEach(async () => {
	activeJobs.set([]);
	for (const component of mounted.splice(0)) await unmount(component);
	document.body.replaceChildren();
	vi.unstubAllGlobals();
	vi.restoreAllMocks();
	document.head.querySelectorAll('[data-hitbox-styles]').forEach((el) => el.remove());
	delete document.documentElement.dataset.pointer;
});

function defaultProps() {
	return {
		gen: gen({ version_id: 'ver-3', version_number: 3, generation_number: 2, seed: null }),
		onrecipe: vi.fn(),
		onopenversion: vi.fn(),
		ongotosong: vi.fn(),
		onrepaint: vi.fn(),
		oncover: vi.fn(),
		onuseseed: vi.fn(),
		onrescore: vi.fn(),
		onshare: vi.fn(async () => ({
			status: 'ok',
			share_url: 'https://example.com/share/gen/take',
			share_slug: 'take',
			songs_without_playable_take: []
		})),
		onunshare: vi.fn(async () => undefined),
		onaddto: vi.fn(),
		onrestore: vi.fn(),
		ondelete: vi.fn() as (() => void) | undefined
	};
}

async function mountMenu(overrides: Partial<ReturnType<typeof defaultProps>> = {}) {
	const target = document.createElement('div');
	document.body.append(target);
	const props = { ...defaultProps(), ...overrides };
	mounted.push(mount(TakeMenu, { target, props }));
	await tick();
	return { target, props };
}

function moreButtonIn(target: ParentNode): HTMLButtonElement {
	const trigger = target.querySelector<HTMLButtonElement>('.menu-trigger');
	if (!trigger) throw new Error('Expected the More trigger');
	return trigger;
}

async function render(overrides: Partial<ReturnType<typeof defaultProps>> = {}) {
	const rendered = await mountMenu(overrides);
	moreButtonIn(rendered.target).click();
	await tick();
	return rendered;
}

describe('TakeMenu', () => {
	it.each([
		{ case: 'its version and number', version: 3, heading: 'Take · v3 · 2' },
		{ case: 'its number alone when it has no version', version: null, heading: 'Take · 2' }
	])('915_C3: names the take by $case on the first row', async ({ version, heading }) => {
		const { target } = await render({
			gen: gen({ version_number: version, generation_number: 2 })
		});
		expect(target.querySelector('.menu-heading')?.textContent).toBe(heading);
	});

	it('names the take share page in the shared tooltip', async () => {
		const { target } = await render({ gen: gen({ is_shared: true, share_slug: 'take' }) });

		expect(menuRow(target, words['takeMenu.share']).title).toBe('Shared: /share/gen/take');
	});

	it('shows a shared take by a check and an unshared one by none, and a pending request by a turning ring', async () => {
		const unshared = await render();
		const unsharedRow = menuRow(unshared.target, words['takeMenu.share']);
		expect(unsharedRow.getAttribute('aria-pressed')).toBe('false');
		expect(unsharedRow.querySelector('.shared-check')).toBeNull();
		expect(unsharedRow.querySelector('.ring-turn')).toBeNull();

		const shared = await render({ gen: gen({ is_shared: true, share_slug: 'take' }) });
		const sharedRow = menuRow(shared.target, words['takeMenu.share']);
		expect(sharedRow.getAttribute('aria-pressed')).toBe('true');
		expect(sharedRow.querySelector('.shared-check')).not.toBeNull();
		expect(sharedRow.querySelector('.ring-turn')).toBeNull();

		const pending = await render({ onshare: vi.fn(() => new Promise<never>(() => undefined)) });
		const pendingRow = menuRow(pending.target, words['takeMenu.share']);
		pendingRow.click();
		await tick();
		expect(pendingRow.querySelector('.ring-turn')).not.toBeNull();
	});

	it.each([
		{ seed: null, rows: [] as string[] },
		{ seed: 4127730, rows: [words['takeMenu.useSeed']] }
	])(
		'915_C3: offers ordered actions with an icon each, Use seed after Cover only for a take with seed $seed, Delete last in red',
		async ({ seed, rows: seedRows }) => {
			const { target } = await render({
				gen: gen({ is_kept: true, is_shared: true, is_archived: false, seed })
			});
			expect(menuRowLabels(target)).toEqual([
				words['takeMenu.recipe'],
				words['takeMenu.openVersion'],
				words['takeMenu.repaint'],
				words['takeMenu.cover'],
				...seedRows,
				words['takeMenu.rescore'],
				words['takeMenu.addTo'],
				words['takeMenu.share'],
				words['takeMenu.delete']
			]);
			const rows = Array.from(target.querySelectorAll('.menu-item'));
			expect(rows.every((row) => row.querySelector('svg') !== null)).toBe(true);
			expect(rows.map((row) => row.classList.contains('destructive'))).toEqual([
				...rows.slice(0, -1).map(() => false),
				true
			]);
		}
	);

	it.each([
		{ shared: false, rows: [] as string[] },
		{ shared: true, rows: [words['takeMenu.share']] }
	])(
		'offers Restore in place of Add to… on an archived take, with Share only while shared is $shared',
		async ({ shared, rows: shareRows }) => {
			const { target } = await render({
				gen: gen({
					is_archived: true,
					is_shared: shared,
					share_slug: shared ? 'take' : null,
					seed: null
				})
			});
			expect(menuRowLabels(target)).toEqual([
				words['takeMenu.recipe'],
				words['takeMenu.openVersion'],
				words['takeMenu.repaint'],
				words['takeMenu.cover'],
				words['takeMenu.rescore'],
				words['takeMenu.restore'],
				...shareRows,
				words['takeMenu.delete']
			]);
		}
	);

	it.each([
		{
			case: 'a take with a version',
			version_id: 'ver-3',
			first: 'takeMenu.openVersion',
			runs: 'onopenversion',
			args: ['ver-3']
		},
		{
			case: 'an imported take',
			version_id: null,
			first: 'takeMenu.goToSong',
			runs: 'ongotosong',
			args: []
		}
	] as const)(
		'reads $first on its first row for $case and runs it',
		async ({ version_id, first, runs, args }) => {
			const { target, props } = await render({
				gen: gen({ version_id, version_number: version_id ? 3 : null })
			});
			expect(menuRowLabels(target)[1]).toBe(words[first]);

			menuRow(target, words[first]).click();
			await tick();

			expect(props[runs]).toHaveBeenCalledWith(...args);
		}
	);

	it.each([{ is_archived: false }, { is_archived: true }])(
		'puts Recipe first and runs it, archived $is_archived',
		async ({ is_archived }) => {
			const { target, props } = await render({ gen: gen({ is_archived }) });
			expect(menuRowLabels(target)[0]).toBe(words['takeMenu.recipe']);

			menuRow(target, words['takeMenu.recipe']).click();
			await tick();

			expect(props.onrecipe).toHaveBeenCalledOnce();
			expect(target.querySelector('.menu-item')).toBeNull();
		}
	);

	it("gives an archived take's Re-score and Restore rows a glyph each, not the same one", async () => {
		const { target } = await render({ gen: gen({ is_archived: true }) });
		const glyphOf = (label: string) =>
			menuRow(target, label).querySelector('svg')?.getAttribute('data-icon');

		expect(glyphOf(words['takeMenu.rescore'])).toBeTruthy();
		expect(glyphOf(words['takeMenu.restore'])).toBeTruthy();
		expect(glyphOf(words['takeMenu.restore'])).not.toBe(glyphOf(words['takeMenu.rescore']));
	});

	it('leaves Delete out of a menu whose owner cannot delete', async () => {
		const { target } = await render({ ondelete: undefined });

		expect(menuRowLabels(target)).not.toContain(words['takeMenu.delete']);
	});

	it('disables Re-score while the take re-scores', async () => {
		activeJobs.set([
			{
				job: {
					id: 'j1',
					type: 'score',
					status: 'running',
					progress: 0.2,
					error: null,
					error_type: null,
					started_at: null,
					completed_at: null
				},
				songId: 's1',
				genId: 'g1'
			}
		]);
		const { target, props } = await render({ gen: gen({ id: 'g1' }) });
		const row = menuRow(target, words['takeMenu.rescore']);

		row.click();
		await tick();

		expect(row.disabled).toBe(true);
		expect(props.onrescore).not.toHaveBeenCalled();
	});

	it('unshares a shared archived take from its Share row and stays open', async () => {
		const { target, props } = await render({
			gen: gen({ is_archived: true, is_shared: true, share_slug: 'take' })
		});

		menuRow(target, words['takeMenu.share']).click();
		await tick();

		expect(props.onunshare).toHaveBeenCalledOnce();
		expect(target.querySelector('.menu-panel')).not.toBeNull();
	});

	it('C4: shows the seed as the Use seed row hint', async () => {
		const { target } = await render({ gen: gen({ seed: 4127730 }) });
		expect(
			menuRow(target, words['takeMenu.useSeed']).querySelector('.menu-item-hint')?.textContent
		).toBe('4127730');
	});

	it('915_C3: is a dialog of plain buttons named More, not a menu', async () => {
		const { target } = await render();
		const panel = target.querySelector('.menu-panel');
		expect(panel?.getAttribute('role')).toBe('dialog');
		expect(panel?.getAttribute('aria-label')).toBe(words['takeMenu.label']);
		expect(target.querySelector('[role="menu"], [role="menuitem"]')).toBeNull();
	});

	describe('Add to…', () => {
		beforeEach(() => {
			playlistList.set([makePlaylist({ id: 'p-night', title: 'Night Drive' })]);
			playlistLoad.set({ status: 'ready', error: null });
		});

		afterEach(resetPlaylistsForTests);

		it('adds the take to the chosen playlist and closes the menu', async () => {
			const { target, props } = await render();
			menuRow(target, words['takeMenu.addTo']).click();
			await tick();
			expect(target.querySelector('.menu-heading')).toBeNull();
			target.querySelector<HTMLButtonElement>('.menu-picker-row')?.click();
			await tick();
			expect(props.onaddto).toHaveBeenCalledWith('p-night');
			expect(target.querySelector('.menu-panel')).toBeNull();
		});

		it('returns to the take rows from Back', async () => {
			const { target } = await render();
			menuRow(target, words['takeMenu.addTo']).click();
			await tick();
			target.querySelector<HTMLButtonElement>('.menu-picker-back')?.click();
			await tick();
			expect(menuRowLabels(target)).toContain(words['takeMenu.addTo']);
		});
	});

	it.each([
		[words['takeMenu.repaint'], 'onrepaint'],
		[words['takeMenu.rescore'], 'onrescore'],
		[words['takeMenu.cover'], 'oncover'],
		[words['takeMenu.useSeed'], 'onuseseed'],
		[words['takeMenu.delete'], 'ondelete'],
		[words['takeMenu.restore'], 'onrestore']
	] as const)(
		'915_C3: runs %s and closes the menu, handing focus back to More',
		async (label, callback) => {
			const { target, props } = await render({
				gen: gen({ seed: 4127730, is_archived: label === words['takeMenu.restore'] })
			});
			menuRow(target, label).click();
			await vi.waitFor(() => expect(document.activeElement).toBe(moreButtonIn(target)));
			expect(props[callback]).toHaveBeenCalledOnce();
			expect(target.querySelector('.menu-panel')).toBeNull();
		}
	);

	it.each([false, true])(
		'915_C3: shares or unshares from its Share row and stays open when shared is %s',
		async (shared) => {
			const writeText = vi.fn(async () => undefined);
			vi.stubGlobal('navigator', { clipboard: { writeText } });
			const { target, props } = await render({
				gen: gen({ is_shared: shared, share_slug: shared ? 'take' : null })
			});
			const share = menuRow(target, words['takeMenu.share']);
			expect(share.getAttribute('aria-pressed')).toBe(String(shared));
			expect(share.querySelector('.menu-item-hint')?.textContent?.trim()).toBe(
				shared ? 'on' : 'off'
			);

			share.click();
			await tick();

			if (shared) {
				expect(props.onunshare).toHaveBeenCalledOnce();
				expect(props.onshare).not.toHaveBeenCalled();
				expect(writeText).not.toHaveBeenCalled();
			} else {
				expect(props.onshare).toHaveBeenCalledOnce();
				expect(props.onunshare).not.toHaveBeenCalled();
				expect(writeText).toHaveBeenCalledWith('https://example.com/share/gen/take');
			}
			expect(target.querySelector('.menu-panel')).not.toBeNull();
		}
	);

	it('915_C3: sizes the More trigger to the frequent hitbox on a coarse pointer, keeping its face', async () => {
		const { target } = await render();
		const btn = moreButtonIn(target);
		expect(btn.hasAttribute('data-hitbox-face')).toBe(true);
		document.documentElement.dataset.pointer = 'coarse';
		const coarse = getComputedStyle(btn);
		expect(px(coarse.minWidth)).toBe(HITBOX_FREQUENT_PX);
		expect(px(coarse.minHeight)).toBe(HITBOX_FREQUENT_PX);
		document.documentElement.dataset.pointer = 'fine';
		const fine = getComputedStyle(btn);
		expect(px(fine.minWidth)).toBeGreaterThanOrEqual(HITBOX_COMPACT_PX);
	});

	it('915_C3: focuses the first action and returns focus on Escape', async () => {
		const { target } = await render();
		expect(document.activeElement?.textContent?.trim()).toBe(words['takeMenu.recipe']);
		window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
		await vi.waitFor(() => expect(document.activeElement).toBe(moreButtonIn(target)));
		expect(target.querySelector('.menu-panel')).toBeNull();
	});
});

let repaintSawHistoryAt: number | undefined;

describeBackClosesOverlay({
	name: 'the take menu',
	render: async () =>
		(
			await mountMenu({
				onrepaint: vi.fn(() => {
					repaintSawHistoryAt = plannedHistoryIndex();
				})
			})
		).target,
	open: (target) => moreButtonIn(target).click(),
	isShown: (target) => target.querySelector('.menu-panel') !== null,
	closeWays: [
		{
			way: 'a tap outside',
			close: (target) => target.querySelector<HTMLButtonElement>('.menu-backdrop')?.click()
		},
		{
			way: 'Escape',
			close: () =>
				window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
		},
		{
			way: 'choosing Repaint',
			close: (target) => menuRow(target, words['takeMenu.repaint']).click(),
			actionSawHistoryAt: () => repaintSawHistoryAt
		}
	]
});
