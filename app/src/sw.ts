/// <reference lib="webworker" />
import { CacheableResponsePlugin } from 'workbox-cacheable-response';
import { ExpirationPlugin } from 'workbox-expiration';
import { cleanupOutdatedCaches, createHandlerBoundToURL, precacheAndRoute } from 'workbox-precaching';
import { NavigationRoute, registerRoute } from 'workbox-routing';
import { CacheFirst, NetworkFirst, StaleWhileRevalidate } from 'workbox-strategies';
import { offlineKey } from './lib/offlineMapKeys';

// Motonor service worker (built by vite-plugin-pwa, injectManifest).
// - app shell precached, SPA navigations served from it
// - weather: network first, offline fallback up to 6 h with age headers
// - map and radar tiles: bounded caches
// - web push: shows the alert and opens the app on tap
// - replaces the legacy app's worker and deletes its caches

declare let self: ServiceWorkerGlobalScope;

// Bump on any change that must reach installed workers even when the bundle
// is unchanged (e.g. new headers such as the CSP served with sw.js): the
// browser only reinstalls a worker whose script bytes differ.
const SW_VERSION = '2026-09-14.1';

const WEATHER_CACHE = 'mm-weather-v1';
// Radar tiles are requested with CORS now, so the map can read their pixels to
// extrapolate the radar. The old cache held opaque copies, which a CORS request
// cannot use: it is dropped on activation.
const RADAR_TILE_CACHE = 'mm-radar-tiles-v2';
// mm-tiles-v1 held the OpenStreetMap raster tiles, which no map uses any more.
const RETIRED_CACHES = ['mm-radar-tiles-v1', 'mm-tiles-v1'];
const WEATHER_MAX_AGE_MS = 6 * 60 * 60 * 1000;
const STAMP_HEADER = 'x-sw-cached-at';
const LEGACY_CACHE_PREFIXES = ['motometeo-'];

precacheAndRoute(self.__WB_MANIFEST);
cleanupOutdatedCaches();

registerRoute(
  new NavigationRoute(createHandlerBoundToURL('/index.html'), {
    // Short route links (/s/<id>) and live location links (/l/<id>) must reach
    // the Worker, which sends them on to the plan or the live page.
    denylist: [/\/privacy-policy/, /\/legacy/, /^\/s(\/|$)/, /^\/l(\/|$)/],
  }),
);

// ---- Weather API --------------------------------------------------------

async function stamp(response: Response): Promise<Response> {
  const headers = new Headers(response.headers);
  headers.set(STAMP_HEADER, String(Date.now()));
  return new Response(await response.blob(), { status: response.status, statusText: response.statusText, headers });
}

async function withOfflineHeaders(cached: Response, ageMs: number): Promise<Response> {
  const headers = new Headers(cached.headers);
  headers.set('x-sw-offline', '1');
  headers.set('x-sw-age-min', String(Math.round(ageMs / 60_000)));
  return new Response(await cached.blob(), { status: 200, headers });
}

registerRoute(
  ({ url, request }) => request.method === 'GET' && /\/weather$/.test(url.pathname),
  async ({ request }) => {
    const cache = await caches.open(WEATHER_CACHE);

    /** The saved copy, if there is one and it is still worth showing. */
    const fallback = async (): Promise<Response | null> => {
      const cached = await cache.match(request);
      const cachedAt = Number(cached?.headers.get(STAMP_HEADER) ?? 0);
      const age = Date.now() - cachedAt;
      return cached && age <= WEATHER_MAX_AGE_MS ? withOfflineHeaders(cached, age) : null;
    };

    try {
      const response = await fetch(request);
      if (response.ok) {
        await cache.put(request, await stamp(response.clone()));
        return response;
      }
      // A server that answers 502 is as useless as one that does not answer at
      // all, and the saved copy used to go unused because the fetch "worked".
      if (response.status >= 500) return (await fallback()) ?? response;
      return response;
    } catch (err) {
      const cached = await fallback();
      if (cached) return cached;
      throw err;
    }
  },
);

// Scoring constants change rarely.
registerRoute(
  ({ url }) => /\/meta\/scoring$/.test(url.pathname),
  new StaleWhileRevalidate({ cacheName: 'mm-meta-v1' }),
);

// ---- Map tiles and radar ------------------------------------------------

// Every map (ride, Traseu, Hartă) draws OpenFreeMap. The style and the tile
// index name the current tile release, so they are refreshed in the background
// on every use; the tiles, fonts and sprites under them never change and are
// kept a month, so a road seen before still has its map where the signal is weak.
//
// A map downloaded for a route (features/route/offlineMapStore.ts) sits in
// its own caches, outside these bounded ones: tiles are looked up there
// first, and the style and index fall back to them when there is no network.
const isOfmIndex = (url: URL): boolean => url.pathname.startsWith('/styles/') || url.pathname === '/planet';

const vectorStyle = new StaleWhileRevalidate({
  cacheName: 'mm-vector-style-v1',
  plugins: [new CacheableResponsePlugin({ statuses: [200] }), new ExpirationPlugin({ maxEntries: 10 })],
});

const vectorTiles = new CacheFirst({
  cacheName: 'mm-vector-tiles-v1',
  plugins: [new CacheableResponsePlugin({ statuses: [200] }), new ExpirationPlugin({ maxEntries: 1500, maxAgeSeconds: 30 * 24 * 3600 })],
});

registerRoute(
  ({ url }) => url.hostname === 'tiles.openfreemap.org' && isOfmIndex(url),
  async (options) => {
    try {
      return await vectorStyle.handle(options);
    } catch (err) {
      const saved = await caches.match(offlineKey(options.url.href));
      if (saved) return saved;
      throw err;
    }
  },
);

registerRoute(
  ({ url }) => url.hostname === 'tiles.openfreemap.org' && !isOfmIndex(url),
  async (options) => (await caches.match(offlineKey(options.url.href))) ?? vectorTiles.handle(options),
);

registerRoute(
  ({ url }) => url.hostname === 'api.rainviewer.com',
  new NetworkFirst({
    cacheName: 'mm-radar-index-v1',
    networkTimeoutSeconds: 5,
    plugins: [new ExpirationPlugin({ maxEntries: 2, maxAgeSeconds: 15 * 60 })],
  }),
);

registerRoute(
  ({ url }) => url.hostname === 'tilecache.rainviewer.com',
  new CacheFirst({
    cacheName: RADAR_TILE_CACHE,
    plugins: [new CacheableResponsePlugin({ statuses: [200] }), new ExpirationPlugin({ maxEntries: 300, maxAgeSeconds: 3 * 3600 })],
  }),
);

// ---- App data -------------------------------------------------------------

// The fuel stations (features/route/fuel.ts) change once a month: the copy
// kept here answers at once, offline too, and is refreshed in the background.
registerRoute(
  ({ url, sameOrigin }) => sameOrigin && url.pathname.startsWith('/data/'),
  new StaleWhileRevalidate({
    cacheName: 'mm-app-data-v1',
    plugins: [new CacheableResponsePlugin({ statuses: [200] }), new ExpirationPlugin({ maxEntries: 5 })],
  }),
);

// ---- Lifecycle ------------------------------------------------------------

async function legacyCacheNames(): Promise<string[]> {
  const names = await caches.keys();
  return names.filter((name) => LEGACY_CACHE_PREFIXES.some((prefix) => name.startsWith(prefix)));
}

async function retiredCacheNames(): Promise<string[]> {
  const names = await caches.keys();
  return names.filter((name) => RETIRED_CACHES.includes(name));
}

self.addEventListener('install', (event) => {
  // Coming from the legacy app: take over at once, it has no update prompt.
  event.waitUntil(
    legacyCacheNames().then((legacy) => {
      if (legacy.length > 0) return self.skipWaiting();
      return undefined;
    }),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    Promise.all([legacyCacheNames(), retiredCacheNames()])
      .then(([legacy, retired]) => Promise.all([...legacy, ...retired].map((name) => caches.delete(name))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('message', (event) => {
  const type = event.data ? (event.data as { type?: string }).type : undefined;
  if (type === 'SKIP_WAITING') void self.skipWaiting();
  if (type === 'GET_VERSION') event.ports[0]?.postMessage(SW_VERSION);
});

// ---- Web push ---------------------------------------------------------------

interface PushPayload {
  title?: string;
  body?: string;
  url?: string;
  tag?: string;
  requireInteraction?: boolean;
  data?: { url?: string; [key: string]: unknown };
}

self.addEventListener('push', (event) => {
  let payload: PushPayload = {};
  try {
    payload = (event.data?.json() as PushPayload | undefined) ?? {};
  } catch {
    payload = { body: event.data?.text() };
  }
  const url = payload.data?.url ?? (payload.url && payload.url !== '/' ? payload.url : '/#/acum');
  event.waitUntil(
    self.registration.showNotification(payload.title ?? 'Motonor', {
      body: payload.body ?? '',
      icon: '/icon-192.png',
      badge: '/icon-192.png',
      tag: payload.tag,
      // Severe weather stays on screen until the rider sees it.
      requireInteraction: payload.requireInteraction === true,
      data: { url },
    }),
  );
});

/**
 * Brings the app to the front on ``target``. An open window is told to go
 * there by message (the app moves its hash: a same-page link, so no reload),
 * and is also navigated where the browser allows it; any step that fails
 * (focus refused, a window this worker does not control) falls back to a new
 * window, so a tap always lands somewhere.
 */
async function openApp(target: string): Promise<void> {
  const windows = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  const mine = windows.filter((client) => new URL(client.url).origin === self.location.origin);
  // The app's own (installed) window first, then any tab of the site.
  const client = mine.find((c) => c.visibilityState === 'visible') ?? mine[0];
  if (client) {
    try {
      client.postMessage({ type: 'OPEN_URL', url: target });
      const focused = await client.focus();
      if (new URL(focused.url).href !== target) {
        try {
          await focused.navigate(target);
        } catch {
          // Not controlled by this worker: the message above moves it instead.
        }
      }
      return;
    } catch (err) {
      console.warn('[sw] could not focus the open window, opening a new one', err);
    }
  }
  await self.clients.openWindow(target);
}

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const target = new URL((event.notification.data as { url?: string } | null)?.url ?? '/#/acum', self.location.origin).href;
  event.waitUntil(openApp(target));
});
