import { isEditableElement } from './escape-level-up.ts';

const KEYBOARD_INPUT_TYPES: ReadonlySet<string> = new Set([
	'text',
	'search',
	'email',
	'url',
	'tel',
	'password',
	'number'
]);

// Inputs that take no typing but move their own value with the arrow keys.
const ARROW_KEY_INPUT_TYPES: ReadonlySet<string> = new Set([
	'radio',
	'range',
	'date',
	'datetime-local',
	'month',
	'time',
	'week'
]);

// A checkbox, slider or date picker is editable but takes no typing, so it
// must not send the bars away; every other editable element does.
export function isTextEntryField(target: EventTarget | null): boolean {
	if (!isEditableElement(target)) return false;
	return !(target instanceof HTMLInputElement) || KEYBOARD_INPUT_TYPES.has(target.type);
}

// Whether the focused element moves its own value with ArrowUp and ArrowDown,
// so a surrounding list leaves those keys to it.
export function ownsArrowKeys(target: EventTarget | null): boolean {
	if (isTextEntryField(target)) return true;
	if (target instanceof HTMLSelectElement) return true;
	return target instanceof HTMLInputElement && ARROW_KEY_INPUT_TYPES.has(target.type);
}
