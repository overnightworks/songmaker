import { afterEach, describe, expect, it, vi } from 'vitest';
import { pinNonSecretRandom } from '#lib/test-utils/non-secret-random.ts';
import { nonSecretUnitRandom, UINT32_RANGE } from '#lib/utils/nonSecretRandom.ts';

describe('nonSecretUnitRandom', () => {
	afterEach(() => {
		vi.restoreAllMocks();
	});

	it('answers 0 for the smallest draw', () => {
		pinNonSecretRandom(0);

		expect(nonSecretUnitRandom()).toBe(0);
	});

	it('answers below 1 for the largest draw', () => {
		pinNonSecretRandom((UINT32_RANGE - 1) / UINT32_RANGE);

		const unit = nonSecretUnitRandom();

		expect(unit).toBeLessThan(1);
		expect(unit).toBeGreaterThan(0.999999);
	});
});
