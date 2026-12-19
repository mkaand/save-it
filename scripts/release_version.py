import json
import re
import sys


def next_title(pages):
    versions = set()
    for page in pages:
        if not isinstance(page, list):
            raise ValueError('invalid release page')
        for release in page:
            if release['draft'] or release['prerelease']:
                continue
            if not re.fullmatch(r'save-it-[0-9a-f]{40}', release['tag_name']):
                continue
            match = re.fullmatch(r'Save It v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)', release['name'] or '')
            if not match:
                if release['name'] == 'Save It ' + release['tag_name'][8:]:
                    continue
                raise ValueError('invalid release version title')
            version = tuple(map(int, match.groups()))
            if version in versions:
                raise ValueError('duplicate release version')
            versions.add(version)
    if not versions:
        return 'Save It v1.0.0'
    major, minor, patch = max(versions)
    return f'Save It v{major}.{minor}.{patch + 1}'


if __name__ == '__main__':
    with open(sys.argv[1], encoding='utf-8') as stream:
        pages = json.load(stream)
    if not isinstance(pages, list):
        raise ValueError('invalid release list')
    print(next_title(pages))
