<script lang="ts">
	import { onDestroy } from 'svelte';
	import { get } from 'svelte/store';
	import type { GenerationItem, SongItem } from '#lib/api/types.ts';
	import type { PlaybackInfo } from '#lib/services/playbackTypes.ts';
	import { audioPlayer } from '#lib/services/audioPlayer.svelte.ts';
	import {
		type NowPlayingSource,
		type PlaybackSource,
		nowPlayingFromLabel,
		nowPlayingTakeLabel,
		SOURCE_OPEN_LABEL_KEYS,
		takeVersion
	} from '#lib/constants/now-playing.ts';
	import { pageText } from '#lib/utils/page-words.ts';
	import { albumList, songList } from '#lib/stores/libraryData.ts';
	import {
		openAlbum,
		openPlaylist,
		openTakeVersion,
		revealPlayingSong
	} from '#lib/stores/navigation.ts';
	import {
		canPlayNextSong,
		canPlayPrevSong,
		chooseLibraryTakePool,
		closeNowPlaying,
		dockNowPlaying,
		ensureGenerationsLoaded,
		expandNowPlaying,
		jumpToQueueIndex,
		libraryQueueSkipped,
		navigateToPlaying,
		nowPlayingDockable,
		nowPlayingPanel,
		nowPlayingSurface,
		playIdleStart,
		playNextSong,
		playPrevSong,
		shuffleEnabled,
		shuffleLabel,
		toggleShuffle,
		windowEnded
	} from '#lib/stores/player.ts';
	import {
		pendingStart,
		playStartNotice,
		transportOfTheStart,
		waitingStartOf
	} from '#lib/stores/playStartState.ts';
	import {
		buildQueueViewModel,
		libraryQueueSkippedComplete,
		playbackSource,
		queueContext
	} from '#lib/stores/queue.ts';
	import { libraryTakePool, type LibraryTakePool } from '#lib/stores/playbackSettings.ts';
	import { pendingTakeUse, type TakeUse } from '#lib/stores/recipe.ts';
	import {
		addTakeToPlaylist,
		rescore,
		restoreTake,
		shareTake,
		toggleKeep,
		togglePick,
		unshareTake
	} from '#lib/stores/takeActions.ts';
	import { addToast } from '#lib/stores/toast.ts';
	import { describeFailure, NetworkError } from '#lib/api/fetch.ts';
	import { reloadWhileUnreachable } from '#lib/stores/connectivity.ts';
	import { isEditableElement } from '#lib/utils/escape-level-up.ts';
	import AiNotice from './AiNotice.svelte';
	import NowPlayingFrame from './NowPlayingFrame.svelte';
	import NowPlayingJudging from './NowPlayingJudging.svelte';
	import NowPlayingQueue from './NowPlayingQueue.svelte';
	import NowPlayingScores from './NowPlayingScores.svelte';
	import NowPlayingTake from './NowPlayingTake.svelte';
	import TakeMenu from './editor/TakeMenu.svelte';

	// The app's Now Playing surface owns its own transport and navigation
	// wiring — every one of its actions is a player-store action, so the mount
	// site only has to say which take is playing.
	let { info }: { info: PlaybackInfo } = $props();

	// Seeded once from the shared request store, not bound to it: a take-row
	// click (playPlaylistEntryAndShowNowPlaying) leaves it on 'take' before
	// opening this surface, while PlayerBar's own Now Playing button opens on the tab
	// its queue calls for. Each open is a fresh mount, so this stays correct
	// without the tab flipping under the listener while the panel is open.
	let rightPanelTab: 'queue' | 'take' = $state(get(nowPlayingPanel));
	let queueTabBtn: HTMLButtonElement | undefined = $state();
	let takeTabBtn: HTMLButtonElement | undefined = $state();

	const mobileTriggerLabel = $derived(
		pageText(rightPanelTab === 'take' ? 'nowPlaying.takeTab' : 'nowPlaying.queueTab')
	);

	// The frame reports which layout it chose, so the scores and the subtitle
	// take the narrow form where it stacks.
	let stackedLayout = $state(false);

	// 'closed' never reaches here: the layout only mounts this surface while
	// Now Playing is open.
	const surface = $derived($nowPlayingSurface === 'docked' ? 'docked' : 'full');
	const ctx = $derived($queueContext);
	const songs = $derived($songList);
	const canPrev = $derived(canPlayPrevSong(audioPlayer.current, songs, ctx));
	const canNext = $derived(canPlayNextSong(audioPlayer.current, songs, ctx));
	const shuffle = $derived($shuffleEnabled);
	const isLibraryQueue = $derived(ctx.type === 'library');
	// Only the library queue is built from a take pool, so only it hands the
	// panel a picker.
	const takePool = $derived(
		isLibraryQueue ? { selected: $libraryTakePool, onChoose: onChoosePool } : undefined
	);
	const skipped = $derived(isLibraryQueue ? $libraryQueueSkipped : []);
	const skippedComplete = $derived(isLibraryQueue ? $libraryQueueSkippedComplete : true);
	// The again line follows which takes of a song queue can still play, which
	// songs decides.
	const queueVm = $derived(buildQueueViewModel(ctx, audioPlayer.current, songs));
	const source: NowPlayingSource | null = $derived.by(() => {
		const playing = $playbackSource;
		return playing ? { ...playing, open: () => leaveFor(() => openSource(playing)) } : null;
	});

	// A start still on its way is named in place of the take it silenced, with
	// Loading where the take's label stands, as the bar names it.
	const loadingStart = $derived(waitingStartOf($playStartNotice, $pendingStart)?.song ?? null);
	const shownInfo = $derived(
		loadingStart
			? {
					...info,
					songTitle: loadingStart.songTitle,
					albumTitle: loadingStart.albumTitle,
					artist: loadingStart.artist,
					lyrics: ''
				}
			: info
	);
	const startTransport = $derived(
		loadingStart
			? transportOfTheStart(info, $playStartNotice, audioPlayer.transport, $pendingStart)
			: null
	);
	const albumLine = $derived(
		[shownInfo.albumTitle, shownInfo.artist].filter((part) => part.length > 0).join(' · ')
	);
	const takeLabel = $derived(
		loadingStart
			? pageText('player.loading')
			: nowPlayingTakeLabel(info.generation.version_number, info.generation.generation_number)
	);
	const coverUrl = $derived.by(() => {
		const song = songs.find((item) => item.id === info.songId);
		const album = song ? $albumList.find((item) => item.id === song.album_id) : undefined;
		return album?.cover?.detail ?? album?.cover?.card ?? null;
	});

	// Own-take resolution for the judging panel: resolved against songList, not
	// fetched directly, so a thin library-pool item (no scores/whisper data)
	// upgrades once its song loads. Lives in the component rather than a
	// store-level derived so the async load stays a visible effect, and a
	// rejected fetch reports through the same toast pattern other song loads
	// use — the panel itself just stays absent until the take resolves.
	const song = $derived(loadingStart ? null : (songs.find((s) => s.id === info.songId) ?? null));
	const playingGeneration = $derived(
		song?.generations.find((g) => g.id === info.generation.id) ?? null
	);
	// Only the resolved take knows it has no version: a library-pool stub
	// carries no version number either.
	const lyricsEmptyLabel = $derived(
		playingGeneration &&
			takeVersion(playingGeneration.version_id, playingGeneration.version_number) === null
			? pageText('nowPlaying.importedNoLyrics')
			: pageText('nowPlaying.noLyrics')
	);

	const takeDetailsReloads = reloadWhileUnreachable(() => loadTakeDetails(info.songId));

	$effect(() => {
		const songId = info.songId;
		// Read so Svelte tracks this effect on a take switch too, not just a
		// song switch — ensureGenerationsLoaded only takes songId, but a new
		// generation within the same song still needs playingGeneration
		// re-resolved once its song's data is (re)loaded.
		const trackedGenerationId = info.generation.id;
		void trackedGenerationId;
		loadTakeDetails(songId);
		return () => takeDetailsReloads.stop();
	});

	// A load that settles once this surface is gone has nobody to show it to:
	// the unmount's stop() must not be followed by a failure arming a reload.
	let unmounted = false;
	onDestroy(() => {
		unmounted = true;
	});

	function stillWanted(songId: string): boolean {
		return !unmounted && songId === info.songId;
	}

	function loadTakeDetails(songId: string): void {
		void ensureGenerationsLoaded(songId).then(
			() => {
				if (stillWanted(songId)) takeDetailsReloads.stop();
			},
			(err: unknown) => {
				if (stillWanted(songId)) settleTakeDetailsFailure(err);
			}
		);
	}

	function settleTakeDetailsFailure(err: unknown): void {
		if (err instanceof NetworkError && takeDetailsReloads.afterNetworkFailure() !== 'exhausted') {
			return;
		}
		addToast(describeFailure(err, pageText('nowPlaying.takeDetailsFailed')), 'error');
	}

	function onTabsKeydown(event: KeyboardEvent): void {
		if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
		event.preventDefault();
		rightPanelTab = rightPanelTab === 'queue' ? 'take' : 'queue';
		(rightPanelTab === 'queue' ? queueTabBtn : takeTabBtn)?.focus();
	}

	function onChoosePool(next: LibraryTakePool): void {
		void chooseLibraryTakePool(next);
	}

	function leaveFor(destination: () => Promise<void>): void {
		closeNowPlaying();
		void destination();
	}

	function openSource(source: PlaybackSource): Promise<void> {
		if (source.kind === 'song') return navigateToPlaying();
		return source.kind === 'album' ? openAlbum(source.id) : openPlaylist(source.id);
	}

	function goToSong(): void {
		leaveFor(navigateToPlaying);
	}

	function useOnSong(take: GenerationItem, owner: SongItem, use: TakeUse): void {
		pendingTakeUse.set({ generation: take, use });
		closeNowPlaying();
		void revealPlayingSong(owner, take.id);
	}

	function openVersion(take: GenerationItem, owner: SongItem, versionId: string): void {
		closeNowPlaying();
		void openTakeVersion(owner, take.id, versionId);
	}

	// P and K judge the playing take like the judging card's Pick and Keep do, from
	// anywhere in the surface (docked or full, whichever tab is open) and never
	// while a text field has focus (the judging card's note, an editable title
	// elsewhere on the page). isEditableElement is the same check the app's own
	// global Escape handling uses (utils/escape-level-up), so it also yields to a
	// contenteditable, not just input/textarea. They act on the resolved take,
	// not info.generation, whose snapshot goes stale once a pick or keep lands.
	const JUDGING_KEY_HANDLERS: Record<string, (songId: string, take: GenerationItem) => unknown> = {
		p: togglePick,
		k: toggleKeep
	};

	function onJudgingKeydown(event: KeyboardEvent): void {
		if (!song || !playingGeneration) return;
		if (event.metaKey || event.ctrlKey || event.altKey) return;
		if (isEditableElement(event.target)) return;
		const handler = JUDGING_KEY_HANDLERS[event.key.toLowerCase()];
		if (!handler) return;
		event.preventDefault();
		void handler(song.id, playingGeneration);
	}
</script>

{#snippet rightPanel()}
	<div
		class="panel-toggle"
		role="tablist"
		aria-label={pageText('nowPlaying.rightPanel')}
		tabindex="-1"
		onkeydown={onTabsKeydown}
	>
		<button
			bind:this={queueTabBtn}
			type="button"
			id="np-tab-queue"
			data-hitbox="text"
			role="tab"
			class:on={rightPanelTab === 'queue'}
			aria-selected={rightPanelTab === 'queue'}
			aria-controls="np-tabpanel"
			tabindex={rightPanelTab === 'queue' ? 0 : -1}
			onclick={() => (rightPanelTab = 'queue')}
		>
			{pageText('nowPlaying.queueTab')}
		</button>
		<button
			bind:this={takeTabBtn}
			type="button"
			id="np-tab-take"
			data-hitbox="text"
			role="tab"
			class:on={rightPanelTab === 'take'}
			aria-selected={rightPanelTab === 'take'}
			aria-controls="np-tabpanel"
			tabindex={rightPanelTab === 'take' ? 0 : -1}
			onclick={() => (rightPanelTab = 'take')}
		>
			{pageText('nowPlaying.takeTab')}
		</button>
	</div>
	<div
		id="np-tabpanel"
		class="panel-content"
		role="tabpanel"
		aria-labelledby={rightPanelTab === 'queue' ? 'np-tab-queue' : 'np-tab-take'}
	>
		{#if rightPanelTab === 'queue'}
			<NowPlayingQueue
				queue={queueVm}
				contextLabel={source?.title ?? null}
				currentSongTitle={info.songTitle}
				{takePool}
				onJump={jumpToQueueIndex}
				{skipped}
				{skippedComplete}
				windowEnded={$windowEnded}
			/>
		{:else if playingGeneration && song}
			<NowPlayingTake generation={playingGeneration} {song} />
		{/if}
	</div>
{/snippet}

{#snippet takeMenu()}
	{#if playingGeneration && song}
		{@const take = playingGeneration}
		{@const owner = song}
		<TakeMenu
			gen={take}
			onopenversion={(versionId) => openVersion(take, owner, versionId)}
			ongotosong={goToSong}
			onrepaint={() => useOnSong(take, owner, 'repaint')}
			oncover={() => useOnSong(take, owner, 'cover')}
			onuseseed={() => useOnSong(take, owner, 'seed')}
			onrescore={() => void rescore(owner.id, take.id)}
			onshare={() => shareTake(take.id)}
			onunshare={() => unshareTake(take.id)}
			onaddto={(playlistId) => void addTakeToPlaylist(playlistId, take.id)}
			onrestore={() => void restoreTake(owner.id, take.id)}
		/>
	{/if}
{/snippet}

{#snippet subtitle()}
	<span class="subtitle" class:with-source={stackedLayout && source}>
		{#if stackedLayout && source}
			<span class="source-line">
				<button
					type="button"
					class="from-link"
					data-hitbox="text"
					onclick={source.open}
					aria-label={pageText(SOURCE_OPEN_LABEL_KEYS[source.kind], { title: source.title })}
				>
					{nowPlayingFromLabel(source.title)} <span aria-hidden="true">›</span>
				</button>
				<span aria-hidden="true">·</span>
				<span class="take-label">{takeLabel}</span>
			</span>
		{:else}
			<span class="subtitle-text">{[albumLine, takeLabel].filter(Boolean).join(' · ')}</span>
		{/if}
		<AiNotice look="badge" />
	</span>
{/snippet}

{#snippet scores()}
	{#if playingGeneration}
		<NowPlayingScores
			generation={playingGeneration}
			look={stackedLayout || surface === 'docked' ? 'chips' : 'footer'}
		/>
	{/if}
{/snippet}

{#snippet judging()}
	{#if playingGeneration && song}
		<NowPlayingJudging generation={playingGeneration} {song} />
	{/if}
{/snippet}

<svelte:window onkeydown={onJudgingKeydown} />

<NowPlayingFrame
	info={shownInfo}
	transportOverride={startTransport}
	onTogglePlay={loadingStart ? () => void playIdleStart() : undefined}
	{coverUrl}
	{surface}
	bind:stacked={stackedLayout}
	onclose={closeNowPlaying}
	onExpand={expandNowPlaying}
	onCollapse={$nowPlayingDockable ? dockNowPlaying : undefined}
	{canPrev}
	{canNext}
	onprev={playPrevSong}
	onnext={playNextSong}
	{shuffle}
	shuffleLabel={$shuffleLabel}
	onToggleShuffle={() => toggleShuffle()}
	upNextTitle={queueVm.upNext?.songTitle ?? null}
	rightPanelLabel={mobileTriggerLabel}
	sheetLabel={pageText('nowPlaying.rightPanel')}
	rightPanelOpenOnMount={rightPanelTab === 'take'}
	{lyricsEmptyLabel}
	lyricsCues={playingGeneration?.whisper_cues ?? null}
	whisperText={playingGeneration?.whisper_text ?? null}
	{rightPanel}
	{judging}
	{scores}
	{subtitle}
	{takeMenu}
/>

<style>
	/* The line keeps a compact target's height: a coarse pointer's taller target
	   for the source link overflows it above and below instead of taking that
	   height from the phone's lyrics window. */
	.subtitle {
		height: var(--hitbox-compact);
		display: flex;
		align-items: center;
		gap: 0.4rem;
		font-size: var(--label-font-size);
		color: var(--text-muted);
	}
	/* The source and the take share the first line, the notice takes the next, so
	   the source is cut only when it cannot sit beside the take part. */
	.subtitle.with-source {
		height: auto;
		flex-direction: column;
		align-items: flex-start;
		gap: 0;
	}
	.source-line {
		display: flex;
		height: var(--hitbox-compact);
		line-height: 1.2;
		align-items: center;
		gap: 0.4rem;
		max-width: 100%;
	}
	.from-link {
		min-width: 0;
		padding: 0;
		border: none;
		background: none;
		color: var(--accent);
		font: inherit;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
		cursor: pointer;
	}
	.take-label {
		flex: none;
		white-space: nowrap;
	}
	.subtitle-text {
		min-width: 0;
		overflow: hidden;
		text-overflow: ellipsis;
		white-space: nowrap;
	}
	.panel-toggle {
		display: flex;
		gap: 0.3rem;
		flex-shrink: 0;
	}
	.panel-toggle button {
		flex: 1;
		padding: 0.4rem 0.6rem;
		border: 1px solid var(--border);
		border-radius: var(--btn-radius-sm);
		background: transparent;
		color: var(--text-muted);
		font-family: var(--font-display);
		font-size: 0.75rem;
		text-transform: uppercase;
		letter-spacing: 0.5px;
		cursor: pointer;
	}
	.panel-toggle button.on {
		border-color: var(--accent);
		color: var(--accent);
		background: color-mix(in srgb, var(--accent) 10%, var(--surface));
	}
	/* The floor a short dock shrinks it to: the Queue heading and its first row. */
	.panel-content {
		min-height: 4.5rem;
		overflow-y: auto;
	}
</style>
