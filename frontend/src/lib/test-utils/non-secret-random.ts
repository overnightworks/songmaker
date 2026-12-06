import { vi } from 'vitest';

const UINT32_RANGE = 2 ** 32;

/** Makes nonSecretUnitRandom answer `unit` until the spies are restored. */
export function pinNonSecretRandom(unit: number): void {
	vi.spyOn(crypto, 'getRandomValues').mockImplementation(((values: Uint32Array) => {
		values.fill(unit * UINT32_RANGE);
		return values;
	}) as typeof crypto.getRandomValues);
}
