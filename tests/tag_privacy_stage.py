"""Verify collaborative tags on loopback staging using three dedicated QA accounts."""

import http.client
import json
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

from history_smoke import multistatus
from sharing_smoke import Shares
from webdav_smoke import Credentials, DAV, MIB, NC, SmokeError, WebDav, digest, member, require


OC = '{http://owncloud.org/ns}'
DENIED = (403, 404)
FILE_ID = b'<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns"><d:prop><oc:fileid/></d:prop></d:propfind>'
TAG_NAME = b'''<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop><oc:id/><oc:display-name/><oc:user-visible/><oc:user-assignable/></d:prop>
</d:propfind>'''
TAG_ASSIGNMENTS = b'''<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">
  <d:prop><nc:object-ids/></d:prop>
</d:propfind>'''


class StageDav(WebDav):
    """Use the existing DAV client against the fixed, loopback-only stage endpoint."""

    def __init__(self):
        self.endpoint = urlsplit('http://127.0.0.1:18880')
        self.timeout = 10
        self.root_path = '/remote.php/dav'

    def connection(self):
        return http.client.HTTPConnection(self.endpoint.hostname, self.endpoint.port, timeout=self.timeout)


def create_tag(dav, account, resource, name):
    with dav.request('POST', resource, account, (201,), label='Create the generated collaborative tag',
                     headers={'Content-Type': 'application/json'}, body=json.dumps({
                         'name': name, 'userVisible': True, 'userAssignable': True,
                     })) as response:
        location = urlsplit(response.getheader('Content-Location', '')).path
    match = re.fullmatch(r'/remote\.php/dav/systemtags/([1-9][0-9]*)', location)
    require(match is not None, 'Tag creation did not return a canonical numeric ID.')
    return match[1]


def check_definition(dav, account, tag_id, name):
    path = dav.root_path + '/systemtags/' + tag_id
    result = multistatus(dav, account, 'PROPFIND', path, TAG_NAME, 'Read the collaborative label', depth='0')
    definition = member(result, path)
    require(definition == {OC + 'id': tag_id, OC + 'display-name': name,
                           OC + 'user-visible': 'true', OC + 'user-assignable': 'true'},
            'This account could not see the expected server-wide label definition.')


def check_query(dav, account, tag_id, expected):
    query = f'''<oc:filter-files xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
      <d:prop><oc:fileid/></d:prop>
      <oc:filter-rules><oc:systemtag>{tag_id}</oc:systemtag></oc:filter-rules>
    </oc:filter-files>'''.encode()
    results = multistatus(dav, account, 'REPORT', dav.path('files', account) + '/', query, 'Filter Files by tag')
    actual = {unquote(path): fields.get(OC + 'fileid') for path, fields in results.items()}
    require(actual == expected, f'Tag filtering returned incorrect files for {account.username.split("-")[2]}.')

    resource = dav.root_path + '/systemtags/' + tag_id + '/files'
    with dav.request('PROPFIND', resource, account, (207,), label='Read scoped file assignments',
                     headers={'Depth': '0', 'Content-Type': 'application/xml'}, body=TAG_ASSIGNMENTS) as response:
        data = response.read(MIB + 1)
    require(len(data) <= MIB, 'The scoped assignment response exceeded its limit.')
    root = ElementTree.fromstring(data)
    assigned = root.find('./' + DAV + 'response/' + DAV + 'propstat/' + DAV + 'prop/' + NC + 'object-ids')
    require(assigned is not None, 'Scoped file assignments did not return the object ID property.')
    require({item.text for item in assigned.iter(NC + 'id')} == set(expected.values()),
            'Scoped file assignments returned different IDs from the tag filter.')


def check_relations(dav, account, relation, tags):
    results = multistatus(dav, account, 'PROPFIND', relation, TAG_NAME, 'Read file tag assignments', depth='1')
    actual = {props[OC + 'id']: props[OC + 'display-name'] for props in results.values() if OC + 'id' in props}
    require(actual == tags, 'The generated file does not have the expected tag assignments.')


def run(paths):
    roles = ('owner', 'reader', 'outsider')
    accounts = tuple(Credentials.read(path) for path in paths)
    for role, account in zip(roles, accounts, strict=True):
        require(re.fullmatch(f'qa-tag-{role}-[a-f0-9]{{12}}', account.username) is not None,
                'Use fresh isolated qa-tag owner, reader and outsider accounts.')
    owner, reader, outsider = accounts
    dav = StageDav()
    shares = Shares(dav)
    nonce = secrets.token_hex(8)
    folder, name = 'tag-qa-' + nonce, 'private-fixture-' + nonce + '.txt'
    print(f'Tag test fixture {folder}. Synthetic data will be retained.', flush=True)
    source = dav.path('files', owner, folder, name)
    content = f'Synthetic tag QA {nonce}\n'.encode()
    dav.send('MKCOL', dav.path('files', owner, folder), owner, (201,), label='Create the generated folder')
    dav.send('PUT', source, owner, (201,), headers={'If-None-Match': '*'}, body=content, label='Upload the generated file')
    properties = multistatus(dav, owner, 'PROPFIND', source, FILE_ID, 'Read the generated file ID', depth='0')
    file_id = (member(properties, source) or {}).get(OC + 'fileid', '')
    require(re.fullmatch(r'[1-9][0-9]*', file_id or '') is not None, 'Expected a numeric ID for the generated file.')
    relation = dav.root_path + '/systemtags-relations/files/' + file_id
    first_label, second_label = 'QA owner tag ' + nonce, 'QA shared tag ' + nonce
    first_tag = create_tag(dav, owner, relation, first_label)
    second_tag = create_tag(dav, reader, dav.root_path + '/systemtags', second_label)
    check_relations(dav, owner, relation, {first_tag: first_label})
    check_query(dav, owner, first_tag, {source: file_id})

    for account in (reader, outsider):
        check_definition(dav, account, first_tag, first_label)
        check_query(dav, account, first_tag, {})
        dav.send('PROPFIND', relation, account, DENIED, headers={'Depth': '1'},
                 label='Unshared file relations hidden')
        dav.send('GET', source, account, DENIED, label='Unshared private file bytes denied')
    print('Public label is visible server-wide. Unshared file paths, bytes and scoped tag mappings are private.', flush=True)

    share_id, _ = shares.create(owner, '/' + folder + '/' + name, 0, set(),
                                shareWith=reader.username, permissions=1)
    pending = shares.call('GET', reader, '/pending', label='List pending QA invitations')
    if any(str(item.get('id')) == share_id for item in pending or []):
        shares.call('POST', reader, '/pending/' + share_id, label='Accept the generated QA share')
    incoming = shares.call('GET', reader, query={'shared_with_me': 'true'}, label='Read the new incoming share')
    records = [entry for entry in (incoming or []) if str(entry.get('id')) == share_id]
    require(len(records) == 1 and records[0].get('file_target') == '/' + name,
            'The generated read-only share did not have its expected recipient path.')
    mount = dav.path('files', reader, name)
    dav.checksum(mount, reader, len(content), digest(content))
    check_query(dav, reader, first_tag, {mount: file_id})
    check_relations(dav, reader, relation, {first_tag: first_label})
    dav.send('PUT', relation + '/' + second_tag, reader, (403,), label='Read-only share cannot assign a new tag')
    check_relations(dav, owner, relation, {first_tag: first_label})

    updated = shares.call('PUT', owner, '/' + share_id, form={'permissions': 3},
                          label='Give update permission on only the generated share')
    require(str(updated.get('permissions')) == '3', 'The generated share did not grant update permission.')
    dav.send('PUT', relation + '/' + second_tag, reader, (201,), label='Editable share can assign the second tag')
    check_relations(dav, owner, relation, {first_tag: first_label, second_tag: second_label})
    check_query(dav, owner, second_tag, {source: file_id})
    check_query(dav, reader, second_tag, {mount: file_id})
    dav.send('GET', source, reader, DENIED, label='Recipient direct owner namespace remains private')
    check_definition(dav, outsider, second_tag, second_label)
    for tag_id in (first_tag, second_tag):
        check_query(dav, outsider, tag_id, {})
    dav.send('PROPFIND', relation, outsider, DENIED, headers={'Depth': '1'}, label='Outsider relation access remains denied')
    dav.send('GET', mount, outsider, DENIED, label='Outsider cannot download from the recipient share')
    dav.checksum(source, owner, len(content), digest(content))
    print('Read-only share exposed the tag and file but denied assignment with HTTP 403.', flush=True)
    print('Update permission allowed assignment. Owner and recipient found the new tag, and the outsider did not.', flush=True)


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit('Usage: tag_privacy_stage.py owner.json reader.json outsider.json')
    try:
        run(tuple(Path(path) for path in sys.argv[1:]))
    except SmokeError as error:
        raise SystemExit(str(error)) from None
