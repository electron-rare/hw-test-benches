# hw-test-benches

Public repository (GitHub, `electron-rare/hw-test-benches`): benches that try
third-party patches and release candidates on real boards. One directory per
bench, each with its own README, sources, raw captures and comparison output.

## Rules

- Public: no path under `/Users/`, no serial number, no host name, no client
  or employer material. Grep before every push.
- A bench directory holds the code that produced its captures. Do not edit
  the firmware of a bench after its captures were taken; add a new capture
  set instead.
- Third-party code is not copied in: each README says which commits to clone.
  A file adapted from another project keeps its licence header.
- Python: standard library only, run with `python3 -I`.
- Flashing a board is done by the owner or on his explicit request.
- Commits: subject <= 50 characters, body lines <= 72, no AI attribution.
