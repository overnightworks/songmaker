export const UINT32_RANGE = 2 ** 32;
const draw = new Uint32Array(1);

/**
 * A number in [0, 1) for playback ordering, reconnect pacing and animation.
 * It has no security context: never draw a token, key or identifier from it.
 */
export function nonSecretUnitRandom(): number {
	crypto.getRandomValues(draw);
	return draw[0] / UINT32_RANGE;
}
