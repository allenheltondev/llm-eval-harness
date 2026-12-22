# Spike: hidden tests in a Lambda MicroVM

Phase 0 of [#150](https://github.com/allenheltondev/llm-eval-harness/issues/150). Throwaway
code: nothing in Nimbus uses it, no workflow deploys it, and it is deleted once phase 2 exists.

**The question:** can an x86_64 MicroVM run a task's digest-pinned image with no network and
no docker daemon, and do the gates answer as they do under docker?

## How it works

1. `images.py` pulls the image by digest, checks every byte against it, and unpacks it as a
   directory. Each layer is unpacked inside a chroot, so a link in it cannot lead out.
2. `sandbox.py` is installed as `docker`. It takes the one `docker run` command the gate code
   uses and runs it with bubblewrap, with that directory as the root filesystem and no network.
   Anything it does not know is refused with 125, never run some other way.
3. `cases.py` puts six fixtures through `nimbus.cli.bench_grading.validate_task`, unchanged:
   a freeze commit, a ref-based one, one that needs the image, and three that must fail.
4. `run.py` compares the answers with `expected.json`, which `expected.sh` took from real
   docker. It also runs `probe.py` in the sandbox, and outside it as a control.

The microVM's role can only write its log. The run takes no secret and reads nothing of yours.

## Run it on AWS

In CloudShell, with credentials that can create an S3 bucket, two IAM roles, a log group and
MicroVMs. It makes its own stack, `nimbus-validator-spike`, and touches nothing else.

```sh
git clone -b claude/wizardly-gates-z02ivh https://github.com/allenheltondev/llm-eval-harness.git spike
cd spike/spikes/microvm-validator
./spike.sh          # builds, runs once, prints the result
./spike.sh clean    # deletes everything it made
```

`"ok": true` and `PASSED` answer the question with yes. Otherwise `failed` says what did not
hold. `seconds` is what each step took, and `facts` what the machine is. To try an image of
your own: `GRADING_IMAGE=name@sha256:... ./spike.sh run`. It needs `python3` for the probe, and
`same_as_docker` is then `null`, because the expected answers name the image.

## Locally

```sh
./spike.sh context /tmp/ctx && docker build -t nimbus-spike /tmp/ctx
docker run --rm --privileged --entrypoint python3.12 nimbus-spike -I /opt/spike/run.py \
  "{\"image\": \"$(cat grading-image)\"}"
docker run --rm --privileged -v "$PWD/test_spike.py:/t.py:ro" --entrypoint python3.12 nimbus-spike /t.py
./expected.sh       # only after changing cases.py or grading-image
```

## Found so far (local, 2026-12-22)

On an ordinary x86_64 Linux machine, in the image built on AWS's own MicroVM base:

- All six cases answer exactly as under docker, down to digests and counts.
- The sandbox sees only a loopback interface, no credentials, no Nimbus files, and can write
  only to `/tmp` and the checkout. The same user outside it reached the internet, so the
  probe can tell. With the network left shared, the run fails naming the leak.
- A 43 MB image takes about 2.5 seconds to pull and unpack; the gates about 9.

**Not known until it runs on AWS:** whether bubblewrap can make its namespaces under the
MicroVM's kernel for an ordinary user, how x86_64 is accepted by the API (the request's shape
is taken from Updraft's working ARM64 deployment), start-up time, and cost.

## Differences from docker to settle before phase 2

- The root filesystem is read-only, with an empty `/tmp`, `/var/tmp` and `/run`. An image
  whose tests write elsewhere works under docker and would fail here.
- No seccomp filter. The microVM is the boundary behind the sandbox.
- Layers compressed with zstd are refused (`image_layer_zstd`).
- Public registries limit anonymous pulls: `image_rate_limited`.
