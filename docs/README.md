# Project site

Static page served by GitHub Pages from this folder. No build step.

- `index.html`: the whole site (markup, styles, script).
- `results.json`: every number the site shows.
- `build_results.py`: rebuilds the `runs` section of `results.json` from harness output.

## Preview locally

```
cd docs && python3 -m http.server 8000
```

Then open http://localhost:8000. Opening `index.html` directly does not work, because the
browser blocks the page from loading `results.json`.

## Put real results on the site

`results.json` currently holds **sample data** (`"meta": {"sample": true}`), which turns on the
yellow SAMPLE DATA banner and stamps.

1. Run `python3 docs/build_results.py <runs_root>`. It reads every `summary.json` under the
   runs folder, replaces `runs`, and sets `sample` to `false`, which removes the banner.
2. Each run's `loop` must match an `id` in the `loops` section. The site has colours for
   `bo`, `agent`, `oneshot`, `random` and `rsi`; other ids are drawn in grey.
3. Edit the `rsi.generations` and `tasks` sections by hand. The `rsi` section is still sample
   data after step 1, so replace it or delete it before publishing real results.
4. `payback_hours` is not produced by the harness yet. The PAYBACK column shows `--` until
   it is added to `summary.json`.

## Publish

Merge this folder to `main`, then in the repo go to Settings, Pages, "Deploy from a branch",
and choose `main` and `/docs`.
