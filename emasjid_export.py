"""E-Masjid export plans reuse V2.9 artifact staging/PDF and V3.5 confirmation."""
import copy
import datetime as dt
import json
import logging
import math
import os
import re
import shutil
import tempfile
import time
import urllib.parse
from flask import jsonify, request
from PIL import Image
from emasjid_integration import IntegrationError, integer
from emasjid_generation import EmasjidGeneration
from participant_data import digest, provenance_signature


class EmasjidExport:
    TOKEN_TTL = EmasjidGeneration.TOKEN_TTL
    require = staticmethod(EmasjidGeneration.require)
    issue = EmasjidGeneration.issue
    consume = EmasjidGeneration.consume

    def __init__(self, app, generation, host):
        self.generation, self.adapter, self.integration = generation, generation.adapter, generation.integration
        self.host, self.tokens, self.clock = host, {}, time.time
        @app.get('/api/emasjid/export_pdf/<category>')
        def download_emasjid_pdf(category):
            return self.download(category)

    def target(self, year):
        root = self.host['root']()
        path = os.path.abspath(os.path.join(self.host['export_root'](), 'EMasjid', self.integration.scope(), str(year)))
        self.require(self.generation.host['contained'](path, root), 'UNSAFE_OUTPUT', 'Direktori export keluar workspace.')
        current = path
        while os.path.normcase(current) != os.path.normcase(os.path.abspath(root)):
            self.require(not os.path.islink(current), 'UNSAFE_OUTPUT', 'Export melalui tautan tidak aman.')
            current = os.path.dirname(current)
        return path

    def record(self, job, identity, manifest, manifest_error):
        path, filename = job['target'], job['filename']
        saved = manifest.get('files', {}).get(filename) if manifest else None
        result = {k: job[k] for k in ('external_source_id', 'participation_id', 'number', 'name', 'gender', 'group', 'type', 'source')}
        result.update(category='Kupon' if job['type'].startswith('Kupon') else 'Tag', path=path, filename=filename,
                      status='AVAILABLE', reason='', verification='manifest-v2', sha256=None,
                      generation_manifest=os.path.join(os.path.dirname(path), '.generate_manifest.json'))
        def fail(status, reason):
            result.update(status=status, reason=reason)
            return result
        if not os.path.isfile(path):
            return fail('FILE_MISSING' if saved else 'NOT_GENERATED', 'Generate/Regenerate PNG peserta diperlukan.')
        if manifest_error:
            return fail('MANIFEST_INVALID', manifest_error)
        if not manifest:
            return fail('MANIFEST_MISSING', 'Manifest Generate v2 tidak tersedia.')
        if not saved:
            return fail('MANIFEST_ENTRY_MISSING', 'PNG tidak memiliki provenance Generate v2.')
        try:
            with Image.open(path) as image:
                self.require(image.format == 'PNG', 'CORRUPT', 'File bukan PNG.')
                result['dimensions'] = list(image.size)
                image.verify()
            with Image.open(path) as image:
                image.load()
        except (OSError, ValueError, IntegrationError):
            return fail('CORRUPT', 'PNG rusak/tidak dapat dibaca.')
        version = self.generation.host['fingerprint'](path)
        result['sha256'] = version['sha256']
        result['output_fingerprint'] = version
        if saved.get('output_checksum') != result['sha256']:
            return fail('CHECKSUM_CHANGED', 'Byte PNG tidak sesuai checksum Generate.')
        fields = {**{k: v for k, v in identity.items() if k not in ('snapshot_revision', 'coupon_revision')}, 'external_source_id': job['external_source_id'], 'participation_id': job['participation_id'],
                  'local_source_folder': job['source'], 'number': job['number'], 'name': job['name'],
                  'gender': job['gender'].upper(), 'category': job['category'], 'type': job['type'], 'filename': filename}
        changed = [key for key, value in fields.items() if saved.get(key) != value]
        if changed:
            return fail('DATA_CHANGED', 'Provenance berbeda: ' + ', '.join(changed))
        if saved.get('status') != 'SUCCESS' or saved.get('manifest_version') != 2:
            return fail('GENERATION_STATUS_INVALID', 'Generate belum berstatus SUCCESS/v2.')
        if saved.get('template_fingerprint', {}).get('sha256') != job['template_snapshot']['sha256']:
            return fail('TEMPLATE_CHANGED', 'Template berubah; Regenerate diperlukan.')
        if saved.get('font_fingerprint', {}).get('version', {}).get('sha256') != job['font_snapshot']['version']['sha256']:
            return fail('FONT_CHANGED', 'Font berubah; Regenerate diperlukan.')
        config = self.adapter.host['signature_render_settings'](job['effective_settings'][job['type']], job['gender'], job['type'])
        if saved.get('rendering_settings_signature') != digest(config):
            previous_settings = saved.get('rendering_settings')
            changed_settings = (sorted(k for k in set(previous_settings) | set(config) if previous_settings.get(k) != config.get(k))
                                if isinstance(previous_settings, dict) else [])
            detail = ': ' + ', '.join(changed_settings) if changed_settings else ' (koordinat, ukuran/font, warna, fitting atau pengaturan teks)'
            return fail('SETTINGS_CHANGED', 'Pengaturan render ' + job['type'] + ' berubah' + detail + '; Regenerate jenis ini diperlukan.')
        previous_revision, previous_coupon = saved.get('snapshot_revision'), saved.get('coupon_revision')
        if not isinstance(previous_revision, str) or not re.fullmatch('[0-9a-f]{64}', previous_revision) or not integer(previous_coupon):
            return fail('PROVENANCE_CHANGED', 'Identitas revision Generate tidak valid.')
        original_record = {**job, 'snapshot_revision': previous_revision, 'coupon_revision': previous_coupon}
        original_signature = self.adapter.host['generation_signature'](original_record, job['effective_settings'][job['type']], job['template_snapshot']['sha256'], job['font_snapshot']['version']['sha256'])
        if saved.get('generation_signature') != original_signature:
            if job['type'].startswith('Tag'):
                borderless_signature = provenance_signature(original_record, job['type'], {**config, 'tag_border_renderer': 'none-v1'}, job['template_snapshot']['sha256'], job['font_snapshot']['version']['sha256'])
                if saved.get('generation_signature') == borderless_signature:
                    return fail('RENDERER_CHANGED', 'Anchor nomor ' + job['type'] + ' berubah menjadi center-X bounding box. Regenerate TAG ini diperlukan; Kupon tidak terdampak.')
                # Diagnose the exact old renderer signature only; never accept it for export.
                old_tag_signature = provenance_signature(original_record, job['type'], config, job['template_snapshot']['sha256'], job['font_snapshot']['version']['sha256'])
                if saved.get('generation_signature') == old_tag_signature:
                    return fail('RENDERER_CHANGED', 'Renderer ' + job['type'] + ' berubah: border nama/nomor dihapus. Regenerate TAG ini diperlukan; Kupon tidak terdampak perubahan renderer ini.')
            return fail('PROVENANCE_CHANGED', 'Signature provenance ' + job['type'] + ' tidak cocok walaupun identitas, template, font dan digest settings lolos. Kemungkinan versi renderer/skema signature atau metadata provenance berbeda; penyebab belum terverifikasi. Output tetap diblokir, bukan otomatis dianggap akibat perubahan TAG.')
        if previous_revision != identity['snapshot_revision'] or previous_coupon != identity['coupon_revision']:
            result['verification'] = 'manifest-v2-compatible-record'
        result.update(generation_signature=original_signature, current_generation_signature=job['signature'],
                      generation_snapshot_revision=previous_revision, generation_coupon_revision=previous_coupon)
        return result

    def plan(self, data):
        outputs = data.get('outputs')
        self.require(isinstance(outputs, list) and outputs and all(isinstance(o, str) and o in self.host['outputs'] for o in outputs) and len(outputs) == len(set(outputs)), 'INVALID_OUTPUT', 'Pilih hasil export yang valid.')
        self.require(type(data.get('overwrite', False)) is bool, 'INVALID_OVERWRITE', 'Keputusan overwrite tidak valid.')
        families = sorted({'kupon' if self.host['outputs'][o][0] == 'Kupon' else 'tag' for o in outputs})
        try:
            generation = self.generation.plan({'year': data.get('year'), 'external_source_ids': data.get('external_source_ids'), 'outputs': families, 'overwrite': False}, validate_manifests=False)
        except IntegrationError:
            self.tokens.clear()
            raise
        identity, jobs = generation['identity'], generation['jobs']
        manifests, references, errors = {}, {}, {}
        self.host['progress']('Validasi manifest')
        for folder in generation['folders']:
            manifest_path = os.path.join(folder, '.generate_manifest.json')
            try:
                manifests[folder] = self.generation.manifest(folder, identity)
            except IntegrationError as error:
                manifests[folder] = None; errors[folder] = str(error)
            references[manifest_path] = self.generation.host['fingerprint'](manifest_path) if os.path.isfile(manifest_path) else None
        records = []
        self.host['progress']('Verifikasi PNG', files_done=0, files_total=len(jobs))
        for index, job in enumerate(jobs):
            self.host['progress']('Verifikasi PNG', source=job.get('source_name', job['source']), output_type=job['type'])
            records.append(self.record(job, identity, manifests[os.path.dirname(job['target'])], errors.get(os.path.dirname(job['target']))))
            self.host['progress']('Verifikasi PNG', files_done=index + 1, files_total=len(jobs))
        records.sort(key=self.host['sort_key'])
        issues = [{'source': '#' + str(b.get('external_source_id', 'global')), 'status': b['code'], 'reason': b['message']} for b in generation['blockers']]
        issues += [{'source': r['source'], 'group': r['group'], 'status': r['status'], 'reason': r['reason'], 'participation_id': r['participation_id'], 'number': r['number']} for r in records if r['status'] != 'AVAILABLE']
        collisions = []
        for category in ('Kupon', 'Tag'):
            by_filename, by_identity, by_number = {}, {}, {}
            for record in (r for r in records if r['category'] == category):
                for store, key in ((by_filename, record['filename'].casefold()), (by_identity, record['participation_id']), (by_number, int(record['number']))):
                    store.setdefault(key, []).append(record)
            for store in (by_filename, by_identity, by_number):
                for key, group in store.items():
                    if len(group) > 1:
                        collisions.append({'category': category, 'filename': str(key), 'records': group})
        # Scan namespace sidecars only to report excluded history and conflicting current identity claims.
        excluded = []
        wanted = {r['path'] for r in records}
        current_ids = {r['participation_id'] for r in records}
        selected_ids = set(generation['source_ids'])
        selected_folders = {j['source'] for j in jobs}
        for folder in self.integration.folders():
            for kind in self.adapter.host['types']:
                category = 'Kupon' if kind.startswith('Kupon') else 'Tag'
                if ('kupon' if category == 'Kupon' else 'tag') not in families:
                    continue
                directory = self.generation.directory(folder, kind, generation['scope'], generation['year'])
                try:
                    manifest = self.generation.manifest(directory, identity)
                except IntegrationError:
                    manifest = None
                for filename in self.generation.tree(directory) or {}:
                    if not filename.lower().endswith('.png'):
                        continue
                    path = os.path.join(directory, filename)
                    if path in wanted:
                        continue
                    saved = manifest.get('files', {}).get(filename) if manifest else None
                    if saved and saved.get('external_source_id') not in selected_ids or not saved and folder not in selected_folders:
                        continue
                    profile = self.integration.design_profile(folder)
                    status = 'UNVERIFIED' if not saved else 'INACTIVE_TYPE' if kind not in profile['active_types'] else 'NOT_ELIGIBLE' if saved.get('participation_id') not in current_ids else 'OLD_OUTPUT'
                    excluded.append({'source': folder, 'type': kind, 'path': path, 'status': status})
                    if saved:
                        expected = next((r for r in records if r['participation_id'] == saved.get('participation_id') and r['category'] == category), None)
                        if expected and saved.get('generation_signature') == expected.get('generation_signature'):
                            collisions.append({'category': category, 'filename': filename, 'records': [expected, {'source': folder, 'group': expected['group'], 'type': kind, 'number': saved.get('number'), 'name': saved.get('name'), 'path': path}]})
        if collisions:
            issues.append({'source': 'global', 'status': 'INTEGRITY_COLLISION', 'reason': 'Konflik filename/nomor/Participation ID; tidak ada deduplikasi otomatis.'})
        target = self.target(generation['year'])
        existing = self.generation.tree(target)
        participants = generation['foundation']['summary']['participants']
        complete = not issues and all(r['status'] == 'AVAILABLE' for r in records)
        empty = participants == 0 and all(i['status'] == 'EMPTY_DATA' for i in issues)
        status = 'EMPTY' if empty else 'READY' if complete and records else 'BLOCKED'
        artifacts = []
        for key in sorted(outputs):
            category, relative = self.host['outputs'][key]
            selected = [r for r in records if r['category'] == category and r['status'] == 'AVAILABLE']
            artifacts.append({'key': key, 'category': category, 'relative': relative, 'target': os.path.join(target, relative),
                              'count': len(selected), 'pages': math.ceil(len(selected) / (9 if category == 'Kupon' else 6)) if key.endswith('_pdf') else 0,
                              'status': 'READY' if status == 'READY' else 'EMPTY' if empty else 'BLOCKED'})
        missing = sum(r['status'] in ('FILE_MISSING', 'NOT_GENERATED') for r in records)
        summary = {'sources': len(generation['source_ids']), 'participants': participants,
                   'kupon_available': sum(r['category'] == 'Kupon' and r['status'] == 'AVAILABLE' for r in records),
                   'tag_available': sum(r['category'] == 'Tag' and r['status'] == 'AVAILABLE' for r in records),
                   'missing': missing, 'stale': sum(r['status'] not in ('AVAILABLE', 'FILE_MISSING', 'NOT_GENERATED') for r in records),
                   'skipped': len(excluded), 'collisions': len(collisions), 'legacy_unverified': 0,
                   'compatible_records': sum(r['verification'] == 'manifest-v2-compatible-record' for r in records),
                   'copied': 0, 'kupon_pages': 0, 'tag_pages': 0, 'duration_seconds': 0}
        input_digest = digest({'operation': 'emasjid-export-v1', 'generation_inputs': generation['input_digest'],
                               'outputs': sorted(outputs), 'records': records, 'generation_manifests': references, 'issues': issues, 'collisions': collisions, 'excluded': excluded})
        return {'identity': identity, 'scope': generation['scope'], 'year': generation['year'], 'source_ids': generation['source_ids'],
                'source_labels': {j['source']: j.get('source_name', j['source']) for j in jobs},
                'outputs': sorted(outputs), 'overwrite': data.get('overwrite', False), 'phase': 'PREFLIGHT', 'status': status, 'complete': complete,
                'records': records, 'issues': issues, 'excluded_outputs': excluded, 'collisions': collisions, 'artifacts': artifacts,
                'summary': summary, 'output_folder': target, 'missing_numbers': {}, 'requires_overwrite': existing is not None,
                'existing': existing, 'references': references, 'input_digest': input_digest,
                'digest': digest([input_digest, existing, data.get('overwrite', False)])}

    def response(self, plan, started, code=None, error=None):
        result = {k: copy.deepcopy(plan[k]) for k in ('phase', 'status', 'complete', 'records', 'issues', 'excluded_outputs', 'collisions', 'artifacts', 'summary', 'output_folder', 'missing_numbers', 'requires_overwrite')}
        result.update(data_mode='emasjid', **plan['identity'], source_ids=plan['source_ids'], manifest_status=plan.get('manifest_status', 'NOT_PUBLISHED'))
        result['source_labels'] = plan.get('source_labels', {})
        result['summary']['duration_seconds'] = round(time.perf_counter() - started, 3)
        if error:
            result.update(status='FAILED', code=code, error=error)
        return result

    def placements(self, records, category):
        layout = self.host['layout'](category)
        page, columns, rows, margin, gutter, width, height = (layout[k] for k in ('page', 'columns', 'rows', 'margin', 'gutter', 'width', 'height'))
        result = []
        mm = 72 / 25.4
        for index, record in enumerate(records):
            slot = index % (columns * rows)
            col, row = slot % columns, slot // columns
            iw, ih = record['dimensions'];scale = min(width / iw, height / ih)
            w, h = iw * scale, ih * scale
            x = margin + col * (width + gutter) + (width - w) / 2
            y = page[1] - margin - row * (height + gutter) - height + (height - h) / 2
            result.append({'participation_id': record['participation_id'], 'number': record['number'], 'page': index // (columns * rows) + 1,
                           'slot': slot + 1, 'row': row + 1, 'column': col + 1,
                           'x_mm': x / mm, 'y_mm': y / mm, 'width_mm': w / mm, 'height_mm': h / mm})
        return result

    def publish(self, plan, data):
        work = sum(a['count'] for a in plan['artifacts'])
        self.host['progress']('Validasi manifest dan verifikasi PNG selesai', advance=1, total_work=work + 3)
        root = self.host['root']()
        stage = tempfile.mkdtemp(prefix='.emasjid-export-', dir=root)
        self.require(self.generation.host['contained'](stage, root), 'UNSAFE_OUTPUT', 'Staging keluar workspace.')
        package, backup = os.path.join(stage, 'package'), os.path.join(stage, 'backup')
        os.mkdir(package)
        installed, moved, keep = False, False, False
        phase = 'penyusunan manifest dan artefak staging'
        try:
            manifest = {'version': 1, 'schema': 'emasjid-export-v1', **plan['identity'], 'source_ids': plan['source_ids'], 'outputs': plan['outputs'],
                        'input_digest': plan['input_digest'], 'exported_at': dt.datetime.now(dt.timezone.utc).isoformat(), 'status': 'SUCCESS',
                        'request': {k: data.get(k) for k in ('year', 'external_source_ids', 'outputs', 'overwrite')}, 'artifacts': [], 'records': [],
                        'generation_manifests': [{'path': os.path.relpath(path, root), 'fingerprint': version} for path, version in plan['references'].items()]}
            for record in plan['records']:
                manifest['records'].append({k: record[k] for k in ('external_source_id', 'participation_id', 'number', 'type', 'filename', 'sha256', 'generation_signature', 'current_generation_signature', 'generation_snapshot_revision', 'generation_coupon_revision', 'verification')})
            for artifact in plan['artifacts']:
                records = [r for r in plan['records'] if r['category'] == artifact['category']]
                destination = os.path.join(package, artifact['relative'])
                os.makedirs(os.path.dirname(destination), exist_ok=True)
                feedback_records = [{**r, 'source_name': plan.get('source_labels', {}).get(r['source'], r['source'])} for r in records]
                written_pages = self.host['stage_artifact'](destination, feedback_records, artifact['key'], artifact['category'])
                if artifact['key'].endswith('_pdf'):
                    artifact['pages'] = written_pages
                sha = self.generation.host['fingerprint'](destination)['sha256'] if artifact['key'].endswith('_pdf') else digest([{'filename': r['filename'], 'sha256': self.generation.host['fingerprint'](os.path.join(destination, r['filename']))['sha256']} for r in records])
                manifest['artifacts'].append({'key': artifact['key'], 'path': artifact['relative'], 'sha256': sha,
                    'images': len(records), 'pages': artifact['pages'], 'print_order': [r['participation_id'] for r in records],
                    'placements': self.placements(records, artifact['category']) if artifact['key'].endswith('_pdf') else []})
            manifest_path = os.path.join(package, 'export_manifest.json')
            with open(manifest_path, 'w', encoding='utf-8') as stream:
                json.dump(manifest, stream, ensure_ascii=False, indent=2);stream.flush();os.fsync(stream.fileno())
            phase = 'validasi ulang sebelum publikasi'
            fresh = self.plan(data)
            self.require(fresh['digest'] == plan['digest'] and fresh['status'] == 'READY', 'PLAN_CHANGED', 'Data/provenance/output berubah selama staging; export dibatalkan.')
            self.require(self.generation.tree(plan['output_folder']) == plan['existing'], 'OUTPUT_CHANGED', 'Export existing berubah sebelum publikasi.')
            self.host['progress']('Publikasi hasil', advance=1)
            os.makedirs(os.path.dirname(plan['output_folder']), exist_ok=True)
            if os.path.exists(plan['output_folder']):
                phase = 'pemindahan paket existing ke backup'
                os.replace(plan['output_folder'], backup);moved = True
            phase = 'publikasi direktori paket baru'
            os.replace(package, plan['output_folder']);installed = True
            phase = 'verifikasi setelah publikasi'
            verified = self.plan(data)
            self.require(verified['input_digest'] == plan['input_digest'] and verified['status'] == 'READY', 'PLAN_CHANGED', 'Data berubah selama publikasi; rollback diperlukan.')
            phase = 'pembacaan receipt manifest Export'
            receipt = self.generation.host['fingerprint'](os.path.join(plan['output_folder'], 'export_manifest.json'))['sha256']
            phase = 'penyusunan response publikasi'
            plan.update(phase='EXPORT', status='SUCCESS', manifest_status='PUBLISHED')
            for artifact in plan['artifacts']:
                artifact['status'] = 'PUBLISHED'
                if artifact['key'].endswith('_png'):
                    plan['summary']['copied'] += artifact['count']
                else:
                    category = 'kupon' if artifact['category'] == 'Kupon' else 'tag'
                    plan['summary'][category + '_pages'] = artifact['pages']
                    artifact['download'] = '/api/emasjid/export_pdf/' + category + '?' + urllib.parse.urlencode({'year': plan['year'], 'instance_scope': plan['scope'], 'receipt': receipt})
        except Exception as error:
            logging.getLogger(__name__).exception('Publikasi Export E-Masjid gagal pada tahap %s', phase)
            try:
                if installed:
                    self.require(self.generation.host['contained'](plan['output_folder'], root), 'UNSAFE_OUTPUT', 'Rollback keluar workspace.')
                    shutil.rmtree(plan['output_folder'])
                if moved:
                    os.replace(backup, plan['output_folder'])
            except Exception:
                keep = True
                plan['manifest_status'] = 'UNKNOWN_RECOVERY_REQUIRED'
                logging.getLogger(__name__).exception('Rollback Export E-Masjid belum lengkap')
                raise IntegrationError('ROLLBACK_INCOMPLETE', 'Export gagal; review backup recovery: ' + stage, 500)
            plan['manifest_status'] = 'NOT_PUBLISHED'
            for artifact in plan['artifacts']:
                if artifact['status'] == 'PUBLISHED':
                    artifact['status'] = 'ROLLED_BACK'
            if isinstance(error, IntegrationError):
                raise
            if isinstance(error, OSError):
                locked = isinstance(error, PermissionError) or getattr(error, 'winerror', None) in (32, 33)
                code = 'EXPORT_FILE_LOCKED' if locked else 'EXPORT_IO_FAILED'
                detail = 'Akses ditolak/file mungkin sedang dibuka. Tutup PDF atau folder output yang digunakan aplikasi lain.' if locked else 'Operasi file gagal: ' + (error.strerror or type(error).__name__)
                raise IntegrationError(code, 'Gagal pada tahap ' + phase + ': ' + detail + ' (errno=' + str(error.errno) + ', winerror=' + str(getattr(error, 'winerror', None)) + '). Rollback selesai; hasil sebelumnya dipertahankan.', 500) from error
            raise IntegrationError('EXPORT_FINALIZATION_FAILED', 'Gagal pada tahap ' + phase + ' (' + type(error).__name__ + '). Rollback selesai; periksa traceback backend.', 500) from error
        finally:
            if not keep:
                shutil.rmtree(stage, ignore_errors=True)

    def handle(self, data):
        started, plan, acquired = time.perf_counter(), None, False
        if not self.host['export_lock'].acquire(blocking=False):
            return jsonify(status='FAILED', code='BUSY', error='Export lain sedang berjalan.'), 409
        try:
            acquired = self.generation.host['generate_lock'].acquire(blocking=False)
            self.require(acquired, 'BUSY', 'Generate masih berjalan; Export tidak dijalankan.')
            with self.generation.host['source_lock'], self.generation.host['settings_lock']:
                self.require(data.get('mode', 'preflight') in ('preflight', 'publish'), 'INVALID_MODE', 'Mode Export tidak valid.')
                plan = self.plan(data)
                if data.get('mode', 'preflight') == 'preflight':
                    result = self.response(plan, started)
                    if plan['status'] == 'READY':
                        result['confirmation_token'] = self.issue(plan);result['token_ttl_seconds'] = self.TOKEN_TTL
                    return jsonify(result)
                if plan['status'] == 'EMPTY':
                    return jsonify(self.response(plan, started))
                self.require(plan['status'] == 'READY', 'EXPORT_BLOCKED', 'Pilihan belum lengkap/valid. Tidak ada export parsial otomatis.')
                self.consume(data.get('confirmation_token'), plan)
                self.require(not plan['requires_overwrite'] or plan['overwrite'], 'OVERWRITE_REQUIRED', 'Setujui penggantian seluruh paket instance/periode lalu buat preflight baru.')
                self.publish(plan, data)
                return jsonify(self.response(plan, started))
        except IntegrationError as error:
            if error.code in ('SYNC_REQUIRED', 'INCOMPLETE_SNAPSHOT', 'UNREACHABLE', 'REMOTE_ERROR', 'INVALID_TOKEN', 'TIMEOUT'):
                self.tokens.clear()
            return (jsonify(self.response(plan, started, error.code, str(error))) if plan else jsonify(status='FAILED', code=error.code, error=str(error))), error.status
        except Exception as error:
            logging.getLogger(__name__).exception('Export E-Masjid gagal di luar transaksi publikasi')
            message = 'Validasi/finalisasi Export gagal (' + type(error).__name__ + '); periksa traceback backend. Status publikasi: ' + (plan.get('manifest_status', 'NOT_PUBLISHED') if plan else 'NOT_PUBLISHED') + '.'
            return (jsonify(self.response(plan, started, 'EXPORT_FAILED', message)) if plan else jsonify(status='FAILED', code='EXPORT_FAILED', error=message)), 422
        finally:
            if acquired:
                self.generation.host['generate_lock'].release()
            self.host['export_lock'].release()

    def download(self, category):
        acquired, export_acquired = False, False
        try:
            self.require(category in ('kupon', 'tag'), 'INVALID_OUTPUT', 'PDF tidak dikenal.')
            year = request.args.get('year', '')
            self.require(year.isascii() and year.isdigit() and 1901 <= int(year) <= 2155, 'INVALID_YEAR', 'Periode PDF tidak valid.')
            self.require(request.args.get('instance_scope') == self.integration.scope(), 'INSTANCE_CHANGED', 'Instance berubah; jalankan preflight export baru.')
            export_acquired = self.host['export_lock'].acquire(blocking=False)
            self.require(export_acquired, 'BUSY', 'Export sedang dipublikasikan.')
            acquired = self.generation.host['generate_lock'].acquire(blocking=False)
            self.require(acquired, 'BUSY', 'Generate sedang berjalan.')
            with self.generation.host['source_lock'], self.generation.host['settings_lock']:
                target = self.target(int(year));path = os.path.join(target, 'export_manifest.json')
                self.require(os.path.isfile(path), 'EXPORT_MISSING', 'Paket export belum tersedia.')
                receipt = self.generation.host['fingerprint'](path)['sha256']
                self.require(request.args.get('receipt') == receipt, 'EXPORT_CHANGED', 'Export berubah; periksa konteks terbaru.')
                with open(path, encoding='utf-8') as stream:
                    manifest = json.load(stream)
                self.require(manifest.get('version') == 1 and manifest.get('status') == 'SUCCESS' and manifest.get('data_origin') == 'emasjid' and manifest.get('instance_identity') == 'emasjid:' + self.integration.scope() and manifest.get('tahun_program') == int(year), 'INVALID_MANIFEST', 'Manifest export tidak sesuai konteks.')
                fresh = self.plan(manifest['request'])
                self.require(fresh['status'] == 'READY' and fresh['input_digest'] == manifest['input_digest'], 'EXPORT_STALE', 'Export tidak lagi aktual. Generate/Export ulang melalui preflight.')
                artifact = next((a for a in manifest['artifacts'] if a['key'] == category + '_pdf'), None)
                self.require(artifact is not None, 'EXPORT_MISSING', 'PDF bukan bagian paket export ini.')
                pdf = os.path.join(target, self.host['outputs'][category + '_pdf'][1])
                self.require(os.path.isfile(pdf) and self.generation.host['fingerprint'](pdf)['sha256'] == artifact['sha256'], 'CHECKSUM_CHANGED', 'PDF berubah/tidak tersedia.')
                return self.host['send_file'](pdf, as_attachment=True, download_name=os.path.basename(pdf), max_age=0)
        except IntegrationError as error:
            return jsonify(status='FAILED', code=error.code, error=str(error)), error.status
        except (OSError, ValueError, TypeError, KeyError, StopIteration):
            return jsonify(status='FAILED', code='INVALID_MANIFEST', error='PDF/provenance tidak dapat diverifikasi.'), 409
        finally:
            if acquired:
                self.generation.host['generate_lock'].release()
            if export_acquired:
                self.host['export_lock'].release()
