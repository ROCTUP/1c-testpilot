"""Read and update Vanessa interactive-help inputs stored in the project."""
from collections import defaultdict
import json
import re

from ..errors import Failure
from .file_steps import path, read_text
from .project_steps import _project_path, write_json


_LESSON = re.compile(r'^(.*?)!\[\].*?\[Запустить урок\]\(([^)]+)\)')


def lesson_info(run, entry, args, step):
    name = run.text(args[0])
    if name.lower().endswith('.mp4'):
        name = name[:-4]
    if not name:
        raise Failure('invalid_step_arguments', 'The lesson filename is empty.')
    file = _project_path(run, step, 'training/List_of_lessons_ru.md', kind='file')
    chapter = ''
    for row in read_text(file).splitlines():
        if '#' in row and 'глава' in row.casefold():
            chapter = row.replace('#', '').strip()
            continue
        if name in row:
            title, marker, _ = row.partition('![]')
            if not marker:
                raise Failure('invalid_step_arguments', 'The selected lesson line has no image marker.')
            run.set('ИмяУрока', title.strip())
            run.set('ИмяПлейлиста', chapter)
            return True
    raise Failure('target_not_found', 'The file was not found in the interactive-help lesson list.')


def update_video_link(run, entry, args, step):
    link, name, filename = (run.text(a) for a in args)
    file = path(run, step, filename, kind='file')
    data = json.loads(read_text(file))
    for row in data:
        if row.get('ИмяФайлаБезРасширения') == name and not row.get('ФайлОбработан'):
            row.update(СсылкаИнтернет=link, ФайлОбработан=True)
            write_json(file, data)
            return True
    raise Failure('target_not_found', 'The list has no unprocessed item with the specified name.')


def _named_files(run, folder, extension):
    files = defaultdict(list)
    for file in folder.rglob('*' + extension):
        run.left()
        if file.is_file() and file.resolve().is_relative_to(folder):
            files[file.stem].append(file)
    return files


def _one(files, name):
    candidates = files.get(name, ())
    if len(candidates) != 1:
        raise Failure('target_not_found', 'The lesson needs one feature file and one recording.',
                      name=name, match_count=len(candidates))
    return candidates[0]


def _period(text):
    title = re.sub(r'^\s*(?:1\.|-\s+)', '', text.replace('#', '').replace('*', '')).strip()
    return title if title.endswith('.') else title + '.'


def _description(run, step, feature, language):
    links = []
    description = ''
    lesson_intro = 'в этом уроке я' if language == 'ru' else 'in this lesson'
    greeting, stop = ('Привет!', 'Давай откроем второй экземпляр') if language == 'ru' else (
        'Hi!', "Let's open the second copy")
    for line in read_text(feature).splitlines():
        lowered = line.casefold()
        if 'загружаю фичи в va в режиме обучения' in lowered:
            match = re.search(r'''["']([^"']+)["']''', line)
            if not match:
                raise Failure('invalid_step_arguments', 'A lesson example needs a named feature file.')
            resource = match[1].replace('$КаталогИнструментов$', str(run.program.project.root))
            example = path(run, step, resource, kind='file')
            for item in read_text(example).splitlines():
                item = item.strip().removeprefix('//').strip()
                if 'http' in item and not item.casefold().startswith('image'):
                    links.append(item)
        elif lesson_intro in lowered or 'в этом уроке я' in lowered or 'in this lesson' in lowered:
            description = line.strip().removeprefix('*').replace(greeting, '').strip()
            end = description.casefold().find(stop.casefold())
            if end != -1:
                description = description[:end].strip()
    return description, links


def video_list(run, entry, args, step):
    filename, folder, language = (run.text(a) for a in args)
    output = path(run, step, filename)
    if output.exists():
        run._message(f'Файл {output} уже существует.')
        return True
    directory = path(run, step, folder, kind='directory')
    file = _project_path(run, step, f'training/List_of_lessons_{language}.md', kind='file')
    lesson_dir = _project_path(run, step, 'training/features' + ('' if language == 'ru' else '_' + language),
                               kind='directory')
    features = _named_files(run, lesson_dir, '.feature')
    videos = _named_files(run, directory, '.mp4')
    rows = []
    hierarchy = []
    last_playlist, number = '', 0
    for line in read_text(file).splitlines():
        run.left()
        if not line.strip():
            continue
        if '#' in line and ('глава' if language == 'ru' else 'chapter') in line.casefold():
            hierarchy = [(-1, line)]
            continue
        indent = len(line) - len(line.lstrip())
        hierarchy = [(depth, title) for depth, title in hierarchy if depth < indent]
        found = _LESSON.search(line)
        if not found:
            if hierarchy:
                hierarchy.append((indent, line))
            continue
        if not hierarchy:
            raise Failure('invalid_step_arguments', 'The lesson is outside a titled chapter.')
        title, name = (part.strip() for part in found.groups())
        title = re.sub(r'^(?:1\.|-|\*)\s*', '', title)
        parents = [parent for _, parent in hierarchy]
        levels = 3 if any('Закладка "Сервис"' in parent or 'Tab "Service"' in parent for parent in parents) else 2
        playlist = ' '.join(_period(parent) for parent in parents[:levels])
        if len(parents) > 2:
            title = ' '.join([*(_period(parent) for parent in parents[levels:]), _period(title)])
        feature, recording = _one(features, name), _one(videos, name)
        description, links = _description(run, step, feature, language)
        reference = '\n'.join(links)
        if reference:
            description = '\n'.join((description, reference))
        number = number + 1 if playlist == last_playlist else 1
        last_playlist = playlist
        numbered_title = f'{number:02d}. {title}'
        if run.scope.local.get('ЭтоСборкаВидео') and len(numbered_title) > 100:
            numbered_title = numbered_title[:100]
            description = (title + '\n' + description).strip()
        if language != 'ru' and any(re.search('[А-Яа-яЁё]', value)
                                    for value in (playlist, title, numbered_title, description)):
            raise Failure('invalid_step_arguments', 'The non-Russian lesson contains Cyrillic text.', lesson=name)
        rows.append(dict(ИмяПлейлиста=playlist, ПолноеИмя=str(feature), ИмяФайлаБезРасширения=name,
                         Гиперссылки=links, ГиперссылкиСтрокой=reference, НомерВПлейлисте=number, ИмяУрока=title,
                         ИмяУрокаСНомером=numbered_title, ИмяФайлаВидео=str(recording), Описание=description,
                         ФайлОбработан=False, ОбщийНомер=len(rows) + 1, СсылкаИнтернет=''))
    playlists = {row['ИмяПлейлиста'] for row in rows}
    for length in range(15, 501, 5):
        prefixes = {name: name[:length].strip() for name in playlists}
        if len(set(prefixes.values())) == len(playlists):
            break
    else:
        raise Failure('invalid_step_arguments', 'The playlist names do not have unique search prefixes.')
    for row in rows:
        row['СтрокаПоискаПлейлиста'] = prefixes[row['ИмяПлейлиста']]
    write_json(output, rows)
    return True
