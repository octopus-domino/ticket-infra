#!/usr/bin/env python3
"""CoDoc lifecycle operator for an offline disposable target."""
import argparse
import base64
from contextlib import contextmanager, ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import uuid

from operational_lab import artifact_sha256
from privacy_lifecycle import DeletionLedger, digest, identifier, locked_store, publish_snapshot, verified_snapshot


MEDIA = re.compile(r'(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])', re.IGNORECASE)
JOB = re.compile(r'gen-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
RESULTS = {'.pdf', '.pdfa', '.svg', '.zip', '.png', '.pptx', '.pdfa.pdf'}

# These are Document-owned tables. Routing has its own connection and table list.
OWNED = {
    'documents': ('user_id', 'id', ('content',)),
    'folders': ('user_id', 'id', ()),
    'templates': ('user_id', 'id', ('slides_json', 'bindings_json')),
    'schemas': ('user_id', 'id', ('fields_json',)),
    'data_schemas': ('user_id', 'id', ('fields_json',)),
    'data_models': ('user_id', 'id', ('values_json',)),
    'resource_revisions': ('user_id', 'id', ('payload',)),
    'asset_libraries': ('user_id', 'id', ('payload', 'members')),
    'source_connections': ('user_id', 'id', ('mapping_json', 'links_json')),
    'client_profiles': ('user_id', 'user_id', ('avatar',)),
    'public_journeys': ('owner_id', 'id', ('data_json',)),
    'journey_batches': ('owner_id', 'id', ('document_ids',)),
    'journey_sites': ('owner_id', 'slug', ('definition',)),
    'workflows': ('owner_id', 'slug', ('draft', 'published', 'source')),
    'workflow_visits': ('owner_id', 'id', ()),
    'api_client_keys': ('user_id', 'id', ()),
    'user_legal_acceptances': ('user_id', 'legal_document_version_id', ()),
    'users': ('id', 'id', ()),
}
JOURNEY_CHILDREN = {'journey_albums': 'id', 'journey_responses': 'journey_id', 'journey_reviews': 'journey_id'}
DOCUMENT_SYSTEM = {
    'journey_media', 'journey_routes', 'journey_print_sources', 'poetry_sets',
    'legal_document_versions', 'legal_publication_lock', 'email_deliveries', 'site_addresses',
}
ROUTING_SYSTEM = {'mystic_places', 'building_history', 'spatial_ref_sys', 'walks', 'walk_stops'}
CONTROL_TABLES = {'codoc_lifecycle_target', 'codoc_lifecycle_recovery'}

REQUESTS = {
    'account': ('document', 'SELECT id, email, name, created_at FROM users WHERE id = ?',
                ('id', 'email', 'name', 'createdAt')),
    'profile': ('document', 'SELECT organization, position, phone FROM client_profiles WHERE user_id = ?',
                ('organization', 'position', 'phone')),
    'agreements': ('document', '''
        SELECT v.document_type, v.version, v.locale, v.content_hash, a.accepted_at, a.acceptance_channel
        FROM user_legal_acceptances a JOIN legal_document_versions v ON v.id = a.legal_document_version_id
        WHERE a.user_id = ? ORDER BY a.accepted_at
    ''', ('type', 'version', 'locale', 'hash', 'acceptedAt', 'channel')),
    'document-index': ('document', 'SELECT id, name, updated_at FROM documents WHERE user_id = ? ORDER BY id',
                       ('id', 'name', 'updatedAt')),
    'trip-index': ('routing', 'SELECT trip_id, updated_at FROM journey_trip_drafts WHERE owner_id = ? ORDER BY trip_id',
                   ('id', 'updatedAt')),
    'template-index': ('document', 'SELECT id, name, updated_at FROM templates WHERE user_id = ? ORDER BY id',
                       ('id', 'name', 'updatedAt')),
    'model-index': ('document', 'SELECT id, name, schema_id FROM data_models WHERE user_id = ? ORDER BY id',
                    ('id', 'name', 'schemaId')),
    'publication-index': ('document', 'SELECT id, kind, created_at FROM public_journeys WHERE owner_id = ? ORDER BY id',
                          ('id', 'kind', 'createdAt')),
    'api-key-metadata': ('document', '''
        SELECT id, name, scopes, created_at, expires_at, revoked FROM api_client_keys WHERE user_id = ? ORDER BY id
    ''', ('id', 'name', 'scopes', 'createdAt', 'expiresAt', 'revoked')),
    'document': ('document', 'SELECT id, name, content FROM documents WHERE user_id = ? AND id = ?',
                 ('id', 'name', 'content')),
    'trip': ('routing', 'SELECT trip_id, payload FROM journey_trip_drafts WHERE owner_id = ? AND trip_id = ?',
             ('id', 'payload')),
    'template': ('document', 'SELECT id, name, slides_json FROM templates WHERE user_id = ? AND id = ?',
                 ('id', 'name', 'slides')),
    'model': ('document', 'SELECT id, name, values_json FROM data_models WHERE user_id = ? AND id = ?',
              ('id', 'name', 'values')),
}
RESOURCE_SECTIONS = {'document', 'trip', 'template', 'model'}


def now():
    return datetime.now(timezone.utc).isoformat()


def b64(value):
    return base64.b64encode(value.encode()).decode('ascii')


class Jdbc:
    def __init__(self, driver, url, schema, *, container=None):
        executable = Path(__file__).with_name('LifecycleJdbc.java')
        command = ('java', '-cp', str(driver), str(executable), url, schema)
        if container:
            command = (
                'docker', '--context', 'default', 'run', '--rm', '-i', '--network', 'container:' + container,
                '--pull', 'never', '--entrypoint', 'java',
                '--mount', f'type=bind,source={driver.as_posix()},target=/lifecycle-jdbc.jar,readonly',
                '--mount', f'type=bind,source={executable.as_posix()},target=/LifecycleJdbc.java,readonly',
                '-e', 'CODOC_LIFECYCLE_DB_USER', '-e', 'CODOC_LIFECYCLE_DB_PASSWORD',
                'maven:3.9-eclipse-temurin-17', '-cp', '/lifecycle-jdbc.jar', '/LifecycleJdbc.java', url, schema,
            )
        self.proc = subprocess.Popen(
            command,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            encoding='utf-8', bufsize=1,
        )
        if self.proc.stdout.readline().strip() != 'READY':
            self.close()
            raise RuntimeError(f'Cannot open the {schema} lifecycle database')

    def _send(self, mode, *args):
        self.proc.stdin.write('\t'.join((mode, *(b64(arg) for arg in args))) + '\n')
        self.proc.stdin.flush()
        answer = self.proc.stdout.readline().strip()
        if answer == 'ROWS':
            result = []
            for line in self.proc.stdout:
                if line.rstrip('\r\n') == 'END':
                    return result
                result.append(tuple(None if value == '-' else base64.b64decode(value).decode()
                                    for value in line.rstrip('\r\n').split('\t')))
        if answer.startswith('OK '):
            return int(answer.split()[1])
        raise RuntimeError('Lifecycle JDBC operation failed: ' + (answer if re.fullmatch(r'ERROR [A-Z0-9]{5}', answer) else 'bridge closed'))

    def query(self, statement, *params):
        return self._send('Q', statement, *params)

    def change(self, statement, *params):
        return self._send('U', statement, *params)

    def commit(self):
        self._send('COMMIT')

    def rollback(self):
        self._send('ROLLBACK')

    def close(self):
        if self.proc.stdin.closed:
            return
        self.proc.stdin.close()
        self.proc.wait(timeout=15)
        self.proc.stdout.close()


def physical(path):
    path = Path(path).absolute()
    if path.resolve(strict=True) != path:
        raise ValueError('A physical path is required')
    return path


def docker(*args):
    if os.environ.get('DOCKER_HOST'):
        raise ValueError('An overridden Docker endpoint is not allowed')
    return subprocess.check_output(('docker', '--context', 'default', *args), timeout=40)


def postgres_target(scope, config, database='codoc_lifecycle'):
    endpoint = json.loads(docker('context', 'inspect', 'default'))[0]['Endpoints']['docker']['Host']
    if endpoint not in {'npipe:////./pipe/docker_engine', 'unix:///var/run/docker.sock'}:
        raise ValueError('A local Docker endpoint is required')
    name = config['container']
    if not re.fullmatch(r'codoc-lifecycle-[a-z0-9-]+', name):
        raise ValueError('A disposable lifecycle container is required')
    info = json.loads(docker('inspect', '--type=container', name))[0]
    labels = info['Config']['Labels']
    if (info['Name'] != '/' + name or not info['State']['Running'] or
            info['Config']['Image'] != 'postgis/postgis:17-3.5-alpine' or
            labels.get('io.codoc.lifecycle.scope') != scope or labels.get('io.codoc.lifecycle.role') != 'database' or
            info['HostConfig']['PortBindings'] or any((info['NetworkSettings']['Ports'] or {}).values())):
        raise ValueError('Unverified disposable PostgreSQL target')
    networks = list(info['NetworkSettings']['Networks'])
    if len(networks) != 1:
        raise ValueError('The database must belong to a single disposable network')
    network = json.loads(docker('network', 'inspect', networks[0]))[0]
    if not network['Internal'] or network['Labels'].get('io.codoc.lifecycle.scope') != scope:
        raise ValueError('The database network is not isolated')
    peers = docker('ps', '--filter', 'network=' + networks[0], '--format', '{{.Names}}').decode().splitlines()
    if peers != [name]:
        raise ValueError('Stop all writers and ingress before using the lifecycle target')
    volume = config['volume']
    if not re.fullmatch(r'codoc-lifecycle-[a-z0-9-]+', volume):
        raise ValueError('An explicitly provisioned disposable volume is required')
    mounts = info.get('Mounts', [])
    if len(mounts) != 1:
        raise ValueError('Unexpected database mount inventory')
    mount = mounts[0]
    if (mount.get('Type'), mount.get('Name'), mount.get('Destination'), mount.get('RW')) != (
            'volume', volume, '/var/lib/postgresql/data', True):
        raise ValueError('PostgreSQL storage is outside the configured disposable target')
    actual = json.loads(docker('volume', 'inspect', volume))[0]
    labels = actual.get('Labels') or {}
    if (actual.get('Name') != volume or actual.get('Driver') != 'local' or actual.get('Scope') != 'local'
            or actual.get('Options') or not actual.get('CreatedAt')
            or actual.get('Mountpoint') != mount.get('Source')
            or labels.get('io.codoc.lifecycle.scope') != scope
            or labels.get('io.codoc.lifecycle.target') != name
            or labels.get('io.codoc.lifecycle.role') != 'database-volume'):
        raise ValueError('Volume metadata does not identify this disposable target')
    if database not in ('postgres', 'codoc_lifecycle'):
        raise ValueError('Unexpected disposable database')
    identity = digest([endpoint, network['Id'], info['Id'], volume, actual['CreatedAt'], actual['Mountpoint']])
    return 'jdbc:postgresql://127.0.0.1:5432/' + database, info['Id'], identity


def h2_database(root, name):
    path = physical(root / name / 'lifecycle.mv.db')
    if path.stat().st_nlink != 1 or ';' in path.as_posix():
        raise ValueError('Unexpected H2 file identity or JDBC path')
    return path


@contextmanager
def open_target(root, scope, driver):
    root = physical(root)
    config = target_config(root, scope)
    with ExitStack() as stack:
        if config['profile'] == 'postgres':
            url, container, _ = postgres_target(scope, config)
            document = Jdbc(physical(driver), url, 'public', container=container)
            stack.callback(document.close)
            routing = Jdbc(physical(driver), url, 'routing', container=container)
            stack.callback(routing.close)
        elif config['profile'] == 'h2':
            def open_h2(name):
                db_file = h2_database(root, name)
                url = 'jdbc:h2:file:' + db_file.as_posix().removesuffix('.mv.db') + ';IFEXISTS=TRUE;DATABASE_TO_LOWER=TRUE'
                conn = Jdbc(physical(driver), url, 'public')
                stack.callback(conn.close)
                return conn
            document, routing = open_h2('document'), open_h2('routing')
        else:
            raise ValueError('Unknown lifecycle profile')
        for conn in (document, routing):
            if conn.query('SELECT scope_id FROM codoc_lifecycle_target') != [(scope,)]:
                raise ValueError('Database does not identify this disposable target')
        if config['profile'] == 'postgres' and document.query("""
            SELECT COUNT(*) FROM pg_stat_activity
            WHERE datname=current_database() AND backend_type='client backend' AND pid <> pg_backend_pid()
        """) != [('1',)]:
            raise ValueError('An unexpected PostgreSQL writer is connected')
        yield document, routing, physical(root / 'document'), config['profile']


def owner_rows(db, table, column, uid, key='id'):
    return sorted(row[0] for row in db.query(f'SELECT {key} FROM {table} WHERE {column} = ?', uid))


def scan_values(values):
    return {match.lower() for value in values if value for match in MEDIA.findall(value)}


def media_index(document, routing, uid, jobs):
    mine, others = set(), set()

    def scan(rows):
        for owner, *values in rows:
            (mine if owner == uid else others).update(scan_values(values))

    for table, (owner, _, columns) in OWNED.items():
        if columns:
            cols = ', '.join(columns)
            scan(document.query(f'SELECT {owner}, {cols} FROM {table}'))
    scan(document.query('SELECT p.owner_id, a.pictures FROM journey_albums a LEFT JOIN public_journeys p ON p.id = a.id'))
    for table, column in (('journey_routes', 'payload'), ('journey_print_sources', 'source_json'), ('poetry_sets', 'payload')):
        scan(document.query(f'SELECT NULL, {column} FROM {table}'))
    scan(routing.query('SELECT owner_id, payload FROM journey_trip_drafts'))
    scan((job['userId'], json.dumps(job)) for job in jobs.values())
    return mine, others


def file_inventory(root):
    generation = root / 'generation'
    if not generation.exists():
        return {}, []
    generation = physical(generation)
    files = list(generation.iterdir())
    jobs = {}
    unknown = []
    for path in files:
        physical(path)
        if path.is_file() and path.suffix == '.json' and JOB.fullmatch(path.stem):
            job = json.loads(path.read_text(encoding='utf-8'))
            if job.get('id') != path.stem or not isinstance(job.get('userId'), str):
                raise ValueError('Generation metadata has an invalid owner or ID')
            jobs[path.stem] = job
    for path in files:
        name, _, suffix = path.name.partition('.')
        if not path.is_file() or name not in jobs or '.' + suffix not in RESULTS | {'.json'}:
            # Unknown file names could contain customer data.
            unknown.append('unattributed-generation-file')
    return jobs, unknown


def table_names(db):
    return {row[0].lower() for row in db.query('''
        SELECT table_name FROM information_schema.tables
        WHERE table_schema = CURRENT_SCHEMA AND table_type IN ('BASE TABLE', 'TABLE')
    ''')}


def library_memberships(document, account):
    memberships, uncertain = {}, []
    for library, raw in document.query('SELECT id, members FROM asset_libraries WHERE user_id <> ?', account):
        try:
            members = json.loads(raw)
        except (ValueError, TypeError):
            uncertain.append(library)
            continue
        if not isinstance(members, dict):
            uncertain.append(library)
            continue
        if any(not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', member)
               or role not in ('editor', 'viewer') for member, role in members.items()):
            uncertain.append(library)
        if account in members:
            if members[account] in ('editor', 'viewer'):
                memberships[library] = members
    return memberships, sorted(set(uncertain))


def inventory_review_groups(document, doc_tables, mine):
    groups = {}
    if 'email_deliveries' in doc_tables:
        count = int(document.query('SELECT COUNT(*) FROM email_deliveries')[0][0])
        if count:
            groups['unattributedEmailReceipts'] = count
    for table in ('journey_routes', 'journey_print_sources'):
        # A reference to an anonymous route or print-source hash cannot establish ownership.
        if 'id' in {row[0].lower() for row in document.query(
                'SELECT column_name FROM information_schema.columns WHERE table_schema=CURRENT_SCHEMA AND table_name=?', table)}:
            linked = sorted(set(row[0] for row in document.query(f'SELECT id FROM {table}')) & mine)
            if linked:
                groups[table] = linked
    return groups


def plan_for(document, routing, root, account, case):
    doc_tables, routing_tables = table_names(document), table_names(routing)
    unknown_tables = sorted((doc_tables - set(OWNED) - set(JOURNEY_CHILDREN) - DOCUMENT_SYSTEM -
                             CONTROL_TABLES - {'spatial_ref_sys'}) |
                            (routing_tables - ROUTING_SYSTEM - CONTROL_TABLES - {'journey_trip_drafts'}))
    owned = {table: owner_rows(document, table, owner, account, key)
             for table, (owner, key, _) in OWNED.items()}
    owned['journey_trip_drafts'] = owner_rows(routing, 'journey_trip_drafts', 'owner_id', account, 'trip_id')
    for table, join in JOURNEY_CHILDREN.items():
        ids = []
        key = 'id'
        for journey in owned['public_journeys']:
            ids.extend(owner_rows(document, table, join, journey, key))
        owned[table] = sorted(ids)
    jobs, unknown_files = file_inventory(root)
    owned['generation'] = sorted(key for key, job in jobs.items() if job['userId'] == account)
    mine, others = media_index(document, routing, account, jobs)
    media = {row[0] for row in document.query('SELECT id FROM journey_media')}
    exclusive = media & (mine - others)
    shared = media & mine & others
    unlinked = media - mine - others
    verified = set(case['verifiedMedia'])
    classified = set(case['reviewedAbsentFromScope'])
    # A sole reference is not proof of ownership. A second reference is not a retention decision.
    removable = sorted(exclusive & verified)
    if 'site_addresses' in doc_tables:
        for table, kind in (('journey_sites', 'site'), ('workflows', 'workflow')):
            owned[table + '_address'] = owner_rows(document, 'site_addresses', 'kind', kind, 'slug')
            owned[table + '_address'] = sorted(set(owned[table + '_address']) & set(owned[table]))
    memberships, uncertain = library_memberships(document, account)
    return {
        'owned': {key: values for key, values in owned.items() if values},
        'mediaDelete': removable, 'mediaShared': sorted(shared - set(case['reviewedRetainedShared'])),
        'mediaRetained': sorted(shared & set(case['reviewedRetainedShared'])),
        'mediaOutsideScope': sorted(unlinked & classified),
        'mediaUnverified': sorted(exclusive - verified), 'mediaUnlinked': sorted(unlinked - classified),
        'unknownTables': unknown_tables, 'unknownFiles': unknown_files,
        'reviewGroups': inventory_review_groups(document, doc_tables, mine),
        'libraryMemberships': sorted(memberships),
        'uncertainMemberships': uncertain,
    }


def reviewed_case(path, account, scope, *, deletion=False):
    path = physical(path)
    if os.name == 'posix' and path.stat().st_mode & 0o077:
        raise ValueError('The verified operator case must be private')
    case = json.loads(path.read_text(encoding='utf-8'))
    if (case.get('accountId') != account or case.get('scope') != scope or
            case.get('authority') != 'verified' or
            not re.fullmatch(r'[^\s@%_]+@[^\s@%_]+', case.get('verifiedEmail', ''))):
        raise ValueError('A verified operator case is required')
    identifier(case['caseId'])
    if not deletion:
        return case
    if case.get('acceptance') != 'delete':
        raise ValueError('This procedure requires a verified D14 deletion disposition')
    for category in ('verifiedMedia', 'reviewedAbsentFromScope', 'reviewedRetainedShared'):
        if not isinstance(case[category], list) or not all(isinstance(item, str) and MEDIA.fullmatch(item) for item in case[category]):
            raise ValueError('Operator media decisions must contain validated media IDs')
    return case


def operation_id(scope, account, plan):
    return str(uuid.uuid5(uuid.UUID(scope), digest([account, plan])))


def evidence_path(ledger, operation):
    return ledger.path.parent / (identifier(operation) + '.plan.json')


def read_plan(ledger, operation, account):
    path = physical(evidence_path(ledger, operation))
    plan = json.loads(path.read_text(encoding='utf-8'))
    if operation_id(ledger.scope, account, plan) != operation:
        raise ValueError('Deletion plan integrity does not match the journal operation')
    return plan


def private_json(path, value):
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as output:
        json.dump(value, output, ensure_ascii=False, sort_keys=True)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())


def begin(ledger, account, operation, plan):
    path = evidence_path(ledger, operation)
    if path.exists():
        if read_plan(ledger, operation, account) != plan:
            raise ValueError('Operation plan differs from its stored copy')
    else:
        private_json(path, plan)
    ledger.record_intent(operation, account, now())


def remaining(plan):
    return {key: plan[key] for key in ('mediaShared', 'mediaUnverified', 'mediaUnlinked',
                                      'unknownTables', 'unknownFiles', 'sharedLibraries', 'reviewGroups')
            if plan.get(key)}


def remove_jobs(root, account, plan):
    jobs, _ = file_inventory(root)
    generation = root / 'generation'
    for name in plan.get('generation', []):
        if not JOB.fullmatch(name):
            raise ValueError('Invalid generation ID')
        if name in jobs and jobs[name]['userId'] != account:
            raise ValueError('Generation job is now associated with another owner')
        for suffix in sorted(RESULTS) + ['.json']:
            path = generation / (name + suffix)
            if path.exists():
                physical(path).unlink()


def apply_plan(document, routing, root, account, plan):
    """Idempotent local owner operations. Call only while all writers are stopped."""
    jobs, unknown = file_inventory(root)
    mine, others = media_index(document, routing, account, jobs)
    existing = {row[0] for row in document.query('SELECT id FROM journey_media')}
    blockers = remaining(plan)
    doc_tables = table_names(document)
    reviewed = inventory_review_groups(document, doc_tables, mine)
    if reviewed:
        blockers['reviewGroups'] = plan.get('reviewGroups', {}) | reviewed
        if any(plan.get('reviewGroups', {}).get(key) != value for key, value in reviewed.items()):
            # Keep newly found links intact so another replay cannot lose evidence of them.
            return blockers
    memberships, uncertain = library_memberships(document, account)
    if uncertain:
        blockers['uncertainMemberships'] = uncertain
    current_unknown = doc_tables - set(OWNED) - set(JOURNEY_CHILDREN) - DOCUMENT_SYSTEM - CONTROL_TABLES - {'spatial_ref_sys'}
    current_unknown |= table_names(routing) - ROUTING_SYSTEM - CONTROL_TABLES - {'journey_trip_drafts'}
    if current_unknown:
        blockers['unknownTables'] = sorted(current_unknown | set(plan['unknownTables']))
    if unknown:
        blockers['unknownFiles'] = unknown
    approved = set(plan['mediaDelete'])
    unlinked = existing - mine - others - approved - set(plan['mediaOutsideScope'])
    if unlinked:
        blockers['mediaUnlinked'] = sorted(unlinked | set(plan['mediaUnlinked']))
    blocked_media = (existing & mine & others) - set(plan['mediaRetained'])
    blocked_media |= (existing & mine) - approved - set(plan['mediaRetained'])
    blocked_media |= existing & approved & others
    if blockers.get('unknownTables') or blockers.get('unknownFiles'):
        blocked_media |= existing & approved
    if blocked_media:
        blockers['mediaNotRemoved'] = sorted(blocked_media)
    for media_id in sorted(existing & approved - blocked_media):
        document.change('DELETE FROM journey_media WHERE id = ?', media_id)

    owned = dict(plan['owned'])
    owned['generation'] = sorted(set(owned.get('generation', [])) |
                                 {key for key, job in jobs.items() if job['userId'] == account})
    for library, members in memberships.items():
        del members[account]
        document.change('UPDATE asset_libraries SET members = ?, revision = revision + 1 WHERE id = ? AND user_id <> ?',
                        json.dumps(members), library, account)
    # Detach access, recipient data and the account in a single Document transaction.
    for table, join in JOURNEY_CHILDREN.items():
        document.change(f'''
            DELETE FROM {table} WHERE {join} IN (SELECT id FROM public_journeys WHERE owner_id = ?)
        ''', account)
    if 'site_addresses' in doc_tables:
        for table, kind in (('journey_sites', 'site'), ('workflows', 'workflow')):
            document.change(f'''
                DELETE FROM site_addresses WHERE kind = ? AND
                  slug IN (SELECT slug FROM {table} WHERE owner_id = ?)
            ''', kind, account)
    for table, (owner, _, _) in OWNED.items():
        document.change(f'DELETE FROM {table} WHERE {owner} = ?', account)
    document.commit()

    # Routing owns its schema and gets an independent transaction. The journal
    # persists through a failure between these steps.
    routing.change('DELETE FROM journey_trip_drafts WHERE owner_id = ?', account)
    routing.commit()
    remove_jobs(root, account, owned)
    if any(owner_rows(document, table, owner, account, key) for table, (owner, key, _) in OWNED.items()):
        raise RuntimeError('Document verification found remaining owned rows')
    if owner_rows(routing, 'journey_trip_drafts', 'owner_id', account, 'trip_id'):
        raise RuntimeError('Routing verification found remaining owned rows')
    remaining_jobs, _ = file_inventory(root)
    if any(job['userId'] == account for job in remaining_jobs.values()):
        raise RuntimeError('File verification found remaining owned jobs')
    residual_memberships, uncertain = library_memberships(document, account)
    if residual_memberships or uncertain:
        blockers['uncertainMemberships'] = sorted(set(residual_memberships) | set(uncertain))
    return blockers


def review_identity(document, account, case):
    account_rows = document.query('SELECT email FROM users WHERE id = ?', account)
    if len(account_rows) != 1 or account_rows[0][0].lower() != case['verifiedEmail'].lower():
        raise ValueError('Verified case and current account identity differ')


def collect_request(document, routing, account, case, section, resource):
    bound, statement, fields = REQUESTS[section]
    if section not in case.get('requestSections', []):
        raise ValueError('This category is outside the verified access request')
    review_identity(document, account, case)
    params = [account]
    if section in RESOURCE_SECTIONS:
        if not resource or resource not in case.get('requestResources', []):
            raise ValueError('Use an individually reviewed resource ID')
        params.append(resource)
    elif resource is not None:
        raise ValueError('Resource ID is not applicable')
    db = document if bound == 'document' else routing
    return {'section': section, 'reviewRequired': True, 'records': [dict(zip(fields, row))
                                                                   for row in db.query(statement, *params)]}


def accept_operation(ledger, document, routing, directory, account, operation):
    plan = read_plan(ledger, operation, account)
    blockers = apply_plan(document, routing, directory, account, plan)
    if not blockers:
        ledger.record_verification(operation, account, now())
    return {'operation': operation, 'status': 'PARTIAL' if blockers else 'VERIFIED',
            'remaining': blockers, 'checkpoint': ledger.checkpoint()}


def target_config(root, scope):
    root = physical(root)
    if not root.is_dir() or (os.name == 'posix' and root.stat().st_mode & 0o077):
        raise ValueError('Use a private lifecycle target directory')
    config = json.loads(physical(root / 'target.json').read_text(encoding='utf-8'))
    if config.get('scope') != scope or config.get('profile') not in ('h2', 'postgres'):
        raise ValueError('Target scope or profile differs')
    return config


def pg_stream(name, arguments, *, source=None, destination=None):
    subprocess.run(('docker', '--context', 'default', 'exec', '-i', name, *arguments), check=True,
                   stdin=source, stdout=destination or subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=100)


def archive(root, path, *, h2, routing=False):
    if file_inventory(root)[1]:
        raise ValueError('Unknown files are outside the backup inventory')
    allowed = {'generation'} | ({'lifecycle.mv.db'} if h2 else set())
    if routing:
        allowed.add('routing')  # routing cache is reproducible and is not included in the snapshot
    if {entry.name for entry in root.iterdir()} - allowed:
        raise ValueError('The target contains files outside the verified backup inventory')
    with tarfile.open(path, 'x:gz') as tar:
        if h2:
            tar.add(physical(root / 'lifecycle.mv.db'), arcname='lifecycle.mv.db', recursive=False)
        if (root / 'generation').exists():
            generation = physical(root / 'generation')
            for file in sorted(generation.iterdir()):
                physical(file)
                if not file.is_file():
                    raise ValueError('Unexpected generation entry')
                tar.add(file, arcname='generation/' + file.name, recursive=False)


def extract_archive(archive_path, destination, *, h2):
    destination = physical(destination)
    if any(destination.iterdir()):
        raise ValueError('Restore file target must be empty')
    with tarfile.open(archive_path, 'r:gz') as tar:
        members = tar.getmembers()
        names = {member.name for member in members}
        if len(names) != len(members) or (h2 and 'lifecycle.mv.db' not in names):
            raise ValueError('Invalid file inventory in snapshot')
        for member in members:
            if not member.isfile() or not ((h2 and member.name == 'lifecycle.mv.db') or
                                           re.fullmatch(r'generation/gen-[0-9a-f-]{36}\.[a-z.]+', member.name)):
                raise ValueError('Unexpected snapshot file')
        for member in members:
            path = destination / member.name
            path.parent.mkdir(mode=0o700, exist_ok=True)
            with path.open('xb') as output, tar.extractfile(member) as content:
                shutil.copyfileobj(content, output)


def capture(args, ledger, scope, document, routing, profile):
    stage_root = physical(args.staging)
    if any(stage_root.is_relative_to(path) for path in (physical(args.target), physical(args.snapshot_root),
                                                        ledger.path.parent)):
        raise ValueError('Capture staging must be outside target, backups and journal')
    stage = stage_root / str(uuid.uuid4())
    stage.mkdir(mode=0o700)
    if profile == 'postgres':
        config = target_config(args.target, scope)
        _, container, _ = postgres_target(scope, config)
        user = os.environ.get('CODOC_LIFECYCLE_DB_USER', '')
        with (stage / 'database.dump').open('xb') as output:
            # A full database dump preserves the extension catalogue and avoids
            # explicit CREATE SCHEMA public from a schema-filtered dump.
            pg_stream(container, ('pg_dump', '-U', user, '-d', 'codoc_lifecycle', '-Fc'),
                      destination=output)
        with (stage / 'database.dump').open('rb') as source:
            pg_stream(container, ('pg_restore', '--list'), source=source)
    else:
        document.close()
        routing.close()
    for service in ('document', 'routing'):
        name = service + ('-data.tgz' if profile == 'h2' else '-files.tgz')
        archive(physical(args.target / service), stage / name, h2=profile == 'h2', routing=service == 'routing')
        artifact = physical(getattr(args, service + '_jar'))
        shutil.copyfile(artifact, stage / (service + '.jar'))
    return publish_snapshot(stage, args.snapshot_root, profile, ledger, args.current_checkpoint, now())


def restore(args, ledger, scope):
    config = target_config(args.target, scope)
    snapshot = physical(args.snapshot_root) / identifier(args.snapshot)
    manifest, _ = verified_snapshot(snapshot, scope)
    profile = config['profile']
    if manifest['profile'] != profile:
        raise ValueError('Snapshot and target profiles differ')
    ops = ledger.restore_intents(manifest['ledgerCheckpoint'], args.current_checkpoint)
    for op, uid in ops:
        read_plan(ledger, op, uid)
    for name in ('replay.json', 'restore.json'):
        proof = args.target / name
        if proof.exists() or proof.is_symlink():
            physical(proof).unlink()
    for name in ('document', 'routing'):
        path = physical(args.target / name)
        if any(path.iterdir()):
            raise ValueError('Restore file target must be empty')
    if profile == 'postgres':
        url, container, storage = postgres_target(scope, config, 'postgres')
        db = Jdbc(physical(args.driver), url, 'public', container=container)
        try:
            if db.query("SELECT datname FROM pg_database WHERE datname='codoc_lifecycle'"):
                raise ValueError('Restore database already exists')
        finally:
            db.close()
        user = os.environ.get('CODOC_LIFECYCLE_DB_USER', '')
        with (snapshot / 'database.dump').open('rb') as source:
            pg_stream(container, ('pg_restore', '--list'), source=source)
        if postgres_target(scope, config, 'postgres')[2] != storage:
            raise ValueError('PostgreSQL storage changed before database creation')
        pg_stream(container, ('createdb', '-U', user, '--template=template0', 'codoc_lifecycle'))
        if postgres_target(scope, config)[2] != storage:
            raise ValueError('PostgreSQL storage changed before restore')
        with (snapshot / 'database.dump').open('rb') as source:
            pg_stream(container, ('pg_restore', '--exit-on-error', '--single-transaction',
                                  '--no-owner', '-U', user, '-d', 'codoc_lifecycle'), source=source)
    for name in ('document', 'routing'):
        filename = name + ('-data.tgz' if profile == 'h2' else '-files.tgz')
        extract_archive(snapshot / filename, args.target / name, h2=profile == 'h2')
    with open_target(args.target, scope, args.driver) as (document, routing, _, _):
        bound = storage_identity(args.target, scope)
        if profile == 'postgres' and bound != storage:
            raise ValueError('PostgreSQL storage changed after restore')
        databases = (document, routing)
        for db in databases:
            db.change('''
                CREATE TABLE IF NOT EXISTS codoc_lifecycle_recovery (
                    generation VARCHAR(36) NOT NULL, snapshot_id VARCHAR(36) NOT NULL,
                    manifest_sha VARCHAR(64) NOT NULL, storage_sha VARCHAR(64) NOT NULL,
                    replay_checkpoint VARCHAR(64)
                )
            ''')
            db.commit()
        receipt = restore_proof(args.target, snapshot, scope, str(uuid.uuid4()), bound,
                                database_identity(profile, databases))
        for db in databases:
            # Every restoration receives new evidence, even when the dump has old evidence in it.
            db.change('DELETE FROM codoc_lifecycle_recovery')
            db.change('INSERT INTO codoc_lifecycle_recovery VALUES (?, ?, ?, ?, NULL)',
                      *recovery_identity(receipt))
            db.commit()
        private_json(args.target / 'restore.json', receipt)


def storage_identity(target, scope):
    config = target_config(target, scope)
    if config['profile'] == 'postgres':
        return postgres_target(scope, config)[2]
    return digest([(file.stat().st_dev, file.stat().st_ino) for file in
                   (h2_database(physical(target), service) for service in ('document', 'routing'))])


def database_identity(profile, databases):
    if profile != 'postgres':
        return None
    states = []
    for db in databases:
        rows = db.query('''
            SELECT oid, EXTRACT(EPOCH FROM pg_postmaster_start_time()),
                   pg_relation_filenode('codoc_lifecycle_recovery'::regclass)
            FROM pg_database WHERE datname=current_database()
        ''')
        if len(rows) != 1 or any(value is None for value in rows[0]):
            raise ValueError('PostgreSQL recovery database or relation identity is unavailable')
        states.append(rows[0])
    return digest(states)


def restore_proof(target, snapshot, scope, generation, storage, database):
    return {'snapshot': snapshot.name, 'sha256': artifact_sha256(snapshot / 'manifest.json'),
            'target': digest([str(physical(target)), target_config(target, scope)]),
            'generation': identifier(generation), 'storage': storage, 'database': database}


def restore_identity(target, snapshot, scope, profile, databases):
    receipt = json.loads(physical(target / 'restore.json').read_text(encoding='utf-8'))
    if receipt != restore_proof(target, snapshot, scope, receipt['generation'], storage_identity(target, scope),
                                database_identity(profile, databases)):
        raise ValueError('Snapshot does not match the restore target')
    return receipt


def recovery_identity(receipt):
    return (receipt['generation'], receipt['snapshot'], receipt['sha256'],
            digest([receipt['storage'], receipt['database']]))


def recovery_checkpoint(db, receipt):
    rows = db.query('SELECT generation, snapshot_id, manifest_sha, storage_sha, replay_checkpoint FROM codoc_lifecycle_recovery')
    if len(rows) != 1 or rows[0][:4] != recovery_identity(receipt):
        raise ValueError('Restored database generation differs from independent evidence')
    return rows[0][4]


def check_admission(args, ledger, scope):
    snapshot = physical(args.snapshot_root) / identifier(args.snapshot)
    manifest, _ = verified_snapshot(snapshot, scope)
    with open_target(args.target, scope, args.driver) as (document, routing, _, profile):
        receipt = restore_identity(args.target, snapshot, scope, profile, (document, routing))
        checkpoint = ledger.checkpoint()
        if (manifest['profile'] != profile
                or json.loads(physical(args.target / 'replay.json').read_text(encoding='utf-8')) != (
                    receipt | {'checkpoint': checkpoint})
                or any(recovery_checkpoint(db, receipt) != checkpoint for db in (document, routing))):
            raise ValueError('Verified replay is absent at the current database generation or checkpoint')
    return receipt


def bind_matches(source, expected):
    expected = physical(expected).as_posix()
    source = source.replace('\\', '/')
    if os.name == 'nt':
        drive, rest = expected[0].lower(), expected[2:]
        paths = {expected, *(prefix + drive + rest for prefix in ('/run/desktop/mnt/host/', '/host_mnt/', '/mnt/'))}
        return source.casefold() in {item.casefold() for item in paths}
    return source == expected


def start_restored(args, ledger, scope):
    """Caller owns the target and snapshot locks through the validated start."""
    config = target_config(args.target, scope)
    if config['profile'] != 'postgres':
        raise ValueError('Managed service admission requires the isolated PostgreSQL profile')
    receipt = check_admission(args, ledger, scope)
    _, container, storage = postgres_target(scope, config)
    if storage != receipt['storage']:
        raise ValueError('Storage changed before starting restored services')
    info = json.loads(docker('inspect', '--type=container', container))[0]
    network = next(iter(info['NetworkSettings']['Networks']))
    snapshot = physical(args.snapshot_root) / receipt['snapshot']
    services = []
    for service, variable, schema in (
            ('document', 'SPRING_DATASOURCE_URL', 'public'),
            ('routing', 'WALKS_DATABASE_URL', 'routing,public')):
        name = config['container'] + '-' + service
        writer = json.loads(docker('inspect', '--type=container', name))[0]
        labels = writer['Config']['Labels'] or {}
        mounts = {entry['Destination']: entry for entry in writer.get('Mounts', [])}
        expected_dsn = f'jdbc:postgresql://{config["container"]}:5432/codoc_lifecycle?currentSchema={schema}'
        if (writer['Name'] != '/' + name or writer['State']['Status'] not in ('created', 'exited')
                or labels.get('io.codoc.lifecycle.scope') != scope or labels.get('io.codoc.lifecycle.role') != 'writer'
                or writer['HostConfig']['NetworkMode'] != network
                or writer['HostConfig']['PortBindings']
                or set(mounts) != {'/app/data', '/lab/service.jar'}
                or variable + '=' + expected_dsn not in writer['Config']['Env']):
            raise ValueError('An unexpected restored service configuration was found')
        for destination, path, writable in (
                ('/app/data', args.target / service, True), ('/lab/service.jar', snapshot / (service + '.jar'), False)):
            mount = mounts[destination]
            if mount['Type'] != 'bind' or mount['RW'] is not writable or not bind_matches(mount['Source'], path):
                raise ValueError('An unexpected restored service mount was found')
        services.append(writer['Id'])
    if postgres_target(scope, config)[2] != storage:
        raise ValueError('Storage changed before admission')
    try:
        docker('start', *services)
    except subprocess.SubprocessError:
        docker('stop', *services)
        raise


def guarded_replay(args, ledger, scope, document, routing, directory, profile):
    snapshot = physical(args.snapshot_root) / identifier(args.snapshot)
    manifest, _ = verified_snapshot(snapshot, scope)
    receipt = restore_identity(args.target, snapshot, scope, profile, (document, routing))
    if manifest['profile'] != profile:
        raise ValueError('Snapshot and target profiles differ')
    stamp = args.target / 'replay.json'
    if stamp.exists() or stamp.is_symlink():
        physical(stamp).unlink()
    for db in (document, routing):
        recovery_checkpoint(db, receipt)
        db.change('UPDATE codoc_lifecycle_recovery SET replay_checkpoint = NULL')
        db.commit()
    operations = ledger.restore_intents(manifest['ledgerCheckpoint'], args.current_checkpoint)
    for op, uid in operations:
        read_plan(ledger, op, uid)
    results = [accept_operation(ledger, document, routing, directory, uid, op) for op, uid in operations]
    if any(result['remaining'] for result in results):
        return {'status': 'QUARANTINE', 'operations': results}
    checkpoint = ledger.checkpoint()
    for db in (document, routing):
        db.change('UPDATE codoc_lifecycle_recovery SET replay_checkpoint = ?', checkpoint)
        db.commit()
    proof = receipt | {'checkpoint': checkpoint}
    private_json(stamp, proof)
    return {'status': 'REPLAY_VERIFIED', 'operations': results}


def retire_ledger(ledger, store, checkpoint, clearance):
    """Reclaim a fully expired scope. An old manifest cannot use the retired ledger."""
    inventory = clearance.get('copies')
    if (clearance.get('scope') != ledger.scope or clearance.get('checkpoint') != checkpoint or
            clearance.get('retentionEnded') is not True or
            inventory != {'managed': [], 'predeploy': [], 'replicas': [], 'other': []} or any(store.iterdir())):
        raise ValueError('Retirement requires a verified empty inventory and expired retention')
    identifier(clearance['verifiedCase'])
    with ledger.connect(write=True) as db:
        rows = ledger._checked_events(db)
        if not rows or rows[-1][-1] != checkpoint:
            raise ValueError('Retirement checkpoint differs')
        intents = {row[1] for row in rows if row[3] == 'INTENT'}
        if intents != {row[1] for row in rows if row[3] == 'VERIFIED'}:
            raise ValueError('Pending operations must be verified before retirement')
        for operation in intents:
            path = evidence_path(ledger, operation)
            if path.exists() or path.is_symlink():
                physical(path).unlink()
        db.execute('PRAGMA secure_delete=ON')
        db.execute('DELETE FROM events')
        db.execute("UPDATE ledger SET scope = 'retired'")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, required=True)
    parser.add_argument('--scope', required=True)
    parser.add_argument('--driver', type=Path, required=True)
    commands = parser.add_subparsers(dest='command', required=True)
    request = commands.add_parser('request-section')
    request.add_argument('--account', required=True)
    request.add_argument('--case', type=Path, required=True)
    request.add_argument('--section', choices=REQUESTS, required=True)
    request.add_argument('--resource')
    request.add_argument('--review-directory', type=Path, required=True)
    for name in ('dry-run', 'execute', 'resume', 'replay', 'backup', 'restore', 'check-admission', 'admit-and-start', 'retire-ledger'):
        command = commands.add_parser(name)
        command.add_argument('--snapshot-root', type=Path, required=True)
        command.add_argument('--ledger', type=Path, required=True)
        command.add_argument('--current-checkpoint', required=True)
        if name in ('dry-run', 'execute'):
            command.add_argument('--account', required=True)
            command.add_argument('--case', type=Path, required=True)
        if name == 'execute':
            command.add_argument('--confirm', required=True)
        if name == 'resume':
            command.add_argument('--operation', required=True)
        if name in ('restore', 'replay', 'check-admission', 'admit-and-start'):
            command.add_argument('--snapshot', required=True)
        if name == 'backup':
            command.add_argument('--staging', type=Path, required=True)
            command.add_argument('--document-jar', type=Path, required=True)
            command.add_argument('--routing-jar', type=Path, required=True)
        if name == 'retire-ledger':
            command.add_argument('--clearance', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        scope = identifier(args.scope)
        account = identifier(args.account) if hasattr(args, 'account') else None
        if args.command in ('restore', 'check-admission', 'admit-and-start', 'retire-ledger'):
            ledger = DeletionLedger(args.ledger, args.snapshot_root, scope)
            target_config(args.target, scope)
            if ledger.path.is_relative_to(physical(args.target)):
                raise ValueError('Ledger and target must be independent')
            with locked_store(args.target), locked_store(args.snapshot_root):
                if ledger.checkpoint() != args.current_checkpoint:
                    raise ValueError('Current independent checkpoint differs')
                if args.command == 'restore':
                    restore(args, ledger, scope)
                    print(json.dumps({'status': 'QUARANTINE'}))
                elif args.command == 'retire-ledger':
                    file = physical(args.clearance)
                    if os.name == 'posix' and file.stat().st_mode & 0o077:
                        raise ValueError('The operator clearance must be private')
                    retire_ledger(ledger, physical(args.snapshot_root), args.current_checkpoint,
                                  json.loads(file.read_text(encoding='utf-8')))
                    print(json.dumps({'status': 'RETIRED'}))
                elif args.command == 'admit-and-start':
                    start_restored(args, ledger, scope)
                    print(json.dumps({'status': 'ADMITTED_AND_STARTED'}))
                else:
                    check_admission(args, ledger, scope)
                    print(json.dumps({'status': 'REPLAY_VERIFIED'}))
            return 0
        with locked_store(args.target), open_target(args.target, scope, args.driver) as (document, routing, directory, profile):
            if args.command == 'request-section':
                case = reviewed_case(args.case, account, scope)
                target = physical(args.review_directory)
                if target.is_relative_to(physical(args.target)) or (os.name == 'posix' and target.stat().st_mode & 0o077):
                    raise ValueError('Use a private review directory outside the data target')
                file = target / (case['caseId'] + '-' + args.section + '.json')
                output = collect_request(document, routing, account, case, args.section, args.resource)
                private_json(file, output)
                print(json.dumps({'status': 'REVIEW_REQUIRED', 'records': len(output['records'])}))
                return 0
            ledger = DeletionLedger(args.ledger, args.snapshot_root, scope)
            if ledger.path.is_relative_to(physical(args.target)):
                raise ValueError('Ledger and target must be independent')
            if args.command == 'backup':
                print(json.dumps({'snapshot': capture(args, ledger, scope, document, routing, profile).name}))
                return 0
            with locked_store(args.snapshot_root):
                if ledger.checkpoint() != args.current_checkpoint:
                    raise ValueError('Current independent checkpoint differs')
                if args.command == 'replay':
                    report = guarded_replay(args, ledger, scope, document, routing, directory, profile)
                    print(json.dumps(report, sort_keys=True))
                    return 2 if report['status'] == 'QUARANTINE' else 0
                if args.command == 'resume':
                    operations = dict(ledger.restore_intents(args.current_checkpoint, args.current_checkpoint))
                    account = operations[identifier(args.operation)]
                    report = accept_operation(ledger, document, routing, directory, account, args.operation)
                else:
                    case = reviewed_case(args.case, account, scope, deletion=True)
                    review_identity(document, account, case)
                    plan = plan_for(document, routing, directory, account, case)
                    operation = operation_id(scope, account, plan)
                    confirmation = digest([scope, case['caseId'], operation, args.current_checkpoint])
                    if args.command == 'dry-run':
                        print(json.dumps({'operation': operation, 'confirm': confirmation, 'plan': plan}, sort_keys=True))
                        return 0
                    if args.confirm != confirmation:
                        raise ValueError('The current dry-run plan and case must be confirmed')
                    begin(ledger, account, operation, plan)
                    report = accept_operation(ledger, document, routing, directory, account, operation)
                print(json.dumps(report, sort_keys=True))
                return 2 if report['remaining'] else 0
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
        print(f'Lifecycle operation refused or interrupted: {type(error).__name__}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
