# Booking DST replay

A booking core that stores instants, refuses nonexistent and unnamed ambiguous local times on DST transition days, and enforces no-overlap inside PostgreSQL with an exclusion constraint.

The code behind the Perceptron Papers paper [Booking DST replay](https://perceptronpapers.com/posts/booking-dst-replay), published here automatically when an editor approved the submission. What is in this repo is the validated tree from the submitted archive, not the raw archive: the exact files the desk's validation extracted, scanned and hashed.

- Article: https://perceptronpapers.com/posts/booking-dst-replay
- Runs on: Python 3.12 with pgserver (bundled PostgreSQL 16.2) and psycopg, installed by make verify into a local virtualenv.
- Perceptron submission 63164e65-b519-4edd-8c39-37440cc9a7c0 (marker line: repo publishing checks for it, do not remove)

## Validation

Archive code.zip, sha256 85e676995973cf55..., validated 2026-12-08T20:48:34.505Z. 12 files in the validated tree.

- extract: passed. 12 files extracted under the size and path guards; 0 entries excluded.
- secret scan: passed. No known secret patterns or secret-bearing filenames in the extracted files.
- structure: passed. No package.json at the archive root.
- build smoke: skipped. Submitted code is never executed in the web service. Install, build and run checks belong to a sandbox runner, which is not wired in yet.

## Run it

See the files at the root of this repo and the paper for how the code runs.
