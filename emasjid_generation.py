"""E-Masjid PNG planning/provenance; uses the existing shared rendering job."""
import copy
import datetime as dt
import json
import os
import secrets
import shutil
import tempfile
import time
from flask import jsonify, request
from emasjid_integration import IntegrationError, integer, validate_catalog
from participant_data import digest


class EmasjidGeneration:
    TOKEN_TTL = 600

    def __init__(self, app, adapter, host):
        self.adapter, self.integration, self.host = adapter, adapter.integration, host
        self.tokens, self.clock = {}, time.time
        @app.post('/api/emasjid/output_inventory')
        def output_inventory():
            data = request.get_json(silent=True) or {}
            acquired = self.host['generate_lock'].acquire(blocking=False)
            if not acquired:
                return jsonify(status='FAILED', code='BUSY', error='Publikasi berjalan; periksa inventory setelah selesai.'), 409
            try:
                return jsonify(self.inventory(data))
            except IntegrationError as error:
                return jsonify(status='FAILED', code=error.code, error=str(error)), error.status
            except (OSError, ValueError, TypeError, KeyError):
                return jsonify(status='FAILED', code='INVENTORY_ERROR', error='Inventory output tidak dapat diverifikasi.'), 409
            finally:
                self.host['generate_lock'].release()

    @staticmethod
    def require(condition, code, message):
        if not condition:
            raise IntegrationError(code, message, 409)

    def fresh(self, year):
        cached = self.integration.cached(year)
        self.require(cached and cached.get('integrity_verified'), 'SNAPSHOT_MISSING', 'Snapshot valid diperlukan; tidak ada fallback ke TXT.')
        try:
            live = validate_catalog(self.integration.fetch('snapshot?tahun_program=' + str(year)), year, snapshot=True)
            stored = cached['snapshot']
            fields = ('period', 'snapshot_revision', 'coupon_revision', 'sources', 'summary', 'complete')
            self.require(digest({k: live[k] for k in fields}) == digest({k: stored[k] for k in fields}),
                         'SYNC_REQUIRED', 'Data resmi berubah. Sinkronisasi lalu ulangi preflight; token lama tidak berlaku.')
        except IntegrationError as error:
            self.tokens.clear()
            self.integration.mark(connection=error.code, message=str(error), verified={})
            raise
        return copy.deepcopy(stored)

    def directory(self, folder, kind, scope, year):
        source = self.host['folder_path'](folder)
        target = os.path.abspath(os.path.join(source, kind, 'OutputEMasjid', scope, str(year)))
        self.require(self.host['contained'](target, source) and self.host['contained'](target, self.host['root']()), 'UNSAFE_OUTPUT', 'Namespace output keluar dari Source.')
        current = target
        while os.path.normcase(current) != os.path.normcase(source):
            self.require(not os.path.islink(current), 'UNSAFE_OUTPUT', 'Output mengarah melalui symlink.')
            current = os.path.dirname(current)
        return target

    def tree(self, folder):
        if not os.path.lexists(folder):
            return None
        self.require(os.path.isdir(folder) and not os.path.islink(folder), 'UNSAFE_OUTPUT', 'Target output bukan direktori aman.')
        result = {}
        for root, dirs, files in os.walk(folder):
            self.require(all(not os.path.islink(os.path.join(root, d)) and self.host['contained'](os.path.join(root, d), folder) for d in dirs),
                         'UNSAFE_OUTPUT', 'Direktori output memiliki tautan tidak aman.')
            for name in sorted(files):
                path = os.path.join(root, name)
                self.require(not os.path.islink(path) and self.host['contained'](path, folder), 'UNSAFE_OUTPUT', 'Output memiliki tautan tidak aman.')
                key = os.path.relpath(path, folder).replace('\\', '/')
                result[key] = self.host['fingerprint'](path)
        return result

    def manifest(self, folder, identity):
        path = os.path.join(folder, '.generate_manifest.json')
        if not os.path.isfile(path):
            return None
        try:
            with open(path, encoding='utf-8') as stream:
                value = json.load(stream)
            valid = isinstance(value, dict) and value.get('version') == 2 and value.get('data_origin') == 'emasjid' and value.get('instance_identity') == identity['instance_identity'] and value.get('tahun_program') == identity['tahun_program'] and isinstance(value.get('files'), dict) and isinstance(value.get('history'), list) and all(isinstance(v, dict) for v in value['files'].values())
            self.require(valid, 'INVALID_MANIFEST', 'Manifest namespace tidak valid; review diperlukan. Output lama dipertahankan.')
            return value
        except (OSError, ValueError, TypeError):
            raise IntegrationError('INVALID_MANIFEST', 'Manifest tidak dapat dibaca; review diperlukan. Output lama dipertahankan.', 409) from None

    def plan(self, data, validate_manifests=True):
        year, ids = data.get('year'), data.get('external_source_ids')
        outputs = data.get('outputs')
        self.require(integer(year, 1901) and year <= 2155, 'INVALID_YEAR', 'Pilih periode yang valid.')
        self.require(isinstance(ids, list) and ids and all(integer(i, 1) for i in ids) and len(ids) == len(set(ids)), 'INVALID_SOURCE', 'Pilih Source ID yang valid tanpa duplikasi.')
        self.require(isinstance(outputs, list) and outputs and all(o in ('kupon', 'tag') for o in outputs) and len(set(outputs)) == len(outputs), 'INVALID_OUTPUT', 'Pilih Kupon dan/atau Name Tag PNG.')
        self.require(type(data.get('overwrite', False)) is bool, 'INVALID_OVERWRITE', 'Keputusan overwrite tidak valid.')
        snapshot = self.fresh(year)
        foundation = self.adapter.readiness('emasjid', year, ids)
        dataset = copy.deepcopy(self.adapter.emasjid(year, ids))
        self.require(dataset['snapshot_revision'] == snapshot['snapshot_revision'] == foundation['snapshot_revision'], 'PLAN_CHANGED', 'Snapshot berubah selama preflight.')
        candidates = [c for c in foundation['candidates'] if ('kupon' if c['type'].startswith('Kupon') else 'tag') in outputs]
        records = {r['participation_id']: r for r in dataset['records']}
        scope = self.integration.scope()
        jobs, folders, collisions = [], {}, list(foundation.get('blockers', []))
        font = self.host['font']()
        seen, tags = set(), set()
        for c in candidates:
            record, kind = records[c['participation_id']], c['type']
            target_dir = self.directory(c['local_source_folder'], kind, scope, year)
            filename = c['filename']
            self.require(os.path.basename(filename) == filename and filename not in ('.', '..'), 'UNSAFE_OUTPUT', 'Filename tidak aman.')
            key = (target_dir.casefold(), filename.casefold())
            if key in seen:
                collisions.append({'code': 'FILENAME_COLLISION', 'external_source_id': record['external_source_id'], 'message': 'Filename berbenturan setelah sanitasi Windows.'})
            seen.add(key)
            if kind.startswith('Tag'):
                tag_key = record['participation_id']
                self.require(tag_key not in tags, 'DUPLICATE_TAG', 'Peserta mempunyai lebih dari satu Tag aktif.')
                tags.add(tag_key)
            template = self.host['resolve_template'](c['local_source_folder'], kind, record['gender'].lower())
            self.require(template and not template.get('blocked_reason'), 'MISSING_TEMPLATE', 'Template Source tidak tersedia.')
            settings = copy.deepcopy(self.host['effective_settings'](c['local_source_folder']))
            self.require(self.host['fingerprint'](template['path']) == c['template_fingerprint'], 'PLAN_CHANGED', 'Template berubah selama preflight.')
            signature = self.adapter.host['generation_signature']({**record, 'type': kind}, settings[kind], c['template_sha256'], font['version']['sha256'])
            self.require(signature == c['generation_signature'], 'PLAN_CHANGED', 'Font/settings berubah selama preflight.')
            if target_dir not in folders:
                folders[target_dir] = self.tree(target_dir)
            target = os.path.join(target_dir, filename)
            # Case-insensitive collision is enforced even on QA systems with case-sensitive filesystems.
            existing = [n for n in (folders[target_dir] or {}) if '/' not in n and n.casefold() == filename.casefold()]
            self.require(not existing or existing == [filename], 'FILENAME_COLLISION', 'Kapitalisasi output existing berbeda; review diperlukan.')
            jobs.append({**record, 'source': c['local_source_folder'], 'type': kind, 'gender': record['gender'].lower(),
                         'template': template['path'], 'template_snapshot': c['template_fingerprint'],
                         'effective_settings': settings, 'signature': signature, 'target': target, 'filename': filename,
                         'snapshot': self.host['file_snapshot'](target), 'font_snapshot': font,
                         'status': 'PENDING', 'reason': 'Siap diproses.'})
        if dataset['records'] and not jobs:
            collisions.append({'code': 'NO_APPLICABLE_TYPES', 'message': 'Tidak ada jenis output aktif yang sesuai pilihan.'})
        identity = {k: dataset[k] for k in ('data_origin', 'instance_identity', 'tahun_program', 'snapshot_revision', 'coupon_revision')}
        if validate_manifests:
            for folder in folders:
                self.manifest(folder, identity)
        signature_jobs = copy.deepcopy(jobs)
        for job in signature_jobs:
            for kind, config in job['effective_settings'].items():
                for key, fields in config.items():
                    if key in ('universal', 'l', 'p'):
                        config[key] = self.adapter.host['signature_render_settings']({'mode':'universal','universal':fields}, 'l', kind)
            if not self.adapter.host['active_render_settings'](job['effective_settings'][job['type']], job['gender']).get('source_enabled'):
                job.pop('source_name', None)
        basis = {'identity': identity, 'sources': sorted(ids), 'outputs': sorted(outputs), 'overwrite': data.get('overwrite', False),
                 'foundation': foundation['foundation_signature'], 'font': font, 'jobs': signature_jobs, 'folders': folders, 'blockers': collisions}
        inputs = {**basis, 'jobs': [{k: v for k, v in job.items() if k != 'snapshot'} for job in signature_jobs]}
        inputs.pop('folders')
        return {'input_digest': digest(inputs), 'identity': identity, 'scope': scope, 'year': year, 'source_ids': sorted(ids), 'outputs': sorted(outputs),
                'overwrite': data.get('overwrite', False), 'jobs': jobs, 'folders': folders, 'blockers': collisions,
                'foundation': foundation, 'digest': digest(basis)}

    def result(self, plan, started, phase='PREFLIGHT', error=None, code=None):
        jobs, blockers = plan['jobs'], plan['blockers']
        done = [j for j in jobs if j['status'] == 'SUCCESS']
        failed = sum(j['status'] == 'FAILED' for j in jobs)
        empty = not jobs and not plan['foundation']['summary']['participants'] and all(b['code'] == 'EMPTY_DATA' for b in blockers)
        status = ('PARTIAL' if failed else 'SUCCESS') if done else 'FAILED' if error or blockers or failed else 'EMPTY' if not jobs else 'READY'
        if empty and not error:
            status = 'EMPTY'
        summary = {'records_valid': plan['foundation']['summary']['participants'], 'render_jobs': len(jobs),
                   'pending_items': sum(j['status'] == 'PENDING' for j in jobs), 'generated_records': len(done), 'generated_files': len(done),
                   'failed_items': failed, 'skipped_items': sum(j['status'] == 'SKIPPED' for j in jobs),
                   'new_files': sum(j['snapshot'] is None for j in done), 'updated_files': sum(j['snapshot'] is not None for j in done),
                   'filename_collisions': sum(b['code'] == 'FILENAME_COLLISION' for b in blockers),
                   'sources_selected': len(plan['source_ids']), 'sources_ready': sum(s['data_ready'] for s in plan['foundation']['per_source']),
                   'unmapped_sources': sum(b['code'] == 'UNMAPPED_SOURCE' for b in blockers),
                   'incomplete_templates': sum(b['code'] == 'INCOMPLETE_TEMPLATE' for b in blockers),
                   'template_review_sources': sum(b.get('details', {}).get('requires_review', False) for b in blockers),
                   'existing_outputs': sum(j['snapshot'] is not None for j in jobs),
                   'duration_seconds': round(time.perf_counter() - started, 3)}
        generation = []
        for folder in sorted({j['source'] for j in jobs}):
            for kind in sorted({j['type'] for j in jobs if j['source'] == folder}):
                selected = [j for j in jobs if j['source'] == folder and j['type'] == kind]
                generation.append({'source': folder, 'source_name': selected[0].get('source_name', folder), 'type': kind, 'items': [{k: j.get(k) for k in ('participation_id', 'external_source_id', 'number', 'name', 'gender', 'category', 'target', 'status', 'reason', 'rendering')} for j in selected]})
        return {'data_mode': 'emasjid', **plan['identity'], 'phase': phase, 'status': status,
                'message': error or ('Pilihan belum siap; tidak ada subset diproses.' if blockers else 'Preflight siap.' if phase == 'PREFLIGHT' else 'Batch PNG dan manifest berhasil dipublikasikan.'),
                'summary': summary, 'blockers': blockers, 'validation': [], 'generation': generation,
                'collisions': [b for b in blockers if b['code'] == 'FILENAME_COLLISION'], 'files': [j['target'] for j in done],
                'requires_overwrite': any(j['snapshot'] is not None for j in jobs),
                'overwrite_targets': [j['target'] for j in jobs if j['snapshot'] is not None],
                'output_folders': sorted(plan['folders']), 'manifest_status': 'PUBLISHED' if done and not failed else 'NOT_PUBLISHED',
                **({'code': code} if code else {})}

    def issue(self, plan):
        now = self.clock()
        self.tokens = {k: v for k, v in self.tokens.items() if v['expires'] > now and not v['used']}
        token = secrets.token_urlsafe(32)
        self.tokens[token] = {'digest': plan['digest'], 'expires': now + self.TOKEN_TTL, 'used': False}
        return token

    def consume(self, token, plan):
        state = self.tokens.get(token) if isinstance(token, str) else None
        self.require(state and not state['used'] and state['expires'] > self.clock(), 'CONFIRMATION_REQUIRED', 'Token tidak valid/kedaluwarsa/terpakai. Jalankan preflight baru.')
        state['used'] = True
        self.require(secrets.compare_digest(state['digest'], plan['digest']), 'PLAN_CHANGED', 'Rencana berubah; jalankan preflight dan konfirmasi ulang.')

    def publish(self, plan, data):
        self.host['progress']('Persiapan rendering', advance=1, total_work=len(plan['jobs']) + 3, files_done=0, files_total=len(plan['jobs']))
        # Staging and backups stay on the same volume as outputs. Never touch Manual Output.
        stage = tempfile.mkdtemp(prefix='.emasjid-stage-', dir=self.host['root']())
        self.require(self.host['contained'](stage, self.host['root']()), 'UNSAFE_OUTPUT', 'Staging keluar workspace.')
        installed, backups, keep = [], [], False
        try:
            staged = {}
            for index, folder in enumerate(plan['folders']):
                destination = os.path.join(stage, 'output-' + str(index))
                if os.path.isdir(folder):
                    shutil.copytree(folder, destination)
                else:
                    os.mkdir(destination)
                staged[folder] = destination
            timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
            manifests = {}
            for folder, target in staged.items():
                previous = self.manifest(target, plan['identity'])
                manifests[folder] = previous or {'version': 2, **plan['identity'], 'files': {}, 'history': []}
            for index, job in enumerate(plan['jobs']):
                self.host['progress']('Generate PNG Kupon' if job['type'].startswith('Kupon') else 'Generate PNG Name Tag', source=job.get('source_name', job['source']), output_type=job['type'])
                target_dir = os.path.dirname(job['target'])
                staged_job = copy.deepcopy(job)
                staged_job['target'] = os.path.join(staged[target_dir], job['filename'])
                staged_job['snapshot'] = self.host['file_snapshot'](staged_job['target'])
                image = self.host['render_job'](staged_job)
                image.close()
                job['rendering'] = staged_job['rendering']
                sha = self.host['fingerprint'](staged_job['target'])['sha256']
                self.host['progress']('Verifikasi hasil PNG', advance=1, files_done=index + 1, files_total=len(plan['jobs']))
                manifest = manifests[target_dir]
                previous = manifest['files'].get(job['filename'])
                if previous:
                    manifest['history'].append(copy.deepcopy(previous))
                manifest.update(plan['identity'])
                manifest['files'][job['filename']] = {
                    'manifest_version': 2, **plan['identity'], 'external_source_id': job['external_source_id'],
                    'local_source_folder': job['source'], 'participation_id': job['participation_id'],
                    'number': job['number'], 'name': job['name'], 'gender': job['gender'].upper(), 'category': job['category'],
                    'type': job['type'], 'template_fingerprint': job['template_snapshot'], 'font_fingerprint': job['font_snapshot'],
                    'rendering_settings_signature': digest(self.adapter.host['signature_render_settings'](job['effective_settings'][job['type']], job['gender'], job['type'])),
                    'rendering_settings': self.adapter.host['signature_render_settings'](job['effective_settings'][job['type']], job['gender'], job['type']),
                    'generation_signature': job['signature'], 'filename': job['filename'], 'output_checksum': sha,
                    'generated_at': timestamp, 'status': 'SUCCESS'}
            for folder, manifest in manifests.items():
                with open(os.path.join(staged[folder], '.generate_manifest.json'), 'w', encoding='utf-8') as stream:
                    json.dump(manifest, stream, ensure_ascii=False, indent=2)
                    stream.flush(); os.fsync(stream.fileno())
            self.host['progress']('Verifikasi hasil dan manifest')
            fresh = self.plan(data)
            self.require(fresh['digest'] == plan['digest'], 'PLAN_CHANGED', 'Data/template/settings/output berubah selama rendering. Batch staging tidak dipublikasikan.')
            self.host['progress']('Publikasi output dan manifest', advance=1)
            for index, (folder, target) in enumerate(staged.items()):
                self.require(self.tree(folder) == plan['folders'][folder], 'OUTPUT_CHANGED', 'Output berubah sebelum publikasi.')
                os.makedirs(os.path.dirname(folder), exist_ok=True)
                if os.path.exists(folder):
                    backup = os.path.join(stage, 'backup-' + str(index))
                    os.replace(folder, backup); backups.append((backup, folder))
                os.replace(target, folder); installed.append(folder)
            verified = self.plan(data)
            self.require(verified['input_digest'] == plan['input_digest'], 'PLAN_CHANGED', 'Identitas/data/rendering berubah selama publikasi; rollback diperlukan.')
            for job in plan['jobs']:
                job.update(status='SUCCESS', reason='PNG dan manifest dipublikasikan.')
        except Exception:
            for folder in reversed(installed):
                try:
                    self.require(self.host['contained'](folder, self.host['root']()), 'UNSAFE_OUTPUT', 'Rollback keluar workspace.')
                    shutil.rmtree(folder)
                except Exception:
                    keep = True
            for backup, folder in reversed(backups):
                try:
                    os.replace(backup, folder)
                except OSError:
                    keep = True
            if keep:
                raise IntegrationError('ROLLBACK_INCOMPLETE', 'Publikasi gagal; review backup pemulihan: ' + stage, 500)
            raise
        finally:
            if not keep:
                shutil.rmtree(stage, ignore_errors=True)

    def handle(self, data):
        started, plan = time.perf_counter(), None
        if not self.host['generate_lock'].acquire(blocking=False):
            return jsonify(status='FAILED', code='BUSY', error='Generate lain sedang berjalan.'), 409
        try:
            self.host['progress']('Validasi data dan template')
            with self.host['source_lock'], self.host['settings_lock']:
                self.require(data.get('mode') in (None, 'preflight', 'generate'), 'INVALID_MODE', 'Mode Generate tidak valid.')
                plan = self.plan(data)
                if data.get('mode') == 'preflight':
                    result = self.result(plan, started)
                    if not plan['blockers'] and plan['jobs']:
                        result['confirmation_token'] = self.issue(plan)
                        result['token_ttl_seconds'] = self.TOKEN_TTL
                    return jsonify(result)
                self.require(not plan['blockers'], 'PREFLIGHT_BLOCKED', 'Pilihan belum siap; tidak ada subset diproses.')
                self.consume(data.get('confirmation_token'), plan)
                self.require(not any(j['snapshot'] is not None for j in plan['jobs']) or plan['overwrite'], 'OVERWRITE_REQUIRED', 'Konfirmasi overwrite diperlukan melalui preflight baru.')
                if plan['jobs']:
                    self.publish(plan, data)
                return jsonify(self.result(plan, started, 'GENERATE'))
        except Exception as error:
            code = error.code if isinstance(error, IntegrationError) else 'GENERATION_FAILED'
            message = str(error) if isinstance(error, IntegrationError) else 'Rendering/publikasi gagal. Batch tidak dipublikasikan; output valid sebelumnya dipertahankan.'
            if plan:
                for job in plan['jobs']:
                    job.update(status='FAILED', reason=message)
                return jsonify(self.result(plan, started, 'GENERATE', message, code)), error.status if isinstance(error, IntegrationError) else 422
            return jsonify(status='FAILED', code=code, error=message, message=message, data_mode='emasjid'), error.status if isinstance(error, IntegrationError) else 409
        finally:
            self.host['generate_lock'].release()

    def inventory(self, data):
        year = data.get('year')
        self.require(integer(year, 1901) and year <= 2155, 'INVALID_YEAR', 'Pilih periode yang valid.')
        verification_error = None
        try:
            self.fresh(year)
            self.integration.catalog(year)
        except IntegrationError as error:
            verification_error = error.code
        selection = data.get('external_source_ids')
        self.require(selection is None or isinstance(selection, list) and bool(selection), 'INVALID_SOURCE', 'Pilih Source atau gunakan inventory seluruh Source.')
        dataset = self.adapter.emasjid(year, selection)
        selected_folders = {s['local_source_folder'] for s in dataset['sources']}
        expected = {}
        for record in dataset['records']:
            folder = record['local_source_folder']
            if not folder:
                continue
            profile = self.integration.design_profile(folder)
            for kind in profile['active_types']:
                if record['group'] not in self.adapter.host['types'][kind]['groups']:
                    continue
                template = self.host['resolve_template'](folder, kind, record['gender'].lower())
                if not template:
                    continue
                config = self.host['effective_settings'](folder)[kind]
                signature = self.adapter.host['generation_signature']({**record, 'type': kind}, config, self.host['fingerprint'](template['path'])['sha256'], self.host['font']()['version']['sha256'])
                filename = self.adapter.host['participant_filename'](record['number'], record['name'])
                path = os.path.join(self.directory(folder, kind, self.integration.scope(), year), filename)
                source = next(s for s in dataset['sources'] if s['external_source_id'] == record['external_source_id'])
                fields = {k: record[k] for k in ('external_source_id', 'local_source_folder', 'participation_id', 'number', 'name', 'gender', 'category')}
                expected[path] = {'participation_id': record['participation_id'], 'signature': signature, 'fields': fields,
                                  'reviewed': not source.get('identity_review') and not source['template'].get('requires_review')}
        rows, found = [], set()
        # Include retained old mappings/design types: removed or moved participants must become stale.
        for folder in self.integration.folders():
            for kind in self.adapter.host['types']:
                output = self.directory(folder, kind, self.integration.scope(), year)
                try:
                    manifest = self.manifest(output, {'instance_identity': dataset['instance_identity'], 'tahun_program': year})
                except IntegrationError:
                    manifest = None
                tree = self.tree(output) or {}
                for filename, version in tree.items():
                    if not filename.lower().endswith('.png'):
                        continue
                    path = os.path.join(output, filename)
                    found.add(path)
                    wanted = expected.get(path)
                    saved = manifest.get('files', {}).get(filename) if manifest else None
                    if selection is not None and not wanted:
                        if saved and saved.get('external_source_id') not in selection or not saved and folder not in selected_folders:
                            continue
                    current = bool(wanted and wanted['reviewed'] and saved and all(saved.get(k) == v for k, v in wanted['fields'].items()) and not dataset['stale'] and saved.get('status') == 'SUCCESS' and saved.get('participation_id') == wanted['participation_id'] and saved.get('generation_signature') == wanted['signature'] and saved.get('output_checksum') == version['sha256'])
                    rows.append({'filename': filename, 'path': path, 'participation_id': saved.get('participation_id') if saved else None,
                                 'status': 'CURRENT' if current else 'STALE' if saved else 'UNVERIFIED'})
        rows += [{'path': path, 'participation_id': item['participation_id'], 'status': 'MISSING'} for path, item in expected.items() if path not in found]
        return {'data_mode': 'emasjid', 'year': year, 'stale_snapshot': dataset['stale'], 'files': rows,
                'summary': {status: sum(r['status'] == status for r in rows) for status in ('CURRENT', 'STALE', 'UNVERIFIED', 'MISSING')},
                'export_enabled': True, 'export_requires_preflight': True, 'verification_error': verification_error, 'printing_ready': not dataset['stale'] and bool(rows) and all(r['status'] == 'CURRENT' for r in rows)}
