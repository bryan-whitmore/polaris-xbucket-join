"""Unit tests for the pure logic in vms/provision.py.

Nothing here talks to a cluster. The policy builder and the Trust Policy
merge are the two places where a silent mistake costs someone else's demo,
so they are tested; the VMS calls around them are probed interactively
instead, per the project's testing rules.
"""

import json
import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, 'vms'))

import provision  # noqa: E402  (path set above)


class TestRoleIdentityPolicy:
    def test_covers_both_buckets_at_bucket_level(self):
        doc = provision.role_identity_policy(['bucket-a', 'bucket-b'], 'tables')
        bucket_level = doc['Statement'][0]
        assert bucket_level['Resource'] == ['bucket-a', 'bucket-b']
        assert 's3:ListBucket' in bucket_level['Action']

    def test_object_actions_are_confined_to_the_prefix(self):
        doc = provision.role_identity_policy(['bucket-a', 'bucket-b'], 'tables')
        prefixes = doc['Statement'][1]['Resource']
        assert prefixes == ['bucket-a/tables/*', 'bucket-b/tables/*']
        assert not any(r.endswith('/*') and '/tables/' not in r for r in prefixes)

    def test_resources_are_bare_strings_not_arns(self):
        """VAST identity policies reject full ARNs in Resource."""
        doc = provision.role_identity_policy(['bucket-a'], 'tables')
        for statement in doc['Statement']:
            for resource in statement['Resource']:
                assert not resource.startswith('arn:')

    def test_grants_no_write_outside_the_prefix(self):
        doc = provision.role_identity_policy(['bucket-a'], 'tables')
        writes = {a for s in doc['Statement'] for a in s['Action']
                  if a in ('s3:PutObject', 's3:DeleteObject')}
        writing_statements = [s for s in doc['Statement']
                             if writes & set(s['Action'])]
        for statement in writing_statements:
            assert all(r.startswith('bucket-a/tables/') for r in statement['Resource'])


class TestMergeTrust:
    WANTED = {'Version': '2012-10-17',
              'Statement': [{'Effect': 'Allow',
                             'Principal': {'User': ['new-signer']},
                             'Action': 'sts:AssumeRole'}]}

    def test_absent_policy_takes_ours(self):
        assert provision.merge_trust(None, self.WANTED) == self.WANTED

    def test_existing_signer_is_kept(self):
        current = json.dumps({'Version': '2012-10-17',
                              'Statement': [{'Effect': 'Allow',
                                             'Principal': {'User': ['old-signer']},
                                             'Action': 'sts:AssumeRole'}]})
        merged = provision.merge_trust(current, self.WANTED)
        assert merged['Statement'][0]['Principal']['User'] == ['new-signer', 'old-signer']

    def test_merge_is_idempotent(self):
        once = provision.merge_trust(json.dumps(self.WANTED), self.WANTED)
        twice = provision.merge_trust(json.dumps(once), self.WANTED)
        assert once == twice
        assert twice['Statement'][0]['Principal']['User'] == ['new-signer']

    def test_scalar_user_is_normalised_to_a_list(self):
        current = json.dumps({'Statement': [{'Principal': {'User': 'old-signer'},
                                            'Action': 'sts:AssumeRole'}]})
        merged = provision.merge_trust(current, self.WANTED)
        assert merged['Statement'][0]['Principal']['User'] == ['new-signer', 'old-signer']

    def test_wildcard_principal_is_left_alone(self):
        """Never narrow a role someone else configured as Principal: *."""
        current = json.dumps({'Statement': [{'Principal': '*',
                                            'Action': 'sts:AssumeRole'}]})
        merged = provision.merge_trust(current, self.WANTED)
        assert merged['Statement'][0]['Principal'] == '*'

    def test_unparseable_policy_falls_back_to_ours(self):
        assert provision.merge_trust('not json', self.WANTED) == self.WANTED


class TestNotebookIsGenerated:
    def test_join_notebook_agrees_with_its_generator(self):
        script = os.path.join(REPO, 'jupyter', 'notebooks', 'gen_join_notebook.py')
        r = subprocess.run([sys.executable, script, '--check'],
                           capture_output=True, text=True)
        assert r.returncode == 0, r.stdout + r.stderr
