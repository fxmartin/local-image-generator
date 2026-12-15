# lig reference

Detail behind the [README](../README.md): flags, config keys and edge behaviour.

## Configuration

Settings resolve in this order: command-line flag > `LIG_*` environment variable >
`~/.config/lig/config.toml` (platform config dir) > built-in default. Nested keys use `__` in
env vars, e.g. `LIG_SERVE__BIND`.

- `lig config show` prints every effective value, which layer it came from
  (`flag`, `env`, `file` or `default`) and the config file path used.
- `lig config init` writes a commented `config.toml`; it refuses if one already exists.
- Unknown keys in the file produce a warning naming the key and line; the run continues.
- `engines.sdcpp.extra_args` (list of strings; env `LIG_ENGINES__SDCPP__EXTRA_ARGS`, split
  shell-style) is appended verbatim to the `sd-cli` command line, e.g.
  `["--model-args", "qwen_image_2_1_prefix_cache=false"]`.
- `engines.mlx.quantize` (`"4"`, `"8"` or `"none"`; env `LIG_ENGINES__MLX__QUANTIZE`; default
  `"8"`) selects mflux's `QwenImage21` quantization; `"none"` runs bf16.
- `engines.mlx.model_path` (directory; env `LIG_ENGINES__MLX__MODEL_PATH`; default unset) loads a
  checkpoint saved by `mflux-save --model qwen-image-2.1 --quantize 8 --path DIR` instead of
  quantizing the ~30 GB bf16 weights on every load (434 s vs 3.8 s on the M3 Max). `quantize` is
  ignored when it is set; a missing directory makes the engine unavailable.
- `engines.mlx.image_strength` (`0.0`-`1.0`; env `LIG_ENGINES__MLX__IMAGE_STRENGTH`; default
  `0.6`) is the mflux img2img strength `lig edit --engine mlx` uses when `--strength` is
  omitted.
- `output_dir` and `models_dir` expand a leading `~` to your home directory.

Model weights are cached under the platform cache dir (`~/.cache/lig/models` on Linux);
override with `LIG_MODELS_DIR` or `models_dir`. The directory is created on first use. The `mlx`
engine is the exception: it is not in the registry, so `lig models pull`/`list`/`prune` do not
see it; mflux downloads `Qwen/Qwen-Image-2.1` itself into `models_dir/mflux` on first use.

`lig models list [--engine sdcpp] [--json]` shows each artifact's name, role, engines, size,
license and status (`installed`, `missing`, `partial` = a `.part` file exists, `unverified` =
present without a `.sha256.ok` marker), plus total cache size and free disk.

`lig models pull [NAME | --for ENGINE [--quant Q]] [--force]` downloads weights into the cache.
`--for` (alias `--engine`) pulls exactly the set that engine needs on this platform: the registry
default (the first set listed, named in the output as `set: sdcpp-q4 (quant q4, registry default)`)
or, with `--quant q8`, the matching alternative. An engine with no set for this platform (e.g.
`--for mlx` on Linux) exits 2 with `unsupported platform`; an unknown `--quant` exits 2 listing the
choices. It prints the
total bytes to fetch and the free disk first, and refuses if free disk is under total + 2 GB
(`--force` overrides). Interrupted downloads resume from the `.part` file with an HTTP `Range`
request (a server that ignores it triggers a warning and a restart from zero). The sha256 is
checked on completion: a mismatch renames the file `.corrupt`, prints expected and actual
hashes, exits 1 and writes no marker. Verified artifacts are skipped as `already installed`;
`--force` re-downloads them.

`lig models verify [NAME]` re-hashes installed artifacts (all of them by default) with a progress
bar. Healthy files print `NAME: ok`; a mismatch is reported, its `.sha256.ok` marker removed
and the command exits 1. `lig models rm NAME [--yes]` deletes the artifact and any `.part` /
`.corrupt` leftovers after a confirmation showing the size, and warns first if the configured
default engine needs it. `lig models path NAME` prints the absolute path of an installed
artifact; if it is not installed it prints nothing and exits 1.
`lig models prune [--yes]` lists cached artifacts that belong to no engine set for this platform
(retired or other-platform weights) with their sizes and deletes them after one confirmation.

The shipped registry seeds three sets: `sdcpp-q4` (default: Q4_K transformer, Qwen3-VL-8B Q4_K_M
text encoder, 2.1 VAE, mmproj), `sdcpp-q8` (Q8_0 transformer instead; opt-in alternative) and
`ncnn-bf16` (the ~31 GB BF16 model folder, stored under `qwenimage21/` in the cache). Each
entry records its license and the engine build it was measured with (`pinned_engine`). The
transformer, VAE and ncnn files are under the Qwen Research License (research/evaluation use
only), not Apache-2.0. The 2.1 VAE is not interchangeable with earlier Qwen-Image VAEs.

Keys: `engine`, `output_dir`, `models_dir`, `default_host`, `hosts.NAME` (a `[hosts]` table of `NAME = "http://host:port"`), `ncnn_binary`, `ncnn_model_dir`, `steps`, `size`, `serve.bind`, `rewriter.endpoint`, `rewriter.model`, `engines.sdcpp.extra_args`, `engines.mlx.quantize`, `engines.mlx.image_strength`.
The `ncnn` engine needs `ncnn_binary` (or `qwenimage-ncnn-vulkan` on `PATH`) and `ncnn_model_dir` (the `qwenimage21/` folder); it prints no per-step progress, so expect a spinner with elapsed time.
The `mlx` engine (macOS arm64 only, needs the `mlx` extra) runs mflux's `QwenImage21` in-process and keeps it warm between `lig serve` jobs. `lig edit --engine mlx` maps onto mflux's img2img path
(`image_path` set to the reference image, `image_strength` from `--strength` or `engines.mlx.image_strength`,
default `0.6`) rather than sd.cpp's instruction editing (see "Editing" below); `capabilities()` checks the
installed mflux's `generate_image` signature for `image_path`/`image_strength` and reports `supports_edit`
accordingly, so an mflux version without them exits 4 with `edit unsupported: ...` instead of failing mid-run.

## Editing

`lig edit IMAGE PROMPT [--size WxH] [--steps N] [--seed S] [--engine E] [--strength 0..1] [--host NAME] [--out DIR] [--force]`
applies an edit to an existing image and writes a new PNG plus sidecar; the sidecar records the
source's `source_path` and `source_sha256`. With no `--size`, the output is the source size
rounded down to multiples of 32, and the command says so. Exit 4 if the engine cannot edit (e.g.
the sdcpp `mmproj` weight is missing, or mflux's `QwenImage21` lacks img2img support), 2 if IMAGE
is not a readable image. With `--host` the image is uploaded to the server; the sidecar's
`source_path` stays the local file.

`sdcpp` follows PROMPT as an instruction ("make the teapot blue") via its `mmproj` vision path.
`mlx` has no instruction-editing path at the pinned mflux version -- it runs plain img2img:
PROMPT still guides denoising, but `--strength` (0.0-1.0, default `engines.mlx.image_strength` =
0.6) controls how far the result moves from IMAGE. Lower strengths (0.3-0.5) stay close to the
source; 0.6-0.8 allows a bigger change; above ~0.9 the source barely constrains the result.

## Generating

`lig generate PROMPT [--rewrite | --prompt-from FILE.json] [--size WxH] [--steps N] [--seed S] [--engine E] [--host NAME [--wait]] [--out DIR] [--negative TEXT] [--guidance G] [--transparent] [--force] [--quiet]`
writes a PNG and a JSON sidecar to `~/Pictures/lig` (or `--out` / `output_dir`) and prints the PNG path
as its last line. Flags override `LIG_*` env, which overrides `config.toml`. On Linux, with no
`--size`/`--steps` flag or config value, it uses 768x768 and 30 steps (the XPS local fallback).
`--engine fake` renders a seeded gradient without weights.
`--transparent` writes an RGBA PNG with a transparent background: on `sdcpp` it wraps the prompt
in Qwen-Image-2.1's documented alpha form (`This is an RGBA image with transparency. PROMPT. The
image has alpha channel and the background is transparent.`). Engines without alpha support (`ncnn`)
exit 4; the sidecar records `transparent`.

`--rewrite` first expands PROMPT through an OpenAI-compatible chat endpoint named by
`rewriter.endpoint` (the base URL; `/chat/completions` is appended) and `rewriter.model` in config
(env `LIG_REWRITER__ENDPOINT`, `LIG_REWRITER__MODEL`). On the tailnet that is the larm gateway on
the M3 Max: `endpoint = "http://100.84.13.82:8800/v1"`, `model = "gemma-4"`. The gateway needs an
API key, which never goes in config.toml: lig sends `LIG_LLM_API_KEY`, else the contents of `llm.key`
beside config.toml (`chmod 600`), as a Bearer token, and sends none when neither is set. A `429` or
`503` (gateway busy loading a model or rate-limiting) is retried once after its `Retry-After`
(capped at 30 s); a `401` names where the key comes from. The
expansion is printed to stderr before generation (not with `-q`) and used for the run; the sidecar's
`prompt` is the expansion and `original_prompt` is what you typed (also the `lig:original_prompt` PNG
text chunk). The system prompt lives in `lig/core/rewriter.py`. If the endpoint is unreachable or
answers badly, `lig` asks whether to continue with the original prompt (declining exits 1); with no
terminal on stdin it warns and continues. `--rewrite` without both config keys exits 2.
`--prompt-from FILE.json` replaces PROMPT with the `prompt` of a saved sidecar (its expansion, if it
had one) and makes no rewriter call, so a good expansion is reused for free; it carries
`original_prompt` forward and cannot be combined with PROMPT or `--rewrite` (exit 2).

Progress goes to stderr: on a terminal, a bar with `step 12/40`, elapsed and ETA (a spinner with
elapsed time for `ncnn`, which reports no steps), then load and total times. When stdout is not a
TTY or `NO_COLOR` is set, it prints plain lines at most once per 10 % with no ANSI codes.
`--quiet`/`-q` suppresses progress and prints only the final path.

Exit codes: 0 ok, 1 engine error, 2 usage (bad size, unknown engine, invalid config), 3 memory
pre-flight refusal (`--force` overrides), 4 engine unavailable (the message carries the reason;
run `lig doctor`). A negative prompt does nothing at guidance 1, so `lig` warns and suggests `--guidance`.

## Job queue (`lig serve`)

`POST /v1/generate?queue=1` puts the job on the daemon's in-memory queue (one job runs at a
time) and answers `202` at once with `{"id", "state", "position"}` and a `Location` header, so two
clients or a `lig seeds` batch never hold a connection on the lock. `GET /v1/jobs/{id}` returns
`{"id", "state", "position", "progress": {step, total, elapsed}}` plus `result` (the same envelope
as `/v1/generate`) once `done`, or `error {message, log_tail}` when `failed`; `state` is one of
`queued`, `running`, `done`, `failed`, `cancelled`, and `position` counts the jobs ahead of it
(`0` = running). `DELETE /v1/jobs/{id}` cancels a queued or running job (the engine is aborted
at its next step) and answers `409` for one that already finished. Jobs are kept in memory only:
a daemon restart loses them and clients get `404`; the last 32 finished jobs are retained.
`lig generate --host NAME --wait` uses this path: it queues the job, polls it, shows the same
progress bar, and cancels the job on the daemon if you press Ctrl-C. `--wait` needs the remote
engine (exit 2 otherwise); `lig edit` is not queued.

## Comparing seeds

`lig seeds PROMPT [--count N] [--seed-start S]` (plus the `generate` flags except `--seed`) renders
N images (default 4, max 8) one after another with consecutive seeds, so you can compare
compositions before a long render. Each PNG and sidecar carries the same `batch_id`. Without
`--seed-start` a random start is chosen and printed as `seed start: S`. If a seed fails, the images
already written are kept, the error names the seed, and the exit code is 1. `--count` outside 1-8
exits 2.

Unless `--no-sheet` is given, the run also writes `<batch_id>_sheet.png`: a near-square grid of
the renders (2×2 for 4, 3×3 for up to 8), each tile downscaled to 512 px on its long edge and
labelled with its seed. Its `.json` sidecar lists the member files and seeds.

## Comparing sizes

`lig sizes PROMPT --sizes WxH,WxH,... [--seed S]` (plus the `generate` flags except `--size` and
`--seed`) renders the same seed at up to 8 sizes, one after another, e.g.
`--sizes 1024x1024,1536x864,864x1536` to choose the framing for a slide or a post header. Every
size is validated first (multiples of 32); a bad or duplicate size exits 2 before anything renders.
The tiles are not upscales of each other: a larger size yields a new composition, not the same
picture with more pixels. Each PNG and sidecar carries the same `batch_id`; without `--seed` a
random one is chosen and printed as `seed: S`.

Unless `--no-sheet` is given, the run writes `<batch_id>_sheet.png`, built like the seeds sheet but
with each tile labelled `WIDTHxHEIGHT`; its `.json` sidecar lists files, seeds and labels.

## Diagnostics

`lig doctor` prints platform facts (OS, arch, Vulkan ICD, Metal, oneAPI, RAM total/available,
models dir, disk free) and a table of every known engine with `available` or
`unavailable: <reason>` plus the weights cached for it. `lig doctor --json` emits the same data
for scripting.

## Benchmarking

```
lig bench [--engines sdcpp,ncnn] [--size 768x768] [--steps 30] [--runs 3]
lig bench compare bench/A.json bench/B.json   # same host only; prints a delta table
lig bench render bench/<date>_<host>.json     # Markdown table for docs/bench/
```

`lig bench` runs a fixed prompt and seed on each engine, prints load s, s/step, total s,
peak RSS and the image hash, and writes `bench/<date>_<host>.json` (all runs kept, median
reported). Unavailable engines are listed as skipped with the reason.
