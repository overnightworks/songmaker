# Library and listening

Ruled by the operator.

For anyone building or reviewing library playback pools, shuffle and the player: the ruled product sentences, each under the ID its test cites.

- REQ-LIBRARY-01: A musician can choose one library listening pool on one inclusivity scale: Picks, + Keeps (Picks and Keeps) or All takes.

- REQ-LIBRARY-02: When no prior choice exists in the browser profile, the default library listening pool is Picks.

- REQ-LIBRARY-03: + Keeps is exactly the set union of playable Picks and playable Keeps, deduplicated by take.

- REQ-LIBRARY-04: Picks is exactly the set of playable Picks.

- REQ-LIBRARY-06: All is exactly the set of playable audio takes.

- REQ-LIBRARY-07: Archived takes and takes whose audio is missing or unreadable are excluded from library playback.

- REQ-LIBRARY-08: A library listening pool may contain multiple takes of the same song when those takes are eligible for that pool.

- REQ-LISTENING-01: With Shuffle off, library playback is ordered by album title, track number, and then the song's takes from newest to oldest, with a stable identifier as the final tie-breaker.

- REQ-LISTENING-02: With Shuffle on, library playback randomizes the order of the selected pool without changing its membership.

- REQ-LISTENING-03: After reload or reopening in the same browser profile, Songmaker restores the last selected library pool and Shuffle state.

- REQ-LISTENING-04: Changing the library pool or Shuffle state while a take is playing does not interrupt that take, and following takes reflect the new selection.

- REQ-LISTENING-05: A library candidate with a missing audio path, missing audio file, or unreadable audio file is identified together with the applicable reason.

- REQ-LISTENING-06: Songmaker does not select a different take as a replacement for a library candidate whose audio is unavailable.

- REQ-LISTENING-07: At the end of a deliberately bounded library snapshot, playback stops after the last loaded take and reports that further takes were not loaded.

- REQ-LISTENING-08: A tap on a take of the song editor plays that take and keeps the listener on the editor; a tap on the playing take pauses it.

- REQ-LISTENING-09: The song's other playable takes follow in the take list's order and wrap around to the first.

- REQ-PLAYER-01: While a take is playing, the signed-in player identifies the current song and gives access to its single Now Playing surface.

- REQ-PLAYER-02: On every player surface, while audio is loading, a first Play request queues playback and a second Play request cancels it.

- REQ-PLAYER-03: In the signed-in player's Now Playing the written lyrics stay intact, and a word sung differently or not at all carries a dotted underline.

- REQ-PLAYER-30: A tap or hover on such a word shows one "Sung" line with what was sung under that lyric line; there is no switch, no strike-through and no second printout.

- REQ-PLAYER-04: In the signed-in player's Now Playing, a judging card in the take column holds Pick, Keep, the rating slider and the note on the full, docked and phone surfaces.

- REQ-PLAYER-31: The judging card saves without a Save button, the rating when the slider is released and the note after a pause in typing and when the field is left.

- REQ-PLAYER-32: The judging card shows no toast on a successful save and keeps the typed text when a save fails.

- REQ-PLAYER-20: A take or a queue stream that is loaded without saying whether to play starts playing.

- REQ-PLAYER-21: Where the continuous stream holds no take at the playhead, the position shown follows the audio clock, and a load of another take starts a fresh stream.

- REQ-PLAYER-22: A failure reported by a continuous stream the player has since left changes nothing the listener hears or sees.

- REQ-PLAYER-23: A take the continuous stream refused is skipped, and the take the queue plays after it is appended in its place only while the refused take was the last one handed to the stream.

- REQ-PLAYER-24: Moving to a track of a queue stream plays it when asked to or, when not told, when the stream was playing; it stays paused otherwise.

- REQ-PLAYER-25: Previous on the first track of a windowed queue stream goes nowhere.

- REQ-PLAYER-26: A queue stream that was buffering shows as playing again once its position moves.

- REQ-PLAYER-27: While the network is announced gone, a queue stream that fails waits for it and asks the server nothing.

- REQ-PLAYER-28: The answer to a check of a queue stream the player has since left changes nothing.

- REQ-PLAYER-29: A stalled take is fetched again only while it still waits for its data, and the address it is fetched at keeps the query it carried.
