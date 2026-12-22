# Grading images

What the hidden tests of the benchmark repositories run in. `validate_bench` and `grade_bench`
run them with no network and only the checkout, at `/work`, so a repository's packages must be
in the image. These are ordinary container images on GHCR, public and pinned by digest:

| Repository | `grading.image` | Lockfile at | Same dependencies since |
|---|---|---|---|
| `allenheltondev/kids-and-dragons` | `ghcr.io/allenheltondev/nimbus-grading-kids-and-dragons@sha256:8ada56f02be38b21c26cf55df90020858cbbe78bb102f5071ba3e97126471be1` | `f1956a9a05d285ea3be3e061865f15768c14c3ba` | `25f2dd79` (2026-11-12) |
| `allenheltondev/audio-enhancer` | `ghcr.io/allenheltondev/nimbus-grading-audio-enhancer@sha256:69c5fd4276cf96884c050a5a37fc2bf495a14a37266dd8f9a0f12ac25367f031` | `4c9d6a3ee1810aa6f49655ac0ec76e57d88c31a6` | `c310f1d` (2026-12-14) |
| `allenheltondev/llm-eval-harness` | `ghcr.io/allenheltondev/nimbus-grading-llm-eval-harness@sha256:a498f1f00e3a20ce26a4df533fb1021d5128a71ab25cf5359a106f68e9b33752` | `c22370300209f1d096af16f9dcf5023a9e96c6db` | `789f85a` (2026-12-20) |

`olivias-garden-foundation` needs none: its tests use Node's own runner.

A bench names the image as its `grading`, or as one task's:

```json
{"grading": {"image": "ghcr.io/allenheltondev/nimbus-grading-audio-enhancer@sha256:69c5…"}}
```

Validation and grading both read that one field, and it is part of the validation key: a grade
runs in the image its fixture was validated in, and another image needs another validation.

## Commands

| Repository | Command | Report |
|---|---|---|
| kids-and-dragons | `npx vitest run --config vitest.hidden-<issue>.config.ts` | as the config says |
| audio-enhancer | `cd web && npx vitest run --config vitest.hidden-<issue>.config.ts` | as the config says, under `web/` |
| llm-eval-harness | `python -m pytest server/tests/test_hidden_<issue>.py --junitxml=<report>` | as the command says |

**Name the pytest file; do not use `test_hidden_*.py`.** That also matches the repository's own
`server/tests/test_hidden_tests.py` (since 2026-12-21), whose report alone is over the 20 MB a
report may be: every run is `unreadable_report`.

## What is in them

Dependencies only. The build context is the repository's manifests and lockfile.

- **Node:** the packages are at `/node_modules`. Node looks in every directory above the
  importing file, so all of `/work` finds them and the mount hides nothing. `@kad/*` are links to
  `/work/packages/*`, so a workspace is always the checkout's. The entrypoint makes an empty
  `/work/node_modules`, where Vite writes its temporary files: the image itself is read-only.
- **Python:** a virtual environment at `/opt/venv`. `nimbus` is not in it; a `.pth` file names
  `/work/server`, as an editable install of the checkout would.
- **Tools the repositories' own tests start:** git; for kids-and-dragons also `ps` and python3 with
  Pillow and numpy (pinned here, as its `requirements-dev.txt` pins nothing); for llm-eval-harness
  also make.

What they cannot do:

- **kids-and-dragons' art is not in git** (`assets/` is pulled from S3), so a test that reads it
  fails in any checkout without it. No hidden test should.
- **audio-enhancer's `api/` has a lockfile of its own**, which is not installed: `web/` tests may
  import `api/src` files that use no package, and `api/`'s own tests do not run.
- **A task whose base or solution changes dependencies** gets the image's versions. For a base
  older than the last column, compare the manifests with the lockfile commit first.

## Changing one

`grading-images/envs.json` has each lockfile commit. A push that changes `grading-images/` runs
the *Grading images* workflow, which builds each image, proves it with `verify.py`, publishes it
under a tag of its own, proves the published digest again in the microVM's sandbox and only then
prints `PIN name@sha256:...`. Nothing uses a new image until a bench
names it; update the table above when one should.

`verify.py` runs a probe in a fresh checkout with the function validation and grading run hidden
tests with. It must fail by assertion, then pass once the value it wants is added to the checkout's
source. With `--sandbox` (root, bubblewrap) it does so in the microVM's own sandbox:

```bash
cd server && sudo .venv/bin/python ../grading-images/verify.py --sandbox audio-enhancer <image>@sha256:...
```
