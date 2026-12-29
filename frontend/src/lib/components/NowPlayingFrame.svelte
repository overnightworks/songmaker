<script lang="ts">
	import { tick, type Snippet } from 'svelte';
	import type { WhisperCue } from '#lib/api/types.ts';
	import type { TakeShown } from '#lib/services/playbackTypes.ts';
	import {
		audioPlayer,
		transportButtonFace,
		transportAction,
		TRANSPORT_ACTION_KEYS,
		transportIsBusy,
		transportWaitingNotice
	} from '#lib/services/audioPlayer.svelte.ts';
	import { HITBOX_FREQUENT_PX } from '#lib/constants/hitbox.ts';
	import {
		NOW_PLAYING_DOCKED_WIDTH_PX,
		NOW_PLAYING_STACKED_MEDIA,
		NOW_PLAYING_Z_INDEX,
		type NowPlayingSurfaceKind
	} from '#lib/constants/now-playing.ts';
	import { formatTime } from '#lib/utils/format.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import { historyLayerState } from '#lib/stores/layers.ts';
	import { handleFocusTrapKeydown, refocusIfDropped } from '#lib/utils/focus-trap.ts';
	import { subscribeCompactLayout } from '#lib/utils/compact-layout.ts';
	import AiNotice from './AiNotice.svelte';
	import BottomSheet from './BottomSheet.svelte';
	import Icon from './Icon.svelte';
	import TransportButtonIcon from './TransportButtonIcon.svelte';
	import NowPlayingLyrics from './NowPlayingLyrics.svelte';
	import NowPlayingPhoneBody from './NowPlayingPhoneBody.svelte';
	import SeekSlider from './SeekSlider.svelte';

	let {
		info,
		coverUrl,
		artwork,
		onCoverError,
		surface = 'full',
		transportElement = $bindable(),
		stacked = $bindable(false),
		onclose,
		onExpand,
		onCollapse,
		canPrev = false,
		canNext = false,
		onprev,
		onnext,
		shuffle = false,
		shuffleLabel,
		onToggleShuffle,
		transportOverride = null,
		timeline = null,
		onTogglePlay = () => audioPlayer.toggle(),
		onSeek = (seconds) => audioPlayer.seek(seconds),
		ended = false,
		unplayableNotice = null,
		upNextTitle = null,
		rightPanelLabel,
		sheetLabel = pageText('nowPlaying.rightPanel'),
		rightPanelOpenOnMount = false,
		lyricsEmptyLabel = pageText('nowPlaying.noLyrics'),
		// The fully-resolved take's cues/transcript; `info`'s generation can still
		// be a thin library-pool stub. Null means no cues yet: static lyrics.
		lyricsCues = null,
		whisperText = null,
		rightPanel,
		judging,
		scores,
		subtitle,
		takeMenu,
		collectionHead,
		songs,
		recipe,
		recipeStrip
	}: {
		transportElement?: HTMLDivElement;
		stacked?: boolean;
		collectionHead?: { title: string; subtitle: string; nowPlaying: string };
		songs?: Snippet;
		info: TakeShown;
		coverUrl: string | null;
		artwork?: Snippet;
		onCoverError?: () => void;
		// 'full' covers the viewport as a modal dialog; 'docked' is a column in
		// the page's own layout — no dialog role, no focus trap, no transport
		// of its own, since the transport bar beside it keeps carrying that.
		// 'page' is the whole page a share link opens: no header, no
		// close, no bar beside it, flowing in the page's own scroll.
		surface?: NowPlayingSurfaceKind | 'page';
		// The overlay surfaces' ×; the page has nothing to close.
		onclose?: () => void;
		// The docked panel grows to the full surface; the full surface shrinks
		// back to the panel wherever the viewport has room for one. A caller
		// with only one surface omits both.
		onExpand?: () => void;
		onCollapse?: () => void;
		canPrev?: boolean;
		canNext?: boolean;
		onprev?: () => void;
		onnext?: () => void;
		// Shuffle shows only where there is an order to shuffle: a single shared song leaves all three out.
		shuffle?: boolean;
		shuffleLabel?: string;
		onToggleShuffle?: () => void;
		// Play and the slider act on audioPlayer unless the caller owns them: a share page starts its first track before anything is loaded.
		transportOverride?: typeof audioPlayer.transport | null;
		// The caller supplies the time and duration, and whether its take is the one the player holds.
		timeline?: { currentTime: number; duration: number; takeIsCurrent: boolean } | null;
		onTogglePlay?: () => void;
		onSeek?: (seconds: number) => void;
		// Playback ran out with nothing after it: Play becomes '↻ Play again'; the slider holds the end.
		ended?: boolean;
		// Why there is nothing to play; Play is dimmed and this line says so.
		unplayableNotice?: string | null;
		// The phone's right-panel trigger: what plays next; read only where a rightPanel is given.
		upNextTitle?: string | null;
		rightPanelLabel?: string;
		// The mobile sheet's accessible name. Independent of rightPanelLabel
		// (the visible trigger button text, which can change with tab state)
		// so the dialog's aria-label stays a stable description.
		sheetLabel?: string;
		rightPanelOpenOnMount?: boolean;
		lyricsEmptyLabel?: string;
		lyricsCues?: WhisperCue[] | null;
		whisperText?: string | null;
		// The queue or take panel; a single shared song has none, so it shows
		// neither the column nor the phone's sheet trigger.
		rightPanel?: Snippet;
		judging?: Snippet;
		// The take's scores, its subtitle line and its one menu, which stands in the title row.
		scores?: Snippet;
		subtitle?: Snippet;
		takeMenu?: Snippet<[toggleRecipe: () => void]>;
		// The take's recipe: the card, absent while no take is resolved, and the
		// strip that stands under the Scores of the full surface.
		recipe?: Snippet<[close: () => void]>;
		recipeStrip?: Snippet<[unfolded: boolean, toggle: () => void]>;
	} = $props();

	const frequentHitbox = `min-width: ${HITBOX_FREQUENT_PX}px; min-height: ${HITBOX_FREQUENT_PX}px`;
	const isDocked = $derived(surface === 'docked');
	const isPage = $derived(surface === 'page');
	const isLayer = $derived(surface === 'full');
	// One sheet at a time, so the focus trap always knows which one is open.
	const openSheet = historyLayerState<'panel' | 'recipe' | null>('now-playing-sheet', null);
	const unfoldsRecipe = $derived(surface === 'full' && !stacked);
	let recipeUnfolded = $state(false);

	let root: HTMLDivElement | undefined = $state();
	let mobilePanelSeeded = false;
	let sheetElement: HTMLDivElement | undefined = $state();

	const albumLine = $derived(
		[info.albumTitle, info.artist].filter((part) => part.length > 0).join(' · ')
	);
	const hasCurrentTake = $derived(timeline ? timeline.takeIsCurrent : audioPlayer.current !== null);
	const duration = $derived(
		timeline?.duration ??
			(audioPlayer.current === null
				? (info.generation.audio_duration_sec ?? 0)
				: audioPlayer.duration)
	);
	const currentTime = $derived(
		ended ? duration : (timeline?.currentTime ?? audioPlayer.currentTime)
	);
	const sungAt = $derived(ended || !hasCurrentTake ? null : currentTime);
	const transport = $derived(transportOverride ?? audioPlayer.transport);
	const notice = $derived(unplayableNotice ?? transportWaitingNotice(transport));

	$effect(() => {
		return subscribeCompactLayout((value) => {
			stacked = value;
			if (!value) {
				openSheet.update((sheet) => (sheet === 'panel' ? null : sheet));
				return;
			}
			// The requested panel (rightPanelOpenOnMount) seeds the sheet once per
			// mount; later stacked/unstacked toggles (resize, pointer-type change)
			// must not reopen it.
			if (!mobilePanelSeeded) {
				mobilePanelSeeded = true;
				if (rightPanelOpenOnMount) $openSheet = 'panel';
			}
		}, NOW_PLAYING_STACKED_MEDIA);
	});

	// Opening focuses the surface, and so does every change between docked and
	// full: switching rebuilds the controls the listener was on, which would
	// otherwise drop focus back to the document. The page is not opened.
	$effect(() => {
		if (surface === 'page') return;
		void tick().then(() => root?.focus());
	});

	function onWindowKeydown(event: KeyboardEvent): void {
		// An open sheet takes the keys on every surface. Without one only the full
		// surface is a layer: the docked panel and the page neither trap focus nor
		// answer Escape — the page's own level-up owns that key.
		const trap = $openSheet ? sheetElement : isLayer ? root : undefined;
		// The workspace beside the docked panel stays usable, so Tab pressed
		// there is not pulled into the panel's sheet.
		const tabsBeside = isDocked && event.key === 'Tab' && !trap?.contains(document.activeElement);
		if (trap && !tabsBeside) handleFocusTrapKeydown(trap, event);
	}

	function toggleRecipe(): void {
		if (unfoldsRecipe) recipeUnfolded = !recipeUnfolded;
		else $openSheet = 'recipe';
	}

	function closeRecipe(): void {
		recipeUnfolded = false;
		openSheet.update((sheet) => (sheet === 'recipe' ? null : sheet));
	}

	// Without a resolved take there is nothing to show, and a change of layout
	// leaves the other form of the card nowhere to stand.
	$effect(() => {
		if (!recipe || (unfoldsRecipe ? $openSheet === 'recipe' : recipeUnfolded)) closeRecipe();
	});

	// A change of the playing take rebuilds the title row, so the menu button that
	// opened the card may be gone: the new one takes the focus instead.
	let recipeWasShown = false;
	$effect(() => {
		const shown = recipeUnfolded || $openSheet === 'recipe';
		if (recipeWasShown && !shown) {
			void tick().then(() =>
				refocusIfDropped(root?.querySelector<HTMLElement>('.title-line .menu-trigger') ?? undefined)
			);
		}
		recipeWasShown = shown;
	});
</script>

<svelte:window onkeydown={onWindowKeydown} />

{#snippet coverArt()}
	<div class="cover-art" aria-hidden="true">
		{#if isPage && artwork}
			{@render artwork()}
		{:else if coverUrl}
			<img src={coverUrl} alt="" onerror={onCoverError} />
		{/if}
	</div>
{/snippet}

{#snippet coverMeta()}
	<div class="cover-meta">
		<div class="title-line">
			<svelte:element
				this={isPage ? 'h1' : 'h2'}
				id={isPage ? undefined : 'now-playing-title'}
				class="cover-title"
			>
				{info.songTitle}
			</svelte:element>
			{@render takeMenu?.(toggleRecipe)}
		</div>
		{@render subtitle?.()}
		{#if !subtitle}<span class="cover-line"><AiNotice look="badge" lead={albumLine} /></span>{/if}
	</div>
{/snippet}

{#snippet progress()}
	<div class="progress">
		<SeekSlider size="full" {currentTime} {duration} {formatTime} {onSeek} />
		<div class="progress-times">
			<span class="time">{formatTime(currentTime)}</span>
			<span class="time">{formatTime(duration)}</span>
		</div>
	</div>
{/snippet}

{#snippet playButton()}
	{#if ended}
		<button type="button" class="play-again" onclick={onTogglePlay}>
			<span aria-hidden="true">↻</span>
			{pageText('nowPlaying.playAgain')}
		</button>
	{:else}
		<button
			type="button"
			class="play-btn"
			onclick={onTogglePlay}
			disabled={unplayableNotice !== null}
			aria-label={pageText(TRANSPORT_ACTION_KEYS[transportAction(transport)])}
			aria-busy={transportIsBusy(transport)}
		>
			<TransportButtonIcon face={transportButtonFace(transport)} size={26} />
		</button>
	{/if}
{/snippet}

{#snippet iconButton(icon: string, label: string, onclick?: () => void, disabled = false)}
	<button
		type="button"
		class="icon-btn"
		style={frequentHitbox}
		{onclick}
		{disabled}
		aria-label={label}
	>
		<Icon name={icon} size={20} />
	</button>
{/snippet}

<!-- Play sits on the column's centre line: two equal sides around it, the
	right one closed by an empty square where no repeat control is. With no
	control beside it, Play stands alone. -->
{#snippet transportControls()}
	{#if onToggleShuffle || onprev || onnext}
		<div class="transport" bind:this={transportElement}>
			<div class="transport-side before">
				{#if onToggleShuffle}
					<button
						type="button"
						class="icon-btn"
						class:active={shuffle}
						style={frequentHitbox}
						onclick={onToggleShuffle}
						aria-pressed={shuffle}
						aria-label={shuffleLabel}
						title={shuffleLabel}
					>
						<Icon name="shuffle" size={18} />
					</button>
				{/if}
				{#if onprev}
					{@render iconButton('skip-back', pageText('nowPlaying.previousSong'), onprev, !canPrev)}
				{/if}
			</div>
			{@render playButton()}
			<div class="transport-side after">
				{#if onnext}
					{@render iconButton('skip-forward', pageText('nowPlaying.nextSong'), onnext, !canNext)}
				{/if}
				<span class="transport-slot" style={frequentHitbox} aria-hidden="true"></span>
			</div>
		</div>
	{:else}
		<div class="transport solo" bind:this={transportElement}>{@render playButton()}</div>
	{/if}
	{#if notice}<p class="waiting-notice" role="status">{notice}</p>{/if}
{/snippet}

{#snippet lyrics()}
	<NowPlayingLyrics
		lyrics={info.lyrics}
		cues={lyricsCues}
		{whisperText}
		emptyLabel={lyricsEmptyLabel}
		position={sungAt}
		songTitle={isPage && collectionHead ? info.songTitle : undefined}
		sungMarks={!isPage}
	/>
{/snippet}

{#snippet pagePlayer()}
	{#if collectionHead}
		<div class="cover-meta">
			<h1 class="cover-title">{collectionHead.title}</h1>
			<span class="cover-line"><AiNotice look="badge" lead={collectionHead.subtitle} /></span>
			<span class="cover-line now-playing-line">{collectionHead.nowPlaying}</span>
		</div>
	{:else}
		{@render coverMeta()}
	{/if}
	{@render transportControls()}
	{@render progress()}
{/snippet}

<div
	bind:this={root}
	class="now-playing"
	class:docked={isDocked}
	class:page={isPage}
	class:collection={isPage && Boolean(collectionHead)}
	class:stacked
	role={isLayer ? 'dialog' : isDocked ? 'complementary' : undefined}
	aria-modal={isLayer ? 'true' : undefined}
	aria-labelledby={isPage ? undefined : 'now-playing-title'}
	tabindex="-1"
	style:z-index={isLayer ? NOW_PLAYING_Z_INDEX : null}
	style:width={isDocked ? `${NOW_PLAYING_DOCKED_WIDTH_PX}px` : null}
>
	{#key `${info.songId}:${info.generation.id}`}
		{#if isPage}
			<!-- The page reads like the picture a share link promises: the cover,
				then the song, Play, the slider and the words under it. -->
			<div class="np-body">
				{#if stacked}
					{@render coverArt()}
					<section class="np-player-col">
						{@render pagePlayer()}
						{#if unplayableNotice === null}
							<div class="np-page-lyrics">{@render lyrics()}</div>
						{/if}
						{#if songs}<div class="np-page-songs">{@render songs()}</div>{/if}
					</section>
				{:else}
					{#if !collectionHead}{@render coverArt()}{/if}
					<section class="np-player-col">
						{#if collectionHead}<div class="np-page-cover">{@render coverArt()}</div>{/if}
						{@render pagePlayer()}
						{#if !collectionHead && unplayableNotice === null}
							<div class="np-page-lyrics">{@render lyrics()}</div>
						{/if}
					</section>
					{#if collectionHead && unplayableNotice === null}
						<div class="np-page-lyrics">{@render lyrics()}</div>
					{/if}
					{#if songs}<div class="np-page-songs">{@render songs()}</div>{/if}
				{/if}
			</div>
		{:else}
			<header class="np-header">
				<p class="np-kicker">{pageText('nowPlaying.kicker')}</p>
				<div class="np-header-actions">
					{#if isDocked && onExpand}
						<button type="button" class="surface-btn" onclick={onExpand}>
							{pageText('nowPlaying.expand')}
						</button>
					{:else if !isDocked && onCollapse}
						<button type="button" class="surface-btn" onclick={onCollapse}>
							{pageText('nowPlaying.collapse')}
						</button>
					{/if}
					{@render iconButton('x', pageText('nowPlaying.close'), onclose)}
				</div>
			</header>

			{#if stacked}
				<NowPlayingPhoneBody
					cover={coverArt}
					meta={coverMeta}
					{lyrics}
					{judging}
					{scores}
					{progress}
					transport={transportControls}
				/>
			{:else}
				<div class="np-body">
					<section class="np-cover-col">
						{@render coverArt()}
						{@render coverMeta()}
						<!-- The docked panel has no transport of its own: the bar beside it
							stays visible and keeps carrying seek, shuffle, prev/next and play. -->
						{#if !isDocked}{@render progress()}{@render transportControls()}{/if}
						{@render judging?.()}
					</section>

					<section class="np-lyrics-col">
						{@render lyrics()}
						{@render scores?.()}
						{#if !isDocked}
							{@render recipeStrip?.(recipeUnfolded, toggleRecipe)}
							{#if recipeUnfolded && recipe}
								<div class="np-recipe">{@render recipe(closeRecipe)}</div>
							{/if}
						{/if}
					</section>

					{#if rightPanel}
						<section class="np-right-col">
							{@render rightPanel()}
						</section>
					{/if}
				</div>
			{/if}

			{#if rightPanel && stacked}
				<button
					type="button"
					class="mobile-panel-trigger"
					onclick={() => ($openSheet = 'panel')}
					aria-haspopup="dialog"
					aria-expanded={$openSheet === 'panel'}
				>
					{#if upNextTitle}
						<span class="trigger-up-next">
							{pageText('nowPlaying.upNext', { title: upNextTitle })}
						</span>
					{/if}
					<span class="trigger-label">
						{rightPanelLabel}
						<Icon name="chevron-up" size={14} />
					</span>
				</button>
			{/if}
		{/if}
	{/key}

	<!-- Outside the key above: a sheet stays open, and keeps the focus, while the playing take changes. -->
	{#if $openSheet === 'panel' && rightPanel && stacked}
		<BottomSheet
			label={sheetLabel}
			closeLabel={pageText('nowPlaying.closeSheet', { sheet: sheetLabel })}
			onclose={() => ($openSheet = null)}
			bind:element={sheetElement}
		>
			{@render rightPanel()}
		</BottomSheet>
	{:else if $openSheet === 'recipe' && recipe}
		<BottomSheet
			label={pageText('takeMenu.recipe')}
			closeLabel={pageText('nowPlaying.closeSheet', { sheet: pageText('takeMenu.recipe') })}
			onclose={closeRecipe}
			bind:element={sheetElement}
		>
			{@render recipe(closeRecipe)}
		</BottomSheet>
	{/if}
</div>

<style>
	.now-playing {
		position: fixed;
		/* Whatever room the transport bar takes right now — the app collapses
		   that to zero while this surface is up, a share page keeps its bar. */
		inset: 0 0 var(--player-height);
		display: flex;
		flex-direction: column;
		background: var(--bg);
		overflow: hidden;
	}
	.np-header {
		flex-shrink: 0;
		display: flex;
		align-items: flex-start;
		justify-content: space-between;
		gap: 0.6rem;
		padding: 1rem 1.4rem 0;
	}
	.np-header-actions {
		flex-shrink: 0;
		display: flex;
		justify-content: flex-end;
		align-items: center;
		gap: 0.3rem;
	}
	.surface-btn {
		padding: 0.4rem 0.8rem;
		border-radius: var(--btn-radius-sm);
		border: 1px solid var(--border);
		background: transparent;
		color: var(--text-muted);
		font-family: var(--font-display);
		font-size: 0.72rem;
		text-transform: uppercase;
		letter-spacing: 0.5px;
		cursor: pointer;
	}
	.surface-btn:hover {
		border-color: var(--accent);
		color: var(--text);
		background: color-mix(in srgb, var(--accent) 12%, var(--surface));
	}
	.np-kicker {
		margin: 0;
		font-family: var(--font-display);
		font-size: 0.68rem;
		letter-spacing: 0.08em;
		text-transform: uppercase;
		color: var(--text-muted);
	}
	.icon-btn {
		flex-shrink: 0;
		width: 44px;
		height: 44px;
		display: inline-flex;
		align-items: center;
		justify-content: center;
		border: 1px solid transparent;
		border-radius: 50%;
		background: transparent;
		color: var(--text-muted);
		cursor: pointer;
	}
	.icon-btn:hover:not(:disabled) {
		color: var(--text);
		border-color: var(--border);
		background: var(--surface-hover);
	}
	.icon-btn:disabled {
		color: var(--text-disabled);
		cursor: default;
	}
	.icon-btn.active {
		color: var(--accent);
		border-color: color-mix(in srgb, var(--accent) 70%, var(--border));
		background: color-mix(in srgb, var(--accent) 14%, var(--surface));
	}
	.np-body {
		flex: 1;
		min-height: 0;
		display: grid;
		grid-template-columns: repeat(3, minmax(0, 1fr));
		gap: 2rem;
		padding: 1.2rem 1.4rem 1.4rem;
		overflow: hidden;
	}
	.np-cover-col {
		display: flex;
		flex-direction: column;
		align-items: center;
		justify-content: center;
		gap: 1.2rem;
		min-width: 0;
		/* The cover, the card and the progress bar share one column edge. */
		--cover-width: min(320px, 80%);
	}
	.now-playing:not(.docked) .np-cover-col > :global(.judging) {
		width: var(--cover-width);
		align-self: center;
	}
	.cover-art {
		width: var(--cover-width, min(320px, 80%));
		aspect-ratio: 1;
		border-radius: var(--card-radius);
		overflow: hidden;
		background: var(--surface-hover);
		box-shadow: 0 20px 60px color-mix(in srgb, #000 45%, transparent);
	}
	.cover-art img {
		width: 100%;
		height: 100%;
		object-fit: cover;
		display: block;
	}
	.cover-meta {
		display: flex;
		flex-direction: column;
		align-items: stretch;
		gap: 0.2rem;
		width: var(--cover-width);
		--ai-row-justify: flex-start;
		text-align: left;
	}
	.cover-title {
		margin: 0;
		font-weight: normal;
		font-family: var(--font-display);
		font-size: 1.4rem;
		color: var(--text);
		text-transform: uppercase;
		letter-spacing: 0.03em;
		min-width: 0;
		overflow-wrap: anywhere;
	}
	.cover-line {
		font-size: 0.8rem;
		color: var(--text-muted);
	}
	.title-line {
		display: flex;
		align-items: center;
		justify-content: space-between;
		gap: 0.5rem;
	}
	.progress {
		width: var(--cover-width, 100%);
	}
	.progress-times {
		display: flex;
		justify-content: space-between;
	}
	.time {
		font-family: var(--font-display);
		font-size: var(--label-font-size);
		color: var(--text-muted);
	}
	.waiting-notice {
		margin: 0;
		font-size: 0.8rem;
		color: var(--text-muted);
		text-align: center;
	}
	.transport {
		align-self: stretch;
		display: grid;
		grid-template-columns: 1fr auto 1fr;
		align-items: center;
		gap: 1rem;
	}
	.transport-side {
		display: flex;
		align-items: center;
		gap: 1rem;
	}
	.transport-side.before {
		justify-content: flex-end;
	}
	.transport-side.after {
		justify-content: flex-start;
	}
	.transport-slot {
		flex-shrink: 0;
	}
	.play-btn {
		width: 64px;
		height: 64px;
		border-radius: 50%;
		border: none;
		background: var(--accent);
		color: var(--on-accent);
		display: flex;
		align-items: center;
		justify-content: center;
		cursor: pointer;
	}
	.play-btn:hover:not(:disabled),
	.play-again:hover {
		background: color-mix(in srgb, var(--accent) 82%, var(--text));
	}
	.play-btn:disabled {
		opacity: 0.45;
		cursor: default;
	}
	.transport.solo {
		display: flex;
		justify-content: center;
	}
	.play-again {
		display: inline-flex;
		align-items: center;
		gap: 0.6rem;
		min-height: 56px;
		padding: 0 1.5rem 0 1.1rem;
		border: none;
		border-radius: 999px;
		background: var(--accent);
		color: var(--on-accent);
		font: inherit;
		font-size: 1.05rem;
		font-weight: 600;
		cursor: pointer;
	}
	.play-again span {
		font-size: 1.4rem;
		line-height: 1;
	}
	.np-lyrics-col,
	.np-right-col {
		display: flex;
		flex-direction: column;
		gap: 0.8rem;
		min-width: 0;
		min-height: 0;
		justify-content: center;
	}
	.np-right-col {
		overflow-y: auto;
	}
	/* The unfolded card scrolls inside itself; the words give up the height. */
	.np-recipe {
		flex: 0 1 auto;
		display: flex;
		flex-direction: column;
		min-height: 9rem;
		max-height: 65%;
	}
	.mobile-panel-trigger {
		flex-shrink: 0;
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		gap: 0.15rem;
		width: 100%;
		padding: 0.6rem 1.4rem calc(0.6rem + env(safe-area-inset-bottom, 0px));
		border: 0;
		border-top: 1px solid var(--border);
		background: var(--header-bg);
		color: var(--text-muted);
		cursor: pointer;
	}
	.trigger-up-next {
		font-size: 0.72rem;
		color: var(--text-subtle);
	}
	.trigger-label {
		display: inline-flex;
		align-items: center;
		gap: 0.3rem;
		font-family: var(--font-display);
		font-size: 0.8rem;
		text-transform: uppercase;
		letter-spacing: 0.5px;
		color: var(--text);
	}
	.now-playing.docked {
		position: relative;
		inset: auto;
		flex: none;
		height: 100%;
		border-left: 1px solid var(--border);
		background: var(--header-bg);
	}
	.now-playing.docked .np-header {
		padding: 0.9rem 1rem 0;
	}
	/* Rows: cover column, words, scores, tabs, tab panel. The words and the panel share
	   the free space down to their min-height; only then does the body scroll. */
	.now-playing.docked .np-body {
		grid-template-columns: 1fr;
		grid-template-rows: auto 1fr auto auto 1fr;
		gap: 0.8rem;
		padding: 0.9rem 1rem;
		overflow-y: auto;
	}
	.now-playing.docked .np-lyrics-col,
	.now-playing.docked .np-right-col {
		grid-row: span 2;
		display: grid;
		grid-template-columns: minmax(0, 1fr);
		grid-template-rows: subgrid;
	}
	.now-playing.docked .np-cover-col {
		--cover-width: 100%;
		align-items: stretch;
	}
	.now-playing.docked .cover-art {
		width: min(220px, 70%, 17vh); /* a short dock keeps room for the words */
		box-shadow: 0 12px 30px color-mix(in srgb, #000 35%, transparent);
	}
	.now-playing.docked .cover-title {
		font-size: 1.1rem;
	}

	.now-playing.stacked .np-body {
		grid-template-columns: 1fr;
		overflow-y: auto;
	}
	/* The take sheet's backdrop dims the surface, yet the header's × stays above it: a tap
	   meant for it must not only close the sheet. */
	.now-playing.stacked .np-header {
		position: relative;
		z-index: 2;
	}
	/* Four 44 px controls and play need a narrower gap to fit a 320 px phone's
	   column; the equal sides keep play on its centre line all the same. */
	.now-playing.stacked .transport,
	.now-playing.stacked .transport-side {
		gap: 0.5rem;
	}

	/* The page a share link opens: the frame flows in the page's own scroll
	   instead of covering the viewport. Wide, the cover stands beside the
	   song, Play, the slider and the words; on a phone, the frame fills the
	   screen (below). The page around it is a column of the screen's height. */
	.now-playing.page {
		--page-play-size: 76px;
		position: static;
		flex: none;
		background: none;
		overflow: visible;
	}
	.now-playing.page .np-body {
		grid-template-columns: repeat(2, minmax(0, 1fr));
		gap: 4rem;
		align-items: start;
		padding: 0;
		overflow: visible;
	}
	.now-playing.page .cover-art {
		width: 100%;
	}
	.np-player-col {
		display: flex;
		flex-direction: column;
		align-items: flex-start;
		gap: 1.4rem;
		min-width: 0;
	}
	.now-playing.page .cover-meta {
		align-items: flex-start;
		--ai-row-justify: flex-start;
		gap: 0.4rem;
		text-align: left;
	}
	.now-playing.page .cover-title {
		font-size: 2.6rem;
		font-weight: 500;
		line-height: 1.1;
		overflow-wrap: anywhere;
	}
	.now-playing.page .cover-line {
		font-size: 1rem;
	}
	.now-playing.page .transport.solo {
		justify-content: flex-start;
	}
	/* Play again stands in a row as tall as Play, so the page holds still
	   under the listener when the song ends. */
	.now-playing.page .transport {
		min-height: var(--page-play-size);
		align-items: center;
	}
	.now-playing.page .play-btn {
		width: var(--page-play-size);
		height: var(--page-play-size);
		box-shadow: 0 8px 24px color-mix(in srgb, var(--accent) 35%, transparent);
	}
	.now-playing.page .progress,
	.np-page-lyrics {
		align-self: stretch;
		width: auto;
	}
	/* A phone shows the player and the sung line in one screen, at whatever
	   height its browser leaves: the frame is exactly the height the page
	   shows, and the words take what the player leaves, so the line they
	   follow and their Follow stay on screen. Upright, the cover gives way
	   first -- down to nothing -- before the words go under their floor; on
	   its side, the cover stands beside the player as tall as the screen
	   allows. Only a title too long for the screen scrolls the frame. */
	.now-playing.page.stacked {
		--page-lyrics-floor: 10rem;
		height: 100%;
		container-type: size;
	}
	.now-playing.page.stacked .np-body {
		height: 100%;
		overflow-y: auto;
	}
	.now-playing.page.stacked .np-player-col {
		align-self: stretch;
		min-height: 0;
	}
	.now-playing.page.stacked .np-page-lyrics {
		flex: 1 1 0;
		min-height: var(--page-lyrics-floor);
		display: grid;
		grid-template-rows: minmax(0, 1fr);
		text-align: left;
	}
	.now-playing.page.stacked .cover-title {
		font-size: 1.75rem;
	}
	@media (orientation: portrait) {
		.now-playing.page.stacked .np-body {
			grid-template-columns: minmax(0, 1fr);
			grid-template-rows: minmax(0, min(320px, 80cqi)) minmax(min-content, 1fr);
			gap: 1.6rem;
		}
		.now-playing.page.stacked .cover-art {
			justify-self: center;
			width: auto;
			height: 100%;
		}
		.now-playing.page.stacked .np-player-col,
		.now-playing.page.stacked .cover-meta {
			align-items: center;
			--ai-row-justify: center;
			text-align: center;
		}
		.now-playing.page.stacked .transport.solo {
			justify-content: center;
		}
	}
	@media (orientation: landscape) {
		.now-playing.page.stacked {
			--page-play-size: 56px;
			--page-lyrics-floor: 6rem;
		}
		.now-playing.page.stacked .np-body {
			grid-template-columns: min(320px, 100cqh, 45cqi) minmax(0, 1fr);
			grid-template-rows: minmax(0, 1fr);
			gap: 2rem;
		}
		.now-playing.page.stacked .cover-art {
			align-self: center;
		}
		.now-playing.page.stacked .np-player-col {
			gap: 0.8rem;
		}
		.now-playing.page.stacked .cover-title {
			font-size: 1.4rem;
		}
	}
	.now-playing.page.collection {
		height: auto;
		container-type: normal;
	}
	.now-playing.page.collection .np-body {
		height: auto;
		grid-template-rows: auto;
		overflow: visible;
	}
	.now-playing.page.collection .np-page-lyrics {
		flex: none;
		height: 18rem;
		display: grid;
		grid-template-rows: minmax(0, 1fr);
		text-align: left;
	}
	.now-playing.page:not(.stacked):not(.collection) .np-player-col:has(.np-page-lyrics) {
		height: var(--share-player-room);
	}
	.now-playing.page:not(.stacked):not(.collection) .np-page-lyrics {
		flex: 1 1 0;
		min-height: 6rem;
		display: grid;
		grid-template-rows: minmax(0, 1fr);
	}
	.now-playing.page.collection:not(.stacked) .np-body {
		grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) minmax(0, 1fr);
		gap: 2.75rem;
	}
	.now-playing.page.collection:not(.stacked) .np-player-col {
		position: sticky;
		top: 0;
		height: auto;
		max-height: var(--share-player-room);
		display: grid;
		grid-template-columns: minmax(0, 1fr);
		grid-template-rows: minmax(0, 1fr) auto auto auto;
	}
	.now-playing.page.collection:not(.stacked) .np-page-cover {
		display: block;
		align-self: stretch;
		min-height: 0;
		container-type: size;
		aspect-ratio: 1;
		width: 100%;
		min-width: 0;
	}
	.now-playing.page.collection:not(.stacked) .cover-art {
		width: min(100cqw, 100cqh);
		height: auto;
	}
	.now-playing.page.collection:not(.stacked) .np-page-lyrics {
		align-self: start;
		position: sticky;
		top: 0;
		height: auto;
		max-height: var(--share-player-room);
	}
	.np-page-songs {
		align-self: stretch;
	}
	@media (max-width: 768px) {
		.now-playing.page.collection .np-body {
			grid-template-columns: minmax(0, 1fr);
			gap: 1.6rem;
		}
		.now-playing.page.collection .cover-art {
			width: min(220px, 100%);
			height: auto;
			justify-self: center;
		}
	}
</style>
