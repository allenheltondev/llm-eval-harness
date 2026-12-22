"""The bench validator's machine as a Lambda MicroVM: no docker daemon.

:mod:`.hooks` is the image's entrypoint. It runs :mod:`nimbus.worker.bench_validator`, the
validator, with :mod:`.sandbox` installed as its ``docker``; :mod:`.images`
unpacks the pinned grading image that the sandbox runs in.
"""
