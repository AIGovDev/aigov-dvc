# AIGov Core × DVC: approval-bound artifact release

An independently runnable, local reference demonstrating the difference between selecting versioned data/model artifacts and authorizing a consequential release operation. This is not a DVC feature, upstream integration, production deployment, or attestation by DVC. It is an external example, using the official DVC Python library and CLI plus AIGov Core's native signed executor.

## Flow

1. A disposable local Git repository tracks synthetic dataset and synthetic affine-coefficients model files with actual `dvc init`, `dvc config`, and `dvc add` commands. Three Git commits record the initial pair, changed data only, and changed model only.
2. The external fixture requires a full commit ID (not a branch/tag), reads the committed .dvc descriptors and obtains data/model bytes via DVC's public `dvc.api.open(..., rev=...)` API. It checks each small file against the DVC pointer's recorded size and MD5 identity and computes independent SHA-256 digests of the payloads and pointer bytes. The local fixture's result is a proposal containing these digests and the exact Git revision. The test additionally calls `dvc.api.read` on an older revision while HEAD points to a new one.
3. Three roles use the native Core agent, approver, and executor SDK. The fixture obtains a synthetic operator's approval for the exact proposal, submits the operation, then uses a signed authorization with the executor's execution store. The performer re-reads both DVC objects and pointer identities before updating a local JSON release pointer. The test independently reads the resulting pointer and verifies the Core run. The pointer change is not a training, inference, registry, cluster, or production model release.

## Tested dependency scope

- Official DVC 3.67.1, [upstream release](https://github.com/treeverse/dvc/releases/tag/3.67.1), [Python read API](https://doc.dvc.org/api-reference/read), [Python open API](https://doc.dvc.org/api-reference/open), and Apache-2.0 upstream license.
- Public AIGov Core commit `296fc39571f77113e5ef5fee9c41a51b729d9056`, native `aigov_audit` built with the pinned build revision and Python SDK 0.4.0rc1 installed from the matching public checkout. Tests assert the actual running server revision from its health endpoint.
- PostgreSQL 16.2; Python 3.12.16; fully resolved test dependencies in `requirements-tested.txt`. The test harness creates disposable loopback PostgreSQL and Core instances with separate synthetic actors.

From a trusted local machine with Python 3.12, Git, Rust toolchain compatible with the specified Core source, and PostgreSQL utilities (`initdb`, `pg_ctl`), clone the public AIGov Core repository at the exact revision above, then:
 
```sh
export CORE=/absolute/path/to/aigov-core
git -C "$CORE" checkout 296fc39571f77113e5ef5fee9c41a51b729d9056
(cd "$CORE/rust" && AIGOV_BUILD_REVISION=296fc39571f77113e5ef5fee9c41a51b729d9056 cargo build --bin aigov_audit)
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-tested.txt
pip install -e "$CORE/python"
export AIGOV_TEST_CORE_BINARY="$CORE/rust/target/debug/aigov_audit"
export AIGOV_TEST_PG_BIN="$(pg_config --bindir)"
pytest -q -s
```

Run as a non-root user with local Git and DVC configuration under your control. No external storage, credentials, weights, user/customer data, or model binaries are needed. The fixture's repository and data are generated in pytest's temporary directories.

## Observed results

12 tests passed. One direct DVC CLI/API control reads the specific earlier version and verifies separate data/model revision identities. Eleven actual Core-integrated release scenarios independently check local release pointer bytes and ledger verification. The one authorized release changes the local pointer and records a receipt. Ten negative scenarios leave the pointer unchanged and record no execution receipt: revised data, revised model with unchanged data, nonexistent commit, mutable HEAD alias, tampered data cache bytes, tampered model cache bytes, missing data cache object, missing model cache object, missing approval, and unavailable Core. See `results.json` for exact statuses.

## Limitations

This is a deterministic synthetic fixture with locally generated Git commits, DVC cache and local state. The DVC project configuration, repository paths, application caller, and performer are trusted. MD5 here identifies ordinary DVC cache entries and is checked for file-pointer consistency; the authorization additionally binds independent SHA-256 values of observed exact bytes. No external storage integrity, distributed Git identity/authorship, remote DVC service, remote cache, concurrency, file-system transaction, process crash/recovery, atomic digest-plus-pointer change, isolation from a direct writer, or policy semantics beyond this selected fixture were tested. The sample does not claim model training provenance, general deployment safety, legal compliance, production use, or a full Compliance Engine integration. No DVC project code is included. The test harness adapts the already-public AIGov × Great Expectations native Core/PostgreSQL fixture ([commit](https://github.com/AIGovDev/aigov-great-expectations/tree/b8f943e22d1cb79aa668af91d9fe8512552695ba)); its existing AGPL-3.0 remains applicable. New example code is licensed under AGPL-3.0-only (see LICENSE). The upstream DVC Apache-2.0 license remains unchanged. This reference includes no upstream DVC implementation.
