import { afterEach, describe, expect, it, vi } from 'vitest';
import { LARGEST_RAW_DRAW, pinRawDraw } from '#lib/test-utils/non-secret-random.ts';
import { nonSecretUnitRandom } from '#lib/utils/nonSecretRandom.ts';

describe('nonSecretUnitRandom', () => {
	afterEach(() => {
		vi.restoreAllMocks();
	});

	it('answers 0 for the smallest draw', () => {
		pinRawDraw(0);

		expect(nonSecretUnitRandom()).toBe(0);
	});

	it('answers below 1 for the largest draw', () => {
		pinRawDraw(LARGEST_RAW_DRAW);

		const unit = nonSecretUnitRandom();

		expect(unit).toBeLessThan(1);
		expect(unit).toBeGreaterThan(0.999999);
	});
});
