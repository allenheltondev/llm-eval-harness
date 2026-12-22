#!/bin/sh
# Vite writes beside the packages it finds (.vite-temp, .vite), and /node_modules is read-only
# where the tests run. The nearest node_modules is the checkout's once it has one, even empty;
# packages are still found in /node_modules, above it.
mkdir -p /work/node_modules 2>/dev/null
exec "$@"
