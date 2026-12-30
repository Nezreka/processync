# Provenance: the Hear fingerprint

Copies of SoulSync's own code. A fingerprint only matches one made by the same
steps, so a fix belongs in SoulSync first and these are refreshed from it.

| Here | From SoulSync | Adaptations |
|---|---|---|
| `fpv1.py` | `core/hear/fpv1.py` | none, verbatim |
| `extract.py` | `core/hear/extract.py` | the import; `landmarks` takes the job's cancel flag and looks at it between blocks; the decode runs through a tracked ffmpeg; no analysis child process |

- Source repo: `Nezreka/SoulSync`
- Copied: 2026-12-29, format version 1

`tests/test_hear.py` holds the digest of a made-up song's fingerprint. SoulSync
has the same digest in its own tests, so the two can't drift apart unnoticed.
