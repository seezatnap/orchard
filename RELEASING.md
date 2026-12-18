# Publishing Orchard

The public repository contains source, guides, tests and a demonstration screenshot. Keep deployment helpers, machine configuration, keys, job data, local feedback and generated builds outside the commit.

1. Set the same numeric version in `releases.VERSION`, `worker.WORKER_VERSION`, `Install.command` and `coordinator/Info.plist`. Increment both Mac build numbers. Document launcher changes separately from worker engine changes.
2. Review the diff and run `python -m unittest` and `node --test test_login.cjs`. Scan the checkout and inspect the release assets for secrets. Check that the worker engine is compatible with the 0.6.20 launcher and that the Mac builds target Apple silicon.
3. Push the reviewed commit to main. When CI is green, push a matching tag such as `v0.6.27`. In GitHub Actions run **Mac build and integration tests** manually with that tag selected. Branch builds never publish. The release job requires matching versions, successful tests and a tag. It creates a draft, so review the assets and write the release notes before clicking **Publish release**.
4. Verify the public downloads and SHA256SUMS. Coordinators check for a published stable release at startup and hourly. To roll out gradually, start with one worker and confirm its new version in Fleet.

The Mac packages are ad-hoc signed. The installer checks GitHub's SHA-256 metadata and supports a separately trusted digest via --sha256. Protect tag creation, release publishing and the GitHub account. Never replace a published asset under an existing tag. Publish a new patch version instead.
