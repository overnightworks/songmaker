import { vi } from 'vitest';
import { UINT32_RANGE } from '#lib/utils/nonSecretRandom.ts';

/** Makes nonSecretUnitRandom answer `unit` until the spies are restored. */
export function pinNonSecretRandom(unit: number): void {
	vi.spyOn(crypto, 'getRandomValues').mockImplementation(((values: Uint32Array) => {
		values.fill(unit * UINT32_RANGE);
		return values;
	}) as typeof crypto.getRandomValues);
}
