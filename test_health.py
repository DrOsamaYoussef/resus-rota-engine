"""The /health revision must be the build's own, or say unknown.

A revision string kept in the source reads the same for two different engines,
so /health could answer rev-2026-12-21-i while serving code built after it - and
that is what happened on 21 Dec, when the engine was fixed and deployed and the
label did not move. These tests pin the two honest answers and the fingerprint
that still tells two images apart.

Run with: python3 -m unittest test_health -v
"""
import importlib
import os
import unittest

import job_server


def _reload_with(revision):
    """Reload the server with ENGINE_REVISION set, or with nothing set at all."""
    if revision is None:
        os.environ.pop('ENGINE_REVISION', None)
    else:
        os.environ['ENGINE_REVISION'] = revision
    try:
        return importlib.reload(job_server)
    finally:
        os.environ.pop('ENGINE_REVISION', None)


class HealthRevisionTest(unittest.TestCase):
    def tearDown(self):
        os.environ.pop('ENGINE_REVISION', None)
        importlib.reload(job_server)

    def test_the_revision_is_the_value_the_build_handed_in(self):
        module = _reload_with('d3b99e4aa286b5b52cda22943edfb29d46a84301')
        self.assertEqual(
            'd3b99e4aa286b5b52cda22943edfb29d46a84301',
            module.health_payload()['imageRevision'])

    def test_the_revision_says_unknown_when_no_build_handed_one_in(self):
        module = _reload_with(None)
        self.assertEqual('unknown', module.health_payload()['imageRevision'])

    def test_a_blank_revision_is_unknown_not_an_empty_label(self):
        module = _reload_with('   ')
        self.assertEqual('unknown', module.health_payload()['imageRevision'])

    def test_the_payload_fingerprints_the_code_it_is_serving(self):
        module = _reload_with(None)
        payload = module.health_payload()
        self.assertIs(True, payload['ok'])
        self.assertEqual('cpsat_engine', payload['solver'])
        digest = payload['sourceDigest']
        self.assertEqual(12, len(digest))
        int(digest, 16)


if __name__ == '__main__':
    unittest.main()
