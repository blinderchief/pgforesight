# foresight-frontend

Vite + React 19 + TypeScript + Tailwind v4 single-page app for Foresight.

See the top-level [README](../README.md) for the full project.

## Develop

```sh
pnpm install
pnpm dev          # http://127.0.0.1:5173
pnpm typecheck
pnpm build
```

The dev server proxies `/api/*` to the backend at `127.0.0.1:8787`. Start the backend in a sibling terminal:

```sh
cd ../backend && uv run foresight-api
```

## ⚠️ Path with `#`

Vite cannot resolve module URLs through directories whose path contains `#` (it's the URL fragment separator). If your project lives at e.g. `/Users/you/Building#1/...`, **move the repo** to a path without `#` before running `pnpm dev` or `pnpm build`. Backend works either way.
