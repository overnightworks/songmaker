import { ALBUM_SUBTITLE_MAX_LENGTH, ALBUM_YEAR_MAX, ALBUM_YEAR_MIN } from '#lib/api/types.ts';

export const ALBUM_ART_EMPTY_INITIALS = '?';
export const ALBUM_ART_INITIAL_COUNT = 2;
export const ALBUM_COVER_ACCEPT = 'image/jpeg,image/png';
// A sideways drag on the cover this far, and more sideways than up or down,
// shows the neighbouring suggestion; anything less is a tap or a scroll.
export const ALBUM_COVER_SWIPE_TRAVEL_PX = 40;
export { ALBUM_SUBTITLE_MAX_LENGTH, ALBUM_YEAR_MIN, ALBUM_YEAR_MAX };
export const ALBUM_YEAR_MAX_LENGTH = String(ALBUM_YEAR_MAX).length;
export const PLACE_LINE_SEPARATOR = ' · ';
