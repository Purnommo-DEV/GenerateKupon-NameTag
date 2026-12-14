"""Read-only E-Masjid HTTP adapter and separate snapshot/mapping foundation.

No renderer, TXT reader, Generate or Export path consumes this cache in V3.2.
"""
import copy
import datetime as dt
import hashlib
import http.client
import json
import os
import re
import socket
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from flask import jsonify, request, has_request_context


CATEGORIES = {'dhuafa': 'Dhuafa', 'yatim_dhuafa': 'Yatim'}
CANDIDATES = dict(zip(
    ['Bapak Imam Syahyudi', 'Bapak Indra', 'Ibu Alfi', 'Ibu Dewi Masitoh', 'Ibu Dona',
     'Ibu Fitri', 'Ibu Nastiti Handayani', 'Ibu Nunung', 'Ibu Sandra', 'Ibu Titien Komariah', 'Ibu Titin Haryanti'],
    ['ImamSyahyudi', 'Indra', 'Alfi', 'Dewi', 'Dona', 'Fitri', 'Nastiti', 'Nunung', 'Sandra', 'Titien_K', 'Titin_H']))


def load_local_environment(root):
    """Read only this Generate workspace's two integration keys; deployment env wins."""
    path = os.path.join(root, '.env')
    if not os.path.isfile(path):
        return
    try:
        with open(path, encoding='utf-8-sig') as stream:
            for line in stream:
                key, separator, value = line.strip().partition('=')
                if separator and key in ('EMASJID_BASE_URL', 'EMASJID_INTEGRATION_TOKEN', 'EMASJID_LOCAL_BASE_URL', 'EMASJID_LOCAL_INTEGRATION_TOKEN', 'EMASJID_PRODUCTION_BASE_URL', 'EMASJID_PRODUCTION_INTEGRATION_TOKEN', 'EMASJID_PRODUCTION_AUTH_TRANSPORT'):
                    value = value.strip()
                    if value.startswith('"'):
                        value = json.loads(value)
                    elif value.startswith("'") and value.endswith("'"):
                        value = value[1:-1]
                    if not isinstance(value, str):
                        raise ValueError('Invalid integration configuration')
                    os.environ.setdefault(key, value)
    except (OSError, ValueError):
        raise RuntimeError('Konfigurasi integrasi lokal tidak dapat dibaca; periksa dua key E-Masjid tanpa mencetak credential.') from None


class IntegrationError(Exception):
    def __init__(self, code, message, status=502):
        super().__init__(message)
        self.code, self.status = code, status


def need(condition, message='Struktur respons E-Masjid tidak valid.'):
    if not condition:
        raise IntegrationError('INVALID_SCHEMA', message)


def integer(value, minimum=0):
    return type(value) is int and minimum <= value <= 9007199254740991


def text(value, maximum=255):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= maximum and not any(ord(c) < 32 for c in value)


def unique_json(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON key')
        result[key] = value
    return result


def period(value, year=None):
    need(isinstance(value, dict))
    need(integer(value.get('tahun_program'), 1901) and value['tahun_program'] <= 2155)
    need(year is None or value['tahun_program'] == year, 'Tahun snapshot berbeda dari periode terpilih.')
    need(text(value.get('period_key')) and text(value.get('label')))
    need(type(value.get('finalized')) is bool and integer(value.get('coupon_revision')))
    return {key: value[key] for key in ('tahun_program', 'period_key', 'label', 'finalized', 'coupon_revision')}


def validate_catalog(data, year, snapshot=False):
    need(isinstance(data, dict) and type(data.get('schema_version')) is int and data['schema_version'] == 1)
    info = period(data.get('period'), year)
    need(isinstance(data.get('snapshot_revision'), str) and re.fullmatch('[0-9a-f]{64}', data['snapshot_revision']))
    need(type(data.get('complete')) is bool and isinstance(data.get('sources'), list))
    need(isinstance(data.get('summary'), dict))
    if snapshot:
        if data['complete'] is not True or data.get('conflicts') != [] or not info['finalized']:
            raise IntegrationError('INCOMPLETE_SNAPSHOT', 'Snapshot belum lengkap atau memiliki konflik. Snapshot valid terakhir dipertahankan.', 409)
        need(data.get('coupon_revision') == info['coupon_revision'] and integer(data.get('coupon_revision')))
        need(text(data.get('generated_at'), 100))
    sources, ids, participation_ids, numbers = [], set(), set(), set()
    for raw in data['sources']:
        need(isinstance(raw, dict) and integer(raw.get('external_source_id'), 1))
        source_id = raw['external_source_id']
        need(source_id not in ids, 'Source ID berulang.')
        ids.add(source_id)
        need(text(raw.get('name')) and type(raw.get('is_active')) is bool)
        groups = raw.get('groups')
        need(isinstance(groups, list) and all(isinstance(g, str) and g in CATEGORIES for g in groups))
        need(len(groups) == len(set(groups)))
        counts = raw.get('counts')
        count_keys = ('registered_dhuafa', 'registered_yatim_dhuafa', 'active_numbered', 'printable')
        need(isinstance(counts, dict) and all(integer(counts.get(k)) for k in count_keys))
        need(counts['active_numbered'] >= counts['printable'])
        clean = {'external_source_id': source_id, 'name': raw['name'], 'is_active': raw['is_active'],
                 'groups': list(groups), 'counts': {k: counts[k] for k in count_keys}}
        if snapshot:
            need(isinstance(raw.get('participants'), list))
            participants, by_category = [], {key: 0 for key in CATEGORIES}
            for p in raw['participants']:
                need(isinstance(p, dict) and integer(p.get('participation_id'), 1))
                need(p['participation_id'] not in participation_ids, 'Participation ID berulang.')
                need(isinstance(p.get('number'), str) and re.fullmatch('[1-9][0-9]{0,9}', p['number']))
                need(p['number'] not in numbers, 'Nomor resmi berulang lintas Source.')
                need(text(p.get('name'), 150) and p.get('gender') in ('L', 'P') and p.get('category') in CATEGORIES)
                need(p['category'] in groups)
                participation_ids.add(p['participation_id']); numbers.add(p['number'])
                by_category[p['category']] += 1
                participants.append({k: p[k] for k in ('participation_id', 'number', 'name', 'gender', 'category')})
            need(counts['printable'] == len(participants))
            need(all(counts['registered_' + c] >= n for c, n in by_category.items()))
            participants.sort(key=lambda p: (int(p['number']), p['participation_id']))
            clean['participants'] = participants
        sources.append(clean)
    summary = data['summary']
    required = ('total_sources', 'total_registered', 'total_active_numbered', 'total_printable',
                'eligible_unnumbered', 'unverified', 'over_age', 'needs_age_verification', 'issued_not_active')
    need(all(integer(summary.get(k)) for k in required))
    need(summary['total_sources'] == len(sources))
    need(summary['total_printable'] == sum(s['counts']['printable'] for s in sources))
    need(summary['total_active_numbered'] == sum(s['counts']['active_numbered'] for s in sources)
         or data['complete'] is False)
    need(summary['total_registered'] == sum(s['counts']['registered_dhuafa'] + s['counts']['registered_yatim_dhuafa'] for s in sources)
         or data['complete'] is False)
    if snapshot:
        need(summary['eligible_unnumbered'] == 0 and summary['total_printable'] == len(participation_ids))
    result = {'schema_version': 1, 'period': info, 'snapshot_revision': data['snapshot_revision'],
              'complete': data['complete'], 'sources': sorted(sources, key=lambda s: s['external_source_id']),
              'summary': {k: summary[k] for k in required}}
    if snapshot:
        result.update(coupon_revision=info['coupon_revision'], conflicts=[], generated_at=data['generated_at'])
    return result


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward bearer credentials to another destination.


class EmasjidIntegration:
    def __init__(self, root, source_root, profile, resolver, source_lock, folder_path, kinds):
        self.root, self.source_root, self.profile, self.resolver = root, source_root, profile, resolver
        self.source_lock, self.folder_path, self.kinds = source_lock, folder_path, kinds
        self.lock = threading.RLock()
        self.remote = {}  # Connection/catalog checks are deliberately not persisted.
        self.timeout = 8

    def config(self):
        environment = request.cookies.get('emasjid_environment', 'local') if has_request_context() else 'local'
        if environment == 'production':
            value = os.environ.get('EMASJID_PRODUCTION_BASE_URL', 'https://raudhotuljannah.org')
            token = os.environ.get('EMASJID_PRODUCTION_INTEGRATION_TOKEN', '')
        else:
            value = os.environ.get('EMASJID_LOCAL_BASE_URL', os.environ.get('EMASJID_BASE_URL', 'http://localhost:8000'))
            token = os.environ.get('EMASJID_LOCAL_INTEGRATION_TOKEN', os.environ.get('EMASJID_INTEGRATION_TOKEN', ''))
        value = value.strip().rstrip('/')
        try:
            parts = urllib.parse.urlsplit(value)
            valid = (parts.scheme in ('http', 'https') and parts.hostname and not parts.username and not parts.password
                     and not parts.query and not parts.fragment and parts.port != 0
                     and (parts.scheme == 'https' or parts.hostname in ('localhost', '127.0.0.1', '::1')))
            if environment == 'production':
                valid = valid and parts.scheme == 'https'
                local_url = os.environ.get('EMASJID_LOCAL_BASE_URL', os.environ.get('EMASJID_BASE_URL', 'http://localhost:8000')).strip().rstrip('/')
                valid = valid and value != local_url
        except ValueError:
            valid = False
        if not valid or len(token) < 32 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise IntegrationError('NOT_CONFIGURED', 'Belum Dikonfigurasi: periksa base URL dan credential backend untuk environment terpilih. Token Local tidak digunakan untuk Production.', 503)
        return value, token

    def scope(self):
        base, _ = self.config()
        return hashlib.sha256(base.encode()).hexdigest()[:24]

    def path(self, name):
        return os.path.join(self.root(), 'Program', 'Integration', 'EMasjid', self.scope(), name)

    def fetch(self, endpoint):
        base, token = self.config()
        transport = 'bearer'
        if has_request_context() and request.cookies.get('emasjid_environment', 'local') == 'production':
            transport = os.environ.get('EMASJID_PRODUCTION_AUTH_TRANSPORT', 'bearer').strip().lower()
        if transport not in ('bearer', 'custom'):
            raise IntegrationError('NOT_CONFIGURED', 'Transport autentikasi Production harus bearer atau custom.', 503)
        headers = {'Accept': 'application/json'}
        if transport == 'custom':
            headers['X-Santunan-Integration-Token'] = token
        else:
            headers['Authorization'] = 'Bearer ' + token
        req = urllib.request.Request(base + '/api/santunan-ramadhan/' + endpoint,
                                     headers=headers)
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=self.timeout) as response:
                if response.status != 200:
                    raise IntegrationError('REMOTE_ERROR', 'Respons HTTP E-Masjid tidak berhasil.')
                raw = response.read(16 * 1024 * 1024 + 1)
                if len(raw) > 16 * 1024 * 1024:
                    raise IntegrationError('INVALID_JSON', 'Respons E-Masjid melebihi batas ukuran.')
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise IntegrationError('INVALID_TOKEN', 'Token integrasi ditolak oleh E-Masjid.', 401) from None
            if error.code == 404:
                raise IntegrationError('ENDPOINT_NOT_FOUND', 'Endpoint API E-Masjid belum tersedia (HTTP 404). Periksa deployment route, route cache, dan web server.', 502) from None
            raise IntegrationError('REMOTE_ERROR', 'E-Masjid mengembalikan HTTP ' + str(error.code) + '.', 502) from None
        except (TimeoutError, socket.timeout):
            raise IntegrationError('TIMEOUT', 'Batas waktu koneksi E-Masjid terlampaui.', 504) from None
        except urllib.error.URLError as error:
            code = 'TIMEOUT' if isinstance(error.reason, (TimeoutError, socket.timeout)) else 'UNREACHABLE'
            raise IntegrationError(code, 'Tidak dapat terhubung ke E-Masjid.', 504 if code == 'TIMEOUT' else 502) from None
        except (OSError, http.client.HTTPException):
            raise IntegrationError('UNREACHABLE', 'Tidak dapat terhubung ke E-Masjid.', 502) from None
        try:
            def invalid_constant(value):
                raise ValueError('Non-standard JSON constant')
            return json.loads(raw.decode('utf-8'), object_pairs_hook=unique_json, parse_constant=invalid_constant)
        except (ValueError, UnicodeError, RecursionError):
            raise IntegrationError('INVALID_JSON', 'Respons E-Masjid bukan JSON yang valid.') from None

    def mark(self, **values):
        self.remote.setdefault(self.scope(), {}).update(values)

    def read_json(self, name, default=None):
        try:
            with open(self.path(name), encoding='utf-8') as stream:
                return json.load(stream, object_pairs_hook=unique_json)
        except FileNotFoundError:
            return copy.deepcopy(default)
        except (OSError, ValueError):
            raise IntegrationError('LOCAL_STATE_ERROR', 'State integrasi lokal rusak atau tidak dapat dibaca. Data manual tidak digunakan sebagai pengganti.', 409) from None

    def write_json(self, name, value):
        target = self.path(name)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        fd, stage = tempfile.mkstemp(prefix='.atomic-', dir=os.path.dirname(target))
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.flush(); os.fsync(stream.fileno())
            os.replace(stage, target)
        finally:
            if os.path.exists(stage):
                os.unlink(stage)

    def periods(self):
        data = self.fetch('periods')
        need(isinstance(data, dict) and type(data.get('schema_version')) is int and data['schema_version'] == 1)
        need(isinstance(data.get('periods'), list))
        result, years = [], set()
        for row in data['periods']:
            p = period(row)
            need(p['tahun_program'] not in years and integer(row.get('active_numbered')) and integer(row.get('total_registered')))
            years.add(p['tahun_program'])
            p.update(active_numbered=row['active_numbered'], total_registered=row['total_registered'])
            result.append(p)
        self.mark(connection='CONNECTED', message='Terhubung', periods=sorted(result, key=lambda p: p['tahun_program']))
        return result

    def catalog(self, year):
        data = validate_catalog(self.fetch('sources?tahun_program=' + str(year)), year)
        self.mark(connection='CONNECTED', message='Terhubung')
        self.remote[self.scope()].setdefault('catalogs', {})[year] = data
        self.remote[self.scope()].setdefault('verified', {})[year] = data['snapshot_revision'] if data['complete'] else None
        return data

    def cached(self, year):
        data = self.read_json(str(year) + '.json')
        if data is None:
            return None
        need(isinstance(data, dict) and text(data.get('synced_at'), 100) and data.get('origin_scope') == self.scope())
        data['snapshot'] = validate_catalog(data.get('snapshot'), year, snapshot=True)
        actual_digest = hashlib.sha256(json.dumps(data['snapshot'], sort_keys=True, ensure_ascii=False,
                                       separators=(',', ':'), allow_nan=False).encode()).hexdigest()
        if data.get('payload_digest') is not None and data['payload_digest'] != actual_digest:
            raise IntegrationError('LOCAL_STATE_ERROR', 'Digest snapshot lokal berbeda; cache perlu ditinjau sebelum dipakai.', 409)
        data['integrity_verified'] = data.get('payload_digest') == actual_digest
        return data

    def sync(self, year):
        with self.lock:
            raw = self.fetch('snapshot?tahun_program=' + str(year))
            try:
                data = validate_catalog(raw, year, snapshot=True)
            except IntegrationError as error:
                if error.code == 'INCOMPLETE_SNAPSHOT':
                    # Preserve only contract-relevant conflict metadata, never unknown personal fields.
                    conflicts = []
                    for conflict in raw.get('conflicts', []) if isinstance(raw.get('conflicts'), list) else []:
                        if isinstance(conflict, dict):
                            clean = {key: conflict[key] for key in ('type', 'participation_id', 'number', 'issued_source_id',
                                'issued_source_name', 'current_source_id', 'current_source_name', 'requires_review')
                                if key in conflict and (conflict[key] is None or type(conflict[key]) in (str, int, bool))}
                            conflicts.append(clean)
                    self.remote.setdefault(self.scope(), {}).setdefault('rejections', {})[year] = {
                        'code': error.code, 'conflicts': conflicts, 'requires_review': True,
                        'message': 'Snapshot terbaru ditolak; data valid terakhir dipertahankan untuk review.'}
                raise
            from participant_data import compare_snapshots
            old = self.cached(year)
            envelope = {'origin_scope': self.scope(), 'synced_at': dt.datetime.now(dt.timezone.utc).isoformat(),
                        'snapshot': data, 'changes': compare_snapshots(old['snapshot'] if old else None, data)}
            envelope['payload_digest'] = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                                        separators=(',', ':'), allow_nan=False).encode()).hexdigest()
            envelope['integrity_verified'] = True
            previous = copy.deepcopy(self.remote.get(self.scope(), {}))
            try:
                self.mark(connection='CONNECTED', message='Terhubung')
                state = self.remote[self.scope()]
                state.setdefault('catalogs', {})[year] = data
                state.setdefault('verified', {})[year] = data['snapshot_revision']
                state.setdefault('rejections', {}).pop(year, None)
                # Validate local mapping/template inventory before the single cache commit.
                # A failed response must not have replaced the previously accepted snapshot.
                result = self.inventory(year, pending=envelope)
                self.write_json(str(year) + '.json', envelope)
            except Exception:
                self.remote[self.scope()] = previous
                raise
            return result

    def mappings(self):
        data = self.read_json('mappings.json', {'schema_version': 1, 'entries': {}})
        need(isinstance(data, dict) and data.get('schema_version') == 1 and isinstance(data.get('entries'), dict))
        folders = set()
        for key, entry in data['entries'].items():
            need(isinstance(key, str) and re.fullmatch('[1-9][0-9]*', key) and isinstance(entry, dict))
            need(entry.get('status') in ('linked', 'deferred') and text(entry.get('name')))
            folder = entry.get('local_source_folder')
            if entry['status'] == 'linked':
                self.folder_path(folder)
                need(folder.casefold() not in folders, 'Satu folder terhubung ke beberapa Source ID.')
                folders.add(folder.casefold())
        return data

    def auto_folder(self, source_id):
        return 'EMasjid_' + self.scope()[:8] + '_' + str(source_id)

    def readable_folder(self, source, old=None):
        if old and old.get('status') == 'linked' and old.get('local_source_folder') not in self.folders():
            return old['local_source_folder']
        name = re.sub(r'[\\/<>:"|?*\x00-\x1f]', ' ', source['name']).strip(' .')[:100].rstrip(' .')
        try:
            self.folder_path(name)
        except ValueError:
            name = 'Source ' + str(source['external_source_id'])
        reserved = {n.casefold() for n in self.folders()}
        parent = os.path.join(self.root(), 'Program', 'Integration', 'EMasjid')
        if os.path.isdir(parent):
            for scope in os.listdir(parent):
                path = os.path.join(parent, scope, 'mappings.json')
                if os.path.isfile(path):
                    with open(path, encoding='utf-8') as stream:
                        for entry in json.load(stream).get('entries', {}).values():
                            if entry.get('local_source_folder'):
                                reserved.add(entry['local_source_folder'].casefold())
        candidate = name
        index = 0
        while candidate.casefold() in reserved:
            index += 1
            candidate = name + ' - ' + str(source['external_source_id']) + '-' + self.scope()[:8] + ('-' + str(index) if index > 1 else '')
        return candidate

    def design_profile(self, folder):
        profile = self.profile(folder)
        design = profile.get('integration_designs', {}).get(self.scope(), {})
        return {**profile, **{k: design[k] for k in ('groups', 'tag_mode', 'active_types') if k in design}}

    def template_context(self, identity, allow_catalog=False):
        need(isinstance(identity, dict), 'Konteks E-Masjid diperlukan.')
        year, sid = identity.get('year'), identity.get('external_source_id')
        need(integer(year, 1901) and year <= 2155 and integer(sid, 1), 'Identitas Source/periode tidak valid.')
        need(identity.get('instance_scope', self.scope()) == self.scope(), 'Instance E-Masjid berubah; buka ulang editor.')
        cached = self.cached(year)
        catalog_only = cached is None and allow_catalog
        need(catalog_only or (cached is not None and cached.get('integrity_verified')), 'Sinkronisasi snapshot peserta diperlukan untuk preview peserta. Desain dapat disiapkan melalui Kelola Template.')
        snapshot = self.catalog(year) if catalog_only else cached['snapshot']
        need(identity.get('snapshot_revision', snapshot['snapshot_revision']) == snapshot['snapshot_revision'], 'Snapshot berubah; buka ulang editor.')
        source = next((s for s in snapshot['sources'] if s['external_source_id'] == sid), None)
        need(source is not None, 'Source tidak tersedia pada periode ini; muat ulang katalog Source.')
        if catalog_only:
            source = {**source, 'participants': []}
        entry = self.mappings()['entries'].get(str(sid), {})
        folder = entry.get('local_source_folder') if entry.get('status') == 'linked' else None
        need(folder and folder in self.folders(), 'Hubungkan penyimpanan template terlebih dahulu.')
        need(identity.get('folder', folder) == folder, 'Mapping berubah; buka ulang editor.')
        groups = ([CATEGORIES[c] for c in source['groups']] if catalog_only else
                  [CATEGORIES[c] for c in CATEGORIES if any(p['category'] == c for p in source['participants'])])
        profile = self.design_profile(folder)
        mode = profile['tag_mode'] if len(groups) != 1 else 'separate'
        # No print-ready participants: retain editable existing designs without inventing demand.
        editable = groups or profile['groups'] or [CATEGORIES[c] for c in source['groups']] or list(CATEGORIES.values())
        # An empty official Source may prepare designs; these are storage types, not participant categories.
        context = {'year': year, 'external_source_id': sid, 'instance_scope': self.scope(),
                   'snapshot_revision': snapshot['snapshot_revision'], 'folder': folder}
        return {'identity': context, 'catalog_only': catalog_only, 'name': source['name'], 'groups': groups, 'editable_groups': editable,
                'tag_mode': mode, 'required_types': self.kinds(groups, mode),
                'active_types': self.kinds(editable, mode), 'participants': source['participants'],
                'ready_dhuafa': sum(p['category'] == 'dhuafa' for p in source['participants']),
                'ready_yatim': sum(p['category'] == 'yatim_dhuafa' for p in source['participants']),
                'ready_total': len(source['participants']), 'folder': folder}

    def bulk_map(self, year, choices, confirm):
        need(confirm is True and isinstance(choices, list) and choices, 'Konfirmasi mapping bulk diperlukan.')
        with self.lock, self.source_lock:
            catalog = self.catalog(year)
            sources = {s['external_source_id']: s for s in catalog['sources']}
            mappings = self.mappings()
            ids = set()
            for choice in choices:
                sid, folder = choice.get('external_source_id'), choice.get('local_source_folder')
                need(integer(sid, 1) and sid in sources and sid not in ids, 'Source ID bulk tidak valid/duplikat.')
                ids.add(sid)
                need(isinstance(folder, str) and folder in self.folders(), 'Pilih folder existing yang valid.')
                target = os.path.realpath(self.folder_path(folder))
                need(os.path.commonpath([os.path.realpath(self.source_root()), target]) == os.path.realpath(self.source_root()), 'Folder keluar dari Sources.')
                mappings['entries'][str(sid)] = {'name': sources[sid]['name'], 'status': 'linked', 'local_source_folder': folder}
            linked = [os.path.realpath(self.folder_path(e['local_source_folder'])).casefold()
                      for e in mappings['entries'].values() if e['status'] == 'linked']
            need(len(linked) == len(set(linked)), 'Folder dipilih oleh lebih dari satu Source.')
            result = self.inventory(year, mappings_override=mappings)
            self.write_json('mappings.json', mappings)
            return result

    def templates(self, source, folder):
        required = [CATEGORIES[c] for c in CATEGORIES if any(p['category'] == c for p in source.get('participants', []))]
        if not folder or not os.path.isdir(self.folder_path(folder)):
            return {'complete': not required, 'missing': self.kinds(required, 'separate'), 'category_mismatch': [], 'tag_mode': 'separate'}
        profile = self.design_profile(folder)
        mode = profile['tag_mode'] if len(required) != 1 else 'separate'
        missing = []
        required_types = ['Kupon' + group for group in required]
        required_types += (['TagDhuafaYatim'] if len(required) == 2 and mode == 'combined'
                           else ['Tag' + group for group in required])
        for kind in required_types:
            if kind not in profile['active_types']:
                missing.append(kind)
                continue
            kind_groups = [g for g in required if kind in self.kinds([g], 'separate')] if kind != 'TagDhuafaYatim' else required
            genders = {p['gender'].lower() for p in source.get('participants', []) if CATEGORIES[p['category']] in kind_groups}
            for gender in genders or {'l', 'p'}:
                template = self.resolver(folder, kind, gender)
                if not template or template.get('blocked_reason'):
                    missing.append(kind); break
                try:
                    # Reuse PIL already required by the existing renderer; never modify an image.
                    from PIL import Image
                    with Image.open(template['path']) as image:
                        if image.format != 'PNG':
                            raise ValueError('PNG required')
                        image.verify()
                except (OSError, ValueError):
                    missing.append(kind); break
        review = profile.get('integration_designs', {}).get(self.scope(), {})
        needs_review = review.get('reviewed_year') != source.get('_year') or review.get('reviewed_groups') != required or review.get('external_source_id') != source['external_source_id']
        return {'requires_review': needs_review, 'required_types': required_types, 'complete': not missing and not profile.get('metadata_error') and not needs_review, 'missing': sorted(set(missing)),
                'category_mismatch': [g for g in required if g not in profile['groups']], 'tag_mode': mode,
                'metadata_error': bool(profile.get('metadata_error'))}

    def inventory(self, year=None, pending=None, mappings_override=None):
        try:
            base, _ = self.config()
        except IntegrationError as error:
            return {'configured': False, 'connection': error.code, 'message': str(error), 'base_url': '',
                    'year': year, 'sources': [], 'snapshot': None, 'summary': {}, 'local_folders': self.folders()}
        state = self.remote.get(self.scope(), {})
        cached_periods = []
        if year is None and os.path.isdir(self.path('')):
            for filename in os.listdir(self.path('')):
                if re.fullmatch(r'[0-9]{4}\.json', filename):
                    saved = self.cached(int(filename[:4]))
                    cached_periods.append({**saved['snapshot']['period'], 'printable': saved['snapshot']['summary']['total_printable']})
        cached = pending if pending is not None else (self.cached(year) if year else None)
        catalog = state.get('catalogs', {}).get(year)
        # A new catalogue must not silently replace the accepted participant dataset.
        data = cached['snapshot'] if cached else catalog
        mapping = (self.mappings() if mappings_override is None else mappings_override)['entries']
        rows = []
        for source in data['sources'] if data else []:
            entry = mapping.get(str(source['external_source_id']))
            folder = entry.get('local_source_folder') if entry and entry['status'] == 'linked' else None
            counts = source['counts']
            ready = {c: sum(p['category'] == c for p in source.get('participants', [])) for c in CATEGORIES}
            fresh = next((s for s in catalog['sources'] if s['external_source_id'] == source['external_source_id']), None) if catalog else None
            rows.append({'external_source_id': source['external_source_id'], 'name': (fresh or source)['name'],
                         'is_active': (fresh or source)['is_active'], 'groups': [c for c in CATEGORIES if ready[c]] if cached else source['groups'], 'counts': counts,
                         'ready_dhuafa': ready['dhuafa'] if cached else None, 'ready_yatim': ready['yatim_dhuafa'] if cached else None,
                         'local_source_folder': folder, 'mapping_status': entry['status'] if entry else 'unlinked',
                         'folder_exists': bool(folder and os.path.isdir(self.folder_path(folder))),
                         'template': self.templates({**source, '_year': year}, folder),
                         'suggested_folder': folder if folder and os.path.isdir(self.folder_path(folder)) else self.readable_folder(source, entry),
                         'candidate_folder': CANDIDATES.get((fresh or source)['name']) if not folder else None,
                         'data_status': 'snapshot' if cached else 'catalog_only',
                         'identity_review': bool(entry and entry.get('name') != (fresh or source)['name']),
                         'latest_missing': bool(catalog is not None and fresh is None)})
        ids = {s['external_source_id'] for s in rows}
        for key, entry in mapping.items():
            if int(key) not in ids:
                rows.append({'external_source_id': int(key), 'name': entry['name'], 'groups': [], 'counts': {},
                             'local_source_folder': entry.get('local_source_folder'), 'mapping_status': entry['status'],
                             'data_status': 'absent', 'latest_missing': True, 'is_active': False,
                             'template': {'complete': False, 'missing': [], 'category_mismatch': []}})
        verified = bool(cached and cached.get('integrity_verified') and state.get('connection') == 'CONNECTED'
                        and state.get('verified', {}).get(year) == cached['snapshot']['snapshot_revision'])
        snapshot_info = None if not cached else {'synced_at': cached['synced_at'], 'snapshot_revision': cached['snapshot']['snapshot_revision'],
                                                'coupon_revision': cached['snapshot']['coupon_revision'], 'stale': not verified,
                                                'complete': True, 'verified_current': verified}
        current = [s for s in rows if s['data_status'] != 'absent']
        summary = {'total_sources': len(current), 'printable': data['summary']['total_printable'] if cached else None,
                   'dhuafa': sum(s['ready_dhuafa'] for s in current) if cached else None,
                   'yatim': sum(s['ready_yatim'] for s in current) if cached else None,
                   'linked': sum(s['mapping_status'] == 'linked' for s in current),
                   'unlinked': sum(s['mapping_status'] != 'linked' for s in current),
                   'templates_complete': sum(s['template']['complete'] for s in current),
                   'templates_incomplete': sum(not s['template']['complete'] for s in current)}
        return {'configured': True, 'connection': state.get('connection', 'UNCHECKED'), 'message': state.get('message', 'Koneksi belum diperiksa'),
                'base_url': base, 'year': year, 'sources': rows, 'snapshot': snapshot_info,
                'catalog_revision': catalog['snapshot_revision'] if catalog else None, 'summary': summary, 'local_folders': self.folders(),
                'cached_periods': sorted(cached_periods, key=lambda p: p['tahun_program'], reverse=True),
                'changes': cached.get('changes') if cached else None,
                'last_rejected_snapshot': state.get('rejections', {}).get(year)}

    def folders(self):
        result = []
        if os.path.isdir(self.source_root()):
            for name in os.listdir(self.source_root()):
                try:
                    if os.path.isdir(self.folder_path(name)) and not os.path.islink(self.folder_path(name)):
                        result.append(name)
                except ValueError:
                    pass
        return sorted(result, key=str.casefold)

    def map_source(self, year, source_id, action, folder=None, confirm=False):
        with self.lock, self.source_lock:
            catalog = self.catalog(year)
            source = next((s for s in catalog['sources'] if s['external_source_id'] == source_id), None)
            need(source is not None, 'Source ID tidak tersedia pada periode terpilih.')
            need(action in ('link', 'create', 'defer'), 'Aksi mapping tidak valid.')
            mappings = self.mappings()
            old = mappings['entries'].get(str(source_id))
            if action == 'create':
                need(confirm is True, 'Konfirmasi pembuatan folder Source diperlukan.')
                if old and old.get('status') == 'linked' and old.get('local_source_folder') in self.folders():
                    raise IntegrationError('FOLDER_EXISTS', 'Folder Source sudah tersedia; gunakan Kelola Template.', 409)
                folder = self.readable_folder(source, old)
            if action != 'defer':
                target = self.folder_path(folder)
                real_root, real_target = os.path.realpath(self.source_root()), os.path.realpath(target)
                need(os.path.commonpath([real_root, real_target]) == real_root and not os.path.islink(target), 'Folder keluar dari direktori Sources.')
                if any(k != str(source_id) and e.get('status') == 'linked' and e.get('local_source_folder', '').casefold() == folder.casefold()
                       for k, e in mappings['entries'].items()):
                    raise IntegrationError('MAPPING_CONFLICT', 'Folder sudah terhubung ke Source ID berbeda.', 409)
                if action == 'link':
                    other_scopes = os.path.join(self.root(), 'Program', 'Integration', 'EMasjid')
                    if os.path.isdir(other_scopes):
                        for scope in os.listdir(other_scopes):
                            path = os.path.join(other_scopes, scope, 'mappings.json')
                            if scope != self.scope() and os.path.isfile(path):
                                with open(path, encoding='utf-8') as stream:
                                    shared = any(e.get('local_source_folder', '').casefold() == folder.casefold() for e in json.load(stream).get('entries', {}).values() if e.get('local_source_folder'))
                                need(not shared or confirm is True, 'Folder terhubung ke instance lain; review dan konfirmasi lintas environment diperlukan.')
                    need(folder in self.folders(), 'Folder existing tidak ditemukan.')
                    if any(other != folder and os.path.realpath(self.folder_path(other)) == real_target for other in self.folders()):
                        raise IntegrationError('MAPPING_CONFLICT', 'Alias direktori mengarah ke folder yang sama.', 409)
                else:
                    need(not os.path.lexists(target) and not any(f.casefold() == folder.casefold() for f in self.folders()), 'Folder sudah tersedia; gunakan Hubungkan.')
            if old and old['status'] == 'linked' and (action == 'defer' or old.get('local_source_folder') != folder) and confirm is not True:
                raise IntegrationError('MAPPING_CONFIRMATION', 'Konfirmasi perubahan mapping existing diperlukan. Aset tidak akan dipindahkan.', 409)
            created = False
            try:
                if action == 'create':
                    os.makedirs(self.source_root(), exist_ok=True)
                    os.mkdir(target); created = True  # Empty folder only: no guessed template, metadata or TXT.
                    groups = [CATEGORIES[g] for g in source['groups']]
                    need(bool(groups), 'Belum ada kategori desain untuk Source ini.')
                    kinds = self.kinds(groups, 'separate')
                    for kind in kinds:
                        os.mkdir(os.path.join(target, kind))
                    metadata = {'name': source['name'], 'groups': groups, 'tag_mode': 'separate', 'active_types': kinds,
                                'templates': {}, 'integration_designs': {self.scope(): {'groups': groups, 'tag_mode': 'separate', 'active_types': kinds}}}
                    with open(os.path.join(target, 'source.json'), 'x', encoding='utf-8') as stream:
                        json.dump(metadata, stream, ensure_ascii=False, indent=2)
                mappings['entries'][str(source_id)] = {'name': source['name'], 'status': 'deferred' if action == 'defer' else 'linked',
                                                       'local_source_folder': None if action == 'defer' else folder}
                result = self.inventory(year, mappings_override=mappings)
                self.write_json('mappings.json', mappings)
            except Exception:
                if created:
                    metadata_path = os.path.join(target, 'source.json')
                    if os.path.isfile(metadata_path):
                        os.unlink(metadata_path)
                    for name in os.listdir(target):
                        os.rmdir(os.path.join(target, name))
                    os.rmdir(target)
                raise
            return result


def register_emasjid(app, **callbacks):
    integration = EmasjidIntegration(**callbacks)
    app.extensions['emasjid'] = integration

    def year():
        raw = request.args.get('year') if request.method == 'GET' else (request.get_json(silent=True) or {}).get('year')
        if isinstance(raw, str) and re.fullmatch('[0-9]{4}', raw):
            raw = int(raw)
        if not integer(raw, 1901) or raw > 2155:
            raise IntegrationError('INVALID_YEAR', 'Pilih tahun program yang valid.', 400)
        return raw

    def guarded(fn):
        def run(*args, **kwargs):
            try:
                return jsonify(fn(*args, **kwargs))
            except IntegrationError as error:
                try:
                    if fn.__name__ not in ('mapping',) or error.code in ('INVALID_TOKEN', 'UNREACHABLE', 'TIMEOUT', 'REMOTE_ERROR', 'INVALID_JSON'):
                        integration.mark(connection=error.code, message=str(error), verified={})
                except IntegrationError:
                    pass
                return jsonify(error=str(error), code=error.code), error.status
            except (OSError, ValueError, TypeError, KeyError):
                try:
                    integration.mark(connection='SYNC_FAILED', message='Operasi integrasi gagal; snapshot terakhir dipertahankan.', verified={})
                except IntegrationError:
                    pass
                return jsonify(error='Operasi integrasi gagal. Periksa konfigurasi dan akses file; snapshot terakhir dipertahankan.', code='SYNC_FAILED'), 409
        run.__name__ = 'emasjid_' + fn.__name__
        return run

    @app.get('/api/emasjid/status')
    @guarded
    def status():
        return integration.inventory(year() if request.args.get('year') else None)

    @app.route('/api/emasjid/environment', methods=['GET', 'POST'])
    def environment():
        selected = request.cookies.get('emasjid_environment', 'local')
        if request.method == 'POST':
            selected = (request.get_json(silent=True) or {}).get('environment')
            if selected not in ('local', 'production'):
                return jsonify(error='Environment tidak valid.'), 400
        response = jsonify(environment=selected)
        if request.method == 'POST':
            response.set_cookie('emasjid_environment', selected, httponly=True, samesite='Strict')
        return response

    @app.post('/api/emasjid/create_folders')
    @guarded
    def create_folders():
        payload = request.get_json(silent=True) or {}
        ids = payload.get('external_source_ids')
        need(payload.get('confirm_create') is True, 'Konfirmasi pembuatan folder diperlukan.')
        need(isinstance(ids, list) and 0 < len(ids) <= 200 and all(integer(i, 1) for i in ids) and len(set(ids)) == len(ids), 'Pilih Source ID yang valid.')
        selected_year = year()
        known = {s['external_source_id'] for s in integration.catalog(selected_year)['sources']}
        need(set(ids).issubset(known), 'Source tidak tersedia pada periode ini.')
        results = []
        for sid in ids:
            try:
                integration.map_source(selected_year, sid, 'create', confirm=True)
                results.append({'external_source_id': sid, 'status': 'CREATED'})
            except (IntegrationError, OSError, ValueError) as error:
                results.append({'external_source_id': sid, 'status': 'FAILED', 'message': str(error)})
        return {'status': 'SUCCESS' if all(r['status'] == 'CREATED' for r in results) else 'PARTIAL' if any(r['status'] == 'CREATED' for r in results) else 'FAILED',
                'results': results, 'inventory': integration.inventory(selected_year)}

    @app.post('/api/emasjid/test_connection')
    @guarded
    def test_connection():
        return {'connection': 'CONNECTED', 'periods': integration.periods()}

    @app.get('/api/emasjid/periods')
    @guarded
    def periods():
        return {'periods': integration.periods()}

    @app.get('/api/emasjid/sources')
    @guarded
    def sources():
        selected = year()
        integration.catalog(selected)
        return integration.inventory(selected)

    @app.post('/api/emasjid/sync')
    @guarded
    def sync():
        return integration.sync(year())

    @app.post('/api/emasjid/mapping')
    @guarded
    def mapping():
        payload = request.get_json(silent=True)
        need(isinstance(payload, dict) and integer(payload.get('external_source_id'), 1), 'Source ID tidak valid.')
        return integration.map_source(year(), payload['external_source_id'], payload.get('action'),
                                      payload.get('local_source_folder'), payload.get('confirm_change', False))

    @app.get('/api/emasjid/template_context')
    @guarded
    def template_context():
        raw = request.args.get('external_source_id', '')
        need(raw.isdigit(), 'Source ID tidak valid.')
        return integration.template_context({'year': year(), 'external_source_id': int(raw)}, allow_catalog=request.args.get('design') == '1')

    @app.post('/api/emasjid/mapping_bulk')
    @guarded
    def mapping_bulk():
        payload = request.get_json(silent=True) or {}
        return integration.bulk_map(year(), payload.get('mappings'), payload.get('confirm_change'))

    return integration
