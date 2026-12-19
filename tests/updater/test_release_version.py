import unittest

from scripts.release_version import next_title


def release(name, n=1, **kwargs):
    return {'name': name, 'tag_name': 'save-it-' + format(n, '040x'), 'draft': False, 'prerelease': False, **kwargs}


class VersionTest(unittest.TestCase):
    def test_first_and_next(self):
        self.assertEqual('Save It v1.0.0', next_title([]))
        self.assertEqual('Save It v1.0.1', next_title([[release('Save It v1.0.0')]]))

    def test_numeric_max_and_pagination(self):
        pages = [[release('Save It v1.0.9')], [release('Save It v1.0.10', 2)]]
        self.assertEqual('Save It v1.0.11', next_title(pages))

    def test_unrelated_and_prereleases_ignored(self):
        self.assertEqual('Save It v1.0.1', next_title([[release('Save It v1.0.0'), release('Save It v3.0.0', 2, prerelease=True)]]))

    def test_duplicate_version_fails_closed(self):
        with self.assertRaises(ValueError):
            next_title([[release('Save It v1.0.0'), release('Save It v1.0.0', 2)]])

    def test_unexpected_title_fails_closed(self):
        with self.assertRaises(ValueError):
            next_title([[release('renamed')]])

    def test_legacy_sha_title_is_ignored(self):
        old = release('Save It ' + format(1, '040x'))
        self.assertEqual('Save It v1.0.1', next_title([[old, release('Save It v1.0.0', 2)]]))


if __name__ == '__main__':
    unittest.main()
