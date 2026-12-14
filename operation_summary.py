"""Presentation-only receipts derived from published operation results."""
import uuid


def completion_summary(result, operation, payload):
    if result.get('status') not in ('SUCCESS', 'PARTIAL'):
        return None
    generate = operation == 'generate'
    if generate and result.get('report_only') and result.get('publication_confirmed'):
        zero = {'Kupon': {'Yatim': 0, 'Dhuafa': 0}, 'Tag': {'Yatim': 0, 'Dhuafa': 0}}
        return {'job_id': uuid.uuid4().hex, 'operation': operation, 'status': result['status'],
                'report_only': True, 'report_pdf_pages': result['report_pdf_pages'],
                'selected': {'Kupon': False, 'Tag': False}, 'sources': [{'name': result['source_name'], **zero}],
                'totals': zero, 'source_count': 1, 'unique_participants': result['report_unique_participants'],
                'kupon': 0, 'tag': 0, 'images': 0, 'duration_seconds': result['duration_seconds'],
                'output_folder': result['output_folder']}
    if result.get('phase') != ('GENERATE' if generate else 'EXPORT'):
        return None
    if generate and result.get('manifest_status') != 'PUBLISHED':
        return None
    published = {a['category'] if 'category' in a else ('Kupon' if a['key'].startswith('kupon') else 'Tag')
                 for a in result.get('artifacts', []) if a.get('status') == 'PUBLISHED'}
    if not generate and not published:
        return None
    chosen = payload.get('kupon_types') if generate and result.get('data_mode') != 'emasjid' else payload.get('outputs', [])
    chosen = chosen or []
    selected = {'Kupon': any(str(k).lower().startswith('kupon') for k in chosen),
                'Tag': any(str(k).lower().startswith('tag') for k in chosen)}
    cards, seen, people = {}, set(), set()

    def card(folder, name=None):
        return cards.setdefault(folder, {'name': name or folder, 'Kupon': {'Yatim': 0, 'Dhuafa': 0},
                                         'Tag': {'Yatim': 0, 'Dhuafa': 0}})

    rows = []
    if generate:
        for group in result.get('generation', []):
            folder = group['source']
            items = group.get('items', [])
            name = group.get('source_name') or next((i.get('source_name') for i in items if i.get('source_name')), folder)
            card(folder, name)
            for item in items:
                if item.get('status') == 'SUCCESS' and item.get('manifest_published', True):
                    rows.append({**item, 'source': folder, 'source_name': name, 'type': group['type']})
    else:
        for record in result.get('records', []):
            card(record['source'], result.get('source_labels', {}).get(record['source'], record.get('source_name')))
            if record.get('status') == 'AVAILABLE' and record.get('category') in published:
                rows.append(record)
    for row in rows:
        folder, kind = row['source'], row['type']
        family = 'Kupon' if kind.startswith('Kupon') else 'Tag'
        category = row.get('group') or row.get('category')
        category = 'Yatim' if category in ('Yatim', 'yatim_dhuafa') else 'Dhuafa' if category in ('Dhuafa', 'dhuafa') else None
        if category is None:
            raise ValueError('Kategori hasil tidak tersedia; ringkasan tidak boleh ditebak.')
        key = (folder, kind, row.get('filename') or row.get('target') or row.get('path'))
        if key in seen:
            continue
        seen.add(key)
        card(folder, row.get('source_name'))[family][category] += 1
        if row.get('participation_id') is not None:
            person = (result.get('instance_identity'), result.get('tahun_program'), row['participation_id'])
        else:
            person = (folder, category, str(row['number']), row.get('name'), str(row.get('gender')).upper())
        people.add(person)
    totals = {family: {category: sum(c[family][category] for c in cards.values()) for category in ('Yatim', 'Dhuafa')}
              for family in ('Kupon', 'Tag')}
    summary = result.get('summary', {})
    return {'job_id': uuid.uuid4().hex, 'operation': operation, 'status': result['status'], 'selected': selected,
            'sources': sorted(cards.values(), key=lambda c: c['name'].casefold()), 'totals': totals,
            'source_count': len(cards), 'unique_participants': len(people),
            'kupon': sum(totals['Kupon'].values()), 'tag': sum(totals['Tag'].values()), 'images': len(seen),
            'duration_seconds': summary.get('duration_seconds', 0),
            'kupon_pages': summary.get('kupon_pages', 0), 'tag_pages': summary.get('tag_pages', 0),
            'output_folder': result.get('output_folder', '')}
