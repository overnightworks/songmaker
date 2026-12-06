import { nonSecretUnitRandom } from './nonSecretRandom.ts';

type RandomSource = () => number;

interface ShuffleOptions {
	keepFirst?: boolean;
	random?: RandomSource;
}

export function shuffled<T>(
	items: readonly T[],
	{ keepFirst = false, random = nonSecretUnitRandom }: ShuffleOptions = {}
): T[] {
	const result = [...items];
	const firstShuffledIndex = keepFirst ? 1 : 0;
	for (let i = result.length - 1; i > firstShuffledIndex; i--) {
		const j = firstShuffledIndex + Math.floor(random() * (i - firstShuffledIndex + 1));
		[result[i], result[j]] = [result[j], result[i]];
	}
	return result;
}
