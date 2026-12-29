import { languages, type Language } from '#lib/words/index.ts';

/** The page's language is required configuration: the server writes one of the app's languages into `<html lang>`, and the page never loads with a stand-in for a missing or foreign one; only the error sentence of hooks.client.ts uses the source language. */
class PageLanguageError extends Error {
	constructor(tag: string) {
		super(`The page language must be one of ${languages.join(', ')} in <html lang>, got "${tag}".`);
		this.name = 'PageLanguageError';
	}
}

/** The offered language `<html lang>` names, if it names one. */
export function offeredPageLanguage(): Language | undefined {
	return languages.find((offered) => offered === document.documentElement.lang);
}

/** The language the server wrote into `<html lang>`. */
export function pageLanguage(): Language {
	const language = offeredPageLanguage();
	if (language === undefined) throw new PageLanguageError(document.documentElement.lang);
	return language;
}
