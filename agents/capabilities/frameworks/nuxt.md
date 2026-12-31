# Nuxt — Best Practices

<!-- CAPABILITY REFERENCE
Best practices card for the Nuxt full-stack framework (on top of Vue).
Load with frameworks/vue.md and languages/typescript.md.
-->

> **Reference version:** Nuxt 4.x | **Last updated:** 2026-12
> **Official docs:** [nuxt.com/docs/4.x](https://nuxt.com/docs/4.x/getting-started/introduction) | [Data Fetching](https://nuxt.com/docs/4.x/getting-started/data-fetching) | [State](https://nuxt.com/docs/4.x/getting-started/state-management) | [Server](https://nuxt.com/docs/4.x/getting-started/server) | [Runtime Config](https://nuxt.com/docs/4.x/guide/going-further/runtime-config) | [Error Handling](https://nuxt.com/docs/4.x/getting-started/error-handling) | [Testing](https://nuxt.com/docs/4.x/getting-started/testing)

Covers what Nuxt adds to Vue. Component design, Composition API, reactivity, and Pinia usage live in [`vue.md`](vue.md) — do not repeat them here.

---

## 🏛️ Fundamental principles

### 1. Pick the rendering mode per route

Nuxt uses **universal rendering** (SSR on first load, hydration in the browser) by default for fast initial paint and SEO. Disable SSR globally (`ssr: false`) only for internal apps or SPAs that never need indexing, and add `app/spa-loading-template.html` when you do. Otherwise, keep universal rendering as the default and override individual routes with `routeRules`:

```ts
// nuxt.config.ts
export default defineNuxtConfig({
  routeRules: {
    '/': { prerender: true },      // public landing page: same HTML for everyone, so build it once
    '/pricing': { swr: 3600 },     // rarely changes: serve the cached HTML and revalidate in the background
    '/admin/**': { ssr: false },   // signed-in back office: nothing to index, so render only in the browser
  },
})
```

Nuxt-specific route rules such as `ssr`, `appMiddleware`, and `noScripts` adjust HTML rendering per route; `appMiddleware`, `redirect`, and `prerender` also affect client-side navigation, while `swr` and `isr` cache the rendered response for the given TTL.

### 2. Fetch data with the right composable

- **`useFetch(url)`** — default for initial data in component `setup` / `<script setup>`. It wraps `useAsyncData` + `$fetch`, runs once on the server, forwards the result in `useNuxtApp().payload`, and avoids a duplicate browser request during hydration. On the server it proxies client cookies/headers automatically via `useRequestFetch`.
- **`useAsyncData(key, fn)`** — when wrapping a custom SDK, CMS client, or multiple calls that `$fetch` cannot express directly. Always pass a deterministic key so payload deduplication matches between server and client.
- **`$fetch`** — for event-driven browser interactions (form submits, button clicks) or server-side calls. Using bare `$fetch` directly inside component setup fetches twice (SSR and hydration) and skips deduplication.

`await` controls navigation blocking on the client, not SSR completeness (Nuxt always waits during SSR). Use `lazy: true` (or `useLazyFetch` / `useLazyAsyncData`) when you want non-blocking client navigation, and render `status`/`error` explicitly — awaiting a `lazy` call still resolves immediately on client navigation. When proxying headers manually with `useRequestHeaders`, forward only what you need (never `host`, `accept`, `content-length`, `content-type`, `x-forwarded-*`, or `cf-*`).

### 3. Never share mutable state across server requests

In universal rendering, module-level `ref()` or singleton objects live for the lifetime of the server process and leak data between users. Use `useState(key, init)` for SSR-safe shared state:

```ts
export const useLocale = () => useState<string>('locale', () => 'en-US')
```

- Return a **new** value from the `init` callback on every call — never return a shared constant object.
- Keep `useState` values **JSON-serializable** (no classes, functions, or symbols) because they travel in the page payload.
- Run one-time async initialization with `callOnce` (in `app.vue` or a page).
- For larger cross-view state, add the Pinia module (`npx nuxt add pinia`) and call store loaders through `callOnce`. Use `clearNuxtState` when cached state must be invalidated.

### 4. Prevent hydration mismatches

Code in `<script setup>`, pages, and middleware executes on both server and client. Hydration fails when server-rendered HTML differs from the client's first render.

- Guard environment-specific branches with `import.meta.server` and `import.meta.client` (avoid bare `window`, `document`, or `navigator` during setup).
- Avoid non-deterministic values (random IDs, `new Date()` formatted with the client locale) directly in the initial template without syncing them through `useState` or client-only rendering.
- Keep browser-only libraries that have side effects inside client-only components — bundlers do not tree-shake side-effect imports.

### 5. Validate server routes and lock down runtime config

Files under `server/` become API routes, server routes, and server middleware under the default Nitro server builder (`@nuxt/nitro-server`). The experimental `@nuxt/vite-server` does not serve `server/`.

```ts
// server/api/items.post.ts
import { defineHandler, readValidatedBody, setResponseStatus } from 'nuxt/server'
import { z } from 'zod'

const itemSchema = z.object({
  id: z.string().min(1),
  name: z.string().min(1),
})

export default defineHandler(async (event) => {
  // rejects invalid input with a 400 whose data.issues lists the problems
  const item = await readValidatedBody(event, itemSchema)
  setResponseStatus(event, 201)
  return { ok: true, id: item.id }
})
```

`nuxt/server` ships from Nuxt 4.6 and `defineHandler` from 4.7: on 4.6 import its alias `defineEventHandler` from `nuxt/server`, and before 4.6 the module does not exist and the helpers still come from `h3`. Using `defineHandler`, `getQuery`, `readValidatedBody`, `getCookie`, and `setResponseStatus` from `nuxt/server` keeps handlers portable across server builders.

For configuration, declare keys in `runtimeConfig` inside `nuxt.config.ts`:

- **Private keys** (`runtimeConfig.apiSecret`) stay server-only. Leave their defaults empty in `nuxt.config.ts` and supply them at runtime via matching `NUXT_` env vars (e.g. `NUXT_API_SECRET`) — values written in `nuxt.config.ts` (including `process.env.*` reads) are baked into the server build output.
- **Public keys** (`runtimeConfig.public.apiBase`) are serialized into every page payload and exposed to the browser via `useRuntimeConfig().public` and `$config.public`. Never place secrets there.
- Keys prefixed with `app` (`runtimeConfig.app`, `runtimeConfig.appSecret` / `NUXT_APP_SECRET`) are reserved by Nuxt.
- Note that `destr` casts `NUXT_` env values unless constrained by a schema or wrapped in literal double quotes (e.g. `NUXT_CODE='"4848e0"'`). Keep `runtimeConfig` serializable — put functions, `Map`, or `Set` in plugins or server middleware instead.

### 6. Use conventions, modules, and layers intentionally

- **Directory conventions**: routes live in `app/pages/`; auto-imported UI, reactive logic, and pure helpers live in `app/components/`, `app/composables/`, and `app/utils/`; server endpoints live in `server/`. Reach for auto-imports for app-local code, and keep explicit imports in shared libraries or tests that run outside the Nuxt runtime.
- **Modules**: use Nuxt modules for reusable build-time integrations (config, plugins, virtual files, DevTools).
- **Layers**: use layers to share config, pages, components, and composables across multiple Nuxt apps without copy-pasting boilerplate.

### 7. Handle errors at every boundary

Nuxt errors arise in Vue rendering, app startup, `server/` routes, and JS chunk loading.

- Add `~/error.vue` (beside `app.vue`) to customize the full-screen error page; display `error?.status` and recover via `clearError({ redirect: '/' })`. Remember that rendering `error.vue` triggers a new page load where middleware runs again — guard with `useError()` when needed.
- Use `createError({ status, statusText, fatal })` to raise typed errors in both Vue and server code.
- Hook `onErrorCaptured` or `vue:error` (in a plugin) for Vue errors, `app:error` for startup errors, and the Nitro `error` hook in a server plugin (`defineNitroPlugin`) for server-side reporting.
- Keep Nuxt's default chunk-loading recovery (hard reload on stale hashed chunks after deploy) unless you explicitly opt into `experimental.emitRouteChunkError: 'manual'` or `false`.

---

## 🧪 Testing

Use `@nuxt/test-utils` with Vitest **projects** so each test file runs in the single environment it needs (`@nuxt/test-utils/runtime` and `@nuxt/test-utils/e2e` cannot share a file):

- **`unit` (`environment: 'node'`)**: pure helpers and server logic that do not need Nuxt auto-imports.
- **`nuxt` (`environment: 'nuxt'`, via `defineVitestProject`)**: components and composables that rely on auto-imports, plugins, or injections (`happy-dom` default or `jsdom`), using `mountSuspended` and `mockNuxtImport`.
- **`e2e` (`environment: 'node'`)**: built-app journeys over HTTP or a real browser (Playwright), testing SSR HTML, redirects, and error pages.

See `testing/component-testing.md` and `testing/e2e-testing.md` for assertion and selector discipline.

---

## 🚫 Anti-patterns

```
❌ Calling bare $fetch() directly in component setup (double-fetches on SSR + hydration)
❌ Defining module-level ref() / mutable singletons (leaks state across server requests)
❌ Returning a shared constant object from useState()'s init callback
❌ Putting secrets in runtimeConfig.public or hardcoding process.env values in nuxt.config.ts
❌ Accessing window / document during SSR setup without import.meta.client
❌ Forwarding sensitive headers (host, content-length, x-forwarded-*, cf-*) blindly
❌ Mixing @nuxt/test-utils/runtime and @nuxt/test-utils/e2e in the same test file
```

---

## ✅ Quick checklist

```
- [ ] Universal rendering default kept; per-route overrides set via routeRules
- [ ] Initial data uses useFetch / useAsyncData with stable keys; events use $fetch
- [ ] No module-level mutable ref(); shared state uses useState (serializable, fresh init) or Pinia + callOnce
- [ ] Browser-only APIs and side-effect imports guarded from SSR to avoid hydration mismatches
- [ ] Server routes use nuxt/server helpers and validate input at the boundary
- [ ] Secrets kept private via empty runtimeConfig defaults + NUXT_ env vars (never in public)
- [ ] error.vue uses clearError(); server/Vue/startup errors hooked at the right boundary
- [ ] Tests split by Vitest project: unit (node), nuxt (runtime), e2e (node)
```
