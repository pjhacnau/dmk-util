#!/usr/bin/env python3
"""
Test the ability to create / modify a disk image.  So

  - Creating a blank image
  - Adding a new file to an image
  - Modifying an existing file in an image
  - Writing out.
"""

import io
import os
import stat
import tempfile
import unittest
from unittest import mock

from disk import DiskSpaceError, LSDOS_Disk
from image import DMK_Image, JV1_Image, JV3_Image, create_image


class ModificationTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def path(self, name='disk.dmk'):
        return os.path.join(self.tempdir.name, name)

    def test_create_replace_and_reopen(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        self.assertEqual(disk.config.cyls, 40)
        self.assertTrue(disk.config.dd)
        self.assertEqual(disk.config.sides, 2)

        image_file = disk.open('TEST', 'TXT', create=True)
        image_file.write(io.BytesIO(b'A' * 2000))
        self.assertEqual(image_file.records(), 8)
        image_file.write(io.BytesIO(b'B' * 10))
        disk.write()

        reopened = LSDOS_Disk(create_image(filename))
        image_file = reopened.open('TEST', 'TXT')
        self.assertEqual(image_file.records(), 1)
        self.assertEqual(image_file.read(0), b'B' * 10)

    def test_constructor_can_create_an_image(self):
        filename = self.path()
        disk = LSDOS_Disk(create=True, filename=filename)
        self.assertEqual(disk.config.cyls, 40)
        disk.write()
        self.assertTrue(os.path.exists(filename))

    def test_read_only_creation_fails_immediately(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        disk.write()
        reopened = LSDOS_Disk(create_image(filename))
        with self.assertRaises(PermissionError):
            reopened.open('TEST', 'TXT', create=True)

    def test_write_mode_is_selected_by_disk_constructor(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        disk.write()
        writable = LSDOS_Disk(create_image(filename), mode='r+')
        writable.open('TEST', 'TXT', create=True)

    def test_multi_extent_file_round_trips(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        image_file = disk.open('BIG', 'BIN', create=True)
        data = bytes((index & 0xff for index in range(50 * 6 * 256 + 17)))
        image_file.write(io.BytesIO(data))
        disk.write()

        reopened = LSDOS_Disk(create_image(filename))
        image_file = reopened.open('BIG', 'BIN')
        result = b''.join(image_file.read(index)
                           for index in range(image_file.records()))
        self.assertEqual(result[:len(data)], data)

    def test_space_error_contains_numeric_details(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        image_file = disk.open('FULL', 'BIN', create=True)
        with self.assertRaises(DiskSpaceError) as raised:
            image_file.write(io.BytesIO(b'X' * (400 * 1024)))
        self.assertIn('requested_bytes', raised.exception.details)
        self.assertIn('available_granules', raised.exception.details)
        self.assertIsInstance(raised.exception.details['requested_bytes'], int)

    def test_failed_replace_preserves_original_and_cleans_up(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        disk.write()
        with open(filename, 'rb') as input_file:
            original = input_file.read()
        writable = LSDOS_Disk(create_image(filename), mode='r+')
        writable.open('TEST', 'TXT', create=True).write(io.BytesIO(b'X'))
        with mock.patch('disk.os.replace', side_effect=OSError('replace failed')):
            with self.assertRaises(OSError):
                writable.write()
        with open(filename, 'rb') as input_file:
            self.assertEqual(input_file.read(), original)
        self.assertEqual(os.listdir(self.tempdir.name), ['disk.dmk'])

    def test_permissions_are_preserved_on_write(self):
        filename = self.path()
        disk = LSDOS_Disk.create(filename)
        disk.write()
        os.chmod(filename, 0o640)
        disk = LSDOS_Disk(create_image(filename, 'r+'), mode='r+')
        disk.open('TEST', 'TXT', create=True).write(io.BytesIO(b'Z'))
        disk.write()
        self.assertEqual(stat.S_IMODE(os.stat(filename).st_mode), 0o640)


class ImageWriteTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tempdir.cleanup()

    def test_jv1_sector_write(self):
        filename = os.path.join(self.tempdir.name, 'disk.jv1')
        with open(filename, 'wb') as output:
            output.write(bytes(JV1_Image.TRACKS * JV1_Image.TRACK_SIZE))
        image = create_image(filename, 'r+')
        image.write_sector(0, 0, b'A' * 256)
        self.assertEqual(image.read_sector(0, 0), b'A' * 256)

    def test_jv3_sector_write(self):
        filename = os.path.join(self.tempdir.name, 'disk.jv3')
        headers = bytearray(b'\xff' * JV3_Image.HEADER_ARRAY)
        headers[:3] = bytes((0, 0, 0))
        with open(filename, 'wb') as output:
            output.write(headers + b'\x00' + bytes(256))
        image = create_image(filename, 'r+')
        image.write_sector(0, 0, b'B' * 256)
        self.assertEqual(image.read_sector(0, 0), b'B' * 256)

    def test_dmk_sector_write_updates_crc(self):
        filename = os.path.join(self.tempdir.name, 'disk.dmk')
        image = DMK_Image.create_blank(filename)
        image.write_sector(0, 0, b'C' * 256)
        info = image.get_sector_info(0, 0)
        raw = image.read_track(0, raw=True)
        offset = info['data_offset'] - 16
        stored = int.from_bytes(raw[offset + 256:offset + 258], 'big')
        expected = image.crc16(b'\xa1' * 3 + b'\xfb' + b'C' * 256)
        self.assertEqual(stored, expected)

    def test_dmk_sector_write_uses_existing_sector_size(self):
        filename = os.path.join(self.tempdir.name, 'short.dmk')
        image = DMK_Image.create_blank(filename)
        track = bytearray(image._read_track(0))
        track[256 + 4] = 0
        image._write_at(image._trackstart, bytes(track))
        image.write_sector(0, 0, b'S' * 128)
        self.assertEqual(image.read_sector(0, 0), b'S' * 128)

    def test_hard_sector_write(self):
        filename = os.path.join(self.tempdir.name, 'disk.hard')
        header = bytearray(256)
        header[0:2] = b'\x56\xcb'
        header[28] = 1
        header[29] = 1
        with open(filename, 'wb') as output:
            output.write(header + bytes(256))
        image = create_image(filename, 'r+')
        image.write_sector(0, 0, b'D' * 256)
        self.assertEqual(image.read_sector(0, 0), b'D' * 256)


if __name__ == '__main__':
    unittest.main()
