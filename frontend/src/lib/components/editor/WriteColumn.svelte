<script lang="ts">
	import {
		draftLoadedFrom,
		editLyrics,
		editPrompt,
		setDraftLyrics,
		setDraftPrompt
	} from '#lib/stores/editor.ts';
	import { getGenerationActions } from '#lib/contexts/generation-actions.ts';
	import type { SongItem } from '#lib/api/types.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import type { TakesLoadStatus } from '#lib/utils/playable.ts';
	import Icon from '../Icon.svelte';
	import GrowingTextarea from './GrowingTextarea.svelte';
	import RecipeLine from './RecipeLine.svelte';
	import VersionsSheet from './VersionsSheet.svelte';

	interface Props {
		song: SongItem;
		takesStatus: TakesLoadStatus;
	}

	let { song, takesStatus }: Props = $props();

	const lyricsFieldId = $props.id();
	const generationActions = getGenerationActions();

	function loadVersion(versionId: string): Promise<boolean> {
		return generationActions.clickVersion(versionId);
	}
</script>

<div class="write-mode">
	<RecipeLine />
	<label class="edit-field">
		<span>{pageText('writeColumn.stylePrompt')}</span>
		<GrowingTextarea value={$editPrompt} oninput={setDraftPrompt} minimumLines={4} />
	</label>
	<div class="edit-field">
		<span>
			<label for={lyricsFieldId}>{pageText('writeColumn.lyrics')}</label>
			<VersionsSheet {song} {takesStatus} onload={loadVersion} />
		</span>
		{@render loadedFromHint()}
		<GrowingTextarea
			id={lyricsFieldId}
			class="lyrics-area"
			value={$editLyrics}
			oninput={setDraftLyrics}
			minimumLines={15}
			monospace
		/>
	</div>
</div>

{#snippet loadedFromHint()}
	{#if $draftLoadedFrom !== null}
		<span class="loaded-hint">
			<Icon name="refresh-cw" size={13} />
			{pageText('writeColumn.loadedFrom', { number: String($draftLoadedFrom) })}
		</span>
	{/if}
{/snippet}

<style>
	.write-mode {
		display: flex;
		flex-direction: column;
		gap: 1rem;
	}

	.edit-field {
		display: flex;
		flex-direction: column;
		gap: 0.4rem;
	}

	.edit-field > span:first-child {
		display: flex;
		align-items: center;
		gap: 0.5rem;
		font-size: var(--label-font-size);
		color: var(--text-muted);
		text-transform: uppercase;
		font-family: var(--font-display);
		letter-spacing: 1px;
	}

	.loaded-hint {
		display: inline-flex;
		align-items: center;
		gap: 0.3rem;
		margin-top: -0.1rem;
		font-size: 0.74rem;
		color: var(--text-subtle);
	}
</style>
