<script lang="ts">
	import { cowriterMentionToken } from '#lib/constants/cowriter.ts';
	import { pageLanguage } from '#lib/utils/page-language.ts';
	import { mentionWithKey, type MentionItem } from '#lib/utils/mentions.ts';

	interface Props {
		results: MentionItem[];
		key: string;
		albumTitle: string;
	}

	let { results, key, albumTitle }: Props = $props();
	const result = $derived(mentionWithKey(results, key));
</script>

{#if result?.type === 'album'}
	<span class="mention-title">{cowriterMentionToken(result)}</span>
	<span class="mention-album">{albumTitle}</span>
{:else if result?.type === 'version'}
	<span class="mention-title">{cowriterMentionToken(result)}</span>
	<span class="mention-album">
		{result.item.created_at
			? new Date(result.item.created_at).toLocaleDateString(pageLanguage())
			: ''}
		{result.item.prompt ? `· ${result.item.prompt.slice(0, 40)}` : ''}
	</span>
{:else if result}
	<span class="mention-title">{result.item.title}</span>
	<span class="mention-album">{result.item.album_title}</span>
{/if}

<style>
	.mention-title {
		font-weight: 500;
	}

	.mention-album {
		font-size: 10px;
		opacity: 0.6;
	}
</style>
