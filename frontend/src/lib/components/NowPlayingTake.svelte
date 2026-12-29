<script lang="ts">
	import type { GenerationItem } from '#lib/api/types.ts';
	import { takeVersion } from '#lib/constants/now-playing.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import { formatTime } from '#lib/utils/format.ts';

	let { generation }: { generation: GenerationItem } = $props();

	const openableVersion = $derived(takeVersion(generation.version_id, generation.version_number));
	// "v · take · duration · mode": the duration shows only when the take has
	// one and the mode only when it names a model. An imported take has no
	// version and no model of ours to name.
	const takeHeading = $derived.by((): string => {
		if (!openableVersion) return pageText('nowPlayingTake.importedHeading');
		const durationSec = generation.audio_duration_sec ?? null;
		const gaps = {
			version: String(openableVersion.versionNumber),
			take: String(generation.generation_number),
			duration: durationSec !== null && durationSec > 0 ? formatTime(durationSec) : '',
			mode: generation.model_mode || ''
		};
		if (gaps.duration && gaps.mode) return pageText('nowPlayingTake.headingDurationMode', gaps);
		if (gaps.duration) return pageText('nowPlayingTake.headingDuration', gaps);
		if (gaps.mode) return pageText('nowPlayingTake.headingMode', gaps);
		return pageText('nowPlayingTake.heading', gaps);
	});
</script>

<div
	class="np-take"
	aria-label={pageText('nowPlayingTake.label', { number: String(generation.generation_number) })}
>
	<div class="take-heading-row">
		<h3 class="take-heading">{takeHeading}</h3>
	</div>
</div>

<style>
	.np-take {
		display: flex;
		flex-direction: column;
		gap: 0.8rem;
		min-width: 0;
	}
	.take-heading-row {
		display: flex;
		align-items: center;
		gap: 0.5rem;
	}
	.take-heading {
		margin: 0;
		font-family: var(--font-display);
		font-size: 0.72rem;
		letter-spacing: 0.08em;
		text-transform: uppercase;
		color: var(--text-muted);
	}
</style>
