/* Runs after matcher.js and content.js on job application sites, only when the person turned on "Show
 * Flockara on application sites" (options page). It shows the panel's offer; nothing is fetched from
 * Flockara and nothing is filled until the person presses "Fill this application". */
if (globalThis.__flockaraOffer) globalThis.__flockaraOffer();
