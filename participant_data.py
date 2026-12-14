"""Unified participant/provenance adapter; E-Masjid data-report PDF remains unsupported."""
import hashlib
import json
import os

from emasjid_integration import CATEGORIES, IntegrationError, integer


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def compare_snapshots(previous, current):
    if previous and previous['period']['tahun_program'] != current['period']['tahun_program']:
        raise IntegrationError('PERIOD_MISMATCH', 'Perubahan tidak dapat dibandingkan lintas periode.', 409)
    def flatten(snapshot):
        return {p['participation_id']: {**p, 'external_source_id': s['external_source_id']}
                for s in snapshot['sources'] for p in s['participants']} if snapshot else {}
    before, after = flatten(previous), flatten(current)
    old_sources = {s['external_source_id']: s['name'] for s in previous['sources']} if previous else {}
    new_sources = {s['external_source_id']: s['name'] for s in current['sources']}
    added = [after[key] for key in sorted(after.keys() - before.keys())]
    removed = [before[key] for key in sorted(before.keys() - after.keys())]
    changed = []
    fields = ('name', 'gender', 'number', 'category', 'external_source_id')
    counts = {field + '_changed': 0 for field in fields}
    for key in sorted(before.keys() & after.keys()):
        differences = {field: {'before': before[key][field], 'after': after[key][field]}
                       for field in fields if before[key][field] != after[key][field]}
        if differences:
            changed.append({'participation_id': key, 'name': after[key]['name'], 'fields': differences})
            for field in differences:
                counts[field + '_changed'] += 1
    renamed = [{'external_source_id': key, 'before': old_sources[key], 'after': new_sources[key]}
               for key in sorted(old_sources.keys() & new_sources.keys()) if old_sources[key] != new_sources[key]]
    eligibility_fields = ('total_active_numbered', 'eligible_unnumbered', 'unverified', 'over_age', 'needs_age_verification', 'issued_not_active')
    eligibility = {key: {'before': previous['summary'][key], 'after': current['summary'][key]}
                   for key in eligibility_fields if previous and previous['summary'][key] != current['summary'][key]}
    revision_changed = bool(previous and previous['snapshot_revision'] != current['snapshot_revision'])
    return {'initial_snapshot': previous is None, 'previous_revision': previous['snapshot_revision'] if previous else None,
            'current_revision': current['snapshot_revision'], 'revision_changed': revision_changed,
            'counts': {'added': len(added), 'removed': len(removed), 'changed_participants': len(changed), **counts,
                       'source_renamed': len(renamed), 'active_membership_changed': len(added) + len(removed)},
            'added': added, 'removed': removed, 'changed': changed, 'source_renamed': renamed,
            'sources_added': sorted(new_sources.keys() - old_sources.keys()), 'sources_removed': sorted(old_sources.keys() - new_sources.keys()),
            'eligibility_summary_changes': eligibility,
            'eligibility_note': 'API hanya menyediakan peserta aktif bernomor. Keluar dari snapshot menunjukkan perubahan keanggotaan aktif; alasan eligibility per peserta tidak diberikan API.',
            'requires_review': bool(removed or changed or renamed or eligibility),
            'requires_regenerate': bool(previous is None or revision_changed or added or removed or changed or renamed)}


def provenance_signature(record, kind, settings, template_sha, font_sha):
    """Separate E-Masjid signature namespace; never attest Manual manifests as API output."""
    return digest({**({'rendered_source_name': record.get('source_name')} if settings.get('source_enabled') else {}), 'signature_schema': 'emasjid-v1-foundation',
                   **{key: record.get(key) for key in ('data_origin', 'instance_identity', 'tahun_program', 'snapshot_revision',
                       'coupon_revision', 'external_source_id', 'local_source_folder', 'participation_id', 'number', 'name', 'gender', 'category')},
                   'gender': record.get('gender', '').upper(),
                   'type': kind, 'template': template_sha, 'settings': settings, 'font': font_sha,
                   'renderer': 'left2-center3-v1'})


class ParticipantAdapter:
    def __init__(self, host, integration):
        self.host, self.integration = host, integration

    def manual_file(self, path):
        version = self.host['template_fingerprint'](path)
        records, report = self.host['read_data_file'](path)
        if version != self.host['template_fingerprint'](path):
            raise IntegrationError('MANUAL_DATA_CHANGED', 'TXT berubah saat dibaca; periksa ulang data.', 409)
        return records, report, version

    def read_manual(self, path):
        records, report, _ = self.manual_file(path)
        return records, report  # Original parser tuple/report contract, unchanged.

    def read_excel(self, path):
        return self.host['read_excel_records'](path)

    def manual(self, sources=None):
        root, names = self.host['root'](), self.host['get_source_names']()
        if sources is not None:
            if not isinstance(sources, list) or any(s not in names for s in sources):
                raise IntegrationError('INVALID_SOURCE', 'Pilih Source Manual yang tersedia.', 400)
            names = list(dict.fromkeys(sources))
        identity = 'manual:' + hashlib.sha256(os.path.normcase(os.path.realpath(root)).encode()).hexdigest()[:24]
        records, validation, issues, descriptions = [], [], [], []
        for name in names:
            profile = self.host['source_profile'](name)
            descriptions.append({'source': name, 'local_source_folder': name, 'external_source_id': None,
                                 'groups': profile['groups'], 'active_types': profile['active_types']})
            for group in profile['groups']:
                if not any(group in self.host['types'].get(kind, {}).get('groups', ()) for kind in profile['active_types']):
                    continue
                path = os.path.join(self.host['source_root'](), name, 'data_' + group.lower() + '.txt')
                try:
                    rows, report, version = self.manual_file(path)
                    validation.append({'source': name, 'group': group, 'report': report})
                    category = next(key for key, value in CATEGORIES.items() if value == group)
                    for (number, person, gender), line in zip(rows, report['record_lines']):
                        records.append({**self.record('manual', identity, None, None, None, None, name, None,
                            number, person, gender.upper(), category,
                            {'origin': 'manual', 'file': os.path.relpath(path, root), 'line': line, 'sha256': version['sha256']}), 'source_name': self.host['source_display_name'](name)})
                except (OSError, ValueError, IntegrationError):
                    issues.append({'source': name, 'group': group, 'data_file': path, 'reason': 'TXT tidak tersedia, berubah, atau tidak dapat dibaca.'})
        return {'data_origin': 'manual', 'instance_identity': identity, 'tahun_program': None,
                'snapshot_revision': None, 'coupon_revision': None, 'records': records, 'sources': descriptions,
                'complete': not issues, 'stale': False, 'synced_at': None, 'validation': validation, 'issues': issues, 'changes': None}

    @staticmethod
    def record(origin, identity, year, revision, coupon_revision, source_id, folder, participant_id, number, name, gender, category, provenance):
        provenance = {**provenance, 'data_origin': origin, 'instance_identity': identity, 'tahun_program': year,
                      'snapshot_revision': revision, 'coupon_revision': coupon_revision, 'external_source_id': source_id,
                      'local_source_folder': folder, 'participation_id': participant_id, 'number': number,
                      'name': name, 'gender': gender, 'category': category}
        return {'data_origin': origin, 'instance_identity': identity, 'tahun_program': year, 'snapshot_revision': revision,
                'coupon_revision': coupon_revision, 'external_source_id': source_id, 'local_source_folder': folder,
                'participation_id': participant_id, 'number': number, 'name': name, 'gender': gender, 'category': category,
                'group': CATEGORIES[category], 'source': folder, 'renderer_record': [number, name, gender.lower()], 'provenance': provenance}

    def emasjid(self, year, source_ids=None):
        if not integer(year, 1901) or year > 2155:
            raise IntegrationError('INVALID_YEAR', 'Pilih periode E-Masjid yang valid.', 400)
        cached = self.integration.cached(year)
        if cached is None:
            raise IntegrationError('SNAPSHOT_MISSING', 'Snapshot periode ini belum tersedia; tidak ada fallback ke TXT/tahun lain.', 409)
        snapshot = cached['snapshot']; inventory = self.integration.inventory(year)
        known = {s['external_source_id'] for s in snapshot['sources']}
        if source_ids is not None and (not isinstance(source_ids, list) or any(not integer(i, 1) or i not in known for i in source_ids)):
            raise IntegrationError('INVALID_SOURCE', 'Source ID tidak tersedia pada snapshot periode ini.', 400)
        selected = known if source_ids is None else set(source_ids)
        mapping = self.integration.mappings()['entries']
        identity = 'emasjid:' + self.integration.scope()
        records, descriptions = [], []
        for source in snapshot['sources']:
            if source['external_source_id'] not in selected:
                continue
            binding = mapping.get(str(source['external_source_id']), {})
            folder = binding.get('local_source_folder') if binding.get('status') == 'linked' else None
            descriptions.append({'source': source['name'], 'local_source_folder': folder,
                'external_source_id': source['external_source_id'], 'groups': [CATEGORIES[c] for c in source['groups']],
                'identity_review': next(row.get('identity_review', False) for row in inventory['sources'] if row['external_source_id'] == source['external_source_id']),
                'template': next(row['template'] for row in inventory['sources'] if row['external_source_id'] == source['external_source_id'])})
            for p in source['participants']:
                records.append({**self.record('emasjid', identity, year, snapshot['snapshot_revision'], snapshot['coupon_revision'],
                    source['external_source_id'], folder, p['participation_id'], p['number'], p['name'], p['gender'], p['category'],
                    {'origin': 'emasjid', 'instance_identity': identity, 'tahun_program': year,
                     'snapshot_revision': snapshot['snapshot_revision'], 'external_source_id': source['external_source_id'],
                     'participation_id': p['participation_id']}), 'source_name': source['name']})
        return {'data_origin': 'emasjid', 'instance_identity': identity, 'instance_verification': 'configured-base-url-scope; API v1 tidak memiliki server instance UUID',
                'tahun_program': year, 'snapshot_revision': snapshot['snapshot_revision'], 'coupon_revision': snapshot['coupon_revision'],
                'records': records, 'sources': descriptions, 'complete': True, 'stale': inventory['snapshot']['stale'],
                'synced_at': cached['synced_at'], 'validation': [], 'issues': [], 'changes': cached.get('changes'),
                'connection': inventory['connection'], 'last_rejected_snapshot': inventory.get('last_rejected_snapshot')}

    def dataset(self, mode, year=None, sources=None):
        if mode == 'manual':
            if year is not None:
                raise IntegrationError('MODE_MISMATCH', 'Mode Manual tidak memakai periode E-Masjid.', 400)
            return self.manual(sources)
        if mode == 'emasjid':
            return self.emasjid(year, sources)
        raise IntegrationError('INVALID_MODE', 'Pilih mode Manual atau E-Masjid secara eksplisit.', 400)

    def statistics(self, mode, year=None):
        data = self.dataset(mode, year)
        records = data['records']; totals, rows = [], []
        zero = {'l': 0, 'p': 0, 'total': 0}
        for source in data['sources']:
            selected = [r for r in records if (r['external_source_id'] == source['external_source_id'] if mode == 'emasjid'
                                              else r['local_source_folder'] == source['local_source_folder'])]
            counts = {}
            for group in source['groups']:
                rs = [r for r in selected if r['group'] == group]
                counts[group] = {'l': sum(r['gender'] == 'L' for r in rs), 'p': sum(r['gender'] == 'P' for r in rs), 'total': len(rs)}
                totals.append({'source': source['source'], 'external_source_id': source['external_source_id'], 'group': group, **counts[group]})
            kinds = source['active_types'] if mode == 'manual' else ['Peserta resmi']
            for kind in kinds:
                groups = self.host['types'].get(kind, {}).get('groups', ()) if mode == 'manual' else source['groups']
                if not groups:
                    if mode == 'manual':
                        continue
                breakdown = {group: counts.get(group, dict(zero)) for group in groups}
                rows.append({'source': source['source'], 'type': kind, 'external_source_id': source['external_source_id'], 'groups': breakdown,
                             **{key: sum(c[key] for c in breakdown.values()) for key in zero}})
        summary = {'l': sum(r['gender'] == 'L' for r in records), 'p': sum(r['gender'] == 'P' for r in records), 'total': len(records),
                   'total_sources': len(data['sources']), 'dhuafa': sum(r['category'] == 'dhuafa' for r in records),
                   'yatim': sum(r['category'] == 'yatim_dhuafa' for r in records),
                   'unmapped_sources': sum(not s['local_source_folder'] for s in data['sources']) if mode == 'emasjid' else 0,
                   'incomplete_templates': sum(not s['template']['complete'] for s in data['sources']) if mode == 'emasjid' else 0}
        return {key: data[key] for key in ('data_origin', 'instance_identity', 'tahun_program', 'snapshot_revision', 'coupon_revision',
                    'complete', 'stale', 'synced_at', 'changes', 'validation', 'issues')} | {
                    'summary': summary, 'stats': rows, 'group_totals': totals,
                    'connection': data.get('connection'), 'last_rejected_snapshot': data.get('last_rejected_snapshot')}

    def readiness(self, mode, year=None, source_ids=None, kinds=None):
        if mode == 'emasjid':
            if not integer(year, 1901) or year > 2155:
                raise IntegrationError('INVALID_YEAR', 'Pilih periode E-Masjid yang valid.', 400)
            # Readiness checks current authoritative revision, not only an old successful connection.
            try:
                self.integration.catalog(year)
            except IntegrationError as error:
                self.integration.mark(connection=error.code, message=str(error), verified={})
        data = self.dataset(mode, year, source_ids)
        if mode != 'emasjid':
            return {'data_origin': 'manual', 'printing_enabled': True, 'message': 'Gunakan preflight Generate Manual existing.', 'summary': {'participants': len(data['records'])}}
        blockers, candidates, collisions = [], [], []
        if data['stale']:
            blockers.append({'code': 'STALE_SNAPSHOT', 'message': 'Snapshot belum terverifikasi terbaru; sync diperlukan.'})
        if data.get('last_rejected_snapshot'):
            blockers.append({'code': 'REJECTED_SNAPSHOT', 'message': 'Snapshot terbaru ditolak; review konflik/perubahan terlebih dahulu.'})
        if not data['records']:
            blockers.append({'code': 'EMPTY_DATA', 'message': 'Tidak ada peserta aktif bernomor pada pilihan ini.'})
        requested = kinds if kinds is not None else list(self.host['types'])
        if not isinstance(requested, list) or not requested or any(k not in self.host['types'] for k in requested):
            raise IntegrationError('INVALID_TYPE', 'Pilih jenis template yang valid.', 400)
        font = self.host['generation_font_snapshot']()
        for source in data['sources']:
            sid, folder = source['external_source_id'], source['local_source_folder']
            selected = [r for r in data['records'] if r['external_source_id'] == sid]
            if not selected:
                continue
            if not folder or not os.path.isdir(self.host['folder_path'](folder)):
                blockers.append({'code': 'UNMAPPED_SOURCE', 'external_source_id': sid, 'message': 'Source belum memiliki folder lokal yang tersedia.'})
                continue
            if source.get('identity_review'):
                blockers.append({'code': 'SOURCE_IDENTITY_REVIEW', 'external_source_id': sid, 'message': 'Identitas/nama Source berubah; review mapping diperlukan.'})
            profile = self.integration.design_profile(folder)
            profile['active_types'] = source['template'].get('required_types', profile['active_types'])
            if not source['template']['complete']:
                blockers.append({'code': 'INCOMPLETE_TEMPLATE', 'external_source_id': sid,
                                 'message': 'Template/kategori perlu review.', 'details': source['template']})
            config = self.host['effective_settings'](folder)
            for kind in requested:
                if kind not in profile['active_types']:
                    continue
                applicable = [r for r in selected if r['group'] in self.host['types'][kind]['groups']]
                for record in applicable:
                    template = self.host['resolve_template'](folder, kind, record['gender'].lower())
                    if not template or template.get('blocked_reason'):
                        continue
                    try:
                        version = self.host['template_fingerprint'](template['path'])
                        settings = config[kind]
                        self.host['validate_rendering_settings'](kind, settings)
                        signature = self.host['generation_signature']({**record, 'type': kind, 'source': folder,
                                      'gender': record['gender'].lower()}, settings, version['sha256'], font['version']['sha256'])
                        filename = self.host['participant_filename'](record['number'], record['name'])
                        if os.path.basename(filename) != filename or any(c in filename for c in ('/', '\\')):
                            raise ValueError('Unsafe filename')
                        candidates.append({'participation_id': record['participation_id'], 'external_source_id': sid,
                            'local_source_folder': folder, 'type': kind, 'filename': filename, 'generation_signature': signature,
                            'template_sha256': version['sha256'], 'template_fingerprint': version,
                            'font_sha256': font['version']['sha256'],
                            'rendering_settings': self.host['signature_render_settings'](settings, record['gender'].lower(), kind),
                            'provenance': record['provenance']})
                    except (OSError, ValueError, KeyError):
                        blockers.append({'code': 'INVALID_RENDER_INPUT', 'external_source_id': sid, 'type': kind,
                                         'participation_id': record['participation_id'], 'message': 'Template/settings/filename tidak siap.'})
        seen = {}
        for candidate in candidates:
            key = (candidate['local_source_folder'].casefold(), candidate['type'], candidate['filename'].casefold())
            if key in seen:
                collisions.append({'filename': candidate['filename'], 'type': candidate['type'],
                                   'participation_ids': [seen[key], candidate['participation_id']]})
            seen[key] = candidate['participation_id']
        if collisions:
            blockers.append({'code': 'FILENAME_COLLISION', 'message': 'Filename peserta berbenturan.', 'collisions': collisions})
        if not candidates and not blockers:
            blockers.append({'code': 'NO_APPLICABLE_TYPES', 'message': 'Jenis terpilih tidak sesuai profil template atau kategori peserta.'})
        per_source = []
        for source in data['sources']:
            sid = source['external_source_id']
            count = sum(r['external_source_id'] == sid for r in data['records'])
            issues = [b for b in blockers if b.get('external_source_id') in (None, sid)]
            per_source.append({'external_source_id': sid, 'participants': count,
                               'data_ready': bool(count and not issues and source['template']['complete']),
                               'blockers': issues, 'status': 'NO_PRINT_DEMAND' if not count else 'BLOCKED' if issues else 'READY_FOUNDATION'})
        context = {k: data[k] for k in ('data_origin', 'instance_identity', 'tahun_program', 'snapshot_revision', 'coupon_revision', 'stale', 'complete')}
        context['instance_verification'] = data['instance_verification']
        return {**context, 'printing_enabled': False, 'readiness_only': True, 'data_ready': not blockers,
                'status': 'READY_FOUNDATION' if not blockers else 'BLOCKED', 'per_source': per_source, 'blockers': blockers, 'candidates': candidates,
                'summary': {'participants': len(data['records']), 'sources': len(data['sources']), 'candidate_files': len(candidates), 'collisions': len(collisions)},
                'foundation_signature': digest([context, candidates]),
                'message': 'Pemeriksaan kesiapan data saja. Generate/Export E-Masjid memerlukan preflight khusus terbaru.'}


def register_participant_routes(app, adapter):
    from flask import jsonify, request

    def payload():
        data = request.get_json(silent=True) if request.method == 'POST' else request.args.to_dict()
        if not isinstance(data, dict):
            raise IntegrationError('INVALID_REQUEST', 'Payload adapter tidak valid.', 400)
        mode = data.get('data_mode')
        year = data.get('year')
        if isinstance(year, str) and year.isascii() and year.isdigit():
            year = int(year)
        return data, mode, year

    def guarded(fn):
        def invoke():
            try:
                return jsonify(fn())
            except IntegrationError as error:
                return jsonify(code=error.code, error=str(error)), error.status
            except (OSError, ValueError, TypeError, KeyError):
                return jsonify(code='ADAPTER_ERROR', error='Data adapter tidak dapat dibaca; tidak ada fallback otomatis.'), 409
        invoke.__name__ = 'participant_' + fn.__name__
        return invoke

    @app.get('/api/participants/data')
    @guarded
    def data():
        _, mode, year = payload()
        return adapter.dataset(mode, year)

    @app.post('/api/participants/preflight')
    @guarded
    def preflight():
        data, mode, year = payload()
        return adapter.readiness(mode, year, data.get('external_source_ids') if mode == 'emasjid' else data.get('sources'), data.get('types'))

    @app.before_request
    def block_api_printing():
        if request.endpoint in ('generate_coupons', 'generate_pdf', 'export_endpoint'):
            data = request.get_json(silent=True)
            if isinstance(data, dict) and data.get('data_mode', 'manual') != 'manual' and not (request.endpoint in ('generate_coupons', 'export_endpoint') and data.get('data_mode') == 'emasjid'):
                return jsonify(status='FAILED', code='API_PRINTING_DISABLED',
                               error='PDF laporan data E-Masjid belum terintegrasi. Gunakan preflight untuk Generate/Export; Manual tetap tersedia.'), 409
