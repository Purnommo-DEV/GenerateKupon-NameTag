from flask import Flask, request, jsonify, send_file, Response, copy_current_request_context, make_response
from flask_cors import CORS
import os
from PIL import Image, ImageDraw, ImageFont
import pandas as pd
from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
import re
import base64
from io import BytesIO
import logging
import json
import textwrap
import csv
import math
from io import StringIO
import tempfile
import threading
import time
import hashlib
import errno
import shutil
import copy
import queue
from operation_summary import completion_summary

export_progress_context = threading.local()


def export_progress(stage, advance=0, total_work=None, files_done=None, files_total=None, source=None, output_type=None):
    reporter = getattr(export_progress_context, 'reporter', None)
    if reporter:
        try:
            reporter(stage, advance, total_work, files_done, files_total, source, output_type)
        except Exception:
            logging.getLogger(__name__).exception('Pelaporan progress Export gagal pada tahap %s; transaksi Export tetap dilanjutkan.', stage)

app = Flask(__name__)
CORS(app)

# Setup logging
logging.basicConfig(level=logging.DEBUG)
logger = logging.getLogger(__name__)

# Direktori default
DEFAULT_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROGRAM_FOLDER = os.path.join(DEFAULT_BASE_DIR, "Program")
SAMPLE_FOLDER = os.path.join(PROGRAM_FOLDER, "Sample")
SOURCES_FOLDER = os.path.join(PROGRAM_FOLDER, "Sources")
UPLOAD_FOLDER = os.path.join(DEFAULT_BASE_DIR, "uploads")
OUTPUT_FOLDER = os.path.join(DEFAULT_BASE_DIR, "outputs")
SETTINGS_FILE = os.path.join(DEFAULT_BASE_DIR, "settings.json")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(OUTPUT_FOLDER, exist_ok=True)

# Konfigurasi font
FONT_PATH = os.path.join(DEFAULT_BASE_DIR, "SourceSansPro_Bold.ttf")
FALLBACK_FONT_PATH = r"C:\Windows\Fonts\arialbd.ttf"

TEMPLATE_TYPES = {
    'KuponDhuafa': {'category': 'Kupon', 'sample': 'k_dhuafa.png', 'groups': ('Dhuafa',), 'settings': 'flat', 'generate': True},
    'KuponYatim': {'category': 'Kupon', 'sample': 'k_yatim.png', 'groups': ('Yatim',), 'settings': 'flat', 'generate': True},
    'TagDhuafa': {'category': 'Tag', 'sample': 'tag_dhuafa.png', 'groups': ('Dhuafa',), 'settings': 'gender', 'generate': True},
    'TagYatim': {'category': 'Tag', 'sample': 'tag_yatim.png', 'groups': ('Yatim',), 'settings': 'gender', 'generate': True},
    'TagDhuafaYatim': {'category': 'Tag', 'sample': 'tag_yatim_dhuafa.png', 'groups': ('Dhuafa', 'Yatim'), 'settings': 'gender', 'generate': True},
}
SAMPLE_TEMPLATES = {kind: info['sample'] for kind, info in TEMPLATE_TYPES.items()}
RENDER_TYPES = tuple(kind for kind, info in TEMPLATE_TYPES.items() if info['generate'])
source_management_lock = threading.Lock()
# Known mislabeled assets observed during the read-only V2.2 asset review.
# A replacement is no longer blocked by this fingerprint; its title must be
# reviewed manually by the owner. No OCR or automatic mapping reversal is used.
BLOCKED_SAMPLE_ASSETS = {
    "KuponDhuafa": {
        "sha256": "057d227507cde7ed8c63bc8c085fdcf3d69e19dd94ecef989f447494a65ad2bb",
        "reason": "Sample k_dhuafa.png dinonaktifkan: judul gambar masih Kupon Santunan Yatim. Koreksi aset sesuai nama file.",
    },
    "KuponYatim": {
        "sha256": "3245a7020dcc9efce65dc8d1cfc61b50c1c5896d06b908dc8d0ae8fe32a84daf",
        "reason": "Sample k_yatim.png dinonaktifkan: judul gambar masih Kupon Santunan Dhuafa. Koreksi aset sesuai nama file.",
    },
}

@app.route('/', methods=['GET'])
def index():
    return send_file(os.path.join(DEFAULT_BASE_DIR, "index.html"))


def get_source_names():
    sources = []
    if not os.path.isdir(SOURCES_FOLDER):
        return sources
    for name in os.listdir(SOURCES_FOLDER):
        source_dir = os.path.join(SOURCES_FOLDER, name)
        if name.casefold() in {"sample", "data 2025"} or not os.path.isdir(source_dir):
            continue
        try:
            profile = source_profile(name)
        except ValueError:
            continue
        for group in profile['groups']:
            if not os.path.isfile(os.path.join(source_dir, f"data_{group.lower()}.txt")):
                continue
            if any(
                resolve_template(name, kind, gender) is not None
                for kind in profile['active_types'] for gender in ("l", "p")
                if kind in TEMPLATE_TYPES and group in TEMPLATE_TYPES[kind]['groups']
            ):
                sources.append(name)
                break
    return sorted(sources, key=str.casefold)


def managed_source_path(name):
    # Directory names are identities; editing never renames an existing Source.
    if (not isinstance(name, str) or not name.strip() or name != name.strip()
            or name in ('.', '..') or re.search(r'[\\/<>:"|?*\x00-\x1f]', name)
            or name.endswith(('.', ' ')) or name.casefold() in ('sample', 'data 2025', '__sample__')
            or re.fullmatch(r'(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?', name)):
        raise ValueError('Nama Source tidak valid sebagai nama direktori.')
    return os.path.join(SOURCES_FOLDER, name)


def active_source_types(groups, tag_mode):
    kinds = [f'Kupon{group}' for group in groups]
    return kinds + (['TagDhuafaYatim'] if len(groups) == 2 and tag_mode == 'combined'
                    else [f'Tag{group}' for group in groups])


def source_profile(name):
    folder = managed_source_path(name)
    metadata = os.path.join(folder, 'source.json')
    if os.path.isfile(metadata):
        try:
            with open(metadata, encoding='utf-8') as file:
                data = json.load(file)
            groups = data['groups']
            mode = data['tag_mode']
            if (not isinstance(groups, list) or not groups or len(set(groups)) != len(groups)
                    or any(group not in ('Dhuafa', 'Yatim') for group in groups)
                    or mode not in ('separate', 'combined')
                    or not isinstance(data['active_types'], list) or not data['active_types']
                    or len(set(data['active_types'])) != len(data['active_types'])
                    or any(kind not in active_source_types(groups, mode) for kind in data['active_types'])
                    or not isinstance(data.get('templates'), dict)):
                raise ValueError('Struktur metadata tidak valid.')
            return {**data, 'name': name, 'metadata': True, 'metadata_error': None}
        except Exception as error:
            # Invalid metadata must not reactivate preserved inactive folders.
            return {'name': name, 'groups': [], 'tag_mode': 'separate', 'active_types': [],
                    'templates': {}, 'metadata': True, 'metadata_error': str(error)}
    kinds = [kind for kind in SAMPLE_TEMPLATES if os.path.isdir(os.path.join(folder, kind))]
    groups = [group for group in ('Dhuafa', 'Yatim')
              if any(kind in kinds for kind in (f'Kupon{group}', f'Tag{group}', 'TagDhuafaYatim'))]
    return {'name': name, 'groups': groups, 'tag_mode': 'combined' if 'TagDhuafaYatim' in kinds else 'separate',
            'active_types': kinds, 'templates': {}, 'metadata': False, 'metadata_error': None}


def source_inventory_item(name):
    profile = source_profile(name)
    kinds = set(profile['active_types']) | {kind for kind in SAMPLE_TEMPLATES
                if os.path.isdir(os.path.join(SOURCES_FOLDER, name, kind))}
    templates = []
    checked_images = {}
    for kind in SAMPLE_TEMPLATES:
        if kind not in kinds:
            continue
        variants = []
        for gender in ('l', 'p'):
            resolved = resolve_template(name, kind, gender)
            if resolved:
                path = resolved['path']
                if path not in checked_images:
                    try:
                        with Image.open(path) as image:
                            if image.format != 'PNG':
                                raise ValueError('Template bukan PNG.')
                            dimensions = list(image.size)
                            image.verify()
                        checked_images[path] = {'valid': True, 'dimensions': dimensions}
                    except Exception:
                        checked_images[path] = {'valid': False, 'reason': 'Template PNG rusak atau tidak dapat dibaca.'}
                variants.append({'gender': gender, 'mode': resolved['mode'],
                                 'filename': os.path.basename(resolved['path']), **checked_images[path]})
        templates.append({'type': kind, 'active': kind in profile['active_types'],
                          'complete': len(variants) == 2 and all(item['valid'] for item in variants), 'variants': variants,
                          'origin': profile['templates'].get(kind, {'origin': 'legacy'})})
    complete = bool(profile['active_types']) and all(item['complete'] for item in templates if item['active'])
    return {**profile, 'templates': templates, 'complete': complete,
            'status': 'Metadata tidak valid' if profile['metadata_error'] else
                      ('Lengkap (PNG terverifikasi)' if complete else 'Belum lengkap / template tidak valid'),
            'combined_notice': 'Tag gabungan membaca data Dhuafa dan Yatim.' if 'TagDhuafaYatim' in profile['active_types'] else ''}


@app.route('/api/source_inventory', methods=['GET'])
def source_inventory():
    try:
        names = sorted((name for name in os.listdir(SOURCES_FOLDER)
                        if os.path.isdir(os.path.join(SOURCES_FOLDER, name))), key=str.casefold) if os.path.isdir(SOURCES_FOLDER) else []
        items = []
        for name in names:
            try:
                items.append(source_inventory_item(name))
            except ValueError as error:
                items.append({'name': name, 'groups': [], 'tag_mode': '-', 'templates': [],
                              'status': str(error), 'complete': False, 'metadata_error': str(error)})
        samples = []
        for kind, filename in SAMPLE_TEMPLATES.items():
            reason = None
            try:
                template = resolve_template('__sample__', kind, 'l')
                if not template:
                    reason = 'Master Sample tidak tersedia.'
                elif template.get('blocked_reason'):
                    reason = template['blocked_reason']
                else:
                    with Image.open(template['path']) as image:
                        if image.format != 'PNG':
                            raise ValueError('Master bukan PNG.')
                        image.verify()
            except Exception:
                reason = 'Master Sample rusak atau tidak dapat dibaca.'
            samples.append({'type': kind, 'filename': filename, 'available': reason is None, 'reason': reason})
        return jsonify({'sources': items, 'samples': samples})
    except Exception:
        logger.exception('Inventaris Source gagal')
        return jsonify({'error': 'Inventaris Source tidak dapat dibaca.'}), 500


@app.route('/api/source_detail', methods=['GET'])
def source_detail():
    try:
        name = request.args.get('name')
        if not os.path.isdir(managed_source_path(name)):
            return jsonify({'error': 'Source tidak ditemukan.'}), 404
        return jsonify(source_inventory_item(name))
    except ValueError as error:
        return jsonify({'error': str(error)}), 400


@app.route('/api/source_template', methods=['GET'])
def source_template_original():
    try:
        name, kind = request.args.get('name'), request.args.get('type')
        gender = request.args.get('gender', 'l')
        if kind not in SAMPLE_TEMPLATES or gender not in ('l', 'p'):
            raise ValueError('Jenis atau gender tidak valid.')
        if name != '__sample__':
            managed_source_path(name)
        template = resolve_template(name, kind, gender)
        if not template:
            return jsonify({'error': 'Template tidak tersedia.'}), 404
        if template.get('blocked_reason'):
            return jsonify({'error': template['blocked_reason']}), 409
        with open(template['path'], 'rb') as file:
            raw = file.read()
        with Image.open(BytesIO(raw)) as image:
            if image.format != 'PNG':
                raise ValueError('Template bukan PNG.')
            image.verify()
        return jsonify({'image': base64.b64encode(raw).decode('ascii'),
                        'mode': template['mode'], 'filename': os.path.basename(template['path'])})
    except OSError:
        return jsonify({'error': 'Template PNG rusak atau tidak dapat dibaca.'}), 400
    except Exception as error:
        return jsonify({'error': str(error)}), 400


@app.route('/api/source_save', methods=['POST'])
def source_save():
    if not source_management_lock.acquire(blocking=False):
        return jsonify({'error': 'Penyimpanan Source lain masih berjalan.'}), 409
    staging = None
    try:
        payload = json.loads(request.form.get('payload', '{}'))
        name, mode = payload.get('name'), payload.get('mode')
        folder = managed_source_path(name)
        if mode not in ('create', 'edit'):
            raise ValueError('Mode penyimpanan tidak valid.')
        exists = os.path.exists(folder)
        if mode == 'create' and (exists or (os.path.isdir(SOURCES_FOLDER) and any(
                item.casefold() == name.casefold() for item in os.listdir(SOURCES_FOLDER)))):
            return jsonify({'error': 'Source sudah tersedia. Gunakan Edit Source.'}), 409
        if mode == 'edit' and not os.path.isdir(folder):
            return jsonify({'error': 'Source tidak ditemukan.'}), 404
        integrated = emasjid_integration.template_context(payload['emasjid'], allow_catalog=True) if payload.get('emasjid') else None
        if integrated and (mode != 'edit' or name != integrated['folder']):
            raise ValueError('Konteks Source tidak sesuai mapping.')
        groups = integrated['editable_groups'] if integrated else payload.get('groups')
        if (not isinstance(groups, list) or not groups or any(group not in ('Dhuafa', 'Yatim') for group in groups)
                or len(set(groups)) != len(groups)):
            raise ValueError('Pilih minimal satu kelompok penerima yang valid.')
        groups = [group for group in ('Dhuafa', 'Yatim') if group in groups]
        tag_mode = payload.get('tag_mode', 'separate') if len(groups) == 2 else 'separate'
        if tag_mode not in ('combined', 'separate'):
            raise ValueError('Mode Tag tidak valid.')
        previous = source_profile(name) if exists else {'groups': [], 'templates': {}}
        if not integrated and any(group not in groups for group in previous['groups']):
            raise ValueError('Kelompok existing harus dipertahankan; hanya penambahan kelompok didukung.')
        kinds = active_source_types(groups, tag_mode)
        choices = payload.get('choices', {})
        if not isinstance(choices, dict):
            raise ValueError('Pilihan template tidak valid.')
        prepared, origins, replacements = {}, dict(previous['templates']), []
        for kind in kinds:
            choice = choices.get(kind, 'keep' if exists else 'skip')
            current = [resolve_template(name, kind, gender) for gender in ('l', 'p')] if exists else []
            if choice in ('skip', 'keep'):
                # Partial design saves leave every existing asset untouched.
                # Completeness/asset validation remains mandatory before generation/export.
                if choice == 'keep' and any(current):
                    origins.setdefault(kind, {'origin': 'legacy'})
                continue
            if choice == 'sample':
                template = resolve_template('__sample__', kind, 'l')
                if not template or template.get('blocked_reason'):
                    raise ValueError(template.get('blocked_reason') if template else f'{kind}: Sample tidak tersedia.')
                with open(template['path'], 'rb') as file:
                    raw = file.read()
                blocked = BLOCKED_SAMPLE_ASSETS.get(kind)
                if blocked and hashlib.sha256(raw).hexdigest() == blocked['sha256']:
                    raise ValueError(blocked['reason'])
                origins[kind] = {'origin': 'sample', 'master': SAMPLE_TEMPLATES[kind]}
            elif choice == 'custom':
                upload = request.files.get(kind)
                if not upload or not upload.filename.lower().endswith('.png'):
                    raise ValueError(f'{kind}: unggah file PNG.')
                raw = upload.read()
                origins[kind] = {'origin': 'custom'}
            else:
                raise ValueError(f'{kind}: pilih Sample atau custom.')
            with Image.open(BytesIO(raw)) as image:
                if image.format != 'PNG':
                    raise ValueError(f'{kind}: gambar harus PNG.')
                image.verify()
            prepared[kind] = raw
            if any(current):
                replacements.append(kind)
        if replacements and payload.get('confirm_replace') is not True:
            return jsonify({'error': 'Konfirmasi penggantian template diperlukan.',
                            'code': 'REPLACE_CONFIRMATION', 'types': replacements}), 409
        metadata = {key: value for key, value in previous.items()
                    if key not in ('metadata', 'metadata_error')}
        if not integrated or not previous['groups']:
            metadata.update(name=name, groups=groups, tag_mode=tag_mode, active_types=kinds)
        metadata['templates'] = origins
        if integrated:
            designs = copy.deepcopy(metadata.get('integration_designs', {}))
            designs[integrated['identity']['instance_scope']] = {
                'external_source_id': integrated['identity']['external_source_id'],
                'groups': groups, 'tag_mode': tag_mode, 'active_types': kinds,
                'reviewed_year': integrated['identity']['year'], 'reviewed_groups': integrated['groups']}
            metadata['integration_designs'] = designs
        def write_bytes(path, raw):
            with open(path, 'wb') as file:
                file.write(raw)
        def write_metadata(path):
            with open(path, 'w', encoding='utf-8') as file:
                json.dump(metadata, file, ensure_ascii=False, indent=2)
        os.makedirs(SOURCES_FOLDER, exist_ok=True)
        if mode == 'edit':
            changes = {os.path.join(kind, name.lower() + '.png'): raw for kind, raw in prepared.items()}
            for group in ('dhuafa', 'yatim'):
                filename = f'data_{group}.txt'
                if not integrated and not os.path.exists(os.path.join(folder, filename)):
                    changes[filename] = b''
            changes['source.json'] = json.dumps(metadata, ensure_ascii=False, indent=2).encode('utf-8')
            if not generate_lock.acquire(blocking=False):
                return jsonify({'error': 'Generate sedang berjalan. Tunggu sebelum mengubah Source.'}), 409
            try:
                apply_source_transaction(folder, changes)
            finally:
                generate_lock.release()
            return jsonify({'message': 'Source berhasil disimpan.', 'source': source_inventory_item(name)})
        if mode == 'create':
            # Publish only a fully prepared Source; the staging directory is outside Sources.
            staging = tempfile.mkdtemp(prefix='.source-', dir=PROGRAM_FOLDER)
            destination = staging
        else:
            destination = folder
        for kind, raw in prepared.items():
            kind_folder = os.path.join(destination, kind)
            os.makedirs(kind_folder, exist_ok=True)
            atomic_write(os.path.join(kind_folder, name.lower() + '.png'),
                         lambda path, content=raw: write_bytes(path, content))
        for group in ('dhuafa', 'yatim'):
            txt = os.path.join(destination, f'data_{group}.txt')
            try:
                with open(txt, 'x', encoding='utf-8'):
                    pass
            except FileExistsError:
                pass
        atomic_write(os.path.join(destination, 'source.json'), write_metadata)
        if mode == 'create':
            os.rename(staging, folder)
            staging = None
        return jsonify({'message': 'Source berhasil disimpan.', 'source': source_inventory_item(name)})
    except IntegrationError as error:
        return jsonify({'error': str(error), 'code': error.code}), error.status
    except (ValueError, TypeError, KeyError, OSError) as error:
        return jsonify({'error': str(error)}), 400
    except Exception:
        logger.exception('Penyimpanan Source gagal')
        return jsonify({'error': 'Penyimpanan Source gagal. Pemulihan perubahan Edit telah dicoba; muat ulang detail dan periksa log. Jika pemulihan gagal, backup staging dipertahankan.'}), 500
    finally:
        if staging:
            try:
                shutil.rmtree(staging)
            except OSError:
                logger.exception('Staging Source belum dapat dibersihkan')
        source_management_lock.release()


def apply_source_transaction(folder, changes):
    """Stage all bytes first, restore every replaced file on a commit failure."""
    stage = tempfile.mkdtemp(prefix='.source-transaction-', dir=PROGRAM_FOLDER)
    applied, created_dirs = [], []
    recovery_failed = False
    try:
        entries = []
        for index, (relative, raw) in enumerate(changes.items()):
            target = os.path.join(folder, relative)
            staged, backup = os.path.join(stage, f'{index}.new'), os.path.join(stage, f'{index}.old')
            with open(staged, 'wb') as file:
                file.write(raw)
            snapshot = file_snapshot(target)
            if snapshot is not None:
                shutil.copyfile(target, backup)
            entries.append((target, staged, backup, snapshot))
        for target, staged, backup, snapshot in entries:
            parent = os.path.dirname(target)
            if not os.path.isdir(parent):
                os.makedirs(parent)
                created_dirs.append(parent)
            atomic_write(target, lambda path, src=staged: shutil.copyfile(src, path), expected=snapshot, check_expected=True)
            applied.append((target, backup, snapshot))
    except Exception:
        for target, backup, snapshot in reversed(applied):
            try:
                if snapshot is None:
                    os.unlink(target)
                else:
                    os.replace(backup, target)
            except Exception:
                recovery_failed = True
                logger.exception('Pemulihan Source gagal; backup dipertahankan di %s', stage)
        for directory in reversed(created_dirs):
            try:
                os.rmdir(directory)
            except OSError:
                pass
        raise
    finally:
        if not recovery_failed:
            shutil.rmtree(stage)


def load_settings(strict=False):
    default_settings = {
        "KuponDhuafa": {
            "font_name_size": 60, "font_kupon_size": 150,
            "text_x": 100, "text_y": 100, "kupon_x": 100, "kupon_y": 200,
            "text_color": "#FFFFFF"
        },
        "KuponYatim": {
            "font_name_size": 60, "font_kupon_size": 150,
            "text_x": 100, "text_y": 100, "kupon_x": 100, "kupon_y": 200,
            "text_color": "#FFFFFF"
        },
        "TagDhuafa": {
            "l": {
                "font_name_size": 40, "font_kupon_size": 80,
                "text_x": 50, "text_y": 50, "kupon_x": 50, "kupon_y": 100,
                "text_color": "#000000"
            },
            "p": {
                "font_name_size": 40, "font_kupon_size": 80,
                "text_x": 60, "text_y": 60, "kupon_x": 60, "kupon_y": 110,
                "text_color": "#000000"
            }
        },
        "TagYatim": {
            "l": {
                "font_name_size": 40, "font_kupon_size": 80,
                "text_x": 50, "text_y": 50, "kupon_x": 50, "kupon_y": 100,
                "text_color": "#000000"
            },
            "p": {
                "font_name_size": 40, "font_kupon_size": 80,
                "text_x": 60, "text_y": 60, "kupon_x": 60, "kupon_y": 110,
                "text_color": "#000000"
            }
        }
    }

    # Independent initial defaults, without assuming a legacy layout fits a new asset.
    default_settings['TagDhuafaYatim'] = {
        gender: {'font_name_size': 40, 'font_kupon_size': 80, 'text_x': 50, 'text_y': 50,
                 'kupon_x': 50, 'kupon_y': 100, 'text_color': '#000000'} for gender in ('l', 'p')
    }
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, 'r', encoding='utf-8') as f:
                loaded = json.load(f)
                for key in default_settings:
                    if key not in loaded:
                        loaded[key] = copy.deepcopy(default_settings[key]['l'] if TEMPLATE_TYPES[key]['settings'] == 'gender' else default_settings[key])
                    elif TEMPLATE_TYPES[key]['settings'] == 'gender' and 'mode' not in loaded[key] and ('l' in loaded[key] or 'p' in loaded[key]):
                        if "l" not in loaded[key]:
                            loaded[key]["l"] = default_settings[key]["l"]
                        if "p" not in loaded[key]:
                            loaded[key]["p"] = default_settings[key]["p"]
                return loaded
        except Exception as e:
            logger.error(f"Error loading settings: {e}")
            if strict:
                raise
    return {kind: copy.deepcopy(value['l'] if TEMPLATE_TYPES[kind]['settings'] == 'gender' else value)
            for kind, value in default_settings.items()}


settings_lock = threading.RLock()
generate_lock = threading.Lock()


def file_snapshot(path):
    try:
        stat = os.stat(path)
        return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}
    except FileNotFoundError:
        return None


def atomic_write(path, writer, expected=None, check_expected=False):
    """Keep the previous file intact until the replacement is completely written."""
    fd, temporary = tempfile.mkstemp(prefix='.kupon-', suffix=os.path.splitext(path)[1],
                                      dir=os.path.dirname(os.path.abspath(path)))
    os.close(fd)
    try:
        writer(temporary)
        with open(temporary, 'rb+') as f:
            f.flush()
            os.fsync(f.fileno())
        if check_expected and file_snapshot(path) != expected:
            raise RuntimeError("Target berubah selama proses; file sebelumnya dipertahankan. Jalankan preflight ulang.")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            try:
                os.remove(temporary)
            except OSError:
                logger.warning("File temporary belum dapat dibersihkan: %s", temporary)


def merge_render_settings(base, override):
    result = copy.deepcopy(base)
    for key, value in override.items():
        result[key] = merge_render_settings(result.get(key, {}), value) if isinstance(value, dict) else value
    return result


RENDER_FIELDS = ('font_name_size', 'font_kupon_size', 'text_x', 'text_y', 'kupon_x', 'kupon_y', 'text_color', 'name_color', 'number_color')
SOURCE_FIELDS = ('source_enabled', 'source_font_size', 'source_x', 'source_y', 'source_color', 'source_alignment')


def source_text_defaults(kind):
    tag = kind.startswith('Tag')
    return dict(source_enabled=False, source_font_size=30, source_x=500 if tag else 100,
                source_y=1100 if tag else 450, source_color='#000000', source_alignment='center' if tag else 'left')


def source_display_name(source):
    """Manual metadata name, without changing the folder identity or adding salutations."""
    path = os.path.join(managed_source_path(source), 'source.json')
    if os.path.isfile(path):
        with open(path, encoding='utf-8') as stream:
            value = json.load(stream).get('name')
        if isinstance(value, str) and value.strip():
            return normalize_text(value)
    return source


def signature_render_settings(config, gender, kind):
    fields = copy.deepcopy(active_render_settings(config, gender))
    source = {**source_text_defaults(kind), **{k: fields[k] for k in SOURCE_FIELDS if k in fields}}
    for key in SOURCE_FIELDS:
        fields.pop(key, None)
    if source['source_enabled']:
        fields.update(source)
    return fields


def normalize_type_settings(value):
    """Adapt legacy flat/L-P configuration in memory; never migrate files on read."""
    if not isinstance(value, dict):
        raise ValueError('Pengaturan jenis tidak valid.')
    if 'mode' in value:
        result = copy.deepcopy(value)
    elif 'l' in value or 'p' in value:
        result = {'mode': 'gender', **{gender: copy.deepcopy(value[gender]) for gender in ('l', 'p') if gender in value}}
        legacy_universal = {key: copy.deepcopy(item) for key, item in value.items() if key in RENDER_FIELDS + SOURCE_FIELDS or key == 'name_alignment'}
        if all(key in legacy_universal for key in ('font_name_size', 'font_kupon_size', 'text_x', 'text_y', 'kupon_x', 'kupon_y', 'text_color')):
            result['universal'] = legacy_universal
    else:
        result = {'mode': 'universal', 'universal': copy.deepcopy(value)}
    for key in ('universal', 'l', 'p'):
        if isinstance(result.get(key), dict) and 'text_color' in result[key]:
            result[key].setdefault('name_color', result[key]['text_color'])
            result[key].setdefault('number_color', result[key]['text_color'])
    return result


def normalize_settings(settings_data):
    return {kind: normalize_type_settings(value) for kind, value in settings_data.items() if kind in TEMPLATE_TYPES}


def normalize_override(value, base):
    if 'mode' in value or 'universal' in value:
        return copy.deepcopy(value)
    def legacy_fields(fields):
        fields = copy.deepcopy(fields)
        if 'text_color' in fields:
            fields.setdefault('name_color', fields['text_color'])
            fields.setdefault('number_color', fields['text_color'])
        return fields
    if 'l' in value or 'p' in value:
        result = {gender: legacy_fields(value[gender]) for gender in ('l', 'p') if gender in value}
        flat = {key: item for key, item in value.items() if key in RENDER_FIELDS + SOURCE_FIELDS or key == 'name_alignment'}
        if flat:
            result['universal'] = legacy_fields(flat)
        return result
    return {'universal': legacy_fields(value)}


def active_render_settings(value, gender):
    config = normalize_type_settings(value)
    mode = config.get('mode')
    if mode == 'universal':
        return config.get('universal', {})
    if mode == 'gender':
        return config.get(gender, config.get('l', {}))
    raise ValueError('Mode rendering tidak valid.')


def effective_settings(source, global_settings=None, overrides=None):
    base = load_settings(strict=True) if global_settings is None else global_settings
    base = normalize_settings(base)
    if source in (None, '__sample__', '__global__'):
        return copy.deepcopy(base)
    profile = source_profile(source)
    if profile.get('metadata_error'):
        raise ValueError('Metadata Source tidak valid; perbaiki melalui Sources.')
    patch = profile.get('rendering_overrides', {}) if overrides is None else overrides
    if not isinstance(patch, dict):
        raise ValueError('Rendering override tidak valid.')
    return merge_render_settings(base, {kind: normalize_override(value, base.get(kind, {}))
                                       for kind, value in patch.items() if kind in TEMPLATE_TYPES})


def rendering_difference(value, base):
    result = {}
    for key, item in value.items():
        if isinstance(item, dict):
            nested = rendering_difference(item, base.get(key, {}))
            if nested:
                result[key] = nested
        elif key not in base or (item.lower() != base[key].lower() if key.endswith('_color') and isinstance(item, str) and isinstance(base[key], str) else item != base[key]):
            result[key] = item
    return result


def validate_rendering_settings(kind, value):
    fields = {'font_name_size', 'font_kupon_size', 'text_x', 'text_y', 'kupon_x', 'kupon_y', 'text_color'}
    if not isinstance(value, dict):
        raise ValueError('Pengaturan harus berupa objek.')
    if kind in TEMPLATE_TYPES:
        config = normalize_type_settings(value)
        if config.get('mode') not in ('universal', 'gender') or set(config) - {'mode', 'universal', 'l', 'p'}:
            raise ValueError('Struktur mode pengaturan tidak valid.')
        required = ('universal',) if config['mode'] == 'universal' else ('l', 'p')
        if any(key not in config for key in required):
            raise ValueError('Konfigurasi mode aktif belum lengkap.')
        for key in ('universal', 'l', 'p'):
            if key in config:
                validate_rendering_settings('fields', config[key])
        return
    if not fields.issubset(value) or set(value) - fields - {'name_color', 'number_color', 'name_alignment'} - set(SOURCE_FIELDS):
        raise ValueError('Field pengaturan tidak lengkap atau tidak dikenal.')
    for key, item in value.items():
        if key == 'source_enabled':
            if type(item) is not bool:
                raise ValueError('Toggle Nama Source harus boolean.')
        elif key == 'source_alignment':
            if item not in ('left', 'center', 'right'):
                raise ValueError('Alignment Nama Source tidak valid.')
        elif key == 'name_alignment':
            # Legacy metadata is retained but cannot override the fixed type rule.
            continue
        elif key.endswith('_color'):
            if not isinstance(item, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', item):
                raise ValueError('Warna teks harus berupa #RRGGBB.')
        elif type(item) is not int or ((key.startswith('font_') or key == 'source_font_size') and not 10 <= item <= 300):
            raise ValueError('Koordinat harus bilangan bulat dan font harus 10–300.')


def settings_context_data(source):
    global_settings = normalize_settings(load_settings(strict=True))
    overrides = {} if source == '__global__' else source_profile(source).get('rendering_overrides', {})
    return {'settings': effective_settings(source, global_settings), 'global_settings': global_settings,
            'overrides': overrides, 'source': source}


@app.route('/api/settings_context', methods=['GET', 'POST'])
def settings_context_endpoint():
    try:
        if request.method == 'GET':
            source = request.args.get('source', '__global__')
            if source != '__global__' and not os.path.isdir(managed_source_path(source)):
                raise ValueError('Source tidak ditemukan.')
            return jsonify(settings_context_data(source))
        data = request.get_json(silent=True) or {}
        source, kind = data.get('source'), data.get('type')
        if kind not in RENDER_TYPES:
            raise ValueError('Jenis pengaturan belum didukung.')
        if source == '__global__':
            validate_rendering_settings(kind, data.get('settings'))
            save_settings({kind: data['settings']})
        else:
            folder = managed_source_path(source)
            if not os.path.isdir(folder):
                raise ValueError('Source tidak ditemukan.')
            with source_management_lock:
                profile = source_profile(source)
                if profile.get('metadata_error'):
                    raise ValueError('Metadata Source tidak valid.')
                active = profile['active_types']
                if data.get('emasjid'):
                    integrated = emasjid_integration.template_context(data['emasjid'])
                    if integrated['folder'] != source:
                        raise ValueError('Konteks Source tidak sesuai mapping.')
                    active = integrated['active_types']
                if kind not in active:
                    raise ValueError('Jenis tidak aktif pada Source ini.')
                metadata = {key: value for key, value in profile.items() if key not in ('metadata', 'metadata_error')}
                if profile.get('metadata'):
                    with open(os.path.join(folder, 'source.json'), encoding='utf-8') as stream:
                        metadata = json.load(stream)
                overrides = copy.deepcopy(metadata.get('rendering_overrides', {}))
                if data.get('mode') == 'inherit':
                    overrides.pop(kind, None)
                elif data.get('mode') == 'custom':
                    validate_rendering_settings(kind, data.get('settings'))
                    overrides[kind] = rendering_difference(normalize_type_settings(data['settings']), normalize_settings(load_settings(strict=True))[kind])
                    overrides[kind]['mode'] = normalize_type_settings(data['settings'])['mode']
                else:
                    raise ValueError('Mode pengaturan tidak valid.')
                if overrides:
                    metadata['rendering_overrides'] = overrides
                else:
                    metadata.pop('rendering_overrides', None)
                def write_metadata(path):
                    with open(path, 'w', encoding='utf-8') as file:
                        json.dump(metadata, file, ensure_ascii=False, indent=2)
                atomic_write(os.path.join(folder, 'source.json'), write_metadata)
        return jsonify({'status': 'SUCCESS', **settings_context_data(source)})
    except (ValueError, TypeError, KeyError, IntegrationError) as error:
        return jsonify({'error': str(error)}), 400
    except Exception:
        logger.exception('Pengaturan konteks gagal')
        return jsonify({'error': 'Pengaturan konteks gagal dibaca atau disimpan. Draft tetap tersedia.'}), 500


def save_settings(new_settings):
    with settings_lock:
        current = load_settings(strict=True)
        updated = {**current, **new_settings}
        def write_json(path):
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(updated, f, indent=4)
        atomic_write(SETTINGS_FILE, write_json)
        global settings
        settings = updated
        return updated


class RenderingError(ValueError):
    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report or {"warnings": [message]}


def load_render_font(font_path, size):
    return ImageFont.truetype(font_path, size) if font_path else ImageFont.load_default(size=size)


def wrap_measured_text(draw, text, font, max_width, max_lines):
    if max_lines == 1:
        return [text]
    lines, current = [], ""
    for word in text.split(' '):
        candidate = current + (' ' if current else '') + word
        if draw.textlength(candidate, font=font) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if len(lines) >= max_lines:
            return None
        while word and draw.textlength(word, font=font) > max_width:
            low, high = 0, len(word)
            while low < high:
                middle = (low + high + 1) // 2
                if draw.textlength(word[:middle], font=font) <= max_width:
                    low = middle
                else:
                    high = middle - 1
            if not low:
                return None
            lines.append(word[:low])
            word = word[low:]
            if len(lines) >= max_lines:
                return None
        current = word
    if current:
        lines.append(current)
    return lines if lines and len(lines) <= max_lines else None


def measure_lines(draw, lines, font):
    heights = [draw.textbbox((0, 0), line, font=font) for line in lines]
    line_height = max(box[3] - box[1] for box in heights)
    spacing = int(line_height * 0.25)
    boxes = [draw.textbbox((0, index * (line_height + spacing)), line, font=font)
             for index, line in enumerate(lines)]
    bbox = (min(box[0] for box in boxes), min(box[1] for box in boxes),
            max(box[2] for box in boxes), max(box[3] for box in boxes))
    return {"lines": lines, "line_height": line_height, "spacing": spacing, "bbox": bbox}


KUPON_NAME_MIN_SIZE = 10


def align_name_layout(draw, layout, centered=False):
    boxes = [draw.textbbox((0, index * (layout['line_height'] + layout['spacing'])), line, font=layout['font'])
             for index, line in enumerate(layout['lines'])]
    offsets = [-(box[0] + box[2]) / 2 if centered else 0 for box in boxes]
    bbox = (min(box[0] + offset for box, offset in zip(boxes, offsets)), min(box[1] for box in boxes),
            max(box[2] + offset for box, offset in zip(boxes, offsets)), max(box[3] for box in boxes))
    return {**layout, 'bbox': bbox, 'line_offsets': offsets, 'alignment': 'center' if centered else 'left'}


def fit_kupon_name(draw, text, font_path, requested, max_width, max_height):
    requested = max(10, min(300, int(requested)))
    # Prefer a legible two-line layout before shrinking a single line to 10px.
    comfortable_minimum = min(requested, 20)
    try:
        layout = adjust_font_size(draw, text, font_path, requested, max_width, max_lines=1,
                                  min_size=comfortable_minimum, max_height=max_height)
        return align_name_layout(draw, layout)
    except RenderingError:
        pass
    for size in range(requested, KUPON_NAME_MIN_SIZE - 1, -1):
        font = load_render_font(font_path, size)
        lines, current = [], ''
        for word in text.split(' '):
            candidate = current + (' ' if current else '') + word
            if draw.textlength(candidate, font=font) <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        if not lines or len(lines) > 2 or any(draw.textlength(line, font=font) > max_width for line in lines):
            continue
        layout = align_name_layout(draw, {**measure_lines(draw, lines, font), 'font': font,
                                         'requested_size': requested, 'actual_size': size})
        if layout['bbox'][2] <= max_width and layout['bbox'][3] <= max_height:
            return layout
    # Emergency character breaking is last, only after word wrapping/shrink failed.
    font = load_render_font(font_path, KUPON_NAME_MIN_SIZE)
    lines = wrap_measured_text(draw, text, font, max_width, 2)
    if lines:
        layout = align_name_layout(draw, {**measure_lines(draw, lines, font), 'font': font,
                                         'requested_size': requested, 'actual_size': KUPON_NAME_MIN_SIZE,
                                         'emergency_break': True})
        if layout['bbox'][2] <= max_width and layout['bbox'][3] <= max_height:
            return layout
    raise RenderingError('Nama Kupon lengkap tidak muat dalam maksimal 2 baris pada minimum 10px; ubah posisi atau perluas area teks.')


def adjust_font_size(draw, text, font_path, initial_size, max_width, max_lines=1,
                     min_size=10, max_height=None, centered=False):
    requested = max(10, min(300, int(initial_size)))
    minimum = min(requested, max(10, int(min_size)))
    for size in range(requested, minimum - 1, -1):
        font = load_render_font(font_path, size)
        lines = wrap_measured_text(draw, text, font, max_width, max_lines)
        if lines is None:
            continue
        layout = measure_lines(draw, lines, font)
        if centered:
            layout = align_name_layout(draw, {**layout, 'font': font}, centered=True)
        box = layout['bbox']
        measured_width = box[2] - box[0] if centered else box[2]
        if measured_width <= max_width and (max_height is None or box[3] <= max_height):
            return {**layout, "font": font, "requested_size": requested, "actual_size": size}
    raise RenderingError(f"Teks lengkap tidak muat pada ukuran minimum {minimum}px; ubah ukuran atau posisi teks.")


@app.route('/api/load_settings', methods=['GET'])
def load_settings_endpoint():
    try:
        return jsonify(load_settings(strict=True))
    except Exception:
        logger.exception("Pengaturan tersimpan tidak dapat dibaca")
        return jsonify({"status": "FAILED", "error": "Pengaturan tersimpan tidak dapat dibaca. Periksa settings.json; file tidak diubah."}), 500


@app.route('/api/save_settings', methods=['POST'])
def handle_save_settings():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('settings'), dict) or not data['settings']:
            return jsonify({"status": "FAILED", "error": "Pengaturan belum diberikan dengan benar."}), 400
        for kind, config in data['settings'].items():
            if kind not in RENDER_TYPES:
                raise ValueError('Jenis pengaturan tidak dikenal.')
            validate_rendering_settings(kind, config)
        saved = save_settings(data['settings'])
        return jsonify({"status": "SUCCESS", "message": "Pengaturan berhasil disimpan.", "settings": saved})
    except (ValueError, TypeError, KeyError) as error:
        return jsonify({'status': 'FAILED', 'error': str(error)}), 400
    except Exception:
        logger.exception("Penyimpanan pengaturan gagal")
        return jsonify({"status": "FAILED", "error": "Pengaturan gagal disimpan. Pengaturan sebelumnya tetap dipertahankan."}), 500


def normalize_text(value):
    return " ".join(str(value).split()) if value is not None else ""


def new_data_report():
    return {"total_rows": 0, "valid_rows": 0, "invalid_rows": 0,
            "blank_rows": 0, "warning_count": 0, "issues": []}


def data_issue(report, line, code, reason, level="error"):
    report["issues"].append({"line": line, "code": code, "reason": reason, "level": level})
    if level == "warning":
        report["warning_count"] += 1


def validate_record(number, name, gender, line, report, seen):
    number, name, gender = (normalize_text(value) for value in (number, name, gender))
    gender = gender.lower()
    errors = []
    if not number:
        errors.append("Nomor kupon kosong")
    if not name:
        errors.append("Nama kosong")
    if gender not in ("l", "p"):
        errors.append("Gender tidak valid atau tidak ditandai")
    if errors:
        report["invalid_rows"] += 1
        data_issue(report, line, "invalid_record", "; ".join(errors))
        return None
    if re.search(r"[^\W\d_]", number, re.UNICODE):
        data_issue(report, line, "alphanumeric_number", "Nomor alfanumerik dipertahankan: " + number, "warning")
    if number in seen:
        data_issue(report, line, "duplicate_number",
                   f"Nomor duplikat {number}; pertama pada baris {seen[number]}. Data tetap disertakan.", "warning")
    else:
        seen[number] = line
    report["valid_rows"] += 1
    return number, name, gender


def read_data_file(file_path):
    records, report, seen = [], new_data_report(), {}
    report["record_lines"] = []
    with open(file_path, 'r', encoding='utf-8-sig') as f:
        for line_number, line in enumerate(f, 1):
            if not line.strip():
                report["blank_rows"] += 1
                continue
            report["total_rows"] += 1
            try:
                parts = next(csv.reader([line], skipinitialspace=True, strict=True))
                if len(parts) < 3:
                    raise ValueError("Diperlukan nomor, nama, dan gender")
                # Legacy TXT permits unquoted commas inside the name.
                number, name, gender = parts[0], ", ".join(parts[1:-1]), parts[-1]
                record = validate_record(number, name, gender, line_number, report, seen)
                if record is not None:
                    records.append(record)
                    report["record_lines"].append(line_number)
            except (csv.Error, ValueError) as e:
                report["invalid_rows"] += 1
                data_issue(report, line_number, "invalid_txt", "Format TXT tidak valid: " + str(e))
    return records, report


def encode_data_record(record):
    fields = []
    for value in record:
        buffer = StringIO()
        csv.writer(buffer, lineterminator='\n').writerow([value])
        fields.append(buffer.getvalue().rstrip('\n'))
    return ", ".join(fields)


def excel_number(value, number_format, line, report):
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            return ""
        number = str(int(value)) if value == int(value) else str(value)
        fmt = (number_format or "General").strip()
        if re.fullmatch(r"0+", fmt) and value >= 0 and value == int(value):
            return number.zfill(len(fmt))
        if fmt not in ("General", "@", "0"):
            data_issue(report, line, "unsupported_number_format",
                       f"Format nomor Excel {number_format!r} tidak direplikasi; nilai {number} dipertahankan tanpa padding asumsi.", "warning")
        return number
    if isinstance(value, str):
        return normalize_text(value)
    data_issue(report, line, "unsupported_number_type", "Tipe sel nomor tidak didukung")
    return ""


def read_excel_records(excel_path):
    required = ['nomor_kupon', 'nama', 'l', 'p']
    records, report, seen = [], new_data_report(), {}
    workbook = None
    try:
        if excel_path.lower().endswith('.xlsx'):
            from openpyxl import load_workbook
            workbook = load_workbook(excel_path, read_only=True, data_only=True)
            rows = workbook.worksheets[0].iter_rows()
            header = next(rows, ())
            columns = [normalize_text(cell.value) for cell in header]
            def cell_rows():
                for row in rows:
                    yield [cell.value for cell in row], [cell.number_format for cell in row]
        else:
            import xlrd
            workbook = xlrd.open_workbook(excel_path, formatting_info=True)
            sheet = workbook.sheet_by_index(0)
            columns = [normalize_text(sheet.cell_value(0, col)) for col in range(sheet.ncols)] if sheet.nrows else []
            def cell_rows():
                for row in range(1, sheet.nrows):
                    cells = [sheet.cell(row, col) for col in range(sheet.ncols)]
                    values = [None if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK) else
                              True if cell.ctype in (xlrd.XL_CELL_DATE, xlrd.XL_CELL_BOOLEAN, xlrd.XL_CELL_ERROR) else cell.value
                              for cell in cells]
                    formats = [workbook.format_map[workbook.xf_list[cell.xf_index].format_key].format_str for cell in cells]
                    yield values, formats
        if not all(col in columns for col in required):
            raise ValueError("Required columns: " + ', '.join(required))
        indices = [columns.index(col) for col in required]
        for line, (values, formats) in enumerate(cell_rows(), 2):
            if all(value is None or normalize_text(value) == "" for value in values):
                report["blank_rows"] += 1
                continue
            report["total_rows"] += 1
            fields = [values[i] if i < len(values) else None for i in indices]
            number_format = formats[indices[0]] if indices[0] < len(formats) else "General"
            number = excel_number(fields[0], number_format, line, report)
            marks = []
            for value in fields[2:]:
                if isinstance(value, (int, float)) and not isinstance(value, bool) and value == 1:
                    marks.append('1')
                else:
                    marks.append(normalize_text(value).upper())
            left, right = marks
            male, female = left in ('1', 'X', 'L'), right in ('1', 'X', 'P')
            if male and female:
                data_issue(report, line, "ambiguous_gender", "Kedua kolom gender ditandai; L diprioritaskan sesuai aturan existing.", "warning")
            if (left and not male) or (right and not female):
                data_issue(report, line, "invalid_gender_marker", "Terdapat tanda gender yang tidak dikenali.", "warning")
            gender = 'l' if male else 'p' if female else ''
            record = validate_record(number, fields[1], gender, line, report, seen)
            if record is not None:
                records.append(record)
        return records, report
    finally:
        if workbook is not None:
            if hasattr(workbook, 'close'):
                workbook.close()
            elif hasattr(workbook, 'release_resources'):
                workbook.release_resources()


def wants_json_download():
    return request.accept_mimetypes.best == 'application/json'


def validation_download(response, reports):
    summary = [{"source": item.get("source"), "group": item.get("group"),
                **{key: value for key, value in item["report"].items() if key not in ("issues", "record_lines")}}
               for item in reports]
    response.headers['X-Data-Validation'] = json.dumps(summary, ensure_ascii=True)
    return response


@app.route('/api/convert_excel', methods=['POST'])
def convert_excel():
    try:
        if 'file' not in request.files:
            return jsonify({"status": "FAILED", "error": "Pilih file Excel terlebih dahulu."}), 400
        file = request.files['file']
        if not file.filename.lower().endswith(('.xlsx', '.xls')):
            return jsonify({"status": "FAILED", "error": "Format file harus XLSX atau XLS."}), 400
        excel_path = os.path.join(UPLOAD_FOLDER, file.filename)
        file.save(excel_path)
        try:
            records, report = participant_adapter.read_excel(excel_path)
        except ValueError as e:
            return jsonify({"status": "FAILED", "error": "Workbook tidak valid: " + str(e)}), 400
        except Exception:
            logger.exception("Workbook tidak dapat dibaca")
            return jsonify({"status": "FAILED", "error": "Workbook tidak dapat dibaca. Periksa file XLSX/XLS yang dipilih."}), 400
        if not records:
            return jsonify({"status": "EMPTY", "message": "Tidak ada record valid; file TXT tidak dibuat.",
                            "report": report, "text": ""}), 200
        text = '\n'.join(encode_data_record(record) for record in records)
        txt_path = os.path.join(OUTPUT_FOLDER, 'data.txt')
        def write_txt(path):
            with open(path, 'w', encoding='utf-8') as f:
                f.write(text)
        atomic_write(txt_path, write_txt)
        status = "PARTIAL" if report['invalid_rows'] else "SUCCESS"
        if wants_json_download():
            return jsonify({"status": status, "text": text, "download_name": "data.txt", "report": report})
        response = validation_download(send_file(txt_path, as_attachment=True, download_name='data.txt'), [{"report": report}])
        response.headers['X-Result-Status'] = status
        return response
    except Exception:
        logger.exception("Konversi atau pengiriman TXT gagal")
        return jsonify({"status": "FAILED", "error": "Konversi, penyimpanan, atau pengiriman TXT gagal. Coba kembali; hasil sebelumnya tidak dihapus."}), 500


@app.route('/api/load_sources', methods=['POST'])
def load_sources():
    try:
        sources = get_source_names()
        blockers = []
        for kind in RENDER_TYPES:
            template = resolve_template('__sample__', kind, 'l')
            if template and template.get('blocked_reason'):
                blockers.append({"type": kind, "reason": template['blocked_reason']})
        return jsonify({"sources": sources, "preview_templates": get_preview_templates(sources),
                        "source_types": {source: source_profile(source)['active_types'] for source in sources},
                        "sample_blockers": blockers})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def template_fingerprint(path):
    before = file_snapshot(path)
    digest = hashlib.sha256()
    with open(path, 'rb') as template:
        for chunk in iter(lambda: template.read(1024 * 1024), b''):
            digest.update(chunk)
    after = file_snapshot(path)
    if before is None or before != after:
        raise RuntimeError("Template berubah saat dibaca; jalankan preflight ulang.")
    return {**after, "sha256": digest.hexdigest()}


def resolve_template(source, kind, gender):
    """Select one physical asset, independently of gender-specific rendering."""
    if source == '__sample__':
        filename = SAMPLE_TEMPLATES.get(kind)
        if filename is None:
            return None
        path = os.path.join(SAMPLE_FOLDER, filename)
        if not os.path.isfile(path):
            return None
        result = {"path": path, "mode": "sample"}
        blocked = BLOCKED_SAMPLE_ASSETS.get(kind)
        if blocked and template_fingerprint(path)['sha256'] == blocked['sha256']:
            result['blocked_reason'] = blocked['reason']
        return result
    folder = os.path.join(SOURCES_FOLDER, source, kind)
    universal = os.path.join(folder, f"{source.lower()}.png")
    if os.path.isfile(universal):
        # A corrupt universal is still selected: never silently use legacy.
        return {"path": universal, "mode": "universal"}
    legacy = os.path.join(folder, f"{source.lower()}_{gender}.png")
    if os.path.isfile(legacy):
        return {"path": legacy, "mode": "legacy"}
    return None


def get_preview_templates(sources):
    templates = []
    for source in ['__sample__'] + sources:
        for kind in RENDER_TYPES:
            if source != '__sample__' and kind not in source_profile(source)['active_types']:
                continue
            for gender in ('l', 'p'):
                template = resolve_template(source, kind, gender)
                if template and not template.get('blocked_reason'):
                    templates.append({"source": source, "label": 'Sample existing' if source == '__sample__' else source,
                                      "type": kind, "gender": gender, "filename": os.path.basename(template['path']),
                                      "template_mode": template['mode']})
    return templates


@app.route('/api/preview', methods=['POST'])
def preview():
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Payload preview tidak valid."}), 400
        kind = data.get('kupon_type')
        gender = normalize_text(data.get('preview_gender', 'l')).lower()
        source = data.get('preview_source') or '__sample__'
        if kind not in RENDER_TYPES or gender not in ('l', 'p'):
            return jsonify({"error": "Pilih jenis dan gender preview yang valid."}), 400
        integrated = emasjid_integration.template_context(data['emasjid']) if data.get('emasjid') else None
        if integrated and source != integrated['folder']:
            raise ValueError('Konteks Source tidak sesuai mapping.')
        if integrated and data.get('participation_id') is not None:
            participant = next((p for p in integrated['participants'] if p['participation_id'] == data['participation_id']), None)
            if not participant or kind not in active_source_types([{'dhuafa': 'Dhuafa', 'yatim_dhuafa': 'Yatim'}[participant['category']]], 'separate') + (['TagDhuafaYatim'] if kind == 'TagDhuafaYatim' else []):
                raise ValueError('Peserta tidak sesuai Source/periode/jenis template.')
            data = {**data, 'preview_name': participant['name'], 'preview_number': participant['number'], 'preview_gender': participant['gender'].lower()}
            gender = participant['gender'].lower()
        if source != '__sample__' and not integrated and source not in get_source_names():
            return jsonify({"error": "Sumber preview tidak tersedia."}), 400
        if source != '__sample__' and kind not in (integrated['active_types'] if integrated else source_profile(source)['active_types']):
            return jsonify({"error": "Jenis template tidak aktif pada Source ini."}), 400
        template = resolve_template(source, kind, gender)
        if template is None:
            return jsonify({"error": "Template belum lengkap: gambar universal atau legacy sesuai gender tidak tersedia."}), 400
        if template.get('blocked_reason'):
            return jsonify({"error": template['blocked_reason'], "code": "SAMPLE_BLOCKED"}), 409
        path = template['path']
        try:
            with Image.open(path) as image:
                image.verify()
        except Exception:
            return jsonify({"error": f"Template {template['mode']} rusak atau tidak dapat dibaca. Tidak ada fallback otomatis ke gambar lain."}), 422
        name = normalize_text(data.get('preview_name', 'Contohcontoh ContohContohcontoh ContohContohcontoh'))
        number = normalize_text(data.get('preview_number', '123'))
        context = data.get('settings_context', '__global__' if source == '__sample__' else source)
        if (context != '__global__' and context != source) or (source == '__sample__' and context != '__global__'):
            return jsonify({'error': 'Konteks pengaturan dan template tidak sesuai.'}), 400
        resolved_settings = effective_settings(context)
        draft = data.get('settings', {}).get(kind)
        validate_rendering_settings(kind, draft)
        identity = data.get('preview_identity')
        mode = normalize_type_settings(draft)['mode']
        if identity is not None and (not isinstance(identity, dict) or any(identity.get(key) != value for key, value in
                {'context': context, 'type': kind, 'source': source, 'mode': mode, 'gender': gender}.items())):
            return jsonify({'error': 'Identitas preview tidak sesuai payload.'}), 400
        if identity is not None and (identity.get('emasjid') != (data.get('emasjid') or None) or identity.get('participation_id') != data.get('participation_id')):
            return jsonify({'error': 'Identitas peserta/integrasi preview tidak sesuai.'}), 400
        resolved_settings = merge_render_settings(resolved_settings, {kind: draft})
        source_name = integrated['name'] if integrated else source_display_name(source) if source != '__sample__' else normalize_text(data.get('preview_source_name', 'Contoh Nama Source'))
        image = render_coupon(path, name, number, gender, kind, resolved_settings, editor_layers=True, source_name=source_name)
        try:
            buffered = BytesIO()
            image.save(buffered, format='PNG')
            return jsonify({"image": 'data:image/png;base64,' + base64.b64encode(buffered.getvalue()).decode('ascii'),
                            "rendering": image.render_report,
                            "editor": image.editor_assets,
                            "preview_identity": identity, "settings_context": context, "rendering_mode": mode,
                            "template": {"source": source, "filename": os.path.basename(path), "type": kind,
                                         "gender": gender, "template_mode": template['mode']}})
        finally:
            image.close()
    except RenderingError as e:
        return jsonify({"error": str(e), "rendering": e.report}), 422
    except (ValueError, IntegrationError) as e:
        return jsonify({'error': str(e)}), 400
    except Exception:
        logger.exception("Preview gagal")
        return jsonify({"error": "Preview gagal dirender. Periksa template dan pengaturan; preview sebelumnya tetap tersedia."}), 500


def select_font_path():
    for path in (FONT_PATH, FALLBACK_FONT_PATH):
        if os.path.isfile(path):
            try:
                ImageFont.truetype(path, 12)
                return path
            except Exception:
                logger.warning("Font tidak dapat dimuat: %s", path)
    ImageFont.load_default()
    return ""


def render_coupon(img_path, name, nomor_kupon, gender, kupon_type, settings_data, editor_layers=False, source_name=''):
    name, nomor_kupon = normalize_text(name).title(), normalize_text(nomor_kupon)
    if not name or not nomor_kupon:
        raise RenderingError("Nama dan nomor preview tidak boleh kosong.")
    with Image.open(img_path) as template:
        img = template.convert('RGBA')
    try:
        draw = ImageDraw.Draw(img)
        width, height = img.size
        is_tag = TEMPLATE_TYPES[kupon_type]['category'] == 'Tag'
        padding = 4 if is_tag else 0
        settings = active_render_settings(settings_data.get(kupon_type, {}), gender)
        font_path = select_font_path()
        report = {"width": width, "height": height, "font": os.path.basename(font_path) if font_path else 'Pillow default',
                  "warnings": [], "coordinate_system": "Pillow draw.text origin (pixel)"}
        if font_path != FONT_PATH:
            report['warnings'].append('Font utama tidak tersedia; font fallback digunakan.')
        def layout_text(label, text, size_key, x_key, y_key, max_lines, width_ratio, fallback_size):
            requested = int(settings.get(size_key, fallback_size))
            requested_x, requested_y = int(settings.get(x_key, 50)), int(settings.get(y_key, 50 if label == 'name' else 100))
            x, y = max(0, requested_x), max(0, requested_y)
            centered_name = is_tag and label in ('name', 'number')
            if centered_name:
                x = requested_x
            try:
                for attempt in range(3):
                    available_width = min(int(width * width_ratio), width - 1 - padding - x)
                    if centered_name:
                        available_width = min(int(width * width_ratio), 2 * min(x - padding, width - 1 - padding - x))
                    available_height = height - 1 - padding - y
                    if label == 'name' and not is_tag:
                        layout = fit_kupon_name(draw, text, font_path, requested, available_width,
                                                available_height)
                    else:
                        layout = adjust_font_size(draw, text, font_path, requested, available_width,
                                                  max_lines=max_lines, max_height=available_height, centered=centered_name)
                    box = layout['bbox']
                    dx, dy = max(0, padding - x - box[0]), max(0, padding - y - box[1])
                    if centered_name:
                        dx = 0
                    if not dx and not dy:
                        break
                    x += dx
                    y += dy
                else:
                    raise RenderingError('Bounding box tidak dapat ditempatkan utuh di dalam gambar.')
            except RenderingError as e:
                report['warnings'].append(('Nama' if label == 'name' else 'Nomor') + ': ' + str(e))
                report[label] = {"requested_size": max(10, min(300, requested)), "requested_position": [requested_x, requested_y], "overflow": True}
                raise RenderingError(report['warnings'][-1], report) from e
            bbox = [x + box[0], y + box[1], x + box[2], y + box[3]]
            border = [bbox[0] - padding, bbox[1] - padding, bbox[2] + padding, bbox[3] + padding]
            if not (0 <= border[0] <= border[2] < width and 0 <= border[1] <= border[3] < height):
                raise RenderingError('Bounding box teks atau border keluar dari gambar.', report)
            info = {"requested_size": layout['requested_size'], "actual_size": layout['actual_size'],
                    "requested_position": [requested_x, requested_y], "position": [x, y],
                    "bbox": bbox, "border_bbox": border if is_tag else None,
                    "lines": layout['lines'], "line_count": len(layout['lines']), "overflow": False}
            report[label] = info
            if centered_name:
                info.update(alignment='center', anchor='center-x', max_lines=max_lines, minimum_size=10)
                report['warnings'].append(('Nama' if label == 'name' else 'Nomor') + ' Tag memakai X sebagai titik tengah bounding box setiap baris. Posisi visual dapat bergeser dari anchor kiri versi sebelumnya; koordinat tersimpan tidak diubah.')
            if label == 'name' and not is_tag:
                info.update(alignment='left', anchor='left-x', max_lines=2, minimum_size=KUPON_NAME_MIN_SIZE)
                if len(layout['lines']) > 1:
                    report['warnings'].append('Nama Kupon dibagi menjadi 2 baris untuk menjaga keterbacaan setelah fitting satu baris.')
                if layout.get('emergency_break'):
                    report['warnings'].append('Kata nama Kupon terlalu panjang; pemisahan karakter darurat digunakan tanpa membuang teks.')
            if [x, y] != [requested_x, requested_y]:
                report['warnings'].append(f"Posisi {label} disesuaikan dari ({requested_x}, {requested_y}) ke ({x}, {y}) agar teks/border utuh.")
            if layout['actual_size'] < layout['requested_size']:
                report['warnings'].append(f"Font {label} diperkecil dari {layout['requested_size']}px ke {layout['actual_size']}px agar seluruh teks muat.")
            return layout, x, y
        name_layout, name_x, name_y = layout_text('name', name, 'font_name_size', 'text_x', 'text_y', 3 if is_tag else 1, 0.65 if is_tag else 0.80, 40)
        number_layout, number_x, number_y = layout_text('number', nomor_kupon, 'font_kupon_size', 'kupon_x', 'kupon_y', 1, 1.0, 80)
        texts = [('name', name_layout, name_x, name_y), ('number', number_layout, number_x, number_y)]
        source_config = {**source_text_defaults(kupon_type), **{k: settings[k] for k in SOURCE_FIELDS if k in settings}}
        report['source'] = {'enabled': source_config['source_enabled']}
        if source_config['source_enabled']:
            text = normalize_text(source_name)
            if not text:
                raise RenderingError('Nama Source aktif tetapi nama Source tidak tersedia.', report)
            sx, sy = source_config['source_x'], source_config['source_y']
            alignment = source_config['source_alignment']
            available = (width - 1 - sx) if alignment == 'left' else sx if alignment == 'right' else 2 * min(sx, width - 1 - sx)
            try:
                source_layout = adjust_font_size(draw, text, font_path, source_config['source_font_size'],
                    min(int(width * .9), available), max_lines=2, max_height=height - 1 - sy)
                boxes = [draw.textbbox((0, i * (source_layout['line_height'] + source_layout['spacing'])), line, font=source_layout['font']) for i, line in enumerate(source_layout['lines'])]
                offsets = [-box[0] if alignment == 'left' else -box[2] if alignment == 'right' else -(box[0] + box[2]) / 2 for box in boxes]
                bbox = [min(sx + b[0] + dx for b, dx in zip(boxes, offsets)), sy + min(b[1] for b in boxes),
                        max(sx + b[2] + dx for b, dx in zip(boxes, offsets)), sy + max(b[3] for b in boxes)]
                if not (0 <= bbox[0] <= bbox[2] < width and 0 <= bbox[1] <= bbox[3] < height):
                    raise RenderingError('Bounding box Nama Source keluar dari gambar.')
            except RenderingError as error:
                report['source'] = {'enabled': True, 'overflow': True, 'requested_position': [sx, sy]}
                report['warnings'].append('Nama Source: ' + str(error))
                raise RenderingError(report['warnings'][-1], report) from error
            source_layout['line_offsets'] = offsets
            report['source'] = dict(enabled=True, text=text, requested_size=source_layout['requested_size'], actual_size=source_layout['actual_size'],
                requested_position=[sx, sy], position=[sx, sy], bbox=bbox, border_bbox=None,
                lines=source_layout['lines'], line_count=len(source_layout['lines']), alignment=alignment, overflow=False)
            if source_layout['actual_size'] < source_layout['requested_size']:
                report['warnings'].append('Font Nama Source diperkecil agar seluruh nama muat (maksimal 2 baris).')
            for label in ('name', 'number'):
                other = report[label]['border_bbox'] or report[label]['bbox']
                if max(other[0], bbox[0]) < min(other[2], bbox[2]) and max(other[1], bbox[1]) < min(other[3], bbox[3]):
                    report['warnings'].append('Nama Source dan ' + ('nama peserta' if label == 'name' else 'nomor') + ' berpotensi tumpang tindih; posisi tidak diubah otomatis.')
            texts.append(('source', source_layout, sx, sy))
        name_box = report['name']['border_bbox'] or report['name']['bbox']
        number_box = report['number']['border_bbox'] or report['number']['bbox']
        if max(name_box[0], number_box[0]) < min(name_box[2], number_box[2]) and max(name_box[1], number_box[1]) < min(name_box[3], number_box[3]):
            report['warnings'].append('Bounding box nama dan nomor berpotensi tumpang tindih; posisi tidak diubah otomatis.')
        def png_data(image):
            buffer = BytesIO()
            image.save(buffer, format='PNG')
            return 'data:image/png;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')
        assets = {'background': png_data(img), 'layers': {}} if editor_layers else None
        for label, layout, x, y in texts:
            color = source_config['source_color'] if label == 'source' else settings.get(label + '_color', settings.get('text_color', '#000000'))
            layer = Image.new('RGBA', img.size, (0, 0, 0, 0)) if editor_layers else None
            layer_draw = ImageDraw.Draw(layer) if layer is not None else None
            for index, line in enumerate(layout['lines']):
                line_x = x + layout.get('line_offsets', [0] * len(layout['lines']))[index]
                draw.text((line_x, y + index * (layout['line_height'] + layout['spacing'])), line, fill=color, font=layout['font'])
                if layer_draw is not None:
                    layer_draw.text((line_x, y + index * (layout['line_height'] + layout['spacing'])), line, fill=color, font=layout['font'])
            if layer is not None:
                assets['layers'][label] = png_data(layer)
                layer.close()
        # Bounding boxes are editor/collision metadata only; never paint them into PNGs.
        result = img.convert('RGB')
        result.render_report = report
        if editor_layers:
            result.editor_assets = assets
        return result
    finally:
        img.close()


def job_issue(job, status, reason):
    job['status'] = status
    job['reason'] = reason


def participant_filename(number, name):
    filename_number = (number.lstrip('0') or '0') if re.fullmatch(r'[0-9]+', number) else number
    safe_name = re.sub(r'[\\/*?:"<>|]', '', name)
    return f'{filename_number}_{safe_name}.png'


def build_generate_plan(sources, kupon_types, settings_data):
    jobs, scopes, validation, parsed = [], [], [], {}
    for source in sources:
        source_dir = os.path.join(SOURCES_FOLDER, source)
        source_settings = effective_settings(source, settings_data)
        for kind in kupon_types:
            groups = TEMPLATE_TYPES.get(kind, {}).get('groups', ())
            scope = {"source": source, "type": kind, "group": ' + '.join(groups),
                     "group_counts": {}, "issues": [], "setup_failed": False, "not_applicable": False}
            scopes.append(scope)
            if kind not in RENDER_TYPES or kind not in source_profile(source)['active_types']:
                scope.update(not_applicable=True, issues=[{"reason": "Tidak berlaku: jenis tidak aktif pada Source ini."}])
                continue
            if not os.path.isdir(source_dir):
                scope.update(setup_failed=True, issues=[{"reason": "Direktori sumber tidak ditemukan."}])
                continue
            combined_records = []
            for group in groups:
                key = (source, group)
                data_file = os.path.join(source_dir, f"data_{group.lower()}.txt")
                if key not in parsed:
                    try:
                        parsed[key] = participant_adapter.read_manual(data_file)
                    except Exception:
                        logger.exception("TXT tidak dapat dibaca: %s", data_file)
                        parsed[key] = (None, "File TXT tidak tersedia atau tidak dapat dibaca.")
                    if parsed[key][0] is not None:
                        validation.append({"source": source, "group": group, "data_file": data_file, "report": parsed[key][1]})
                records, report = parsed[key]
                scope['group_counts'][group] = len(records) if records is not None else 0
                if records is None:
                    scope['setup_failed'] = True
                    scope['issues'].append({'group': group, 'data_file': data_file, 'reason': report})
                    continue
                combined_records.extend((record, line, group, data_file) for record, line in zip(records, report['record_lines']))
            kupon_path = os.path.join(source_dir, kind)
            output_folder = os.path.join(kupon_path, "Output")
            scope['valid_input'] = len(combined_records)
            for record, line, group, data_file in combined_records:
                number, name, gender = record
                target = os.path.join(output_folder, participant_filename(number, name))
                template = resolve_template(source, kind, gender)
                job = {"source": source, "source_name": source_display_name(source), "type": kind, "line": line, "number": number,
                       "name": name, "gender": gender, "group": group, "data_file": data_file,
                       "target": target, "status": "PENDING", "reason": "",
                       "template": template['path'] if template else None,
                       "template_mode": template['mode'] if template else None,
                       "template_snapshot": None,
                       "effective_settings": {kind: source_settings.get(kind, {})},
                       "snapshot": None}
                jobs.append(job)
                if kind not in source_settings:
                    job_issue(job, "SKIPPED", "Pengaturan jenis tidak tersedia.")
                elif not os.path.isdir(kupon_path):
                    job_issue(job, "SKIPPED", "Jenis template tidak tersedia pada sumber ini.")
                elif template is None:
                    job_issue(job, "SKIPPED", "Template belum lengkap: gambar universal atau legacy sesuai gender tidak tersedia.")
    by_target = {}
    for job in jobs:
        key = os.path.normcase(os.path.abspath(job['target'])).casefold()
        by_target.setdefault(key, []).append(job)
    collisions = []
    for group in by_target.values():
        if len(group) > 1:
            collisions.append({"target": group[0]['target'], "records": [
                {k: j[k] for k in ('source', 'type', 'group', 'data_file', 'line', 'number', 'name', 'gender', 'target')} for j in group]})
            for job in group:
                job_issue(job, "SKIPPED", "Benturan filename dalam batch; seluruh record pada target ini dilewati.")
    checked_templates = {}
    for job in jobs:
        if job['status'] != 'PENDING':
            continue
        template = job['template']
        if template not in checked_templates:
            try:
                version = template_fingerprint(template)
                with Image.open(template) as image:
                    image.verify()
                if template_fingerprint(template) != version:
                    raise RuntimeError("Template berubah selama preflight.")
                checked_templates[template] = {"version": version, "error": None}
            except Exception:
                checked_templates[template] = {"version": None,
                    "error": f"Template {job['template_mode']} rusak, berubah saat diperiksa, atau tidak dapat dibaca. Tidak ada fallback otomatis."}
        if checked_templates[template]['error']:
            job_issue(job, 'FAILED', checked_templates[template]['error'])
            continue
        job['template_snapshot'] = checked_templates[template]['version']
        folder = os.path.dirname(job['target'])
        try:
            if (os.path.exists(folder) and not os.path.isdir(folder)) or not os.access(folder if os.path.isdir(folder) else os.path.dirname(folder), os.W_OK):
                raise OSError("Output tidak dapat digunakan")
            if os.path.isdir(job['target']):
                raise OSError("Target merupakan direktori")
            job['snapshot'] = file_snapshot(job['target'])
        except Exception:
            job_issue(job, 'FAILED', "Target output tidak dapat digunakan.")
    existing = [j['target'] for j in jobs if j['status'] == 'PENDING' and j['snapshot'] is not None]
    token_data = {"jobs": jobs, "scopes": scopes, "settings": settings_data, "validation": validation}
    token = hashlib.sha256(json.dumps(token_data, sort_keys=True, ensure_ascii=True).encode('utf-8')).hexdigest()
    return {"jobs": jobs, "scopes": scopes, "validation": validation,
            "collisions": collisions, "overwrite_targets": existing, "confirmation_token": token}


def generate_result(plan, sources, kinds, started, phase='GENERATE', error=None):
    jobs = plan['jobs']
    reports = [item['report'] for item in plan['validation']]
    written = {os.path.normcase(os.path.abspath(j['target'])): j for j in jobs if j['status'] == 'SUCCESS'}
    summary = {"sources_selected": len(sources), "types_selected": len(kinds),
               "records_input": sum(r['total_rows'] for r in reports),
               "records_valid": sum(r['valid_rows'] for r in reports),
               "records_invalid": sum(r['invalid_rows'] for r in reports),
               "render_jobs": len(jobs), "generated_records": sum(j['status'] == 'SUCCESS' for j in jobs),
               "generated_files": len(written), "skipped_items": sum(j['status'] == 'SKIPPED' for j in jobs),
               "failed_items": sum(j['status'] == 'FAILED' for j in jobs),
               "pending_items": sum(j['status'] == 'PENDING' for j in jobs),
               "new_files": sum(j['snapshot'] is None for j in written.values()),
               "updated_files": sum(j['snapshot'] is not None for j in written.values()),
               "filename_collisions": len(plan['collisions']),
               "scope_failures": sum(scope['setup_failed'] for scope in plan['scopes']),
               "render_warnings": sum(len(job.get('warnings', [])) for job in jobs),
               "duration_seconds": round(time.perf_counter() - started, 3)}
    problems = summary['skipped_items'] + summary['failed_items'] + summary['scope_failures'] + summary['records_invalid']
    if summary['generated_records']:
        status = 'PARTIAL' if problems or error else 'SUCCESS'
    elif phase == 'PREFLIGHT' and summary['pending_items']:
        status = 'READY'
    elif summary['failed_items'] or summary['skipped_items'] or summary['scope_failures'] or error:
        status = 'FAILED'
    else:
        status = 'EMPTY'
    messages = {"SUCCESS": "Seluruh pekerjaan generate berhasil.", "PARTIAL": "Generate selesai dengan sebagian item gagal atau dilewati.",
                "FAILED": "Generate gagal; tidak ada file PNG berhasil ditulis.", "EMPTY": "Tidak ada data valid untuk diproses.",
                "READY": "Preflight selesai; pekerjaan siap diproses."}
    generation = []
    for scope in plan['scopes']:
        selected = [j for j in jobs if j['source'] == scope['source'] and j['type'] == scope['type']]
        generation.append({**scope, "valid_input": scope.get('valid_input', 0),
                           "generated_records": sum(j['status'] == 'SUCCESS' for j in selected),
                           "generated_files": len({j['target'] for j in selected if j['status'] == 'SUCCESS'}),
                           "skipped_records": sum(j['status'] == 'SKIPPED' for j in selected),
                           "failed_records": sum(j['status'] == 'FAILED' for j in selected),
                           "items": selected})
    result = {"phase": phase, "status": status, "message": messages[status], "summary": summary,
              "manifest_status": 'PUBLISHED' if written and all(j.get('manifest_published') for j in written.values()) else 'NOT_PUBLISHED',
              "participants_by_group": {group: sum(item['report']['valid_rows'] for item in plan['validation'] if item['group'] == group)
                                        for group in ('Dhuafa', 'Yatim')},
              "files": [j['target'] for j in written.values()], "validation": plan['validation'],
              "generation": generation, "collisions": plan['collisions'],
              "requires_overwrite": bool(plan['overwrite_targets']), "overwrite_targets": plan['overwrite_targets'],
              "confirmation_token": plan['confirmation_token']}
    if error:
        result['error'] = error
    return result


def render_generation_job(job):
    def verify_source_name():
        if (job.get('data_origin') != 'emasjid' and active_render_settings(job['effective_settings'][job['type']], job['gender']).get('source_enabled')
                and source_display_name(job['source']) != job.get('source_name')):
            raise RuntimeError('Nama Source berubah sejak preflight; jalankan preflight ulang.')
    verify_source_name()
    if template_fingerprint(job['template']) != job['template_snapshot']:
        raise RuntimeError("Template berubah sejak preflight. Jalankan preflight dan konfirmasi ulang.")
    if effective_settings(job['source']).get(job['type'], {}) != job['effective_settings'][job['type']]:
        raise RuntimeError('Pengaturan berubah sejak preflight; jalankan preflight ulang.')
    job['font_snapshot'] = generation_font_snapshot()
    image = render_coupon(job['template'], job['name'], job['number'], job['gender'], job['type'], job['effective_settings'], source_name=job.get('source_name', ''))
    try:
        verify_source_name()
        if generation_font_snapshot() != job['font_snapshot']:
            raise RuntimeError('Font berubah selama rendering; PNG tidak disimpan. Jalankan Generate ulang.')
        if effective_settings(job['source']).get(job['type'], {}) != job['effective_settings'][job['type']]:
            raise RuntimeError('Pengaturan berubah selama rendering; PNG tidak disimpan. Jalankan preflight ulang.')
        if template_fingerprint(job['template']) != job['template_snapshot']:
            raise RuntimeError("Template berubah selama rendering. PNG tidak disimpan; jalankan preflight ulang.")
        os.makedirs(os.path.dirname(job['target']), exist_ok=True)
        atomic_write(job['target'], lambda path: image.save(path, format='PNG'),
                     expected=job['snapshot'], check_expected=True)
        job['rendering'] = image.render_report
        job['warnings'] = image.render_report['warnings']
        job_issue(job, 'SUCCESS', 'PNG berhasil ditulis.')
        return image
    except Exception:
        image.close()
        raise


@app.route('/api/generate_coupons', methods=['POST'])
def generate_coupons():
    if request.headers.get('X-Export-Progress') == 'stream':
        return stream_operation(execute_generate_coupons, 'generate')
    return execute_generate_coupons()


def execute_generate_coupons():
    export_progress('Validasi data dan template')
    data = request.get_json(silent=True)
    if isinstance(data, dict) and data.get('data_mode') == 'emasjid':
        return emasjid_generation.handle(data)
    if isinstance(data, dict) and isinstance(data.get('kupon_types'), list) and any(kind not in RENDER_TYPES for kind in data['kupon_types']):
        return jsonify({'status': 'FAILED', 'error': 'Jenis generate tidak dikenal.'}), 400
    if not isinstance(data, dict) or not all(isinstance(data.get(key), list) and data[key]
            and all(isinstance(value, str) for value in data[key]) for key in ('sources', 'kupon_types')) or not isinstance(data.get('settings'), dict):
        return jsonify({"status": "FAILED", "error": "Pilih sumber, jenis, dan pengaturan yang valid."}), 400
    if not generate_lock.acquire(blocking=False):
        return jsonify({"status": "FAILED", "error": "Generate lain masih berjalan. Tunggu hingga selesai.", "code": "BUSY"}), 409
    started = time.perf_counter()
    sources, kinds = list(dict.fromkeys(data['sources'])), list(dict.fromkeys(data['kupon_types']))
    plan = None
    try:
        plan = build_generate_plan(sources, kinds, load_settings(strict=True))
        if data.get('mode') == 'preflight':
            return jsonify(generate_result(plan, sources, kinds, started, 'PREFLIGHT')), 200
        changed = data.get('confirmation_token') and data['confirmation_token'] != plan['confirmation_token']
        if changed or (plan['overwrite_targets'] and (data.get('overwrite') is not True or not data.get('confirmation_token'))):
            result = generate_result(plan, sources, kinds, started, 'PREFLIGHT',
                                     "Rencana berubah; ulangi preflight dan konfirmasi." if changed else "Persetujuan overwrite diperlukan sebelum generate ulang.")
            result['status'] = 'FAILED'
            result['code'] = 'PLAN_CHANGED' if changed else 'OVERWRITE_REQUIRED'
            return jsonify(result), 409
        pending_count = sum(job['status'] == 'PENDING' for job in plan['jobs'])
        processed = 0
        export_progress('Persiapan rendering', advance=1, total_work=pending_count + 3, files_done=0, files_total=pending_count)
        for job in plan['jobs']:
            if job['status'] != 'PENDING':
                continue
            image = None
            try:
                export_progress('Generate PNG Kupon' if job['type'].startswith('Kupon') else 'Generate PNG Name Tag', source=job.get('source_name', job['source']), output_type=job['type'])
                image = render_generation_job(job)
            except Exception as e:
                logger.exception("Generate item gagal: %s", job['target'])
                if isinstance(e, RenderingError):
                    job['rendering'] = e.report
                    job['warnings'] = e.report.get('warnings', [])
                job_issue(job, 'FAILED', "Rendering atau penyimpanan PNG gagal: " + str(e))
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    raise RuntimeError("Ruang penyimpanan habis; batch dihentikan secara terkontrol.") from e
            finally:
                if image is not None:
                    image.close()
                processed += 1
                export_progress('Verifikasi hasil PNG', advance=1, files_done=processed, files_total=pending_count, source=job.get('source_name', job['source']), output_type=job['type'])
        export_progress('Publikasi output dan manifest')
        update_generation_manifests(plan['jobs'])
        export_progress('Verifikasi publikasi manifest', advance=1)
        result = generate_result(plan, sources, kinds, started)
        return jsonify(result), 422 if result['status'] == 'FAILED' else 200
    except Exception as e:
        logger.exception("Batch generate dihentikan")
        if plan is not None:
            for job in plan['jobs']:
                if job['status'] == 'PENDING':
                    job_issue(job, 'FAILED', 'Tidak diproses karena batch dihentikan: ' + str(e))
            result = generate_result(plan, sources, kinds, started, error=str(e))
            return jsonify(result), 200 if result['status'] == 'PARTIAL' else 500
        return jsonify({"status": "FAILED", "error": "Preflight gagal. Tidak ada rendering dijalankan."}), 500
    finally:
        generate_lock.release()


@app.route('/api/generate_pdf', methods=['POST'])
def generate_pdf():
    if request.headers.get('X-Export-Progress') == 'stream':
        return stream_operation(execute_generate_pdf, 'generate')
    return execute_generate_pdf()


def execute_generate_pdf():
    started = time.perf_counter()
    export_progress('Validasi data laporan PDF')
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('source_name'), str) or not data['source_name']:
            return jsonify({"status": "FAILED", "error": "Pilih sumber laporan terlebih dahulu."}), 400
        source_name = data['source_name']
        source_dir = os.path.join(SOURCES_FOLDER, source_name)
        if not os.path.isdir(source_dir):
            return jsonify({"status": "FAILED", "error": "Direktori sumber laporan tidak ditemukan."}), 404
        pdf_path = os.path.join(source_dir, f"Auto_Generate_Laporan_{source_name}.pdf")

        font_path = FONT_PATH if os.path.exists(FONT_PATH) else FALLBACK_FONT_PATH
        try:
            pdfmetrics.registerFont(TTFont('SourceSansPro', font_path))
            font_name = 'SourceSansPro'
        except:
            font_name = 'Helvetica'

        styles = getSampleStyleSheet()
        elements = []
        validation = []
        issues = []
        valid_total = 0
        report_people = set()
        report_pages = 0

        elements.append(Paragraph(f"Data Sumber: {source_name}", styles['Title']))
        elements.append(Spacer(1, 20))

        for group in source_profile(source_name)['groups']:
            data_file = os.path.join(source_dir, f"data_{group.lower()}.txt")
            if not os.path.isfile(data_file):
                issues.append({"group": group, "reason": "File TXT laporan tidak tersedia."})
                continue
            try:
                records, report = participant_adapter.read_manual(data_file)
            except Exception:
                logger.exception("Data laporan tidak dapat dibaca")
                issues.append({"group": group, "reason": "File TXT laporan tidak dapat dibaca."})
                continue
            valid_total += len(records)
            report_people.update((group, str(number), name, gender.lower()) for number, name, gender in records)
            l_count = sum(record[2] == 'l' for record in records)
            p_count = sum(record[2] == 'p' for record in records)
            table_data = [[number, name, gender.upper()] for number, name, gender in records]
            validation.append({"source": source_name, "group": group, "report": report})
            elements.append(Paragraph(f"Grup: {group}", styles['Heading2']))
            elements.append(Paragraph(f"Total: {l_count + p_count} | L: {l_count} | P: {p_count}", styles['Normal']))
            elements.append(Spacer(1, 10))

            if table_data:
                table_data = [["No", "Nama", "Jenis Kelamin"]] + table_data
                table = Table(table_data, colWidths=[2*cm, 10*cm, 4*cm])
                table.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (-1, 0), colors.lightgrey),
                    ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
                    ('FONTNAME', (0, 0), (-1, -1), font_name),
                    ('FONTSIZE', (0, 0), (-1, -1), 9),
                    ('ALIGN', (0, 0), (0, -1), 'CENTER'),
                ]))
                elements.append(table)
                elements.append(Spacer(1, 15))

        if not valid_total:
            status = 'FAILED' if issues else 'EMPTY'
            return jsonify({"status": status, "message": "Laporan tidak dibuat karena tidak ada data valid.",
                            "error": "TXT laporan tidak tersedia atau tidak dapat dibaca." if issues else None,
                            "validation": validation, "issues": issues}), 422 if issues else 200
        status = 'PARTIAL' if issues or any(item['report']['invalid_rows'] for item in validation) else 'SUCCESS'
        def write_pdf(path):
            nonlocal report_pages
            doc = SimpleDocTemplate(path, pagesize=A4)
            doc.build(elements)
            report_pages = doc.page
        export_progress('Penyusunan laporan PDF', total_work=3, advance=1, files_done=0, files_total=1, source=source_name, output_type='Laporan PDF')
        atomic_write(pdf_path, write_pdf)
        export_progress('Publikasi laporan PDF selesai', advance=1, files_done=1, files_total=1)
        if wants_json_download():
            with open(pdf_path, 'rb') as f:
                encoded_pdf = base64.b64encode(f.read()).decode('ascii')
            return jsonify({"status": status, "pdf": encoded_pdf, "download_name": f"Auto_Generate_Laporan_{source_name}.pdf",
                            "validation": validation, "issues": issues, "phase": "GENERATE", "report_only": True,
                            "publication_confirmed": True, "source_name": source_name,
                            "report_unique_participants": len(report_people), "report_pdf_pages": report_pages,
                            "output_folder": source_dir, "duration_seconds": round(time.perf_counter() - started, 3)})
        response = validation_download(send_file(pdf_path, as_attachment=True,
                                       download_name=f"Auto_Generate_Laporan_{source_name}.pdf"), validation)
        response.headers['X-Result-Status'] = status
        return response
    except Exception as e:
        logger.exception("Pembuatan atau pengiriman laporan gagal")
        return jsonify({"status": "FAILED", "error": "Pembuatan atau pengiriman laporan gagal. File sebelumnya tidak dihapus."}), 500


@app.route('/api/statistics', methods=['POST'])
def statistics():
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(error='Payload statistik tidak valid.'), 400
        mode = data.get('data_mode', 'manual')
        return jsonify(participant_adapter.statistics(mode, data.get('year')))
    except IntegrationError as error:
        return jsonify(error=str(error), code=error.code), error.status
    except Exception:
        return jsonify(error='Statistik tidak dapat dibaca; tidak ada fallback otomatis.'), 409


def parse_data_file(file_path):
    records, _ = participant_adapter.read_manual(file_path)
    return (sum(record[2] == 'l' for record in records),
            sum(record[2] == 'p' for record in records),
            [[number, name, gender.upper()] for number, name, gender in records])


# Export uses original generated PNGs; it never invokes the renderer.
EXPORT_FOLDER = os.path.join(DEFAULT_BASE_DIR, 'Export')
EXPORT_OUTPUTS = {
    'kupon_png': ('Kupon', 'KuponGabungan'), 'tag_png': ('Tag', 'TagGabungan'),
    'kupon_pdf': ('Kupon', os.path.join('PDF', 'KuponGabungan.pdf')),
    'tag_pdf': ('Tag', os.path.join('PDF', 'TagGabungan.pdf')),
}
export_lock = threading.Lock()


def natural_sort_key(value):
    return tuple((0, int(part)) if part.isdigit() else (1, part.casefold())
                 for part in re.split(r'([0-9]+)', str(value)) if part)


def export_sort_key(record):
    number = record['number']
    primary = (0, int(number), ()) if re.fullmatch(r'[0-9]+', number) else (1, 0, natural_sort_key(number))
    return primary + (natural_sort_key(record['source']), record['group'], record['name'].casefold(), record['type'], record['path'])


def export_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()


def generation_signature(record, config, template_sha, font_sha):
    fields = signature_render_settings(config, record['gender'].lower(), record['type'])
    if TEMPLATE_TYPES[record['type']]['category'] == 'Tag':
        fields = {**fields, 'tag_border_renderer': 'center-number-v2'}
    source = {}
    if fields.get('source_enabled'):
        source['rendered_source_name'] = record.get('source_name') if record.get('data_origin') == 'emasjid' else source_display_name(record['source'])
    if record.get('data_origin') == 'emasjid':
        return provenance_signature(record, record['type'], fields, template_sha, font_sha)
    return export_digest({**{key: record[key] for key in ('source', 'type', 'group', 'number', 'name', 'gender')},
                          **source, 'settings': fields,
                          'template': template_sha, 'font': font_sha, 'renderer': 'left2-center3-v1'})


def generation_font_snapshot():
    path = select_font_path()
    return {'path': path, 'version': template_fingerprint(path) if path else {'sha256': 'Pillow-default'}}


def update_generation_manifests(jobs):
    """One atomic sidecar update per Output folder, after successful PNG writes."""
    folders = {}
    for job in jobs:
        if job['status'] == 'SUCCESS':
            folders.setdefault(os.path.dirname(job['target']), []).append(job)
    if not folders:
        return
    for folder, entries in folders.items():
        try:
            path = os.path.join(folder, '.generate_manifest.json')
            version = file_snapshot(path)
            manifest = {'version': 1, 'files': {}}
            if version:
                try:
                    with open(path, encoding='utf-8') as file:
                        previous = json.load(file)
                    if previous.get('version') == 1 and isinstance(previous.get('files'), dict):
                        manifest = previous
                except (OSError, ValueError, AttributeError):
                    pass
            for job in entries:
                manifest['files'][os.path.basename(job['target'])] = {
                    'signature': generation_signature(job, job['effective_settings'][job['type']], job['template_snapshot']['sha256'], job['font_snapshot']['version']['sha256']),
                    'sha256': template_fingerprint(job['target'])['sha256']}
            atomic_write(path, lambda target, value=manifest: write_export_json(target, value), expected=version, check_expected=True)
            for job in entries:
                job['manifest_published'] = True
        except Exception:
            logger.exception('Manifest Generate tidak dapat diperbarui: %s', folder)
            for job in entries:
                job['manifest_published'] = False
                job.setdefault('warnings', []).append('PNG tersimpan; manifest tidak diperbarui. Export akan memvalidasi ulang dan dapat meminta Generate ulang.')


def write_export_json(path, value):
    with open(path, 'w', encoding='utf-8') as file:
        json.dump(value, file, ensure_ascii=False, indent=2)


def export_contained(path, root):
    return os.path.commonpath([os.path.realpath(path), os.path.realpath(root)]) == os.path.realpath(root)


def export_target_snapshot(path):
    if not os.path.exists(path):
        return None
    if os.path.islink(path) or not export_contained(path, DEFAULT_BASE_DIR):
        raise ValueError('Path export mengarah keluar workspace atau berupa link.')
    if os.path.isfile(path):
        return template_fingerprint(path)
    files = []
    for folder, directories, names in os.walk(path):
        if any(os.path.islink(os.path.join(folder, name)) or not export_contained(os.path.join(folder, name), path) for name in directories + names):
            raise ValueError('Folder export mengandung link atau path di luar folder.')
        files.extend((os.path.relpath(os.path.join(folder, name), path), template_fingerprint(os.path.join(folder, name))) for name in sorted(names))
    return {'files': sorted(files), 'directories': sorted(os.path.relpath(folder, path) for folder, _, _ in os.walk(path))}


def export_gap_ranges(records):
    values = sorted({int(r['number']) for r in records if re.fullmatch(r'[0-9]+', r['number'])})
    return [{'from': a + 1, 'to': b - 1} for a, b in zip(values, values[1:]) if b - a > 1][:100]


def build_export_plan(sources, outputs):
    export_progress('Validasi manifest')
    verified_png = 0
    records, issues, fingerprints, inventory = [], [], [], []
    categories = {EXPORT_OUTPUTS[key][0] for key in outputs}
    global_settings = load_settings(strict=True)
    font = select_font_path()
    font_sha = template_fingerprint(font)['sha256'] if font else 'Pillow-default'
    for source in sorted(sources, key=natural_sort_key):
        folder = managed_source_path(source)
        if not os.path.isdir(folder) or not export_contained(folder, SOURCES_FOLDER):
            raise ValueError('Source tidak tersedia: ' + source)
        profile = source_profile(source)
        active = set(profile['active_types']) & set(active_source_types(profile['groups'], profile['tag_mode']))
        metadata = os.path.join(folder, 'source.json')
        fingerprints.append((source, profile))
        if profile['metadata_error']:
            issues.append({'source': source, 'status': 'INVALID_METADATA', 'reason': profile['metadata_error']})
        config = effective_settings(source, global_settings)
        parsed, templates = {}, {}
        for kind in RENDER_TYPES:
            if TEMPLATE_TYPES[kind]['category'] not in categories:
                continue
            output = os.path.join(folder, kind, 'Output')
            expected = set()
            if kind in active:
                manifest_path = os.path.join(output, '.generate_manifest.json')
                manifest, manifest_error = None, False
                if os.path.isfile(manifest_path):
                    try:
                        with open(manifest_path, encoding='utf-8') as file:
                            manifest = json.load(file)
                        if manifest.get('version') != 1 or not isinstance(manifest.get('files'), dict):
                            raise ValueError('Manifest tidak valid')
                    except (OSError, ValueError, AttributeError):
                        manifest, manifest_error = None, True
                fingerprints.append((manifest_path, file_snapshot(manifest_path), manifest, manifest_error))
                for group in TEMPLATE_TYPES[kind]['groups']:
                    data_path = os.path.join(folder, 'data_' + group.lower() + '.txt')
                    if group not in parsed:
                        try:
                            data_version = template_fingerprint(data_path)
                            data_records, report = participant_adapter.read_manual(data_path)
                            if template_fingerprint(data_path) != data_version:
                                raise RuntimeError('TXT berubah saat dibaca.')
                            parsed[group] = (data_records, report, data_version)
                            fingerprints.append((data_path, data_version))
                            if report['invalid_rows']:
                                issues.append({'source': source, 'group': group, 'status': 'INVALID_DATA', 'reason': f"{report['invalid_rows']} baris tidak valid", 'report': report})
                        except Exception as error:
                            parsed[group] = ([], {}, None)
                            issues.append({'source': source, 'group': group, 'status': 'DATA_UNAVAILABLE', 'reason': str(error)})
                    for number, name, gender in parsed[group][0]:
                        filename = participant_filename(number, name)
                        path = os.path.join(output, filename)
                        record = dict(source=source, group=group, type=kind, number=number, name=name, gender=gender,
                                      filename=filename, path=path, category=TEMPLATE_TYPES[kind]['category'], status='AVAILABLE', verification='manifest')
                        records.append(record)
                        expected.add(filename.casefold())
                        try:
                            if os.path.basename(filename) != filename or re.search(r'[\\/:]', filename) or not export_contained(path, folder) or os.path.islink(path):
                                record['status'] = 'INVALID_FILENAME'
                                continue
                            if not os.path.isfile(path):
                                record['status'] = 'MISSING'
                                continue
                            version = template_fingerprint(path)
                            export_progress('Verifikasi PNG', source=source, output_type=kind)
                            with Image.open(path) as image:
                                if image.format != 'PNG':
                                    raise ValueError('Bukan PNG')
                                image.verify()
                            with Image.open(path) as image:
                                image.load()
                                record['pixels'] = list(image.size)
                            record['sha256'] = version['sha256']
                            verified_png += 1
                            export_progress('Verifikasi PNG', files_done=verified_png, files_total=0)
                            if template_fingerprint(path) != version:
                                raise ValueError('PNG berubah saat dibaca')
                            template_key = (kind, gender)
                            if template_key not in templates:
                                template = resolve_template(source, kind, gender)
                                templates[template_key] = (template, template_fingerprint(template['path']) if template else None)
                            template, template_version = templates[template_key]
                            fingerprints.append((kind, gender, config.get(kind), template_version))
                            if not template or manifest_error:
                                record['status'] = 'UNVERIFIED'
                            elif manifest is not None:
                                entry = manifest['files'].get(filename)
                                signature = generation_signature(record, config[kind], template_version['sha256'], font_sha)
                                if not entry or entry.get('sha256') != version['sha256'] or entry.get('signature') != signature:
                                    record['status'] = 'STALE'
                            else:
                                record['verification'] = 'legacy_timestamp'
                                inputs = [data_path, template['path'], SETTINGS_FILE] + ([metadata] if os.path.isfile(metadata) else [])
                                if any(os.stat(item).st_mtime_ns > version['mtime_ns'] for item in inputs):
                                    record['status'] = 'STALE'
                                else:
                                    issues.append({**record, 'status': 'LEGACY_UNVERIFIED', 'reason': 'PNG tanpa manifest: nama, file, data aktif dan waktu diperiksa; riwayat rendering tidak dapat dibuktikan. Generate ulang untuk verifikasi penuh.'})
                        except Exception as error:
                            record.update(status='CORRUPT', reason=str(error))
            if os.path.isdir(output):
                if not export_contained(output, folder):
                    raise ValueError('Output mengarah keluar Source: ' + source)
                for name in sorted(os.listdir(output)):
                    if name.lower().endswith('.png') and (kind not in active or name.casefold() not in expected):
                        inventory.append({'source': source, 'type': kind, 'path': os.path.join(output, name),
                                          'status': 'INACTIVE_TYPE' if kind not in active else 'OBSOLETE_OUTPUT'})
    # One physical output cannot attest two input rows. Distinct source paths may share a PDF filename.
    by_origin = {}
    for record in records:
        by_origin.setdefault(os.path.abspath(record['path']).casefold(), []).append(record)
    for group in by_origin.values():
        if len(group) > 1:
            for record in group:
                record['status'] = 'SOURCE_COLLISION'
    records.sort(key=export_sort_key)
    collisions = []
    for category in sorted(categories):
        targets = {}
        for record in records:
            if record['category'] == category:
                targets.setdefault(record['filename'].casefold(), []).append(record)
        collisions.extend({'category': category, 'filename': group[0]['filename'], 'records': group} for group in targets.values() if len(group) > 1)
    artifacts = []
    for key in outputs:
        category, relative = EXPORT_OUTPUTS[key]
        available = [r for r in records if r['category'] == category and r['status'] == 'AVAILABLE']
        blocked = key.endswith('_png') and any(c['category'] == category for c in collisions)
        target = os.path.join(EXPORT_FOLDER, relative)
        if not export_contained(target, DEFAULT_BASE_DIR):
            raise ValueError('Direktori Export mengarah keluar workspace.')
        prior = export_target_snapshot(target)
        artifacts.append({'key': key, 'target': target, 'count': len(available), 'pages': math.ceil(len(available) / (9 if category == 'Kupon' else 6)) if key.endswith('_pdf') else 0,
                          'status': 'BLOCKED_COLLISION' if blocked else 'READY' if available else 'EMPTY', 'previous': prior})
    missing = sum(r['status'] == 'MISSING' for r in records)
    skipped = sum(r['status'] != 'AVAILABLE' for r in records) + len(inventory)
    legacy = sum(r['status'] == 'AVAILABLE' and r['verification'] != 'manifest' for r in records)
    ready = [a for a in artifacts if a['status'] == 'READY']
    partial = bool(skipped or collisions or issues or legacy)
    status = ('PARTIAL' if partial else 'READY') if ready else ('EMPTY' if not records and not issues else 'BLOCKED')
    summary = dict(sources=len(sources), kupon_available=sum(r['category']=='Kupon' and r['status']=='AVAILABLE' for r in records),
                   tag_available=sum(r['category']=='Tag' and r['status']=='AVAILABLE' for r in records), missing=missing, skipped=skipped,
                   collisions=len(collisions), legacy_unverified=legacy, copied=0, kupon_pages=0, tag_pages=0, duration_seconds=0)
    plan = dict(phase='PREFLIGHT', status=status, complete=not partial, sources=sources, outputs=outputs, records=records,
                issues=issues, excluded_outputs=inventory, collisions=collisions, artifacts=artifacts, summary=summary,
                missing_numbers={cat: export_gap_ranges([r for r in records if r['category']==cat]) for cat in sorted(categories)},
                requires_overwrite=any(a['previous'] is not None for a in ready), output_folder=EXPORT_FOLDER)
    plan['confirmation_token'] = export_digest([sources, outputs, records, fingerprints, font_sha, inventory, artifacts, issues])
    return plan


def print_pdf_layout(category):
    """Existing V2.9 A4 geometry shared with export provenance."""
    page = (A4[1], A4[0]) if category == 'Kupon' else A4
    columns, rows = (3, 3) if category == 'Kupon' else (2, 3)
    margin, gutter = .9 * cm, .25 * cm
    width = (page[0] - 2 * margin - (columns - 1) * gutter) / columns
    height = (page[1] - 2 * margin - (rows - 1) * gutter) / rows
    return dict(page=page, columns=columns, rows=rows, margin=margin, gutter=gutter, width=width, height=height)


def write_print_pdf(path, records, category):
    """Scale only physical placement; embed original image pixels without resampling."""
    if not records:
        return 0
    layout = print_pdf_layout(category)
    page, columns, rows, margin, gutter, width, height = (layout[k] for k in ('page', 'columns', 'rows', 'margin', 'gutter', 'width', 'height'))
    pdf = canvas.Canvas(path, pagesize=page, pageCompression=1)
    ordered = sorted(records, key=export_sort_key)
    written_pages = 1
    for index, record in enumerate(ordered):
        export_progress('Penyusunan PDF', source=record.get('source_name', record['source']), output_type=record['type'])
        if index and index % (columns * rows) == 0:
            pdf.showPage()
            written_pages += 1
        slot = index % (columns * rows)
        col, row = slot % columns, slot // columns
        reader = ImageReader(record['path'])
        iw, ih = reader.getSize()
        scale = min(width / iw, height / ih)
        w, h = iw * scale, ih * scale
        x = margin + col * (width + gutter) + (width - w) / 2
        y = page[1] - margin - row * (height + gutter) - height + (height - h) / 2
        pdf.drawImage(reader, x, y, width=w, height=h, mask='auto')
        export_progress('Penyusunan PDF', advance=1, files_done=index + 1, files_total=len(ordered))
    pdf.save()
    return written_pages


def stage_export_artifact(staged, records, key, category):
    stage_name = 'Penggabungan PNG' if key.endswith('_png') else 'Penyusunan PDF'
    export_progress(stage_name, files_done=0, files_total=len(records))
    if key.endswith('_png'):
        os.mkdir(staged)
        for index, record in enumerate(records):
            export_progress(stage_name, source=record.get('source_name', record['source']), output_type=record['type'])
            target = os.path.join(staged, record['filename'])
            shutil.copyfile(record['path'], target)
            if template_fingerprint(target)['sha256'] != record['sha256']:
                raise RuntimeError('Byte PNG berubah selama penyalinan.')
            export_progress(stage_name, advance=1, files_done=index + 1, files_total=len(records))
    else:
        return write_print_pdf(staged, records, category)


def publish_export(plan):
    work = sum(a['count'] for a in plan['artifacts'] if a['status'] == 'READY')
    export_progress('Validasi manifest dan verifikasi PNG selesai', advance=1, total_work=work + 3)
    os.makedirs(EXPORT_FOLDER, exist_ok=True)
    staging = tempfile.mkdtemp(prefix='.export-stage-', dir=EXPORT_FOLDER)
    installed, backups, keep_backup = [], [], False
    try:
        for artifact in plan['artifacts']:
            if artifact['status'] != 'READY':
                continue
            category = EXPORT_OUTPUTS[artifact['key']][0]
            records = [r for r in plan['records'] if r['category'] == category and r['status'] == 'AVAILABLE']
            staged = os.path.join(staging, artifact['key'])
            written_pages = stage_export_artifact(staged, records, artifact['key'], category)
            if artifact['key'].endswith('_pdf'):
                artifact['pages'] = written_pages
            artifact['staged'] = staged
        export_progress('Validasi manifest dan PNG sebelum publikasi')
        fresh = build_export_plan(plan['sources'], plan['outputs'])
        if fresh['confirmation_token'] != plan['confirmation_token']:
            raise RuntimeError('Data atau hasil export berubah selama proses. Jalankan pemeriksaan ulang.')
        export_progress('Publikasi hasil', advance=1)
        for index, artifact in enumerate(plan['artifacts']):
            if artifact['status'] != 'READY':
                continue
            target = artifact['target']
            os.makedirs(os.path.dirname(target), exist_ok=True)
            if os.path.exists(target):
                backup = os.path.join(staging, 'backup-' + str(index))
                os.replace(target, backup)
                backups.append((backup, target))
            os.replace(artifact['staged'], target)
            installed.append(target)
        for artifact in plan['artifacts']:
            artifact.pop('staged', None)
            if artifact['status'] == 'READY':
                artifact['status'] = 'PUBLISHED'
                if artifact['key'].endswith('_png'):
                    plan['summary']['copied'] += artifact['count']
                else:
                    key = 'kupon_pages' if artifact['key'].startswith('kupon') else 'tag_pages'
                    plan['summary'][key] = artifact['pages']
                    artifact['download'] = '/api/export_pdf/' + ('kupon' if key == 'kupon_pages' else 'tag')
        plan['phase'] = 'EXPORT'
        plan['status'] = 'SUCCESS' if plan['complete'] else 'PARTIAL'
        return plan
    except Exception:
        for target in reversed(installed):
            try:
                shutil.rmtree(target) if os.path.isdir(target) else os.remove(target)
            except OSError:
                keep_backup = True
        for backup, target in reversed(backups):
            try:
                os.replace(backup, target)
            except OSError:
                keep_backup = True
        if keep_backup:
            raise RuntimeError('Publikasi gagal dan rollback belum lengkap. Backup dipertahankan di ' + staging)
        raise
    finally:
        if not keep_backup:
            shutil.rmtree(staging, ignore_errors=True)


@app.route('/api/export', methods=['POST'])
def export_endpoint():
    if request.headers.get('X-Export-Progress') != 'stream':
        return execute_export_endpoint()
    return stream_operation(execute_export_endpoint, 'export')


def operation_published(result, operation):
    if not isinstance(result, dict) or result.get('status') not in ('SUCCESS', 'PARTIAL'):
        return False
    if operation == 'generate':
        if result.get('report_only'):
            return result.get('phase') == 'GENERATE' and result.get('publication_confirmed') is True
        return result.get('phase') == 'GENERATE' and result.get('manifest_status') == 'PUBLISHED'
    return result.get('phase') == 'EXPORT' and any(a.get('status') == 'PUBLISHED' for a in result.get('artifacts', []))


def stream_operation(action, operation):
    # Opt-in streaming on the existing endpoint; normal JSON clients are unchanged.
    request.get_json(silent=True)
    events = queue.Queue()
    started = time.perf_counter()
    state = dict(completed=0, total=0, files_done=0, files_total=0, stage='Validasi data dan manifest', status='RUNNING', source='', output_type='', last_percent=0)
    state_lock = threading.Lock()

    def snapshot():
        with state_lock:
            value = dict(state)
        with state_lock:
            state['last_percent'] = max(state['last_percent'], min(99, int(100 * value['completed'] / value['total'])) if value['total'] else 0)
            value['percent'] = state['last_percent']
        value['duration_seconds'] = round(time.perf_counter() - started, 1)
        return value

    def report(stage, advance=0, total_work=None, files_done=None, files_total=None, source=None, output_type=None):
        with state_lock:
            state['stage'] = stage
            state['completed'] += advance
            if total_work is not None:
                state['total'] = total_work
            if files_done is not None:
                state['files_done'] = files_done
            if files_total is not None:
                state['files_total'] = files_total
            if source is not None:
                state['source'] = source
            if output_type is not None:
                state['output_type'] = output_type
        events.put({'progress': snapshot()})

    @copy_current_request_context
    def work():
        export_progress_context.reporter = report
        try:
            response = make_response(action())
            result = response.get_json()
        except Exception as error:
            logger.exception('Worker %s gagal sebelum response hasil tersedia', operation)
            events.put({'result': {'status': 'FAILED', 'error': 'Worker ' + operation + ' gagal (' + type(error).__name__ + '); status publikasi belum terkonfirmasi. Periksa traceback backend sebelum mengulang.'}, 'http_status': 500, 'progress': {**snapshot(), 'status': 'FAILED'}})
            return
        finally:
            del export_progress_context.reporter
        if response.status_code < 400:
            try:
                result['completion'] = completion_summary(result, operation, request.get_json(silent=True) or {})
            except Exception:
                logger.exception('Ringkasan completion gagal; hasil transaksi tetap dipertahankan')
        try:
            published = response.status_code < 400 and operation_published(result, operation)
            progress = snapshot()
            progress.update(status=result['status'] if published else 'FAILED', stage='Publikasi berhasil' if published else 'Publikasi belum terkonfirmasi')
            if published:
                progress['percent'] = 100
            events.put({'progress': progress, 'result': result, 'http_status': response.status_code})
        except Exception:
            # Do not replace a confirmed publication result with a progress-reporting failure.
            logger.exception('Finalisasi progress gagal; response transaksi Export dipertahankan')
            confirmed = response.status_code < 400 and operation_published(result, operation)
            events.put({'result': result, 'http_status': response.status_code, 'progress': {
                'percent': 100 if confirmed else 0, 'files_done': state['files_done'], 'files_total': state['files_total'],
                'duration_seconds': round(time.perf_counter() - started, 1),
                'stage': 'Publikasi berhasil; pelaporan progress rinci terganggu' if confirmed else 'Hasil Export diterima; pelaporan progress rinci terganggu',
                'status': 'SUCCESS' if confirmed else 'FAILED',
            }})

    def stream():
        threading.Thread(target=work, daemon=True).start()
        while True:
            try:
                event = events.get(timeout=1)
            except queue.Empty:
                event = {'progress': snapshot()}
            yield json.dumps(event, ensure_ascii=False) + '\n'
            if 'result' in event:
                break
    return Response(stream(), mimetype='application/x-ndjson', headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


def execute_export_endpoint():
    export_progress('Validasi manifest')
    data = request.get_json(silent=True)
    if isinstance(data, dict) and data.get('data_mode') == 'emasjid':
        return emasjid_export.handle(data)
    if (not isinstance(data, dict) or not isinstance(data.get('sources'), list) or not data['sources']
            or not all(isinstance(s, str) for s in data['sources']) or not isinstance(data.get('outputs'), list)
            or not data['outputs'] or any(not isinstance(key, str) or key not in EXPORT_OUTPUTS for key in data['outputs'])
            or data.get('mode', 'preflight') not in ('preflight', 'publish')):
        return jsonify(status='FAILED', error='Pilih Source dan hasil export yang valid.'), 400
    if not export_lock.acquire(blocking=False):
        return jsonify(status='FAILED', error='Export lain masih berjalan.'), 409
    acquired = False
    started = time.perf_counter()
    try:
        acquired = generate_lock.acquire(blocking=False)
        if not acquired:
            return jsonify(status='FAILED', error='Generate masih berjalan. Tunggu hingga selesai.'), 409
        sources, outputs = list(dict.fromkeys(data['sources'])), list(dict.fromkeys(data['outputs']))
        plan = build_export_plan(sources, outputs)
        if data.get('mode', 'preflight') == 'publish' and any(a['status'] == 'READY' for a in plan['artifacts']):
            if data.get('confirmation_token') != plan['confirmation_token']:
                return jsonify(status='FAILED', code='PLAN_CHANGED', error='Rencana berubah; periksa export ulang.'), 409
            if plan['requires_overwrite'] and data.get('overwrite') is not True:
                return jsonify(status='FAILED', code='OVERWRITE_REQUIRED', error='Konfirmasi penggantian export diperlukan.'), 409
            plan = publish_export(plan)
        plan['summary']['duration_seconds'] = round(time.perf_counter() - started, 3)
        for artifact in plan['artifacts']:
            artifact.pop('previous', None)
        return jsonify(plan)
    except ValueError as error:
        return jsonify(status='FAILED', error=str(error)), 400
    except Exception as error:
        logger.exception('Export gagal')
        return jsonify(status='FAILED', error=str(error)), 500
    finally:
        if acquired:
            generate_lock.release()
        export_lock.release()


@app.route('/api/export_pdf/<category>', methods=['GET'])
def download_print_pdf(category):
    if category not in ('kupon', 'tag'):
        return jsonify(error='Jenis PDF tidak dikenal.'), 404
    path = os.path.join(EXPORT_FOLDER, EXPORT_OUTPUTS[category + '_pdf'][1])
    if not export_contained(path, DEFAULT_BASE_DIR) or not os.path.isfile(path):
        return jsonify(error='PDF export belum tersedia.'), 404
    return send_file(path, as_attachment=True, download_name=os.path.basename(path), max_age=0)


# Load settings saat startup
settings = load_settings()

# Unified PNG/export inputs share existing engines; E-Masjid data-report PDF remains unsupported.
from emasjid_integration import register_emasjid, load_local_environment, IntegrationError
from participant_data import ParticipantAdapter, provenance_signature, register_participant_routes
load_local_environment(DEFAULT_BASE_DIR)
emasjid_integration = register_emasjid(app, root=lambda: DEFAULT_BASE_DIR, source_root=lambda: SOURCES_FOLDER,
                 profile=source_profile, resolver=resolve_template, source_lock=source_management_lock,
                 folder_path=managed_source_path, kinds=active_source_types)
participant_adapter = ParticipantAdapter({
    'root': lambda: DEFAULT_BASE_DIR, 'source_root': lambda: SOURCES_FOLDER,
    'get_source_names': get_source_names, 'source_profile': source_profile, 'folder_path': managed_source_path,
    'read_data_file': read_data_file, 'read_excel_records': read_excel_records, 'template_fingerprint': template_fingerprint,
    'types': TEMPLATE_TYPES, 'effective_settings': effective_settings, 'resolve_template': resolve_template,
    'participant_filename': participant_filename, 'generation_signature': generation_signature,
    'generation_font_snapshot': generation_font_snapshot,
    'validate_rendering_settings': validate_rendering_settings,
    'active_render_settings': active_render_settings,
    'signature_render_settings': signature_render_settings,
    'source_display_name': source_display_name,
}, emasjid_integration)
app.extensions['participants'] = participant_adapter
register_participant_routes(app, participant_adapter)
from emasjid_generation import EmasjidGeneration
emasjid_generation = EmasjidGeneration(app, participant_adapter, {
    'root': lambda: DEFAULT_BASE_DIR, 'folder_path': managed_source_path,
    'resolve_template': resolve_template, 'effective_settings': effective_settings,
    'fingerprint': template_fingerprint, 'font': generation_font_snapshot,
    'file_snapshot': file_snapshot, 'render_job': render_generation_job,
    'generate_lock': generate_lock, 'source_lock': source_management_lock,
    'settings_lock': settings_lock, 'contained': export_contained,
    'progress': export_progress,
})
app.extensions['emasjid_generation'] = emasjid_generation
from emasjid_export import EmasjidExport
emasjid_export = EmasjidExport(app, emasjid_generation, {
    'root': lambda: DEFAULT_BASE_DIR, 'export_root': lambda: EXPORT_FOLDER,
    'outputs': EXPORT_OUTPUTS, 'sort_key': export_sort_key, 'layout': print_pdf_layout,
    'stage_artifact': stage_export_artifact, 'export_lock': export_lock,
    'progress': export_progress,
    'send_file': send_file,
})
app.extensions['emasjid_export'] = emasjid_export

if __name__ == '__main__':
    app.run(debug=True, port=5001)
