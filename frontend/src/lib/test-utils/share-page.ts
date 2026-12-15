import { mount, tick, unmount, type Component } from 'svelte';
import { onTestFinished, type Mock } from 'vitest';

/** Mounts a share page whose next fetch answers `response`, and returns the element it renders into. */
export async function openSharePage(
	page: Component,
	fetchMock: Mock,
	response: unknown
): Promise<HTMLElement> {
	fetchMock.mockReturnValueOnce(response);
	const target = document.createElement('div');
	document.body.appendChild(target);
	const component = mount(page, { target });
	onTestFinished(() => unmount(component));
	await tick();
	return target;
}
