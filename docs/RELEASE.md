# Publishing a release

Two ways to put a version on PyPI, one preferred.

## Trusted publishing (preferred, no secret)

Pushing a tag `vX.Y.Z` publishes, provided the tag matches `version` in `pyproject.toml`. PyPI trusts this
repository through an OpenID Connect publisher, so there is no token in the repository or in Actions:

```
Publisher      GitHub
Repository     gamai-io/invoice-evidence
Workflow       release.yml
Environment    pypi
```

Configured on 2026-12-06 at
`https://pypi.org/manage/project/gamai-invoice-evidence/settings/publishing/`.

The workflow builds, checks the archives, installs the wheel to prove the CLI imports, and only then uploads with
`attestations: true`, which is what gives the files their PEP 740 provenance. A version that is already on PyPI is
reported and skipped, so re-tagging an old commit is green instead of a duplicate-file failure.

```bash
python3 - <<'PY'                     # bump first, in a PR
import pathlib; p = pathlib.Path("pyproject.toml")
p.write_text(p.read_text().replace('version = "0.8.7"', 'version = "0.8.8"'))
PY
git tag -a v0.8.8 -m "release 0.8.8"
git push origin v0.8.8
gh run watch --repo gamai-io/invoice-evidence
```

## Token (fallback, needs a person with the secret)

If OIDC ever breaks (a renamed workflow, a moved repository), the account token still works. It lives only in
`/root/.gama_api_keys.env` on the operator host and in the `pypi` environment secret; it is never written to a
checkout.

```bash
python3 -m build
TWINE_USERNAME=__token__ TWINE_PASSWORD="$(grep '^PYPI_TOKEN=' /root/.gama_api_keys.env | cut -d= -f2-)" \
  python3 -m twine upload --non-interactive dist/*
```

A token upload carries no attestation: prefer the tag.

## After either path

```bash
curl -s https://pypi.org/pypi/gamai-invoice-evidence/json | python3 -c \
  "import json,sys; d=json.load(sys.stdin); print(d['info']['version'], [f['filename'] for f in d['releases'][d['info']['version']]])"
python3 -m venv /tmp/check && /tmp/check/bin/pip -q install 'gamai-invoice-evidence[api]' && /tmp/check/bin/floorcopilot --version
```
