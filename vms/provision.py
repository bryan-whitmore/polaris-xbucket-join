#!/usr/bin/env python3
"""Provision the VAST side of the cross-bucket join demo, idempotently.

Creates, on the cluster named in vms/.vms.env:

  * two S3 buckets (VAST Views) on the S3 Native view policy, one per
    half of the join;
  * one identity policy whose Resource list spans both buckets, and the
    AIM Role that carries it, with a Trust Policy naming only the signer;
  * the signer user itself, whose permanent key Polaris signs AssumeRole
    with, written into polaris/.env.secrets.

Both bucket names, the shared prefix and the role ARN are read from
polaris/.env, so this script and Polaris cannot disagree about them.

Usage:
    ./vms/provision.py [--dry-run] [--rotate-keys]

An S3 secret is returned exactly once, at creation. The script writes it
straight into its mode-600 destination and prints only field names.
Re-running is safe: existing objects are patched to match, and a key is
minted only for an identity that has none (or always, with --rotate-keys).
"""

import argparse
import json
import os
import re
import stat
import sys

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VASTPY_SITE = '/home/vastdata/.local/venvs/vast-admin-mcp/lib/python3.12/site-packages'
if os.path.isdir(VASTPY_SITE):
    sys.path.insert(0, VASTPY_SITE)

# Imported lazily rather than fatally: the policy builders below are unit
# tested on machines that have no vastpy and no cluster to reach.
try:
    import vastpy
except ImportError:
    vastpy = None

SIGNER_USER = 'polaris-xbucket-sts'
ROLE_POLICY = 'polaris-xbucket-pol'
LOCAL_PROVIDER_ID = 1


def read_env(path):
    env = {}
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                env[k.strip()] = v.strip()
    return env


def write_env_values(path, values):
    """Replace KEY=... lines in place, preserving comments and order."""
    with open(path) as f:
        lines = f.readlines()
    remaining = dict(values)
    out = []
    for line in lines:
        m = re.match(r'^(\w+)=', line)
        if m and m.group(1) in remaining:
            out.append(f'{m.group(1)}={remaining.pop(m.group(1))}\n')
        else:
            out.append(line)
    for k, v in remaining.items():
        out.append(f'{k}={v}\n')
    with open(path, 'w') as f:
        f.writelines(out)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def role_identity_policy(buckets, prefix):
    """One policy covering both buckets, which is the point of the demo.

    Polaris 1.7.0 holds exactly one storageConfigInfo per catalog, so a
    catalog spanning two buckets vends one role for both. Every object
    action stays confined to <bucket>/<prefix>/*; ListBucket has no
    prefix-scoped form without a Condition, so it is granted bucket-wide
    on both buckets.
    """
    return {
        'Version': '2012-10-17',
        'Statement': [
            {'Sid': 'BucketLevel', 'Effect': 'Allow',
             'Action': ['s3:ListBucket', 's3:GetBucketLocation'],
             'Resource': list(buckets)},
            {'Sid': 'TablePrefixes', 'Effect': 'Allow',
             'Action': ['s3:GetObject', 's3:PutObject', 's3:DeleteObject',
                        's3:AbortMultipartUpload', 's3:ListMultipartUploadParts'],
             'Resource': [f'{b}/{prefix}/*' for b in buckets]},
        ],
    }


def merge_trust(current, wanted):
    """Add this demo's signer to a role's Trust Policy without evicting others.

    A role shared with another demo already names that demo's signer. Writing
    only our own principal would revoke its AssumeRole silently, and the
    failure would surface as an unrelated-looking AccessDenied in the other
    stack.

    Args:
        current: The role's existing trust policy, as a JSON string or None.
        wanted: The trust policy this demo would write on its own.

    Returns:
        The merged policy document.
    """
    if not current:
        return wanted
    try:
        doc = json.loads(current)
    except (TypeError, ValueError):
        return wanted
    new_users = [u for s in wanted['Statement']
                 for u in s.get('Principal', {}).get('User', [])]
    for statement in doc.get('Statement', []):
        principal = statement.get('Principal')
        if not isinstance(principal, dict) or 'User' not in principal:
            continue
        users = principal['User']
        if not isinstance(users, list):
            users = [users]
        principal['User'] = sorted(set(users) | set(new_users))
        return doc
    # No statement carries a User principal (for example Principal: "*"):
    # leave the document alone rather than narrowing someone else's role.
    return doc


class Vms:
    def __init__(self, client, tenant_id, dry_run):
        self.c = client
        self.tenant_id = tenant_id
        self.dry_run = dry_run

    def say(self, *a):
        print(('[dry-run] ' if self.dry_run else '') + ' '.join(str(x) for x in a))

    def one(self, result):
        return result[0] if isinstance(result, list) else result

    def view(self, bucket, policy_id, owner):
        """Create the bucket-enabled View backing one half of the join."""
        found = next((v for v in self.c.views.get() if v.get('bucket') == bucket), None)
        if found:
            current = self.one(self.c.views[found['id']].get())
            if current['policy_id'] != policy_id:
                self.say('view', bucket, f'exists on policy {current["policy"]}'
                         f' (wanted id {policy_id}) -> leaving alone')
            else:
                self.say('view', bucket, 'up to date')
            return found['id']
        self.say('view', bucket, '-> creating')
        if self.dry_run:
            return None
        return self.c.views.post(path=f'/{bucket}', bucket=bucket,
                                 bucket_owner=owner, policy_id=policy_id,
                                 protocols=['S3'], create_dir=True,
                                 tenant_id=self.tenant_id)['id']

    def policy(self, name, document):
        body = json.dumps(document, indent=2)
        found = next((p for p in self.c.s3policies.get() if p['name'] == name), None)
        if found:
            current = self.one(self.c.s3policies[found['id']].get())
            if json.loads(current['policy']) != document or not current['enabled']:
                self.say('policy', name, 'differs -> patching')
                if not self.dry_run:
                    self.c.s3policies[found['id']].patch(policy=body, enabled=True)
            else:
                self.say('policy', name, 'up to date')
            return found['id']
        self.say('policy', name, '-> creating')
        if self.dry_run:
            return None
        return self.c.s3policies.post(name=name, policy=body, enabled=True,
                                      tenant_id=self.tenant_id)['id']

    def role(self, name, trust, policy_id, max_session_duration=3600):
        """Attach this demo's identity policy to the role, creating it if allowed.

        The attachment is additive: a role shared with another demo keeps the
        policies it already carries. Replacing the list would silently break
        whatever else vends through the same role.
        """
        trust_body = json.dumps(trust)
        found = next((r for r in self.c.iamroles.get() if r['name'] == name), None)
        if found:
            current = self.one(self.c.iamroles[found['id']].get())
            trust_body = json.dumps(merge_trust(current.get('trust_policy'), trust))
            attached = sorted(set(current.get('s3_policies_ids') or []) | {policy_id})
            if attached != sorted(current.get('s3_policies_ids') or []):
                self.say('role', name, f'-> attaching policy {policy_id} '
                         f'(now {attached})')
            else:
                self.say('role', name, f'already carries policy {policy_id}')
            # The identity-policy attachment writes as `s3_policies` (a list
            # of ids) and reads back as `s3_policies_ids`. Sending
            # s3_policies_ids is accepted and silently ignored, which leaves
            # the role with no identity policy and every vended credential
            # 403ing far from the cause.
            if not self.dry_run:
                self.c.iamroles[found['id']].patch(
                    trust_policy=trust_body, s3_policies=attached,
                    max_session_duration=max_session_duration)
            return found['id']
        self.say('role', name, '-> creating')
        if self.dry_run:
            return None
        try:
            return self.c.iamroles.post(
                name=name, tenant_id=self.tenant_id, trust_policy=trust_body,
                s3_policies=[policy_id], max_session_duration=max_session_duration,
                description='Polaris cross-bucket Iceberg join demo')['id']
        except Exception as e:
            if 'replications configured' not in str(e):
                raise
            sys.exit(
                f'\nThis tenant refuses new AIM Roles because it has replication\n'
                f'streams configured, so role "{name}" cannot be created here.\n'
                f'Point VAST_ROLE_ARN at an existing role on this tenant (the\n'
                f'policy attachment above is additive and leaves its other\n'
                f'policies alone), or run the demo on a tenant without\n'
                f'replication. See README, "Why the role may already exist".')

    def user(self, name, policy_ids):
        found = next((u for u in self.c.users.get() if u['name'] == name), None)
        if found:
            if sorted(found.get('s3_policies_ids') or []) != sorted(policy_ids):
                self.say('user', name, '-> reattaching identity policy')
                if not self.dry_run:
                    self.c.users[found['id']].patch(s3_policies_ids=policy_ids)
            else:
                self.say('user', name, 'up to date')
            return found['id']
        self.say('user', name, '-> creating')
        if self.dry_run:
            return None
        uid = self.c.users.post(name=name, local_provider_id=LOCAL_PROVIDER_ID,
                                allow_create_bucket=False,
                                allow_delete_bucket=False)['id']
        if policy_ids:
            self.c.users[uid].patch(s3_policies_ids=policy_ids)
        return uid

    def access_key(self, user_id, name, rotate):
        """Return (access_key, secret) if a key was minted, else None."""
        if self.dry_run:
            self.say('access key for', name, '-> would mint if absent')
            return None
        existing = self.one(self.c.users[user_id].get()).get('access_keys') or []
        if existing and not rotate:
            self.say('access key for', name, 'already exists; not rotating')
            return None
        for k in existing:
            self.c.users[user_id].access_keys[k['access_key']].delete()
        self.say('access key for', name, '-> minting')
        r = self.c.users[user_id].access_keys.post(tenant_id=self.tenant_id)
        return r['access_key'], r['secret_key']


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--dry-run', action='store_true',
                    help='report what would change, touch nothing')
    ap.add_argument('--rotate-keys', action='store_true',
                    help='replace the existing access key instead of keeping it')
    args = ap.parse_args()

    if vastpy is None:
        sys.exit('vastpy not importable; see vms/README.md')

    env = read_env(os.path.join(REPO, 'polaris', '.env'))
    vms_env = read_env(os.path.join(REPO, 'vms', '.vms.env'))

    buckets = [env['VAST_BUCKET_A'], env['VAST_BUCKET_B']]
    prefix = env['VAST_BUCKET_PREFIX']
    owner = env['VAST_BUCKET_OWNER']
    policy_id = int(env['VAST_VIEW_POLICY_ID'])
    role_arn = env['VAST_ROLE_ARN']
    # arn:vast:iam::<tenant>:role/<name> — the 6-field form Polaris 1.7.0
    # requires. See README's design rationale.
    m = re.match(r'^arn:vast:iam::([^:]+):role/(.+)$', role_arn)
    if not m:
        sys.exit(f'VAST_ROLE_ARN is not the 6-field form Polaris needs: {role_arn}')
    tenant_name, role_name = m.groups()

    client = vastpy.VASTClient(address=vms_env['VMS_ADDRESS'],
                               token=vms_env.get('VMS_TOKEN'),
                               user=vms_env.get('VMS_USER'),
                               password=vms_env.get('VMS_PASSWORD'))
    tenant = next((t for t in client.tenants.get() if t['name'] == tenant_name), None)
    if tenant is None:
        sys.exit(f'no tenant named {tenant_name} on this cluster')

    v = Vms(client, tenant['id'], args.dry_run)
    print(f'cluster {vms_env["VMS_ADDRESS"]}  tenant {tenant_name}({tenant["id"]})  '
          f'buckets {buckets[0]}, {buckets[1]}  prefix {prefix}')

    # Confirm the view policy is S3 Native before anything depends on it:
    # AIM Roles and STS AssumeRole require that flavor.
    flavor = v.one(client.viewpolicies[policy_id].get()).get('flavor')
    if flavor != 'S3_NATIVE':
        sys.exit(f'view policy {policy_id} has flavor {flavor}, need S3_NATIVE')
    print(f'view policy {policy_id} flavor {flavor}')

    for bucket in buckets:
        v.view(bucket, policy_id, owner)

    pol_id = v.policy(ROLE_POLICY, role_identity_policy(buckets, prefix))
    trust = {'Version': '2012-10-17',
             'Statement': [{'Effect': 'Allow',
                            'Principal': {'User': [SIGNER_USER]},
                            'Action': 'sts:AssumeRole'}]}
    signer_id = v.user(SIGNER_USER, [])
    v.role(role_name, trust, pol_id)

    if signer_id is not None:
        minted = v.access_key(signer_id, SIGNER_USER, args.rotate_keys)
        if minted:
            path = os.path.join(REPO, 'polaris', '.env.secrets')
            write_env_values(path, {'AWS_ACCESS_KEY_ID': minted[0],
                                    'AWS_SECRET_ACCESS_KEY': minted[1]})
            print(f'  wrote AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY -> {path} (0600)')

    print('done. Verify with vms/verify_sts.sh before starting Polaris.')


if __name__ == '__main__':
    main()
