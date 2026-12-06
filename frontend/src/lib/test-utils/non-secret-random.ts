import { vi } from 'vitest';

export const LARGEST_RAW_DRAW = 2 ** 32 - 1;
export const MIDDLE_RAW_DRAW = 2 ** 31;

/** Makes every `crypto.getRandomValues` fill answer `raw` until the spies are restored. */
export function pinRawDraw(raw: number): void {
	vi.spyOn(crypto, 'getRandomValues').mockImplementation(((values: Uint32Array) => {
		values.fill(raw);
		return values;
	}) as typeof crypto.getRandomValues);
}
