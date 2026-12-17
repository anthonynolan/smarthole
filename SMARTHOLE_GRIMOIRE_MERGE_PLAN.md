# Smarthole into Grimoire — merge plan

Locked decisions: full backend port, reuse grimoire JWT auth plus grimoire DB, native `/smarthole` menu entry.

## Phase 1 — Backend models plus auth cutover (grimoire repo)

1. Open `grimoire-service/app/models/mongo.py`. Port these smarthole documents from `smarthole/src/smarthole/models.py`: `Deck`, `Card`, `CardState`, `Review`, `SchedulerConfig`, `Media`.
2. Keep their collection names: `decks`, `cards`, `card_states`, `reviews`, `scheduler_configs`, `media`. Keep their indexes, including `Card` deck plus deleted plus tags indexes and `CardState` user plus card unique index.
3. Do NOT port smarthole `User` or `Session`. Drop cookie sessions (`smarthole_session`, scrypt flow). Keep grimoire JWT: 30-min access plus 7-day refresh, `routes/auth.py` `get_current_user`, enabled check.
4. Replace smarthole `owner`/`user` ReferenceFields with grimoire user key (email string PK). Every smarthole query scoped by login becomes scoped by `current_user.email`.
5. Carry `daily_goal` and `reminder_enabled` onto grimoire `User` or a small `SmartholeProfile` doc keyed by email. Do not add `pw_hash`, `google_sub`, or a `sessions` collection.
6. Feedback clash: grimoire already has a `feedback` collection with a different schema. Store smarthole feedback separately, e.g. `smarthole_feedback`.
7. Single-DB rule: both codebases use mongoengine default alias plus `MONGO_DB_NAME`. Run merged code against one DB only (`grimoire_dev` local, `grimoire_prod` prod). Do not try to hold two default-alias DBs in one process.

## Phase 2 — Namespaced routers (grimoire repo)

Smarthole routes live inline in `smarthole/src/smarthole/app.py` (`@app.*`, no APIRouter). Split into new files under `grimoire-service/app/routes/`:

- `smarthole_decks.py`: `/decks`, `/decks/{id}`, `/decks/{id}/cards`, `/decks/{id}/duplicates`
- `smarthole_cards.py`: `/cards`, `/cards/{id}`, tags PATCH, bulk-tags, DELETE plus restore plus suspend plus unsuspend, due PUT, related
- `smarthole_chat.py`: `/chat`, `/cards/generate`, `/cards/{id}/ai-review` plus `/ai-review/stream`
- `smarthole_import.py`: `/import`, `/export`, `/media/{sha}`
- `smarthole_study.py`: `/next`, `/review/{id}`, `/stats`, `/today`, `/preferences`, `/fsrs` plus settings plus optimize plus reset plus reschedule
- `smarthole_feedback.py`: namespaced smarthole feedback (avoids `/feedback` route plus collection collision)
- `smarthole_admin.py`: overwrite-dev-from-prod under existing admin guard (overlaps `routes/admin_database.py`, keep both guarded)

Mount all under `/smarthole` in `grimoire-service/app/main.py`. Use `/smarthole/build-info` (avoids `/build-info` collision). Keep `/metrics`. Merge the MCP surface (`mcp_oauth`, `mcp_server`, card widget) into one instead of running two. Drop `/api/register`, `/login`, `/logout`, `/me`, `/config`, `/google`, the root HTML `/`, and `/.well-known/oauth-protected-resource/mcp` duplicate. Grimoire `/auth/*` owns auth.

Port services as-is behind the routers: `apkg_import.py`, `fsrs_service.py`, `embeddings.py` (OpenAI `text-embedding-3-small`, 1536 dims, `card_embedding_index`), `ai_review.py` (plus SSE stream), `reminders.py` (streak SMTP cron), `metrics.py`.

## Phase 3 — Frontend `/smarthole` route plus menu (grimoire repo)

1. Copy views from `smarthole-client/src/App.tsx` (Review, Browse, Add, Generate, Import, Stats, Chat, Feedback, Admin, DeckSelect) into `grimoire-client/vite/src/smarthole/Smarthole.tsx` exporting a component taking `{logOut}`.
2. Add `<Route path='/smarthole/*' element={<Smarthole logOut={logOut}/>} />` in `grimoire-client/vite/src/Home.tsx`. Sub-views become internal state or tabs or nested `/smarthole/*` routes; drop the smarthole Drawer.
3. Add catalog entry `{key:'smarthole', label:'Smarthole', path:'/smarthole'}` in `src/appCatalog.ts`. Add menu item plus `getCurrentAppName` branch for `/smarthole` in `src/AppNavigation.tsx`. The Home grid in `src/AppSelector.tsx` picks it up from the catalog.
4. Strip the smarthole shell: `getMe` plus `loadConfig` effect, login wall (`GoogleLogin`, `LoginForm`), login plus register plus `googleLogin` plus logout handlers, `createTheme` plus `ThemeProvider` plus `CssBaseline` plus `GoogleOAuthProvider` plus `AppBar` plus `Drawer` plus `Container` wrappers. Render shared `<AppNavigation logOut title='Smarthole'/>` instead. Grimoire `main.tsx` plus `Auth.tsx` already own theme, Google provider, and login.
5. Re-prefix API calls from `/api` to the `/smarthole` backend prefix. Drop auth endpoints. Keep pure helpers (`fmt*`, `htmlToText`, types, `UI_BUILD_AT`). Resolve name clashes with grimoire `api.ts`: `fmtDate`, `fmtDateTime`, `BuildInfo`, `getBuildInfo`, `UI_BUILD_AT` — rename on import or reuse grimoire versions.

## Phase 4 — Data migration plus embeddings

One-shot Atlas copy: `smarthole_prod` (`decks`, `cards`, `card_states`, `reviews`, `scheduler_configs`, `media`, `feedback`) into `grimoire_prod`. Remap owners to grimoire user email PK. Rename feedback to the separate collection. Rebuild plus backfill card embeddings (`scripts/backfill_card_embeddings.py`), create the vector index (`scripts/create_card_vector_index.py`, cosine, 1536 dims). Then flip DNS `smarthole.cathalanddad.com` to grimoire.

## Phase 5 — Tests

Merge smarthole `tests/` (19 files, about 140 test fns; biggest: review flow, MCP cards, AI review) into `grimoire-service/tests/` using mongomock plus pytest plus httpx patterns. Merge vitest (`App.test.tsx`, `App.views.test.tsx`, `format.test.ts`, `tests/setup.ts`) into grimoire client checks (eslint, `vite build`, `build:admin`).

## Phase 6 — Deploy plus retire

Extend the grimoire pipeline (check job plus OIDC S3 plus CloudFront frontend plus `scp_app_lightsail.sh` backend, `deploy_both.sh`, `docs/deployment.md`, `client_checks.sh`). Retire the smarthole standalone path: `scripts/deploy_lightsail.sh`, `.github/workflows/deploy.yml`, `deploy/smarthole.conf` plus service plus cloudwatch-agent, `prod_start_uvicorn.sh` port 8003, `ssh_lightsail.sh`, port-8123 dev refs (`dev_start_uvicorn.sh`, vite proxy, README localhost:8123, `docs/mcp.md` URLs).

## Order

1 backend models plus auth, 2 routers plus DB index, 3 frontend route plus menu plus api re-prefix, 4 migration plus backfill, 5 merged pytest plus vitest green, 6 grimoire deploy plus DNS flip plus retire smarthole files.
